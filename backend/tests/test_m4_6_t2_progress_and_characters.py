"""M4.6-T2: 入库细粒度实时进度 + 随漫画自动发现角色 + 音色目录/试听 API。

覆盖工单验收：

* 单话 / 多话入库 SSE 推送 >= 4 个递增 progress，含 s1_crawl / s2_segment / s3_vision
  的细粒度 stage_detail 与非空 recent_logs；
* 多话入库 current_episode=19 -> current_episode_index=1、total_episodes=2、
  requested_episodes=[19, 20]；
* GET /api/series/{id}/ingest-jobs/active 运行中返回快照、结束后 active=False；
* SSE 帧与快照零绝对路径泄露；
* 角色发现按漫画隔离（5081 恩慧/道振，9002 林夏/陆沉）、过滤泛称、不覆盖已保存 voice_id；
* GET /api/voices 与 MINIMAX_VOICES 完全一致；
* POST /api/voices/preview 走注入的 fake TTS，写缓存 WAV 并返回可访问的 /api/media 相对路径，
  同参数二次命中缓存。
"""

from __future__ import annotations

import asyncio
import io
import json
import time
import wave
from pathlib import Path
from typing import Any

import test_m4_5_t1_web_ingest as _ingest_tests
from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.providers.tts_base import TTSResult
from comiclens.providers.tts_minimax import (
    DEFAULT_VOICE,
    MINIMAX_NARRATOR_VOICE_IDS,
    MINIMAX_VOICE_IDS,
    MINIMAX_VOICES,
    wav_duration_ms,
)
from comiclens.web.server import create_app
from starlette.testclient import TestClient

_PAGE_BYTES = _ingest_tests._page_bytes
_UPLOAD_ZIP = _ingest_tests._upload_zip
_WAIT_FOR_JOB = _ingest_tests._wait_for_job


# ---------------------------------------------------------------------------
# 替身与辅助
# ---------------------------------------------------------------------------


class _SlowVisionLLM:
    """与验收同一 JSON 形状，但每次调用带延迟，便于验证 active 端点。"""

    def __init__(self, *, delay_s: float = 0.0) -> None:
        self.delay_s = delay_s
        self.calls = 0

    async def chat(self, messages: list[ChatMessage], *, model: str, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        parts = messages[0].content
        parts = parts if isinstance(parts, list) else []
        labels: list[str] = []
        for part in parts:
            if part.type == "text" and part.text.startswith("【待抽取面板"):
                labels.append(part.text.split("：", 1)[1].rstrip("】"))
        if not labels:
            labels = ["ep019:p_001"]
        panels = []
        for key in labels:
            panels.append(
                {
                    "panel_key": key,
                    "scene_summary": "雨夜街道，两人对峙。",
                    "characters_visible": ["恩慧", "道振"],
                    "dramatic_score": 4,
                    "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
                    "dialogues": [
                        {
                            "speaker": "恩慧",
                            "kind": "dialogue",
                            "original_text": "원문",
                            "translated_text": "你不能走。",
                            "emotion": "tense",
                            "bbox_norm": None,
                        }
                    ],
                }
            )
        return LLMResponse(
            content=json.dumps({"panels": panels}, ensure_ascii=False), model=model
        )


def _wav_bytes(duration_ms: int = 600, sample_rate: int = 32000) -> bytes:
    frames = b"\x00\x01" * int(sample_rate * duration_ms / 1000)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(frames)
    return buffer.getvalue()


class _FakePreviewTTS:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def synthesize(self, text, *, voice_id, **kwargs: Any) -> TTSResult:  # type: ignore[no-untyped-def]
        self.calls.append({"text": text, "voice_id": voice_id, **kwargs})
        audio = _wav_bytes(600)
        return TTSResult(
            audio_bytes=audio,
            sample_rate=32000,
            audio_format="wav",
            duration_ms=600,
            word_timings=(),
            voice_id=voice_id,
            model="speech-2.8-hd",
        )


def _parse_sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for chunk in body.split("\n\n"):
        event = ""
        data: dict[str, Any] | None = None
        for line in chunk.split("\n"):
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        if data is not None:
            events.append((event, data))
    return events


def _leaks(payload: Any, workspace: Path) -> list[str]:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return [needle for needle in (str(workspace), str(workspace.resolve()), "/Users/", "/home/") if needle in text]


def _write_series(
    workspace: Path,
    series_id: str,
    title: str,
    episodes: dict[int, dict[str, Any]],
) -> Path:
    """建立最小 corpus：catalog.json + 每话 vision.json。"""
    series_root = workspace / series_id
    corpus = series_root / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    catalog = {
        "schema_version": "1.0",
        "series_id": series_id,
        "series_title": title,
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
            for number in episodes
        ],
    }
    (corpus / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    for number, vision in episodes.items():
        ep_dir = corpus / "episodes" / f"ep_{number:03d}"
        (ep_dir / "03_vision").mkdir(parents=True, exist_ok=True)
        (ep_dir / "03_vision" / "vision.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": series_id,
                    "episode_no": number,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "panels": vision["panels"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return series_root


def _panel(index: int, dialogues: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "panel_key": f"ep001:p_{index:03d}",
        "scene_summary": "雨夜对话。",
        "characters_visible": [],
        "dramatic_score": 3,
        "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
        "dialogues": [
            {
                "speaker": speaker,
                "kind": "dialogue",
                "original_text": "원문",
                "translated_text": line,
                "emotion": "neutral",
                "bbox_norm": None,
            }
            for speaker, line in dialogues
        ],
    }


# ---------------------------------------------------------------------------
# 入库细粒度进度
# ---------------------------------------------------------------------------


def test_upload_zip_multi_episode_streams_incremental_sse_progress(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = create_app(workspace, llm_client=_SlowVisionLLM())
    entries = {
        "ep_019/001.png": _PAGE_BYTES(0),
        "ep_019/002.png": _PAGE_BYTES(2),
        "ep_020/001.png": _PAGE_BYTES(5),
    }
    with TestClient(app) as client:
        response = _UPLOAD_ZIP(client, "up_series", entries)
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["episodes"] == [19, 20]
        job_id = body["job_id"]
        snapshot = _WAIT_FOR_JOB(client, job_id)
        assert snapshot["status"] == "succeeded", snapshot
        assert snapshot["current_episode"] == 20
        assert snapshot["current_episode_index"] == 2
        assert snapshot["completed_episodes"] == 2
        assert snapshot["total_episodes"] == 2
        assert snapshot["requested_episodes"] == [19, 20]

        events = _parse_sse(client.get(f"/api/ingest-jobs/{job_id}/events").text)
        assert events
        assert _leaks(events, workspace) == []
        assert _leaks(snapshot, workspace) == []

    progress_values = [data["progress"] for _, data in events]
    assert progress_values == sorted(progress_values)
    assert len(set(progress_values)) >= 4, progress_values
    assert progress_values[-1] == 100

    types = [event for event, _ in events]
    assert "s1_crawl" in types
    assert "s2_segment" in types
    assert "s3_vision" in types
    assert "done" in types

    details_by_stage: dict[str, list[str]] = {}
    for _, data in events:
        details_by_stage.setdefault(data["stage"], []).append(data["stage_detail"])
    assert any("识图" in detail for detail in details_by_stage.get("s3_vision", []))
    assert any(detail for detail in details_by_stage.get("s1_crawl", []))
    assert any(detail for detail in details_by_stage.get("s2_segment", []))

    # 多话序号：首话 current_episode=19 时 current_episode_index 必须是 1。
    first_episode_events = [data for _, data in events if data["current_episode"] == 19]
    assert first_episode_events
    assert all(data["current_episode_index"] == 1 for data in first_episode_events if data["current_episode"] == 19)

    # 每秒级结构日志：非空、<=40 条、字段齐全。
    assert snapshot["recent_logs"]
    assert len(snapshot["recent_logs"]) <= 40
    for log in snapshot["recent_logs"]:
        assert {"seq", "timestamp", "stage", "episode_no", "message"} <= set(log)
    assert isinstance(snapshot["elapsed_ms"], int) and snapshot["elapsed_ms"] >= 0


def test_single_episode_ingest_progress_never_stays_flat(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = create_app(workspace, llm_client=_SlowVisionLLM())
    app_entries = {"ep_001/001.png": _PAGE_BYTES(0), "ep_001/002.png": _PAGE_BYTES(3)}
    with TestClient(app) as client:
        response = _UPLOAD_ZIP(client, "single_series", app_entries)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        snapshot = _WAIT_FOR_JOB(client, job_id)
        assert snapshot["status"] == "succeeded", snapshot
        assert snapshot["requested_episodes"] == [1]
        events = _parse_sse(client.get(f"/api/ingest-jobs/{job_id}/events").text)
    progress_values = [data["progress"] for _, data in events]
    assert progress_values == sorted(progress_values)
    assert len(set(progress_values)) >= 4
    assert any(data["stage_detail"] for _, data in events)


def test_active_ingest_job_endpoint_tracks_running_and_finished_job(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = create_app(workspace, llm_client=_SlowVisionLLM(delay_s=0.2))
    entries = {"ep_001/001.png": _PAGE_BYTES(0), "ep_002/001.png": _PAGE_BYTES(5)}
    with TestClient(app) as client:
        response = _UPLOAD_ZIP(client, "active_series", entries)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]

        saw_active = False
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            active = client.get("/api/series/active_series/ingest-jobs/active")
            assert active.status_code == 200, active.text
            payload = active.json()
            if payload["active"]:
                saw_active = True
                job = payload["job"]
                assert job["job_id"] == job_id
                assert job["requested_episodes"] == [1, 2]
                assert job["total_episodes"] == 2
                assert "current_episode_index" in job
                assert "stage_detail" in job
                assert "recent_logs" in job
                assert _leaks(payload, workspace) == []
                break
            if payload["job"] is None and saw_active:
                break
            time.sleep(0.02)
        assert saw_active, "未在任务运行期间拿到 active=True 快照"

        snapshot = _WAIT_FOR_JOB(client, job_id)
        assert snapshot["status"] == "succeeded"
        after = client.get("/api/series/active_series/ingest-jobs/active")
        assert after.status_code == 200
        assert after.json() == {"active": False, "job": None}

        # 另一个存在但没有任务的系列：
        other = client.get("/api/series/active_series/ingest-jobs/active")
        assert other.json()["active"] is False


# ---------------------------------------------------------------------------
# 角色自动发现
# ---------------------------------------------------------------------------


def _build_two_series(workspace: Path) -> None:
    _write_series(
        workspace,
        "5081",
        "唯一的希望",
        {
            1: {
                "panels": [
                    _panel(1, [("恩慧", "你根本不知道我经历了什么。"), ("旁白", "夜色渐深。"), ("未知", "……")]),
                    _panel(2, [("恩慧", "把信还给我。"), ("道振", "那要看你拿什么换。"), (" 路人 ", "快走吧。")]),
                ]
            },
            2: {
                "panels": [
                    _panel(3, [("恩慧", "成交。"), ("道振", "好。"), ("narrator", "沉默。"), ("Unknown", "…")])
                ]
            },
        },
    )
    _write_series(
        workspace,
        "9002",
        "另一部作品",
        {
            1: {
                "panels": [
                    _panel(1, [("林夏", "我不会回头。"), ("陆沉", "你会后悔的。"), ("众人", "安静。")]),
                ]
            }
        },
    )


def test_character_discovery_is_isolated_per_series_and_filters_generic_speakers(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    _build_two_series(workspace)
    app = create_app(workspace)
    with TestClient(app) as client:
        resp = client.post("/api/series/5081/characters/discover")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["series_id"] == "5081"
        assert data["series_title"] == "唯一的希望"
        names = {item["canonical_name"] for item in data["discovered"]}
        assert names == {"恩慧", "道振"}
        assert set(data["stats"]) == {"恩慧", "道振"}
        assert data["stats"]["恩慧"]["appearances"] == 3
        assert data["stats"]["道振"]["appearances"] == 2
        assert data["stats"]["恩慧"]["episodes"] == [1, 2]
        assert data["stats"]["恩慧"]["sample_lines"] == [
            "你根本不知道我经历了什么。",
            "把信还给我。",
        ]
        assert all(len(line) <= 40 for line in data["stats"]["恩慧"]["sample_lines"])
        assert data["added_count"] == 2
        assert data["total_discovered"] == 2

        registry = data["registry"]
        assert registry["series_id"] == "5081"
        assert {entry["canonical_name"] for entry in registry["characters"]} == {"恩慧", "道振"}
        voice_ids = [entry["voice_id"] for entry in registry["characters"]]
        assert all(voice_ids)
        assert len(set(voice_ids)) == len(voice_ids)
        assert DEFAULT_VOICE not in voice_ids
        assert all(entry["gender"] == "unknown" for entry in registry["characters"])
        char_ids = [entry["character_id"] for entry in registry["characters"]]
        assert len(set(char_ids)) == len(char_ids)
        assert char_ids == ["char_01", "char_02"]

        # 9002 完全隔离：自身注册表未创建，GET characters 显示 2 位未登记角色。
        other = client.get("/api/series/9002/characters")
        assert other.status_code == 200
        other_payload = other.json()
        assert other_payload["series_title"] == "另一部作品"
        assert other_payload["characters"] == []
        assert other_payload["unregistered_count"] == 2
        assert _leaks(data, workspace) == []
        assert _leaks(other_payload, workspace) == []

        # 9002 独立发现得到林夏 / 陆沉，不串入 5081 的角色。
        resp2 = client.post("/api/series/9002/characters/discover")
        assert resp2.status_code == 200
        names2 = {item["canonical_name"] for item in resp2.json()["discovered"]}
        assert names2 == {"林夏", "陆沉"}

        # 5081 的注册表不包含 9002 的任何人。
        stored = json.loads((workspace / "5081" / "corpus" / "characters.json").read_text("utf-8"))
        assert {entry["canonical_name"] for entry in stored["characters"]} == {"恩慧", "道振"}
        stored2 = json.loads((workspace / "9002" / "corpus" / "characters.json").read_text("utf-8"))
        assert {entry["canonical_name"] for entry in stored2["characters"]} == {"林夏", "陆沉"}

        # 首次发现后 unregistered_count 清零。
        refreshed = client.get("/api/series/5081/characters").json()
        assert refreshed["unregistered_count"] == 0


def test_character_discovery_never_overwrites_saved_voice_and_is_idempotent(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _build_two_series(workspace)
    app = create_app(workspace)
    saved_registry = {
        "schema_version": "1.0",
        "series_id": "5081",
        "narrator_voice_id": DEFAULT_VOICE,
        "characters": [
            {
                "character_id": "char_07",
                "canonical_name": "恩慧",
                "aliases": ["恩惠"],
                "gender": "female",
                "visual_notes": "长发白衬衣",
                "voice_id": "Chinese (Mandarin)_Gentle_Senior",
                "default_speed": 1.15,
                "default_pitch": 3,
            }
        ],
        "pronunciation_overrides": {"恩慧": "en hui"},
    }
    with TestClient(app) as client:
        put = client.put("/api/series/5081/characters", json=saved_registry)
        assert put.status_code == 200, put.text

        first = client.post("/api/series/5081/characters/discover").json()
        by_name = {item["canonical_name"]: item for item in first["discovered"]}
        assert by_name["恩慧"]["already_registered"] is True
        assert by_name["道振"]["already_registered"] is False
        assert first["added_count"] == 1

        registry = first["registry"]
        entries = {entry["canonical_name"]: entry for entry in registry["characters"]}
        assert entries["恩慧"]["voice_id"] == "Chinese (Mandarin)_Gentle_Senior"
        assert entries["恩慧"]["gender"] == "female"
        assert entries["恩慧"]["default_speed"] == 1.15
        assert entries["恩慧"]["default_pitch"] == 3
        assert entries["恩慧"]["aliases"] == ["恩惠"]
        assert entries["恩慧"]["visual_notes"] == "长发白衬衣"
        assert entries["恩慧"]["character_id"] == "char_07"
        # 新角色避开已有 char_07 与已占用音色。
        assert entries["道振"]["character_id"] != "char_07"
        assert entries["道振"]["voice_id"] not in {
            DEFAULT_VOICE,
            "Chinese (Mandarin)_Gentle_Senior",
        }

        # 二次调用幂等：不再新增，且已保存的音色仍保持不变。
        second = client.post("/api/series/5081/characters/discover").json()
        assert second["added_count"] == 0
        entries2 = {entry["canonical_name"]: entry for entry in second["registry"]["characters"]}
        assert entries2["恩慧"]["voice_id"] == "Chinese (Mandarin)_Gentle_Senior"
        assert len(second["registry"]["characters"]) == 2

        # 手动再改一次音色，第三次 discover 带 apply=false 也不能改动它。
        changed = json.loads(json.dumps(second["registry"]))
        for entry in changed["characters"]:
            if entry["canonical_name"] == "恩慧":
                entry["voice_id"] = "Chinese (Mandarin)_News_Anchor"
                entry["default_speed"] = 0.9
        assert client.put("/api/series/5081/characters", json=changed).status_code == 200
        third = client.post(
            "/api/series/5081/characters/discover", json={"apply": False}
        ).json()
        entries3 = {entry["canonical_name"]: entry for entry in third["registry"]["characters"]}
        assert entries3["恩慧"]["voice_id"] == "Chinese (Mandarin)_News_Anchor"
        assert entries3["恩慧"]["default_speed"] == 0.9
        assert third["added_count"] == 0


def test_discovery_includes_clip_dialogue_speakers_from_script(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _build_two_series(workspace)
    script_dir = workspace / "9002" / "projects" / "p-001" / "02_script"
    script_dir.mkdir(parents=True, exist_ok=True)
    (script_dir / "script.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "project_id": "p-001",
                "mode": "deep_commentary",
                "selected_title": "标题",
                "beats": [
                    {
                        "beat_id": "b001",
                        "section_id": "hook",
                        "track": "commentary",
                        "speaker": "narrator",
                        "audio_scene": "analysis_dry",
                        "narration_text": "一句解说。",
                        "tts_text": "一句解说。",
                        "emotion": "neutral",
                        "speed": 1.0,
                        "visual": {"kind": "title_card", "panel_keys": [], "card_headline": "标题", "card_subtext": "副题"},
                    },
                    {
                        "beat_id": "b002",
                        "section_id": "body",
                        "track": "clip_dialogue",
                        "speaker": "白鸦",
                        "audio_scene": "drama_clip",
                        "narration_text": "滚开。",
                        "tts_text": "滚开。",
                        "emotion": "angry",
                        "speed": 1.0,
                        "visual": {"kind": "panel", "panel_keys": ["ep001:p_001"]},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    app = create_app(workspace)
    with TestClient(app) as client:
        data = client.post("/api/series/9002/characters/discover").json()
    names = {item["canonical_name"] for item in data["discovered"]}
    assert names == {"林夏", "陆沉", "白鸦"}
    assert data["stats"]["白鸦"]["appearances"] == 1
    assert data["stats"]["白鸦"]["episodes"] == [1]
    assert data["stats"]["白鸦"]["sample_lines"] == ["滚开。"]


# ---------------------------------------------------------------------------
# 音色目录与试听
# ---------------------------------------------------------------------------


def test_voices_catalog_matches_minimax_voices_exactly(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ws")
    with TestClient(app) as client:
        resp = client.get("/api/voices")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["default_narrator_voice_id"] == DEFAULT_VOICE
    voices = data["voices"]
    assert len(voices) == len(MINIMAX_VOICES)
    assert [(v["voice_id"], v["label"], v["gender"]) for v in voices] == list(MINIMAX_VOICES)
    assert [v["voice_id"] for v in voices if v["recommended_for_narrator"]] == list(
        MINIMAX_NARRATOR_VOICE_IDS
    )
    assert [v["voice_id"] for v in voices[:8]] == list(MINIMAX_NARRATOR_VOICE_IDS)
    assert all(v["voice_id"] in MINIMAX_VOICE_IDS for v in voices)
    assert len({v["voice_id"] for v in voices}) == len(voices)


def test_voice_preview_synthesizes_caches_and_serves_media(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _write_series(workspace, "s1", "试听作品", {1: {"panels": [_panel(1, [("恩慧", "你好。")])]}})
    fake_tts = _FakePreviewTTS()
    app = create_app(workspace, tts_client=fake_tts)
    payload = {
        "voice_id": "Chinese (Mandarin)_News_Anchor",
        "text": "这是音色试听。",
        "speed": 1.1,
        "pitch": 2,
        "series_id": "s1",
    }
    with TestClient(app) as client:
        first = client.post("/api/voices/preview", json=payload)
        assert first.status_code == 200, first.text
        data = first.json()
        assert data["voice_id"] == payload["voice_id"]
        assert data["text"] == payload["text"]
        assert data["speed"] == 1.1
        assert data["pitch"] == 2
        assert data["cache_hit"] is False
        assert data["duration_ms"] == 600
        assert data["audio_url"].startswith("/api/media/s1/_global_cache/tts/preview_")
        assert data["audio_url"].endswith(".wav")
        assert len(fake_tts.calls) == 1
        assert fake_tts.calls[0]["voice_id"] == payload["voice_id"]
        assert fake_tts.calls[0]["speed"] == 1.1
        assert fake_tts.calls[0]["pitch"] == 2
        assert fake_tts.calls[0]["emotion"] == "neutral"
        assert "text" in fake_tts.calls[0]
        assert fake_tts.calls[0]["text"] == payload["text"]

        audio = client.get(data["audio_url"])
        assert audio.status_code == 200, audio.text
        assert audio.headers["content-type"].startswith("audio/wav")
        assert audio.content[:4] == b"RIFF"
        assert wav_duration_ms(audio.content, 32000) == 600

        cache_files = list((workspace / "s1" / "_global_cache" / "tts").glob("preview_*.wav"))
        assert len(cache_files) == 1
        assert str(workspace) not in json.dumps(data)
        assert "/Users/" not in json.dumps(data)

        # 同参数二次请求直接命中缓存，不再调用 TTS。
        second = client.post("/api/voices/preview", json=payload)
        assert second.status_code == 200, second.text
        data2 = second.json()
        assert data2["cache_hit"] is True
        assert data2["audio_url"] == data["audio_url"]
        assert data2["duration_ms"] == 600
        assert len(fake_tts.calls) == 1

        # 参数变化（pitch）产生新的缓存条目，并新增一次 TTS 调用。
        changed = dict(payload, pitch=4)
        third = client.post("/api/voices/preview", json=changed)
        assert third.status_code == 200, third.text
        assert third.json()["cache_hit"] is False
        assert len(fake_tts.calls) == 2
        assert third.json()["audio_url"] != data["audio_url"]
        assert len(list((workspace / "s1" / "_global_cache" / "tts").glob("preview_*.wav"))) == 2


def test_voice_preview_default_text_and_validation(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    _write_series(workspace, "s1", "试听作品", {1: {"panels": [_panel(1, [("恩慧", "你好。")])]}})
    fake_tts = _FakePreviewTTS()
    app = create_app(workspace, tts_client=fake_tts)
    with TestClient(app) as client:
        resp = client.post(
            "/api/voices/preview",
            json={"voice_id": "Chinese (Mandarin)_Radio_Host", "series_id": "s1"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["text"] == "你好，这是当前角色的配音音色试听效果。"
        assert fake_tts.calls[0]["voice_id"] == "Chinese (Mandarin)_Radio_Host"

        assert client.post("/api/voices/preview", json={"voice_id": ""}).status_code == 422
        assert (
            client.post("/api/voices/preview", json={"voice_id": "../etc/passwd"}).status_code
            == 422
        )
        assert (
            client.post(
                "/api/voices/preview",
                json={"voice_id": "x", "text": "长" * 81, "series_id": "s1"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/voices/preview",
                json={"voice_id": "x", "speed": 5, "series_id": "s1"},
            ).status_code
            # 允许 422 或 400 校验失败
            in {400, 422}
        )
        assert (
            client.post(
                "/api/voices/preview",
                json={"voice_id": "x", "pitch": 100, "series_id": "s1"},
            ).status_code
            in {400, 422}
        )


def test_voice_preview_without_api_key_returns_503(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_GROUP_ID", raising=False)
    workspace = tmp_path / "ws"
    _write_series(workspace, "s1", "试听作品", {1: {"panels": [_panel(1, [("恩慧", "你好。")])]}})
    app = create_app(workspace)
    with TestClient(app) as client:
        resp = client.post(
            "/api/voices/preview",
            json={"voice_id": "Chinese (Mandarin)_Radio_Host", "series_id": "s1"},
        )
    assert resp.status_code == 503, resp.text
    assert "MINIMAX_API_KEY" in resp.json()["detail"]
