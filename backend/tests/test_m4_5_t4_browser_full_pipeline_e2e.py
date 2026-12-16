"""M4.5-T4: 100% HTTP 全链路端到端验收（浏览器操作等价路径）。

从空白 ``workspace`` 出发，不调用任何 CLI 命令，仅通过 FastAPI HTTP 接口
走完浏览器审核台的完整 7 步：

1. ``POST /api/corpus/ingest/upload`` 上传 3 话合成漫画 ZIP → 轮询 / SSE 至完成；
2. ``POST /api/series/{id}/bgm/upload`` 上传分析干声轨与戏剧切片轨 2 首合成 WAV；
3. ``POST /api/series/{id}/projects`` 新建选题项目；
4. ``POST .../plan/generate`` → PUT → ``POST .../plan/approve``（卡点 #1）；
5. ``POST .../script/generate`` → ``GET .../script`` 核对 focused_review_cards 与
   hitl_stats → ``POST .../beats/{id}/preview-tts`` 单句试听（卡点 #2）；
6. ``POST .../render`` 带上传的双 BGM 跑 ``draft`` 与 ``final`` → SSE 任务流 →
   ``GET .../outputs`` → 通过 ``/api/media/...`` 真实拉取 ``final.mp4`` 字节；
7. 全程校验所有 API JSON 响应与落盘文件 **0 处绝对路径泄露**。

模型供应商全部用确定性假实现（零真实外网请求）；渲染沿用本地 FFmpeg。
"""

from __future__ import annotations

import io
import json
import math
import time
import wave
import zipfile
from pathlib import Path
from typing import Any, Iterator

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.providers.tts_base import TTSResult, WordTiming
from comiclens.web.server import create_app

SERIES_ID = "demo"
PROJECT_ID = "p1"
EPISODE_COUNT = 3
PAGES_PER_EPISODE = 6


# ---------------------------------------------------------------------------
# 合成素材
# ---------------------------------------------------------------------------


def _page_bytes(seed: int = 0, *, width: int = 450, height: int = 600) -> bytes:
    """一张可被切图引擎识别为「一格」的合成漫画页（白底黑椭圆）。"""
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((60 + seed * 7, 90, 210 + seed * 7, 240), fill=(15, 15, 15))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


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


def _comic_zip() -> bytes:
    entries: dict[str, bytes] = {}
    for episode in range(1, EPISODE_COUNT + 1):
        for page in range(1, PAGES_PER_EPISODE + 1):
            entries[f"ep_{episode:03d}/{page:03d}.png"] = _page_bytes(episode * 10 + page)
    return _zip_bytes(entries)


# ---------------------------------------------------------------------------
# 测试替身（同一假模型同时服务 S3 识图与 planner / scriptwriter）
# ---------------------------------------------------------------------------


class FakeStudioLLM:
    """S3 识图按面板标签逐格回包；文本 prompt 按阶段分派 plan / script。"""

    def __init__(self) -> None:
        self.vision_calls: list[dict[str, Any]] = []
        self.text_calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> LLMResponse:
        content = messages[0].content
        model = str(kwargs.get("model") or "qwen3.7-plus")
        if isinstance(content, list):
            self.vision_calls.append({"model": model})
            labels: list[str] = []
            for part in content:
                if part.type == "text" and part.text.startswith("【待抽取面板"):
                    labels.append(part.text.split("：", 1)[1].rstrip("】"))
            panels = [self._vision_payload(key) for key in labels]
            return LLMResponse(
                content=json.dumps({"panels": panels}, ensure_ascii=False), model=model
            )
        prompt = content if isinstance(content, str) else str(content)
        self.text_calls.append({"model": model, "prompt_head": prompt[:80]})
        if "阶段一" in prompt:
            payload: Any = _plan_payload()
        elif "阶段二" in prompt:
            payload = _script_payload()
        else:  # pragma: no cover - 防御：未知 prompt 直接失败
            raise AssertionError(f"未知的文本 prompt：{prompt[:120]!r}")
        return LLMResponse(
            content=json.dumps(payload, ensure_ascii=False), model=model
        )

    @staticmethod
    def _vision_payload(key: str) -> dict[str, Any]:
        return {
            "panel_key": key,
            "scene_summary": "雨夜街道，男子抬手挡住去路。",
            "characters_visible": ["林夏"],
            "dramatic_score": 4,
            "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
            "dialogues": [
                {
                    "speaker": "林夏",
                    "kind": "dialogue",
                    "original_text": "지나갈 수 없어.",
                    "translated_text": "你过不去。",
                    "emotion": "tense",
                    "bbox_norm": None,
                }
            ],
        }


class FakeMiniMaxTTS:
    def __init__(self, *, duration_ms: int = 2500) -> None:
        self.duration_ms = duration_ms
        self.calls: list[dict[str, Any]] = []

    async def synthesize(
        self, text, *, voice_id, emotion="neutral", emotion_instruction="",
        language="zh-CN", sound_effect="", speed=1.0, pitch=0,
        subtitle_enable=False,
    ) -> TTSResult:
        self.calls.append({"text": text, "voice_id": voice_id, "emotion": emotion})
        return TTSResult(
            audio_bytes=_sine_wav(self.duration_ms),
            sample_rate=32000,
            audio_format="wav",
            duration_ms=self.duration_ms,
            word_timings=(WordTiming(text="这一格", start_ms=0, end_ms=1200),),
            voice_id=voice_id,
            model="speech-2.8-hd",
        )


# ---------------------------------------------------------------------------
# 模型返回载荷（3 话 × 6 格 = 18 有效格 → 引用预算 floor(18×0.20)=3）
# ---------------------------------------------------------------------------


def _plan_payload() -> dict[str, Any]:
    return {
        "project_id": PROJECT_ID,
        "core_thesis": "表面是复仇，内核是失控的控制欲。",
        "title_candidates": ["标题一：反转", "标题二：失控", "标题三：真相"],
        "opening_hook": "以第一话的雨夜对峙倒叙开场。",
        "opening_hook_panel_keys": ["ep001:p_001"],
        "highlight_clips": [
            {
                "clip_id": "clip_01",
                "title": "走廊摊牌",
                "start_panel_key": "ep001:p_002",
                "end_panel_key": "ep001:p_002",
                "panel_keys": ["ep001:p_002"],
                "explosion_reason": "第一次公开撕裂",
                "suggested_bgm_mood": "tension",
            },
            {
                "clip_id": "clip_02",
                "title": "雨夜爆发",
                "start_panel_key": "ep001:p_003",
                "end_panel_key": "ep001:p_003",
                "panel_keys": ["ep001:p_003"],
                "explosion_reason": "情绪爆点",
                "suggested_bgm_mood": "action",
            },
        ],
        "analysis_dimensions": [
            {
                "dim_id": "dim_01",
                "heading": "人设反差",
                "thesis": "受害者与加害者的身份在同一格完成翻转。",
                "evidence_panel_keys": ["ep001:p_001"],
            },
            {
                "dim_id": "dim_02",
                "heading": "伏笔回收",
                "thesis": "开篇的信物在三话后换了持有者。",
                "evidence_panel_keys": ["ep001:p_002"],
            },
        ],
    }


def _script_payload() -> dict[str, Any]:
    """9 拍脚本：只引用 ep001:p_002 / ep001:p_003 两格（≤ 预算 3），避开末话禁区。"""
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
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_002"]},
            },
            {
                "beat_id": "b003", "section_id": "body", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "注意她眼角的泪光与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "tts_text": "注意她眼角的泪光<#0.5#>与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "emotion": "sad", "speed": 1.0,
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep001:p_003"],
                           "annotation_bbox": None},
            },
            {
                "beat_id": "b004", "section_id": "body", "track": "commentary",
                "speaker": "narrator", "audio_scene": "analysis_dry",
                "narration_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "tts_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "emotion": "surprised", "speed": 1.0,
                "visual": {"kind": "split_compare", "panel_keys": ["ep001:p_002", "ep001:p_003"],
                           "compare_labels": ["第一话的信物", "三话后的持有者"]},
            },
            {
                "beat_id": "b005", "section_id": "body", "track": "clip_dialogue",
                "speaker": "顾北", "audio_scene": "drama_clip",
                "narration_text": "把它还给我，这不是你该碰的东西。",
                "tts_text": "把它还给我，这不是你该碰的东西。",
                "emotion": "angry", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_003"]},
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
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep001:p_002"],
                           "annotation_bbox": None},
            },
            {
                "beat_id": "b008", "section_id": "body", "track": "clip_dialogue",
                "speaker": "顾北", "audio_scene": "drama_clip",
                "narration_text": "别回头。",
                "tts_text": "别回头。",
                "emotion": "fearful", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_002"]},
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


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------


def _wait_for_ingest_job(client: TestClient, job_id: str, *, timeout_s: float = 90.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    snapshot: dict[str, Any] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/ingest-jobs/{job_id}")
        assert response.status_code == 200, response.text
        snapshot = response.json()
        if snapshot["status"] in {"succeeded", "failed"}:
            return snapshot
        time.sleep(0.05)
    raise AssertionError(f"入库任务未在 {timeout_s}s 内结束：{snapshot}")


def _collect_render_sse(client: TestClient, job_id: str) -> list[dict[str, Any]]:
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


def _assert_render_stages(frames: list[dict[str, Any]]) -> None:
    order = {"visual_cards": 0, "tts": 1, "timeline": 2, "render": 3, "done": 4}
    stages = [frame["stage"] for frame in frames]
    for expected in order:
        assert expected in stages, f"缺少阶段事件 {expected}: {stages}"
    values = [order[stage] for stage in stages]
    assert values == sorted(values)
    progress = [frame["progress"] for frame in frames]
    assert progress == sorted(progress)
    assert progress[-1] == 100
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


def _absolute_path_leaks(payload: Any, workspace: Path) -> list[str]:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    leaks: list[str] = []
    for needle in (
        str(workspace), str(workspace.resolve()), str(Path.home()), "/Users/", "/home/",
    ):
        if needle and needle in text:
            leaks.append(needle)
    return leaks


def _assert_disk_has_no_absolute_paths(workspace: Path) -> None:
    for json_path in sorted(workspace.rglob("*.json")):
        document = json.loads(json_path.read_text(encoding="utf-8"))
        for text in _iter_strings(document):
            assert not text.startswith(("/", "~")), f"{json_path}: 绝对路径 {text!r}"
            assert str(workspace) not in text, f"{json_path}: 泄露 workspace 绝对路径 {text!r}"


# ---------------------------------------------------------------------------
# 主测试：纯 HTTP 7 步全链路（浏览器等价路径）
# ---------------------------------------------------------------------------


def test_browser_full_pipeline_via_http(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    llm = FakeStudioLLM()
    fake_tts = FakeMiniMaxTTS()
    seen_responses: list[tuple[str, Any]] = []

    def remember(label: str, response) -> None:
        seen_responses.append((label, response))

    app = create_app(workspace, llm_client=llm, tts_client=fake_tts)
    with TestClient(app) as client:
        # ------------------------------------------------------------------
        # 步骤 1：上传 3 话合成漫画 ZIP → 轮询 + SSE 至完成
        # ------------------------------------------------------------------
        upload = client.post(
            "/api/corpus/ingest/upload",
            data={
                "series_id": SERIES_ID,
                "series_title": "雨夜追踪",
                "upload_mode": "zip",
            },
            files={"files": ("comic.zip", _comic_zip(), "application/zip")},
        )
        remember("ingest upload", upload)
        assert upload.status_code == 202, upload.text
        uploaded = upload.json()
        assert uploaded["episodes"] == [1, 2, 3]
        ingest_job_id = uploaded["job_id"]

        snapshot = _wait_for_ingest_job(client, ingest_job_id)
        remember("ingest snapshot", snapshot)
        assert snapshot["status"] == "succeeded", snapshot
        assert snapshot["stage"] == "done"
        assert snapshot["progress"] == 100
        assert snapshot["succeeded_episodes"] == [1, 2, 3]
        assert snapshot["total_panels"] == EPISODE_COUNT * PAGES_PER_EPISODE
        assert snapshot["valid_panels"] == EPISODE_COUNT * PAGES_PER_EPISODE
        assert snapshot["vlm_calls"] == 6  # 每话 6 格分 2 批识别
        results = snapshot["episode_results"]
        assert [item["episode_no"] for item in results] == [1, 2, 3]
        for item in results:
            assert item["status"] == "succeeded"
            assert item["valid_panels"] == PAGES_PER_EPISODE
        assert "s3_vision" in results[0]["stages"]

        sse_ingest = client.get(f"/api/ingest-jobs/{ingest_job_id}/events")
        assert sse_ingest.status_code == 200
        assert sse_ingest.headers["content-type"].startswith("text/event-stream")
        assert "event: s2_segment" in sse_ingest.text
        assert "event: s3_vision" in sse_ingest.text
        assert "event: done" in sse_ingest.text
        assert _absolute_path_leaks(sse_ingest.text, workspace) == []

        # ------------------------------------------------------------------
        # 步骤 2：上传分析干声轨 / 戏剧切片轨 2 首合成 WAV BGM
        # ------------------------------------------------------------------
        analysis_upload = client.post(
            f"/api/series/{SERIES_ID}/bgm/upload",
            files={"file": ("analysis_dry.wav", _sine_wav(4000, freq=220), "audio/wav")},
        )
        remember("bgm analysis upload", analysis_upload)
        assert analysis_upload.status_code == 200, analysis_upload.text
        analysis_bgm = analysis_upload.json()
        assert analysis_bgm["filename"] == "analysis_dry.wav"
        assert analysis_bgm["relpath"] == "_global_cache/bgm/analysis_dry.wav"
        assert analysis_bgm["size_bytes"] > 44

        drama_upload = client.post(
            f"/api/series/{SERIES_ID}/bgm/upload",
            files={"file": ("drama_clip.wav", _sine_wav(4000, freq=330), "audio/wav")},
        )
        remember("bgm drama upload", drama_upload)
        assert drama_upload.status_code == 200, drama_upload.text
        drama_bgm = drama_upload.json()
        assert drama_bgm["relpath"] == "_global_cache/bgm/drama_clip.wav"

        bgm_list = client.get(f"/api/series/{SERIES_ID}/bgm")
        remember("bgm list", bgm_list)
        assert bgm_list.status_code == 200
        listed = bgm_list.json()
        assert listed["series_id"] == SERIES_ID
        assert [item["relpath"] for item in listed["items"]] == [
            analysis_bgm["relpath"], drama_bgm["relpath"],
        ]
        for item in listed["items"]:
            media = client.get(item["audio_url"])
            assert media.status_code == 200
            assert media.headers["content-type"] == "audio/wav"
            assert len(media.content) == item["size_bytes"]

        # ------------------------------------------------------------------
        # 步骤 3：新建选题项目（3 话全部入项目）
        # ------------------------------------------------------------------
        created = client.post(
            f"/api/series/{SERIES_ID}/projects",
            json={
                "project_id": PROJECT_ID,
                "source_episodes": [1, 2, 3],
                "mode": "deep_commentary",
            },
        )
        remember("create project", created)
        assert created.status_code == 201, created.text
        config = created.json()
        assert config["project_id"] == PROJECT_ID
        assert config["source_episodes"] == [1, 2, 3]
        assert config["mode"] == "deep_commentary"

        # ------------------------------------------------------------------
        # 步骤 4：卡点 #1 —— plan/generate → PUT → plan/approve
        # ------------------------------------------------------------------
        plan_gen = client.post(f"/api/projects/{SERIES_ID}/{PROJECT_ID}/plan/generate", json={})
        remember("plan generate", plan_gen)
        assert plan_gen.status_code == 200, plan_gen.text
        plan_data = plan_gen.json()
        assert plan_data["total_valid_panels"] == 18
        assert plan_data["missing_panel_keys"] == []
        assert plan_data["editorial_plan"]["approved"] is False
        assert len(plan_data["editorial_plan"]["title_candidates"]) == 3
        assert plan_data["panel_thumbnails"]
        for url in plan_data["panel_thumbnails"].values():
            assert url.startswith(f"/api/media/{SERIES_ID}/")
            thumb = client.get(url)
            assert thumb.status_code == 200

        plan_doc = dict(plan_data["editorial_plan"])
        plan_doc["selected_title"] = "标题二：失控"
        plan_doc["human_notes"] = "签核：聚焦雨夜对峙，保留双声场。"
        saved_plan = client.put(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/plan",
            json={"editorial_plan": plan_doc},
        )
        remember("plan put", saved_plan)
        assert saved_plan.status_code == 200, saved_plan.text
        assert saved_plan.json()["editorial_plan"]["approved"] is False

        approved = client.post(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/plan/approve",
            json={"selected_title": "标题二：失控", "human_notes": "签核：聚焦雨夜对峙。"},
        )
        remember("plan approve", approved)
        assert approved.status_code == 200, approved.text
        signed_plan = approved.json()["editorial_plan"]
        assert signed_plan["approved"] is True
        assert signed_plan["approved_at"]
        assert signed_plan["selected_title"] == "标题二：失控"
        assert len(llm.text_calls) == 1
        assert llm.text_calls[0]["model"] == "qwen4-max"
        assert len(llm.vision_calls) == 6

        # ------------------------------------------------------------------
        # 步骤 5A：卡点 #2 —— script/generate → GET script 核对人工复核
        # ------------------------------------------------------------------
        script_gen = client.post(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/script/generate", json={}
        )
        remember("script generate", script_gen)
        assert script_gen.status_code == 200, script_gen.text
        generated = script_gen.json()
        assert len(generated["script"]["beats"]) == 9
        assert generated["script"]["selected_title"] == "标题二：失控"
        report = generated["compliance_report"]
        assert report["all_passed"] is True
        assert [m["metric_id"] for m in report["metrics"]] == [
            "commentary_char_ratio",
            "unique_panel_quote_ratio",
            "max_consecutive_raw_panels",
            "visual_card_duration_ratio",
            "no_ending_spoiler",
        ]
        assert all(m["passed"] for m in report["metrics"])
        assert len(llm.text_calls) == 2
        assert llm.text_calls[1]["model"] == "qwen3.7-plus"

        script_http = client.get(f"/api/projects/{SERIES_ID}/{PROJECT_ID}/script")
        remember("script get", script_http)
        assert script_http.status_code == 200, script_http.text
        review = script_http.json()
        cards = review["focused_review_cards"]
        assert [card["panel_key"] for card in cards] == ["ep001:p_002", "ep001:p_003"]
        for card in cards:
            assert card["image_url"] == f"/api/media/{SERIES_ID}/{card['image_relpath']}"
            assert card["original_text"] and card["translated_text"]
            assert card["beat_ids"]
            image = client.get(card["image_url"])
            assert image.status_code == 200
            assert image.headers["content-type"] == "image/png"
        assert review["hitl_stats"] == {
            "selected_panel_count": 2,
            "total_valid_panels": 18,
            "skipped_panel_count": 16,
            "skip_ratio": 0.8889,
        }
        # 双轨隔离：字幕干净，停顿标签只留在 tts_text
        beats = review["script"]["beats"]
        assert all("<#" not in beat["narration_text"] for beat in beats)
        b003 = next(beat for beat in beats if beat["beat_id"] == "b003")
        assert "<#0.5#>" in b003["tts_text"]

        # ------------------------------------------------------------------
        # 步骤 5B：单句试听 preview-tts（未命中 → 命中，WAV 可播放）
        # ------------------------------------------------------------------
        preview1 = client.post(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/beats/b003/preview-tts", json={}
        )
        remember("preview-tts #1", preview1)
        assert preview1.status_code == 200, preview1.text
        p1 = preview1.json()
        assert p1["beat_id"] == "b003"
        assert p1["cache_hit"] is False
        assert p1["duration_ms"] > 0
        assert p1["audio_url"].startswith(f"/api/media/{SERIES_ID}/")
        assert p1["voice_id"]
        preview_wav = client.get(p1["audio_url"])
        assert preview_wav.status_code == 200
        assert preview_wav.headers["content-type"] == "audio/wav"
        assert len(preview_wav.content) > 44

        preview2 = client.post(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/beats/b003/preview-tts", json={}
        )
        remember("preview-tts #2", preview2)
        assert preview2.status_code == 200
        assert preview2.json()["cache_hit"] is True
        assert preview2.json()["fingerprint"] == p1["fingerprint"]
        assert len(fake_tts.calls) == 1

        compliance_http = client.get(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/compliance"
        )
        remember("compliance", compliance_http)
        assert compliance_http.status_code == 200
        assert compliance_http.json()["all_passed"] is True
        assert compliance_http.json()["stale"] is False

        # ------------------------------------------------------------------
        # 步骤 6A：草稿渲染（带双 BGM）→ SSE → outputs
        # ------------------------------------------------------------------
        render_body = {
            "mode": "draft",
            "bgm_analysis": analysis_bgm["relpath"],
            "bgm_drama": drama_bgm["relpath"],
        }
        draft_post = client.post(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/render", json=render_body
        )
        remember("render draft", draft_post)
        assert draft_post.status_code == 202, draft_post.text
        draft_job_id = draft_post.json()["job_id"]
        assert draft_post.json()["mode"] == "draft"

        draft_frames = _collect_render_sse(client, draft_job_id)
        _assert_render_stages(draft_frames)
        assert draft_frames[-1]["output_url"] == (
            f"/api/media/{SERIES_ID}/projects/{PROJECT_ID}/05_out/draft.mp4"
        )
        draft_snapshot = client.get(f"/api/jobs/{draft_job_id}")
        remember("job draft snapshot", draft_snapshot)
        assert draft_snapshot.status_code == 200
        draft_job = draft_snapshot.json()
        assert draft_job["status"] == "succeeded"
        assert draft_job["output_relpath"] == "05_out/draft.mp4"
        assert draft_job["timeline_duration_ms"] > 0

        outputs_draft = client.get(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/outputs"
        )
        remember("outputs after draft", outputs_draft)
        assert outputs_draft.status_code == 200
        out_draft = outputs_draft.json()
        assert out_draft["draft"]["ready"] is True
        assert out_draft["draft"]["url"] == (
            f"/api/media/{SERIES_ID}/projects/{PROJECT_ID}/05_out/draft.mp4"
        )
        assert out_draft["final"]["ready"] is False
        draft_mp4 = client.get(out_draft["draft"]["url"])
        assert draft_mp4.status_code == 200
        assert draft_mp4.headers["content-type"] == "video/mp4"
        assert b"ftyp" in draft_mp4.content[:64]

        # 时间轴已写入双声场 BGM 分段（相对路径，不落盘绝对路径）
        timeline_path = (
            workspace / SERIES_ID / "projects" / PROJECT_ID / "04_timeline" / "timeline.json"
        )
        timeline = json.loads(timeline_path.read_text(encoding="utf-8"))
        segments = timeline["bgm_segments"]
        assert {segment["audio_scene"] for segment in segments} == {
            "analysis_dry", "drama_clip",
        }
        assert {segment["bgm_relpath"] for segment in segments} == {
            analysis_bgm["relpath"], drama_bgm["relpath"],
        }

        # ------------------------------------------------------------------
        # 步骤 6B：终版渲染（带双 BGM）→ SSE → outputs → 真实拉取 final.mp4 字节
        # ------------------------------------------------------------------
        final_post = client.post(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/render",
            json={**render_body, "mode": "final"},
        )
        remember("render final", final_post)
        assert final_post.status_code == 202, final_post.text
        final_job_id = final_post.json()["job_id"]

        final_frames = _collect_render_sse(client, final_job_id)
        _assert_render_stages(final_frames)
        assert final_frames[-1]["output_url"] == (
            f"/api/media/{SERIES_ID}/projects/{PROJECT_ID}/05_out/final.mp4"
        )
        final_snapshot = client.get(f"/api/jobs/{final_job_id}")
        remember("job final snapshot", final_snapshot)
        assert final_snapshot.status_code == 200
        final_job = final_snapshot.json()
        assert final_job["status"] == "succeeded"
        assert final_job["output_relpath"] == "05_out/final.mp4"
        assert final_job["timeline_duration_ms"] > 0

        outputs_final = client.get(
            f"/api/projects/{SERIES_ID}/{PROJECT_ID}/outputs"
        )
        remember("outputs after final", outputs_final)
        assert outputs_final.status_code == 200
        out_final = outputs_final.json()
        assert out_final["draft"]["ready"] is True
        assert out_final["final"]["ready"] is True
        assert out_final["final"]["size_bytes"] > 1024
        assert out_final["final"]["url"] == (
            f"/api/media/{SERIES_ID}/projects/{PROJECT_ID}/05_out/final.mp4"
        )

        final_mp4 = client.get(out_final["final"]["url"])
        remember("final mp4", final_mp4)
        assert final_mp4.status_code == 200
        assert final_mp4.headers["content-type"] == "video/mp4"
        assert b"ftyp" in final_mp4.content[:64]
        assert len(final_mp4.content) == out_final["final"]["size_bytes"]
        assert (workspace / SERIES_ID / "projects" / PROJECT_ID / "05_out" / "final.mp4").is_file()

        # 系列汇总反映最终产物与合规状态
        series_list = client.get("/api/series")
        remember("series list", series_list)
        assert series_list.status_code == 200
        summary = next(item for item in series_list.json() if item["series_id"] == SERIES_ID)
        assert summary["projects"][0]["project_id"] == PROJECT_ID
        assert summary["projects"][0]["has_final"] is True

    # ------------------------------------------------------------------
    # 步骤 7：全程校验所有 API JSON 响应 0 处绝对路径泄露
    # ------------------------------------------------------------------
    for label, item in seen_responses:
        if isinstance(item, dict):
            payload = item
        else:
            content_type = item.headers.get("content-type", "")
            if content_type.startswith(("video/", "audio/", "image/")):
                continue  # 二进制产物另行校验（content-type / ftyp / 字节长度）
            assert not content_type.startswith("text/event-stream")
            payload = item.json()
        leaks = _absolute_path_leaks(payload, workspace)
        assert leaks == [], f"{label}: 响应泄露绝对路径 {leaks}"
    _assert_disk_has_no_absolute_paths(workspace)
