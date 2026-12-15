"""M1-T3: Bailian client retries, fallback and image data URLs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import respx
from PIL import Image

from comiclens.core.config import ModelConfig
from comiclens.providers.image_utils import (
    DATA_URL_PREFIX,
    PNG_DATA_URL_PREFIX,
    decode_data_url_size,
    encode_image_data_url,
    encode_pil_data_url,
)
from comiclens.providers.llm_base import (
    ChatMessage,
    ContentPart,
    LLMRequestError,
    LLMResponse,
    LLMResponseError,
    LLMTruncatedError,
    parse_json_response,
)
from comiclens.providers.llm_bailian import BailianClient

URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"


async def _no_sleep(_delay: float) -> None:
    return None


OK_BODY = {
    "model": "qwen3.7-plus",
    "choices": [
        {"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
}


def _ok_response(model: str = "qwen3.7-plus", content: str = '{"ok": true}') -> httpx.Response:
    body = dict(OK_BODY)
    body["model"] = model
    body["choices"] = [{"message": {"content": content}, "finish_reason": "stop"}]
    return httpx.Response(200, json=body)


def test_parse_json_response_strips_markdown_and_think_blocks() -> None:
    assert parse_json_response('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_response('```json\n{"a": [1, 2]}\n') == {"a": [1, 2]}
    assert parse_json_response('<think>跳过</think>{"b": 2}') == {"b": 2}
    assert parse_json_response('{"c": 3}') == {"c": 3}
    try:
        parse_json_response('{"partial":', finish_reason="length")
    except LLMTruncatedError:
        pass
    else:
        raise AssertionError("truncated JSON must raise LLMTruncatedError")
    try:
        parse_json_response("不是 JSON")
    except LLMResponseError:
        pass
    else:
        raise AssertionError("invalid JSON must raise LLMResponseError")


def test_chat_message_and_content_part_payload() -> None:
    part = ContentPart(type="image_url", image_url="data:image/jpeg;base64,xxx")
    message = ChatMessage(role="user", content=[ContentPart(type="text", text="看图"), part])
    payload = message.to_payload()
    assert payload["role"] == "user"
    assert payload["content"][0] == {"type": "text", "text": "看图"}
    assert payload["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_chat_normal_json_response() -> None:
    async def scenario() -> None:
        with respx.mock(assert_all_called=True) as router:
            route = router.post(URL).mock(return_value=_ok_response())
            client = BailianClient(api_key="test-key", sleep=_no_sleep)
            try:
                response = await client.chat(
                    [ChatMessage(role="user", content="你好")],
                    model="qwen3.7-plus",
                    temperature=0.2,
                    max_tokens=128,
                )
            finally:
                await client.aclose()
            assert isinstance(response, LLMResponse)
            assert response.content == '{"ok": true}'
            assert response.text == response.content
            assert response.usage.total_tokens == 13
            assert response.finish_reason == "stop"
            sent = json.loads(route.calls[0].request.content)
            assert sent["model"] == "qwen3.7-plus"
            assert sent["temperature"] == 0.2
            assert sent["max_tokens"] == 128
            assert route.calls[0].request.headers["authorization"] == "Bearer test-key"

    asyncio.run(scenario())


def test_chat_retries_on_429_then_succeeds() -> None:
    async def scenario() -> None:
        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        with respx.mock(assert_all_called=True) as router:
            route = router.post(URL).mock(
                side_effect=[
                    httpx.Response(429, text='{"error": "rate limit"}'),
                    httpx.Response(429, text='{"error": "rate limit"}'),
                    _ok_response(),
                ]
            )
            client = BailianClient(
                api_key="test-key",
                max_retries=2,
                retry_backoff_s=0.5,
                sleep=fake_sleep,
            )
            try:
                response = await client.chat(
                    [ChatMessage(role="user", content="hi")], model="qwen3.7-plus"
                )
            finally:
                await client.aclose()
            assert response.content == '{"ok": true}'
            assert len(route.calls) == 3
            assert sleeps == [0.5, 1.0]

    asyncio.run(scenario())


def test_chat_falls_back_when_primary_model_returns_404() -> None:
    async def scenario() -> None:
        seen_models: list[str] = []

        def _responder(request: httpx.Request) -> httpx.Response:
            model = json.loads(request.content)["model"]
            seen_models.append(model)
            if model == "qwen4-max":
                return httpx.Response(404, text='{"error":"ModelNotFound"}')
            return _ok_response(model=model)

        with respx.mock(assert_all_called=True) as router:
            router.post(URL).mock(side_effect=_responder)
            client = BailianClient(api_key="test-key", sleep=_no_sleep)
            try:
                response = await client.chat(
                    [ChatMessage(role="user", content="hi")],
                    model="qwen4-max",
                    fallbacks=ModelConfig().planner_fallbacks,
                )
            finally:
                await client.aclose()
            assert response.model == "qwen3.8-max"
            assert seen_models == ["qwen4-max", "qwen3.8-max"]

    asyncio.run(scenario())


def test_chat_falls_back_on_model_not_found_with_400() -> None:
    async def scenario() -> None:
        with respx.mock(assert_all_called=True) as router:
            route = router.post(URL).mock(
                side_effect=[
                    httpx.Response(400, text='{"code":"ModelNotFound","message":"model not found"}'),
                    _ok_response(model="qwen-plus"),
                ]
            )
            async with BailianClient(api_key="k", sleep=_no_sleep) as client:
                response = await client.chat(
                    [ChatMessage(role="user", content="x")],
                    model="qwen4-max",
                    fallbacks=["qwen-plus"],
                )
            assert response.model == "qwen-plus"
            assert len(route.calls) == 2

    asyncio.run(scenario())


def test_chat_strips_enable_thinking_and_retries_same_model() -> None:
    async def scenario() -> None:
        payloads: list[dict] = []

        def _responder(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            payloads.append(payload)
            if "enable_thinking" in payload:
                return httpx.Response(400, text='{"message":"enable_thinking is not supported"}')
            return _ok_response(model=payload["model"])

        with respx.mock(assert_all_called=True) as router:
            router.post(URL).mock(side_effect=_responder)
            async with BailianClient(api_key="k", sleep=_no_sleep) as client:
                response = await client.chat(
                    [ChatMessage(role="user", content="x")],
                    model="qwen3.7-plus",
                    enable_thinking=False,
                )
            assert response.model == "qwen3.7-plus"
            assert len(payloads) == 2
            assert "enable_thinking" in payloads[0]
            assert "enable_thinking" not in payloads[1]

    asyncio.run(scenario())


def test_chat_non_retryable_400_raises_request_error() -> None:
    async def scenario() -> None:
        with respx.mock(assert_all_called=True) as router:
            route = router.post(URL).mock(return_value=httpx.Response(400, text="invalid json"))
            async with BailianClient(api_key="k", sleep=_no_sleep) as client:
                try:
                    await client.chat(
                        [ChatMessage(role="user", content="x")], model="qwen3.7-plus"
                    )
                except LLMRequestError:
                    pass
                else:
                    raise AssertionError("400 must raise LLMRequestError")
            assert len(route.calls) == 1

    asyncio.run(scenario())


def test_api_key_reads_env_when_not_explicit(monkeypatch) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "from-env")
    client = BailianClient()
    assert client.api_key == "from-env"


def test_image_data_url_resizes_and_encodes(tmp_path: Path) -> None:
    wide = tmp_path / "wide.png"
    Image.new("RGB", (2000, 1000), "navy").save(wide)
    data_url = encode_image_data_url(wide)
    assert data_url.startswith(DATA_URL_PREFIX)
    assert decode_data_url_size(data_url) == (1280, 640)

    tall = tmp_path / "tall.png"
    Image.new("RGB", (1000, 3000), "white").save(tall)
    assert decode_data_url_size(encode_image_data_url(tall)) == (427, 1280)

    small = Image.new("RGB", (320, 200), "red")
    jpeg_url = encode_pil_data_url(small)
    png_url = encode_pil_data_url(small, format="PNG")
    assert jpeg_url.startswith(DATA_URL_PREFIX)
    assert png_url.startswith(PNG_DATA_URL_PREFIX)
    assert decode_data_url_size(jpeg_url) == (320, 200)
    assert decode_data_url_size(png_url) == (320, 200)
    assert decode_data_url_size(encode_pil_data_url(small, quality=50)) == (320, 200)
