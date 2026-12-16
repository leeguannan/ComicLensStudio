"""Alibaba Bailian (DashScope) OpenAI-compatible chat completions client."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx

from ..core.config import AppConfig
from ..core.http_client import build_client
from .llm_base import (
    ChatMessage,
    LLMClient,
    LLMError,
    LLMRequestError,
    LLMResponse,
    LLMResponseError,
    TokenUsage,
)

CHAT_COMPLETIONS_PATH = "/chat/completions"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_ERROR_BODY_LIMIT = 300
_MODEL_MISSING_MARKERS = ("modelnotfound", "model not found", "does not exist", "model_not_found")
_ACCESS_DENIED_MARKERS = ("accessdenied", "access denied", "forbidden")
_INVALID_PARAMETER_MARKERS = (
    "invalidparameter",
    "unsupported",
    "unknown parameter",
    "extra inputs are not permitted",
)

logger = logging.getLogger(__name__)

__all__ = ["BailianClient", "CHAT_COMPLETIONS_PATH", "RETRYABLE_STATUS", "DEFAULT_BASE_URL"]


def _brief(response: httpx.Response) -> str:
    text = response.text.strip()
    if len(text) > _ERROR_BODY_LIMIT:
        return text[:_ERROR_BODY_LIMIT] + "…"
    return text


def _flatten_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    chunks.append(text)
        return "".join(chunks)
    return str(content)


def _should_retry_without_thinking(
    status_code: int,
    body_text: str,
    payload: dict[str, Any],
    model: str,
) -> bool:
    """Return True when stripping enable_thinking and retrying once is appropriate."""
    if status_code not in (400, 422):
        return False
    if "enable_thinking" not in payload and "thinking_budget" not in payload:
        return False
    lowered = body_text.lower()
    if any(marker in lowered for marker in _MODEL_MISSING_MARKERS):
        return False
    if any(marker in lowered for marker in _ACCESS_DENIED_MARKERS):
        return False
    if "enable_thinking" in lowered or "thinking_budget" in lowered:
        return True
    if not model.strip().lower().startswith("qwen"):
        if any(marker in lowered for marker in _INVALID_PARAMETER_MARKERS):
            return True
    return False


def _is_model_unavailable(status_code: int, body_text: str) -> bool:
    if status_code == 404:
        return True
    lowered = body_text.lower()
    return any(marker in lowered for marker in _MODEL_MISSING_MARKERS)


def _resolve_api_key(api_key: str | None, env: Mapping[str, str] | None) -> str:
    if api_key and api_key.strip():
        return api_key.strip()
    source = os.environ if env is None else env
    return (source.get("DASHSCOPE_API_KEY") or "").strip()


class _ModelUnavailable(LLMRequestError):
    """Internal signal: this model cannot serve requests; try the next candidate."""


class BailianClient(LLMClient):
    """Async DashScope client with retries, thinking fallback and model fallback."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        config: AppConfig | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
        retry_backoff_s: float | None = None,
        env: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        fallbacks: Sequence[str] | None = None,
    ) -> None:
        self._api_key = _resolve_api_key(api_key, env)
        self._base_url = (
            base_url
            or (config.model.bailian_base_url if config is not None else DEFAULT_BASE_URL)
        ).rstrip("/")
        self._timeout_s = timeout_s if timeout_s is not None else 180.0
        self._max_retries = max_retries if max_retries is not None else 1
        self._retry_backoff_s = retry_backoff_s if retry_backoff_s is not None else 1.0
        self._fallbacks = list(fallbacks or [])
        self._sleep = sleep
        self._owns_client = http_client is None
        self._client = http_client or build_client(referer=None, timeout=self._timeout_s)

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def api_key(self) -> str:
        return self._api_key

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> BailianClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def _build_payload(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        temperature: float | None,
        max_tokens: int | None,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [message.to_payload() for message in messages],
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        payload.update(kwargs)
        return payload

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        fallbacks: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Run one completion; model-not-found automatically walks the fallback chain."""
        candidates = list(fallbacks if fallbacks is not None else self._fallbacks)
        chain: list[str] = [model]
        for candidate in candidates:
            if candidate and candidate not in chain:
                chain.append(candidate)

        last_error: LLMError | None = None
        for index, candidate in enumerate(chain):
            try:
                return await self._chat_one_model(
                    messages,
                    model=candidate,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    kwargs=kwargs,
                )
            except _ModelUnavailable as exc:
                last_error = exc
                if index < len(chain) - 1:
                    logger.warning(
                        "百炼模型 %s 不可用（%s），自动降级到 %s",
                        candidate,
                        str(exc)[:160],
                        chain[index + 1],
                    )
                    continue
        if isinstance(last_error, _ModelUnavailable):
            raise LLMRequestError(str(last_error)) from last_error
        raise last_error or LLMError("百炼请求失败")

    async def _chat_one_model(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        temperature: float | None,
        max_tokens: int | None,
        kwargs: dict[str, Any],
    ) -> LLMResponse:
        url = f"{self._base_url}{CHAT_COMPLETIONS_PATH}"
        payload = self._build_payload(
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            kwargs=kwargs,
        )
        last_error: LLMError | None = None
        stripped_thinking_retried = False
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.post(url, json=payload, headers=self._headers())
            except httpx.TimeoutException as exc:
                last_error = LLMError(
                    f"百炼请求超时（第 {attempt + 1} 次，{type(exc).__name__}，"
                    f"timeout={self._timeout_s}s）：{exc}"
                )
            except httpx.HTTPError as exc:
                last_error = LLMError(
                    f"百炼请求失败（第 {attempt + 1} 次，{type(exc).__name__}）：{exc}"
                )
            else:
                if (
                    not stripped_thinking_retried
                    and _should_retry_without_thinking(
                        response.status_code, _brief(response), payload, model
                    )
                ):
                    stripped_thinking_retried = True
                    payload = {
                        k: v
                        for k, v in payload.items()
                        if k not in ("enable_thinking", "thinking_budget")
                    }
                    logger.warning(
                        "模型 %s 不支持思考控制参数，已剥离 enable_thinking/thinking_budget 并原地重试一次",
                        model,
                    )
                    try:
                        retry_response = await self._client.post(
                            url, json=payload, headers=self._headers()
                        )
                    except httpx.HTTPError as exc:
                        last_error = LLMError(
                            f"百炼请求失败（剥离 enable_thinking 后重试，{type(exc).__name__}）：{exc}"
                        )
                    else:
                        if retry_response.status_code < 400:
                            return self._parse_response(retry_response, model=model)
                        if retry_response.status_code in RETRYABLE_STATUS:
                            last_error = LLMRequestError(
                                f"百炼返回 {retry_response.status_code}"
                                f"（剥离 enable_thinking 后重试）：{_brief(retry_response)}"
                            )
                        elif _is_model_unavailable(
                            retry_response.status_code, _brief(retry_response)
                        ):
                            raise _ModelUnavailable(
                                f"百炼模型不可用（{retry_response.status_code}）：{_brief(retry_response)}"
                            )
                        else:
                            raise LLMRequestError(
                                f"百炼返回 {retry_response.status_code}：{_brief(retry_response)}"
                            )
                elif response.status_code < 400:
                    return self._parse_response(response, model=model)
                elif response.status_code in RETRYABLE_STATUS:
                    last_error = LLMRequestError(
                        f"百炼返回 {response.status_code}（第 {attempt + 1} 次）：{_brief(response)}"
                    )
                elif _is_model_unavailable(response.status_code, _brief(response)):
                    raise _ModelUnavailable(
                        f"百炼模型不可用（{response.status_code}）：{_brief(response)}"
                    )
                else:
                    raise LLMRequestError(
                        f"百炼返回 {response.status_code}：{_brief(response)}"
                    )
            if attempt < self._max_retries:
                await self._sleep(self._retry_backoff_s * (2**attempt))
        raise last_error or LLMError("百炼请求失败")

    def _parse_response(self, response: httpx.Response, *, model: str) -> LLMResponse:
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMResponseError(f"百炼响应不是合法 JSON：{_brief(response)}") from exc
        if not isinstance(data, dict):
            raise LLMResponseError(f"百炼响应结构异常：{_brief(response)}")
        choices = data.get("choices") or []
        if not choices:
            raise LLMResponseError(f"百炼响应缺少 choices：{_brief(response)}")
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") or {}
        content = _flatten_content(message.get("content"))
        usage = data.get("usage") or {}
        return LLMResponse(
            content=content,
            model=str(data.get("model") or model),
            usage=TokenUsage(
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                total_tokens=int(usage.get("total_tokens") or 0),
            ),
            raw=data,
            finish_reason=str(first.get("finish_reason") or ""),
        )
