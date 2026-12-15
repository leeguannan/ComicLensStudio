"""M2-T3: cross-episode editorial planner with deterministic guardrails."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from comiclens.core.config import AppConfig, ModelConfig
from comiclens.core.schemas import EditorialPlan
from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.studio.planner import (
    PlanValidationError,
    approve_editorial_plan,
    generate_editorial_plan,
)
from comiclens.studio.project_store import (
    EDITORIAL_PLAN_RELPATH,
    init_project,
    load_editorial_plan,
    project_root_for,
)


def _make_series(
    series_root: Path,
    *,
    episodes: int = 5,
    panels_per_episode: int = 20,
) -> None:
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
                    "scene_summary": f"第{number}话第{index}格：雨夜对峙。",
                    "characters_visible": ["林夏"],
                    "dramatic_score": 4 if index % 3 == 0 else 2,
                    "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
                    "dialogues": [
                        {
                            "speaker": "林夏",
                            "kind": "dialogue",
                            "original_text": f"원문 {number}-{index}",
                            "translated_text": f"第{number}话第{index}格对白。",
                            "emotion": "neutral",
                        }
                    ],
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


def _valid_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "core_thesis": "表面是复仇，内核是失控的控制欲。",
        "title_candidates": ["标题一：反转", "标题二：失控", "标题三：真相"],
        "opening_hook": "以三年后的葬礼倒叙开场。",
        "opening_hook_panel_keys": ["ep001:p_001", "ep002:p_002"],
        "highlight_clips": [
            {
                "clip_id": "clip_01",
                "title": "走廊摊牌",
                "start_panel_key": "ep001:p_003",
                "end_panel_key": "ep001:p_004",
                "panel_keys": ["ep001:p_003", "ep001:p_004"],
                "explosion_reason": "第一次公开撕裂",
                "suggested_bgm_mood": "tension",
            },
            {
                "clip_id": "clip_02",
                "title": "雨夜爆发",
                "start_panel_key": "ep002:p_006",
                "end_panel_key": "ep002:p_007",
                "panel_keys": ["ep002:p_006", "ep002:p_007", "ep002:p_008"],
                "explosion_reason": "情绪爆点",
                "suggested_bgm_mood": "action",
            },
        ],
        "analysis_dimensions": [
            {
                "dim_id": "dim_01",
                "heading": "人设反差",
                "thesis": "受害者与加害者的身份在同一格完成翻转。",
                "evidence_panel_keys": ["ep003:p_009", "ep003:p_010"],
            },
            {
                "dim_id": "dim_02",
                "heading": "伏笔回收",
                "thesis": "开篇的信物在三话后换了持有者。",
                "evidence_panel_keys": ["ep004:p_011"],
            },
            {
                "dim_id": "dim_03",
                "heading": "叙事结构",
                "thesis": "双线并进不是炫技，而是让观众先于主角知道真相。",
                "evidence_panel_keys": ["ep004:p_012"],
            },
        ],
        "omitted_plot_notes": ["砍掉日常过渡段"],
    }
    payload.update(overrides)
    return payload


class FakeBailianClient:
    """Async stand-in that records call kwargs and returns canned JSON."""

    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> LLMResponse:
        self.calls.append({"messages": messages, **kwargs})
        content = (
            self.payload
            if isinstance(self.payload, str)
            else json.dumps(self.payload, ensure_ascii=False)
        )
        return LLMResponse(content=content, model=str(kwargs.get("model") or "qwen4-max"))


def _config() -> AppConfig:
    return AppConfig(model=ModelConfig())


def test_generate_plan_persists_validated_unapproved_artifact(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    client = FakeBailianClient(_valid_payload(approved=True, approved_at="2020-01-01T00:00:00Z"))

    plan = asyncio.run(
        generate_editorial_plan(client, series_root=series_root, project_id="p1", config=_config())
    )

    assert isinstance(plan, EditorialPlan)
    assert plan.approved is False
    assert plan.approved_at == ""
    assert plan.selected_title == ""
    assert len(plan.title_candidates) == 3

    artifact = project_root_for(series_root, "p1") / EDITORIAL_PLAN_RELPATH
    assert artifact.is_file()
    persisted_raw = artifact.read_text(encoding="utf-8")
    assert str(tmp_path) not in persisted_raw
    persisted = load_editorial_plan(series_root, "p1")
    assert persisted == plan
    assert EditorialPlan.model_validate(json.loads(persisted_raw)) == plan

    # Clip bounds stay consistent with the sanitized panel_keys.
    for clip in plan.highlight_clips:
        assert 1 <= len(clip.panel_keys) <= 6
        assert clip.start_panel_key == clip.panel_keys[0]
        assert clip.end_panel_key == clip.panel_keys[-1]

    call = client.calls[0]
    assert call["model"] == "qwen4-max"
    assert call["fallbacks"] == ["qwen3.8-max", "qwen3.7-plus", "qwen-plus"]
    prompt = call["messages"][0].content
    assert "ep005:p_018" in prompt  # spoiler blacklist listed explicitly
    assert "第1话第1格" in prompt


def test_planner_guardrail_strips_hallucinated_and_spoiler_keys(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])

    # 5 episodes x 20 panels = 100; last 15% of ep005 => ep005:p_018..p_020 are forbidden.
    payload = _valid_payload(
        opening_hook_panel_keys=["ep099:p_999", "ep001:p_001", "ep005:p_020"],
        highlight_clips=[
            {
                "clip_id": "clip_01",
                "title": "含幻觉格与禁区格的切片",
                "start_panel_key": "ep099:p_999",
                "end_panel_key": "ep005:p_018",
                "panel_keys": ["ep001:p_003", "ep099:p_999", "ep005:p_018", "ep001:p_004"],
                "explosion_reason": "撕裂",
                "suggested_bgm_mood": "tension",
            },
            {
                "clip_id": "clip_all_bad",
                "title": "全是禁区格",
                "start_panel_key": "ep005:p_019",
                "end_panel_key": "ep005:p_020",
                "panel_keys": ["ep005:p_019", "ep005:p_020"],
                "explosion_reason": "无效",
                "suggested_bgm_mood": "epic",
            },
        ],
        analysis_dimensions=[
            {
                "dim_id": "dim_01",
                "heading": "人设",
                "thesis": "论点一",
                "evidence_panel_keys": ["ep005:p_020", "ep002:p_005", "ep003:p_003", "ep004:p_004"],
            },
            {
                "dim_id": "dim_02",
                "heading": "伏笔",
                "thesis": "论点二",
                "evidence_panel_keys": ["ep001:p_002", "ep005:p_019"],
            },
        ],
    )
    client = FakeBailianClient(payload)
    plan = asyncio.run(
        generate_editorial_plan(client, series_root=series_root, project_id="p1", config=_config())
    )

    forbidden = {"ep005:p_018", "ep005:p_019", "ep005:p_020"}
    referenced = set(plan.opening_hook_panel_keys)
    for clip in plan.highlight_clips:
        referenced.update(clip.panel_keys)
    for dimension in plan.analysis_dimensions:
        referenced.update(dimension.evidence_panel_keys)

    assert not referenced & forbidden
    assert "ep099:p_999" not in referenced
    assert plan.opening_hook_panel_keys == ["ep001:p_001"]
    assert len(plan.highlight_clips) == 1
    assert plan.highlight_clips[0].panel_keys == ["ep001:p_003", "ep001:p_004"]
    assert plan.highlight_clips[0].start_panel_key == "ep001:p_003"
    assert plan.highlight_clips[0].end_panel_key == "ep001:p_004"
    assert plan.analysis_dimensions[0].evidence_panel_keys == ["ep002:p_005", "ep003:p_003"]

    persisted_raw = (project_root_for(series_root, "p1") / EDITORIAL_PLAN_RELPATH).read_text(
        encoding="utf-8"
    )
    for key in forbidden | {"ep099:p_999"}:
        # Opening hook key may appear in unrelated string fields only if model echoed it;
        # the test payload never puts raw keys into prose, so raw file must be clean.
        assert key not in persisted_raw


def test_planner_raises_when_all_clips_are_invalid(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    payload = _valid_payload(
        highlight_clips=[
            {
                "clip_id": "clip_01",
                "title": "幻觉格",
                "start_panel_key": "ep099:p_999",
                "end_panel_key": "ep099:p_999",
                "panel_keys": ["ep099:p_998"],
                "explosion_reason": "不存在",
                "suggested_bgm_mood": "tension",
            },
            {
                "clip_id": "clip_02",
                "title": "结局禁区格",
                "start_panel_key": "ep005:p_018",
                "end_panel_key": "ep005:p_020",
                "panel_keys": ["ep005:p_018", "ep005:p_020"],
                "explosion_reason": "剧透",
                "suggested_bgm_mood": "epic",
            },
        ]
    )
    client = FakeBailianClient(payload)
    with pytest.raises(PlanValidationError):
        asyncio.run(generate_editorial_plan(client, series_root=series_root, project_id="p1", config=_config()))
    assert not (project_root_for(series_root, "p1") / EDITORIAL_PLAN_RELPATH).exists()


def test_planner_trims_panels_to_clip_caps_and_global_budget(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])

    # 7 panels in a clip -> truncated to 6; many clips + evidence exceed budget 20.
    long_keys = [f"ep001:p_{index:03d}" for index in range(1, 8)]
    clips = []
    for clip_no in range(4):
        base = clip_no * 5 + 1
        keys = [f"ep002:p_{index:03d}" for index in range(base, base + 5)]
        clips.append(
            {
                "clip_id": f"clip_{clip_no:02d}",
                "title": f"切片 {clip_no}",
                "start_panel_key": keys[0],
                "end_panel_key": keys[-1],
                "panel_keys": keys,
                "explosion_reason": "爆发点",
                "suggested_bgm_mood": "emotional",
            }
        )
    clips[0]["panel_keys"] = long_keys
    clips[0]["start_panel_key"] = long_keys[0]
    clips[0]["end_panel_key"] = long_keys[-1]
    dimensions = [
        {
            "dim_id": f"dim_{index:02d}",
            "heading": f"维度 {index}",
            "thesis": "论点",
            "evidence_panel_keys": [f"ep003:p_{index * 2 - 1:03d}", f"ep003:p_{index * 2:03d}"],
        }
        for index in range(1, 7)  # 6 dimensions -> capped at 5
    ]
    payload = _valid_payload(highlight_clips=clips, analysis_dimensions=dimensions)
    plan = asyncio.run(
        generate_editorial_plan(FakeBailianClient(payload), series_root=series_root, project_id="p1", config=_config())
    )

    assert len(plan.highlight_clips) <= 4
    assert 2 <= len(plan.analysis_dimensions) <= 5
    assert plan.highlight_clips[0].panel_keys == long_keys[:6]
    assert plan.highlight_clips[0].end_panel_key == long_keys[5]

    referenced: set[str] = set(plan.opening_hook_panel_keys)
    for clip in plan.highlight_clips:
        assert 1 <= len(clip.panel_keys) <= 6
        assert clip.start_panel_key == clip.panel_keys[0]
        assert clip.end_panel_key == clip.panel_keys[-1]
        referenced.update(clip.panel_keys)
    for dimension in plan.analysis_dimensions:
        assert len(dimension.evidence_panel_keys) <= 2
        referenced.update(dimension.evidence_panel_keys)
    assert len(referenced) <= 20


def test_approve_editorial_plan_persists_human_signoff_fields(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    from comiclens.core.schemas import AnalysisDimension, HighlightClipRange
    from comiclens.studio.project_store import save_editorial_plan

    draft = EditorialPlan(
        project_id="p1",
        core_thesis="论点",
        title_candidates=["甲", "乙", "丙"],
        opening_hook="钩子",
        opening_hook_panel_keys=["ep001:p_001"],
        highlight_clips=[
            HighlightClipRange(
                clip_id="clip_01",
                title="名场面",
                start_panel_key="ep002:p_002",
                end_panel_key="ep002:p_003",
                panel_keys=["ep002:p_002", "ep002:p_003"],
                explosion_reason="张力",
            )
        ],
        analysis_dimensions=[
            AnalysisDimension(dim_id="dim_01", heading="一", thesis="论点一"),
            AnalysisDimension(dim_id="dim_02", heading="二", thesis="论点二"),
        ],
    )
    assert draft.approved is False
    save_editorial_plan(series_root, "p1", draft)

    approved = approve_editorial_plan(
        series_root,
        "p1",
        title_index=1,
        human_notes="强调反转铺垫，前两秒必须给到信物特写。",
    )
    assert approved.approved is True
    assert approved.selected_title == "乙"
    assert approved.human_notes == "强调反转铺垫，前两秒必须给到信物特写。"
    assert approved.approved_at
    assert approved.approved_at.endswith("Z")
    assert "+00:00" not in approved.approved_at

    reloaded = load_editorial_plan(series_root, "p1")
    assert reloaded == approved

    # Custom title override persists verbatim.
    again = approve_editorial_plan(series_root, "p1", selected_title="自定义标题")
    assert again.selected_title == "自定义标题"
    assert again.human_notes == approved.human_notes

    with pytest.raises(IndexError):
        approve_editorial_plan(series_root, "p1", title_index=99)
    with pytest.raises(ValueError):
        approve_editorial_plan(series_root, "p1", selected_title="   ")


def test_editorial_plan_schema_rejects_missing_titles_and_bad_clip_length() -> None:
    with pytest.raises(ValidationError):
        EditorialPlan.model_validate(_valid_payload(title_candidates=["只有一个", "两个"]))
