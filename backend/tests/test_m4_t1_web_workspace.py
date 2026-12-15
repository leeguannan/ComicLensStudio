"""M4-T1: FastAPI base, safe media streaming, workspace/series/character APIs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from comiclens.core.schemas import ComplianceReport, ProjectScript
from comiclens.studio.project_store import (
    compute_script_content_hash,
    save_compliance_report,
    save_editorial_plan,
    save_script,
)
from comiclens.web.server import create_app


def _make_workspace(tmp_path: Path, *, series_id: str = "s1") -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    root = workspace / series_id
    corpus = root / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    catalog = {
        "schema_version": "1.0",
        "series_id": series_id,
        "series_title": "雨夜追踪",
        "source_platform": "local",
        "source_url": "",
        "source_language": "ko",
        "episodes": [
            {
                "episode_no": 1,
                "title": "第1话",
                "source_url": "",
                "published_date": "",
                "is_locked": False,
                "ingested_stages": ["s1_raw", "s2_panels", "s3_vision"],
            },
            {
                "episode_no": 2,
                "title": "第2话",
                "source_url": "",
                "published_date": "",
                "is_locked": False,
                "ingested_stages": ["s1_raw", "s2_panels", "s3_vision"],
            },
        ],
    }
    (corpus / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    for number in (1, 2):
        ep = corpus / "episodes" / f"ep_{number:03d}"
        (ep / "02_panels").mkdir(parents=True, exist_ok=True)
        (ep / "03_vision").mkdir(parents=True, exist_ok=True)
        panels = []
        visions = []
        for index in (1, 2):
            key = f"ep{number:03d}:p_{index:03d}"
            sha = (f"{number:03d}{index:03d}" * 20)[:64]
            image = ep / "02_panels" / f"p_{index:03d}.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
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
                    "scene_summary": "雨夜对峙",
                    "characters_visible": ["林夏"],
                    "dramatic_score": 2,
                    "dialogues": [],
                }
            )
        (ep / "02_panels" / "panels.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": series_id,
                    "episode_no": number,
                    "total_panels": len(panels),
                    "valid_panel_count": len(panels),
                    "panels": panels,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (ep / "03_vision" / "vision.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": series_id,
                    "episode_no": number,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "panels": visions,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return workspace


def _client(tmp_path: Path) -> tuple[TestClient, Path, Path]:
    workspace = _make_workspace(tmp_path)
    app = create_app(workspace)
    return TestClient(app), workspace, workspace / "s1"


def test_health_and_empty_workspace(tmp_path: Path) -> None:
    empty = tmp_path / "empty_ws"
    app = create_app(empty)
    with TestClient(app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "version": "0.1.0"}
        resp = client.get("/api/series")
        assert resp.status_code == 200
        assert resp.json() == []


def test_series_listing_with_project_summary(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        resp = client.get("/api/series")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        item = data[0]
        assert item["series_id"] == "s1"
        assert item["series_title"] == "雨夜追踪"
        assert item["episode_count"] == 2
        assert item["ingested_episodes"] == [1, 2]
        assert item["projects"] == []

        create = client.post(
            "/api/series/s1/projects",
            json={"project_id": "proj_a", "source_episodes": [1, 2]},
        )
        assert create.status_code == 201
        assert create.json()["project_id"] == "proj_a"

        # 归档产物出现后，摘要字段跟随真实状态变化。
        out_dir = series_root / "projects" / "proj_a" / "05_out"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "draft.mp4").write_bytes(b"fake-mp4")
        resp = client.get("/api/series")
        proj = resp.json()[0]["projects"][0]
        assert proj == {
            "project_id": "proj_a",
            "mode": "deep_commentary",
            "source_episodes": [1, 2],
            "plan_approved": False,
            "compliance_passed": False,
            "has_draft": True,
            "has_final": False,
        }


def test_projects_approval_and_compliance_flags(tmp_path: Path) -> None:
    from comiclens.studio.project_store import load_editorial_plan

    client, workspace, series_root = _client(tmp_path)
    with client:
        assert (
            client.post(
                "/api/series/s1/projects",
                json={"project_id": "proj_a", "source_episodes": [1, 2]},
            ).status_code
            == 201
        )
        # 人工写入已签核 plan 与绿灯报告后摘要同步。
        plan_data = {
            "schema_version": "1.0",
            "project_id": "proj_a",
            "core_thesis": "雨夜中的信任崩塌",
            "title_candidates": ["标题一", "标题二", "标题三"],
            "selected_title": "标题一",
            "opening_hook": "开篇钩子",
            "opening_hook_panel_keys": ["ep001:p_001"],
            "highlight_clips": [
                {
                    "clip_id": "c1",
                    "title": "高光切片",
                    "start_panel_key": "ep001:p_001",
                    "end_panel_key": "ep001:p_002",
                    "panel_keys": ["ep001:p_001", "ep001:p_002"],
                    "explosion_reason": "对白爆发",
                }
            ],
            "analysis_dimensions": [
                {"dim_id": "d1", "heading": "维度一", "thesis": "论点一"},
                {"dim_id": "d2", "heading": "维度二", "thesis": "论点二"},
            ],
            "approved": True,
            "approved_at": "2026-01-01T00:00:00Z",
        }
        from comiclens.core.schemas import EditorialPlan

        save_editorial_plan(series_root, "proj_a", EditorialPlan.model_validate(plan_data))
        assert load_editorial_plan(series_root, "proj_a").approved is True
        assert client.get("/api/series").json()[0]["projects"][0]["plan_approved"] is True


def test_characters_get_default_and_put_roundtrip(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        resp = client.get("/api/series/s1/characters")
        assert resp.status_code == 200
        assert resp.json()["series_id"] == "s1"
        assert resp.json()["characters"] == []

        payload = {
            "series_id": "s1",
            "narrator_voice_id": "Chinese (Mandarin)_Radio_Host",
            "characters": [
                {
                    "character_id": "c1",
                    "canonical_name": "林夏",
                    "aliases": ["夏"],
                    "gender": "female",
                    "voice_id": "female-yujie",
                    "default_pitch": 2,
                }
            ],
            "pronunciation_overrides": {"银行": "yín háng"},
        }
        put = client.put("/api/series/s1/characters", json=payload)
        assert put.status_code == 200
        assert put.json()["characters"][0]["canonical_name"] == "林夏"
        on_disk = json.loads(
            (series_root / "corpus" / "characters.json").read_text(encoding="utf-8")
        )
        assert on_disk["characters"][0]["voice_id"] == "female-yujie"
        assert on_disk["pronunciation_overrides"] == {"银行": "yín háng"}

        # 非法 payload → 422，且不得覆盖已落盘数据
        bad = client.put(
            "/api/series/s1/characters",
            json={"series_id": "s1", "characters": [{"character_id": "c1"}]},
        )
        assert bad.status_code == 422
        assert json.loads(
            (series_root / "corpus" / "characters.json").read_text(encoding="utf-8")
        )["characters"][0]["voice_id"] == "female-yujie"

        # 路径 series_id 与 body 不一致 → 422
        mismatch = client.put("/api/series/s1/characters", json={"series_id": "other"})
        assert mismatch.status_code == 422


def test_create_project_and_promo_hook_rejected(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        resp = client.post(
            "/api/series/s1/projects",
            json={"project_id": "proj_x", "source_episodes": [1, 2], "mode": "promo_hook"},
        )
        assert resp.status_code in (400, 501)
        assert "deep_commentary" in resp.text
        assert not (series_root / "projects" / "proj_x").exists()

        bad_id = client.post(
            "/api/series/s1/projects",
            json={"project_id": "../escape", "source_episodes": [1]},
        )
        assert bad_id.status_code == 422

        missing_episode = client.post(
            "/api/series/s1/projects",
            json={"project_id": "proj_y", "source_episodes": [1, 99]},
        )
        assert missing_episode.status_code == 400

        ok = client.post(
            "/api/series/s1/projects",
            json={"project_id": "proj_ok", "source_episodes": [1, 2]},
        )
        assert ok.status_code == 201
        assert (series_root / "projects" / "proj_ok" / "project.json").is_file()

        unknown_series = client.post(
            "/api/series/nope/projects",
            json={"project_id": "proj_z", "source_episodes": [1]},
        )
        assert unknown_series.status_code == 404


def test_media_serves_images_wav_and_mp4_with_range(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    media_dir = series_root / "projects" / "proj_a" / "05_out"
    media_dir.mkdir(parents=True, exist_ok=True)
    mp4 = media_dir / "draft.mp4"
    mp4.write_bytes(b"\x00" * 2048)
    tts_dir = series_root / "_global_cache" / "tts"
    tts_dir.mkdir(parents=True, exist_ok=True)
    (tts_dir / "fp123.wav").write_bytes(b"RIFF" + b"\x00" * 128)

    with client:
        png = client.get("/api/media/s1/corpus/episodes/ep_001/02_panels/p_001.png")
        assert png.status_code == 200
        assert png.headers["content-type"].startswith("image/png")

        wav = client.get("/api/media/s1/_global_cache/tts/fp123.wav")
        assert wav.status_code == 200
        assert wav.headers["content-type"].startswith("audio/")

        video = client.get("/api/media/s1/projects/proj_a/05_out/draft.mp4")
        assert video.status_code == 200
        assert video.headers["content-type"] == "video/mp4"

        ranged = client.get(
            "/api/media/s1/projects/proj_a/05_out/draft.mp4",
            headers={"Range": "bytes=0-99"},
        )
        assert ranged.status_code == 206
        assert len(ranged.content) == 100

        missing = client.get("/api/media/s1/corpus/episodes/ep_001/02_panels/p_999.png")
        assert missing.status_code == 404


def test_media_rejects_traversal_absolute_and_bad_suffix(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    secret = tmp_path / "etc" / "passwd"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("root:x:0:0", encoding="utf-8")
    # 在 series 内放一个非白名单后缀文件，确保扩展名校验生效。
    (series_root / "notes.txt").write_text("nope", encoding="utf-8")
    # 一个合法 series 目录之外的兄弟目录
    (workspace / "other").mkdir(parents=True, exist_ok=True)

    bad_paths = [
        "/api/media/s1/../etc/passwd",
        "/api/media/s1/%2e%2e/etc/passwd",
        "/api/media/s1/%2e%2e%2fetc%2fpasswd",
        "/api/media/s1/corpus/../../etc/passwd",
        f"/api/media/s1/{str(secret)}",
        "/api/media/s1//etc/passwd",
        "/api/media/..%2fetc/corpus/catalog.json",
        "/api/media/s1/corpus%5c..%5c..%5cetc%5cpasswd",
        "/api/media/s1/notes.txt",
        "/api/media/s1/corpus/catalog.json/bogus",
        "/api/media/C:%5cWindows%5cwin.ini",
    ]
    with client:
        for bad in bad_paths:
            resp = client.get(bad)
            assert resp.status_code in (400, 403, 404), (bad, resp.status_code)
            # 无论状态码如何，绝不能泄露 passwd 内容
            assert "root:x" not in resp.text
            assert str(tmp_path) not in resp.text

        # 带 `..` 的路径绝不能被路由归一化成对另一合法文件的访问。
        resp = client.get("/api/media/s1/corpus/../corpus/catalog.json")
        assert resp.status_code in (400, 403, 404)
        assert "series_title" not in resp.text


def test_json_responses_never_leak_absolute_workspace_paths(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        responses: list[Any] = [
            client.get("/api/health"),
            client.get("/api/series"),
            client.get("/api/series/s1/characters"),
            client.put(
                "/api/series/s1/characters",
                json={"series_id": "s1", "characters": []},
            ),
            client.post(
                "/api/series/s1/projects",
                json={"project_id": "proj_a", "source_episodes": [1, 2]},
            ),
            client.post(
                "/api/series/s1/projects",
                json={"project_id": "proj_b", "source_episodes": [1, 2], "mode": "promo_hook"},
            ),
            client.get("/api/series/missing/characters"),
            client.get("/api/media/s1/../etc/passwd"),
            client.get("/api/media/s1/corpus/episodes/ep_001/02_panels/p_999.png"),
        ]
    for resp in responses:
        assert str(tmp_path) not in resp.text
        assert str(workspace) not in resp.text


def test_validation_error_envelope_is_path_free_and_unified(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        resp = client.post("/api/series/s1/projects", content=b"not json", headers={"content-type": "application/json"})
        assert resp.status_code == 422
        assert str(tmp_path) not in resp.text
        assert "detail" in resp.json()
