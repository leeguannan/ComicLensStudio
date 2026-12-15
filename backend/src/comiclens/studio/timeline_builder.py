"""16:9 global timeline assembly with dual-scene BGM planning (ComicLens M3-T4).

Builds the ``RenderTimeline`` consumed by the native FFmpeg renderer:

* relative-path discipline — ``visual_relpath`` / ``tts_audio_relpath`` are
  relative to ``series_root``; visual cards live under
  ``projects/{project_id}/03_visuals/cards/...``;
* rhythm gaps — same-scene adjacent beats 180 ms, ``analysis_dry ⇄ drama_clip``
  scene switches 380 ms, 500 ms ending silence;
* dual-scene BGM segments — consecutive same-``audio_scene`` beats merge into one
  ``BgmSegment`` (``analysis_dry`` → -22.0 dB / 600 ms fades,
  ``drama_clip`` → -16.0 dB / 450→600 ms fades); missing BGM files simply
  yield an empty segment list (renderer skips the BGM track silently);
* transition + inline SFX placement — a transition SFX fires 120 ms before each
  scene switch; inline ``[sfx:...]`` anchors land at ``beat.start_ms + offset_ms``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..core.io_utils import write_json_atomic
from ..core.panel_resolver import PanelResolver
from ..core.schemas import RenderTimeline, TimelineBeatEntry
from .project_store import load_project, load_script

__all__ = [
    "TimelineBuildError",
    "SFX_KEY_MAP",
    "build_timeline",
    "TIMELINE_RELPATH",
    "SAME_SCENE_GAP_MS",
    "SCENE_SWITCH_GAP_MS",
    "ENDING_SILENCE_MS",
]

TIMELINE_RELPATH = "04_timeline/timeline.json"

SAME_SCENE_GAP_MS = 180
SCENE_SWITCH_GAP_MS = 380
ENDING_SILENCE_MS = 500

#: 声场切换转场音效映射（键 → assets/sfx 相对路径）。
SFX_KEY_MAP: dict[str, str] = {
    "whoosh": "assets/sfx/whoosh.wav",
    "page_turn": "assets/sfx/page_turn.wav",
    "tension_riser": "assets/sfx/tension_riser.wav",
    "deep_impact": "assets/sfx/deep_impact.wav",
    "slap": "assets/sfx/slap.wav",
    "sparkle_ding": "assets/sfx/sparkle_ding.wav",
}
DEFAULT_TRANSITION_SFX = "whoosh"

#: 各声场 BGM 目标增益与淡入淡出（毫秒）。
SCENE_BGM_PROFILE: dict[str, tuple[float, int, int]] = {
    "analysis_dry": (-22.0, 600, 600),
    "drama_clip": (-16.0, 450, 600),
}


class TimelineBuildError(RuntimeError):
    """时间轴组装失败。"""


def _bgm_relpath(value: str | Path | None, series_root: Path) -> str | None:
    """把用户给的 BGM 引用归一成相对 series_root 的路径；无效返回 None。"""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    raw = raw.replace("\\", "/")
    if raw.startswith("/") or raw.startswith("~") or (len(raw) > 1 and raw[1] == ":"):
        raise TimelineBuildError(f"BGM 路径禁止绝对路径：{raw!r}")
    path = Path(raw)
    if not path.is_absolute():
        candidate = series_root / raw
    else:  # pragma: no cover - 上面已拦截
        candidate = path
    if not candidate.is_file():
        return None
    try:
        return str(candidate.relative_to(series_root).as_posix())
    except ValueError:
        return raw


def build_timeline(
    series_root: str | Path,
    project_id: str,
    tts_manifest: Any,
    *,
    bgm_config: Mapping[str, str | Path] | None = None,
) -> RenderTimeline:
    """组装 ``RenderTimeline`` 并原子保存 ``04_timeline/timeline.json``。"""
    root = Path(series_root).expanduser().resolve()
    project = load_project(root, project_id)
    script = load_script(root, project_id)
    resolver = PanelResolver(root)

    manifest_entries = {
        entry.beat_id: entry for entry in getattr(tts_manifest, "entries", [])
    }
    durations: dict[str, int] = {}
    fingerprints: dict[str, str] = {}
    sfx_anchors: dict[str, list[tuple[str, int]]] = {}
    for entry in manifest_entries.values():
        durations[entry.beat_id] = int(entry.duration_ms)
        fingerprints[entry.beat_id] = str(getattr(entry, "fingerprint", "") or "")
        sfx_anchors[entry.beat_id] = [(a.sfx_key, a.offset_ms) for a in entry.sfx_anchors]

    beats: list[TimelineBeatEntry] = []
    sfx_events: list[dict[str, Any]] = []
    bgm_segments: list[dict[str, Any]] = []

    cursor_ms = 0
    previous_scene: str | None = None
    scene_runs: list[tuple[str, int, int]] = []  # (audio_scene, start_ms, end_ms)

    for index, beat in enumerate(script.beats):
        if previous_scene is not None:
            gap = SCENE_SWITCH_GAP_MS if beat.audio_scene != previous_scene else SAME_SCENE_GAP_MS
            cursor_ms += gap
            if beat.audio_scene != previous_scene:
                # 声场切换：在切换点前 120ms 插转场音效。
                at_ms = max(0, cursor_ms - 120)
                sfx_key = DEFAULT_TRANSITION_SFX
                sfx_events.append(
                    {
                        "sfx_key": sfx_key,
                        "audio_relpath": SFX_KEY_MAP[sfx_key],
                        "at_ms": at_ms,
                        "gain_db": -6.0,
                        "_kind": "transition",
                    }
                )
        previous_scene = beat.audio_scene

        manifest_entry = manifest_entries.get(beat.beat_id)
        if manifest_entry is None:
            raise TimelineBuildError(f"TTS manifest 缺少拍 {beat.beat_id} 的音频条目")
        duration_ms = int(manifest_entry.duration_ms)
        if duration_ms <= 0:
            raise TimelineBuildError(f"TTS manifest 中拍 {beat.beat_id} 的时长非法：{duration_ms}")
        start_ms = cursor_ms
        end_ms = start_ms + max(1, duration_ms)

        if beat.visual.kind == "raw_panel":
            panel_key = beat.visual.panel_keys[0] if beat.visual.panel_keys else ""
            record = resolver.resolve_record(panel_key) if panel_key else None
            visual_relpath = record.image_relpath if record is not None else ""
            if not visual_relpath:
                raise TimelineBuildError(f"拍 {beat.beat_id} 的 raw_panel 无法解析视觉路径：{panel_key!r}")
        else:
            rendered_relpath = str(beat.visual.rendered_card_relpath or "").strip()
            if not rendered_relpath:
                raise TimelineBuildError(
                    f"拍 {beat.beat_id} 缺少 rendered_card_relpath（视觉卡未渲染）"
                )
            if (
                rendered_relpath.startswith("/")
                or rendered_relpath.startswith("~")
                or (len(rendered_relpath) > 1 and rendered_relpath[1] == ":")
                or Path(rendered_relpath).is_absolute()
            ):
                raise TimelineBuildError(
                    f"拍 {beat.beat_id} 的 rendered_card_relpath 禁止绝对路径：{rendered_relpath!r}"
                )
            visual_relpath = f"projects/{project_id}/{rendered_relpath}"

        fingerprint = fingerprints.get(beat.beat_id, "")
        if not fingerprint:
            raise TimelineBuildError(f"拍 {beat.beat_id} 缺少 TTS 缓存指纹")

        entry = TimelineBeatEntry(
            beat_id=beat.beat_id,
            start_ms=start_ms,
            end_ms=end_ms,
            audio_scene=beat.audio_scene,
            visual_relpath=visual_relpath,
            visual_kind=beat.visual.kind,
            tts_audio_relpath=f"_global_cache/tts/{fingerprint}.wav",
            subtitle_text=beat.narration_text,
        )
        beats.append(entry)
        cursor_ms = end_ms

        # 拍内内联音效落位：beat.start_ms + offset_ms。
        for sfx_key, offset_ms in sfx_anchors.get(beat.beat_id, []):
            sfx_events.append(
                {
                    "sfx_key": sfx_key,
                    "audio_relpath": SFX_KEY_MAP.get(sfx_key, f"assets/sfx/{sfx_key}.wav"),
                    "at_ms": max(0, start_ms + int(offset_ms)),
                    "gain_db": -6.0,
                    "_kind": "inline",
                }
            )

        if scene_runs and scene_runs[-1][0] == beat.audio_scene:
            scene_runs[-1][2] = end_ms
        else:
            scene_runs.append([beat.audio_scene, start_ms, end_ms])

    total_duration_ms = cursor_ms + ENDING_SILENCE_MS

    # 双声场 BGM 分段（仅在配置了有效 BGM 文件时生成）。
    analysis_bgm = _bgm_relpath((bgm_config or {}).get("analysis_dry"), root)
    drama_bgm = _bgm_relpath((bgm_config or {}).get("drama_clip"), root)
    for scene, start_ms, end_ms in scene_runs:
        bgm_relpath = analysis_bgm if scene == "analysis_dry" else drama_bgm
        if bgm_relpath is None:
            continue
        target_gain, fade_in, fade_out = SCENE_BGM_PROFILE[scene]
        bgm_segments.append(
            {
                "segment_id": f"bgm_{len(bgm_segments) + 1:03d}",
                "audio_scene": scene,
                "bgm_relpath": bgm_relpath,
                "start_ms": int(start_ms),
                "end_ms": int(max(end_ms, start_ms + 1)),
                "target_gain_db": target_gain,
                "fade_in_ms": fade_in,
                "fade_out_ms": fade_out,
            }
        )

    # 内联/转场音效统一落位（去掉内部标记字段）。
    from ..core.schemas import SfxPlacement

    sfx_placements: list[SfxPlacement] = []
    for event in sfx_events:
        sfx_placements.append(
            SfxPlacement(
                sfx_key=str(event["sfx_key"]),
                audio_relpath=str(event["audio_relpath"]),
                at_ms=int(event["at_ms"]),
                gain_db=float(event.get("gain_db", -6.0)),
            )
        )
    sfx_placements.sort(key=lambda item: item.at_ms)

    timeline = RenderTimeline(
        schema_version="1.0",
        project_id=project_id,
        script_content_hash=script.script_content_hash,
        width=1920,
        height=1080,
        fps=30,
        total_duration_ms=total_duration_ms,
        beats=beats,
        bgm_segments=bgm_segments,
        sfx_events=sfx_placements,
    )

    from .project_store import project_root_for

    project_root = project_root_for(root, project_id)
    (project_root / "04_timeline").mkdir(parents=True, exist_ok=True)
    write_json_atomic(project_root / TIMELINE_RELPATH, timeline.model_dump(mode="json"))
    return timeline


def load_timeline(series_root: str | Path, project_id: str) -> RenderTimeline:
    """读取已保存的时间轴。"""
    from ..core.schemas import RenderTimeline as _RenderTimeline
    from .project_store import project_root_for

    root = Path(series_root).expanduser().resolve()
    path = project_root_for(root, project_id) / TIMELINE_RELPATH
    if not path.is_file():
        raise TimelineBuildError(f"找不到时间轴：{path.name}")
    import json

    return _RenderTimeline.model_validate(json.loads(path.read_text(encoding="utf-8")))
