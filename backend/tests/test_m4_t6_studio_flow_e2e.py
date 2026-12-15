"""M4-T6: full three-gate studio flow API regression (front-end interaction simulation).

The front-end workbench drives exactly these endpoints in sequence:

    Gate #1  plan/generate → plan PUT → plan/approve → script/generate
    Gate #2  script GET → script PUT (recompute compliance) → preview-tts
    Gate #3  compliance → render(draft/final) → SSE job stream → outputs/download

All LLM/TTS providers are faked; rendering uses the real local FFmpeg via the
existing M3 pipeline, exercised in-process through ``create_app``.
"""

from __future__ import annotations

import io
import json
import math
import wave
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.providers.tts_base import TTSResult, WordTiming
from comiclens.web.server import create_app


# ---------------------------------------------------------------------------
# Fakes & corpus fixtures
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


class FakeLLM:
    """Async stand-in that pops queued payloads in call order (plan → script)."""

    def __init__(self, payloads: list[Any]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> LLMResponse:
        self.calls.append({"messages": messages, **kwargs})
        assert self.payloads, "FakeLLM 收到了多余的模型调用"
        payload = self.payloads.pop(0)
        content = (
            payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        )
        return LLMResponse(content=content, model=str(kwargs.get("model") or "qwen4-max"))


class FakeMiniMaxTTS:
    def __init__(self, *, duration_ms: int = 2500) -> None:
        self.duration_ms = duration_ms
        self.calls: list[dict[str, Any]] = []

    async def synthesize(
        self, text, *, voice_id, emotion="neutral", emotion_instruction="",
        language="zh-CN", sound_effect="", speed=1.0, pitch=0,
        subtitle_enable=False,
    ) -> TTSResult:
        self.calls.append({"text": text, "voice_id": voice_id, "emotion": emotion,
                           "instruction": emotion_instruction, "language": language})
        return TTSResult(
            audio_bytes=_sine_wav(self.duration_ms),
            sample_rate=32000,
            audio_format="wav",
            duration_ms=self.duration_ms,
            word_timings=(WordTiming(text="这一格", start_ms=0, end_ms=1200),),
            voice_id=voice_id,
            model="speech-2.8-hd",
        )


def _make_corpus(series_root: Path, *, episodes: int = 5, panels: int = 20) -> None:
    """Five-episode, 20-panel corpus with real PNGs so rendering can run."""
    corpus = series_root / "corpus"
    (corpus / "episodes").mkdir(parents=True, exist_ok=True)
    (corpus / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "demo",
                "series_title": "雨夜追踪",
                "source_platform": "local",
                "source_url": "",
                "source_language": "ko",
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
        panels_payload, visions = [], []
        for index in range(1, panels + 1):
            key = f"ep{number:03d}:p_{index:03d}"
            Image.new(
                "RGB", (800, 1200), ((number * 60) % 255, (index * 25) % 255, 90)
            ).save(episode_dir / "02_panels" / f"p_{index:03d}.png")
            sha = (f"{number:03d}{index:03d}" * 20)[:64]
            panels_payload.append(
                {
                    "panel_key": key,
                    "episode_no": number,
                    "panel_index": index,
                    "image_relpath": f"corpus/episodes/ep_{number:03d}/02_panels/p_{index:03d}.png",
                    "width": 800,
                    "height": 1200,
                    "content_sha256": sha,
                    "is_blank": False,
                    "is_ultra_thin": False,
                    "is_blacklisted": False,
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
                    "series_id": "demo",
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
                    "series_id": "demo",
                    "episode_no": number,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "panels": visions,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


# ---------------------------------------------------------------------------
# Model payloads (same shape the planner/scriptwriter prompts expect)
# ---------------------------------------------------------------------------


def _green_plan_payload() -> dict[str, Any]:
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


def _green_script_payload() -> dict[str, Any]:
    """Nine-beat green script (all five compliance metrics pass after normalisation)."""
    return {
        "beats": [
            {
                "beat_id": "b001", "section_id": "hook", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们不妨从头看起。",
                "tts_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们不妨从头看起。",
                "emotion": "neutral", "speed": 1.0,
                "visual": {"kind": "title_card", "panel_keys": [],
                           "card_headline": "复仇的外壳", "card_subtext": "内核是失控的控制欲"},
            },
            {
                "beat_id": "b002", "section_id": "body", "track": "clip_dialogue",
                "speaker": "林夏", "audio_scene": "drama_clip",
                "narration_text": "你根本不知道自己在做什么。",
                "tts_text": "你根本不知道自己在做什么。",
                "emotion": "angry", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_003"]},
            },
            {
                "beat_id": "b003", "section_id": "body", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "注意她眼角的泪光与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "tts_text": "注意她眼角的泪光<#0.5#>与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "emotion": "sad", "speed": 1.0,
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep001:p_004"],
                           "annotation_bbox": None},
            },
            {
                "beat_id": "b004", "section_id": "body", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "tts_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "emotion": "surprised", "speed": 1.0,
                "visual": {"kind": "split_compare", "panel_keys": ["ep002:p_006", "ep003:p_009"],
                           "compare_labels": ["第一话的信物", "三话后的持有者"]},
            },
            {
                "beat_id": "b005", "section_id": "body", "track": "clip_dialogue",
                "speaker": "顾北", "audio_scene": "drama_clip",
                "narration_text": "把它还给我，这不是你该碰的东西。",
                "tts_text": "把它还给我，这不是你该碰的东西。",
                "emotion": "angry", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep002:p_007"]},
            },
            {
                "beat_id": "b006", "section_id": "body", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "很多人只看到她摔门而去，却没注意到门缝里那半张没烧尽的照片，故事的因果从这一刻开始倒置。",
                "tts_text": "很多人只看到她摔门而去，却没注意到门缝里那半张没烧尽的照片，故事的因果从这一刻开始倒置。",
                "emotion": "neutral", "speed": 1.0,
                "visual": {"kind": "title_card", "panel_keys": [],
                           "card_headline": "递刀的人", "card_subtext": "真正的加害者从不在明面"},
            },
            {
                "beat_id": "b007", "section_id": "body", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "放大看背景墙上的时钟停在十点十五分，恰好与第一话母亲出事的时间吻合，这不是巧合。",
                "tts_text": "放大看背景墙上的时钟停在十点十五分，恰好与第一话母亲出事的时间吻合，这不是巧合。",
                "emotion": "surprised", "speed": 1.0,
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep004:p_012"],
                           "annotation_bbox": None},
            },
            {
                "beat_id": "b008", "section_id": "body", "track": "clip_dialogue",
                "speaker": "顾北", "audio_scene": "drama_clip",
                "narration_text": "别回头。",
                "tts_text": "别回头。",
                "emotion": "fearful", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep005:p_016"]},
            },
            {
                "beat_id": "b009", "section_id": "ending", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "当受害者学会用同样的规则反击，整个故事就不再是复仇而是轮回，真相真的只是我们看到的这样吗。",
                "tts_text": "当受害者学会用同样的规则反击，整个故事就不再是复仇而是轮回，真相真的只是我们看到的这样吗。",
                "emotion": "neutral", "speed": 1.0,
                "visual": {"kind": "title_card", "panel_keys": [],
                           "card_headline": "复仇还是轮回", "card_subtext": "规则之下的反击"},
            },
        ]
    }


def _red_script_doc() -> dict[str, Any]:
    """Three-beat draft that trips the visual_card_duration_ratio red light.

    Provided as a full PUT /script document (estimated durations explicit) so the
    regression does not depend on the normaliser's re-estimation.
    """
    return {
        "schema_version": "1.0",
        "project_id": "p1",
        "mode": "deep_commentary",
        "selected_title": "雨夜追踪：深度漫评",
        "beats": [
            {
                "beat_id": "b1", "section_id": "s1", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "narrator",
                "narration_text": "这一格构图很紧张，镜头语言克制而有力。",
                "tts_text": "这一格构图很紧张，镜头语言克制而有力。",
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
                "audio_scene": "analysis_dry", "speaker": "narrator",
                "narration_text": "这里直接放原画，不做批注。",
                "tts_text": "这里直接放原画，不做批注。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep002:p_002"],
                           "card_headline": "", "card_subtext": ""},
                "estimated_duration_ms": 3000,
            },
        ],
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _client(workspace: Path, *, llm: Any = None, tts: Any = None) -> TestClient:
    return TestClient(create_app(workspace, llm_client=llm, tts_client=tts))


def _collect_sse(client: TestClient, job_id: str) -> list[dict[str, Any]]:
    """Consume /api/jobs/{id}/events exactly like the front-end SSE subscriber."""
    frames: list[dict[str, Any]] = []
    with client.stream("GET", f"/api/jobs/{job_id}/events") as resp:
        assert resp.status_code == 200, resp.read()
        assert resp.headers["content-type"].startswith("text/event-stream")
        current_event = ""
        for line in resp.iter_lines():
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                payload = json.loads(line.split(":", 1)[1].strip())
                assert current_event or payload.get("type")
                frames.append(payload)
    assert frames, "SSE 未推送任何事件"
    return frames


def _assert_stage_progress(frames: list[dict[str, Any]]) -> None:
    order = {"visual_cards": 0, "tts": 1, "timeline": 2, "render": 3, "done": 4}
    stages = [frame["stage"] for frame in frames]
    for expected in order:
        assert expected in stages, f"缺少阶段事件 {expected}: {stages}"
    values = [order[stage] for stage in stages]
    assert values == sorted(values)
    progress = [frame["progress"] for frame in frames]
    assert progress == sorted(progress)
    assert progress[0] >= 0 and progress[-1] == 100
    assert frames[-1]["status"] == "succeeded"
    assert frames[-1]["stage"] == "done"


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _iter_strings(item)


def _assert_responses(path: Path) -> None:
    """Every project JSON on disk uses relative references only."""
    for json_path in (path / "projects").rglob("*.json"):
        document = json.loads(json_path.read_text(encoding="utf-8"))
        for text in _iter_strings(document):
            assert not text.startswith(("/", "~")), f"{json_path}: 绝对路径 {text!r}"


def _open_project(client: TestClient) -> dict[str, Any]:
    created = client.post(
        "/api/series/demo/projects",
        json={"project_id": "p1", "source_episodes": [1, 2, 3, 4, 5],
              "mode": "deep_commentary"},
    )
    assert created.status_code == 201, created.text
    return created.json()


def _approve_green_plan(client: TestClient, editorial_plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """Gate #1: edit the generated draft → sign off with notes."""
    if editorial_plan is None:
        gen = client.post("/api/projects/demo/p1/plan/generate", json={})
        assert gen.status_code == 200, gen.text
        plan_payload = gen.json()
        editorial_plan = plan_payload["editorial_plan"]
    plan = dict(editorial_plan)
    assert plan["approved"] is False

    plan["selected_title"] = "标题二：失控"
    plan["human_notes"] = "签核：聚焦手链暗线，保留走廊摊牌。"
    saved = client.put("/api/projects/demo/p1/plan", json={"editorial_plan": plan})
    assert saved.status_code == 200, saved.text
    saved_plan = saved.json()["editorial_plan"]
    assert saved_plan["human_notes"] == "签核：聚焦手链暗线，保留走廊摊牌。"
    assert saved_plan["selected_title"] == "标题二：失控"
    assert saved_plan["approved"] is False  # PUT never signs off

    approved = client.post(
        "/api/projects/demo/p1/plan/approve",
        json={"selected_title": "标题二：失控", "human_notes": "签核：聚焦手链暗线。"},
    )
    assert approved.status_code == 200, approved.text
    signed = approved.json()["editorial_plan"]
    assert signed["approved"] is True
    assert signed["approved_at"]
    assert signed["selected_title"] == "标题二：失控"
    return approved.json()


# ---------------------------------------------------------------------------
# 1. Green path: Gate #1 → Gate #2 → Gate #3, final 1080p export
# ---------------------------------------------------------------------------


def test_green_three_gate_flow_exports_final_via_sse(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    series_root = workspace / "demo"
    _make_corpus(series_root)
    llm = FakeLLM([_green_plan_payload(), _green_script_payload()])
    fake_tts = FakeMiniMaxTTS()

    with _client(workspace, llm=llm, tts=fake_tts) as client:
        # --- workspace shell ---
        health = client.get("/api/health")
        assert health.status_code == 200 and health.json()["status"] == "ok"
        listing = client.get("/api/series").json()
        assert [item["series_id"] for item in listing] == ["demo"]
        assert listing[0]["episode_count"] == 5
        assert listing[0]["projects"] == []

        config = _open_project(client)
        assert config["project_id"] == "p1"
        assert config["source_episodes"] == [1, 2, 3, 4, 5]
        assert config["mode"] == "deep_commentary"

        # Fresh project: every gate artifact is 404 until generated.
        assert client.get("/api/projects/demo/p1/plan").status_code == 404
        assert client.get("/api/projects/demo/p1/script").status_code == 404
        assert client.get("/api/projects/demo/p1/compliance").status_code == 404
        fresh_outputs = client.get("/api/projects/demo/p1/outputs").json()
        assert fresh_outputs["draft"]["ready"] is False
        assert fresh_outputs["final"]["ready"] is False
        assert fresh_outputs["final"]["url"] is None

        # --- Gate #1: plan generate → edit → approve ---
        gen = client.post("/api/projects/demo/p1/plan/generate", json={})
        assert gen.status_code == 200, gen.text
        plan_data = gen.json()
        assert plan_data["editorial_plan"]["approved"] is False
        assert plan_data["total_valid_panels"] == 100
        assert plan_data["missing_panel_keys"] == []
        assert len(plan_data["editorial_plan"]["title_candidates"]) == 3
        assert len(llm.calls) == 1
        thumbnails = plan_data["panel_thumbnails"]
        assert thumbnails
        for url in thumbnails.values():
            assert url.startswith("/api/media/demo/")
        assert str(tmp_path) not in gen.text
        # Thumbnail URLs are directly playable by the front-end <img> cards.
        first_thumb = client.get(next(iter(thumbnails.values())))
        assert first_thumb.status_code == 200
        assert first_thumb.headers["content-type"] == "image/png"

        _approve_green_plan(client, plan_data["editorial_plan"])
        assert len(llm.calls) == 1  # PUT/approve never call the model again

        # --- Gate #2: script generate → review cards & HITL stats ---
        script_gen = client.post("/api/projects/demo/p1/script/generate", json={})
        assert script_gen.status_code == 200, script_gen.text
        script_data = script_gen.json()
        assert len(llm.calls) == 2
        assert len(script_data["script"]["beats"]) == 9
        assert script_data["script"]["selected_title"] == "标题二：失控"

        report = script_data["compliance_report"]
        assert report["all_passed"] is True
        assert report["duration_source"] == "estimated"
        assert [m["metric_id"] for m in report["metrics"]] == [
            "commentary_char_ratio",
            "unique_panel_quote_ratio",
            "max_consecutive_raw_panels",
            "visual_card_duration_ratio",
            "no_ending_spoiler",
        ]
        assert all(m["passed"] for m in report["metrics"])

        cards = script_data["focused_review_cards"]
        assert [card["panel_key"] for card in cards] == [
            "ep001:p_003", "ep001:p_004", "ep002:p_006", "ep003:p_009",
            "ep002:p_007", "ep004:p_012", "ep005:p_016",
        ]
        for card in cards:
            assert card["image_url"] == f"/api/media/demo/{card['image_relpath']}"
            assert card["original_text"] and card["translated_text"]
            assert card["beat_ids"]
        assert script_data["hitl_stats"] == {
            "selected_panel_count": 7,
            "total_valid_panels": 100,
            "skipped_panel_count": 93,
            "skip_ratio": 0.93,
        }
        # 双轨隔离：字幕文本干净、TTS 保留停顿标签
        beats = script_data["script"]["beats"]
        assert all("<#" not in beat["narration_text"] for beat in beats)
        b003 = next(beat for beat in beats if beat["beat_id"] == "b003")
        assert "<#0.5#>" in b003["tts_text"]

        # --- Gate #2 inline edit → recompute compliance ---
        old_hash = script_data["script"]["script_content_hash"]
        script_doc = json.loads(json.dumps(script_data["script"], ensure_ascii=False))
        edited = next(beat for beat in script_doc["beats"] if beat["beat_id"] == "b003")
        edited["narration_text"] = (
            "注意她眼角的泪光与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里，耐人寻味。"
        )
        edited["tts_text"] = (
            "注意她眼角的泪光<#0.5#>与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里，耐人寻味。"
        )
        put_script = client.put("/api/projects/demo/p1/script", json={"script": script_doc})
        assert put_script.status_code == 200, put_script.text
        edited_data = put_script.json()
        new_hash = edited_data["script"]["script_content_hash"]
        assert new_hash != old_hash
        assert edited_data["compliance_report"]["script_content_hash"] == new_hash
        assert edited_data["compliance_report"]["all_passed"] is True
        assert all(m["passed"] for m in edited_data["compliance_report"]["metrics"])
        assert edited_data["script"]["beats"][2]["narration_text"].endswith("耐人寻味。")
        assert "<#0.5#>" in edited_data["script"]["beats"][2]["tts_text"]

        # --- Gate #2 single-beat TTS preview: miss → hit, WAV playable ---
        preview1 = client.post("/api/projects/demo/p1/beats/b003/preview-tts", json={})
        assert preview1.status_code == 200, preview1.text
        p1 = preview1.json()
        assert p1["beat_id"] == "b003"
        assert p1["cache_hit"] is False
        assert p1["duration_ms"] > 0
        assert p1["audio_url"].startswith("/api/media/demo/")
        assert p1["voice_id"]
        wav = client.get(p1["audio_url"])
        assert wav.status_code == 200
        assert wav.headers["content-type"] == "audio/wav"
        assert len(wav.content) > 44
        preview2 = client.post("/api/projects/demo/p1/beats/b003/preview-tts", json={})
        assert preview2.status_code == 200
        assert preview2.json()["cache_hit"] is True
        assert preview2.json()["fingerprint"] == p1["fingerprint"]
        assert len(fake_tts.calls) == 1  # second preview served from cache
        # Preview must not mutate the saved script or compliance report.
        after_preview = client.get("/api/projects/demo/p1/script").json()
        assert after_preview["script"]["script_content_hash"] == new_hash
        assert after_preview["compliance_report"]["all_passed"] is True

        # --- Gate #3: green dashboard → final export unlock ---
        status = client.get("/api/projects/demo/p1/compliance")
        assert status.status_code == 200, status.text
        gate3 = status.json()
        assert gate3["all_passed"] is True
        assert gate3["manual_override"] is False
        assert gate3["stale"] is False
        assert gate3["failed_metrics"] == []
        assert len(gate3["compliance_report"]["metrics"]) == 5
        assert gate3["script_content_hash"] == new_hash
        assert gate3["compliance_report"]["duration_source"] == "estimated"
        assert str(tmp_path) not in status.text

        # Final button is unlocked without any override → 202 job.
        accepted = client.post("/api/projects/demo/p1/render", json={"mode": "final"})
        assert accepted.status_code == 202, accepted.text
        job = accepted.json()
        assert job["mode"] == "final"
        assert job["job_id"].startswith("job_")
        assert job["status"] in {"queued", "running"}
        assert str(tmp_path) not in accepted.text

        frames = _collect_sse(client, job["job_id"])
        _assert_stage_progress(frames)
        assert str(tmp_path) not in json.dumps(frames, ensure_ascii=False)
        done = frames[-1]
        assert done["output_url"] == "/api/media/demo/projects/p1/05_out/final.mp4"
        assert done["duration_ms"] > 0
        assert 0.0 <= done["tts_cache_hit_rate"] <= 1.0
        assert 0.0 <= done["segment_cache_hit_rate"] <= 1.0
        assert "tts_cache_hit_rate" in done and "segment_cache_hit_rate" in done
        # The SSE terminal frame is compact; the polling snapshot carries full job stats.
        final_snapshot = client.get(f"/api/jobs/{job['job_id']}").json()
        assert final_snapshot["output_relpath"] == "05_out/final.mp4"
        assert final_snapshot["timeline_duration_ms"] > 0
        assert final_snapshot["tts_cache_hits"] + final_snapshot["tts_cache_misses"] == 9
        assert final_snapshot["duration_ms"] > 0

        outputs = client.get("/api/projects/demo/p1/outputs").json()
        assert outputs["final"]["ready"] is True
        assert outputs["final"]["url"] == done["output_url"]
        assert outputs["final"]["size_bytes"] > 1024
        assert outputs["final"]["updated_at"]
        assert outputs["draft"]["ready"] is False  # final export does not fake a draft
        final_resp = client.get(outputs["final"]["url"])
        assert final_resp.status_code == 200
        assert final_resp.headers["content-type"] == "video/mp4"
        assert b"ftyp" in final_resp.content[:64]
        assert len(final_resp.content) == outputs["final"]["size_bytes"]
        assert str(tmp_path) not in json.dumps(outputs, ensure_ascii=False)

        # Sidebar summary reflects the whole three-gate journey.
        summary = client.get("/api/series").json()[0]["projects"][0]
        assert summary["project_id"] == "p1"
        assert summary["plan_approved"] is True
        assert summary["compliance_passed"] is True
        assert summary["has_final"] is True
        assert summary["has_draft"] is False

        _assert_responses(series_root)


# ---------------------------------------------------------------------------
# 2. Red path: Gate #2 edit turns red → draft plays → override → final
# ---------------------------------------------------------------------------


def test_red_edit_allows_draft_then_override_unlocks_final(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    series_root = workspace / "demo"
    _make_corpus(series_root)
    llm = FakeLLM([_green_plan_payload()])
    fake_tts = FakeMiniMaxTTS()

    with _client(workspace, llm=llm, tts=fake_tts) as client:
        _open_project(client)
        gen = client.post("/api/projects/demo/p1/plan/generate", json={})
        assert gen.status_code == 200, gen.text
        _approve_green_plan(client, gen.json()["editorial_plan"])
        assert len(llm.calls) == 1

        # Gate #2: user replaces the draft with a red-light 3-beat edit and saves.
        red_doc = _red_script_doc()
        put = client.put("/api/projects/demo/p1/script", json={"script": red_doc})
        assert put.status_code == 200, put.text
        saved = put.json()
        report = saved["compliance_report"]
        assert report["all_passed"] is False
        assert report["manual_override"] is False
        failed_ids = [m["metric_id"] for m in report["metrics"] if not m["passed"]]
        assert failed_ids == ["visual_card_duration_ratio"]
        assert saved["script"]["script_content_hash"] == report["script_content_hash"]
        assert saved["hitl_stats"]["selected_panel_count"] == 2
        assert saved["hitl_stats"]["total_valid_panels"] == 100
        assert saved["hitl_stats"]["skipped_panel_count"] == 98
        assert saved["hitl_stats"]["skip_ratio"] == 0.98
        assert str(tmp_path) not in put.text

        # Gate #3 dashboard: 4/5 passes, red metric carries threshold & details.
        status = client.get("/api/projects/demo/p1/compliance")
        assert status.status_code == 200, status.text
        gate3 = status.json()
        assert gate3["all_passed"] is False
        assert gate3["manual_override"] is False
        assert gate3["stale"] is False
        assert [m["metric_id"] for m in gate3["failed_metrics"]] == [
            "visual_card_duration_ratio"
        ]
        red_metric = gate3["failed_metrics"][0]
        assert red_metric["passed"] is False
        assert red_metric["threshold_desc"] == ">= 0.45"
        assert red_metric["actual_value"] < 0.45
        assert red_metric["details"]
        assert sum(m["passed"] for m in gate3["compliance_report"]["metrics"]) == 4

        # Final is blocked while red; nothing is queued and no TTS is spent.
        blocked = client.post("/api/projects/demo/p1/render", json={"mode": "final"})
        assert blocked.status_code == 409, blocked.text
        blocked_body = blocked.json()
        assert blocked_body["failed_metric_ids"] == ["visual_card_duration_ratio"]
        assert blocked_body["failed_metrics"][0]["passed"] is False
        assert "阻断" in blocked_body["detail"] or "合规" in blocked_body["detail"]
        assert fake_tts.calls == []
        assert str(tmp_path) not in blocked.text

        # Draft quick-review is allowed on red light and reaches succeeded.
        draft = client.post("/api/projects/demo/p1/render", json={"mode": "draft"})
        assert draft.status_code == 202, draft.text
        draft_job = draft.json()
        assert draft_job["mode"] == "draft"
        draft_frames = _collect_sse(client, draft_job["job_id"])
        _assert_stage_progress(draft_frames)
        draft_done = draft_frames[-1]
        assert draft_done["output_url"] == "/api/media/demo/projects/p1/05_out/draft.mp4"
        assert draft_done["progress"] == 100
        assert draft_done["status"] == "succeeded"
        draft_snapshot = client.get(f"/api/jobs/{draft_job['job_id']}").json()
        assert draft_snapshot["output_relpath"] == "05_out/draft.mp4"
        assert draft_snapshot["error"] == ""
        assert draft_snapshot["duration_ms"] > 0

        outputs = client.get("/api/projects/demo/p1/outputs").json()
        assert outputs["draft"]["ready"] is True
        assert outputs["draft"]["url"] == "/api/media/demo/projects/p1/05_out/draft.mp4"
        assert outputs["draft"]["size_bytes"] > 1024
        assert outputs["final"]["ready"] is False
        draft_media = client.get(outputs["draft"]["url"])
        assert draft_media.status_code == 200
        assert draft_media.headers["content-type"] == "video/mp4"
        assert b"ftyp" in draft_media.content[:64]

        # Override below 6 chars is rejected and does not persist.
        for bad in ("", "太短", "五个字理由", "   短   "):
            resp = client.post(
                "/api/projects/demo/p1/compliance/override",
                json={"override_reason": bad},
            )
            assert resp.status_code == 422, (bad, resp.text)
        still_red = client.get("/api/projects/demo/p1/compliance").json()
        assert still_red["manual_override"] is False
        assert client.post("/api/projects/demo/p1/render", json={"mode": "final"}).status_code == 409

        # Valid override reason unlocks final while keeping the red metric red.
        reason = "人工核实红灯镜头仅作剧情铺垫"
        override = client.post(
            "/api/projects/demo/p1/compliance/override",
            json={"override_reason": f"  {reason}  "},
        )
        assert override.status_code == 200, override.text
        overridden = override.json()
        assert overridden["manual_override"] is True
        assert overridden["override_reason"] == reason
        assert overridden["all_passed"] is False  # override never fakes a green
        assert overridden["stale"] is False
        assert overridden["failed_metrics"][0]["metric_id"] == "visual_card_duration_ratio"

        accepted = client.post("/api/projects/demo/p1/render", json={"mode": "final"})
        assert accepted.status_code == 202, accepted.text
        final_job = accepted.json()
        assert final_job["mode"] == "final"
        final_frames = _collect_sse(client, final_job["job_id"])
        _assert_stage_progress(final_frames)
        done = final_frames[-1]
        assert done["output_url"].startswith("/api/media/demo/projects/p1/05_out/final.mp4")
        assert done["duration_ms"] > 0
        assert 0.0 <= done["tts_cache_hit_rate"] <= 1.0
        assert 0.0 <= done["segment_cache_hit_rate"] <= 1.0
        final_snapshot = client.get(f"/api/jobs/{final_job['job_id']}").json()
        assert final_snapshot["output_relpath"] == "05_out/final.mp4"
        assert final_snapshot["tts_cache_hits"] + final_snapshot["tts_cache_misses"] == 3
        assert final_snapshot["timeline_duration_ms"] > 0
        assert final_snapshot["duration_ms"] > 0
        assert fake_tts.calls  # real (fake-provider) TTS calls happened for rendering

        outputs = client.get("/api/projects/demo/p1/outputs").json()
        assert outputs["final"]["ready"] is True
        assert outputs["final"]["url"] == done["output_url"]
        assert outputs["final"]["size_bytes"] > 1024
        assert outputs["draft"]["ready"] is True  # user can still review the draft
        final_media = client.get(outputs["final"]["url"])
        assert final_media.status_code == 200
        assert final_media.headers["content-type"] == "video/mp4"
        assert b"ftyp" in final_media.content[:64]
        assert len(final_media.content) == outputs["final"]["size_bytes"]

        summary = client.get("/api/series").json()[0]["projects"][0]
        assert summary["plan_approved"] is True
        assert summary["has_draft"] is True
        assert summary["has_final"] is True

        _assert_responses(series_root)
        assert str(tmp_path) not in json.dumps(
            [gate3, overridden, outputs, summary], ensure_ascii=False
        )
