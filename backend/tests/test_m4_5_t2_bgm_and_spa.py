"""M4.5-T2: 双声场 BGM 浏览器管理 API 与单命令前后端托管。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from comiclens.web.server import create_app

_WAV_BYTES = b"RIFF" + b"\x00" * 60 + b"WAVEfmt "
_MP3_BYTES = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 120


def _make_series(workspace: Path, series_id: str = "s1") -> Path:
    """创建一个仅含 catalog.json 的最小系列目录（供 BGM 接口使用）。"""
    corpus = workspace / series_id / "corpus"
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
            }
        ],
    }
    (corpus / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False), encoding="utf-8"
    )
    return workspace / series_id


def _client(tmp_path: Path) -> tuple[TestClient, Path, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    series_root = _make_series(workspace)
    app = create_app(workspace)
    return TestClient(app), workspace, series_root


def _make_frontend(tmp_path: Path) -> Path:
    """构造一个最小前端构建产物（index.html + assets/app.js）。"""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head><title>ComicLens</title></head>"
        '<body><div id="root"></div><script src="/assets/app.js"></script></body></html>',
        encoding="utf-8",
    )
    (dist / "assets" / "app.js").write_text("console.log('comiclens');", encoding="utf-8")
    return dist


def test_upload_wav_and_mp3_then_list_and_play(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        empty = client.get("/api/series/s1/bgm")
        assert empty.status_code == 200
        assert empty.json() == {"series_id": "s1", "items": []}

        wav = client.post(
            "/api/series/s1/bgm/upload",
            files={"file": ("calm.wav", _WAV_BYTES, "audio/wav")},
        )
        assert wav.status_code == 200
        item = wav.json()
        assert item["filename"] == "calm.wav"
        assert item["relpath"] == "_global_cache/bgm/calm.wav"
        assert item["size_bytes"] == len(_WAV_BYTES)
        assert item["audio_url"] == "/api/media/s1/_global_cache/bgm/calm.wav"

        mp3 = client.post(
            "/api/series/s1/bgm/upload",
            files={"file": ("tense.mp3", _MP3_BYTES, "audio/mpeg")},
        )
        assert mp3.status_code == 200
        assert mp3.json()["filename"] == "tense.mp3"
        assert mp3.json()["relpath"] == "_global_cache/bgm/tense.mp3"

        listing = client.get("/api/series/s1/bgm")
        assert listing.status_code == 200
        items = listing.json()["items"]
        assert [entry["filename"] for entry in items] == ["calm.wav", "tense.mp3"]
        assert items[1]["audio_url"] == "/api/media/s1/_global_cache/bgm/tense.mp3"

        # 落盘位置严格在 series_root/_global_cache/bgm/ 下
        assert (series_root / "_global_cache" / "bgm" / "calm.wav").read_bytes() == _WAV_BYTES
        assert (series_root / "_global_cache" / "bgm" / "tense.mp3").read_bytes() == _MP3_BYTES

        # 媒体端点可正常下载播放
        audio = client.get(item["audio_url"])
        assert audio.status_code == 200
        assert audio.headers["content-type"].startswith("audio/wav")
        assert audio.content == _WAV_BYTES

        mp3_audio = client.get("/api/media/s1/_global_cache/bgm/tense.mp3")
        assert mp3_audio.status_code == 200
        assert mp3_audio.headers["content-type"] == "audio/mpeg"


def test_upload_supports_m4a_and_ogg(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        for filename, payload, media_type in (
            ("calm.m4a", b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 32, "audio/mp4"),
            ("calm.ogg", b"OggS" + b"\x00" * 48, "audio/ogg"),
        ):
            resp = client.post(
                "/api/series/s1/bgm/upload",
                files={"file": (filename, payload, media_type)},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["filename"] == filename
            played = client.get(resp.json()["audio_url"])
            assert played.status_code == 200
            assert played.content == payload


def test_upload_rejects_bad_extension_and_traversal_filename(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    outside = tmp_path / "evil.mp3"
    with client:
        for filename, payload in (
            ("malware.exe", b"MZ\x90\x00"),
            ("script.py", b"print('pwn')"),
            ("../../evil.mp3", _MP3_BYTES),
            ("../evil.wav", _WAV_BYTES),
            ("/abs/evil.mp3", _MP3_BYTES),
            ("..\\..\\evil.mp3", _MP3_BYTES),
        ):
            resp = client.post(
                "/api/series/s1/bgm/upload",
                files={"file": (filename, payload, "application/octet-stream")},
            )
            assert resp.status_code in (400, 422), (filename, resp.status_code)
            assert "detail" in resp.json()

        # 拒绝后 BGM 目录为空，且工作区内没有任何越界写入
        listing = client.get("/api/series/s1/bgm")
        assert listing.json()["items"] == []
        bgm_dir = series_root / "_global_cache" / "bgm"
        assert not bgm_dir.exists() or list(bgm_dir.iterdir()) == []
        assert not outside.exists()
        assert list(workspace.rglob("evil.*")) == []


def test_upload_sanitizes_unsafe_filename_characters(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        resp = client.post(
            "/api/series/s1/bgm/upload",
            files={"file": ("calm night (final).wav", _WAV_BYTES, "audio/wav")},
        )
        assert resp.status_code == 200
        filename = resp.json()["filename"]
        assert filename == "calm_night__final.wav"
        assert "/" not in filename and ".." not in filename
        assert (series_root / "_global_cache" / "bgm" / filename).is_file()


def test_bgm_endpoints_require_existing_series(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        missing = client.get("/api/series/nope/bgm")
        assert missing.status_code == 404
        assert "detail" in missing.json()

        upload = client.post(
            "/api/series/nope/bgm/upload",
            files={"file": ("calm.wav", _WAV_BYTES, "audio/wav")},
        )
        assert upload.status_code == 404


def test_bgm_responses_never_leak_absolute_paths(tmp_path: Path) -> None:
    client, workspace, series_root = _client(tmp_path)
    with client:
        responses: list[Any] = [
            client.get("/api/series/s1/bgm"),
            client.post(
                "/api/series/s1/bgm/upload",
                files={"file": ("calm.wav", _WAV_BYTES, "audio/wav")},
            ),
            client.post(
                "/api/series/s1/bgm/upload",
                files={"file": ("bad.exe", b"MZ", "application/octet-stream")},
            ),
        ]
    for resp in responses:
        assert str(tmp_path) not in resp.text
        assert str(workspace) not in resp.text


def test_spa_fallback_serves_index_and_keeps_api_json(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    _make_series(workspace)
    dist = _make_frontend(tmp_path)
    app = create_app(workspace, frontend_dist=dist)
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "<div id=\"root\">" in root.text

        spa = client.get("/any-spa-route")
        assert spa.status_code == 200
        assert "<div id=\"root\">" in spa.text

        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "comiclens" in asset.text

        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "version": "0.1.0"}

        missing_api = client.get("/api/not-found")
        assert missing_api.status_code == 404
        assert missing_api.headers["content-type"].startswith("application/json")
        assert "detail" in missing_api.json()

        docs = client.get("/api/docs")
        assert docs.status_code == 200
        assert "text/html" in docs.headers["content-type"]


def test_frontend_dist_absent_keeps_api_only_behaviour(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    _make_series(workspace)
    app = create_app(workspace, frontend_dist=tmp_path / "not-built")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/").status_code == 404
        assert client.get("/any-spa-route").status_code == 404


def test_frontend_dist_resolution_prefers_argument_then_env(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    _make_series(workspace)
    env_dist = _make_frontend(tmp_path / "env")
    arg_dist = _make_frontend(tmp_path / "arg")
    (arg_dist / "index.html").write_text(
        "<!doctype html><html><body>ARG</body></html>", encoding="utf-8"
    )
    monkeypatch.setenv("CLS_FRONTEND_DIST", str(env_dist))

    with TestClient(create_app(workspace, frontend_dist=arg_dist)) as client:
        assert "ARG" in client.get("/").text

    with TestClient(create_app(workspace)) as client:
        assert "ComicLens" in client.get("/").text
