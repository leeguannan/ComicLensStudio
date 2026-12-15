"""M3-T2: MiniMax Speech 2.8 TTS client (respx-mocked, zero real network)."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import wave

import httpx
import pytest
import respx

from comiclens.providers.tts_base import (
    TTSAuthError,
    TTSRateLimitError,
    TTSRequestError,
    TTSResponseError,
    TTSError,
)
from comiclens.providers.tts_minimax import (
    DEFAULT_VOICE,
    MINIMAX_EMOTION_WHITELIST,
    MINIMAX_SOUND_EFFECT_WHITELIST,
    MINIMAX_VOICE_IDS,
    MiniMaxTTS,
    _RateLimiter,
    normalize_minimax_emotion,
    normalize_minimax_sound_effect,
    parse_minimax_subtitles,
    wav_duration_ms,
)

URL = "https://api.minimaxi.com/v1/t2a_v2"


async def _no_sleep(_delay: float) -> None:
    return None


def _wav_bytes(duration_s: float = 0.5, sample_rate: int = 32000) -> bytes:
    frames = b"\x00\x01" * int(sample_rate * duration_s)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(frames)
    return buffer.getvalue()


def _ok_body(audio: bytes | None = None, sample_rate: int = 32000) -> dict:
    payload: dict = {
        "data": {"audio": audio.hex() if audio else ""},
        "extra_info": {"audio_sample_rate": sample_rate},
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }
    return payload


def _client(**overrides: object) -> MiniMaxTTS:
    kwargs: dict = {
        "api_key": "test-key",
        "sleep": _no_sleep,
        "rate_limit_cooldown_s": 0.0,
    }
    kwargs.update(overrides)
    return MiniMaxTTS(**kwargs)  # type: ignore[arg-type]


def test_hex_wav_decoded_and_duration_from_header() -> None:
    wav = _wav_bytes(duration_s=0.5)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).respond(200, json=_ok_body(wav))
        result = asyncio.run(_client().synthesize("第一句话", voice_id=DEFAULT_VOICE))

    assert result.audio_bytes[:4] == b"RIFF"
    assert result.audio_format == "wav"
    assert result.sample_rate == 32000
    assert result.duration_ms == 500
    assert result.voice_id == DEFAULT_VOICE
    assert result.model == "speech-2.8-hd"


def test_word_timings_parsed_from_subtitle_download() -> None:
    wav = _wav_bytes(duration_s=0.2)
    subtitle_payload = {
        "words": [
            {"text": "你", "time_begin": 0.0, "time_end": 120.0},
            {"text": "好", "time_begin": 120.0, "time_end": 260.0},
        ]
    }
    captured: list[httpx.Request] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path.endswith("/t2a_v2"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "audio": wav.hex(),
                        "subtitle_file": "https://api.minimaxi.com/subtitle.json",
                    },
                    "extra_info": {"audio_sample_rate": 32000},
                    "base_resp": {"status_code": 0},
                },
            )
        return httpx.Response(200, json=subtitle_payload)

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.minimaxi.com/subtitle.json").mock(side_effect=side_effect)
        mock.post(URL).mock(side_effect=side_effect)
        result = asyncio.run(
            _client().synthesize("你好", voice_id=DEFAULT_VOICE, subtitle_enable=True)
        )

    assert len(result.word_timings) == 2
    assert result.word_timings[0].text == "你"
    assert result.word_timings[0].start_ms == 0
    assert result.word_timings[0].end_ms == 120
    assert result.word_timings[1].end_ms == 260


def test_subtitle_fetch_failure_degrades_to_empty_timings() -> None:
    wav = _wav_bytes(duration_s=0.1)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).respond(
            200,
            json={
                "data": {"audio": wav.hex(), "subtitle_file": "https://example.test/x.json"},
                "extra_info": {"audio_sample_rate": 32000},
                "base_resp": {"status_code": 0},
            },
        )
        mock.get("https://example.test/x.json").respond(500)
        result = asyncio.run(
            _client().synthesize("测试", voice_id=DEFAULT_VOICE, subtitle_enable=True)
        )

    assert result.word_timings == ()


def test_retry_on_429_then_success() -> None:
    wav = _wav_bytes(duration_s=0.1)
    calls = {"n": 0}

    def side_effect(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        result = asyncio.run(_client().synthesize("限流后成功", voice_id=DEFAULT_VOICE))

    assert calls["n"] == 2
    assert result.duration_ms == 100


def test_retryable_code_1002_retries_then_succeeds() -> None:
    wav = _wav_bytes(duration_s=0.1)
    calls = {"n": 0}

    def side_effect(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200,
                json={"base_resp": {"status_code": 1002, "status_msg": "rate limit"}},
            )
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        result = asyncio.run(_client().synthesize("错误码限流", voice_id=DEFAULT_VOICE))

    assert calls["n"] == 2
    assert result.duration_ms == 100


def test_fatal_code_2054_raises_request_error() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).respond(
            200,
            json={"base_resp": {"status_code": 2054, "status_msg": "voice id not exist"}},
        )
        with pytest.raises(TTSRequestError, match="voice_id 不存在"):
            asyncio.run(_client().synthesize("未知音色", voice_id="no-such-voice"))


def test_auth_error_1004_raises_auth_error() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).respond(
            200,
            json={"base_resp": {"status_code": 1004, "status_msg": "invalid api key"}},
        )
        with pytest.raises(TTSAuthError, match="鉴权失败"):
            asyncio.run(_client().synthesize("鉴权失败", voice_id=DEFAULT_VOICE))


def test_retry_exhaustion_raises_rate_limit_error() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).respond(429, text="still limited")
        with pytest.raises(TTSRateLimitError, match="限流"):
            asyncio.run(_client(max_retries=1).synthesize("一直限流", voice_id=DEFAULT_VOICE))


def test_missing_api_key_raises() -> None:
    client = MiniMaxTTS(api_key="", sleep=_no_sleep)
    with pytest.raises(TTSError, match="MINIMAX_API_KEY"):
        asyncio.run(client.synthesize("无密钥", voice_id=DEFAULT_VOICE))


def test_explicit_emotion_wins_over_instruction() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[dict] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client().synthesize(
                "带情绪的句子",
                voice_id=DEFAULT_VOICE,
                emotion="angry",
                emotion_instruction="温柔地说",
            )
        )

    voice_setting = seen[0]["voice_setting"]
    assert voice_setting["emotion"] == "angry"
    assert voice_setting["voice_id"] == DEFAULT_VOICE
    assert voice_setting["speed"] == 1.0
    assert voice_setting["pitch"] == 0
    assert voice_setting["text_normalization"] is True


def test_instruction_maps_to_safe_emotion_enum() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[dict] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client().synthesize(
                "愤怒地咆哮",
                voice_id=DEFAULT_VOICE,
                emotion="rage",
                emotion_instruction="他愤怒地咆哮起来",
            )
        )

    assert seen[0]["voice_setting"]["emotion"] == "angry"


def test_unmapped_instruction_drops_emotion_field() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[dict] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client().synthesize(
                "平常一句",
                voice_id=DEFAULT_VOICE,
                emotion="bogus",
                emotion_instruction="随便说说",
            )
        )

    assert "emotion" not in seen[0]["voice_setting"]


def test_sound_effect_whitelist_passed_through() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[dict] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client().synthesize(
                "带声场的句子", voice_id=DEFAULT_VOICE, sound_effect="spacious_echo"
            )
        )

    assert seen[0]["voice_modify"]["sound_effects"] == "spacious_echo"


def test_illegal_sound_effect_dropped() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[dict] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client().synthesize("非法声场", voice_id=DEFAULT_VOICE, sound_effect="hall-reverb")
        )

    assert "voice_modify" not in seen[0]


def test_pitch_clamped_and_speed_ranged() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[dict] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client().synthesize(
                "参数夹紧", voice_id=DEFAULT_VOICE, speed=9.0, pitch=99
            )
        )

    voice_setting = seen[0]["voice_setting"]
    assert voice_setting["speed"] == 2.0
    assert voice_setting["pitch"] == 12


def test_empty_text_rejected_before_network() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).respond(200, json=_ok_body())
        with pytest.raises(TTSRequestError, match="为空"):
            asyncio.run(_client().synthesize("   ", voice_id=DEFAULT_VOICE))


def test_group_id_appended_to_endpoint() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[httpx.Request] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client(group_id="group-42").synthesize("带组ID", voice_id=DEFAULT_VOICE)
        )

    assert seen[0].url.params["GroupId"] == "group-42"


def test_language_boost_mapping() -> None:
    wav = _wav_bytes(duration_s=0.1)
    seen: list[dict] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            _client().synthesize("语言增益", voice_id=DEFAULT_VOICE, language="ja-JP")
        )

    assert seen[0]["language_boost"] == "Japanese"


def test_parse_minimax_subtitles_tolerates_shapes() -> None:
    flat = parse_minimax_subtitles(
        [
            {"text": "A", "time_begin": 0, "time_end": 10},
            {"word": "B", "begin_time": 10, "end_time": 20},
            {"text": "", "time_begin": 0, "time_end": 5},
            {"text": "C", "time_begin": 20, "time_end": 15},
        ]
    )
    assert [t.text for t in flat] == ["A", "B"]

    nested = parse_minimax_subtitles(
        {"words": [{"text": "字", "time_begin": 0, "time_end": 30}]}
    )
    assert len(nested) == 1 and nested[0].text == "字"

    assert parse_minimax_subtitles(None) == ()
    assert parse_minimax_subtitles({"unknown": 1}) == ()


def test_normalize_helpers_whitelist() -> None:
    assert normalize_minimax_emotion("HAPPY") == "happy"
    assert normalize_minimax_emotion("rage") is None
    assert normalize_minimax_emotion("") is None
    assert normalize_minimax_sound_effect("lofi_telephone") == "lofi_telephone"
    assert normalize_minimax_sound_effect("reverb") is None
    assert "fluent" in MINIMAX_EMOTION_WHITELIST
    assert "robotic" in MINIMAX_SOUND_EFFECT_WHITELIST


def test_wav_duration_ms_fallback_without_header() -> None:
    assert wav_duration_ms(b"\x00" * 640, 32000) == 10
    assert wav_duration_ms(b"", 32000) == 1


def test_voice_catalog_is_real_system_voices() -> None:
    assert DEFAULT_VOICE in MINIMAX_VOICE_IDS
    assert len(MINIMAX_VOICE_IDS) >= 50
    assert all("(" not in vid or vid.startswith("Chinese") for vid in MINIMAX_VOICE_IDS)


def test_rate_limiter_penalize_cools_down() -> None:
    limiter = _RateLimiter(rpm=20, min_rpm=5, cooldown_s=60.0)
    assert limiter.rpm == 20
    limiter.penalize()
    assert limiter.rpm == 5
    assert limiter.cooldown_remaining() > 0


def test_group_id_resolved_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINIMAX_GROUP_ID", "env-group")
    wav = _wav_bytes(duration_s=0.1)
    seen: list[httpx.Request] = []

    def side_effect(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_ok_body(wav))

    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).mock(side_effect=side_effect)
        asyncio.run(
            MiniMaxTTS(api_key="test-key", sleep=_no_sleep).synthesize(
                "环境变量组", voice_id=DEFAULT_VOICE
            )
        )

    assert seen[0].url.params["GroupId"] == "env-group"


def test_non_json_response_raises_response_error() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.post(URL).respond(200, text="not json at all")
        with pytest.raises(TTSResponseError, match="合法 JSON"):
            asyncio.run(_client().synthesize("坏响应", voice_id=DEFAULT_VOICE))
