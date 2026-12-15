"""Provider-agnostic LLM contracts: messages, response and JSON helpers."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

ContentType = Literal["text", "image_url"]
MessageRole = Literal["system", "user", "assistant"]

__all__ = [
    "ContentType",
    "MessageRole",
    "ProviderError",
    "LLMError",
    "LLMRequestError",
    "LLMResponseError",
    "LLMTruncatedError",
    "ContentPart",
    "ChatMessage",
    "TokenUsage",
    "LLMResponse",
    "LLMClient",
    "extract_json_text",
    "parse_json_response",
]


class ProviderError(RuntimeError):
    """Base class for provider call failures."""


class LLMError(ProviderError):
    """LLM call failed (network, timeout, retries exhausted)."""


class LLMRequestError(LLMError):
    """Request rejected or invalid parameters (HTTP 4xx, not retried)."""


class LLMResponseError(LLMError):
    """Response could not be parsed (invalid JSON, missing choices...)."""


class LLMTruncatedError(LLMResponseError):
    """Response was cut by max_tokens (finish_reason == "length")."""


@dataclass(frozen=True)
class ContentPart:
    """A multimodal message part: text or an image URL (data URL allowed)."""

    type: ContentType
    text: str = ""
    image_url: str = ""

    def to_payload(self) -> dict[str, Any]:
        if self.type == "text":
            return {"type": "text", "text": self.text}
        return {"type": "image_url", "image_url": {"url": self.image_url}}


@dataclass(frozen=True)
class ChatMessage:
    """One chat message."""

    role: MessageRole = "user"
    content: str | list[ContentPart] = ""

    def to_payload(self) -> dict[str, Any]:
        if isinstance(self.content, str):
            return {"role": self.role, "content": self.content}
        return {"role": self.role, "content": [part.to_payload() for part in self.content]}


@dataclass(frozen=True)
class TokenUsage:
    """Token accounting."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True)
class LLMResponse:
    """Unified chat completion response."""

    content: str
    model: str = ""
    usage: TokenUsage = field(default_factory=TokenUsage)
    raw: dict[str, Any] = field(default_factory=dict)
    finish_reason: str = ""

    @property
    def text(self) -> str:
        return self.content


class LLMClient(ABC):
    """Vendor-agnostic chat completion contract."""

    @abstractmethod
    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Run one chat completion."""

    async def chat_text(self, messages: list[ChatMessage], *, model: str, **kwargs: Any) -> str:
        response = await self.chat(messages, model=model, **kwargs)
        return response.content


_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_OPEN_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*", re.IGNORECASE)
_TRAILING_FENCE_RE = re.compile(r"\s*```\s*$")
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)


def extract_json_text(text: str) -> str:
    """Strip markdown code fences (and paired think blocks) around JSON."""
    stripped = _THINK_BLOCK_RE.sub("", text or "").strip()
    match = _CODE_FENCE_RE.search(stripped)
    if match:
        return match.group(1).strip()
    if _OPEN_FENCE_RE.match(stripped):
        return _TRAILING_FENCE_RE.sub("", _OPEN_FENCE_RE.sub("", stripped)).strip()
    return stripped


def parse_json_response(text: str, *, finish_reason: str = "") -> Any:
    """Parse model text as JSON, tolerating Markdown JSON fences."""
    payload = extract_json_text(text)
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        if finish_reason == "length":
            raise LLMTruncatedError(
                "模型输出被 max_tokens 截断，JSON 未写完（finish_reason=length）；"
                f"残片开头：{payload[:200]!r}"
            ) from exc
        raise LLMResponseError(f"模型返回内容不是合法 JSON：{payload[:200]!r}") from exc
