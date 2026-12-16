"""M4.6-T1: 跨话选题截断根治 + series_title + 话次状态元数据。

覆盖工单验收：

* planner 首次返回 finish_reason=length 的半截 JSON 时自动关思考重试一次并成功；
* BailianClient 收到 400/422 的 thinking_budget/unknown 参数错误时整体剥离 thinking 参数重试一次；
* planner / scriptwriter 注入 prompt 的作品名取自 catalog.series_title，而非 series_id；
* GET /api/series 与 /api/series/{id}/episodes 的 ready / partial / none 三态与 used_by_projects。
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path
from typing import Any

import httpx
import respx

import test_m2_t3_planner as _planner_tests
import test_m2_t4_scriptwriter as _script_tests
from comiclens.core.config import AppConfig, ModelConfig
from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.providers.llm_bailian import BailianClient
from comiclens.studio.planner import generate_editorial_plan
from comiclens.studio.scriptwriter import (
    SCRIPT_MAX_TOKENS,
    SCRIPT_TRUNCATION_RETRY_HINT,
    generate_script,
)
from comiclens.web.server import create_app
from starlette.testclient import TestClient

BAILIAN_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"


class _SeqClient:
    """按顺序返回预设响应的假 LLM 客户端。"""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> LLMResponse:
        self.calls.append({"messages": messages, **kwargs})
        return self._responses.pop(0)


def _config() -> AppConfig:
    return AppConfig(model=ModelConfig())


def _set_series_title(series_root: Path, title: str) -> None:
    path = series_root / "corpus" / "catalog.json"
    catalog = json.loads(path.read_text("utf-8"))
    catalog["series_title"] = title
    path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")


async def _no_sleep(_delay: float) -> None:
    return None


# ---------------------------------------------------------------------------
# Planner 截断自愈
# ---------------------------------------------------------------------------


def test_planner_retries_without_thinking_when_first_output_truncated(
    tmp_path: Path, caplog: logging.LogRecord
) -> None:
    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root)
    _planner_tests.init_project(
        series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5]
    )
    first = LLMResponse(
        content='{"core_thesis": "半截输出',
        model="qwen4-max",
        finish_reason="length",
    )
    second = LLMResponse(
        content=json.dumps(_planner_tests._valid_payload(), ensure_ascii=False),
        model="qwen4-max",
        finish_reason="stop",
    )
    client = _SeqClient([first, second])
    with caplog.at_level(logging.WARNING):
        plan = asyncio.run(
            generate_editorial_plan(
                client, series_root=series_root, project_id="p1", config=_config()
            )
        )

    assert len(client.calls) == 2
    first_kwargs, second_kwargs = client.calls[0], client.calls[1]
    assert first_kwargs["max_tokens"] == 16384
    assert first_kwargs["enable_thinking"] is True
    assert first_kwargs["thinking_budget"] == 4096

    assert second_kwargs["max_tokens"] == 16384
    assert second_kwargs["enable_thinking"] is False
    assert "thinking_budget" not in second_kwargs

    assert plan.approved is False
    assert plan.core_thesis.startswith("表面是复仇")
    assert any("planner 输出被截断" in record.message for record in caplog.records)


def test_planner_still_raises_when_retry_also_truncated(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root)
    _planner_tests.init_project(
        series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5]
    )
    truncated = LLMResponse(
        content='{"core_thesis": "还是半截', model="qwen4-max", finish_reason="length"
    )
    client = _SeqClient([truncated, truncated])
    try:
        asyncio.run(
            generate_editorial_plan(
                client, series_root=series_root, project_id="p1", config=_config()
            )
        )
    except Exception as exc:  # LLMTruncatedError 或 PlanValidationError 均可接受
        assert exc.__class__.__name__ in {"LLMTruncatedError", "PlanValidationError"}
    else:
        raise AssertionError("两次都截断时必须向上抛错")
    assert len(client.calls) == 2


# ---------------------------------------------------------------------------
# BailianClient：thinking_budget / enable_thinking 自动剥离重试
# ---------------------------------------------------------------------------


def test_bailian_strips_thinking_params_on_unknown_parameter_400() -> None:
    async def scenario() -> None:
        payloads: list[dict[str, Any]] = []

        def _responder(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            payloads.append(payload)
            if "thinking_budget" in payload:
                return httpx.Response(
                    400,
                    text='{"message":"unknown parameter: thinking_budget"}',
                )
            body = {
                "model": payload["model"],
                "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
            return httpx.Response(200, json=body)

        with respx.mock(assert_all_called=True) as router:
            router.post(BAILIAN_URL).mock(side_effect=_responder)
            async with BailianClient(api_key="k", sleep=_no_sleep) as client:
                response = await client.chat(
                    [ChatMessage(role="user", content="x")],
                    model="qwen3.7-plus",
                    max_tokens=16384,
                    enable_thinking=True,
                    thinking_budget=4096,
                )

        assert response.content == '{"ok": true}'
        assert len(payloads) == 2
        assert payloads[0]["enable_thinking"] is True
        assert payloads[0]["thinking_budget"] == 4096
        assert "enable_thinking" not in payloads[1]
        assert "thinking_budget" not in payloads[1]
        assert payloads[1]["max_tokens"] == 16384

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# series_title 注入
# ---------------------------------------------------------------------------


def test_planner_and_scriptwriter_prompt_use_catalog_series_title(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root)
    _set_series_title(series_root, "唯一的希望")
    _planner_tests.init_project(
        series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5]
    )

    planner_client = _planner_tests.FakeBailianClient(_planner_tests._valid_payload())
    asyncio.run(
        generate_editorial_plan(
            planner_client, series_root=series_root, project_id="p1", config=_config()
        )
    )
    planner_prompt = planner_client.calls[0]["messages"][0].content
    assert "作品：唯一的希望" in planner_prompt
    assert "作品：s1" not in planner_prompt

    _script_tests._approve_plan(series_root)
    script_client = _script_tests.FakeBailianClient(_script_tests._script_payload())
    asyncio.run(
        generate_script(
            script_client, series_root=series_root, project_id="p1", config=_config()
        )
    )
    script_prompt = script_client.calls[0]["messages"][0].content
    assert "作品：唯一的希望" in script_prompt
    assert "作品：s1" not in script_prompt


def test_resolve_series_title_falls_back_to_series_id(tmp_path: Path) -> None:
    from comiclens.studio.planner import resolve_series_title

    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root)
    assert resolve_series_title(series_root, "s1") == "测试漫剧"
    path = series_root / "corpus" / "catalog.json"
    catalog = json.loads(path.read_text("utf-8"))
    catalog["series_title"] = "   "
    path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    assert resolve_series_title(series_root, "s1") == "s1"
    path.unlink()
    assert resolve_series_title(series_root, "s1") == "s1"


# ---------------------------------------------------------------------------
# Scriptwriter 截断自愈
# ---------------------------------------------------------------------------


def test_scriptwriter_retries_once_on_truncation_with_compact_hint(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    _planner_tests._make_series(series_root)
    _planner_tests.init_project(
        series_root, series_id="s1", project_id="p1", source_episodes=[1, 2, 3, 4, 5]
    )
    _script_tests._approve_plan(series_root)
    first = LLMResponse(content='{"beats": [', model="qwen3.7-plus", finish_reason="length")
    second = LLMResponse(
        content=json.dumps(_script_tests._script_payload(), ensure_ascii=False),
        model="qwen3.7-plus",
        finish_reason="stop",
    )
    client = _SeqClient([first, second])
    script, _report = asyncio.run(
        generate_script(client, series_root=series_root, project_id="p1", config=_config())
    )
    assert len(client.calls) == 2
    assert client.calls[0]["max_tokens"] == SCRIPT_MAX_TOKENS == 16384
    assert client.calls[0]["enable_thinking"] is False
    retry_kwargs = client.calls[1]
    assert retry_kwargs["max_tokens"] == 16384
    assert retry_kwargs["enable_thinking"] is False
    retry_messages = retry_kwargs["messages"]
    assert len(retry_messages) == 2
    assert retry_messages[-1].content == SCRIPT_TRUNCATION_RETRY_HINT
    assert "45–65" in SCRIPT_TRUNCATION_RETRY_HINT
    assert len(script.beats) >= 1


# ---------------------------------------------------------------------------
# 话次状态三态与 used_by_projects
# ---------------------------------------------------------------------------


def _write_project(series_root: Path, project_id: str, episodes: list[int]) -> None:
    project_dir = series_root / "projects" / project_id
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "project.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "project_id": project_id,
                "series_id": "s1",
                "mode": "deep_commentary",
                "source_episodes": episodes,
                "created_at": "2026-01-01T00:00:00Z",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_series_listing_and_episodes_expose_three_state_metadata(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    series_root = workspace / "s1"
    _planner_tests._make_series(series_root)

    # ep2 只有 panels.json、缺 vision.json → partial。
    (series_root / "corpus" / "episodes" / "ep_002" / "03_vision" / "vision.json").unlink()
    # ep3 尚未入库（目录删除，catalog ingested_stages 也清空）→ none。
    shutil.rmtree(series_root / "corpus" / "episodes" / "ep_003")
    catalog_path = series_root / "corpus" / "catalog.json"
    catalog = json.loads(catalog_path.read_text("utf-8"))
    for item in catalog["episodes"]:
        if item["episode_no"] == 3:
            item["ingested_stages"] = []
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

    _write_project(series_root, "p-002", [1])
    _write_project(series_root, "p-001", [1, 2])

    app = create_app(workspace)
    with TestClient(app) as client:
        listing = client.get("/api/series")
        assert listing.status_code == 200, listing.text
        summary = next(item for item in listing.json() if item["series_id"] == "s1")
        assert summary["ingested_episodes"] == [1, 4, 5]
        assert summary["ingested_count"] == 3
        assert summary["partial_episodes"] == [2]

        episodes_resp = client.get("/api/series/s1/episodes")
        assert episodes_resp.status_code == 200, episodes_resp.text
        payload = episodes_resp.json()
        assert payload["ready_count"] == 3
        assert payload["partial_count"] == 1
        by_no = {item["episode_no"]: item for item in payload["episodes"]}
        assert by_no[1]["ingest_status"] == "ready"
        assert by_no[2]["ingest_status"] == "partial"
        assert by_no[3]["ingest_status"] == "none"
        assert by_no[4]["ingest_status"] == "ready"
        assert by_no[5]["ingest_status"] == "ready"
        assert by_no[1]["used_by_projects"] == ["p-001", "p-002"]
        assert by_no[2]["used_by_projects"] == ["p-001"]
        assert by_no[3]["used_by_projects"] == []
        assert "used_by_projects" in by_no[4]
