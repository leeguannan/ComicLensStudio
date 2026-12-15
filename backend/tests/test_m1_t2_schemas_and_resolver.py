"""M1-T2: locked Pydantic contracts and PanelResolver."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from comiclens.core.normalize import (
    count_clean_chars,
    has_control_tags,
    untranslated_field_warnings,
)
from comiclens.core.panel_resolver import PanelNotFoundError, PanelResolver, make_panel_key, parse_panel_key
from comiclens.core.schemas import (
    ComplianceMetricResult,
    ComplianceReport,
    DialogueBubble,
    EpisodePanelsManifest,
    EpisodeVisionManifest,
    PanelRecord,
    PanelVisionRecord,
    ProjectConfig,
    ProjectScript,
    RenderTimeline,
    ScriptBeat,
    SeriesCatalog,
    VisualDirective,
    compute_tts_cache_fingerprint,
)
from comiclens.core.schemas import validate_relpath

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64


def _record(episode_no: int, panel_index: int, **flags: bool) -> PanelRecord:
    return PanelRecord(
        panel_key=make_panel_key(episode_no, panel_index),
        episode_no=episode_no,
        panel_index=panel_index,
        image_relpath=f"corpus/episodes/ep_{episode_no:03d}/02_panels/p_{panel_index:03d}.png",
        width=800,
        height=1200,
        content_sha256=SHA_A,
        **flags,
    )


def _beat(**overrides: object) -> dict:
    data: dict = {
        "beat_id": "b_001",
        "section_id": "hook",
        "track": "commentary",
        "audio_scene": "analysis_dry",
        "speaker": "narrator",
        "narration_text": "主角在这一刻醒来。",
        "tts_text": "主角在这一刻<#0.5#>醒来。[sfx:boom]",
        "emotion": "surprised",
        "emotion_instruction": "压低声音，突然爆发",
        "sound_effect": "spacious_echo",
        "speed": 1.1,
        "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_002"]},
        "estimated_duration_ms": 3200,
    }
    data.update(overrides)
    return data


@pytest.mark.parametrize("bad_path", ["/abs/path", "~/foo", "C:\\foo", "../escape", "corpus/../../x"])
def test_relative_paths_reject_absolute_and_traversal(bad_path: str) -> None:
    with pytest.raises(ValueError):
        validate_relpath(bad_path)
    with pytest.raises(ValidationError):
        PanelRecord.model_validate({**_record(1, 1).model_dump(), "image_relpath": bad_path})


def test_relpath_fields_are_validated_on_models() -> None:
    with pytest.raises(ValidationError):
        VisualDirective(kind="title_card", rendered_card_relpath="/tmp/card.png")
    with pytest.raises(ValidationError):
        RenderTimeline(
            project_id="p1",
            script_content_hash="",
            total_duration_ms=1000,
            beats=[
                {
                    "beat_id": "b1",
                    "start_ms": 0,
                    "end_ms": 1000,
                    "audio_scene": "analysis_dry",
                    "visual_relpath": "C:\\x.png",
                    "visual_kind": "title_card",
                    "tts_audio_relpath": "~/.cache/a.wav",
                    "subtitle_text": "好",
                }
            ],
        )


def test_bad_panel_keys_are_rejected() -> None:
    for bad_key in ("p_001", "ep1:p_1", "ep01:p_foo", "ep001:001", ""):
        with pytest.raises(ValueError):
            parse_panel_key(bad_key)
        with pytest.raises(ValidationError):
            PanelRecord.model_validate({**_record(1, 1).model_dump(), "panel_key": bad_key})


def test_make_and_parse_panel_key_round_trip() -> None:
    assert make_panel_key(12, 108) == "ep012:p_108"
    assert parse_panel_key("ep001:p_012") == (1, 12)
    assert parse_panel_key("ep012:p_108") == (12, 108)


@pytest.mark.parametrize("tagged_text", ["你好<#0.5#>世界", "开场[sfx:slap]结束", "坏</标签>"])
def test_narration_text_rejects_control_tags(tagged_text: str) -> None:
    with pytest.raises(ValidationError):
        ScriptBeat.model_validate(_beat(narration_text=tagged_text))


def test_narration_and_tts_remain_isolated() -> None:
    beat = ScriptBeat.model_validate(_beat(tts_text="你好[sfx:slap]<#0.5#>世界"))
    assert "<#" not in beat.narration_text
    assert "[sfx:" not in beat.narration_text
    assert "[sfx:slap]" in beat.tts_text
    assert has_control_tags(beat.tts_text) is True
    assert has_control_tags(beat.narration_text) is False


def test_manual_override_requires_meaningful_reason() -> None:
    metric = ComplianceMetricResult(
        metric_id="commentary_char_ratio",
        label="评析字数占比",
        actual_value=0.6,
        threshold_desc=">= 0.70",
        passed=False,
    )
    base: dict = {
        "project_id": "proj_001",
        "script_content_hash": "hash",
        "evaluated_at": "2026-01-01T00:00:00Z",
        "metrics": [metric],
        "all_passed": False,
    }
    with pytest.raises(ValidationError):
        ComplianceReport.model_validate({**base, "manual_override": True, "override_reason": ""})
    with pytest.raises(ValidationError):
        ComplianceReport.model_validate({**base, "manual_override": True, "override_reason": "临时"})
    ok = ComplianceReport.model_validate({**base, "manual_override": True, "override_reason": "人工复核后允许放行"})
    assert ok.manual_override is True
    assert ComplianceReport.model_validate(base).manual_override is False


def test_visual_directive_contract_conditions() -> None:
    with pytest.raises(ValidationError):
        VisualDirective(kind="raw_panel")
    with pytest.raises(ValidationError):
        VisualDirective(kind="annotation_zoom", panel_keys=["ep001:p_001"])
    with pytest.raises(ValidationError):
        VisualDirective(kind="split_compare", panel_keys=["ep001:p_001", "ep001:p_002"], compare_labels=["左"])
    ok = VisualDirective(
        kind="split_compare",
        panel_keys=["ep001:p_001", "ep001:p_002"],
        compare_labels=["左", "右"],
    )
    assert ok.panel_keys == ["ep001:p_001", "ep001:p_002"]


def test_project_config_and_script_full_models_validate() -> None:
    project = ProjectConfig(project_id="p1", series_id="s1", source_episodes=[1, 2, 3])
    assert project.aspect_ratio == "16:9"
    with pytest.raises(ValidationError):
        ProjectConfig(project_id="p1", series_id="s1", source_episodes=[2, 1])
    script = ProjectScript(
        project_id="p1",
        selected_title="标题",
        beats=[ScriptBeat.model_validate(_beat())],
    )
    assert script.beats[0].narration_text == "主角在这一刻醒来。"
    catalog = SeriesCatalog(
        series_id="s1",
        series_title="测试漫画",
        source_platform="local",
        episodes=[{"episode_no": 1, "source_url": "local://ep_001"}],
    )
    assert catalog.episodes[0].source_url == "local://ep_001"
    with pytest.raises(ValidationError):
        SeriesCatalog(series_id="s1", series_title="x", source_url="/Users/gary/series")


def test_compute_tts_cache_fingerprint_sensitive_to_voice_fields() -> None:
    kwargs = {
        "model": "speech-2.8-hd",
        "voice_id": "Chinese (Mandarin)_Radio_Host",
        "tts_text": "主角醒来。[sfx:boom]",
        "emotion": "neutral",
        "emotion_instruction": "平实叙述",
        "language": "zh-CN",
    }
    base = compute_tts_cache_fingerprint(**kwargs)
    assert len(base) == 32
    assert base == compute_tts_cache_fingerprint(**kwargs)
    assert base == compute_tts_cache_fingerprint(**{**kwargs, "tts_text": "主角醒来。 "})
    assert base != compute_tts_cache_fingerprint(**{**kwargs, "emotion_instruction": "激动呐喊"})
    assert base != compute_tts_cache_fingerprint(**{**kwargs, "language": "en-US"})
    assert base != compute_tts_cache_fingerprint(**{**kwargs, "emotion": "happy"})


def test_normalize_helpers() -> None:
    assert count_clean_chars("你好，<#0.5#>世界！[sfx:boom]") == 4
    assert has_control_tags("普通一句话。") is False
    vision = PanelVisionRecord(
        panel_key="ep001:p_001",
        content_sha256=SHA_A,
        vision_model="qwen3.7-plus",
        prompt_version="v1",
        scene_summary="한국어 요약",
        dialogues=[
            DialogueBubble(
                original_text="안녕",
                translated_text="你好안녕",
                speaker="主角",
            )
        ],
    )
    assert untranslated_field_warnings(vision) == ["scene_summary", "dialogues[0].translated_text"]


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_panel_resolver_across_three_episodes_and_filters(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    ep1_panels = [
        _record(1, 1),
        _record(1, 2, is_blank=True),
        _record(1, 3, is_ultra_thin=True),
        _record(1, 4, is_blacklisted=True),
    ]
    ep3_panels = [_record(3, 9)] + [_record(3, 10)]
    for episode_no, records in ((1, ep1_panels), (3, ep3_panels)):
        ep_dir = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"
        (ep_dir / "02_panels").mkdir(parents=True)
        for record in records:
            code = record.panel_key.split(":")[1][2:]
            (series_root / record.image_relpath).write_bytes(b"img-" + code.encode())
        manifest = EpisodePanelsManifest(
            series_id="s1",
            episode_no=episode_no,
            total_panels=len(records),
            valid_panel_count=sum(p.is_valid for p in records),
            panels=records,
        )
        _write_json(ep_dir / "02_panels" / "panels.json", manifest.model_dump())
        assert "series:" not in json.dumps(manifest.model_dump(mode="json"))

    resolver = PanelResolver(series_root)
    assert resolver.resolve_image("ep001:p_002").name == "p_002.png"
    assert resolver.resolve_image("ep003:p_010").is_file()
    assert resolver.resolve_record("ep003:p_010").panel_index == 10
    assert [p.panel_key for p in resolver.list_valid_panels([1, 3])] == [
        "ep001:p_001",
        "ep003:p_009",
        "ep003:p_010",
    ]
    assert resolver.resolve_vision("ep001:p_001") is None

    vision = EpisodeVisionManifest(
        series_id="s1",
        episode_no=3,
        vision_model="qwen3.7-plus",
        prompt_version="v1",
        panels=[
            PanelVisionRecord(
                panel_key="ep003:p_010",
                content_sha256=SHA_A,
                vision_model="qwen3.7-plus",
                prompt_version="v1",
                scene_summary="高潮画面",
                dramatic_score=5,
            )
        ],
    )
    _write_json(series_root / "corpus" / "episodes" / "ep_003" / "03_vision" / "vision.json", vision.model_dump())
    resolved = resolver.resolve_vision("ep003:p_010")
    assert resolved is not None and resolved.dramatic_score == 5
    with pytest.raises(PanelNotFoundError):
        resolver.resolve_image("ep003:p_011")
    with pytest.raises(PanelNotFoundError):
        PanelResolver(series_root).resolve_image("ep002:p_001")


def test_panel_resolver_rejects_tampered_path_escape(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    ep_dir = series_root / "corpus" / "episodes" / "ep_001" / "02_panels"
    ep_dir.mkdir(parents=True)
    record = _record(1, 1).model_dump()
    record["image_relpath"] = "../outside.png"
    _write_json(
        ep_dir / "panels.json",
        {
            "schema_version": "1.0",
            "series_id": "s1",
            "episode_no": 1,
            "total_panels": 1,
            "valid_panel_count": 1,
            "panels": [record],
        },
    )
    (series_root / "outside.png").write_bytes(b"secret")
    with pytest.raises((ValidationError, ValueError)):
        PanelResolver(series_root).resolve_image("ep001:p_001")
