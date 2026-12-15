"""M2-T4: dual-track scriptwriter with deterministic post-processing."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from comiclens.core.config import AppConfig, ModelConfig
from comiclens.core.schemas import ComplianceReport, EditorialPlan, ProjectScript
from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.studio.planner import approve_editorial_plan
from comiclens.studio.project_store import (
    COMPLIANCE_REPORT_RELPATH,
    SCRIPT_RELPATH,
    compute_script_content_hash,
    init_project,
    load_compliance_report,
    load_script,
    project_root_for,
    save_editorial_plan,
)
from comiclens.studio.scriptwriter import (
    DEFAULT_ANNOTATION_BBOX,
    PlanNotApprovedError,
    ScriptValidationError,
    extract_focused_review_cards,
    generate_script,
)


def _make_series(
    series_root: Path,
    *,
    episodes: int = 5,
    panels_per_episode: int = 20,
    no_focus_bbox: tuple[int, int] | None = None,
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
            focus_bbox = (
                None if no_focus_bbox == (number, index) else [0.1, 0.1, 0.9, 0.9]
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
                    "key_focus_bbox": focus_bbox,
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


def _plan_payload() -> dict[str, Any]:
    return {
        "project_id": "p1",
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
                "end_panel_key": "ep002:p_008",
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
                "evidence_panel_keys": ["ep004:p_011", "ep004:p_012"],
            },
        ],
    }


def _approve_plan(series_root: Path) -> EditorialPlan:
    plan = EditorialPlan.model_validate(_plan_payload())
    save_editorial_plan(series_root, "p1", plan)
    return approve_editorial_plan(
        series_root, "p1", title_index=1, human_notes="强调信物的三次易手与伏笔回收。"
    )


def _script_payload() -> dict[str, Any]:
    return {
        "beats": [
            {
                "beat_id": "b001",
                "section_id": "hook",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们不妨从头看起。",
                "tts_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们不妨从头看起。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "title_card",
                    "panel_keys": [],
                    "card_headline": "复仇的外壳",
                    "card_subtext": "内核是失控的控制欲",
                },
            },
            {
                "beat_id": "b002",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "林夏",
                "audio_scene": "analysis_dry",
                "narration_text": "你根本不知道自己在做什么。",
                "tts_text": "你根本不知道自己在做什么。",
                "emotion": "angry",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep001:p_003"],
                },
            },
            {
                "beat_id": "b003",
                "section_id": "body",
                "track": "commentary",
                "speaker": "林夏",
                "audio_scene": "drama_clip",
                "narration_text": "注意她眼角的泪光<#0.5#>与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "tts_text": "注意她眼角的泪光<#0.5#>与攥紧的指节，[sfx:heartbeat]这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "emotion": "sad",
                "speed": 1.0,
                "visual": {
                    "kind": "annotation_zoom",
                    "panel_keys": ["ep001:p_004"],
                    "annotation_bbox": None,
                },
            },
            {
                "beat_id": "b004",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "tts_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "emotion": "surprised",
                "speed": 1.0,
                "visual": {
                    "kind": "split_compare",
                    "panel_keys": ["ep002:p_006", "ep003:p_009"],
                    "compare_labels": ["第一话的信物", "三话后的持有者"],
                },
            },
            {
                "beat_id": "b005",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "顾北",
                "audio_scene": "analysis_dry",
                "narration_text": "把它还给我，这不是你该碰的东西。",
                "tts_text": "把它还给我，这不是你该碰的东西。",
                "emotion": "angry",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep002:p_007"],
                },
            },
            {
                "beat_id": "b006",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "很多人只看到她摔门而去，却没注意到门缝里那半张没烧尽的照片，故事的因果从这一刻开始倒置。",
                "tts_text": "很多人只看到她摔门而去，却没注意到门缝里那半张没烧尽的照片，故事的因果从这一刻开始倒置。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep003:p_003"],
                },
            },
            {
                "beat_id": "b007",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "真正的加害者从来不在明面上，而是那个替她递刀的人。",
                "tts_text": "真正的加害者从来不在明面上，而是那个替她递刀的人。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "title_card",
                    "panel_keys": [],
                    "card_headline": "递刀的人",
                    "card_subtext": "真正的加害者从不在明面",
                },
            },
            {
                "beat_id": "b008",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "",
                "audio_scene": "drama_clip",
                "narration_text": "原来你早就知道了。",
                "tts_text": "原来你早就知道了。",
                "emotion": "surprised",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep004:p_011"],
                },
            },
            {
                "beat_id": "b009",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "放大看背景墙上的时钟停在十点十五分，恰好与第一话母亲出事的时间吻合，这不是巧合。",
                "tts_text": "放大看背景墙上的时钟停在十点十五分，恰好与第一话母亲出事的时间吻合，这不是巧合。",
                "emotion": "surprised",
                "speed": 1.0,
                "visual": {
                    "kind": "annotation_zoom",
                    "panel_keys": ["ep004:p_012"],
                    "annotation_bbox": None,
                },
            },
            {
                "beat_id": "b010",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "顾北",
                "audio_scene": "drama_clip",
                "narration_text": "别回头。",
                "tts_text": "别回头。",
                "emotion": "fearful",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep005:p_013"],
                },
            },
            {
                "beat_id": "b011",
                "section_id": "ending",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "当受害者学会用同样的规则反击，整个故事就不再是复仇而是轮回。",
                "tts_text": "当受害者学会用同样的规则反击，整个故事就不再是复仇而是轮回。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "title_card",
                    "panel_keys": [],
                    "card_headline": "复仇还是轮回",
                    "card_subtext": "规则之下的反击",
                },
            },
            {
                "beat_id": "b012",
                "section_id": "ending",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "到这里，所有线索都已经指向同一个方向，但真相真的只是我们看到的这样吗，下一期我们继续往下拆。",
                "tts_text": "",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep005:p_016"],
                },
            },
        ]
    }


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
        return LLMResponse(
            content=content,
            model=str(kwargs.get("model") or "qwen3.7-plus"),
            finish_reason="stop",
        )


def _config() -> AppConfig:
    return AppConfig(model=ModelConfig())


def test_unapproved_plan_blocks_script_generation(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    plan = EditorialPlan.model_validate(_plan_payload())
    assert plan.approved is False
    save_editorial_plan(series_root, "p1", plan)
    client = FakeBailianClient(_script_payload())

    with pytest.raises(PlanNotApprovedError):
        asyncio.run(
            generate_script(client, series_root=series_root, project_id="p1", config=_config())
        )

    assert client.calls == []
    assert not (project_root_for(series_root, "p1") / SCRIPT_RELPATH).exists()


def test_generate_script_normalizes_dual_tracks_and_passes_compliance(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root, no_focus_bbox=(4, 12))
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    plan = _approve_plan(series_root)
    assert plan.approved is True and plan.selected_title == "标题二：失控"
    client = FakeBailianClient(_script_payload())

    script, report = asyncio.run(
        generate_script(client, series_root=series_root, project_id="p1", config=_config())
    )

    assert isinstance(script, ProjectScript)
    assert isinstance(report, ComplianceReport)
    assert len(script.beats) == 12
    beats = {beat.beat_id: beat for beat in script.beats}

    # <=> track / speaker / audio_scene normalization
    for beat in script.beats:
        if beat.track == "commentary":
            assert beat.speaker == "narrator"
            assert beat.audio_scene == "analysis_dry"
        else:
            assert beat.audio_scene == "drama_clip"
    assert beats["b002"].speaker == "林夏"
    assert beats["b008"].speaker == "unknown"

    # <=> dual-text isolation: subtitle stays clean, TTS keeps tags, no write-back.
    assert "<#0.5#>" not in beats["b003"].narration_text
    assert beats["b003"].narration_text == "注意她眼角的泪光与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。"
    assert beats["b003"].tts_text == (
        "注意她眼角的泪光<#0.5#>与攥紧的指节，[sfx:heartbeat]"
        "这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。"
    )
    assert beats["b012"].tts_text == beats["b012"].narration_text  # empty TTS copies clean narration
    for beat in script.beats:
        assert "<#" not in beat.narration_text and "[sfx:" not in beat.narration_text

    # <=> annotation_bbox fallbacks: vision key_focus_bbox, then default.
    assert beats["b003"].visual.annotation_bbox == [0.1, 0.1, 0.9, 0.9]
    assert beats["b009"].visual.annotation_bbox == list(DEFAULT_ANNOTATION_BBOX)

    # <=> deterministic durations: 220ms/clean char/speed + pauses, floor 800ms.
    assert beats["b003"].estimated_duration_ms == 39 * 220 + 500
    assert beats["b010"].estimated_duration_ms == 800
    assert beats["b001"].estimated_duration_ms == 41 * 220

    # <=> persisted script + hash + synced compliance report.
    project_dir = project_root_for(series_root, "p1")
    script_raw = (project_dir / SCRIPT_RELPATH).read_text(encoding="utf-8")
    assert str(tmp_path) not in script_raw
    persisted = load_script(series_root, "p1")
    assert persisted == script
    assert script.script_content_hash == compute_script_content_hash(script)
    assert len(script.script_content_hash) == 64
    assert (project_dir / COMPLIANCE_REPORT_RELPATH).is_file()
    persisted_report = load_compliance_report(series_root, "p1")
    assert persisted_report == report
    assert report.script_content_hash == script.script_content_hash
    assert report.all_passed is True
    assert len(report.metrics) == 5
    assert all(metric.passed for metric in report.metrics)
    assert report.duration_source == "estimated"
    assert len(report.quoted_panel_keys) == 10

    # <=> request parameters
    call = client.calls[0]
    assert call["model"] == "qwen3.7-plus"
    assert call["fallbacks"] == ["qwen-plus"]
    prompt = call["messages"][0].content
    assert "ep005:p_018" in prompt and "ep005:p_020" in prompt
    assert "强调信物的三次易手与伏笔回收。" in prompt
    assert "复仇的外壳" not in prompt  # prompt never leaks the answer script

    # <=> selective HITL cards only from script references
    cards = extract_focused_review_cards(series_root, "p1")
    assert len(cards) == 10
    assert {card["panel_key"] for card in cards} == {
        "ep001:p_003",
        "ep001:p_004",
        "ep002:p_006",
        "ep003:p_009",
        "ep002:p_007",
        "ep003:p_003",
        "ep004:p_011",
        "ep004:p_012",
        "ep005:p_013",
        "ep005:p_016",
    }
    by_key = {card["panel_key"]: card for card in cards}
    assert by_key["ep001:p_004"]["beat_ids"] == ["b003"]
    assert "第1话第4格对白。" in by_key["ep001:p_004"]["translated_text"]
    assert "원문 1-4" in by_key["ep001:p_004"]["original_text"]
    assert by_key["ep001:p_004"]["scene_summary"]
    assert by_key["ep001:p_004"]["key_focus_bbox"] == [0.1, 0.1, 0.9, 0.9]
    assert by_key["ep004:p_012"]["key_focus_bbox"] is None
    for card in cards:
        assert not Path(card["image_relpath"]).is_absolute()
        assert str(series_root) not in card["image_relpath"]


def test_hallucinated_panel_key_raises_and_does_not_persist(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    _approve_plan(series_root)
    payload = copy.deepcopy(_script_payload())
    payload["beats"][1]["visual"]["panel_keys"] = ["ep099:p_999"]
    client = FakeBailianClient(payload)

    with pytest.raises(ScriptValidationError):
        asyncio.run(
            generate_script(client, series_root=series_root, project_id="p1", config=_config())
        )

    project_dir = project_root_for(series_root, "p1")
    assert not (project_dir / SCRIPT_RELPATH).exists()
    assert not (project_dir / COMPLIANCE_REPORT_RELPATH).exists()


def test_focused_review_cards_returns_only_eight_of_fifty_panels(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _make_series(series_root, episodes=5, panels_per_episode=10)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    plan_payload = _plan_payload()
    plan_payload["opening_hook_panel_keys"] = ["ep001:p_001"]
    plan_payload["highlight_clips"] = [
        {
            "clip_id": "clip_01",
            "title": "走廊摊牌",
            "start_panel_key": "ep001:p_002",
            "end_panel_key": "ep001:p_003",
            "panel_keys": ["ep001:p_002", "ep001:p_003"],
            "explosion_reason": "撕裂",
            "suggested_bgm_mood": "tension",
        }
    ]
    plan_payload["analysis_dimensions"] = [
        {
            "dim_id": "dim_01",
            "heading": "人设反差",
            "thesis": "身份翻转。",
            "evidence_panel_keys": ["ep002:p_004", "ep003:p_005"],
        },
        {
            "dim_id": "dim_02",
            "heading": "伏笔回收",
            "thesis": "信物易手。",
            "evidence_panel_keys": ["ep004:p_006", "ep005:p_007"],
        },
    ]
    plan = EditorialPlan.model_validate(plan_payload)
    save_editorial_plan(series_root, "p1", plan)
    approve_editorial_plan(series_root, "p1", title_index=0)

    keys = [
        "ep001:p_001",
        "ep001:p_002",
        "ep002:p_004",
        "ep003:p_005",
        "ep004:p_006",
        "ep005:p_007",
        "ep003:p_008",
        "ep004:p_009",
    ]
    beats: list[dict[str, Any]] = []
    for index, key in enumerate(keys, start=1):
        beats.append(
            {
                "beat_id": f"b{index:03d}",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": f"第{index}个被编剧重点引用的分镜，细节决定了整个故事的走向。",
                "tts_text": f"第{index}个被编剧重点引用的分镜，细节决定了整个故事的走向。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": [key]},
            }
        )
    client = FakeBailianClient({"beats": beats})
    script, _report = asyncio.run(
        generate_script(client, series_root=series_root, project_id="p1", config=_config())
    )
    assert len(script.beats) == 8

    cards = extract_focused_review_cards(series_root, "p1")
    assert len(cards) == 8
    assert [card["panel_key"] for card in cards] == keys
    for card in cards:
        assert card["original_text"]
        assert card["translated_text"]
        assert card["scene_summary"]
        assert card["beat_ids"]
        assert card["image_relpath"].startswith("corpus/episodes/")
        assert not Path(card["image_relpath"]).is_absolute()
        assert str(tmp_path) not in card["image_relpath"]
