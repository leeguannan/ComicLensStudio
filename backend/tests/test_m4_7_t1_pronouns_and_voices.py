"""M4.7-T1: 实名叙事花名册注入 + 旁白音色目录置顶 + 视觉抽取进度按格计数。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import numpy as np
import pytest
from starlette.testclient import TestClient

import test_m1_t6_vision as _vision_tests
import test_m2_t3_planner as _planner_tests
import test_m2_t4_scriptwriter as _script_tests
from comiclens.corpus.s3_vision import extract_episode_vision
from comiclens.providers.tts_minimax import (
    MINIMAX_FEMALE_VOICE_IDS,
    MINIMAX_MALE_VOICE_IDS,
    MINIMAX_NARRATOR_VOICE_IDS,
    MINIMAX_VOICE_IDS,
    MINIMAX_VOICES,
)
from comiclens.studio.planner import (
    EMPTY_ROSTER_HINT,
    MAX_ROSTER_SUPPLEMENTS,
    _build_prompt as _build_planner_prompt,
    build_characters_roster,
)
from comiclens.studio.project_store import init_project
from comiclens.web.server import create_app

EXPECTED_NARRATORS = (
    ("Chinese (Mandarin)_Radio_Host", "电台男主播", "male", "沉稳叙事", "悬疑/剧情长漫主旁白"),
    ("Chinese (Mandarin)_Male_Announcer", "播报男声", "male", "磁性有力", "节奏紧凑的解说旁白"),
    ("Chinese (Mandarin)_Reliable_Executive", "沉稳高管", "male", "商务稳重", "都市/商战/悬疑旁白"),
    ("Chinese (Mandarin)_News_Anchor", "新闻女声", "female", "清晰利落", "资讯速报型旁白"),
    ("Chinese (Mandarin)_Gentle_Senior", "温柔学姐", "female", "温厚叙事", "抒情/回忆段落旁白"),
    ("Chinese (Mandarin)_Sincere_Adult", "真诚青年", "male", "诚恳叙事", "真实讲述/情感旁白"),
    ("Chinese (Mandarin)_Lyrical_Voice", "抒情男声", "male", "磁性抒情", "悬疑/文艺/深情旁白"),
    ("Chinese (Mandarin)_HK_Flight_Attendant", "港普空姐", "female", "特色风趣", "轻松/吐槽向旁白"),
)


def _write_characters(series_root: Path) -> None:
    path = series_root / "corpus" / "characters.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "series_id": "s1",
                "characters": [
                    {
                        "character_id": "c1",
                        "canonical_name": "道振",
                        "gender": "male",
                        "aliases": ["陶道振"],
                    },
                    {
                        "character_id": "c2",
                        "canonical_name": "恩慧",
                        "gender": "female",
                        "aliases": [],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_roster_merges_registered_characters_and_unregistered_vision_speakers(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root)
    _write_characters(series_root)
    vision_path = (
        series_root / "corpus" / "episodes" / "ep_001" / "03_vision" / "vision.json"
    )
    vision = json.loads(vision_path.read_text(encoding="utf-8"))
    vision["panels"][0]["dialogues"] = [
        {"speaker": "道振", "kind": "dialogue", "original_text": "", "translated_text": "走。"},
        {"speaker": "旁白", "kind": "narration", "original_text": "", "translated_text": "旁白。"},
        {"speaker": "继母", "kind": "dialogue", "original_text": "", "translated_text": "嗯。"},
        {"speaker": "继母", "kind": "dialogue", "original_text": "", "translated_text": "坐下。"},
        {"speaker": "narrator", "kind": "narration", "original_text": "", "translated_text": "..."},
        {"speaker": "", "kind": "dialogue", "original_text": "", "translated_text": "..."},
    ]
    vision_path.write_text(json.dumps(vision, ensure_ascii=False), encoding="utf-8")

    roster = build_characters_roster(series_root, [1, 2, 3, 4, 5])

    assert "- 道振（性别：male；别名：陶道振）" in roster
    assert "- 恩慧（性别：female；别名：无）" in roster
    assert "- 继母（语料中出现 2 次）" in roster
    # 已登记角色的标准名/别名不会在补充区重复；泛称被过滤。
    assert roster.count("（性别：male；别名：") == 1
    assert "道振（语料中出现" not in roster
    assert "旁白" not in roster and "narrator" not in roster
    # 林夏在 5 话共 100 格里出现 99 次（另 1 格被上面的测试对白覆盖），应排在最前。
    assert "- 林夏（语料中出现 99 次）" in roster
    assert roster.index("林夏") < roster.index("继母")


def test_roster_caps_unregistered_supplements_at_12_and_returns_hint_when_empty(
    tmp_path: Path,
) -> None:
    assert build_characters_roster(tmp_path / "missing", [1]) == EMPTY_ROSTER_HINT

    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root, episodes=1, panels_per_episode=1)
    vision_path = series_root / "corpus" / "episodes" / "ep_001" / "03_vision" / "vision.json"
    vision = json.loads(vision_path.read_text(encoding="utf-8"))
    vision["panels"][0]["dialogues"] = [
        {"speaker": f"角色{index:02d}", "kind": "dialogue", "original_text": "", "translated_text": "..."}
        for index in range(MAX_ROSTER_SUPPLEMENTS + 4)
    ]
    vision_path.write_text(json.dumps(vision, ensure_ascii=False), encoding="utf-8")

    roster = build_characters_roster(series_root, [1])

    supplements = [line for line in roster.splitlines() if "语料中出现" in line]
    assert len(supplements) == MAX_ROSTER_SUPPLEMENTS
    assert "角色00" in roster and "角色13" not in roster


def test_planner_prompt_contains_roster_and_pronoun_rules(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root)
    _write_characters(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    client = _planner_tests.FakeBailianClient(_planner_tests._valid_payload())

    asyncio.run(
        _planner_tests.generate_editorial_plan(
            client, series_root=series_root, project_id="p1", config=_planner_tests._config()
        )
    )

    assert client.calls, "planner should have sent a prompt"
    messages = client.calls[0]["messages"]
    prompt = messages[0].content if isinstance(messages[0].content, str) else "\n".join(
        part.text for part in messages[0].content if getattr(part, "type", "") == "text"
    )
    assert "{{CHARACTERS_ROSTER}}" not in prompt
    assert "## 人名明确与禁泛代词规范（极重要）" in prompt
    assert "- 道振（性别：male；别名：陶道振）" in prompt
    assert "- 林夏（语料中出现 100 次）" in prompt
    assert "道振满脸血还在鞠躬道歉" in prompt
    assert "恩慧的冷淡不是拒绝" in prompt
    assert "严禁连续使用「他……他……」" in prompt
    # 自定义模板不含占位符时 str.replace 无副作用。
    custom = _build_planner_prompt(
        series_title="t",
        source_episodes=[1],
        total_valid_panels=1,
        tail_spoiler_keys=[],
        planner_digest="d",
        characters_roster="道振",
        template="自定义 {{SERIES_TITLE}}",
    )
    assert custom == "自定义 t"


def test_scriptwriter_prompt_contains_roster_and_auditory_naming_rules(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _script_tests._make_series(series_root)
    _write_characters(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5])
    _script_tests._approve_plan(series_root)
    client = _script_tests.FakeBailianClient(_script_tests._script_payload())

    asyncio.run(
        _script_tests.generate_script(
            client, series_root=series_root, project_id="p1", config=_script_tests._config()
        )
    )

    assert client.calls, "scriptwriter should have sent a prompt"
    messages = client.calls[0]["messages"]
    prompt = messages[0].content if isinstance(messages[0].content, str) else "\n".join(
        part.text for part in messages[0].content if getattr(part, "type", "") == "text"
    )
    assert "{{CHARACTERS_ROSTER}}" not in prompt
    assert "### 本漫核心人物花名册（口播必须直呼标准人名）" in prompt
    assert "听觉优先与实名解说铁律" in prompt
    assert "- 道振（性别：male；别名：陶道振）" in prompt
    assert "- 林夏（语料中出现 100 次）" in prompt
    assert "每从 `clip_dialogue` 切回 `commentary`" in prompt


def test_voices_api_lists_eight_narrators_first_with_style_metadata(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ws")
    with TestClient(app) as client:
        resp = client.get("/api/voices")
    assert resp.status_code == 200, resp.text
    voices = resp.json()["voices"]

    assert len(voices) == len(MINIMAX_VOICES) == len(MINIMAX_VOICE_IDS)
    assert [(v["voice_id"], v["label"], v["gender"], v["style"], v["recommended_for"]) for v in voices[:8]] == list(
        EXPECTED_NARRATORS
    )
    assert [v["voice_id"] for v in voices[:8]] == list(MINIMAX_NARRATOR_VOICE_IDS)
    assert all(v["category"] == "narrator" and v["recommended_for_narrator"] is True for v in voices[:8])
    assert all(v["recommended_for_narrator"] is False for v in voices[8:])
    assert all(v["voice_id"] in MINIMAX_VOICE_IDS for v in voices)
    assert all(v["style"] and v["recommended_for"] for v in voices)

    # 严格分组：narrator → male → female，且不再混入旁白。
    categories = [v["category"] for v in voices]
    assert categories == ["narrator"] * 8 + ["male"] * 25 + ["female"] * 25
    assert {v["voice_id"] for v in voices[8:33]} == set(MINIMAX_MALE_VOICE_IDS)
    assert {v["voice_id"] for v in voices[33:]} == set(MINIMAX_FEMALE_VOICE_IDS)
    assert not set(MINIMAX_NARRATOR_VOICE_IDS) & set(MINIMAX_MALE_VOICE_IDS)
    assert not set(MINIMAX_NARRATOR_VOICE_IDS) & set(MINIMAX_FEMALE_VOICE_IDS)
    assert len(set(MINIMAX_MALE_VOICE_IDS)) == 25 and len(set(MINIMAX_FEMALE_VOICE_IDS)) == 25


def _write_eight_normal_panel_episode(series_root: Path) -> None:
    episode_dir = series_root / "corpus" / "episodes" / "ep_001"
    panels_dir = episode_dir / "02_panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    panels = []
    for index in range(1, 9):
        image = _vision_tests._panel_image(
            height=600, radius=80 + index, color=(index * 20, index * 10, index * 5)
        )
        # 轻微改动每个格子的像素，确保不会有内容哈希相近的误命中。
        image[0:3, index * 10 : index * 10 + 4] = 0
        rel = f"corpus/episodes/ep_001/02_panels/p_{index:03d}.png"
        _vision_tests._write_png(series_root / rel, image)
        panels.append(
            {
                "panel_key": f"ep001:p_{index:03d}",
                "episode_no": 1,
                "panel_index": index,
                "image_relpath": rel,
                "width": int(image.shape[1]),
                "height": int(image.shape[0]),
                "content_sha256": hashlib.sha256(
                    (series_root / rel).read_bytes()
                ).hexdigest(),
            }
        )
    (panels_dir / "panels.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "s1",
                "episode_no": 1,
                "total_panels": 8,
                "valid_panel_count": 8,
                "panels": panels,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_vision_progress_reports_completed_panels_not_batch_count(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _write_eight_normal_panel_episode(series_root)
    events: list[dict] = []
    client = _vision_tests.FakeBailian()

    manifest = asyncio.run(
        extract_episode_vision(
            client,
            series_root=series_root,
            series_id="s1",
            episode_no=1,
            batch_size=4,
            on_progress=events.append,
        )
    )

    assert len(manifest.panels) == 8
    assert [event["done_panels"] for event in events] == [0, 4, 8]
    assert [event["phase"] for event in events] == ["cache_check", "vlm_batch", "vlm_batch"]
    assert [event["batch_index"] for event in events[1:]] == [1, 2]
    assert all(event["total_batches"] == 2 for event in events)
