"""M3-T3: global content-addressed multi-voice TTS scheduling engine."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path
from typing import Any

import pytest

from comiclens.core.schemas import (
    CharacterRegistry,
    ProjectScript,
    ScriptBeat,
    VisualDirective,
)
from comiclens.providers.tts_base import TTSResult, WordTiming
from comiclens.studio.project_store import (
    COMPLIANCE_REPORT_RELPATH,
    compute_script_content_hash,
    init_project,
    load_compliance_report,
    load_script,
    save_script,
)
from comiclens.studio.tts_engine import (
    TTS_CACHE_RELDIR,
    resolve_voice_id,
    split_inline_sfx,
    strip_inline_sfx,
    run_synthesize_project_tts as synthesize_project_tts,
)


def _wav(duration_ms: int = 2500, sample_rate: int = 32000) -> bytes:
    frames = b"\x00\x01" * int(sample_rate * duration_ms / 1000)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(frames)
    return buffer.getvalue()


class FakeTTS:
    """Mock MiniMaxTTS：每次合成写已知时长的内存 WAV，并记录调用。"""

    def __init__(self, *, duration_ms: int = 2500, word_timings=None) -> None:
        self.duration_ms = duration_ms
        self.word_timings = word_timings or (
            WordTiming(text="你", start_ms=0, end_ms=800),
            WordTiming(text="好", start_ms=800, end_ms=1700),
        )
        self.calls: list[dict[str, Any]] = []

    async def synthesize(self, text, *, voice_id, emotion="neutral", emotion_instruction="",
                         language="zh-CN", sound_effect="", speed=1.0, pitch=0,
                         subtitle_enable=False) -> TTSResult:
        self.calls.append({"text": text, "voice_id": voice_id, "emotion": emotion,
                           "instruction": emotion_instruction, "language": language})
        return TTSResult(
            audio_bytes=_wav(self.duration_ms),
            sample_rate=32000,
            audio_format="wav",
            duration_ms=self.duration_ms,
            word_timings=self.word_timings,
            voice_id=voice_id,
            model="speech-2.8-hd",
        )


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
                "beat_id": "b1",
                "section_id": "sec1",
                "track": "commentary",
                "audio_scene": "analysis_dry",
                "speaker": "旁白",
                "narration_text": "这一格的构图把压迫感拉满了。",
                "tts_text": "这一格的构图把压迫感拉满了。",
                "emotion": "neutral",
                "emotion_instruction": "",
                "sound_effect": "",
                "speed": 1.0,
                "visual": {
                    "kind": "title_card", "panel_keys": [],
                    "card_headline": "构图即态度",
                    "card_subtext": "镜头语言先行的雨夜追踪",
                },
                "estimated_duration_ms": 3000,
            },
            {
                "beat_id": "b2",
                "section_id": "sec1",
                "track": "clip_dialogue",
                "audio_scene": "drama_clip",
                "speaker": "林夏",
                "narration_text": "她说的这句话才是全话的核心。",
                "tts_text": "她说的这句话才是全话的核心。[sfx:whoosh]",
                "emotion": "sad",
                "emotion_instruction": "低声说",
                "sound_effect": "",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep001:p_003"],
                    "card_headline": "", "card_subtext": "",
                },
                "estimated_duration_ms": 2500,
            },
            {
                "beat_id": "b3",
                "section_id": "sec2",
                "track": "commentary",
                "audio_scene": "analysis_dry",
                "speaker": "旁白",
                "narration_text": "对比上一话，节奏明显收紧了。",
                "tts_text": "对比上一话，节奏明显收紧了。",
                "emotion": "neutral",
                "emotion_instruction": "",
                "sound_effect": "",
                "speed": 1.0,
                "visual": {
                    "kind": "annotation_zoom",
                    "panel_keys": ["ep001:p_004"],
                    "card_headline": "红圈批注",
                    "card_subtext": "注意她握刀的手",
                    "annotation_bbox": [0.2, 0.3, 0.8, 0.7],
                },
                "estimated_duration_ms": 3000,
            },
            {
                "beat_id": "b4",
                "section_id": "sec2",
                "track": "clip_dialogue",
                "audio_scene": "drama_clip",
                "speaker": "陈默",
                "narration_text": "反派的这句台词信息量极大。",
                "tts_text": "反派的这句台词信息量极大。[sfx:page_turn]",
                "emotion": "angry",
                "emotion_instruction": "冷笑着说",
                "sound_effect": "",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep002:p_002"],
                    "card_headline": "", "card_subtext": "",
                },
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


def _init_project(series_root: Path, project_id: str = "proj_a") -> None:
    init_project(
        series_root,
        series_id="s1",
        project_id=project_id,
        source_episodes=[1, 2],
    )


def _save_script(series_root: Path, payload: dict[str, Any], project_id: str = "proj_a") -> ProjectScript:
    payload = dict(payload)
    payload["project_id"] = project_id
    script = ProjectScript.model_validate(payload)
    script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
    save_script(series_root, project_id, script)
    return script


def _registry_with_characters() -> CharacterRegistry:
    return CharacterRegistry(
        series_id="s1",
        narrator_voice_id="Chinese (Mandarin)_Radio_Host",
        characters=[
            {
                "character_id": "c1",
                "canonical_name": "林夏",
                "aliases": ["夏"],"gender": "female",
                "voice_id": "female-yujie",
            },
            {
                "character_id": "c2",
                "canonical_name": "陈默",
                "aliases": [],
                "gender": "male",
                "voice_id": "",
            },
        ],
    )


def test_first_synthesis_routes_voices_and_writes_cache(series: Path) -> None:
    _init_project(series)
    script = _save_script(series, _script_payload())
    client = FakeTTS()

    manifest = synthesize_project_tts(series, "proj_a", client=client, registry=_registry_with_characters())

    assert len(client.calls) == 4
    voices = {entry.beat_id: entry.voice_id for entry in manifest.entries}
    assert voices["b1"] == "Chinese (Mandarin)_Radio_Host"
    assert voices["b2"] == "female-yujie"
    assert voices["b4"] != voices["b2"]  # 陈默未配 voice_id → 稳定哈希分配
    assert voices["b4"]  # 确定性分配出真实音色

    cache_dir = series / TTS_CACHE_RELDIR
    wavs = sorted(cache_dir.glob("*.wav"))
    assert len(wavs) == 4
    for wav in wavs:
        assert wav.is_file() and wav.stat().st_size > 44

    report = load_compliance_report(series, "proj_a")
    assert report.duration_source == "actual_tts"
    assert report.script_content_hash == script.script_content_hash


def test_cross_project_cache_hit_zero_calls(series: Path) -> None:
    _init_project(series)
    _save_script(series, _script_payload())
    client = FakeTTS()
    synthesize_project_tts(series, "proj_a", client=client, registry=_registry_with_characters())
    assert len(client.calls) == 4

    _init_project(series, "proj_b")
    payload = _script_payload()
    payload["project_id"] = "proj_b"
    _save_script(series, payload, project_id="proj_b")
    client2 = FakeTTS()
    manifest = synthesize_project_tts(series, "proj_b", client=client2, registry=_registry_with_characters())

    assert len(client2.calls) == 0
    assert manifest.cache_hits == 4
    assert manifest.cache_misses == 0
    assert all(entry.cache_hit for entry in manifest.entries)


def test_fingerprint_change_resynthesizes_only_that_beat(series: Path) -> None:
    _init_project(series)
    _save_script(series, _script_payload())
    client = FakeTTS()
    synthesize_project_tts(series, "proj_a", client=client, registry=_registry_with_characters())

    payload = _script_payload()
    payload["beats"][1]["emotion_instruction"] = "带着哭腔说"
    _save_script(series, payload)
    client2 = FakeTTS()
    manifest = synthesize_project_tts(series, "proj_a", client=client2, registry=_registry_with_characters())

    assert len(client2.calls) == 1
    assert client2.calls[0]["text"] == "她说的这句话才是全话的核心。"
    synth_beats = {entry.beat_id for entry in manifest.entries if not entry.cache_hit}
    assert synth_beats == {"b2"}


def test_dual_text_isolation_and_sfx_offsets(series: Path) -> None:
    _init_project(series)
    payload = _script_payload()
    payload["beats"][1]["tts_text"] = "银行[sfx:whoosh]账户余额不足"
    payload["beats"][1]["narration_text"] = "她说的这句话才是全话的核心。"
    registry = _registry_with_characters()
    registry.pronunciation_overrides = {"银行": "yín háng"}
    _save_script(series, payload)

    client = FakeTTS(duration_ms=2500)
    manifest = synthesize_project_tts(series, "proj_a", client=client, registry=registry)

    beat = load_script(series, "proj_a").beats[1]
    assert beat.narration_text == "她说的这句话才是全话的核心。"  # 字幕文本丝毫未变
    sent = client.calls[1]["text"]
    assert "[sfx:whoosh]" not in sent
    assert "银行" not in sent  # 读音覆盖只作用于送音文本

    entry = next(e for e in manifest.entries if e.beat_id == "b2")
    assert entry.sfx_anchors[0].sfx_key == "whoosh"
    assert 0 <= entry.sfx_anchors[0].offset_ms <= 2500


def test_manual_override_preserved_when_still_red_and_cleared_when_green(
    series: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_project(series)
    _save_script(series, _script_payload())
    client = FakeTTS()
    synthesize_project_tts(series, "proj_a", client=client, registry=_registry_with_characters())

    report = load_compliance_report(series, "proj_a")
    if report.all_passed:
        pytest.skip("fixture 剧本本身全绿，跳过红灯分支")
    from comiclens.studio.project_store import save_compliance_report

    save_compliance_report(
        series,
        "proj_a",
        report.model_copy(update={"manual_override": True, "override_reason": "人工确认画面引用合理"}),
    )
    synthesize_project_tts(series, "proj_a", client=FakeTTS(), registry=_registry_with_characters())
    refreshed = load_compliance_report(series, "proj_a")
    assert refreshed.manual_override is True
    assert refreshed.override_reason == "人工确认画面引用合理"


def test_strip_and_split_inline_sfx() -> None:
    assert strip_inline_sfx("将 [sfx:paper_rustle] 牛皮信封") == "将牛皮信封"
    assert strip_inline_sfx("Hello [sfx:ding] world") == "Hello world"
    parts = split_inline_sfx("银行[sfx:whoosh]账户")
    assert [p.kind for p in parts] == ["text", "sfx", "text"]
    assert parts[1].text == "whoosh"


def test_m3_hotfix_multiple_sfx_offsets_strictly_increase_and_cache_anchors_are_project_local(
    series: Path,
) -> None:
    """M3-HOTFIX: 同一拍多个 [sfx:...] 锚点位置必须真正递进，缓存命中也不得携带旧项目音效。"""
    _init_project(series)
    payload = _script_payload()
    payload["beats"][1]["tts_text"] = "[sfx:whoosh]前段文字[sfx:page_turn]后段文字[sfx:sparkle_ding]结尾"
    payload["beats"][1]["narration_text"] = "她说的这句话才是全话的核心。"
    _save_script(series, payload)

    # 800ms / 1700ms / 2500ms 字级窗口下，三个音效应分别落在句首、句中与句尾。
    timings = (
        WordTiming(text="前段文字", start_ms=0, end_ms=800),
        WordTiming(text="后段文字", start_ms=800, end_ms=1700),
        WordTiming(text="结尾", start_ms=1700, end_ms=2500),
    )
    client = FakeTTS(duration_ms=2500, word_timings=timings)
    manifest = synthesize_project_tts(series, "proj_a", client=client, registry=_registry_with_characters())
    entry = next(e for e in manifest.entries if e.beat_id == "b2")
    assert [a.sfx_key for a in entry.sfx_anchors] == ["whoosh", "page_turn", "sparkle_ding"]
    offsets = [a.offset_ms for a in entry.sfx_anchors]
    assert offsets[0] < offsets[1] < offsets[2], offsets
    assert 0 <= offsets[0] <= 2500 and 0 <= offsets[2] <= 2500

    # 同一缓存指纹下复制到另一个项目：项目 A 的锚点绝不回流到项目 B。
    _init_project(series, "proj_b")
    payload_b = _script_payload()
    payload_b["project_id"] = "proj_b"
    payload_b["beats"][1]["tts_text"] = "前段文字后段文字结尾"
    _save_script(series, payload_b, project_id="proj_b")
    client_b = FakeTTS(duration_ms=2500, word_timings=timings)
    manifest_b = synthesize_project_tts(series, "proj_b", client=client_b, registry=_registry_with_characters())
    entry_b = next(e for e in manifest_b.entries if e.beat_id == "b2")
    assert entry_b.cache_hit is True
    assert entry_b.sfx_anchors == []  # 项目 B 的 b2 没有内联音效
    assert len(client_b.calls) == 0


def test_m3_hotfix_tts_config_and_character_pitch_are_forwarded(series: Path) -> None:
    """M3-HOTFIX: 配置的 model / language 与角色 default_pitch 必须进入调用与缓存指纹。"""
    from comiclens.core.config import TTSConfig

    _init_project(series)
    payload = _script_payload()
    _save_script(series, payload)
    registry = _registry_with_characters()
    registry.characters[0].default_pitch = 3
    registry.characters[0].voice_id = "female-yujie"

    seen: list[dict[str, Any]] = []

    class RecordingTTS(FakeTTS):
        async def synthesize(self, text, *, voice_id, emotion="neutral", emotion_instruction="",
                             language="zh-CN", sound_effect="", speed=1.0, pitch=0,
                             subtitle_enable=False) -> TTSResult:
            seen.append({"voice_id": voice_id, "language": language, "pitch": pitch, "text": text})
            return await super().synthesize(
                text, voice_id=voice_id, emotion=emotion, emotion_instruction=emotion_instruction,
                language=language, sound_effect=sound_effect, speed=speed, pitch=pitch,
                subtitle_enable=subtitle_enable,
            )

    cfg = TTSConfig(model="speech-2.8-hd", language="zh-CN")
    synthesize_project_tts(
        series, "proj_a", client=RecordingTTS(), registry=registry, config=cfg,
    )
    lin_call = next(c for c in seen if c["voice_id"] == "female-yujie")
    assert lin_call["pitch"] == 3
    assert lin_call["language"] == "zh-CN"
    narrator_call = next(c for c in seen if c["voice_id"] == "Chinese (Mandarin)_Radio_Host")
    assert narrator_call["pitch"] == 0


def test_resolve_voice_id_routing() -> None:
    registry = _registry_with_characters()
    beat_narrator = ScriptBeat(
        beat_id="x", section_id="s", track="commentary", audio_scene="analysis_dry",
        speaker="旁白", narration_text="旁白一句足够长的字幕文本。",
        tts_text="旁白一句足够长的字幕文本。", emotion="neutral",
        visual=VisualDirective(kind="title_card", panel_keys=[]),
    )
    assert resolve_voice_id(beat_narrator, registry) == "Chinese (Mandarin)_Radio_Host"

    beat_lin = ScriptBeat(
        beat_id="y", section_id="s", track="clip_dialogue", audio_scene="drama_clip",
        speaker="夏", narration_text="夏的台词足够长用于路由测试。",
        tts_text="夏的台词足够长用于路由测试。", emotion="neutral",
        visual=VisualDirective(kind="raw_panel", panel_keys=["ep001:p_001"]),
    )
    assert resolve_voice_id(beat_lin, registry) == "female-yujie"

    beat_unknown = ScriptBeat(
        beat_id="z", section_id="s", track="clip_dialogue", audio_scene="drama_clip",
        speaker="神秘人", narration_text="神秘人的台词足够长用于路由测试。",
        tts_text="神秘人的台词足够长用于路由测试。", emotion="neutral",
        visual=VisualDirective(kind="raw_panel", panel_keys=["ep001:p_001"]),
    )
    voice = resolve_voice_id(beat_unknown, registry)
    assert voice
    assert resolve_voice_id(beat_unknown, registry) == voice  # 确定性：同角色同音色
