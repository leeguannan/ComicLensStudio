"""M4-T3: Gate #3 compliance + async render jobs + SSE + `comiclens serve`."""

from __future__ import annotations

import io
import json
import math
import wave
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from comiclens import cli
from comiclens.core.schemas import ProjectScript
from comiclens.providers.tts_base import TTSResult, WordTiming
from comiclens.studio.project_store import (
    compute_script_content_hash,
    init_project,
    load_compliance_report,
    load_script,
    project_root_for,
    save_script,
)
from comiclens.web.server import create_app


# ---------------------------------------------------------------------------
# 夹具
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


def _make_corpus(series_root: Path, *, episodes: int = 2, panels: int = 10) -> None:
    corpus = series_root / "corpus"
    (corpus / "episodes").mkdir(parents=True, exist_ok=True)
    (corpus / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "demo",
                "series_title": "渲染任务测试",
                "source_platform": "local",
                "source_url": "",
                "source_language": "zh",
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
        panel_payload, vision_payload = [], []
        for index in range(1, panels + 1):
            key = f"ep{number:03d}:p_{index:03d}"
            Image.new("RGB", (400, 600), ((number * 60) % 255, (index * 25) % 255, 90)).save(
                episode_dir / "02_panels" / f"p_{index:03d}.png"
            )
            sha = (f"{number:03d}{index:03d}" * 20)[:64]
            panel_payload.append(
                {
                    "panel_key": key,
                    "episode_no": number,
                    "panel_index": index,
                    "image_relpath": f"corpus/episodes/ep_{number:03d}/02_panels/p_{index:03d}.png",
                    "width": 400,
                    "height": 600,
                    "content_sha256": sha,
                    "is_blank": False,
                    "is_ultra_thin": False,
                    "is_blacklisted": False,
                }
            )
            vision_payload.append(
                {
                    "panel_key": key,
                    "content_sha256": sha,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "scene_summary": f"第{number}话第{index}格：雨夜对峙。",
                    "characters_visible": ["林夏"],
                    "dramatic_score": 2,
                    "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
                    "dialogues": [],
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
                    "panels": panel_payload,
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
                    "panels": vision_payload,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


def _green_payload(project_id: str = "p_e2e") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "project_id": project_id,
        "mode": "deep_commentary",
        "selected_title": "雨夜追踪：深度漫评",
        "beats": [
            {
                "beat_id": "b1", "section_id": "s1", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "narrator",
                "narration_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制。",
                "tts_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制。",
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
                "narration_text": "对比上一话，节奏明显收紧了，这是作者刻意为之。",
                "tts_text": "对比上一话，节奏明显收紧了，这是作者刻意为之。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep001:p_004"],
                           "card_headline": "红圈批注", "card_subtext": "注意她握刀的手",
                           "annotation_bbox": [0.2, 0.3, 0.8, 0.7]},
                "estimated_duration_ms": 3000,
            },
        ],
    }


def _red_payload(project_id: str = "p_e2e") -> dict[str, Any]:
    payload = _green_payload(project_id)
    payload["beats"][0]["narration_text"] = "这一格构图很紧张，镜头语言克制而有力。"
    payload["beats"][0]["tts_text"] = "这一格构图很紧张，镜头语言克制而有力。"
    payload["beats"][2]["narration_text"] = "这里直接放原画，不做批注。"
    payload["beats"][2]["tts_text"] = "这里直接放原画，不做批注。"
    payload["beats"][2]["visual"] = {"kind": "raw_panel", "panel_keys": ["ep002:p_002"],
                                     "card_headline": "", "card_subtext": ""}
    return payload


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


def _seed_workspace(
    tmp_path: Path,
    *,
    red: bool = False,
    project_id: str = "p_e2e",
    audit: bool = False,
) -> Path:
    workspace = tmp_path / "ws"
    series_root = workspace / "demo"
    _make_corpus(series_root)
    init_project(series_root, series_id="demo", project_id=project_id, source_episodes=[1, 2])
    payload = _red_payload(project_id) if red else _green_payload(project_id)
    script = ProjectScript.model_validate({**payload, "script_content_hash": ""})
    script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
    save_script(series_root, project_id, script)
    if audit:
        args = ["audit", "--series", "demo", "--project", project_id, "--workspace", str(workspace)]
        code = cli.main(args)
        assert code == (1 if red else 0)
    return workspace


def _client(workspace: Path, tts: Any = None) -> TestClient:
    return TestClient(create_app(workspace, tts_client=tts))


def _wait_job(client: TestClient, job_id: str, *, tries: int = 240) -> dict[str, Any]:
    import time

    last: dict[str, Any] = {}
    for _ in range(tries):
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last["status"] in {"succeeded", "failed"}:
            return last
        time.sleep(0.1)
    raise AssertionError(f"任务未在预期时间内完成：{last}")


# ---------------------------------------------------------------------------
# 1. 红灯 final 阻断 / draft 入队并跑完
# ---------------------------------------------------------------------------


def test_red_script_final_blocked_draft_runs_to_success(tmp_path: Path) -> None:
    workspace = _seed_workspace(tmp_path, red=True, audit=True)
    fake = FakeMiniMaxTTS()
    with _client(workspace, tts=fake) as client:
        blocked = client.post("/api/projects/demo/p_e2e/render", json={"mode": "final"})
        assert blocked.status_code == 409, blocked.text
        body = blocked.json()
        assert body["failed_metrics"]
        assert body["failed_metric_ids"]
        assert any(m["metric_id"] == "visual_card_duration_ratio" for m in body["failed_metrics"])
        for metric in body["failed_metrics"]:
            assert metric["passed"] is False
        assert "阻断" in body["detail"] or "合规" in body["detail"]
        assert str(tmp_path) not in blocked.text
        assert fake.calls == []  # 未入队、未触发 TTS
        # 未产生任何 job
        assert client.get("/api/jobs/job_missing").status_code == 404

        accepted = client.post("/api/projects/demo/p_e2e/render", json={"mode": "draft"})
        assert accepted.status_code == 202, accepted.text
        job = accepted.json()
        assert job["status"] in {"queued", "running"}
        assert job["mode"] == "draft"
        assert job["job_id"].startswith("job_")
        assert str(tmp_path) not in accepted.text

        done = _wait_job(client, job["job_id"])
        assert done["status"] == "succeeded", done
        assert done["stage"] == "done"
        assert done["progress"] == 100
        assert done["error"] == ""
        assert done["output_relpath"] == "05_out/draft.mp4"
        assert done["output_url"] == "/api/media/demo/projects/p_e2e/05_out/draft.mp4"
        assert done["duration_ms"] > 0
        assert done["timeline_duration_ms"] > 0
        assert 0.0 <= done["tts_cache_hit_rate"] <= 1.0
        assert 0.0 <= done["segment_cache_hit_rate"] <= 1.0
        assert done["tts_cache_hits"] == 0 and done["tts_cache_misses"] == 3
        assert len(fake.calls) == 3
        assert str(tmp_path) not in json.dumps(done, ensure_ascii=False)

        # outputs 反映草稿就绪
        outputs = client.get("/api/projects/demo/p_e2e/outputs").json()
        assert outputs["draft"]["ready"] is True
        assert outputs["draft"]["size_bytes"] > 0
        assert outputs["draft"]["updated_at"]
        assert outputs["draft"]["url"].startswith("/api/media/demo/projects/p_e2e/05_out/")
        assert outputs["final"]["ready"] is False
        assert outputs["final"]["url"] is None
        assert outputs["final"]["size_bytes"] == 0

        # 相对媒体 URL 可真实下载 MP4
        media = client.get(outputs["draft"]["url"])
        assert media.status_code == 200
        assert media.headers["content-type"] == "video/mp4"
        assert len(media.content) > 1024
        assert b"ftyp" in media.content[:64]


# ---------------------------------------------------------------------------
# 2. 人工放行：<6 字 422；合法理由放行后 final 202 并到达 succeeded
# ---------------------------------------------------------------------------


def test_override_validation_and_final_render_after_override(tmp_path: Path) -> None:
    workspace = _seed_workspace(tmp_path, red=True, audit=True)
    series_root = workspace / "demo"
    fake = FakeMiniMaxTTS()
    with _client(workspace, tts=fake) as client:
        # 合规状态接口
        status = client.get("/api/projects/demo/p_e2e/compliance")
        assert status.status_code == 200
        data = status.json()
        assert data["stale"] is False
        assert data["all_passed"] is False
        assert data["manual_override"] is False
        assert len(data["compliance_report"]["metrics"]) == 5
        assert len(data["failed_metrics"]) >= 1
        assert data["script_content_hash"] == data["compliance_report"]["script_content_hash"]
        assert str(tmp_path) not in status.text

        # 理由过短 → 422，且不得落盘放行
        for bad in ("", "太短", "五个字理由", "   短   "):
            resp = client.post(
                "/api/projects/demo/p_e2e/compliance/override",
                json={"override_reason": bad},
            )
            assert resp.status_code == 422, (bad, resp.text)
        assert load_compliance_report(series_root, "p_e2e").manual_override is False
        # 仍为红灯 → final 继续 409
        assert client.post("/api/projects/demo/p_e2e/render", json={"mode": "final"}).status_code == 409

        # 合法理由 → 放行并落盘
        reason = "人工核实红灯镜头仅作剧情铺垫"
        ok = client.post(
            "/api/projects/demo/p_e2e/compliance/override",
            json={"override_reason": f"  {reason}  "},
        )
        assert ok.status_code == 200, ok.text
        overridden = ok.json()
        assert overridden["manual_override"] is True
        assert overridden["override_reason"] == reason
        assert overridden["all_passed"] is False  # 指标仍是红灯，仅人工放行
        assert overridden["stale"] is False
        disk = load_compliance_report(series_root, "p_e2e")
        assert disk.manual_override is True and disk.override_reason == reason

        accepted = client.post("/api/projects/demo/p_e2e/render", json={"mode": "final"})
        assert accepted.status_code == 202, accepted.text
        job = accepted.json()
        assert job["mode"] == "final"
        assert job["status"] in {"queued", "running"}

        done = _wait_job(client, job["job_id"])
        assert done["status"] == "succeeded", done
        assert done["output_relpath"] == "05_out/final.mp4"
        assert done["output_url"].startswith("/api/media/demo/projects/p_e2e/05_out/final.mp4")
        assert done["duration_ms"] > 0
        assert done["segment_cache_hit_rate"] >= 0.0

        outputs = client.get("/api/projects/demo/p_e2e/outputs").json()
        assert outputs["final"]["ready"] is True
        assert outputs["final"]["url"] == done["output_url"]
        assert outputs["final"]["size_bytes"] > 1024
        final_resp = client.get(outputs["final"]["url"])
        assert final_resp.status_code == 200
        assert final_resp.headers["content-type"] == "video/mp4"
        assert len(final_resp.content) == outputs["final"]["size_bytes"]
        assert str(tmp_path) not in json.dumps(outputs, ensure_ascii=False)

        # 无绝对路径落盘（project 内 JSON）
        for path in (series_root / "projects").rglob("*.json"):
            text = path.read_text(encoding="utf-8")
            assert str(tmp_path) not in text, path


# ---------------------------------------------------------------------------
# 3. SSE：text/event-stream 且含阶段推进事件直至终态关闭
# ---------------------------------------------------------------------------


def test_job_events_sse_streams_stage_progress_until_done(tmp_path: Path) -> None:
    workspace = _seed_workspace(tmp_path, red=True)
    fake = FakeMiniMaxTTS()
    with _client(workspace, tts=fake) as client:
        accepted = client.post("/api/projects/demo/p_e2e/render", json={"mode": "draft"})
        assert accepted.status_code == 202
        job_id = accepted.json()["job_id"]

        frames: list[tuple[str, dict[str, Any]]] = []
        with client.stream("GET", f"/api/jobs/{job_id}/events") as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers.get("cache-control") == "no-cache"
            current_event = ""
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    current_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    payload = json.loads(line.split(":", 1)[1].strip())
                    frames.append((current_event or payload.get("type", ""), payload))

        assert frames, "SSE 应至少推送一条事件"
        stages = [payload["stage"] for _, payload in frames]
        for expected in ("visual_cards", "tts", "timeline", "render", "done"):
            assert expected in stages, f"缺少阶段事件 {expected}: {stages}"
        # 阶段顺序单调
        order = {"visual_cards": 0, "tts": 1, "timeline": 2, "render": 3, "done": 4}
        values = [order[stage] for stage in stages]
        assert values == sorted(values)

        progress_values = [payload["progress"] for _, payload in frames]
        assert progress_values == sorted(progress_values)
        assert progress_values[0] >= 0 and progress_values[-1] == 100

        last_type, last_payload = frames[-1]
        assert last_payload["status"] == "succeeded"
        assert last_payload["stage"] == "done"
        assert last_type == "done"
        assert str(tmp_path) not in json.dumps([payload for _, payload in frames], ensure_ascii=False)

        # 终态后重新订阅也会立刻收到历史事件并关闭
        with client.stream("GET", f"/api/jobs/{job_id}/events") as resp2:
            text = "".join(resp2.iter_text())
        assert "event:" in text and '"status":"succeeded"' in text


# ---------------------------------------------------------------------------
# 4. 并发保护：同项目 409、不同项目并行
# ---------------------------------------------------------------------------


def test_same_project_conflict_and_different_projects_parallel(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    series_root = workspace / "demo"
    _make_corpus(series_root)
    for pid in ("p_a", "p_b"):
        init_project(series_root, series_id="demo", project_id=pid, source_episodes=[1, 2])
        payload = _green_payload(pid)
        script = ProjectScript.model_validate({**payload, "script_content_hash": ""})
        script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
        save_script(series_root, pid, script)

    with _client(workspace, tts=FakeMiniMaxTTS()) as client:
        first = client.post("/api/projects/demo/p_a/render", json={"mode": "draft"})
        assert first.status_code == 202
        job_a = first.json()["job_id"]

        second = client.post("/api/projects/demo/p_a/render", json={"mode": "draft"})
        assert second.status_code == 409, second.text
        assert second.json()["job_id"] == job_a
        assert "进行中" in second.json()["detail"]

        other = client.post("/api/projects/demo/p_b/render", json={"mode": "draft"})
        assert other.status_code == 202, other.text
        job_b = other.json()["job_id"]
        assert job_b != job_a

        # 两个不同项目都能成功跑完
        assert _wait_job(client, job_a)["status"] == "succeeded"
        assert _wait_job(client, job_b)["status"] == "succeeded"

        # 完成后再次提交同项目允许
        again = client.post("/api/projects/demo/p_a/render", json={"mode": "draft"})
        assert again.status_code == 202
        assert _wait_job(client, again.json()["job_id"])["status"] == "succeeded"


# ---------------------------------------------------------------------------
# 5. 合规实时重评 / 错误路径
# ---------------------------------------------------------------------------


def test_compliance_re_evaluates_when_stored_report_is_stale(tmp_path: Path) -> None:
    workspace = _seed_workspace(tmp_path, red=True, audit=True)
    series_root = workspace / "demo"
    with _client(workspace, tts=FakeMiniMaxTTS()) as client:
        first = client.get("/api/projects/demo/p_e2e/compliance").json()
        assert first["stale"] is False

        # 篡改剧本内容但不刷新报告 → 下次查询自动重评，stale=True 且 hash 对齐
        script = load_script(series_root, "p_e2e")
        updated = script.model_copy(
            update={
                "beats": [
                    script.beats[0].model_copy(
                        update={
                            "narration_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制且高级。",
                            "tts_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制且高级。",
                        }
                    ),
                    *script.beats[1:],
                ]
            }
        )
        updated = updated.model_copy(update={"script_content_hash": compute_script_content_hash(updated)})
        save_script(series_root, "p_e2e", updated)

        resp = client.get("/api/projects/demo/p_e2e/compliance")
        assert resp.status_code == 200
        data = resp.json()
        assert data["stale"] is True
        assert data["script_content_hash"] == compute_script_content_hash(updated)
        assert data["compliance_report"]["script_content_hash"] == data["script_content_hash"]
        assert data["compliance_report"]["evaluated_at"]
        # 报告已被重写为与实时剧本一致
        assert load_compliance_report(series_root, "p_e2e").script_content_hash == data["script_content_hash"]
        assert load_compliance_report(series_root, "p_e2e").evaluated_at == data["compliance_report"]["evaluated_at"]

        # 再查一次：报告已是最新，stale=False
        again = client.get("/api/projects/demo/p_e2e/compliance").json()
        assert again["stale"] is False

        # 无 script / 无 project / 无 job 的错误路径
        assert client.get("/api/projects/demo/nope/compliance").status_code == 404
        assert client.get("/api/jobs/not-a-valid-id??").status_code in (400, 404)
        assert client.get("/api/jobs/job_missing/events").status_code == 404
        assert client.post(
            "/api/projects/demo/p_e2e/render", json={"mode": "cinematic"}
        ).status_code == 422


def test_render_routes_without_script_and_without_audit_report(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    series_root = workspace / "demo"
    _make_corpus(series_root)
    init_project(series_root, series_id="demo", project_id="p_empty", source_episodes=[1, 2])
    with _client(workspace) as client:
        assert client.get("/api/projects/demo/p_empty/compliance").status_code == 404
        assert client.post("/api/projects/demo/p_empty/render", json={"mode": "draft"}).status_code == 404
        assert client.get("/api/projects/demo/p_empty/outputs").status_code == 200

    # 有 script 但没有落盘报告：GET compliance 自动评估并落盘（stale=True）
    workspace2 = _seed_workspace(tmp_path / "noaudit", red=True, audit=False)
    with _client(workspace2) as client:
        data = client.get("/api/projects/demo/p_e2e/compliance")
        assert data.status_code == 200
        assert data.json()["stale"] is True
        # 红灯无放行 → final 409
        assert client.post("/api/projects/demo/p_e2e/render", json={"mode": "final"}).status_code == 409


# ---------------------------------------------------------------------------
# 6. CLI: `comiclens serve` 参数解析与启动
# ---------------------------------------------------------------------------


def test_build_parser_parses_serve_options() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["serve", "--port", "8123"])
    assert args.command == "serve"
    assert args.port == 8123
    assert args.host == "127.0.0.1"
    args2 = parser.parse_args(["serve", "--host", "0.0.0.0", "--port", "9000", "--workspace", "/tmp/ws"])
    assert args2.host == "0.0.0.0" and args2.port == 9000 and args2.workspace == "/tmp/ws"
    assert cli.PLACEHOLDER_COMMANDS == ()


def test_serve_command_starts_uvicorn_with_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    captured: dict[str, Any] = {}

    def _fake_run(app: Any, *, host: str, port: int, **kwargs: Any) -> None:
        captured["app"] = app
        captured["host"] = host
        captured["port"] = port

    monkeypatch.setattr(uvicorn, "run", _fake_run)
    workspace = tmp_path / "ws"
    code = cli.main(["serve", "--host", "127.0.0.1", "--port", "8123", "--workspace", str(workspace)])
    assert code == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8123
    app = captured["app"]
    # 返回的 app 可直接替换为 TestClient 冒烟验证健康检查
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
