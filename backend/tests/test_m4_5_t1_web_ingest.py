"""M4.5-T1: Web 语料入库（目录预览 / 远程入库 / 本地上传 / SSE 进度 / 安全红线）。

覆盖工单要求：

* 目录预览与远程多话入库（mock http_client + mock llm_client）；
* 浏览器上传 ZIP 多话包与单话多图两种模式，产出 panels.json / vision.json /
  catalog.json 且全仓零绝对路径；
* 重跑同一话次必须复用 ``_global_cache/vision/`` 单格缓存（VLM 调用数为 0）；
* Zip Slip / 路径穿越 / 非图片伪装字节必须被拒绝，且工作区之外零写入；
* 同一系列并发入库返回 409，SSE 事件流覆盖 s1_crawl → s2_segment → s3_vision → done。
"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import respx
from PIL import Image, ImageDraw
from starlette.testclient import TestClient

from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.web.ingest_runner import IngestBusyError, IngestJobRunner
from comiclens.web.server import create_app

# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
LIST_URL = "https://www.webtoons.com/en/romance/my-series/list?title_no=4321"
VIEWER_URL_1 = (
    "https://www.webtoons.com/en/romance/my-series/episode-1/viewer"
    "?title_no=4321&episode_no=1"
)
VIEWER_URL_2 = (
    "https://www.webtoons.com/en/romance/my-series/episode-2/viewer"
    "?title_no=4321&episode_no=2"
)
IMAGE_URL_1 = "https://image-comic.pcdn.co/wp-content/uploads/2024/01/001.png"
IMAGE_URL_2 = "https://image-comic.pcdn.co/wp-content/uploads/2024/01/002.png"

LIST_PAGE = """
<html><head><title>My Series | WEBTOON</title></head><body>
<h1 class="subj">My Series</h1>
<ul>
 <li><a href="/en/romance/my-series/episode-1/viewer?title_no=4321&episode_no=1">
   <p class="subj">Episode 1</p></a><span class="date">2024-01-01</span></li>
 <li><a href="/en/romance/my-series/episode-2/viewer?title_no=4321&episode_no=2">
   <p class="subj">Episode 2</p></a><span class="date">2024-01-02</span></li>
</ul>
</body></html>
"""


class FakeVisionLLM:
    """记录每次真实 VLM 调用的假视觉模型。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], *, model: str, **kwargs: Any) -> LLMResponse:
        self.calls.append({"model": model, "kwargs": kwargs})
        parts = messages[0].content
        parts = parts if isinstance(parts, list) else []
        labels: list[str] = []
        for part in parts:
            if part.type == "text" and part.text.startswith("【待抽取面板"):
                labels.append(part.text.split("：", 1)[1].rstrip("】"))
        if not labels:
            labels = ["ep001:p_001"]
        panels = [self._payload(key) for key in labels]
        return LLMResponse(
            content=json.dumps({"panels": panels}, ensure_ascii=False),
            model=model,
        )

    @staticmethod
    def _payload(key: str) -> dict[str, Any]:
        return {
            "panel_key": key,
            "scene_summary": "雨夜街道，男子抬手挡住去路。",
            "characters_visible": ["短发黑衣男子"],
            "dramatic_score": 4,
            "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
            "dialogues": [
                {
                    "speaker": "短发黑衣男子",
                    "kind": "dialogue",
                    "original_text": "지나갈 수 없어.",
                    "translated_text": "你过不去。",
                    "emotion": "tense",
                    "bbox_norm": None,
                }
            ],
        }


def _page_bytes(seed: int = 0, *, width: int = 450, height: int = 600) -> bytes:
    """合成一张可被切图引擎识别为「一格」的漫画页。"""
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((60 + seed * 7, 90, 210 + seed * 7, 240), fill=(15, 15, 15))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _viewer_html(*urls: str) -> str:
    tags = "".join(f'<img data-url="{url}" src="data:image/gif;base64,AAAA"/>' for url in urls)
    return f'<div id="_imageList">{tags}</div>'


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _wait_for_job(client: TestClient, job_id: str, *, timeout_s: float = 60.0) -> dict[str, Any]:
    import time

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


def _absolute_path_leaks(payload: Any, workspace: Path) -> list[str]:
    """递归找出任何本机绝对路径字样。"""
    text = json.dumps(payload, ensure_ascii=False, default=str)
    leaks: list[str] = []
    for needle in (str(workspace), str(workspace.resolve()), str(Path.home()), "/Users/", "/home/"):
        if needle and needle in text:
            leaks.append(needle)
    return leaks


# ---------------------------------------------------------------------------
# 目录预览
# ---------------------------------------------------------------------------
@respx.mock
def test_catalog_preview_lists_episodes(tmp_path: Path) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=LIST_PAGE))
    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/catalog/preview", json={"source_url": LIST_URL}
        )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["suggested_series_id"] == "wt_4321"
    assert data["series_title"] == "My Series"
    assert data["episode_count"] == 2
    assert [item["episode_no"] for item in data["episodes"]] == [1, 2]
    assert all(item["already_ingested"] is False for item in data["episodes"])


def test_catalog_preview_rejects_non_http_url(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/catalog/preview", json={"source_url": "file:///etc/passwd"}
        )
    assert response.status_code == 400
    assert "http" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 远程入库
# ---------------------------------------------------------------------------
@respx.mock
def test_remote_ingest_runs_full_pipeline_and_streams_sse(tmp_path: Path) -> None:
    png = _page_bytes()
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=LIST_PAGE))
    respx.get(VIEWER_URL_1).mock(
        return_value=httpx.Response(200, text=_viewer_html(IMAGE_URL_1, IMAGE_URL_2))
    )
    respx.get(IMAGE_URL_1).mock(return_value=httpx.Response(200, content=png))
    respx.get(IMAGE_URL_2).mock(return_value=httpx.Response(200, content=_page_bytes(3)))

    llm = FakeVisionLLM()
    workspace = tmp_path / "ws"
    app = create_app(workspace, llm_client=llm)
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/remote",
            json={
                "series_id": "wt_4321",
                "series_title": "My Series",
                "source_url": LIST_URL,
                "episodes": "1",
            },
        )
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        snapshot = _wait_for_job(client, job_id)
        assert snapshot["status"] == "succeeded", snapshot
        assert snapshot["succeeded_episodes"] == [1]
        assert snapshot["total_panels"] >= 1

        events = client.get(f"/api/ingest-jobs/{job_id}/events")
        assert events.status_code == 200
        body = events.text
        assert "event: s1_crawl" in body
        assert "event: s2_segment" in body
        assert "event: s3_vision" in body
        assert "event: done" in body
        assert _absolute_path_leaks(body, workspace) == []

    series_root = workspace / "wt_4321"
    catalog = json.loads((series_root / "corpus" / "catalog.json").read_text("utf-8"))
    assert catalog["series_id"] == "wt_4321"
    assert catalog["episodes"][0]["episode_no"] == 1
    assert "s3_vision" in catalog["episodes"][0]["ingested_stages"]
    panels = series_root / "corpus" / "episodes" / "ep_001" / "02_panels" / "panels.json"
    vision = series_root / "corpus" / "episodes" / "ep_001" / "03_vision" / "vision.json"
    assert panels.is_file()
    assert vision.is_file()
    assert _absolute_path_leaks(catalog, workspace) == []
    assert str(workspace) not in panels.read_text("utf-8")
    assert str(workspace) not in vision.read_text("utf-8")


@respx.mock
def test_remote_ingest_rejects_unknown_episode(tmp_path: Path) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=LIST_PAGE))
    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/remote",
            json={
                "series_id": "wt_4321",
                "source_url": LIST_URL,
                "episodes": "9",
            },
        )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# 本地上传
# ---------------------------------------------------------------------------
def _upload_zip(client: TestClient, series_id: str, entries: dict[str, bytes]) -> httpx.Response:
    return client.post(
        "/api/corpus/ingest/upload",
        data={"series_id": series_id, "series_title": "上传测试", "upload_mode": "zip"},
        files={"files": ("comic.zip", _zip_bytes(entries), "application/zip")},
    )


def test_upload_zip_two_episodes_produces_artifacts(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    llm = FakeVisionLLM()
    app = create_app(workspace, llm_client=llm)
    entries = {
        "ep_001/001.png": _page_bytes(0),
        "ep_001/002.png": _page_bytes(2),
        "ep_002/001.png": _page_bytes(5),
        "__MACOSX/._001.png": b"junk",
    }
    with TestClient(app) as client:
        response = _upload_zip(client, "up_series", entries)
        assert response.status_code == 202, response.text
        assert response.json()["episodes"] == [1, 2]
        job_id = response.json()["job_id"]
        snapshot = _wait_for_job(client, job_id)
        assert snapshot["status"] == "succeeded", snapshot
        assert snapshot["succeeded_episodes"] == [1, 2]
        assert snapshot["total_panels"] >= 2
        assert snapshot["vlm_calls"] >= 1

    series_root = workspace / "up_series"
    catalog = json.loads((series_root / "corpus" / "catalog.json").read_text("utf-8"))
    assert [item["episode_no"] for item in catalog["episodes"]] == [1, 2]
    assert all(item["source_url"].startswith("local://") for item in catalog["episodes"])
    assert (series_root / "corpus" / "characters.json").is_file()
    for episode_no in (1, 2):
        base = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"
        assert (base / "02_panels" / "panels.json").is_file()
        assert (base / "03_vision" / "vision.json").is_file()
    assert _absolute_path_leaks(catalog, workspace) == []
    assert str(workspace) not in (
        series_root / "corpus" / "episodes" / "ep_001" / "02_panels" / "panels.json"
    ).read_text("utf-8")


def test_upload_images_mode_writes_single_episode(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    llm = FakeVisionLLM()
    app = create_app(workspace, llm_client=llm)
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/upload",
            data={
                "series_id": "img_series",
                "upload_mode": "images",
                "episode_no": "3",
            },
            files=[
                ("files", ("002.png", _page_bytes(2), "image/png")),
                ("files", ("001.png", _page_bytes(0), "image/png")),
            ],
        )
        assert response.status_code == 202, response.text
        assert response.json()["episodes"] == [3]
        job_id = response.json()["job_id"]
        snapshot = _wait_for_job(client, job_id)
        assert snapshot["status"] == "succeeded", snapshot

    series_root = workspace / "img_series"
    raw_dir = series_root / "corpus" / "episodes" / "ep_003" / "01_raw"
    names = sorted(item.name for item in raw_dir.iterdir())
    assert names == ["001.png", "002.png"]
    catalog = json.loads((series_root / "corpus" / "catalog.json").read_text("utf-8"))
    assert catalog["episodes"][0]["episode_no"] == 3


def test_upload_images_mode_requires_episode_no(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/upload",
            data={"series_id": "img_series", "upload_mode": "images"},
            files={"files": ("001.png", _page_bytes(0), "image/png")},
        )
    assert response.status_code == 422


def test_rerunning_same_episode_reuses_vision_cache(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    llm = FakeVisionLLM()
    app = create_app(workspace, llm_client=llm)
    entries = {"ep_001/001.png": _page_bytes(0), "ep_001/002.png": _page_bytes(2)}

    with TestClient(app) as client:
        first = _upload_zip(client, "cache_series", entries)
        assert first.status_code == 202
        first_snapshot = _wait_for_job(client, first.json()["job_id"])
        assert first_snapshot["status"] == "succeeded", first_snapshot
        assert first_snapshot["vlm_calls"] >= 1
        calls_after_first = len(llm.calls)

        second = _upload_zip(client, "cache_series", entries)
        assert second.status_code == 202
        second_snapshot = _wait_for_job(client, second.json()["job_id"])
        assert second_snapshot["status"] == "succeeded", second_snapshot
        assert second_snapshot["vlm_calls"] == 0
        assert second_snapshot["cache_hits"] >= 1
        assert len(llm.calls) == calls_after_first

    cache_dir = workspace / "cache_series" / "_global_cache" / "vision"
    assert cache_dir.is_dir()
    assert any(cache_dir.iterdir())


# ---------------------------------------------------------------------------
# 安全红线
# ---------------------------------------------------------------------------
def test_upload_zip_rejects_path_traversal(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = create_app(workspace, llm_client=FakeVisionLLM())
    entries = {
        "../../evil.png": _page_bytes(0),
    }
    with TestClient(app) as client:
        response = _upload_zip(client, "evil_series", entries)
    assert response.status_code == 400
    assert "穿越" in response.json()["detail"] or "路径" in response.json()["detail"]
    assert not (tmp_path / "evil.png").exists()
    assert not (workspace / "evil_series" / "corpus" / "episodes").exists()


def test_upload_zip_rejects_absolute_member_path(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = create_app(workspace, llm_client=FakeVisionLLM())
    entries = {"/etc/evil.png": _page_bytes(0)}
    with TestClient(app) as client:
        response = _upload_zip(client, "abs_series", entries)
    assert response.status_code == 400
    assert not (workspace / "abs_series" / "corpus" / "episodes").exists()


def test_upload_rejects_fake_image_bytes(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    app = create_app(workspace, llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/upload",
            data={"series_id": "fake_series", "upload_mode": "images", "episode_no": "1"},
            files={"files": ("001.png", b"\x89PNG\r\n\x1a\nnot-a-real-image", "image/png")},
        )
    assert response.status_code == 422
    assert not (workspace / "fake_series" / "corpus" / "episodes").exists()


def test_upload_rejects_non_zip_extension(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/upload",
            data={"series_id": "zip_series", "upload_mode": "zip"},
            files={"files": ("comic.png", _page_bytes(0), "image/png")},
        )
    assert response.status_code == 422


def test_upload_rejects_traversal_in_series_id(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/upload",
            data={"series_id": "../escape", "upload_mode": "images", "episode_no": "1"},
            files={"files": ("001.png", _page_bytes(0), "image/png")},
        )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 并发与错误
# ---------------------------------------------------------------------------
def test_second_job_for_same_series_returns_409(tmp_path: Path) -> None:
    class BusyRunner:
        def submit(self, **kwargs: Any):
            raise IngestBusyError(job_id="ingest_deadbeef", series_id=kwargs.get("series_id", ""))

        def get_job(self, job_id: str):
            return None

        def snapshot(self, job_id: str):
            return None

    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM(), ingest_runner=BusyRunner())
    with TestClient(app) as client:
        response = client.post(
            "/api/corpus/ingest/upload",
            data={"series_id": "busy_series", "upload_mode": "images", "episode_no": "1"},
            files={"files": ("001.png", _page_bytes(0), "image/png")},
        )
    assert response.status_code == 409
    assert "ingest_deadbeef" in response.json()["detail"]


def test_unknown_job_returns_404(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ws", llm_client=FakeVisionLLM())
    with TestClient(app) as client:
        assert client.get("/api/ingest-jobs/ingest_missing").status_code == 404
        assert client.get("/api/ingest-jobs/ingest_missing/events").status_code == 404


def test_runner_rejects_concurrent_job_for_same_series(tmp_path: Path) -> None:
    """真实 runner 的并发闸门：同系列第二个任务必须抛 IngestBusyError。

    任务刚提交时状态为 ``queued``（尚未被事件循环调度），此时同系列再提交
    必须被拒绝；不同系列不受影响。
    """
    import pytest

    async def scenario() -> None:
        runner = IngestJobRunner(tmp_path / "ws", llm_client=FakeVisionLLM())
        first = runner.submit(series_id="s1", tasks=[], vision_model="qwen3.7-plus")
        assert first.status == "queued"
        with pytest.raises(IngestBusyError) as excinfo:
            runner.submit(series_id="s1", tasks=[])
        assert excinfo.value.job_id == first.job_id
        # 不同系列可以并发提交
        other = runner.submit(series_id="s2", tasks=[])
        assert other.job_id != first.job_id
        await runner.shutdown()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 话次列表
# ---------------------------------------------------------------------------
def test_series_episodes_endpoint_reports_panels(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    llm = FakeVisionLLM()
    app = create_app(workspace, llm_client=llm)
    with TestClient(app) as client:
        response = _upload_zip(client, "list_series", {"ep_001/001.png": _page_bytes(0)})
        assert response.status_code == 202
        _wait_for_job(client, response.json()["job_id"])
        listing = client.get("/api/series/list_series/episodes")
    assert listing.status_code == 200, listing.text
    data = listing.json()
    assert data["episode_count"] == 1
    episode = data["episodes"][0]
    assert episode["episode_no"] == 1
    assert episode["total_panels"] >= 1
    assert episode["valid_panel_count"] >= 1
    assert episode["vision_panel_count"] >= 1
    assert episode["thumbnail_url"].startswith("/api/media/list_series/")
    assert _absolute_path_leaks(data, workspace) == []
