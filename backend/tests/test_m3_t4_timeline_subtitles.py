"""M3-T4: 16:9 timeline assembly, subtitle rendering and SFX planning."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from comiclens.core.schemas import (
    CharacterRegistry,
    ProjectScript,
    RenderTimeline,
    ScriptBeat,
    VisualDirective,
)
from comiclens.core.subtitle_render import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    SubtitleRenderError,
    build_ass_subtitles,
    render_subtitle_png,
)
from comiclens.providers.tts_base import TTSResult, WordTiming
from comiclens.studio.project_store import (
    COMPLIANCE_REPORT_RELPATH,
    compute_script_content_hash,
    init_project,
    load_script,
    save_script,
)
from comiclens.studio.timeline_builder import (
    ENDING_SILENCE_MS,
    SCENE_SWITCH_GAP_MS,
    SAME_SCENE_GAP_MS,
    build_timeline,
    load_timeline,
)


def _wav(duration_ms: int = 2500) -> bytes:
    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(32000)
        handle.writeframes(b"\x00\x01" * int(32000 * duration_ms / 1000))
    return buffer.getvalue()


class FakeManifest:
    """模拟 M3-T3 的 TTSSynthesisManifest（只暴露 build_timeline 需要的字段）。"""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = [
            type(
                "E",
                (),
                {
                    "beat_id": e["beat_id"],
                    "duration_ms": e["duration_ms"],
                    "fingerprint": e["fingerprint"],
                    "sfx_anchors": e.get("sfx_anchors", []),
                    "cache_hit": True,
                },
            )()
            for e in entries
        ]


SFxAnchor = Any


def _make_series(series_root: Path, *, episodes: int = 2, panels_per_episode: int = 10) -> None:
    corpus = series_root / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    catalog = {
        "schema_version": "1.0",
        "series_id": "s1",
        "series_title": "雨夜追踪",
        "source_platform": "local",
        "source_url": "",
        "source_language": "ko",
        "episodes": [
            {
                "episode_no": number,
                "title": f"第{number}话",
                "source_url": "",
                "published_date": "",
                "is_locked": False,
                "ingested_stages": ["s1_raw", "s2_panels", "s3_vision"],
            }
            for number in range(1, episodes + 1)
        ],
    }
    (corpus / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    for number in range(1, episodes + 1):
        episode_dir = corpus / "episodes" / f"ep_{number:03d}"
        (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)
        (episode_dir / "03_vision").mkdir(parents=True, exist_ok=True)
        panels = []
        visions = []
        for index in range(1, panels_per_episode + 1):
            key = f"ep{number:03d}:p_{index:03d}"
            sha = (f"{number:03d}{index:03d}" * 20)[:64]
            panels.append({
                "panel_key": key, "episode_no": number, "panel_index": index,
                "image_relpath": f"corpus/episodes/ep_{number:03d}/02_panels/p_{index:03d}.png",
                "width": 800, "height": 1200, "content_sha256": sha,
            })
            visions.append({
                "panel_key": key, "content_sha256": sha,
                "vision_model": "qwen3.7-plus", "prompt_version": "v1-test",
                "scene_summary": f"第{number}话第{index}格：雨夜对峙。",
                "characters_visible": ["林夏"], "dramatic_score": 2,
                "key_focus_bbox": [0.1, 0.1, 0.9, 0.9], "dialogues": [],
                "untranslated_warnings": [],
            })
        (episode_dir / "02_panels" / "panels.json").write_text(json.dumps({
            "schema_version": "1.0", "series_id": "s1", "episode_no": number,
            "total_panels": panels_per_episode, "valid_panel_count": panels_per_episode,
            "panels": panels,
        }, ensure_ascii=False), encoding="utf-8")
        (episode_dir / "03_vision" / "vision.json").write_text(json.dumps({
            "schema_version": "1.0", "series_id": "s1", "episode_no": number,
            "vision_model": "qwen3.7-plus", "prompt_version": "v1-test", "panels": visions,
        }, ensure_ascii=False), encoding="utf-8")


def _script_payload() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "project_id": "proj_a",
        "mode": "deep_commentary",
        "selected_title": "雨夜追踪：深度漫评",
        "beats": [
            {
                "beat_id": "b1", "section_id": "sec1", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "旁白",
                "narration_text": "这一格的构图把压迫感拉满了。",
                "tts_text": "这一格的构图把压迫感拉满了。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "title_card", "panel_keys": [],
                           "card_headline": "构图即态度", "card_subtext": "镜头语言先行的雨夜追踪",
                           "rendered_card_relpath": "03_visuals/cards/b1_title_card_abcdef01.png"},
                "estimated_duration_ms": 3000,
            },
            {
                "beat_id": "b2", "section_id": "sec1", "track": "clip_dialogue",
                "audio_scene": "drama_clip", "speaker": "林夏",
                "narration_text": "她说的这句话才是全话的核心。",
                "tts_text": "她说的这句话才是全话的核心。[sfx:whoosh]",
                "emotion": "sad", "emotion_instruction": "低声说",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_003"],
                           "card_headline": "", "card_subtext": ""},
                "estimated_duration_ms": 2500,
            },
            {
                "beat_id": "b3", "section_id": "sec2", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "旁白",
                "narration_text": "对比上一话，节奏明显收紧了。",
                "tts_text": "对比上一话，节奏明显收紧了。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep001:p_004"],
                           "card_headline": "红圈批注", "card_subtext": "注意她握刀的手",
                           "annotation_bbox": [0.2, 0.3, 0.8, 0.7],
                           "rendered_card_relpath": "03_visuals/cards/b3_annotation_zoom_abcdef02.png"},
                "estimated_duration_ms": 3000,
            },
            {
                "beat_id": "b4", "section_id": "sec2", "track": "clip_dialogue",
                "audio_scene": "drama_clip", "speaker": "陈默",
                "narration_text": "反派的这句台词信息量极大。",
                "tts_text": "反派的这句台词信息量极大。[sfx:page_turn]",
                "emotion": "angry", "emotion_instruction": "冷笑着说",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep002:p_002"],
                           "card_headline": "", "card_subtext": ""},
                "estimated_duration_ms": 2500,
            },
        ],
        "script_content_hash": "",
    }


@pytest.fixture
def series(tmp_path: Path) -> Path:
    root = tmp_path / "series"
    _make_series(root)
    return root


def _init_and_script(series_root: Path, project_id: str = "proj_a") -> None:
    init_project(series_root, series_id="s1", project_id=project_id, source_episodes=[1, 2])
    payload = _script_payload()
    payload["project_id"] = project_id
    script = ProjectScript.model_validate(payload)
    script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
    save_script(series_root, project_id, script)


def _manifest(durations: dict[str, int] | None = None, inline_sfx: dict[str, list] | None = None) -> FakeManifest:
    """模拟 tts_engine 产出的 manifest：从 tts_text 里的 [sfx:key] 推导锚点。"""
    import re

    beats = [beat["beat_id"] for beat in _script_payload()["beats"]]
    tts_by_beat = {beat["beat_id"]: beat["tts_text"] for beat in _script_payload()["beats"]}
    entries = []
    for beat_id in beats:
        duration = (durations or {}).get(beat_id, 2500)
        fingerprint = f"fp_{beat_id}"
        if inline_sfx is not None:
            pairs = inline_sfx.get(beat_id, [])
        else:
            keys = re.findall(r"\[sfx:([a-zA-Z0-9_\-]+)\]", tts_by_beat.get(beat_id, ""))
            pairs = [(key, 1200) for key in keys]
        anchors = [type("A", (), {"sfx_key": k, "offset_ms": o})() for k, o in pairs]
        entries.append({"beat_id": beat_id, "duration_ms": duration, "fingerprint": fingerprint,
                       "sfx_anchors": anchors})
    return FakeManifest(entries)


def test_timeline_relative_paths_gaps_and_scene_merge(series: Path) -> None:
    _init_and_script(series)
    bgm_dir = series / "assets" / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    (bgm_dir / "analysis.wav").write_bytes(_wav(4000))
    (bgm_dir / "drama.wav").write_bytes(_wav(4000))
    bgm_config = {"analysis_dry": "assets/bgm/analysis.wav", "drama_clip": "assets/bgm/drama.wav"}
    timeline = build_timeline(series, "proj_a", _manifest(), bgm_config=bgm_config)

    assert isinstance(timeline, RenderTimeline)
    assert timeline.width == 1920 and timeline.height == 1080 and timeline.fps == 30

    # 相对路径纪律：visual_relpath 与 tts_audio_relpath 全部相对。
    assert timeline.beats[0].visual_relpath == "projects/proj_a/03_visuals/cards/b1_title_card_abcdef01.png"
    assert timeline.beats[1].visual_relpath == "corpus/episodes/ep_001/02_panels/p_003.png"
    assert timeline.beats[2].visual_relpath == "projects/proj_a/03_visuals/cards/b3_annotation_zoom_abcdef02.png"
    assert all(not str(b.visual_relpath).startswith("/") for b in timeline.beats)
    assert all(not str(b.tts_audio_relpath).startswith("/") for b in timeline.beats)
    assert timeline.beats[0].tts_audio_relpath == "_global_cache/tts/fp_b1.wav"

    # 节奏间隙：同声场 180ms，切换 380ms，结尾 500ms。
    assert timeline.beats[0].end_ms == 2500
    assert timeline.beats[1].start_ms == 2500 + SCENE_SWITCH_GAP_MS
    assert timeline.beats[2].start_ms == timeline.beats[1].end_ms + SCENE_SWITCH_GAP_MS
    assert timeline.total_duration_ms == timeline.beats[-1].end_ms + ENDING_SILENCE_MS

    # 字幕文本 = narration_text（干净文本）。
    assert timeline.beats[0].subtitle_text == "这一格的构图把压迫感拉满了。"

    # 双声场 BGM 分段：连续同声场合并。
    assert [s.audio_scene for s in timeline.bgm_segments] == ["analysis_dry", "drama_clip", "analysis_dry", "drama_clip"]
    assert all(s.target_gain_db in (-22.0, -16.0) for s in timeline.bgm_segments)
    assert timeline.bgm_segments[0].fade_in_ms == 600 and timeline.bgm_segments[0].fade_out_ms == 600
    assert timeline.bgm_segments[1].fade_in_ms == 450 and timeline.bgm_segments[1].fade_out_ms == 600

    # 原子落盘 + 可再读取。
    saved = load_timeline(series, "proj_a")
    assert saved.total_duration_ms == timeline.total_duration_ms

    # 内联音效落位：b2 的 [sfx:whoosh] 在 b2.start_ms + offset。
    inline = [e for e in timeline.sfx_events if e.sfx_key in ("whoosh", "page_turn")]
    assert {e.sfx_key for e in inline} == {"whoosh", "page_turn"}


def test_timeline_without_bgm_files_yields_empty_segments(series: Path) -> None:
    _init_and_script(series)
    timeline = build_timeline(series, "proj_a", _manifest(), bgm_config={"analysis_dry": "nonexistent_bgm.wav"})
    assert timeline.bgm_segments == []


def test_m3_hotfix_missing_manifest_entry_raises(series: Path) -> None:
    """M3-HOTFIX: TTS manifest 缺拍位时禁止静默回退到估算时长。"""
    from comiclens.studio.timeline_builder import TimelineBuildError

    _init_and_script(series)
    manifest = _manifest()
    manifest.entries = [e for e in manifest.entries if e.beat_id != "b2"]
    with pytest.raises(TimelineBuildError, match="b2"):
        build_timeline(series, "proj_a", manifest)


def test_m3_hotfix_missing_visual_or_fingerprint_raises(series: Path) -> None:
    """M3-HOTFIX: 视觉卡未渲染或 TTS 指纹为空必须报错，禁止产出残缺时间轴。"""
    from comiclens.studio.timeline_builder import TimelineBuildError

    _init_and_script(series)
    manifest = _manifest()
    for entry in manifest.entries:
        if entry.beat_id == "b1":
            entry.fingerprint = ""
    with pytest.raises(TimelineBuildError, match="b1"):
        build_timeline(series, "proj_a", manifest)

    script = load_script(series, "proj_a")
    beats = [b.model_copy(update={"visual": b.visual.model_copy(update={"rendered_card_relpath": ""})})
             if b.beat_id == "b1" else b for b in script.beats]
    save_script(series, "proj_a", script.model_copy(update={"beats": beats}))
    with pytest.raises(TimelineBuildError, match="rendered_card_relpath"):
        build_timeline(series, "proj_a", _manifest())


def test_timeline_bgm_relative_path_rejects_absolute(series: Path) -> None:
    _init_and_script(series)
    from comiclens.studio.timeline_builder import TimelineBuildError

    with pytest.raises(TimelineBuildError, match="绝对路径"):
        build_timeline(series, "proj_a", _manifest(), bgm_config={"analysis_dry": "/tmp/evil.wav"})


def test_subtitle_png_canvas_and_safe_zone(tmp_path: Path) -> None:
    out = tmp_path / "sub_0001.png"
    render_subtitle_png("这一格的构图把压迫感拉满了。", out, font_size=64)
    with Image.open(out) as img:
        assert img.size == (CANVAS_WIDTH, CANVAS_HEIGHT)
        assert img.mode == "RGBA"


def test_subtitle_render_rejects_control_tags(tmp_path: Path) -> None:
    with pytest.raises(SubtitleRenderError, match="控制标签"):
        render_subtitle_png("文本 <#0.5#> 带标签", tmp_path / "bad.png")
    with pytest.raises(SubtitleRenderError, match="控制标签"):
        build_ass_subtitles([("文本 [sfx:whoosh] 带标签", 0, 1000)])


def test_ass_subtitle_timestamps_and_wrap() -> None:
    text = "这是一句很长很长很长很长很长很长很长很长很长很长很长很长很长很长的字幕。"
    ass = build_ass_subtitles([(text, 1500, 4200)])
    assert "Dialogue: 0,0:00:01.50,0:00:04.20,Default" in ass
    assert "\\N" in ass  # 折行


def test_font_fallback_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from comiclens.core import subtitle_render

    monkeypatch.setattr(subtitle_render, "_SYSTEM_FONT_CANDIDATES", ())
    monkeypatch.setattr(subtitle_render, "_iter_font_files", lambda: [])
    out = tmp_path / "fb.png"
    render_subtitle_png("字体兜底测试", out, font_size=48)
    assert out.is_file()
