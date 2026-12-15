"""M3-T5: native FFmpeg renderer, compliance gating and segment caching."""

from __future__ import annotations

import io
import json
import math
import wave
from pathlib import Path
from typing import Any

import pytest

from comiclens.core.schemas import (
    ProjectScript,
    RenderTimeline,
    ScriptBeat,
    VisualDirective,
    compute_tts_cache_fingerprint,
)
from comiclens.studio import renderer as renderer_mod
from comiclens.studio.compliance import (
    ComplianceBlockedError,
    ComplianceGuard,
    StaleComplianceReportError,
)
from comiclens.studio.project_store import (
    compute_script_content_hash,
    init_project,
    load_compliance_report,
    load_script,
    project_root_for,
    save_compliance_report,
    save_script,
)
from comiclens.studio.renderer import (
    FINAL_HEIGHT,
    FINAL_WIDTH,
    DRAFT_HEIGHT,
    DRAFT_WIDTH,
    RenderResult,
    build_audio_mix_filters,
    build_visual_filter,
    probe_libass,
    render_config,
    render_project,
    segment_cache_key,
)
from comiclens.studio.timeline_builder import build_timeline
from comiclens.studio.visual_cards import render_project_visual_cards


# ---------------------------------------------------------------------------
# 合成素材
# ---------------------------------------------------------------------------


def _sine_wav(duration_ms: int, *, freq: float = 440.0, sample_rate: int = 32000) -> bytes:
    frames = int(sample_rate * duration_ms / 1000)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        for i in range(frames):
            value = int(12000 * math.sin(2 * math.pi * freq * i / sample_rate))
            handle.writeframesraw(value.to_bytes(2, "little", signed=True))
    return buf.getvalue()


def _make_corpus(series_root: Path, *, episodes: int = 2, panels: int = 10) -> None:
    from PIL import Image

    corpus = series_root / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    (corpus / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "s1",
                "series_title": "渲染测试",
                "source_platform": "local",
                "source_url": "",
                "source_language": "zh",
                "episodes": [
                    {"episode_no": n, "title": f"第{n}话", "source_url": "",
                     "published_date": "", "is_locked": False,
                     "ingested_stages": ["s1_raw", "s2_panels", "s3_vision"]}
                    for n in range(1, episodes + 1)
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for number in range(1, episodes + 1):
        episode_dir = corpus / "episodes" / f"ep_{number:03d}"
        (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)
        (episode_dir / "03_vision").mkdir(parents=True, exist_ok=True)
        panels_payload, vision_payload = [], []
        for index in range(1, panels + 1):
            key = f"ep{number:03d}:p_{index:03d}"
            image = Image.new("RGB", (400, 600), ((number * 60) % 255, (index * 25) % 255, 90))
            image.save(episode_dir / "02_panels" / f"p_{index:03d}.png")
            sha = (f"{number:03d}{index:03d}" * 20)[:64]
            panels_payload.append(
                {
                    "panel_key": key,
                    "episode_no": number,
                    "panel_index": index,
                    "image_relpath": f"corpus/episodes/ep_{number:03d}/02_panels/p_{index:03d}.png",
                    "width": 400,
                    "height": 600,
                    "content_sha256": sha,
                    "is_blank": False,
                    "is_ultra_thin": False,
                    "is_blacklisted": False,
                }
            )
            vision_payload.append(
                {
                    "panel_key": key,
                    "content_sha256": sha,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "scene_summary": f"第{number}话第{index}格：雨夜对峙。",
                    "characters_visible": ["林夏"],
                    "dramatic_score": 2,
                    "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
                    "dialogues": [],
                    "untranslated_warnings": [],
                }
            )
        (episode_dir / "02_panels" / "panels.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": "s1",
                    "episode_no": number,
                    "total_panels": panels,
                    "valid_panel_count": panels,
                    "panels": panels_payload,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (episode_dir / "03_vision" / "vision.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": "s1",
                    "episode_no": number,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "panels": vision_payload,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


def _green_payload() -> dict[str, Any]:
    """3 拍绿灯剧本：旁白字数占比高、卡片时长占比高、未引用结局禁区格。"""
    return {
        "schema_version": "1.0",
        "project_id": "proj_r",
        "mode": "deep_commentary",
        "selected_title": "雨夜追踪：深度漫评",
        "beats": [
            {
                "beat_id": "b1", "section_id": "s1", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "旁白",
                "narration_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制。",
                "tts_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "title_card", "panel_keys": [],
                           "card_headline": "构图即态度", "card_subtext": "雨夜追踪深度漫评"},
                "estimated_duration_ms": 3000,
            },
            {
                "beat_id": "b2", "section_id": "s1", "track": "clip_dialogue",
                "audio_scene": "drama_clip", "speaker": "林夏",
                "narration_text": "她的这句台词信息量极大。",
                "tts_text": "她的这句台词信息量极大。[sfx:whoosh]",
                "emotion": "sad", "emotion_instruction": "低声说",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_003"],
                           "card_headline": "", "card_subtext": ""},
                "estimated_duration_ms": 2500,
            },
            {
                "beat_id": "b3", "section_id": "s2", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "旁白",
                "narration_text": "对比上一话，节奏明显收紧了，这是作者刻意为之。",
                "tts_text": "对比上一话，节奏明显收紧了，这是作者刻意为之。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep001:p_004"],
                           "card_headline": "红圈批注", "card_subtext": "注意她握刀的手",
                           "annotation_bbox": [0.2, 0.3, 0.8, 0.7]},
                "estimated_duration_ms": 3000,
            },
        ],
    }


def _red_payload() -> dict[str, Any]:
    payload = _green_payload()
    # 把 commentary 拍改成短句、长 raw_panel 拍 → commentary_char_ratio 红灯。
    payload["beats"][0]["narration_text"] = "这一格构图很紧张，镜头语言克制而有力。"
    payload["beats"][0]["tts_text"] = "这一格构图很紧张，镜头语言克制而有力。"
    payload["beats"][2]["narration_text"] = "这里直接放原画，不做批注。"
    payload["beats"][2]["tts_text"] = "这里直接放原画，不做批注。"
    payload["beats"][2]["visual"] = {"kind": "raw_panel", "panel_keys": ["ep002:p_002"],
                                     "card_headline": "", "card_subtext": ""}
    return payload


class FakeManifest:
    def __init__(self, payload: dict[str, Any], root: Path, *, duration_ms: int = 2500) -> None:
        entries = []
        script = ProjectScript.model_validate({**payload, "script_content_hash": ""})
        for beat in script.beats:
            fp = compute_tts_cache_fingerprint(
                model="speech-2.8-hd",
                voice_id="Chinese (Mandarin)_Radio_Host",
                tts_text=beat.tts_text,
                emotion=beat.emotion,
                emotion_instruction=beat.emotion_instruction,
                sound_effect=beat.sound_effect,
                speed=beat.speed,
                pitch=0,
                language="zh-CN",
            )
            wav_path = root / "_global_cache" / "tts" / f"{fp}.wav"
            wav_path.parent.mkdir(parents=True, exist_ok=True)
            if not wav_path.is_file():
                wav_path.write_bytes(_sine_wav(duration_ms))
            anchors = []
            if "[sfx:whoosh]" in beat.tts_text:
                anchors.append(type("A", (), {"sfx_key": "whoosh", "offset_ms": 900})())
            entries.append(
                type(
                    "E",
                    (),
                    {
                        "beat_id": beat.beat_id,
                        "duration_ms": duration_ms,
                        "fingerprint": fp,
                        "wav_relpath": f"_global_cache/tts/{fp}.wav",
                        "voice_id": "Chinese (Mandarin)_Radio_Host",
                        "sfx_anchors": anchors,
                        "cache_hit": True,
                    },
                )()
            )
        self.entries = entries


def _setup_project(
    tmp_path: Path,
    *,
    red: bool = False,
    override: bool = False,
    write_report: bool = True,
    stale: bool = False,
) -> tuple[Path, str]:
    root = tmp_path / "series"
    payload = _red_payload() if red else _green_payload()
    project_id = payload["project_id"]
    _make_corpus(root)
    init_project(root, series_id="s1", project_id=project_id, source_episodes=[1, 2])
    script = ProjectScript.model_validate({**payload, "script_content_hash": ""})
    script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
    save_script(root, project_id, script)

    render_project_visual_cards(root, project_id)
    script = load_script(root, project_id)
    # 回填 rendered_card_relpath 不改变 script_content_hash（派生字段不参与指纹）。
    assert compute_script_content_hash(script) == script.script_content_hash
    manifest = FakeManifest(payload, root)

    # 合成 BGM 与音效资产（真实可播放 WAV）
    bgm_dir = root / "assets" / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    (bgm_dir / "analysis.wav").write_bytes(_sine_wav(8000, freq=220.0))
    (bgm_dir / "drama.wav").write_bytes(_sine_wav(8000, freq=330.0))
    timeline = build_timeline(
        root,
        project_id,
        manifest,
        bgm_config={"analysis_dry": "assets/bgm/analysis.wav", "drama_clip": "assets/bgm/drama.wav"},
    )

    report = ComplianceGuard(root, project_id).evaluate(script)
    if red and not report.all_passed:
        pass
    if red and not report.all_passed and override:
        report = report.model_copy(update={"manual_override": True, "override_reason": "人工确认画面引用合理"})
    if stale and report.script_content_hash:
        report = report.model_copy(update={"script_content_hash": "0" * 64})
    if write_report:
        save_compliance_report(root, project_id, report)
    else:
        (project_root_for(root, project_id) / "02_script" / "compliance_report.json").unlink(missing_ok=True)
    return root, project_id


class FakeRun:
    """记录所有 ffmpeg 调用并在末位输出参数处生成占位文件。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._seq = 0

    def __call__(self, args, *, capture: bool = False, timeout_s: float = 900.0):
        argv = [str(a) for a in args]
        self.calls.append(argv)
        cls = type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})
        if capture:
            return cls()
        if argv and argv[0].endswith("ffmpeg"):
            target = argv[-1]
            if target != "-":
                path = Path(target)
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    path.write_bytes(b"fake-" + f"{self._seq}".encode())
                    self._seq += 1
        return cls()

    def segment_renders(self) -> int:
        count = 0
        for argv in self.calls:
            joined = " ".join(argv)
            if "-c:v" in argv and "libx264" in argv and "-an" in argv:
                count += 1
            elif "libx264" in joined and "ultrafast" in joined and "-frames:v" in argv:
                count += 1
        return count


@pytest.fixture(autouse=True)
def _no_libass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(renderer_mod, "probe_libass", lambda *a, **k: False)


# ---------------------------------------------------------------------------
# 1. 门禁
# ---------------------------------------------------------------------------


def test_final_blocked_on_red_without_override_and_zero_ffmpeg_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, pid = _setup_project(tmp_path, red=True)
    report = load_compliance_report(root, pid)
    assert report.all_passed is False and report.manual_override is False

    fake = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake)
    with pytest.raises(ComplianceBlockedError):
        render_project(root, pid, draft=False)
    assert fake.calls == []


def test_draft_allowed_on_red_and_final_override_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, pid = _setup_project(tmp_path, red=True, override=True)
    fake = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake)

    draft_result = render_project(root, pid, draft=True)
    assert isinstance(draft_result, RenderResult)
    assert draft_result.mode == "draft"
    assert draft_result.output_relpath == "05_out/draft.mp4"
    assert draft_result.width == DRAFT_WIDTH and draft_result.height == DRAFT_HEIGHT
    assert draft_result.fps == 15

    final_result = render_project(root, pid, draft=False)
    assert final_result.mode == "final"
    assert final_result.output_relpath == "05_out/final.mp4"
    assert final_result.width == FINAL_WIDTH and final_result.height == FINAL_HEIGHT
    assert final_result.fps == 30


def test_final_tampered_script_json_blocks_with_live_hash_before_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3-HOTFIX: 篡改 script.json（即使保留旧 script_content_hash 字段）必须被实时哈希阻断。"""
    root, pid = _setup_project(tmp_path)
    script_path = project_root_for(root, pid) / "02_script" / "script.json"
    raw = json.loads(script_path.read_text(encoding="utf-8"))
    # 篡改 narration_text 但保留原 hash 字段，模拟「只改内容不刷新哈希」的绕过。
    raw["beats"][0]["narration_text"] = "被篡改后的字幕文本，旧哈希字段仍在。"
    raw["beats"][0]["tts_text"] = "被篡改后的字幕文本，旧哈希字段仍在。"
    script_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    fake = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake)
    with pytest.raises(StaleComplianceReportError):
        render_project(root, pid, draft=False)
    assert fake.calls == []


def test_final_stale_report_raises_before_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, pid = _setup_project(tmp_path, stale=True)
    fake = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake)
    with pytest.raises(StaleComplianceReportError):
        render_project(root, pid, draft=False)
    assert fake.calls == []


def test_final_missing_report_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, pid = _setup_project(tmp_path, write_report=False)
    fake = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake)
    with pytest.raises(ComplianceBlockedError):
        render_project(root, pid, draft=False)
    assert fake.calls == []


# ---------------------------------------------------------------------------
# 2. 滤镜参数
# ---------------------------------------------------------------------------


def test_filter_params_final_and_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, pid = _setup_project(tmp_path)
    fake = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake)

    render_project(root, pid, draft=False)
    final_blob = "\n".join(" ".join(call) for call in fake.calls)
    assert "sidechaincompress" in final_blob
    assert "afade" in final_blob
    assert "loudnorm" in final_blob
    assert "1920" in final_blob and "1080" in final_blob
    assert "ultrafast" not in final_blob

    fake2 = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake2)
    render_project(root, pid, draft=True)
    draft_blob = "\n".join(" ".join(call) for call in fake2.calls)
    assert "960" in draft_blob and "540" in draft_blob
    assert "ultrafast" in draft_blob
    assert "loudnorm" not in draft_blob


def test_visual_filter_helpers() -> None:
    final_cfg = render_config(False)
    draft_cfg = render_config(True)
    chain, needs_sub = build_visual_filter("raw_panel", final_cfg)
    assert needs_sub is True and "1360:900" in chain and "1920" in chain
    assert "overlay=0:0" in chain
    chain_card, _ = build_visual_filter("title_card", draft_cfg)
    assert "960:540" in chain_card
    # 字幕走 ASS 时无需额外输入
    chain_ass, needs_sub_ass = build_visual_filter(
        "title_card", final_cfg, subtitle_mode="ass", subtitle_path=Path("a.ass")
    )
    assert needs_sub_ass is False and "ass=" in chain_ass
    # 三路混音辅助函数
    mix = build_audio_mix_filters(["v0"], ["s0"], ["b0"], total_ms=1000)
    assert set(mix) == {"voice_amix", "sfx_amix", "bgm_amix"}
    assert "alimiter" in mix["voice_amix"]


def test_segment_cache_key_changes_with_any_field() -> None:
    base = segment_cache_key(
        visual_sha256="a" * 64,
        duration_ms=1000,
        subtitle_text="文本",
        width=1920,
        height=1080,
        fps=30,
        visual_kind="raw_panel",
    )
    assert len(base) == 32
    changed = segment_cache_key(
        visual_sha256="b" * 64,
        duration_ms=1000,
        subtitle_text="文本",
        width=1920,
        height=1080,
        fps=30,
        visual_kind="raw_panel",
    )
    assert changed != base


def test_probe_libass_parses_filter_list(monkeypatch: pytest.MonkeyPatch) -> None:
    class P:
        returncode = 0
        stdout = " ... ass               V->V       Render ASS subtitles\n"
        stderr = ""

    monkeypatch.setattr(renderer_mod, "_bool_run", lambda args: P())
    assert probe_libass("fake-ffmpeg", fresh=True) is True


# ---------------------------------------------------------------------------
# 3. 段缓存
# ---------------------------------------------------------------------------


def test_segment_cache_hit_and_single_beat_rerender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, pid = _setup_project(tmp_path)
    fake = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake)

    first = render_project(root, pid, draft=True)
    assert first.segment_cache_misses == 3 and first.segment_cache_hits == 0
    first_renders = fake.segment_renders()
    assert first_renders == 3

    fake2 = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake2)
    second = render_project(root, pid, draft=True)
    assert second.segment_cache_hits == 3 and second.segment_cache_misses == 0
    assert fake2.segment_renders() == 0

    # 仅修改 1 拍字幕 → 仅该拍重新编码
    timeline_path = project_root_for(root, pid) / "04_timeline" / "timeline.json"
    data = json.loads(timeline_path.read_text(encoding="utf-8"))
    data["beats"][0]["subtitle_text"] = "这是一条修改过的字幕文本。"
    timeline_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    fake3 = FakeRun()
    monkeypatch.setattr(renderer_mod, "run_ffmpeg", fake3)
    third = render_project(root, pid, draft=True)
    assert third.segment_cache_hits == 2 and third.segment_cache_misses == 1
    assert fake3.segment_renders() == 1


# ---------------------------------------------------------------------------
# 4. 真实 FFmpeg（@pytest.mark.slow）
# ---------------------------------------------------------------------------


def _ffmpeg_available() -> bool:
    import shutil as _shutil

    return bool(_shutil.which("ffmpeg") and _shutil.which("ffprobe"))


def _ffprobe(path: Path) -> dict[str, Any]:
    import subprocess

    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_streams", "-show_format",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.slow
@pytest.mark.skipif(not _ffmpeg_available(), reason="本机无 ffmpeg/ffprobe")
def test_real_ffmpeg_draft_and_final_probe(tmp_path: Path) -> None:
    root, pid = _setup_project(tmp_path)
    draft_result = render_project(root, pid, draft=True)
    final_result = render_project(root, pid, draft=False)

    assert draft_result.output_path.is_file()
    assert final_result.output_path.is_file()

    draft_info = _ffprobe(draft_result.output_path)
    final_info = _ffprobe(final_result.output_path)

    draft_v = next(s for s in draft_info["streams"] if s["codec_type"] == "video")
    final_v = next(s for s in final_info["streams"] if s["codec_type"] == "video")
    assert (draft_v["width"], draft_v["height"]) == (960, 540)
    assert (final_v["width"], final_v["height"]) == (1920, 1080)
    assert draft_v["codec_name"] == "h264" and final_v["codec_name"] == "h264"

    for info in (draft_info, final_info):
        audio_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        assert audio_streams, "必须含音频流"
        assert audio_streams[0]["codec_name"] == "aac"
        duration = float(info["format"]["duration"])
        expected = final_result.duration_ms / 1000.0
        assert abs(duration - expected) < 0.3, f"时长不匹配：{duration} vs {expected}"

    # 段缓存：二次同配置渲染命中全部段
    again = render_project(root, pid, draft=True)
    assert again.segment_cache_hits == 3 and again.segment_cache_misses == 0
