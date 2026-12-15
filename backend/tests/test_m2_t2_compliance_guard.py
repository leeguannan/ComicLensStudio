"""M2-T2: deterministic five-gate compliance guard tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from comiclens.core.schemas import (
    ProjectScript,
    ScriptBeat,
    VisualDirective,
)
from comiclens.studio.compliance import (
    ComplianceBlockedError,
    ComplianceGuard,
    StaleComplianceReportError,
    apply_manual_override,
    assert_export_allowed,
    format_compliance_dashboard,
)
from comiclens.studio.project_store import (
    compute_script_content_hash,
    init_project,
)


def _make_series(series_root: Path, *, episodes: int = 5, panels_per_episode: int = 20) -> None:
    corpus = series_root / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    catalog = {
        "schema_version": "1.0",
        "series_id": "s1",
        "series_title": "测试漫剧",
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
            panels.append(
                {
                    "panel_key": key,
                    "episode_no": number,
                    "panel_index": index,
                    "image_relpath": f"corpus/episodes/ep_{number:03d}/02_panels/p_{index:03d}.png",
                    "width": 800,
                    "height": 1200,
                    "content_sha256": sha,
                }
            )
            visions.append(
                {
                    "panel_key": key,
                    "content_sha256": sha,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "scene_summary": f"第{number}话第{index}格画面。",
                    "characters_visible": ["林夏"],
                    "dramatic_score": 4,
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
                    "total_panels": panels_per_episode,
                    "valid_panel_count": panels_per_episode,
                    "panels": panels,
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
                    "panels": visions,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


def _beat(
    index: int,
    *,
    kind: str,
    track: str = "commentary",
    narration_text: str,
    duration_ms: int,
    panel_keys: list[str] | None = None,
) -> ScriptBeat:
    keys = list(panel_keys or [])
    compare_labels = ["对比左", "对比右"] if kind == "split_compare" else []
    bbox = [0.1, 0.2, 0.8, 0.9] if kind == "annotation_zoom" else None
    speaker = "narrator" if track == "commentary" else "林夏"
    scene = "analysis_dry" if track == "commentary" else "drama_clip"
    return ScriptBeat(
        beat_id=f"b_{index:03d}",
        section_id="test",
        track=track,
        audio_scene=scene,
        speaker=speaker,
        narration_text=narration_text,
        tts_text=narration_text,
        visual=VisualDirective(
            kind=kind,
            panel_keys=keys,
            annotation_bbox=bbox,
            compare_labels=compare_labels,
        ),
        estimated_duration_ms=duration_ms,
    )


def _script(beats: list[ScriptBeat]) -> ProjectScript:
    script = ProjectScript(project_id="p1", selected_title="测试标题", beats=beats)
    return script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})


def _valid_script() -> ProjectScript:
    """Fully compliant script: 4 commentary title cards + 4 raw clip panels."""
    commentary_text = "这是一段足够长的原创评析旁白内容，用来支撑旁白字数占比指标。" * 2
    clip_text = "对白短句示例内容"
    beats: list[ScriptBeat] = []
    index = 1
    for slot in range(4):
        beats.append(
            _beat(
                index,
                kind="title_card",
                narration_text=commentary_text,
                duration_ms=5000,
            )
        )
        index += 1
    for slot in range(4):
        beats.append(
            _beat(
                index,
                kind="raw_panel",
                track="clip_dialogue",
                narration_text=clip_text,
                duration_ms=1500,
                panel_keys=[f"ep001:p_{slot + 1:03d}"],
            )
        )
        index += 1
    return _script(beats)


def _metrics_by_id(report) -> dict[str, Any]:
    return {metric.metric_id: metric for metric in report.metrics}


def _setup(tmp_path: Path) -> tuple[Path, Any, ComplianceGuard]:
    series_root = tmp_path / "series"
    _make_series(series_root)
    project = init_project(
        series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5]
    )
    return series_root, project, ComplianceGuard(series_root, project)


def test_fully_compliant_script_passes_all_five_and_allows_export(tmp_path: Path) -> None:
    series_root, project, guard = _setup(tmp_path)
    script = _valid_script()
    report = guard.evaluate(script)
    assert len(report.metrics) == 5
    assert report.all_passed is True
    assert all(metric.passed for metric in report.metrics)
    assert report.script_content_hash == compute_script_content_hash(script)
    assert report.total_valid_source_panels == 100
    assert guard.evaluate(script, actual_durations_ms={b.beat_id: 3000 for b in script.beats}).duration_source == "actual_tts"
    assert_export_allowed(report, compute_script_content_hash(script))
    dashboard = format_compliance_dashboard(report)
    assert dashboard.count("[PASS]") == 5
    assert "[FAIL]" not in dashboard


def test_commentary_ratio_65_percent_fails_only_that_metric(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path)
    # 4 commentary beats * 13 chars = 52; 4 clip beats * 7 chars = 28 -> 52 / 80 = 0.65
    beats = []
    for slot in range(4):
        beats.append(
            _beat(
                slot + 1,
                kind="title_card",
                narration_text="评析旁白中文字符七字吧" ,
                duration_ms=5000,
            )
        )
    beats[0].narration_text = "评析旁白中文字符" + "十"
    # Recompute exact char counts via helper to guarantee 0.65.
    from comiclens.core.normalize import count_clean_chars

    commentary_text = "原创评析旁白内容" * 4  # 32 clean chars? computed below
    # Build with explicit clean char totals
    c_text = "字" * 13
    d_text = "话" * 7
    beats = []
    for slot in range(4):
        beats.append(_beat(slot + 1, kind="title_card", narration_text=c_text, duration_ms=5000))
    for slot in range(4):
        beats.append(
            _beat(
                5 + slot,
                kind="raw_panel",
                track="clip_dialogue",
                narration_text=d_text,
                duration_ms=1500,
                panel_keys=[f"ep001:p_{slot + 1:03d}"],
            )
        )
    script = _script(beats)
    total = sum(count_clean_chars(b.narration_text) for b in script.beats)
    comm = sum(count_clean_chars(b.narration_text) for b in script.beats if b.track == "commentary")
    assert abs(comm / total - 0.65) < 1e-9
    report = guard.evaluate(script)
    metrics = _metrics_by_id(report)
    assert metrics["commentary_char_ratio"].passed is False
    assert abs(metrics["commentary_char_ratio"].actual_value - 0.65) < 0.001
    assert [m.metric_id for m in report.metrics if not m.passed] == ["commentary_char_ratio"]
    assert report.all_passed is False
    with pytest.raises(ComplianceBlockedError) as exc_info:
        assert_export_allowed(report, script.script_content_hash)
    assert "commentary_char_ratio" in str(exc_info.value)


def test_unique_panel_quote_ratio_25_percent_fails_only_that_metric(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path)
    long_text = "原创评析旁白白"
    beats: list[ScriptBeat] = []
    index = 1
    quoted = 0
    for group in range(7):
        # Each title card resets the raw run.
        beats.append(_beat(index, kind="title_card", narration_text="原创评析旁白内容非常深入细节。" * 3, duration_ms=6000))
        index += 1
        count = 4 if group < 6 else 1
        for offset in range(count):
            quoted += 1
            beats.append(
                _beat(
                    index,
                    kind="raw_panel",
                    track="clip_dialogue",
                    narration_text="对白四字",
                    duration_ms=1000,
                    panel_keys=[f"ep001:p_{quoted:03d}"],
                )
            )
            index += 1
    assert quoted == 25
    script = _script(beats)
    report = guard.evaluate(script)
    metrics = _metrics_by_id(report)
    assert metrics["unique_panel_quote_ratio"].actual_value == pytest.approx(0.25)
    assert metrics["unique_panel_quote_ratio"].passed is False
    assert [m.metric_id for m in report.metrics if not m.passed] == ["unique_panel_quote_ratio"]
    with pytest.raises(ComplianceBlockedError):
        assert_export_allowed(report, script.script_content_hash)


def test_seven_consecutive_raw_panels_fails_only_that_metric(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path)
    beats: list[ScriptBeat] = []
    commentary_long = "这是一段深入分析角色矛盾与悬念铺垫的原创旁白。" * 2
    for slot in range(3):
        beats.append(_beat(slot + 1, kind="title_card", narration_text=commentary_long, duration_ms=6000))
    for offset in range(7):
        beats.append(
            _beat(
                4 + offset,
                kind="raw_panel",
                track="clip_dialogue",
                narration_text="短对白内容",
                duration_ms=1000,
                panel_keys=[f"ep001:p_{offset + 1:03d}"],
            )
        )
    script = _script(beats)
    report = guard.evaluate(script)
    metrics = _metrics_by_id(report)
    assert metrics["max_consecutive_raw_panels"].actual_value == 7
    assert metrics["max_consecutive_raw_panels"].passed is False
    assert [m.metric_id for m in report.metrics if not m.passed] == ["max_consecutive_raw_panels"]
    with pytest.raises(ComplianceBlockedError):
        assert_export_allowed(report, script.script_content_hash)


def test_visual_card_duration_ratio_40_percent_fails_only_that_metric(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path)
    beats: list[ScriptBeat] = []
    commentary_text = "原创评析旁白占字数比例足够高" * 4
    # 4 cards * 2000ms = 8000; 4 raw * 3000ms = 12000 -> 0.40
    for slot in range(4):
        beats.append(_beat(slot + 1, kind="title_card", narration_text=commentary_text, duration_ms=2000))
    for offset in range(4):
        beats.append(
            _beat(
                5 + offset,
                kind="raw_panel",
                track="clip_dialogue",
                narration_text="对白内容四字",
                duration_ms=3000,
                panel_keys=[f"ep001:p_{offset + 1:03d}"],
            )
        )
    script = _script(beats)
    report = guard.evaluate(script)
    metrics = _metrics_by_id(report)
    assert metrics["visual_card_duration_ratio"].actual_value == pytest.approx(0.40)
    assert metrics["visual_card_duration_ratio"].passed is False
    assert [m.metric_id for m in report.metrics if not m.passed] == ["visual_card_duration_ratio"]
    with pytest.raises(ComplianceBlockedError):
        assert_export_allowed(report, script.script_content_hash)

    # Actual TTS durations flip the verdict deterministically.
    actual = {
        beat.beat_id: (4000 if beat.visual.kind == "title_card" else 1000)
        for beat in script.beats
    }
    actual_report = guard.evaluate(script, actual_durations_ms=actual)
    actual_metrics = _metrics_by_id(actual_report)
    assert actual_report.duration_source == "actual_tts"
    assert actual_metrics["visual_card_duration_ratio"].passed is True


def test_ending_spoiler_reference_fails_only_that_metric(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path)
    beats: list[ScriptBeat] = []
    commentary_text = "原创评析旁白占字数比例足够高" * 4
    for slot in range(4):
        beats.append(_beat(slot + 1, kind="title_card", narration_text=commentary_text, duration_ms=5000))
    keys = ["ep001:p_001", "ep005:p_018", "ep001:p_003", "ep005:p_020"]
    for offset, key in enumerate(keys):
        beats.append(
            _beat(
                5 + offset,
                kind="raw_panel",
                track="clip_dialogue",
                narration_text="短对白内容",
                duration_ms=1500,
                panel_keys=[key],
            )
        )
    script = _script(beats)
    report = guard.evaluate(script)
    metrics = _metrics_by_id(report)
    assert metrics["no_ending_spoiler"].passed is False
    assert metrics["no_ending_spoiler"].actual_value is False
    assert "ep005:p_018" in metrics["no_ending_spoiler"].details
    assert "ep005:p_020" in metrics["no_ending_spoiler"].details
    assert "ep001:p_001" not in metrics["no_ending_spoiler"].details
    assert [m.metric_id for m in report.metrics if not m.passed] == ["no_ending_spoiler"]
    with pytest.raises(ComplianceBlockedError):
        assert_export_allowed(report, script.script_content_hash)


def test_annotation_zoom_and_title_card_reset_raw_run(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path)
    beats: list[ScriptBeat] = []
    # 4 raw, annotation_zoom, 3 raw, title_card, 2 raw with repeated last key
    beats.extend(
        _beat(i + 1, kind="raw_panel", track="clip_dialogue", narration_text="短对白内容", duration_ms=1000, panel_keys=[f"ep001:p_{i + 1:03d}"])
        for i in range(4)
    )
    beats.append(
        _beat(5, kind="annotation_zoom", narration_text="原创评析旁白深入细节" * 4, duration_ms=6000, panel_keys=["ep002:p_001"])
    )
    beats.extend(
        _beat(5 + i, kind="raw_panel", track="clip_dialogue", narration_text="短对白内容", duration_ms=1000, panel_keys=[f"ep002:p_{i + 2:03d}"])
        for i in range(3)
    )
    beats.append(_beat(9, kind="title_card", narration_text="原创评析旁白深入细节" * 4, duration_ms=6000))
    beats.append(_beat(10, kind="raw_panel", track="clip_dialogue", narration_text="短对白内容", duration_ms=1000, panel_keys=["ep003:p_001"]))
    beats.append(_beat(11, kind="raw_panel", track="clip_dialogue", narration_text="短对白内容", duration_ms=1000, panel_keys=["ep003:p_001"]))
    script = _script(beats)
    report = guard.evaluate(script)
    metrics = _metrics_by_id(report)
    # adjacent repeated panel counts only once; reset groups never exceed 4
    assert metrics["max_consecutive_raw_panels"].actual_value == 4
    assert metrics["max_consecutive_raw_panels"].passed is True


def test_manual_override_requires_reason_and_stale_hash_still_blocks(tmp_path: Path) -> None:
    _, _, guard = _setup(tmp_path)
    normal = _valid_script()
    assert_export_allowed(guard.evaluate(normal), normal.script_content_hash)

    # break one metric: use 7 consecutive raw panels to force a red light
    beats: list[ScriptBeat] = []
    commentary_long = "这是一段深入分析角色矛盾与悬念铺垫的原创旁白。" * 2
    for slot in range(3):
        beats.append(_beat(slot + 1, kind="title_card", narration_text=commentary_long, duration_ms=6000))
    for offset in range(7):
        beats.append(
            _beat(4 + offset, kind="raw_panel", track="clip_dialogue", narration_text="短对白内容", duration_ms=1000, panel_keys=[f"ep001:p_{offset + 1:03d}"])
        )
    script = _script(beats)
    report = guard.evaluate(script)
    assert report.all_passed is False

    with pytest.raises(ValueError):
        apply_manual_override(report, "太短")
    with pytest.raises(ValueError):
        apply_manual_override(report, "  abc  ")

    overridden = apply_manual_override(report, "人工核实该镜头仅作背景虚化")
    assert overridden.manual_override is True
    assert overridden.override_reason == "人工核实该镜头仅作背景虚化"
    assert overridden.all_passed is False
    assert_export_allowed(overridden, script.script_content_hash)

    # modify script → hash changes → stale report must still block
    modified_beats = [beat.model_copy(update={"narration_text": "被修改后的台词内容" if beat.narration_text.startswith("短对白") else beat.narration_text}) for beat in script.beats]
    modified_beats = [
        beat.model_copy(update={"tts_text": beat.narration_text}) for beat in modified_beats
    ]
    modified = ProjectScript.model_validate(
        {**script.model_dump(mode="json"), "beats": [b.model_dump(mode="json") for b in modified_beats]}
    )
    modified = modified.model_copy(update={"script_content_hash": compute_script_content_hash(modified)})
    assert modified.script_content_hash != script.script_content_hash
    with pytest.raises(StaleComplianceReportError):
        assert_export_allowed(overridden, modified.script_content_hash)
