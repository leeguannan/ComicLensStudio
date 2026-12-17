"""MiniMax Speech 2.8 语音合成（ComicLens M3-T2，移植自 Webtoon2Video）。

接口形态：

- 端点：``{base_url}/t2a_v2``（仅当配置了 ``GroupId`` 时追加 ``?GroupId=xxx``）；
- 请求体：``{"model", "text", "stream": False, "language_boost", "output_format": "hex",
  "voice_setting": {...}, "audio_setting": {...}}``；
- 响应：``{"data": {"audio": "<hex>"}, "extra_info": {...}, "base_resp": {...}}``——
  **MiniMax 常在 HTTP 200 的 JSON 里返回错误码**，因此错误判定必须读
  ``base_resp.status_code``，不能只看 HTTP 状态码；音频位于嵌套的 ``data.data.audio``。

硬约束：

1. **安全情绪枚举**：只传 MiniMax 认识的离散枚举（``neutral`` / ``happy`` / ``sad`` /
   ``angry`` / ``fearful`` / ``surprised`` / ``disgusted`` / ``fluent``），未命中就不传
   ``voice_setting.emotion`` 字段，由模型自行抑扬顿挫。
2. **情绪必须写在 ``voice_setting.emotion``**（t2a_v2 规范），顶层 ``payload["emotion"]``
   会被服务端忽略。
3. **音色 ID 必须真实存在**：未知音色返回 ``2054 voice id not exist``，预置清单全部取自
   ``POST /v1/get_voice`` 的真实 ``system_voice``。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Awaitable, Callable

import httpx

from .tts_base import (
    TTSAuthError,
    TTSRateLimitError,
    TTSRequestError,
    TTSResponseError,
    TTSResult,
    TTSError,
    WordTiming,
)

__all__ = [
    "MiniMaxTTS",
    "MINIMAX_VOICES",
    "MINIMAX_VOICE_IDS",
    "MINIMAX_VOICE_CATALOG",
    "MINIMAX_NARRATOR_VOICE_IDS",
    "MINIMAX_MALE_VOICE_IDS",
    "MINIMAX_FEMALE_VOICE_IDS",
    "DEFAULT_MODEL",
    "DEFAULT_VOICE",
    "RETRYABLE_STATUS",
    "RETRYABLE_CODES",
    "FATAL_CODES",
    "RATE_LIMIT_CODE",
    "MINIMAX_EMOTION_WHITELIST",
    "MINIMAX_SOUND_EFFECT_WHITELIST",
    "MINIMAX_PITCH_RANGE",
    "MINIMAX_INTENSITY_RANGE",
    "normalize_minimax_emotion",
    "normalize_minimax_sound_effect",
    "parse_minimax_subtitles",
    "wav_duration_ms",
]

logger = logging.getLogger(__name__)

MINIMAX_EMOTION_WHITELIST: frozenset[str] = frozenset(
    {"neutral", "happy", "sad", "angry", "fearful", "disgusted", "surprised", "fluent"}
)
MINIMAX_SOUND_EFFECT_WHITELIST: frozenset[str] = frozenset(
    {"spacious_echo", "auditorium_echo", "lofi_telephone", "robotic"}
)

MINIMAX_PITCH_RANGE: tuple[int, int] = (-12, 12)
MINIMAX_INTENSITY_RANGE: tuple[int, int] = (-100, 100)

DEFAULT_MODEL = "speech-2.8-hd"
DEFAULT_VOICE = "Chinese (Mandarin)_Radio_Host"
DEFAULT_BASE_URL = "https://api.minimaxi.com/v1"
DEFAULT_API_KEY_ENV = "MINIMAX_API_KEY"
DEFAULT_GROUP_ID_ENV = "MINIMAX_GROUP_ID"

RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
RETRYABLE_CODES = frozenset({1000, 1002, 1024, 1039})
RATE_LIMIT_CODE = 1002
FATAL_CODES = frozenset({1004, 1008, 2013, 2054})

_FATAL_CODE_REASONS: dict[int, str] = {
    1004: "鉴权失败（API Key 无效或无权访问该模型）",
    1008: "账户余额不足（请在 MiniMax 控制台充值，或更换 API Key）",
    2013: "voice_id 非法",
    2054: "voice_id 不存在（该音色 ID 不在 MiniMax 系统音色清单内）",
}

#: 自然语言情绪指令 → MiniMax 安全枚举（未命中返回 ``None``，不下发该字段）。
_EMOTION_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("怒", "愤", "咆哮", "暴怒", "怒吼"), "angry"),
    (("哭", "悲", "哀", "泣", "泪", "伤心"), "sad"),
    (("慌", "怕", "惊恐", "畏惧", "颤抖", "不安"), "fearful"),
    (("惊", "震惊", "错愕", "惊讶", "意外"), "surprised"),
    (("笑", "喜", "欢乐", "开心", "愉悦", "轻快"), "happy"),
    (("厌", "嫌弃", "鄙夷", "不屑", "轻蔑"), "disgusted"),
    (("沉稳", "冷静", "从容", "克制", "低沉"), "neutral"),
    (("流畅", "连贯", "一气呵成", "连贯地说"), "fluent"),
)

#: ``language`` 参数 → ``language_boost`` 取值。
_LANGUAGE_BOOST_MAP: dict[str, str] = {
    "zh-cn": "Chinese",
    "zh_cn": "Chinese",
    "zh": "Chinese",
    "chinese": "Chinese",
    "en-us": "English",
    "en_us": "English",
    "en": "English",
    "ja-jp": "Japanese",
    "ja": "Japanese",
    "ko-kr": "Korean",
    "ko": "Korean",
}

#: MiniMax 系统音色清单（全部取自 ``POST /v1/get_voice`` 的 ``system_voice``，
#: ``voice_id`` 即服务端真实 ID；新增音色前务必先核对存在，否则会触发 2054）。
#: 元组保持 ``(voice_id, label, gender)`` 三列结构向后兼容；分组与风格元数据
#: 见 ``MINIMAX_VOICE_CATALOG``。
MINIMAX_VOICES: tuple[tuple[str, str, str], ...] = (
    ("Chinese (Mandarin)_Radio_Host", "电台男主播", "male"),
    ("Chinese (Mandarin)_Male_Announcer", "播报男声", "male"),
    ("Chinese (Mandarin)_Reliable_Executive", "沉稳高管", "male"),
    ("Chinese (Mandarin)_News_Anchor", "新闻女声", "female"),
    ("Chinese (Mandarin)_Gentle_Senior", "温柔学姐", "female"),
    ("Chinese (Mandarin)_Sincere_Adult", "真诚青年", "male"),
    ("Chinese (Mandarin)_Lyrical_Voice", "抒情男声", "male"),
    ("Chinese (Mandarin)_HK_Flight_Attendant", "港普空姐", "female"),
    ("male-qn-qingse", "青涩青年", "male"),
    ("male-qn-qingse-jingpin", "青涩青年-精品", "male"),
    ("male-qn-jingying", "精英青年", "male"),
    ("male-qn-jingying-jingpin", "精英青年-精品", "male"),
    ("male-qn-badao", "霸道青年", "male"),
    ("male-qn-badao-jingpin", "霸道青年-精品", "male"),
    ("male-qn-daxuesheng", "青年大学生", "male"),
    ("Chinese (Mandarin)_Gentleman", "温润男声", "male"),
    ("Chinese (Mandarin)_Pure-hearted_Boy", "清澈邻家弟弟", "male"),
    ("Chinese (Mandarin)_Unrestrained_Young_Man", "不羁青年", "male"),
    ("Chinese (Mandarin)_Humorous_Elder", "搞笑大爷", "male"),
    ("Chinese (Mandarin)_Gentle_Youth", "温润青年", "male"),
    ("Chinese (Mandarin)_Southern_Young_Man", "南方小哥", "male"),
    ("Chinese (Mandarin)_Straightforward_Boy", "率真弟弟", "male"),
    ("Chinese (Mandarin)_Stubborn_Friend", "嘴硬竹马", "male"),
    ("male-qn-daxuesheng-jingpin", "青年大学生-精品", "male"),
    ("junlang_nanyou", "俊朗男友", "male"),
    ("lengdan_xiongzhang", "冷淡学长", "male"),
    ("chunzhen_xuedi", "纯真学弟", "male"),
    ("badao_shaoye", "霸道少爷", "male"),
    ("bingjiao_didi", "病娇弟弟", "male"),
    ("Robot_Armor", "机械战甲", "male"),
    ("clever_boy", "聪明男童", "male"),
    ("cute_boy", "可爱男童", "male"),
    ("cartoon_pig", "卡通猪小琪", "male"),
    ("female-shaonv", "年轻少女", "female"),
    ("female-shaonv-jingpin", "少女-精品", "female"),
    ("female-yujie", "成熟御姐", "female"),
    ("female-yujie-jingpin", "御姐-精品", "female"),
    ("female-tianmei", "甜美女声", "female"),
    ("female-tianmei-jingpin", "甜美-精品", "female"),
    ("Chinese (Mandarin)_Warm_Girl", "温暖少女", "female"),
    ("Chinese (Mandarin)_Warm_Bestie", "温暖闺蜜", "female"),
    ("Chinese (Mandarin)_Mature_Woman", "傲娇御姐", "female"),
    ("Chinese (Mandarin)_Sweet_Lady", "甜美淑女", "female"),
    ("Chinese (Mandarin)_Wise_Women", "阅历姐姐", "female"),
    ("Chinese (Mandarin)_Kind-hearted_Elder", "花甲奶奶", "female"),
    ("Chinese (Mandarin)_Crisp_Girl", "清脆少女", "female"),
    ("Chinese (Mandarin)_Soft_Girl", "软软女孩", "female"),
    ("Chinese (Mandarin)_Cute_Spirit", "憨憨萌兽", "female"),
    ("Chinese (Mandarin)_Kind-hearted_Antie", "热心大婶", "female"),
    ("Arrogant_Miss", "嚣张小姐", "female"),
    ("danya_xuejie", "淡雅学姐", "female"),
    ("diadia_xuemei", "嗲嗲学妹", "female"),
    ("qiaopi_mengmei", "俏皮萌妹", "female"),
    ("tianxin_xiaoling", "甜心小玲", "female"),
    ("wumei_yujie", "妩媚御姐", "female"),
    ("female-chengshu", "成熟女性", "female"),
    ("female-chengshu-jingpin", "成熟女性-精品", "female"),
    ("lovely_girl", "萌萌女童", "female"),
)

#: 8 个旧项目实测验证的精选说书旁白音色（顺序即置顶顺序）。
NARRATOR_VOICE_IDS: tuple[str, ...] = tuple(voice[0] for voice in MINIMAX_VOICES[:8])

#: 旁白音色的风格词与适用场景（与 ``NARRATOR_VOICE_IDS`` 一一对应）。
_NARRATOR_METADATA: dict[str, tuple[str, str]] = {
    "Chinese (Mandarin)_Radio_Host": ("沉稳叙事", "悬疑/剧情长漫主旁白"),
    "Chinese (Mandarin)_Male_Announcer": ("磁性有力", "节奏紧凑的解说旁白"),
    "Chinese (Mandarin)_Reliable_Executive": ("商务稳重", "都市/商战/悬疑旁白"),
    "Chinese (Mandarin)_News_Anchor": ("清晰利落", "资讯速报型旁白"),
    "Chinese (Mandarin)_Gentle_Senior": ("温厚叙事", "抒情/回忆段落旁白"),
    "Chinese (Mandarin)_Sincere_Adult": ("诚恳叙事", "真实讲述/情感旁白"),
    "Chinese (Mandarin)_Lyrical_Voice": ("磁性抒情", "悬疑/文艺/深情旁白"),
    "Chinese (Mandarin)_HK_Flight_Attendant": ("特色风趣", "轻松/吐槽向旁白"),
}

#: 角色音色（含 ``category="male"`` / ``"female"``）的 4 字风格词与适用角色说明。
_ROLE_VOICE_METADATA: dict[str, tuple[str, str]] = {
    "male-qn-qingse": ("青涩干净", "校园/初入社会的少年角色"),
    "male-qn-qingse-jingpin": ("青涩干净", "校园/少年角色的精品版本"),
    "male-qn-jingying": ("干练精英", "职场精英/理性男主"),
    "male-qn-jingying-jingpin": ("干练精英", "职场精英角色的精品版本"),
    "male-qn-badao": ("强势霸道", "霸道总裁/强势男配"),
    "male-qn-badao-jingpin": ("强势霸道", "霸道角色的精品版本"),
    "male-qn-daxuesheng": ("阳光学生", "大学生/年轻配角"),
    "Chinese (Mandarin)_Gentleman": ("温润儒雅", "绅士/成熟男配"),
    "Chinese (Mandarin)_Pure-hearted_Boy": ("清澈少年", "邻家弟弟/纯真少年"),
    "Chinese (Mandarin)_Unrestrained_Young_Man": ("不羁放纵", "叛逆青年/浪子角色"),
    "Chinese (Mandarin)_Humorous_Elder": ("幽默风趣", "搞笑大叔/喜剧配角"),
    "Chinese (Mandarin)_Gentle_Youth": ("温润青年", "邻家哥哥/温柔男配"),
    "Chinese (Mandarin)_Southern_Young_Man": ("南方口音", "南方小伙/市井配角"),
    "Chinese (Mandarin)_Straightforward_Boy": ("率真直爽", "率真弟弟/少年配角"),
    "Chinese (Mandarin)_Stubborn_Friend": ("嘴硬竹马", "嘴硬好友/傲娇竹马"),
    "male-qn-daxuesheng-jingpin": ("阳光学生", "大学生角色的精品版本"),
    "junlang_nanyou": ("俊朗男友", "男友/帅气男主"),
    "lengdan_xiongzhang": ("冷淡学长", "高冷学长/禁欲系角色"),
    "chunzhen_xuedi": ("纯真学弟", "学弟/纯真少年"),
    "badao_shaoye": ("霸道少爷", "豪门少爷/强势男配"),
    "bingjiao_didi": ("病娇弟弟", "病娇弟弟/偏执少年"),
    "Robot_Armor": ("机械战甲", "机器人/科幻非人角色"),
    "clever_boy": ("聪明男童", "机灵男童/儿童角色"),
    "cute_boy": ("可爱男童", "可爱男童/低龄角色"),
    "cartoon_pig": ("卡通搞怪", "卡通动物/搞笑配角"),
    "female-shaonv": ("清甜少女", "校园少女/邻家女孩"),
    "female-shaonv-jingpin": ("清甜少女", "少女角色的精品版本"),
    "female-yujie": ("傲娇御姐", "御姐/强势成熟女主"),
    "female-yujie-jingpin": ("傲娇御姐", "御姐角色的精品版本"),
    "female-tianmei": ("甜美柔和", "甜美女孩/温柔配角"),
    "female-tianmei-jingpin": ("甜美柔和", "甜美女声的精品版本"),
    "Chinese (Mandarin)_Warm_Girl": ("温暖少女", "温暖治愈系少女"),
    "Chinese (Mandarin)_Warm_Bestie": ("温暖闺蜜", "贴心闺蜜/女性好友"),
    "Chinese (Mandarin)_Mature_Woman": ("傲娇御姐", "傲娇成熟女性/强势御姐"),
    "Chinese (Mandarin)_Sweet_Lady": ("甜美淑女", "淑女/温柔女主"),
    "Chinese (Mandarin)_Wise_Women": ("阅历姐姐", "知性姐姐/阅历丰富女配"),
    "Chinese (Mandarin)_Kind-hearted_Elder": ("慈祥奶奶", "慈祥长辈/奶奶角色"),
    "Chinese (Mandarin)_Crisp_Girl": ("清脆少女", "活泼清脆的少女"),
    "Chinese (Mandarin)_Soft_Girl": ("软糯女孩", "软萌/胆怯女孩"),
    "Chinese (Mandarin)_Cute_Spirit": ("憨憨萌兽", "萌兽/吉祥物角色"),
    "Chinese (Mandarin)_Kind-hearted_Antie": ("热心大婶", "热心大婶/市井女配"),
    "Arrogant_Miss": ("嚣张小姐", "嚣张大小姐/刁蛮女配"),
    "danya_xuejie": ("淡雅学姐", "文静学姐/知性学姐"),
    "diadia_xuemei": ("嗲嗲学妹", "娇嗲学妹/撒娇女配"),
    "qiaopi_mengmei": ("俏皮萌妹", "俏皮萌妹/活泼少女"),
    "tianxin_xiaoling": ("甜心小玲", "甜心女孩/可爱配角"),
    "wumei_yujie": ("妩媚御姐", "妩媚御姐/妖娆角色"),
    "female-chengshu": ("成熟女性", "沉稳成熟女性/母亲角色"),
    "female-chengshu-jingpin": ("成熟女性", "成熟女声的精品版本"),
    "lovely_girl": ("萌萌女童", "可爱女童/幼龄角色"),
}

MINIMAX_VOICE_CATALOG: tuple[dict[str, str], ...] = tuple(
    {
        "voice_id": voice_id,
        "label": label,
        "gender": gender,
        "category": "narrator" if voice_id in _NARRATOR_METADATA else gender,
        "style": (
            _NARRATOR_METADATA.get(voice_id) or _ROLE_VOICE_METADATA.get(voice_id) or ("", "")
        )[0],
        "recommended_for": (
            _NARRATOR_METADATA.get(voice_id) or _ROLE_VOICE_METADATA.get(voice_id) or ("", "")
        )[1],
        "recommended_for_narrator": voice_id in _NARRATOR_METADATA,
    }
    for voice_id, label, gender in MINIMAX_VOICES
)

MINIMAX_VOICE_IDS: tuple[str, ...] = tuple(voice[0] for voice in MINIMAX_VOICES)
MINIMAX_NARRATOR_VOICE_IDS: tuple[str, ...] = NARRATOR_VOICE_IDS
# 角色自动路由只分配非旁白的男/女角色音色池，避免撞到旁白主声。
MINIMAX_MALE_VOICE_IDS: tuple[str, ...] = tuple(
    entry["voice_id"] for entry in MINIMAX_VOICE_CATALOG if entry["category"] == "male"
)
MINIMAX_FEMALE_VOICE_IDS: tuple[str, ...] = tuple(
    entry["voice_id"] for entry in MINIMAX_VOICE_CATALOG if entry["category"] == "female"
)


def _fatal_message(code: int, message: str, voice: str) -> str:
    reason = _FATAL_CODE_REASONS.get(code, "请求被拒绝")
    detail = message.strip() or "服务端未返回原因"
    return f"MiniMax TTS {reason} (status_code={code})，当前音色 {voice}：{detail}"


def _brief(text: str, limit: int = 300) -> str:
    cleaned = text.strip().replace("\n", " ")
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "")


def normalize_minimax_emotion(emotion: str | None) -> str | None:
    """离散情绪白名单归一化（非法值 / 空串一律返回 ``None`` = 不下发）。"""
    if emotion is None:
        return None
    text = str(emotion).strip().lower()
    if not text or text not in MINIMAX_EMOTION_WHITELIST:
        return None
    return text


def normalize_minimax_sound_effect(sound_effect: str | None) -> str | None:
    """声场特效白名单归一化（非法值 → ``None``）。"""
    if sound_effect is None:
        return None
    text = str(sound_effect).strip().lower()
    if not text or text not in MINIMAX_SOUND_EFFECT_WHITELIST:
        return None
    return text


def _clamp_pitch(pitch: int | None) -> int:
    if pitch is None:
        return 0
    try:
        value = int(round(float(pitch)))
    except (TypeError, ValueError):
        return 0
    low, high = MINIMAX_PITCH_RANGE
    return max(low, min(high, value))


def _clamp_intensity(intensity: int) -> int:
    low, high = MINIMAX_INTENSITY_RANGE
    return max(low, min(high, int(intensity)))


def _map_emotion(instruction: str) -> str | None:
    """自然语言情绪指令 → MiniMax 安全枚举；未命中返回 ``None``。"""
    text = (instruction or "").strip()
    if not text:
        return None
    for keywords, emotion in _EMOTION_RULES:
        for keyword in keywords:
            if keyword in text:
                return emotion
    return None


def _language_boost(language: str) -> str:
    """``language`` 参数 → ``language_boost``（未识别时回退 Chinese）。"""
    key = str(language or "zh-CN").strip().lower()
    return _LANGUAGE_BOOST_MAP.get(key, "Chinese")


def _locate_audio_payload(data: dict[str, Any]) -> str:
    """从响应体里取出音频负载（hex 串或下载 URL，嵌套 data.data.audio 兜住）。"""
    inner = data.get("data")
    if isinstance(inner, dict):
        nested = str(inner.get("audio") or "").strip()
        if nested:
            return nested
    return str(data.get("audio") or "").strip()


def _locate_sample_rate(data: dict[str, Any]) -> int:
    extra = data.get("extra_info")
    if isinstance(extra, dict):
        try:
            rate = int(extra.get("audio_sample_rate") or 0)
        except (TypeError, ValueError):
            rate = 0
        if rate > 0:
            return rate
    return 32000


def wav_duration_ms(audio: bytes, sample_rate: int) -> int:
    """由 WAV 头精确计算时长（毫秒）；无头信息时按 16bit 单声道估算。"""
    if audio[:4] == b"RIFF" and len(audio) > 44:
        try:
            data_size = int.from_bytes(audio[40:44], "little")
            bits_per_sample = int.from_bytes(audio[34:36], "little")
            bytes_per_sample = max(1, bits_per_sample // 8)
            if data_size > 0:
                return max(1, round(data_size * 1000 / (sample_rate * bytes_per_sample)))
        except ValueError:
            pass
    bytes_per_sample = 2  # 16bit 单声道
    return max(1, round(len(audio) * 1000 / max(1, sample_rate * bytes_per_sample)))


# ---------------------------------------------------------------------------
# 字级字幕时间戳（subtitle_enable=True 时随响应下发）
# ---------------------------------------------------------------------------

_SUBTITLE_CONTAINER_KEYS: tuple[str, ...] = ("words", "sentences", "subtitles", "subtitle")
_SUBTITLE_BEGIN_KEYS: tuple[str, ...] = ("time_begin", "begin_time", "start_time")
_SUBTITLE_END_KEYS: tuple[str, ...] = ("time_end", "end_time")


def _subtitle_number(entry: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key not in entry:
            continue
        try:
            return float(entry[key])
        except (TypeError, ValueError):
            continue
    return None


def _word_timing_from_entry(entry: Any) -> WordTiming | None:
    if not isinstance(entry, dict):
        return None
    text = str(entry.get("text") or entry.get("word") or "").strip()
    if not text:
        return None
    begin = _subtitle_number(entry, _SUBTITLE_BEGIN_KEYS)
    end = _subtitle_number(entry, _SUBTITLE_END_KEYS)
    if begin is None or end is None:
        return None
    start_ms, end_ms = int(round(begin)), int(round(end))
    if end_ms < start_ms:
        return None
    return WordTiming(text=text, start_ms=start_ms, end_ms=end_ms)


def parse_minimax_subtitles(raw: Any) -> tuple[WordTiming, ...]:
    """宽容解析 MiniMax 字级字幕时间戳，任何失败返回空元组。"""
    entries: list[Any] = []
    if isinstance(raw, list):
        entries = list(raw)
    elif isinstance(raw, dict):
        for key in _SUBTITLE_CONTAINER_KEYS:
            value = raw.get(key)
            if isinstance(value, list):
                entries = list(value)
                break
        else:
            if "text" in raw or "word" in raw:
                entries = [raw]

    timings: list[WordTiming] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        nested = entry.get("words")
        if isinstance(nested, list):
            for item in nested:
                timing = _word_timing_from_entry(item)
                if timing is not None:
                    timings.append(timing)
            continue
        timing = _word_timing_from_entry(entry)
        if timing is not None:
            timings.append(timing)
    return tuple(timings)


# ---------------------------------------------------------------------------
# 限流闸门（RPM 令牌桶 + 命中限流后冷却降速）
# ---------------------------------------------------------------------------


class _RateLimiter:
    """进程内 RPM 闸门：acquire 等到允许发起的时刻；penalize 冷却降速。"""

    def __init__(
        self,
        rpm: int,
        *,
        min_rpm: int = 5,
        cooldown_s: float = 90.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rpm = max(1, int(rpm))
        self._min_rpm = max(1, int(min_rpm))
        self._cooldown_s = float(cooldown_s)
        self._sleep = sleep
        self._clock = clock
        self._next_slot = 0.0
        self._cooldown_until = 0.0

    @property
    def rpm(self) -> int:
        if self._clock() < self._cooldown_until:
            return self._min_rpm
        return self._rpm

    def cooldown_remaining(self) -> float:
        return max(0.0, self._cooldown_until - self._clock())

    async def acquire(self) -> None:
        interval = 60.0 / self.rpm
        wait = self._next_slot + interval - self._clock()
        if wait > 0:
            await self._sleep(wait)
        self._next_slot = max(self._next_slot + interval, self._clock())

    def penalize(self) -> None:
        self._cooldown_until = self._clock() + self._cooldown_s

    def on_success(self) -> None:
        return None


class MiniMaxTTS:
    """MiniMax Speech 2.8 合成器（``speech-2.8-hd``）。"""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        group_id: str | None = None,
        model: str = DEFAULT_MODEL,
        voice: str = DEFAULT_VOICE,
        timeout_s: float = 120.0,
        max_retries: int = 3,
        retry_backoff_s: float = 1.0,
        rate_limit_rpm: int = 20,
        rate_limit_min_rpm: int = 5,
        rate_limit_cooldown_s: float = 90.0,
        env: dict[str, str] | None = None,
        api_key_env: str = DEFAULT_API_KEY_ENV,
        group_id_env: str = DEFAULT_GROUP_ID_ENV,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api_key = api_key
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._group_id = group_id
        self._model = model
        self._voice = voice
        self._timeout_s = timeout_s
        self._max_retries = max_retries
        self._retry_backoff_s = retry_backoff_s
        self._env = env
        self._api_key_env = api_key_env
        self._group_id_env = group_id_env
        self._http_client = http_client
        self._sleep = sleep
        self._limiter = _RateLimiter(
            rate_limit_rpm,
            min_rpm=rate_limit_min_rpm,
            cooldown_s=rate_limit_cooldown_s,
            sleep=sleep,
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def voice(self) -> str:
        return self._voice

    @property
    def base_url(self) -> str:
        return self._base_url

    def _resolve_key(self) -> str:
        if self._api_key:
            return self._api_key.strip()
        import os

        env = self._env or os.environ
        key = env.get(self._api_key_env, "").strip() if isinstance(env, dict) else ""
        if not key and self._env is None:
            key = os.environ.get(self._api_key_env, "").strip()
        if not key:
            raise TTSError(f"缺少环境变量 {self._api_key_env}（MiniMax API Key）")
        return key

    def _resolve_group_id(self) -> str:
        if self._group_id:
            return str(self._group_id).strip()
        import os

        env = self._env or os.environ
        value = env.get(self._group_id_env, "") if isinstance(env, dict) else ""
        if not value and self._env is None:
            value = os.environ.get(self._group_id_env, "")
        return str(value).strip()

    def _endpoint(self) -> str:
        url = f"{self._base_url}/t2a_v2"
        group_id = self._resolve_group_id()
        if group_id:
            url = f"{url}?GroupId={group_id}"
        return url

    def _client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        return httpx.AsyncClient(timeout=self._timeout_s)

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
        """合成一句语音，返回 WAV 字节与字级时间戳。

        ``emotion`` 为离散枚举（优先于 instruction 关键词推断）；非法一律丢弃。
        ``emotion_instruction`` 是自然语言指令，映射成安全枚举后写入
        ``voice_setting.emotion``。``language`` 映射成 ``language_boost``。
        """
        if not text.strip():
            raise TTSRequestError("待合成文本为空")

        effective_voice = voice_id or self._voice
        voice_setting: dict[str, Any] = {
            "voice_id": effective_voice,
            "speed": round(max(0.5, min(2.0, float(speed))), 2),
            "vol": 1.0,
            "pitch": _clamp_pitch(pitch),
            "text_normalization": True,
        }
        effective_emotion = normalize_minimax_emotion(emotion)
        if effective_emotion is None:
            effective_emotion = _map_emotion(emotion_instruction)
        if effective_emotion:
            voice_setting["emotion"] = effective_emotion

        payload: dict[str, Any] = {
            "model": self._model,
            "text": text,
            "stream": False,
            "language_boost": _language_boost(language),
            "output_format": "hex",
            "voice_setting": voice_setting,
            "audio_setting": {
                "sample_rate": 32000,
                "bitrate": 128000,
                "format": "wav",
                "channel": 1,
            },
        }

        voice_modify: dict[str, Any] = {}
        effect = normalize_minimax_sound_effect(sound_effect)
        if effect:
            voice_modify["sound_effects"] = effect
        if voice_modify:
            payload["voice_modify"] = voice_modify

        if subtitle_enable:
            payload["subtitle_enable"] = True
            payload["subtitle_type"] = "word"

        headers = {
            "Authorization": f"Bearer {self._resolve_key()}",
            "Content-Type": "application/json",
        }
        client = self._client()
        url = self._endpoint()
        try:
            return await self._synthesize_with_retries(client, url, headers, payload, effective_voice)
        finally:
            if self._http_client is None:
                await client.aclose()

    async def _synthesize_with_retries(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        effective_voice: str,
    ) -> TTSResult:
        last_error: Exception | None = None
        rate_limited = False

        for attempt in range(self._max_retries + 1):
            await self._limiter.acquire()
            try:
                response = await client.post(url, headers=headers, json=payload)
            except httpx.TimeoutException as exc:
                last_error = TTSError(
                    f"MiniMax TTS 请求超时（第 {attempt + 1} 次，timeout={self._timeout_s}s）：{type(exc).__name__}"
                )
            except httpx.HTTPError as exc:
                last_error = TTSError(f"MiniMax TTS 请求失败（第 {attempt + 1} 次）：{type(exc).__name__}: {exc}")
            else:
                if response.status_code == 200:
                    data = self._parse_response(response)
                    base_resp = data.get("base_resp") or {}
                    try:
                        code = int(base_resp.get("status_code", 0) or 0)
                    except (TypeError, ValueError):
                        code = 0
                    if code == 0:
                        return await self._extract_audio(
                            client,
                            data,
                            effective_voice,
                            want_word_timings=bool(payload.get("subtitle_enable")),
                        )
                    message = str(base_resp.get("status_msg") or "").strip()
                    if code in RETRYABLE_CODES:
                        if code == RATE_LIMIT_CODE:
                            rate_limited = True
                            self._limiter.penalize()
                        last_error = TTSError(
                            f"MiniMax TTS 返回可重试错误码 {code}（第 {attempt + 1} 次）：{message or _brief(response.text)}"
                        )
                    elif code == 1004:
                        raise TTSAuthError(
                            _fatal_message(code, message or _brief(response.text), effective_voice)
                        )
                    else:
                        raise TTSRequestError(
                            _fatal_message(code, message or _brief(response.text), effective_voice)
                        )
                elif response.status_code in RETRYABLE_STATUS:
                    if response.status_code == 429:
                        rate_limited = True
                    last_error = TTSError(
                        f"MiniMax TTS 返回可重试状态码 {response.status_code}（第 {attempt + 1} 次）：{_brief(response.text)}"
                    )
                else:
                    raise TTSRequestError(
                        f"MiniMax TTS 请求被拒绝（HTTP {response.status_code}）：{_brief(response.text)}"
                    )

            if attempt < self._max_retries:
                delay = self._retry_backoff_s * (2**attempt)
                delay += random.uniform(0.0, max(0.1, delay * 0.3))
                if rate_limited:
                    delay += self._limiter.cooldown_remaining()
                await self._sleep(delay)

        if rate_limited:
            raise TTSRateLimitError(f"MiniMax TTS 限流重试耗尽：{last_error}")
        raise TTSError(f"MiniMax TTS 重试耗尽：{last_error}")

    def _parse_response(self, response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise TTSResponseError(f"MiniMax TTS 响应不是合法 JSON：{_brief(response.text)}") from exc
        if not isinstance(data, dict):
            raise TTSResponseError(f"MiniMax TTS 响应结构异常：{_brief(response.text)}")
        return data

    async def _extract_audio(
        self,
        client: httpx.AsyncClient,
        data: dict[str, Any],
        voice: str,
        *,
        want_word_timings: bool = False,
    ) -> TTSResult:
        raw = _locate_audio_payload(data)
        if not raw:
            raise TTSResponseError(f"MiniMax TTS 响应里没有音频：{_brief(str(data))}")
        word_timings: tuple[WordTiming, ...] = ()
        if want_word_timings:
            word_timings = await self._fetch_word_timings(client, data)
        if raw.startswith("http"):
            download = await client.get(raw)
            if download.status_code != 200:
                raise TTSRequestError(
                    f"下载 MiniMax TTS 音频失败（HTTP {download.status_code}）：{_brief(download.text)}"
                )
            audio = download.content
        else:
            try:
                audio = bytes.fromhex(raw)
            except ValueError as exc:
                raise TTSResponseError(f"MiniMax TTS 音频 hex 解码失败：{_brief(raw)}") from exc
        sample_rate = _locate_sample_rate(data)
        return TTSResult(
            audio_bytes=audio,
            sample_rate=sample_rate,
            audio_format="wav",
            duration_ms=wav_duration_ms(audio, sample_rate),
            word_timings=word_timings,
            voice_id=voice,
            model=self._model,
        )

    async def _fetch_word_timings(
        self,
        client: httpx.AsyncClient,
        data: dict[str, Any],
    ) -> tuple[WordTiming, ...]:
        """下载并解析字级字幕时间戳；任何失败只告警并回退空元组。"""
        inner = data.get("data")
        subtitle_url = ""
        if isinstance(inner, dict):
            subtitle_url = str(inner.get("subtitle_file") or "").strip()
        if not subtitle_url:
            subtitle_url = str(data.get("subtitle_file") or "").strip()
        if not subtitle_url.startswith("http"):
            return ()
        try:
            response = await client.get(subtitle_url)
        except Exception as exc:  # noqa: BLE001 - 字幕失败绝不影响主合成
            logger.warning("MiniMax TTS 字级字幕下载失败（忽略）：%s", exc)
            return ()
        if response.status_code != 200:
            logger.warning("MiniMax TTS 字级字幕下载失败（HTTP %s，忽略）", response.status_code)
            return ()
        try:
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - 字幕解析失败绝不影响主合成
            logger.warning("MiniMax TTS 字级字幕解析失败（忽略）：%s", exc)
            return ()
        try:
            return parse_minimax_subtitles(payload)
        except Exception as exc:  # noqa: BLE001 - 兜底，绝不影响主合成
            logger.warning("MiniMax TTS 字级字幕结构异常（忽略）：%s", exc)
            return ()
