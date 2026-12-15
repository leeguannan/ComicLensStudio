"""M2-T1: project workspace management and cross-episode corpus digest."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from comiclens.core.panel_resolver import PanelResolver
from comiclens.core.schemas import (
    HighlightClipRange,
    ProjectConfig,
    ProjectScript,
    ScriptBeat,
    VisualDirective,
)
from comiclens.studio.corpus_digest import (
    build_planner_digest,
    build_scriptwriter_context,
)
from comiclens.studio.project_store import (
    compute_script_content_hash,
    compute_tail_spoiler_keys,
    init_project,
    load_compliance_report,
    load_editorial_plan,
    load_project,
    load_script,
    project_root_for,
    save_compliance_report,
    save_editorial_plan,
    save_script,
)
from comiclens.core.schemas import (
    AnalysisDimension,
    ComplianceMetricResult,
    ComplianceReport,
    EditorialPlan,
)


def _write_episode_corpus(
    series_root: Path,
    *,
    episode_no: int,
    panel_count: int,
    high_drama_every: int = 3,
    invalid_indexes: tuple[int, ...] = (),
) -> None:
    episode_dir = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"
    panels_dir = episode_dir / "02_panels"
    vision_dir = episode_dir / "03_vision"
    panels_dir.mkdir(parents=True, exist_ok=True)
    vision_dir.mkdir(parents=True, exist_ok=True)

    panels: list[dict[str, Any]] = []
    visions: list[dict[str, Any]] = []
    valid_count = 0
    for index in range(1, panel_count + 1):
        key = f"ep{episode_no:03d}:p_{index:03d}"
        invalid = index in invalid_indexes
        if not invalid:
            valid_count += 1
        panels.append(
            {
                "panel_key": key,
                "episode_no": episode_no,
                "panel_index": index,
                "image_relpath": f"corpus/episodes/ep_{episode_no:03d}/02_panels/p_{index:03d}.png",
                "width": 800,
                "height": 1200,
                "content_sha256": (f"{episode_no:03d}{index:03d}" * 20)[:64],
                "is_blank": invalid,
                "is_ultra_thin": False,
                "is_blacklisted": False,
            }
        )
        if invalid:
            continue
        score = 5 if index % high_drama_every == 0 else (2 if index % 2 else 3)
        visions.append(
            {
                "panel_key": key,
                "content_sha256": (f"{episode_no:03d}{index:03d}" * 20)[:64],
                "vision_model": "qwen3.7-plus",
                "prompt_version": "v1-test",
                "scene_summary": f"第{episode_no}话第{index}格：雨夜中对峙升级。",
                "characters_visible": ["林夏", "顾沉"],
                "dramatic_score": score,
                "key_focus_bbox": [0.1, 0.2, 0.8, 0.9],
                "dialogues": [
                    {
                        "speaker": "林夏",
                        "kind": "dialogue",
                        "original_text": f"원문 {episode_no}-{index}",
                        "translated_text": f"你终于来了（第{episode_no}话第{index}格）。",
                        "emotion": "angry",
                    }
                ],
                "untranslated_warnings": [],
            }
        )
    (panels_dir / "panels.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "s1",
                "episode_no": episode_no,
                "total_panels": panel_count,
                "valid_panel_count": valid_count,
                "panels": panels,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (vision_dir / "vision.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "s1",
                "episode_no": episode_no,
                "vision_model": "qwen3.7-plus",
                "prompt_version": "v1-test",
                "panels": visions,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_catalog(series_root: Path, episode_nos: list[int]) -> None:
    corpus_dir = series_root / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    (corpus_dir / "catalog.json").write_text(
        json.dumps(
            {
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
                    for number in episode_nos
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _make_series(series_root: Path, episode_nos: list[int] | None = None) -> None:
    numbers = episode_nos or [1, 2, 3, 4, 5]
    _write_catalog(series_root, numbers)
    for number in numbers:
        invalid = (2,) if number == 1 else ()
        _write_episode_corpus(
            series_root, episode_no=number, panel_count=20, invalid_indexes=invalid
        )


def test_init_project_creates_plane2_layout_and_rejects_bad_input(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)

    config = init_project(
        series_root,
        series_id="s1",
        project_id="proj_001_005",
        source_episodes=[5, 1, 3, 3, 2, 4],
    )
    assert isinstance(config, ProjectConfig)
    assert config.source_episodes == [1, 2, 3, 4, 5]
    assert config.mode == "deep_commentary"
    assert config.aspect_ratio == "16:9"
    assert config.created_at

    project_root = series_root / "projects" / "proj_001_005"
    for rel in ("01_plan", "02_script", "03_visuals/cards", "04_timeline", "05_out"):
        assert (project_root / rel).is_dir()
    raw_project = (project_root / "project.json").read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_project
    loaded = load_project(series_root, "proj_001_005")
    assert loaded == config

    with pytest.raises(NotImplementedError, match="promo_hook 将在 v2 阶段实现"):
        init_project(
            series_root,
            series_id="s1",
            project_id="proj_promo",
            source_episodes=[1],
            mode="promo_hook",
        )
    for bad_id in ("a/b", "a\\b", "../etc", "..", "."):
        with pytest.raises(ValueError):
            project_root_for(series_root, bad_id)

    # missing / not-ingested episode is rejected
    with pytest.raises(Exception):
        init_project(
            series_root,
            series_id="s1",
            project_id="proj_bad",
            source_episodes=[1, 99],
        )


def test_project_artifacts_atomic_round_trip(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1])

    plan = EditorialPlan(
        project_id="p1",
        core_thesis="反转",
        title_candidates=["标题一", "标题二", "标题三"],
        opening_hook="钩子",
        opening_hook_panel_keys=["ep001:p_001"],
        highlight_clips=[
            HighlightClipRange(
                clip_id="clip_01",
                title="名场面",
                start_panel_key="ep001:p_003",
                end_panel_key="ep001:p_004",
                panel_keys=["ep001:p_003", "ep001:p_004"],
                explosion_reason="张力",
            )
        ],
        analysis_dimensions=[
            AnalysisDimension(dim_id="dim_01", heading="一号", thesis="论点一", evidence_panel_keys=["ep001:p_001"]),
            AnalysisDimension(dim_id="dim_02", heading="二号", thesis="论点二", evidence_panel_keys=[]),
        ],
    )
    save_editorial_plan(series_root, "p1", plan)
    assert load_editorial_plan(series_root, "p1") == plan

    beat = ScriptBeat(
        beat_id="b_001",
        section_id="hook",
        track="commentary",
        audio_scene="analysis_dry",
        speaker="narrator",
        narration_text="这是一个干净的字幕。",
        tts_text="这是一个干净的字幕。",
        visual=VisualDirective(kind="title_card"),
    )
    script = ProjectScript(project_id="p1", selected_title="标题二", beats=[beat])
    script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
    save_script(series_root, "p1", script)
    assert load_script(series_root, "p1") == script

    metric = ComplianceMetricResult(
        metric_id="no_ending_spoiler",
        label="结局禁区",
        actual_value=True,
        threshold_desc="无违规",
        passed=True,
    )
    report = ComplianceReport(
        project_id="p1",
        script_content_hash=script.script_content_hash,
        evaluated_at="2026-01-01T00:00:00Z",
        metrics=[metric],
        all_passed=True,
    )
    save_compliance_report(series_root, "p1", report)
    assert load_compliance_report(series_root, "p1") == report


def test_compute_tail_spoiler_keys_edge_cases(tmp_path: Path) -> None:
    root_20 = tmp_path / "s20"
    _write_catalog(root_20, [1])
    _write_episode_corpus(root_20, episode_no=1, panel_count=20)
    resolver = PanelResolver(root_20)

    tail = compute_tail_spoiler_keys(resolver, [1], 0.15)
    # math.ceil(20 * 0.15) == 3 -> last 3 panels
    assert tail == ["ep001:p_018", "ep001:p_019", "ep001:p_020"]
    assert compute_tail_spoiler_keys(resolver, [1], 0.0) == []
    assert compute_tail_spoiler_keys(resolver, [1], -0.1) == []

    root_7 = tmp_path / "s7"
    _write_catalog(root_7, [1])
    _write_episode_corpus(root_7, episode_no=1, panel_count=7)
    tail_7 = compute_tail_spoiler_keys(PanelResolver(root_7), [1], 0.15)
    # ceil(7 * 0.15) = 2 -> last 2 panels
    assert tail_7 == ["ep001:p_006", "ep001:p_007"]

    root_0 = tmp_path / "s0"
    _write_catalog(root_0, [1])
    _write_episode_corpus(root_0, episode_no=1, panel_count=0)
    assert compute_tail_spoiler_keys(PanelResolver(root_0), [1], 0.15) == []


def test_build_planner_digest_filters_invalid_marks_spoilers_and_is_relative(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    digest = build_planner_digest(series_root, [1, 2, 3, 4, 5], tail_ratio=0.15)

    assert digest.total_valid_panels == 99
    assert len(digest.valid_panel_keys) == 99
    assert "ep001:p_002" not in digest.valid_panel_keys
    assert len(digest.tail_spoiler_keys) == 3
    assert digest.tail_spoiler_keys == ["ep005:p_018", "ep005:p_019", "ep005:p_020"]
    assert len(digest.high_drama_panel_keys) == 5 * 6 - 1
    assert all(key not in digest.tail_spoiler_keys for key in digest.high_drama_panel_keys)
    assert "ep001:p_002" not in digest.text
    for key in digest.tail_spoiler_keys:
        line = [item for item in digest.text.splitlines() if key in item][0]
        assert "[禁止引用-结局禁区]" in line
    assert "[ep001:p_003|剧烈度5]" in digest.text
    assert "你终于来了（第1话第1格）。" in digest.text
    assert str(tmp_path) not in digest.text


def test_build_scriptwriter_context_full_detail_only_for_selected(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    selected = ["ep001:p_003", "ep002:p_006", "ep005:p_012"]
    context = build_scriptwriter_context(series_root, [1, 2, 3, 4, 5], selected)

    assert [item.panel_key for item in context.selected_panels] == selected
    assert len(context.unselected_panel_keys) == 96
    assert len(context.episode_summaries) == 5
    for item in context.selected_panels:
        assert item.original_text
        assert item.translated_text
        assert item.scene_summary
        assert item.key_focus_bbox == [0.1, 0.2, 0.8, 0.9]
        assert item.dialogues[0]["speaker"] == "林夏"
        assert item.dialogues[0]["emotion"] == "angry"
        assert not item.image_relpath.startswith("/")
    assert str(tmp_path) not in context.text


def test_compute_script_content_hash_changes_with_narration_or_panel_keys() -> None:
    def build(narration: str, panel_keys: list[str]) -> ProjectScript:
        beat = ScriptBeat(
            beat_id="b_001",
            section_id="hook",
            track="commentary",
            audio_scene="analysis_dry",
            speaker="narrator",
            narration_text=narration,
            tts_text=narration,
            visual=VisualDirective(kind="raw_panel", panel_keys=panel_keys),
        )
        return ProjectScript(project_id="p1", selected_title="标题", beats=[beat])

    base = build("第一版旁白文字", ["ep001:p_001"])
    hash_base = compute_script_content_hash(base)
    assert len(hash_base) == 64
    assert hash_base == hash_base.lower()
    assert hash_base == compute_script_content_hash(base)

    changed_text = build("第二版旁白文字", ["ep001:p_001"])
    assert compute_script_content_hash(changed_text) != hash_base
    changed_panels = build("第一版旁白文字", ["ep001:p_003"])
    assert compute_script_content_hash(changed_panels) != hash_base
    beat_dump = base.beats[0].model_dump(mode="json")
    beat_dump["visual"].pop("rendered_card_relpath", None)  # 派生字段不参与内容指纹
    assert hash_base == hashlib.sha256(
        json.dumps(
            {
                "project_id": "p1",
                "mode": "deep_commentary",
                "selected_title": "标题",
                "beats": [beat_dump],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
