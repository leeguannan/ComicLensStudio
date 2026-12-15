"""Global content-addressed multi-voice TTS scheduling engine (ComicLens M3-T3).

Ported and slimmed from ``Webtoon2Video/backend/src/stages/s5_tts.py`` with the
dual-plane upgrades required by ComicLens:

1. **Global cache**: ``series_root / "_global_cache" / "tts" / {fp}.wav`` —
   fingerprints cover every voice-relevant input via
   ``schemas.compute_tts_cache_fingerprint``, so project B reuses project A's
   takes across the same series at zero cost.
2. **Multi-voice routing** under the ``1 Beat = 1 Speaker`` rule:
   ``commentary`` beats use the narrator voice; ``clip_dialogue`` beats resolve
   the speaker through the ``CharacterRegistry`` and fall back to a stable
   hash over a built-in MiniMax voice pool so the same character keeps one
   voice across the whole film.
3. **Dual-text isolation**: pronunciation overrides and inline ``[sfx:key]``
   stripping only ever touch ``tts_text``; ``narration_text`` is never rewritten.
4. **Real-duration compliance refresh**: after synthesis the actual WAV
   durations flow back into ``ComplianceGuard.evaluate`` and the report is
   re-saved with ``duration_source="actual_tts"``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, TTSConfig, load_config
from ..core.io_utils import write_bytes_atomic, write_json_atomic
from ..core.schemas import (
    CharacterRegistry,
    CharacterVoiceEntry,
    ProjectScript,
    ScriptBeat,
    compute_tts_cache_fingerprint,
)
from ..providers.tts_base import TTSClient, TTSResult
from ..providers.tts_minimax import (
    DEFAULT_MODEL,
    DEFAULT_VOICE,
    MINIMAX_FEMALE_VOICE_IDS,
    MINIMAX_MALE_VOICE_IDS,
    MINIMAX_NARRATOR_VOICE_IDS,
    MiniMaxTTS,
    wav_duration_ms,
)
from .compliance import ComplianceGuard
from .project_store import (
    load_compliance_report,
    load_project,
    load_script,
    save_compliance_report,
)

__all__ = [
    "TTSManifest",
    "TTSAudioEntry",
    "SfxAnchor",
    "load_character_registry",
    "save_character_registry",
    "resolve_voice_id",
    "resolve_voice_pitch",
    "build_sfx_anchors",
    "strip_inline_sfx",
    "split_inline_sfx",
    "estimate_sfx_offset_ms",
    "apply_pronunciation_overrides",
    "synthesize_project_tts",
]

TTS_CACHE_RELDIR = "_global_cache/tts"
CHARACTERS_RELPATH = "corpus/characters.json"

#: ``[sfx:key]`` 标签连同紧邻横向空白一起匹配（移植自旧仓 Patch v4.55：
#: 只剥标签会留下空隙，MiniMax 会把空格念成约 100ms 停顿）。
_INLINE_SFX_WITH_GAPS_RE = re.compile(
    r"([ \t\u3000]*)(?:\[\s*sfx\s*:\s*[a-zA-Z0-9_\-]+\s*\][ \t\u3000]*)+"
)
_SFX_TAG_RE = re.compile(r"\[\s*sfx\s*:\s*([a-zA-Z0-9_\-]+)\s*\]")


@dataclass(frozen=True)
class SfxAnchor:
    """一条内联音效在单拍内的相对落点（毫秒，相对该拍音频起点）。"""

    sfx_key: str
    offset_ms: int


@dataclass
class TTSAudioEntry:
    """单拍合成结果（时间轴组装的输入）。"""

    beat_id: str
    fingerprint: str
    wav_relpath: str
    duration_ms: int
    voice_id: str
    sfx_anchors: list[SfxAnchor] = field(default_factory=list)
    cache_hit: bool = False


@dataclass
class TTSManifest:
    """一次 ``synthesize_project_tts`` 的完整产出清单。"""

    project_id: str
    script_content_hash: str
    cache_dir: Path
    entries: list[TTSAudioEntry] = field(default_factory=list)
    actual_durations_ms: dict[str, int] = field(default_factory=dict)
    cache_hits: int = 0
    cache_misses: int = 0

    @property
    def total_duration_ms(self) -> int:
        return sum(entry.duration_ms for entry in self.entries)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 角色注册表
# ---------------------------------------------------------------------------


def load_character_registry(series_root: Path | str, *, series_id: str = "unknown") -> CharacterRegistry:
    """读取 ``corpus/characters.json``；缺失时返回空注册表（绝不抛错）。"""
    path = Path(series_root) / CHARACTERS_RELPATH
    if not path.is_file():
        return CharacterRegistry(series_id=series_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return CharacterRegistry.model_validate(data)
    except (OSError, ValueError, TypeError):
        return CharacterRegistry(series_id=series_id)


def save_character_registry(series_root: Path | str, registry: CharacterRegistry) -> Path:
    """原子写入角色注册表（相对路径口径，无绝对路径落盘）。"""
    path = Path(series_root) / CHARACTERS_RELPATH
    return write_json_atomic(path, registry.model_dump(mode="json"))


def _stable_voice_for(speaker: str, gender: str) -> str:
    """按 speaker 名做稳定哈希，从内置 MiniMax 中文音色池确定性分配。"""
    if gender == "male":
        pool = MINIMAX_MALE_VOICE_IDS
    elif gender == "female":
        pool = MINIMAX_FEMALE_VOICE_IDS
    else:
        pool = MINIMAX_NARRATOR_VOICE_IDS
    if not pool:
        pool = (DEFAULT_VOICE,)
    digest = hashlib.sha256(f"comiclens:voice:{speaker}".encode("utf-8")).hexdigest()
    index = int(digest[:8], 16) % len(pool)
    return pool[index]


def resolve_voice_pitch(beat: ScriptBeat, registry: CharacterRegistry) -> int:
    """按音色路由读取角色默认音高（旁白 / 未注册角色为 0）。"""
    if beat.track == "commentary":
        return 0
    entry = _match_character(beat, registry)
    return int(entry.default_pitch) if entry is not None else 0


def _match_character(beat: ScriptBeat, registry: CharacterRegistry) -> CharacterVoiceEntry | None:
    for entry in registry.characters:
        if entry.canonical_name == beat.speaker or beat.speaker in entry.aliases:
            return entry
    return None


def resolve_voice_id(beat: ScriptBeat, registry: CharacterRegistry) -> str:
    """``1 Beat = 1 Speaker`` 的多音色路由。

    - ``commentary`` → 旁白音色；
    - ``clip_dialogue`` → 先查注册表（canonical_name / aliases），命中且已配置
      ``voice_id`` 则用之；否则按角色 gender 从内置音色池稳定哈希分配。
    """
    if beat.track == "commentary":
        return registry.narrator_voice_id or DEFAULT_VOICE
    for entry in registry.characters:
        if entry.canonical_name == beat.speaker or beat.speaker in entry.aliases:
            if entry.voice_id:
                return entry.voice_id
            return _stable_voice_for(beat.speaker, entry.gender)
    return _stable_voice_for(beat.speaker, "unknown")


# ---------------------------------------------------------------------------
# 双文本隔离：只动送音文本
# ---------------------------------------------------------------------------


def apply_pronunciation_overrides(text: str, overrides: Mapping[str, str] | None) -> str:
    """把读音覆盖替换进送音文本（长键优先，避免短键吃掉长键）。"""
    if not text or not overrides:
        return text
    for key in sorted(overrides, key=len, reverse=True):
        if key and key in text:
            text = text.replace(key, overrides[key])
    return text


def strip_inline_sfx(text: str) -> str:
    """剥掉 ``[sfx:key]`` 标签及残余空白（两侧都是 ASCII 字母/数字时保留一个空格）。"""
    if not text:
        return text

    def _repl(match: re.Match[str]) -> str:
        left = text[match.start() - 1] if match.start() > 0 else ""
        right = text[match.end()] if match.end() < len(text) else ""
        if not left or not right:
            return ""
        both_ascii_word = left.isascii() and left.isalnum() and right.isascii() and right.isalnum()
        if both_ascii_word and any(c in match.group(0) for c in " \t\u3000"):
            return " "
        return ""

    return _INLINE_SFX_WITH_GAPS_RE.sub(_repl, text).strip()


@dataclass(frozen=True)
class _SfxPart:
    """送音文本按 ``[sfx:key]`` 切开后的一段（text / sfx 交替）。"""

    kind: str
    text: str


def split_inline_sfx(text: str) -> list[_SfxPart]:
    """把送音文本切成「文字段 / 音效段」交替序列（音效段 text 存键名）。"""
    if not text:
        return []
    parts: list[_SfxPart] = []
    cursor = 0
    for match in _SFX_TAG_RE.finditer(text):
        if match.start() > cursor:
            chunk = text[cursor : match.start()].strip()
            if chunk:
                parts.append(_SfxPart(kind="text", text=chunk))
        parts.append(_SfxPart(kind="sfx", text=match.group(1)))
        cursor = match.end()
    if cursor < len(text):
        chunk = text[cursor:].strip()
        if chunk:
            parts.append(_SfxPart(kind="text", text=chunk))
    return parts


def _speakable_chars(text: str) -> int:
    """可发音字符数（汉字 / 字母 / 数字；忽略空白与标点）。"""
    return sum(1 for ch in text if not ch.isspace() and not ch.isascii() is False or True)


def estimate_sfx_offset_ms(
    parts: Sequence[_SfxPart],
    *,
    duration_ms: int,
    word_timings: tuple[Any, ...] | None = None,
    sfx_part_index: int | None = None,
) -> int:
    """第 ``sfx_part_index`` 个音效片段在单拍内的相对偏移（毫秒）。

    偏移由「该音效之前已说出的文本字符数」决定，落在 ``[0, duration_ms]`` 内。
    有 ``word_timings`` 时按字级时间窗口插值定位；否则按字符占比线性估算。
    ``sfx_part_index`` 缺省时取第一个音效片段（向后兼容），多音效场景必须传入
    当前片段在 ``parts`` 中的真实索引，才能让句首 / 句尾音效落点严格递增。
    """
    duration = max(1, int(duration_ms))
    sfx_positions = [index for index, part in enumerate(parts) if part.kind == "sfx"]
    if not sfx_positions:
        return 0
    position = sfx_positions[0] if sfx_part_index is None else int(sfx_part_index)
    if position < 0 or position >= len(parts) or parts[position].kind != "sfx":
        position = sfx_positions[0]

    total_chars = sum(len(part.text) for part in parts if part.kind == "text")
    if total_chars <= 0:
        return 0
    chars_before = sum(len(part.text) for part in parts[:position] if part.kind == "text")
    if chars_before >= total_chars:
        return duration
    if word_timings:
        # 把「文本字符进度」等比映射到字级时间窗口上：总字级字符 / 总文本字符。
        timing_chars = sum(max(1, len(getattr(t, "text", "") or "")) for t in word_timings)
        if timing_chars > 0:
            target = chars_before * timing_chars / total_chars
            covered = 0.0
            last_end = 0
            for timing in word_timings:
                start_ms = int(getattr(timing, "start_ms", 0))
                end_ms = int(getattr(timing, "end_ms", start_ms))
                width = max(1, len(getattr(timing, "text", "") or ""))
                if target <= covered + width:
                    fraction = (target - covered) / width
                    offset = start_ms + round(fraction * max(0, end_ms - start_ms))
                    return max(0, min(duration, offset))
                covered += width
                last_end = end_ms
            return max(0, min(duration, last_end))
    return max(0, min(duration, int(round(chars_before / total_chars * duration))))


def build_sfx_anchors(
    parts: Sequence[_SfxPart],
    *,
    duration_ms: int,
    word_timings: Sequence[Any] | None = None,
) -> list[SfxAnchor]:
    """按当前拍自己的 ``sfx_parts`` 动态计算全部内联音效锚点。"""
    anchors: list[SfxAnchor] = []
    for index, part in enumerate(parts):
        if part.kind != "sfx":
            continue
        offset = estimate_sfx_offset_ms(
            parts,
            duration_ms=duration_ms,
            word_timings=tuple(word_timings) if word_timings else None,
            sfx_part_index=index,
        )
        anchors.append(SfxAnchor(sfx_key=part.text, offset_ms=offset))
    return anchors


def _serialize_word_timings(word_timings: Sequence[Any] | None) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for timing in word_timings or ():
        serialized.append(
            {
                "text": str(getattr(timing, "text", "") or ""),
                "start_ms": int(getattr(timing, "start_ms", 0)),
                "end_ms": int(getattr(timing, "end_ms", 0)),
            }
        )
    return serialized


# ---------------------------------------------------------------------------
# 调度主流程
# ---------------------------------------------------------------------------


def _meta_payload(
    *,
    fingerprint: str,
    beat_id: str,
    voice_id: str,
    model: str,
    language: str,
    emotion: str,
    emotion_instruction: str,
    sound_effect: str,
    speed: float,
    synth_text: str,
    duration_ms: int,
    word_timings: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "fingerprint": fingerprint,
        "beat_id": beat_id,
        "voice_id": voice_id,
        "model": model,
        "language": language,
        "emotion": emotion,
        "emotion_instruction": emotion_instruction,
        "sound_effect": sound_effect,
        "speed": speed,
        "synth_text": synth_text,
        "duration_ms": duration_ms,
        # 只缓存与文本内容绑定的事实（时长 / 字级时间戳），音效锚点由调用方
        # 按自己当前拍的 sfx_parts 动态计算，绝不跨项目复用。
        "word_timings": word_timings,
        "created_at": _utc_now_iso(),
    }


def _resolve_tts_config(config: AppConfig | TTSConfig | None) -> TTSConfig:
    if isinstance(config, TTSConfig):
        return config
    if isinstance(config, AppConfig):
        return config.tts
    try:
        return load_config().tts
    except (OSError, ValueError, TypeError):
        return TTSConfig()


def _read_meta(cache_path: Path) -> dict[str, Any] | None:
    meta_path = cache_path.with_suffix(".meta.json")
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


async def synthesize_project_tts(
    series_root: Path | str,
    project_id: str,
    *,
    client: TTSClient | None = None,
    force: bool = False,
    registry: CharacterRegistry | None = None,
    config: AppConfig | TTSConfig | None = None,
) -> TTSManifest:
    """合成整部项目剧本：全局缓存 → 多音色路由 → 合规时长回流。

    ``client`` 缺省构造真实 ``MiniMaxTTS``；测试可注入 Mock 客户端。
    缓存键覆盖 model / voice_id / language / tts_text / emotion /
    emotion_instruction / sound_effect / speed / pitch；model / language 来自
    ``AppConfig.tts``，pitch 来自角色注册表的 ``default_pitch``。
    """
    root = Path(series_root).expanduser().resolve()
    project = load_project(root, project_id)
    script = load_script(root, project_id)
    active_registry = registry or load_character_registry(root, series_id=project.series_id)
    tts_cfg = _resolve_tts_config(config)
    synth_client = client or MiniMaxTTS(model=tts_cfg.model)

    cache_dir = root / TTS_CACHE_RELDIR
    cache_dir.mkdir(parents=True, exist_ok=True)

    entries: list[TTSAudioEntry] = []
    actual_durations: dict[str, int] = {}
    hits = misses = 0

    for beat in script.beats:
        voice_id = resolve_voice_id(beat, active_registry)
        pitch = resolve_voice_pitch(beat, active_registry)
        spoken = apply_pronunciation_overrides(beat.tts_text, active_registry.pronunciation_overrides)
        synth_text = strip_inline_sfx(spoken)
        fingerprint = compute_tts_cache_fingerprint(
            model=tts_cfg.model,
            voice_id=voice_id,
            tts_text=synth_text,
            emotion=beat.emotion,
            emotion_instruction=beat.emotion_instruction,
            sound_effect=beat.sound_effect,
            speed=beat.speed,
            pitch=pitch,
            language=tts_cfg.language,
        )
        cache_path = cache_dir / f"{fingerprint}.wav"

        sfx_parts = split_inline_sfx(spoken)

        if not force and cache_path.is_file():
            meta = _read_meta(cache_path)
            if meta is not None:
                try:
                    duration_ms = int(meta.get("duration_ms") or wav_duration_ms(cache_path.read_bytes(), 32000))
                except (OSError, ValueError, TypeError):
                    duration_ms = wav_duration_ms(cache_path.read_bytes(), 32000)
                cached_timings = meta.get("word_timings") or []
                anchors = build_sfx_anchors(
                    sfx_parts, duration_ms=duration_ms, word_timings=cached_timings
                )
                entries.append(
                    TTSAudioEntry(
                        beat_id=beat.beat_id,
                        fingerprint=fingerprint,
                        wav_relpath=f"{TTS_CACHE_RELDIR}/{fingerprint}.wav",
                        duration_ms=duration_ms,
                        voice_id=str(meta.get("voice_id") or voice_id),
                        sfx_anchors=anchors,
                        cache_hit=True,
                    )
                )
                actual_durations[beat.beat_id] = duration_ms
                hits += 1
                continue
        misses += 1

        result: TTSResult = await synth_client.synthesize(
            synth_text,
            voice_id=voice_id,
            emotion=beat.emotion,
            emotion_instruction=beat.emotion_instruction,
            language=tts_cfg.language,
            sound_effect=beat.sound_effect,
            speed=beat.speed,
            pitch=pitch,
            subtitle_enable=True,
        )
        write_bytes_atomic(cache_path, result.audio_bytes)
        duration_ms = result.duration_ms or wav_duration_ms(result.audio_bytes, result.sample_rate)
        anchors = build_sfx_anchors(
            sfx_parts, duration_ms=duration_ms, word_timings=result.word_timings
        )
        meta_payload = _meta_payload(
            fingerprint=fingerprint,
            beat_id=beat.beat_id,
            voice_id=voice_id,
            model=tts_cfg.model,
            language=tts_cfg.language,
            emotion=beat.emotion,
            emotion_instruction=beat.emotion_instruction,
            sound_effect=beat.sound_effect,
            speed=beat.speed,
            synth_text=synth_text,
            duration_ms=duration_ms,
            word_timings=_serialize_word_timings(result.word_timings),
        )
        write_json_atomic(cache_path.with_suffix(".meta.json"), meta_payload)
        entries.append(
            TTSAudioEntry(
                beat_id=beat.beat_id,
                fingerprint=fingerprint,
                wav_relpath=f"{TTS_CACHE_RELDIR}/{fingerprint}.wav",
                duration_ms=duration_ms,
                voice_id=voice_id,
                sfx_anchors=anchors,
                cache_hit=False,
            )
        )
        actual_durations[beat.beat_id] = duration_ms

    manifest = TTSManifest(
        project_id=project_id,
        script_content_hash=script.script_content_hash,
        cache_dir=cache_dir,
        entries=entries,
        actual_durations_ms=actual_durations,
        cache_hits=hits,
        cache_misses=misses,
    )

    _refresh_compliance_report(root, project, script, manifest)
    return manifest


def _refresh_compliance_report(
    series_root: Path,
    project: Any,
    script: ProjectScript,
    manifest: TTSManifest,
) -> None:
    """真实时长回流合规复算；保留合法人工放行或全绿时清除。"""
    guard = ComplianceGuard(series_root, project)
    report = guard.evaluate(script, actual_durations_ms=manifest.actual_durations_ms)
    report.duration_source = "actual_tts"

    if not report.all_passed:
        previous = None
        try:
            previous = load_compliance_report(series_root, script.project_id)
        except FileNotFoundError:
            previous = None
        if (
            previous is not None
            and previous.manual_override
            and previous.script_content_hash == script.script_content_hash
        ):
            report.manual_override = True
            report.override_reason = previous.override_reason
    save_compliance_report(series_root, script.project_id, report)


def run_synthesize_project_tts(*args: Any, **kwargs: Any) -> TTSManifest:
    """同步入口（CLI 用）：内部跑一次事件循环。"""
    return asyncio.run(synthesize_project_tts(*args, **kwargs))
