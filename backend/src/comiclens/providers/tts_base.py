"""TTS 抽象层（ComicLens M3-T2）。

Studio 平面只依赖本模块的 :class:`TTSClient` 协议，具体实现可换：

- :mod:`providers.tts_minimax` —— MiniMax ``speech-2.8-hd``（唯一供应商）。

两条铁律在这里落位：

1. **双文本分离**：送进 TTS 的是 ``tts_text``（可能已做多音字替换与内联音效剥离），
   屏幕字幕用的 ``narration_text`` 永远不会进入本模块。
2. **情绪透传**：``emotion_instruction`` 原样参与指纹与请求构造。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

__all__ = [
    "TTSError",
    "TTSAuthError",
    "TTSRateLimitError",
    "TTSRequestError",
    "TTSResponseError",
    "TTSResult",
    "TTSClient",
    "WordTiming",
]


class TTSError(RuntimeError):
    """TTS 合成失败的基类。"""


class TTSAuthError(TTSError):
    """鉴权失败（API Key 无效 / 无权访问该模型）。"""


class TTSRateLimitError(TTSError):
    """触发限流（RPM 超限 / 429 / 限流错误码），重试耗尽后抛出。"""


class TTSRequestError(TTSError):
    """请求被服务端拒绝（4xx / 参数非法 / 余额不足 / voice_id 非法）。"""


class TTSResponseError(TTSError):
    """响应无法解析成音频（非 JSON / 无音频负载 / hex 解码失败）。"""


@dataclass(frozen=True)
class WordTiming:
    """单字 / 词片段的发音时间窗口（毫秒，相对原始返回音频起点）。"""

    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class TTSResult:
    """一次合成的结果。

    ``audio_bytes`` 统一为 WAV 字节；``duration_ms`` 由 WAV 头精确计算，
    供 Stage 5 回流真实时长刷新合规报告。
    """

    audio_bytes: bytes
    sample_rate: int = 32000
    audio_format: str = "wav"
    duration_ms: int = 0
    word_timings: tuple[WordTiming, ...] = ()
    voice_id: str = ""
    model: str = ""


@runtime_checkable
class TTSClient(Protocol):
    """Studio 平面依赖的最小合成接口。"""

    async def synthesize(
        self,
        text: str,
        *,
        voice_id: str,
        emotion: str = "neutral",
        emotion_instruction: str = "",
        language: str = "zh-CN",
        sound_effect: str = "",
        speed: float = 1.0,
        pitch: int = 0,
        subtitle_enable: bool = False,
    ) -> TTSResult:
        """把 ``text`` 合成语音。

        ``emotion_instruction`` 是自然语言情绪指令（如「语速稍快，气息微促地说」），
        实现方应尽量映射成服务端认识的安全枚举并透传。
        """
        ...
