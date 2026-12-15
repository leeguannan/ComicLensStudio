"""Native FFmpeg 16:9 renderer with dual-scene mastering (ComicLens M3-T5).

Ports the *engine* ideas of ``Webtoon2Video/docs/.../s7_renderer`` but drops every
legacy coupling: no 9:16 branch, no MoviePy, no scene aggregation, no legacy
facade proxies.  Everything is driven by the locked ``RenderTimeline``::

    beat segment (cached, video-only)
        -> concat demuxer (-c copy)
        -> voice / sfx / dual-scene BGM mix
        -> sidechaincompress (voice ducks BGM)
        -> alimiter
        -> two-pass loudnorm  -14 LUFS (final only; draft is single-pass fast mix)
        -> mux with video stream

Export gating: ``draft=True`` is the red-light quick review path and may render
even when compliance fails.  ``draft=False`` (final) MUST call
``assert_export_allowed(report, script.script_content_hash)`` **before** any
ffmpeg invocation; a stale report or failing red-light metric raises.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..core.schemas import ComplianceReport, RenderTimeline
from ..core.subtitle_render import build_ass_subtitles, render_subtitle_png
from .compliance import (
    ComplianceBlockedError,
    StaleComplianceReportError,
    assert_export_allowed,
)
from .project_store import (
    compute_script_content_hash,
    load_compliance_report,
    load_project,
    load_script,
    project_root_for,
)
from .timeline_builder import load_timeline

__all__ = [
    "RenderError",
    "RenderResult",
    "RenderConfig",
    "render_config",
    "run_ffmpeg",
    "probe_libass",
    "segment_cache_key",
    "build_visual_filter",
    "build_audio_mix_filters",
    "render_project",
]

# ---------------------------------------------------------------------------
# 常量（16:9 锁定）
# ---------------------------------------------------------------------------

DRAFT_WIDTH, DRAFT_HEIGHT, DRAFT_FPS = 960, 540, 15
DRAFT_SAFE_WIDTH, DRAFT_SAFE_HEIGHT, DRAFT_SAFE_TOP = 680, 450, 18
DRAFT_PRESET, DRAFT_CRF = "ultrafast", 28

FINAL_WIDTH, FINAL_HEIGHT, FINAL_FPS = 1920, 1080, 30
FINAL_SAFE_WIDTH, FINAL_SAFE_HEIGHT, FINAL_SAFE_TOP = 1360, 900, 36
FINAL_PRESET, FINAL_CRF = "medium", 20

BACKGROUND_COLOR = "0x0E1117"
SEGMENT_CACHE_RELDIR = "_global_cache/segments"
DRAFT_OUTPUT_RELPATH = "05_out/draft.mp4"
FINAL_OUTPUT_RELPATH = "05_out/final.mp4"

AUDIO_RATE = 44100
AUDIO_LAYOUT = "stereo"
MASTER_TARGET_LUFS = -14.0
MASTER_TRUE_PEAK = -1.5
MASTER_LRA = 11.0
DUCK_THRESHOLD = 0.06
DUCK_RATIO = 2.0
DUCK_ATTACK_MS = 30
DUCK_RELEASE_MS = 350
MASTER_LIMIT = 0.95

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_AUDIO_FORMAT = (
    f"aformat=sample_fmts=fltp:sample_rates={AUDIO_RATE}:channel_layouts={AUDIO_LAYOUT}"
)


class RenderError(RuntimeError):
    """渲染失败。"""


# ---------------------------------------------------------------------------
# 配置对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RenderConfig:
    mode: Literal["draft", "final"]
    width: int
    height: int
    fps: int
    preset: str
    crf: int
    safe_width: int
    safe_height: int
    safe_top: int
    font_size: int


def render_config(draft: bool) -> RenderConfig:
    if draft:
        return RenderConfig(
            mode="draft",
            width=DRAFT_WIDTH,
            height=DRAFT_HEIGHT,
            fps=DRAFT_FPS,
            preset=DRAFT_PRESET,
            crf=DRAFT_CRF,
            safe_width=DRAFT_SAFE_WIDTH,
            safe_height=DRAFT_SAFE_HEIGHT,
            safe_top=DRAFT_SAFE_TOP,
            font_size=32,
        )
    return RenderConfig(
        mode="final",
        width=FINAL_WIDTH,
        height=FINAL_HEIGHT,
        fps=FINAL_FPS,
        preset=FINAL_PRESET,
        crf=FINAL_CRF,
        safe_width=FINAL_SAFE_WIDTH,
        safe_height=FINAL_SAFE_HEIGHT,
        safe_top=FINAL_SAFE_TOP,
        font_size=64,
    )


@dataclass
class RenderResult:
    mode: str
    output_relpath: str
    output_path: Path
    width: int
    height: int
    fps: int
    duration_ms: int
    segment_cache_hits: int = 0
    segment_cache_misses: int = 0

    @property
    def segment_cache_hit_rate(self) -> float:
        total = self.segment_cache_hits + self.segment_cache_misses
        return (self.segment_cache_hits / total) if total else 0.0


# ---------------------------------------------------------------------------
# 外部进程封装（单测可 monkeypatch ``run_ffmpeg``）
# ---------------------------------------------------------------------------


def run_ffmpeg(
    args: Sequence[str], *, capture: bool = False, timeout_s: float = 900.0
) -> subprocess.CompletedProcess[str]:
    """执行一次 ffmpeg/ffprobe 命令；返回 CompletedProcess（不自动抛错）。"""
    return subprocess.run(
        [str(a) for a in args],
        capture_output=capture,
        text=True,
        timeout=timeout_s,
        check=False,
    )


def _exec(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    proc = run_ffmpeg(args)
    if proc.returncode != 0:
        tail = (getattr(proc, "stderr", "") or "")[-800:]
        raise RenderError(f"ffmpeg 执行失败（exit {proc.returncode}）：{tail}")
    return proc


def _bool_run(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return run_ffmpeg(args, capture=True)


_LIBASS_CACHE: dict[str, bool] = {}


def probe_libass(ffmpeg_bin: str = "ffmpeg", *, fresh: bool = False) -> bool:
    """探测当前 ffmpeg 是否带 libass（``ass`` / ``subtitles`` 滤镜）。"""
    if not fresh and ffmpeg_bin in _LIBASS_CACHE:
        return _LIBASS_CACHE[ffmpeg_bin]
    try:
        proc = _bool_run([ffmpeg_bin, "-hide_banner", "-filters"])
        text = getattr(proc, "stdout", "") or ""
        available = bool(re.search(r"^\s*\S+\s+(?:ass|subtitles)\s", text, re.MULTILINE))
    except (OSError, subprocess.SubprocessError):
        available = False
    _LIBASS_CACHE[ffmpeg_bin] = available
    return available


# ---------------------------------------------------------------------------
# 段缓存键与滤镜
# ---------------------------------------------------------------------------


def segment_cache_key(
    *,
    visual_sha256: str,
    duration_ms: int,
    subtitle_text: str,
    width: int,
    height: int,
    fps: int,
    visual_kind: str,
) -> str:
    """全局段缓存键：sha256(visual_sha256|duration|subtitle|w|h|fps|kind)[:32]。"""
    payload = (
        f"{visual_sha256}|{int(duration_ms)}|{subtitle_text}|"
        f"{int(width)}|{int(height)}|{int(fps)}|{visual_kind}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def build_visual_filter(
    visual_kind: str,
    cfg: RenderConfig,
    *,
    subtitle_mode: str = "png",
    subtitle_path: Path | None = None,
    subtitle_end_s: float = 0.0,
) -> tuple[str, bool]:
    """返回 ``(filter_complex, needs_subtitle_input)``。

    * ``raw_panel``：等比缩放落入安全框 + 深色底板 + 轻微 zoompan 推进；
    * 视觉卡：整幅缩放 + 轻微淡入；
    * 字幕：libass 可用走 ``ass=``，否则整幅透明 PNG ``overlay``。
    """
    if visual_kind == "raw_panel":
        base = (
            f"scale={cfg.safe_width}:{cfg.safe_height}:"
            f"force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={cfg.width}:{cfg.height}:(ow-iw)/2:{cfg.safe_top}:color={BACKGROUND_COLOR},"
            f"zoompan=z='min(1.0+0.0006*on,1.05)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d=1:s={cfg.width}x{cfg.height}:fps={cfg.fps},format=yuv420p"
        )
    else:
        base = (
            f"scale={cfg.width}:{cfg.height}:flags=lanczos,"
            f"fade=t=in:st=0:d=0.2,format=yuv420p"
        )

    parts: list[str] = [f"[0:v]{base}[base]"]
    needs_subtitle_input = True
    if subtitle_mode == "ass" and subtitle_path is not None:
        escaped = str(subtitle_path).replace("\\", "/").replace(":", "\\:").replace("'", "")
        parts.append(f"[base]ass='{escaped}'[v]")
        needs_subtitle_input = False
    else:
        parts.append(
            f"[base][1:v]overlay=0:0:enable='between(t,0,{max(0.0, subtitle_end_s):.3f})'[v]"
        )
    return ";".join(parts), needs_subtitle_input


def build_audio_mix_filters(
    voice_labels: Sequence[str],
    sfx_labels: Sequence[str],
    bgm_labels: Sequence[str],
    *,
    total_ms: int,
) -> dict[str, str]:
    """返回三路混音的 filter 片段（便于单测断言与复用）。"""
    total_s = max(0.001, total_ms / 1000.0)

    def _mix(labels: Sequence[str], *, suffix: str = "") -> str:
        """每路先 apad+atrim 到全片时长，再 amix ``duration=first``。

        为什么不能直接 ``amix duration=longest`` + 尾部 ``apad``：FFmpeg 9 下
        多路有限 WAV + ``delay`` 的组合会让 ``amix`` 的 EOF 检测挂起（实测
        ffmpeg 9.0.1 三个音效输入时 CPU 空转不退出）；先把每路补齐到同一
        长度再混，任一输入长度不再支配 amix。
        """
        parts = []
        for idx, lbl in enumerate(labels):
            parts.append(f"[{lbl}]apad,atrim=0:{total_s:.3f}[m{idx}{suffix}]")
        mixed = "".join(f"[m{idx}{suffix}]" for idx in range(len(labels)))
        return (
            ";".join(parts)
            + f";{mixed}amix=inputs={len(labels)}:duration=first:normalize=0[{suffix or 'x'}mix]"
        )

    out: dict[str, str] = {}
    if voice_labels:
        out["voice_amix"] = (
            _mix(voice_labels, suffix="v")
            + f";[vmix]alimiter=limit={MASTER_LIMIT}:attack=5:release=60[out]"
        )
    if sfx_labels:
        out["sfx_amix"] = _mix(sfx_labels, suffix="s") + ";[smix]anull[out]"
    if bgm_labels:
        out["bgm_amix"] = _mix(bgm_labels, suffix="b") + ";[bmix]anull[out]"
    return out


def _loudnorm_filter(measured: dict[str, str] | None = None) -> str:
    base = (
        f"loudnorm=I={MASTER_TARGET_LUFS}:TP={MASTER_TRUE_PEAK}:LRA={MASTER_LRA}"
    )
    if not measured:
        return base
    return (
        f"{base}:measured_I={measured['input_i']}:measured_TP={measured['input_tp']}:"
        f"measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}:"
        f"offset={measured['target_offset']}:linear=true:print_format=summary"
    )


def _parse_loudnorm_json(stderr: str) -> dict[str, str] | None:
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    required = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    if not all(key in data for key in required):
        return None
    return {key: str(data[key]) for key in required}


# ---------------------------------------------------------------------------
# 资产定位
# ---------------------------------------------------------------------------


def _resolve_audio(root: Path, relpath: str) -> Path | None:
    """相对路径解析：series_root 优先，其次 backend/ 与其 assets/。"""
    if not relpath:
        return None
    rel = relpath.replace("\\", "/")
    if rel.startswith("/") or rel.startswith("~") or (len(rel) > 1 and rel[1] == ":"):
        raise RenderError(f"音频路径必须为相对路径：{relpath!r}")
    for base in (root, _BACKEND_DIR, _BACKEND_DIR / "assets"):
        candidate = base / rel
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# 字幕资产准备
# ---------------------------------------------------------------------------


def _prepare_subtitle_asset(
    beat,
    *,
    cfg: RenderConfig,
    libass: bool,
    subs_dir: Path,
    beat_duration_ms: int,
    key: str,
) -> tuple[str, Path]:
    if libass:
        path = subs_dir / f"{key}.ass"
        if not path.is_file():
            text = build_ass_subtitles(
                [(beat.subtitle_text, 0, max(1, beat_duration_ms))],
                width=cfg.width,
                height=cfg.height,
                font_size=cfg.font_size,
            )
            path.write_text(text, encoding="utf-8")
        return "ass", path
    path = subs_dir / f"{key}.png"
    if not path.is_file():
        render_subtitle_png(
            beat.subtitle_text,
            path,
            width=cfg.width,
            height=cfg.height,
            font_size=cfg.font_size,
        )
    return "png", path


# ---------------------------------------------------------------------------
# 单拍段渲染
# ---------------------------------------------------------------------------


def _segment_frames(duration_ms: int, fps: int) -> int:
    return max(1, int(round(duration_ms * fps / 1000.0)))


def _render_segment(
    visual_path: Path,
    out_path: Path,
    *,
    visual_kind: str,
    cfg: RenderConfig,
    subtitle_mode: str,
    subtitle_path: Path,
    subtitle_end_s: float,
    duration_ms: int,
    ffmpeg_bin: str,
) -> Path:
    filter_complex, needs_sub = build_visual_filter(
        visual_kind,
        cfg,
        subtitle_mode=subtitle_mode,
        subtitle_path=subtitle_path,
        subtitle_end_s=subtitle_end_s,
    )
    frames = _segment_frames(duration_ms, cfg.fps)
    args: list[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-loop",
        "1",
        "-framerate",
        str(cfg.fps),
        "-i",
        str(visual_path),
    ]
    if needs_sub:
        args += ["-i", str(subtitle_path)]
    args += [
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-frames:v",
        str(frames),
        "-r",
        str(cfg.fps),
        "-c:v",
        "libx264",
        "-preset",
        cfg.preset,
        "-crf",
        str(cfg.crf),
        "-pix_fmt",
        "yuv420p",
        "-an",
        str(out_path),
    ]
    _exec(args)
    if not out_path.is_file():
        raise RenderError(f"段渲染未产出文件：{out_path.name}")
    return out_path


def _concat_segments(segment_paths: Sequence[Path], work_dir: Path, out_path: Path) -> Path:
    list_file = work_dir / "segments.txt"
    lines = ["file '" + str(p).replace("'", "'\\''") + "'" for p in segment_paths]
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _exec(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            str(out_path),
        ]
    )
    return out_path


# ---------------------------------------------------------------------------
# 音频：人声 / 特效 / 双声场 BGM + sidechain + loudnorm
# ---------------------------------------------------------------------------


def _mix_audio(
    root: Path,
    timeline: RenderTimeline,
    work_dir: Path,
    *,
    draft: bool,
    ffmpeg_bin: str,
) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    total_ms = timeline.total_duration_ms
    total_s = max(0.001, total_ms / 1000.0)
    voice_path = work_dir / "voice.wav"
    sfx_path = work_dir / "sfx.wav"
    bgm_path = work_dir / "bgm.wav"
    pre_master = work_dir / "pre_master.wav"
    master = work_dir / "master.wav"

    # --- 人声轨：按 start_ms 用 adelay 落位 ---
    voice_beats = [b for b in timeline.beats if b.tts_audio_relpath]
    if not voice_beats:
        raise RenderError("时间轴没有任何人声拍，无法渲染")
    args: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    parts: list[str] = []
    labels: list[str] = []
    for index, beat in enumerate(voice_beats):
        path = _resolve_audio(root, beat.tts_audio_relpath)
        if path is None:
            raise RenderError(f"找不到人声文件：{beat.tts_audio_relpath}")
        args += ["-i", str(path)]
        delay = int(beat.start_ms)
        parts.append(f"[{index}:a]{_AUDIO_FORMAT},adelay={delay}|{delay}[v{index}]")
        labels.append(f"v{index}")
    mix = build_audio_mix_filters(labels, [], [], total_ms=total_ms)["voice_amix"]
    args += [
        "-filter_complex",
        ";".join(parts) + ";" + mix,
        "-map",
        "[out]",
        "-c:a",
        "pcm_s16le",
        "-ar",
        str(AUDIO_RATE),
        "-ac",
        "2",
        str(voice_path),
    ]
    _exec(args)

    # --- 音效轨 ---
    sfx_tracks: list[Path] = []
    for event in timeline.sfx_events:
        resolved = _resolve_audio(root, event.audio_relpath)
        if resolved is not None:
            sfx_tracks.append(resolved)
    if sfx_tracks:
        args = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
        parts = []
        labels = []
        cursor = 0
        cursor_inputs: list[tuple[int, int]] = []
        for index, event in enumerate(timeline.sfx_events):
            resolved = _resolve_audio(root, event.audio_relpath)
            if resolved is None:
                continue
            args += ["-i", str(resolved)]
            delay = int(event.at_ms)
            parts.append(
                f"[{index}:a]{_AUDIO_FORMAT},volume={float(event.gain_db):.1f}dB,"
                f"adelay={delay}|{delay}[s{index}]"
            )
            labels.append(f"s{index}")
            cursor_inputs.append((index, delay))
        if labels:
            mix = build_audio_mix_filters([], labels, [], total_ms=total_ms)["sfx_amix"]
            args += [
                "-filter_complex",
                ";".join(parts) + ";" + mix,
                "-map",
                "[out]",
                "-c:a",
                "pcm_s16le",
                "-ar",
                str(AUDIO_RATE),
                "-ac",
                "2",
                str(sfx_path),
            ]
            _exec(args)

    # --- 双声场 BGM ---
    have_bgm = False
    if timeline.bgm_segments:
        args = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
        parts = []
        labels = []
        for index, segment in enumerate(timeline.bgm_segments):
            bgm_file = _resolve_audio(root, segment.bgm_relpath)
            if bgm_file is None:
                continue
            args += ["-i", str(bgm_file)]
            start_s = max(0.0, segment.start_ms / 1000.0)
            dur_s = max(0.05, (segment.end_ms - segment.start_ms) / 1000.0)
            fade_in = min(dur_s, max(0.0, segment.fade_in_ms / 1000.0))
            fade_out = min(dur_s, max(0.0, segment.fade_out_ms / 1000.0))
            out_start = max(0.0, dur_s - fade_out)
            chain = (
                f"[{index}:a]{_AUDIO_FORMAT},apad,atrim=0:{dur_s:.3f},"
                f"afade=t=in:st=0:d={fade_in:.3f},"
                f"afade=t=out:st={out_start:.3f}:d={fade_out:.3f},"
                f"volume={float(segment.target_gain_db):.1f}dB,"
                f"adelay={int(segment.start_ms)}|{int(segment.start_ms)}[b{index}]"
            )
            parts.append(chain)
            labels.append(f"b{index}")
        if labels:
            mix = build_audio_mix_filters([], [], labels, total_ms=total_ms)["bgm_amix"]
            args += [
                "-filter_complex",
                ";".join(parts) + ";" + mix,
                "-map",
                "[out]",
                "-c:a",
                "pcm_s16le",
                "-ar",
                str(AUDIO_RATE),
                "-ac",
                "2",
                str(bgm_path),
            ]
            _exec(args)
            have_bgm = True

    # --- sidechaincompress：人声闪避 BGM ---
    bgm_source: Path | None = None
    if have_bgm and bgm_path.is_file():
        ducked = work_dir / "bgm_ducked.wav"
        chain = (
            f"[0:a]{_AUDIO_FORMAT}[m];"
            f"[1:a]{_AUDIO_FORMAT}[s];"
            f"[m][s]sidechaincompress=threshold={DUCK_THRESHOLD}:ratio={DUCK_RATIO}:"
            f"attack={DUCK_ATTACK_MS}:release={DUCK_RELEASE_MS}[out]"
        )
        _exec(
            [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(bgm_path),
                "-i",
                str(voice_path),
                "-filter_complex",
                chain,
                "-map",
                "[out]",
                "-c:a",
                "pcm_s16le",
                "-ar",
                str(AUDIO_RATE),
                "-ac",
                "2",
                str(ducked),
            ]
        )
        bgm_source = ducked

    # --- 总线 amix + 限幅 ---
    args = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", str(voice_path)]
    labels = ["0:a"]
    index = 1
    if sfx_path.is_file():
        args += ["-i", str(sfx_path)]
        labels.append(f"{index}:a")
        index += 1
    if bgm_source is not None:
        args += ["-i", str(bgm_source)]
        labels.append(f"{index}:a")
        index += 1
    mix_chain = (
        "".join(f"[{label}]" for label in labels)
        + f"amix=inputs={len(labels)}:duration=first:normalize=0,"
        + f"alimiter=limit={MASTER_LIMIT}:attack=5:release=60,"
        + f"apad,atrim=0:{total_s:.3f}[out]"
    )
    args += [
        "-filter_complex",
        mix_chain,
        "-map",
        "[out]",
        "-c:a",
        "pcm_s16le",
        "-ar",
        str(AUDIO_RATE),
        "-ac",
        "2",
        str(pre_master),
    ]
    _exec(args)

    if draft:
        shutil.copyfile(pre_master, master)
        return master

    # --- 两遍 loudnorm（终版）---
    ll_filter = _loudnorm_filter()
    try:
        proc = _bool_run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-nostats",
                "-i",
                str(pre_master),
                "-af",
                f"{ll_filter}:print_format=json",
                "-f",
                "null",
                "-",
            ]
        )
        measured = _parse_loudnorm_json(getattr(proc, "stderr", "") or "")
    except (OSError, subprocess.SubprocessError):
        measured = None

    if measured is not None:
        pass2_filter = _loudnorm_filter(measured)
    else:
        pass2_filter = _loudnorm_filter()
    _exec(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(pre_master),
            "-af",
            pass2_filter,
            "-ar",
            str(AUDIO_RATE),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(master),
        ]
    )
    return master


# ---------------------------------------------------------------------------
# 终版成片入口
# ---------------------------------------------------------------------------


def render_project(
    series_root: str | Path,
    project_id: str,
    *,
    draft: bool = False,
    force: bool = False,
    ffmpeg_bin: str = "ffmpeg",
) -> RenderResult:
    """渲染一个项目的成片。``draft=True`` 为红灯快审路径。"""
    root = Path(series_root).expanduser().resolve()
    project = load_project(root, project_id)
    script = load_script(root, project_id)

    # ---- 合规门禁（必须在任何 ffmpeg 调用之前）----
    # 门禁以实时重算的内容哈希为准，绝不信任 script.json 里静态的旧 hash 字段。
    live_hash = compute_script_content_hash(script)
    if not draft:
        try:
            report = load_compliance_report(root, project_id)
        except FileNotFoundError as exc:
            raise ComplianceBlockedError([]) from exc
        assert_export_allowed(report, live_hash)

    timeline = load_timeline(root, project_id)
    if timeline.script_content_hash != live_hash:
        raise StaleComplianceReportError(timeline.script_content_hash, live_hash)
    cfg = render_config(draft)
    project_root = project_root_for(root, project_id)
    cache_dir = root / SEGMENT_CACHE_RELDIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    work_dir = project_root / "06_render"
    subs_dir = work_dir / "subs"
    works_dir = work_dir / "work"
    subs_dir.mkdir(parents=True, exist_ok=True)
    works_dir.mkdir(parents=True, exist_ok=True)

    libass = probe_libass(ffmpeg_bin)

    # ---- 逐拍段渲染（内容寻址缓存）----
    segment_paths: list[Path] = []
    hits = misses = 0
    beats = timeline.beats
    for index, beat in enumerate(beats):
        next_start = beats[index + 1].start_ms if index + 1 < len(beats) else timeline.total_duration_ms
        seg_ms = max(1, next_start - beat.start_ms)
        beat_dur_ms = max(1, beat.end_ms - beat.start_ms)
        visual_path = root / beat.visual_relpath
        if not visual_path.is_file():
            raise RenderError(f"找不到视觉素材：{beat.visual_relpath}")
        visual_sha = hashlib.sha256(visual_path.read_bytes()).hexdigest()
        key = segment_cache_key(
            visual_sha256=visual_sha,
            duration_ms=seg_ms,
            subtitle_text=beat.subtitle_text,
            width=cfg.width,
            height=cfg.height,
            fps=cfg.fps,
            visual_kind=beat.visual_kind,
        )
        seg_path = cache_dir / f"{key}.mp4"
        if seg_path.is_file() and not force:
            hits += 1
        else:
            misses += 1
            subtitle_mode, subtitle_path = _prepare_subtitle_asset(
                beat,
                cfg=cfg,
                libass=libass,
                subs_dir=subs_dir,
                beat_duration_ms=beat_dur_ms,
                key=f"{key}",
            )
            _render_segment(
                visual_path,
                seg_path,
                visual_kind=beat.visual_kind,
                cfg=cfg,
                subtitle_mode=subtitle_mode,
                subtitle_path=subtitle_path,
                subtitle_end_s=beat_dur_ms / 1000.0,
                duration_ms=seg_ms,
                ffmpeg_bin=ffmpeg_bin,
            )
        segment_paths.append(seg_path)

    # ---- 视频拼接（concat demuxer，无损）----
    video_path = work_dir / "video.mp4"
    _concat_segments(segment_paths, work_dir, video_path)

    # ---- 音频混音 + 母带 ----
    master_path = _mix_audio(root, timeline, works_dir, draft=draft, ffmpeg_bin=ffmpeg_bin)

    # ---- 最终 mux ----
    output_relpath = DRAFT_OUTPUT_RELPATH if draft else FINAL_OUTPUT_RELPATH
    output_path = project_root / output_relpath
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _exec(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-i",
            str(master_path),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    )
    if not output_path.is_file():
        raise RenderError(f"成片未产出：{output_relpath}")

    return RenderResult(
        mode=cfg.mode,
        output_relpath=output_relpath,
        output_path=output_path,
        width=cfg.width,
        height=cfg.height,
        fps=cfg.fps,
        duration_ms=timeline.total_duration_ms,
        segment_cache_hits=hits,
        segment_cache_misses=misses,
    )
