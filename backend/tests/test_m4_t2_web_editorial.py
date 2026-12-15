"""M4-T2: Gate #1 plan sign-off and Gate #2 selective HITL script APIs."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from comiclens.core.schemas import EditorialPlan
from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.providers.tts_base import TTSResult
from comiclens.studio.project_store import (
    compute_script_content_hash,
    init_project,
    load_compliance_report,
    load_editorial_plan,
    load_script,
    save_editorial_plan,
)
from comiclens.web.server import create_app


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _wav(duration_ms: int = 2500, sample_rate: int = 32000) -> bytes:
    frames = b"\x00\x01" * int(sample_rate * duration_ms / 1000)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(frames)
    return buffer.getvalue()


class FakeLLM:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> LLMResponse:
        self.calls.append({"messages": messages, **kwargs})
        content = (
            self.payload if isinstance(self.payload, str) else json.dumps(self.payload, ensure_ascii=False)
        )
        return LLMResponse(content=content, model=str(kwargs.get("model") or "qwen4-max"))


class FakeTTS:
    def __init__(self, *, duration_ms: int = 2500) -> None:
        self.duration_ms = duration_ms
        self.calls: list[dict[str, Any]] = []

    async def synthesize(self, text, *, voice_id, emotion="neutral", emotion_instruction="",
                         language="zh-CN", sound_effect="", speed=1.0, pitch=0,
                         subtitle_enable=False) -> TTSResult:
        self.calls.append({"text": text, "voice_id": voice_id, "emotion": emotion, "pitch": pitch})
        return TTSResult(
            audio_bytes=_wav(self.duration_ms),
            sample_rate=32000,
            audio_format="wav",
            duration_ms=self.duration_ms,
            word_timings=[],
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


def _plan_payload() -> dict[str, Any]:
    return {
        "project_id": "p1",
        "core_thesis": "表面是复仇，内核是失控的控制欲。",
        "title_candidates": ["标题一：反转", "标题二：失控", "标题三：真相"],
        "selected_title": "",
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
                "evidence_panel_keys": ["ep001:p_009", "ep001:p_010"],
            },
            {
                "dim_id": "dim_02",
                "heading": "伏笔回收",
                "thesis": "开篇的信物在两话后换了持有者。",
                "evidence_panel_keys": ["ep002:p_001", "ep002:p_004"],
            },
        ],
        "omitted_plot_notes": ["砍掉日常过渡段"],
        "human_notes": "",
    }


def _script_payload() -> dict[str, Any]:
    return {
        "beats": [
            {
                "beat_id": "b001",
                "section_id": "hook",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们从头看起。",
                "tts_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们从头看起。",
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
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "注意她眼角的泪光，与攥紧的指节，这是受害者身份第一次出现裂纹。",
                "tts_text": "注意她眼角的泪光<#0.3#>与攥紧的指节，[sfx:heartbeat]这是受害者身份第一次出现裂纹。",
                "emotion": "sad",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep001:p_003"],
                },
            },
            {
                "beat_id": "b003",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "林夏",
                "audio_scene": "drama_clip",
                "narration_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的暗线。",
                "tts_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的暗线。",
                "emotion": "surprised",
                "speed": 1.0,
                "visual": {
                    "kind": "raw_panel",
                    "panel_keys": ["ep002:p_006"],
                },
            },
        ]
    }


def _client(tmp_path: Path, *, llm: Any = None, tts: Any = None) -> tuple[TestClient, Path]:
    series_root = tmp_path / "ws" / "s1"
    _make_series(series_root)
    init_project(series_root, series_id="s1", project_id="p1", source_episodes=[1, 2])
    app = create_app(tmp_path / "ws", llm_client=llm, tts_client=tts)
    return TestClient(app), series_root


# ---------------------------------------------------------------------------
# 卡点 #1
# ---------------------------------------------------------------------------


def test_gate1_generate_edit_approve_flow(tmp_path: Path) -> None:
    llm = FakeLLM(_plan_payload())
    client, series_root = _client(tmp_path, llm=llm)
    with client:
        # 未生成前 → 404
        assert client.get("/api/projects/s1/p1/plan").status_code == 404
        # 未签核 plan 之前调 script/generate 走正常路径；这里先测生成
        resp = client.post("/api/projects/s1/p1/plan/generate", json={})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["editorial_plan"]["approved"] is False
        assert data["editorial_plan"]["approved_at"] == ""
        assert data["project"]["project_id"] == "p1"
        assert data["total_valid_panels"] == 20
        plan_json = json.dumps(data, ensure_ascii=False)
        assert str(tmp_path) not in plan_json
        # 缩略图映射表覆盖当前策划引用的全部 panel（planner 配额裁剪后可能少于原始候选）
        thumbs = data["panel_thumbnails"]
        assert thumbs["ep001:p_001"] == "/api/media/s1/corpus/episodes/ep_001/02_panels/p_001.png"
        expected_keys = set(data["editorial_plan"]["opening_hook_panel_keys"])
        for clip in data["editorial_plan"]["highlight_clips"]:
            expected_keys.update(clip["panel_keys"])
        for dim in data["editorial_plan"]["analysis_dimensions"]:
            expected_keys.update(dim["evidence_panel_keys"])
        assert set(thumbs) == expected_keys
        assert expected_keys <= {
            f"ep{ep:03d}:p_{idx:03d}" for ep in (1, 2) for idx in range(1, 11)
        }
        for value in thumbs.values():
            assert value.startswith("/api/media/s1/")
        assert data["missing_panel_keys"] == []
        assert len(llm.calls) == 1

        # PUT 编辑：改核心论点、标题、切片 panel_keys、拆解维度、human_notes
        plan_obj = dict(data["editorial_plan"])
        plan_obj["core_thesis"] = "表面是复仇，内核是一个母亲对控制权的临终托付。"
        plan_obj["title_candidates"] = ["备选标题甲", "备选标题乙", "备选标题丙"]
        plan_obj["selected_title"] = "备选标题乙"
        plan_obj["human_notes"] = "保留走廊摊牌的 2 格，删去第 3 格。"
        plan_obj["highlight_clips"][0]["panel_keys"] = ["ep001:p_003"]
        plan_obj["analysis_dimensions"] = plan_obj["analysis_dimensions"][:2]
        # 伪造签核态必须被忽略
        plan_obj["approved"] = True
        plan_obj["approved_at"] = "2026-01-01T00:00:00Z"
        put = client.put("/api/projects/s1/p1/plan", json={"editorial_plan": plan_obj})
        assert put.status_code == 200, put.text
        edited = put.json()["editorial_plan"]
        assert edited["core_thesis"].startswith("表面是复仇，内核是一个母亲")
        assert edited["selected_title"] == "备选标题乙"
        assert edited["highlight_clips"][0]["panel_keys"] == ["ep001:p_003"]
        assert edited["human_notes"].startswith("保留走廊摊牌")
        assert edited["approved"] is False
        assert edited["approved_at"] == ""
        assert edited["project_id"] == "p1"

        # 非法：切片引用未入库 panel → 422
        bad = dict(edited)
        bad["highlight_clips"] = [dict(edited["highlight_clips"][0], panel_keys=["ep001:p_999"])]
        bad_resp = client.put("/api/projects/s1/p1/plan", json={"editorial_plan": bad})
        assert bad_resp.status_code == 422
        assert "ep001:p_999" in bad_resp.text
        # 未签核状态下的 script/generate → 409 Conflict
        # （llm 注入仍会被带进 generate_script 的已签核检查之前）
        resp_409 = client.post("/api/projects/s1/p1/script/generate", json={})
        assert resp_409.status_code == 409, resp_409.text
        assert "签核" in resp_409.text
        assert not (series_root / "projects" / "p1" / "02_script" / "script.json").is_file()
        assert len(llm.calls) == 1  # 未签核阶段不应调用 LLM

        # approve：显式签核
        approve = client.post(
            "/api/projects/s1/p1/plan/approve",
            json={"human_notes": "签核通过：聚焦手链暗线。"},
        )
        assert approve.status_code == 200, approve.text
        approved = approve.json()["editorial_plan"]
        assert approved["approved"] is True
        assert approved["approved_at"]
        assert approved["selected_title"] == "备选标题乙"
        assert approved["human_notes"] == "签核通过：聚焦手链暗线。"
        on_disk = load_editorial_plan(series_root, "p1")
        assert on_disk.approved is True

        # 签核后再次 GET 返回已签核态
        got = client.get("/api/projects/s1/p1/plan")
        assert got.status_code == 200
        assert got.json()["editorial_plan"]["approved"] is True


def test_gate1_approve_without_plan_returns_404(tmp_path: Path) -> None:
    llm = FakeLLM(_plan_payload())
    client, _ = _client(tmp_path, llm=llm)
    with client:
        resp = client.post("/api/projects/s1/p1/plan/approve", json={})
        assert resp.status_code == 404


def test_gate1_approve_title_index_and_selected_title(tmp_path: Path) -> None:
    llm = FakeLLM(_plan_payload())
    client, series_root = _client(tmp_path, llm=llm)
    with client:
        assert client.post("/api/projects/s1/p1/plan/generate", json={}).status_code == 200
        resp = client.post("/api/projects/s1/p1/plan/approve", json={"title_index": 2})
        assert resp.status_code == 200, resp.text
        assert resp.json()["editorial_plan"]["selected_title"] == "标题三：真相"
        out_of_range = client.post("/api/projects/s1/p1/plan/approve", json={"title_index": 9})
        assert out_of_range.status_code == 422

        # 自定义标题（不在候选内）由人工直接输入
        resp2 = client.post(
            "/api/projects/s1/p1/plan/approve",
            json={"selected_title": "自定义标题：暗线下的信物", "human_notes": "改为自定义标题。"},
        )
        assert resp2.status_code == 200, resp2.text
        assert resp2.json()["editorial_plan"]["selected_title"] == "自定义标题：暗线下的信物"


def test_gate1_put_preserves_approval_when_unchanged_else_revokes(tmp_path: Path) -> None:
    llm = FakeLLM(_plan_payload())
    client, series_root = _client(tmp_path, llm=llm)
    with client:
        assert client.post("/api/projects/s1/p1/plan/generate", json={}).status_code == 200
        assert client.post("/api/projects/s1/p1/plan/approve", json={}).status_code == 200
        plan = load_editorial_plan(series_root, "p1").model_dump(mode="json")
        # 同内容 PUT → 保持已签核态与 approved_at
        same = client.put("/api/projects/s1/p1/plan", json={"editorial_plan": plan})
        assert same.status_code == 200
        assert same.json()["editorial_plan"]["approved"] is True
        assert same.json()["editorial_plan"]["approved_at"] == plan["approved_at"]
        # 改核心论点（未显式调签核）→ 签核态撤回
        plan["core_thesis"] = "新论点：爱与权力互相吞噬。"
        changed = client.put("/api/projects/s1/p1/plan", json={"editorial_plan": plan})
        assert changed.status_code == 200
        assert changed.json()["editorial_plan"]["approved"] is False
        assert changed.json()["editorial_plan"]["approved_at"] == ""


def test_gate1_plan_routes_404_for_missing_project_and_series(tmp_path: Path) -> None:
    llm = FakeLLM(_plan_payload())
    client, _ = _client(tmp_path, llm=llm)
    with client:
        assert client.get("/api/projects/s1/missing/plan").status_code == 404
        assert client.get("/api/projects/nope/p1/plan").status_code == 404
        assert client.post("/api/projects/nope/p1/plan/generate", json={}).status_code == 404
        assert client.get("/api/projects/..%2fetc/p1/plan").status_code in (400, 404)


# ---------------------------------------------------------------------------
# 卡点 #2
# ---------------------------------------------------------------------------


def _approved_client(tmp_path: Path, *, tts: Any = None) -> tuple[TestClient, Path, FakeLLM]:
    llm = FakeLLM(_script_payload())
    client, series_root = _client(tmp_path, llm=llm, tts=tts)
    plan = EditorialPlan.model_validate(_plan_payload())
    save_editorial_plan(series_root, "p1", plan)
    from comiclens.studio.planner import approve_editorial_plan

    approve_editorial_plan(series_root, "p1", title_index=0, human_notes="签核：聚焦手链暗线。")
    return client, series_root, llm


def test_gate2_generate_then_get_script_returns_focused_cards_and_stats(tmp_path: Path) -> None:
    client, series_root, llm = _approved_client(tmp_path)
    with client:
        # 生成前 GET script → 404
        assert client.get("/api/projects/s1/p1/script").status_code == 404
        gen = client.post("/api/projects/s1/p1/script/generate", json={})
        assert gen.status_code == 200, gen.text
        payload = gen.json()
        assert payload["script"]["project_id"] == "p1"
        assert payload["script"]["script_content_hash"] == compute_script_content_hash(
            load_script(series_root, "p1")
        )
        assert len(llm.calls) == 1
        assert set(payload) >= {"script", "compliance_report", "focused_review_cards", "hitl_stats"}

        got = client.get("/api/projects/s1/p1/script")
        assert got.status_code == 200
        data = got.json()
        cards = data["focused_review_cards"]
        keys = [card["panel_key"] for card in cards]
        # 仅引用被剧本实际使用的 2 个 panel：b002→ep001:p_003、b003→ep002:p_006
        assert keys == ["ep001:p_003", "ep002:p_006"]
        for card in cards:
            assert card["image_url"] == f"/api/media/s1/{card['image_relpath']}"
            assert card["beat_ids"]
            assert "translated_text" in card and "original_text" in card
        stats = data["hitl_stats"]
        assert stats == {
            "selected_panel_count": 2,
            "total_valid_panels": 20,
            "skipped_panel_count": 18,
            "skip_ratio": 0.9,
        }
        report = data["compliance_report"]
        assert report["script_content_hash"] == data["script"]["script_content_hash"]
        assert report["duration_source"] == "estimated"
        assert len(report["metrics"]) == 5
        assert str(tmp_path) not in json.dumps(data, ensure_ascii=False)


def test_gate2_put_script_rejects_dirty_narration_and_refreshes_compliance(tmp_path: Path) -> None:
    client, series_root, _ = _approved_client(tmp_path)
    with client:
        assert client.post("/api/projects/s1/p1/script/generate", json={}).status_code == 200
        data = client.get("/api/projects/s1/p1/script").json()
        script = data["script"]
        old_hash = script["script_content_hash"]
        old_report = load_compliance_report(series_root, "p1")
        assert old_report.script_content_hash == old_hash

        # 1) narration_text 含 <#0.5#> → 422，且不落盘、不覆盖报告
        dirty = json.loads(json.dumps(script))
        dirty["beats"][0]["narration_text"] = "注意她眼角的泪光<#0.5#>以及攥紧的指节。"
        resp = client.put("/api/projects/s1/p1/script", json={"script": dirty})
        assert resp.status_code == 422, resp.text
        assert "narration_text" in resp.text
        assert load_script(series_root, "p1").script_content_hash == old_hash
        assert load_compliance_report(series_root, "p1").script_content_hash == old_hash

        # 2) narration_text 含 [sfx:...] → 422
        dirty2 = json.loads(json.dumps(script))
        dirty2["beats"][1]["narration_text"] = "注意她眼角的泪光[s fx 不存在]"  # 普通文本
        dirty2["beats"][1]["narration_text"] = "注意她眼角的泪光[sfx:whoosh]以及攥紧的指节。"
        resp2 = client.put("/api/projects/s1/p1/script", json={"script": dirty2})
        assert resp2.status_code == 422

        # 3) 非法 visual.panel_keys 未入库 → 422
        dirty3 = json.loads(json.dumps(script))
        dirty3["beats"][1]["visual"]["panel_keys"] = ["ep001:p_099"]
        resp3 = client.put("/api/projects/s1/p1/script", json={"script": dirty3})
        assert resp3.status_code in (422, 400)

        # 4) 合法修改：改字幕文本、TTS 文本（允许停顿与内联音效）、调整 visual 类型
        fixed = json.loads(json.dumps(script))
        fixed["beats"][0]["narration_text"] = "表面是复仇，内核其实是一个母亲对控制权的临终托付，我们从头看起。"
        fixed["beats"][0]["tts_text"] = "表面是复仇，<#0.2#>内核其实是一个母亲对控制权的临终托付，[sfx:heartbeat]我们从头看起。"
        fixed["beats"][0]["emotion"] = "surprised"
        fixed["beats"][0]["speed"] = 1.1
        fixed["beats"][0]["visual"] = {
            "kind": "title_card",
            "panel_keys": [],
            "card_headline": "复仇的外壳",
            "card_subtext": "内核是临终托付",
            "annotation_bbox": None,
            "compare_labels": [],
            "rendered_card_relpath": "",
        }
        fixed["beats"][1]["narration_text"] = "注意她眼角的泪光，与攥得发白的指节，这是受害者身份第一次出现裂纹。"
        fixed["beats"][1]["tts_text"] = "注意她眼角的泪光<#0.4#>与攥得发白的指节，[sfx:heartbeat]这是受害者身份第一次出现裂纹。"
        fixed["script_content_hash"] = "forged-sha-does-not-matter"
        put = client.put("/api/projects/s1/p1/script", json={"script": fixed})
        assert put.status_code == 200, put.text
        updated = put.json()
        new_script = updated["script"]
        new_hash = new_script["script_content_hash"]
        assert new_hash != old_hash
        assert new_hash == compute_script_content_hash(load_script(series_root, "p1"))
        assert new_script["beats"][0]["narration_text"] == fixed["beats"][0]["narration_text"]
        assert new_script["beats"][0]["tts_text"] == fixed["beats"][0]["tts_text"]
        assert new_script["project_id"] == "p1"

        # 即时重跑合规：报告与响应同步刷新且 hash 一致
        report = updated["compliance_report"]
        assert report["script_content_hash"] == new_hash
        assert report["duration_source"] == "estimated"
        assert len(report["metrics"]) == 5
        on_disk = load_compliance_report(series_root, "p1")
        assert on_disk.script_content_hash == new_hash
        assert on_disk.evaluated_at == report["evaluated_at"]
        # comments：改动后的 TTS 文本（含控制标签）只留在 tts 侧，未回写到 narration
        assert "<#0.2#>" not in new_script["beats"][0]["narration_text"]

        # 聚焦卡随新剧本重算（视觉引用不变仍为 2 格）
        assert [c["panel_key"] for c in updated["focused_review_cards"]] == ["ep001:p_003", "ep002:p_006"]
        # 无绝对路径泄漏
        assert str(tmp_path) not in json.dumps(updated, ensure_ascii=False)


def test_gate2_preview_tts_first_miss_then_hit_and_wav_download(tmp_path: Path) -> None:
    fake_tts = FakeTTS(duration_ms=1800)
    client, series_root, _ = _approved_client(tmp_path, tts=fake_tts)
    with client:
        assert client.post("/api/projects/s1/p1/script/generate", json={}).status_code == 200
        data = client.get("/api/projects/s1/p1/script").json()
        beats = data["script"]["beats"]
        beat_id = beats[0]["beat_id"]
        payload = {
            "tts_text": "试听一句：<#0.2#>这是[sfx:heartbeat]首次合成。",
            "speaker": "narrator",
            "emotion": "sad",
            "emotion_instruction": "压抑的低语",
            "sound_effect": "",
            "speed": 1.0,
        }
        first = client.post(f"/api/projects/s1/p1/beats/{beat_id}/preview-tts", json=payload)
        assert first.status_code == 200, first.text
        first_data = first.json()
        assert first_data["beat_id"] == beat_id
        assert first_data["cache_hit"] is False
        assert first_data["duration_ms"] == 1800
        assert first_data["voice_id"]
        fp = first_data["fingerprint"]
        assert first_data["audio_url"] == f"/api/media/s1/_global_cache/tts/{fp}.wav"
        assert len(fake_tts.calls) == 1
        # 合成文本：内联 sfx 标签被剥离，TTS 停顿标签保留（仅送音侧）
        assert "<#0.2#>" in fake_tts.calls[0]["text"]
        assert "[sfx" not in fake_tts.calls[0]["text"]
        assert fake_tts.calls[0]["emotion"] == "sad"

        # 二次同参：命中缓存，0 次重复 TTS 调用
        second = client.post(f"/api/projects/s1/p1/beats/{beat_id}/preview-tts", json=payload)
        assert second.status_code == 200
        second_data = second.json()
        assert second_data["cache_hit"] is True
        assert second_data["fingerprint"] == fp
        assert second_data["duration_ms"] == 1800
        assert len(fake_tts.calls) == 1

        # audio_url 可经 /api/media 真实下载 WAV
        audio = client.get(first_data["audio_url"])
        assert audio.status_code == 200
        assert audio.headers["content-type"].startswith("audio/")
        assert audio.content[:4] == b"RIFF"
        assert len(audio.content) > 44

        # 换参数会得到新 fingerprint 并触发合成
        third = client.post(
            f"/api/projects/s1/p1/beats/{beat_id}/preview-tts",
            json={**payload, "emotion": "angry"},
        )
        assert third.status_code == 200
        third_data = third.json()
        assert third_data["cache_hit"] is False
        assert third_data["fingerprint"] != fp
        assert len(fake_tts.calls) == 2

        # 试听不得污染整片合规报告（仍为 script/generate 产出的报告）
        report = load_compliance_report(series_root, "p1")
        assert report.duration_source == "estimated"


def test_gate2_preview_tts_uses_character_registry_voice_and_pitch(tmp_path: Path) -> None:
    fake_tts = FakeTTS(duration_ms=1200)
    client, series_root, _ = _approved_client(tmp_path, tts=fake_tts)
    with client:
        reg_payload = {
            "series_id": "s1",
            "narrator_voice_id": "narrator-voice-x",
            "characters": [
                {
                    "character_id": "c1",
                    "canonical_name": "林夏",
                    "aliases": ["夏"],
                    "gender": "female",
                    "voice_id": "female-yujie",
                    "default_pitch": 3,
                }
            ],
            "pronunciation_overrides": {"银行": "yín háng"},
        }
        assert client.put("/api/series/s1/characters", json=reg_payload).status_code == 200
        assert client.post("/api/projects/s1/p1/script/generate", json={}).status_code == 200
        data = client.get("/api/projects/s1/p1/script").json()
        beat = data["script"]["beats"][2]
        assert beat["track"] == "clip_dialogue"

        # 旁白拍走 narrator_voice_id（注册表全局旁白音色）
        narrator_resp = client.post(
            f"/api/projects/s1/p1/beats/{data['script']['beats'][0]['beat_id']}/preview-tts",
            json={"tts_text": "旁白试听一句。"},
        )
        assert narrator_resp.status_code == 200, narrator_resp.text
        assert narrator_resp.json()["voice_id"] == "narrator-voice-x"

        # 对白拍用角色名试听 → 路由到角色音色 + pitch，并应用读音覆盖
        resp = client.post(
            f"/api/projects/s1/p1/beats/{beat['beat_id']}/preview-tts",
            json={"speaker": "林夏", "tts_text": "银行下班了，我们快走。"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["voice_id"] == "female-yujie"
        assert fake_tts.calls[-1]["voice_id"] == "female-yujie"
        assert fake_tts.calls[-1]["pitch"] == 3
        assert "银行" not in fake_tts.calls[-1]["text"]  # pronunciation override applied

        # 不存在的 beat → 404
        missing = client.post("/api/projects/s1/p1/beats/nope/preview-tts", json={})
        assert missing.status_code == 404

        # 非法 emotion → 422
        invalid = client.post(
            f"/api/projects/s1/p1/beats/{beat['beat_id']}/preview-tts",
            json={"emotion": "ecstatic"},
        )
        assert invalid.status_code == 422


def test_gate2_preview_tts_requires_existing_script(tmp_path: Path) -> None:
    fake_tts = FakeTTS()
    client, _, _ = _approved_client(tmp_path, tts=fake_tts)
    with client:
        resp = client.post("/api/projects/s1/p1/beats/b001/preview-tts", json={})
        assert resp.status_code == 404
        assert not fake_tts.calls
