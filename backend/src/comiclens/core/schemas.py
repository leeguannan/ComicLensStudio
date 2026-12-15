"""Locked Pydantic v2 data contracts for ComicLens Studio.

Mirrors ``docs/SCHEMAS_CONTRACT.md`` (v1.0). Field names, types and defaults
must not be changed without an approved contract update.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from .normalize import has_control_tags, normalize_tts_text

__all__ = [
    "PANEL_KEY_RE",
    "make_panel_key",
    "parse_panel_key",
    "validate_relpath",
    "validate_panel_key",
    "SeriesCatalog",
    "EpisodeCatalogItem",
    "CharacterVoiceEntry",
    "CharacterRegistry",
    "PanelRecord",
    "EpisodePanelsManifest",
    "DialogueBubble",
    "PanelVisionRecord",
    "EpisodeVisionManifest",
    "ComplianceThresholds",
    "ProjectConfig",
    "HighlightClipRange",
    "AnalysisDimension",
    "EditorialPlan",
    "VisualDirective",
    "ScriptBeat",
    "ProjectScript",
    "ComplianceMetricResult",
    "ComplianceReport",
    "BgmSegment",
    "SfxPlacement",
    "TimelineBeatEntry",
    "RenderTimeline",
    "compute_tts_cache_fingerprint",
    "ProjectMode",
    "VisualCardKind",
]


PANEL_KEY_RE = re.compile(r"^ep\d{3,}:p_\d{3,}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def make_panel_key(episode_no: int, panel_index: int) -> str:
    """Build the global composite panel key ``epNNN:p_MMM``."""
    return f"ep{episode_no:03d}:p_{panel_index:03d}"


def parse_panel_key(key: str) -> tuple[int, int]:
    """Parse a panel key into ``(episode_no, panel_index)``."""
    if not isinstance(key, str) or not PANEL_KEY_RE.fullmatch(key):
        raise ValueError(f"非法全局分镜复合键：{key!r}（应形如 ep001:p_012）")
    episode_text, panel_text = key.split(":", 1)
    return int(episode_text[2:]), int(panel_text[2:])


def validate_panel_key(value: str) -> str:
    if not isinstance(value, str) or not PANEL_KEY_RE.fullmatch(value):
        raise ValueError(f"非法全局分镜复合键：{value!r}（应形如 ep001:p_012）")
    return value


def validate_relpath(value: str) -> str:
    """Reject absolute, home-relative, drive-relative and parent-traversal paths."""
    if value == "":
        return value
    if not isinstance(value, str):
        raise ValueError("路径字段必须是字符串")
    if value.startswith(("/", "\\", "~")) or _WINDOWS_DRIVE_RE.match(value):
        raise ValueError(f"路径必须是相对路径：{value!r}")
    if re.split(r"[/\\]", value).count(".."):
        raise ValueError(f"路径不得包含 .. 穿越段：{value!r}")
    return value


def _validate_source_locator(value: str) -> str:
    if value == "":
        return value
    if value.lower().startswith("file://"):
        raise ValueError("source_url 不得指向本机 file:// 路径")
    return validate_relpath(value)


PanelKeyStr = Annotated[str, AfterValidator(validate_panel_key)]
RelPathStr = Annotated[str, AfterValidator(validate_relpath)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EpisodeCatalogItem(_StrictModel):
    episode_no: int = Field(..., ge=1)
    title: str = ""
    source_url: str = ""
    published_date: str = ""
    is_locked: bool = False
    ingested_stages: list[Literal["s1_raw", "s2_panels", "s3_vision"]] = Field(default_factory=list)

    @field_validator("source_url")
    @classmethod
    def _source_url_relative(cls, value: str) -> str:
        return _validate_source_locator(value)


class SeriesCatalog(_StrictModel):
    schema_version: str = "1.0"
    series_id: str = Field(..., min_length=1)
    series_title: str = Field(..., min_length=1)
    source_platform: Literal["webtoon", "naver", "local", "other"] = "local"
    source_url: str = ""
    source_language: Literal["ko", "en", "ja", "zh", "other"] = "ko"
    episodes: list[EpisodeCatalogItem] = Field(default_factory=list)

    @field_validator("source_url")
    @classmethod
    def _source_url_relative(cls, value: str) -> str:
        return _validate_source_locator(value)


class CharacterVoiceEntry(_StrictModel):
    character_id: str = Field(..., min_length=1)
    canonical_name: str = Field(..., min_length=1)
    aliases: list[str] = Field(default_factory=list)
    gender: Literal["male", "female", "unknown"] = "unknown"
    visual_notes: str = ""
    voice_id: str = ""
    default_speed: float = Field(default=1.0, ge=0.5, le=2.0)
    default_pitch: int = Field(default=0, ge=-12, le=12)


class CharacterRegistry(_StrictModel):
    schema_version: str = "1.0"
    series_id: str
    narrator_voice_id: str = "Chinese (Mandarin)_Radio_Host"
    characters: list[CharacterVoiceEntry] = Field(default_factory=list)
    pronunciation_overrides: dict[str, str] = Field(default_factory=dict)


class PanelRecord(_StrictModel):
    panel_key: PanelKeyStr
    episode_no: int = Field(..., ge=1)
    panel_index: int = Field(..., ge=1)
    image_relpath: RelPathStr
    width: int = Field(..., gt=0)
    height: int = Field(..., gt=0)
    content_sha256: str = Field(..., min_length=64, max_length=64)
    is_blank: bool = False
    is_ultra_thin: bool = False
    is_blacklisted: bool = False

    @property
    def is_valid(self) -> bool:
        return not (self.is_blank or self.is_ultra_thin or self.is_blacklisted)

    @field_validator("content_sha256")
    @classmethod
    def _sha_lowercase_hex(cls, value: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("content_sha256 必须是 64 位小写十六进制")
        return value

    @model_validator(mode="after")
    def _key_matches_indices(self) -> PanelRecord:
        if self.panel_key != make_panel_key(self.episode_no, self.panel_index):
            raise ValueError("panel_key 与 episode_no / panel_index 不一致")
        return self


class EpisodePanelsManifest(_StrictModel):
    schema_version: str = "1.0"
    series_id: str
    episode_no: int = Field(..., ge=1)
    total_panels: int = Field(..., ge=0)
    valid_panel_count: int = Field(..., ge=0)
    panels: list[PanelRecord] = Field(default_factory=list)

    @model_validator(mode="after")
    def _counts_consistent(self) -> EpisodePanelsManifest:
        if self.total_panels != len(self.panels):
            raise ValueError("total_panels 与 panels 数量不一致")
        valid = sum(1 for panel in self.panels if panel.is_valid)
        if self.valid_panel_count != valid:
            raise ValueError("valid_panel_count 与有效格数量不一致")
        return self


class DialogueBubble(_StrictModel):
    speaker: str = "unknown"
    kind: Literal["dialogue", "thought", "narration_box", "sfx_text", "sign"] = "dialogue"
    original_text: str = ""
    translated_text: str = ""
    emotion: str = "neutral"
    bbox_norm: list[float] | None = None

    @field_validator("bbox_norm")
    @classmethod
    def _bbox_shape(cls, value: list[float] | None) -> list[float] | None:
        if value is not None and (len(value) != 4 or any(not (0.0 <= v <= 1.0) for v in value)):
            raise ValueError("bbox_norm 必须是 [x1, y1, x2, y2] 且各值位于 [0, 1]")
        return value


class PanelVisionRecord(_StrictModel):
    panel_key: PanelKeyStr
    content_sha256: str
    vision_model: str
    prompt_version: str
    scene_summary: str = ""
    characters_visible: list[str] = Field(default_factory=list)
    dramatic_score: int = Field(default=1, ge=1, le=5)
    key_focus_bbox: list[float] | None = None
    dialogues: list[DialogueBubble] = Field(default_factory=list)
    untranslated_warnings: list[str] = Field(default_factory=list)

    @field_validator("key_focus_bbox")
    @classmethod
    def _focus_bbox_shape(cls, value: list[float] | None) -> list[float] | None:
        if value is not None and (len(value) != 4 or any(not (0.0 <= v <= 1.0) for v in value)):
            raise ValueError("key_focus_bbox 必须是 [x1, y1, x2, y2] 且各值位于 [0, 1]")
        return value


class EpisodeVisionManifest(_StrictModel):
    schema_version: str = "1.0"
    series_id: str
    episode_no: int = Field(..., ge=1)
    vision_model: str
    prompt_version: str
    panels: list[PanelVisionRecord] = Field(default_factory=list)


ProjectMode = Literal["deep_commentary", "promo_hook"]
VisualCardKind = Literal["title_card", "annotation_zoom", "split_compare", "raw_panel"]


class ComplianceThresholds(_StrictModel):
    min_commentary_char_ratio: float = Field(default=0.70, ge=0.0, le=1.0)
    max_unique_panel_quote_ratio: float = Field(default=0.20, ge=0.0, le=1.0)
    max_consecutive_raw_panels: int = Field(default=6, ge=1)
    min_visual_card_duration_ratio: float = Field(default=0.45, ge=0.0, le=1.0)
    ending_spoiler_tail_ratio: float = Field(default=0.15, ge=0.0, le=0.5)


class ProjectConfig(_StrictModel):
    schema_version: str = "1.0"
    project_id: str = Field(..., min_length=1)
    series_id: str = Field(..., min_length=1)
    mode: ProjectMode = "deep_commentary"
    source_episodes: list[int] = Field(..., min_length=1)
    aspect_ratio: Literal["16:9"] = "16:9"
    target_duration_sec: tuple[int, int] = (360, 480)
    thresholds: ComplianceThresholds = Field(default_factory=ComplianceThresholds)
    created_at: str = ""

    @field_validator("source_episodes")
    @classmethod
    def _episode_list_normalized(cls, value: list[int]) -> list[int]:
        if any(episode < 1 for episode in value):
            raise ValueError("source_episodes 必须为正整数")
        if len(set(value)) != len(value) or value != sorted(value):
            raise ValueError("source_episodes 必须升序且去重")
        return value

    @field_validator("target_duration_sec")
    @classmethod
    def _duration_sane(cls, value: tuple[int, int]) -> tuple[int, int]:
        if value[0] <= 0 or value[1] <= value[0]:
            raise ValueError("target_duration_sec 必须为 (最小值, 最大值) 且后者更大")
        return value


class HighlightClipRange(_StrictModel):
    clip_id: str
    title: str
    start_panel_key: PanelKeyStr
    end_panel_key: PanelKeyStr
    panel_keys: list[PanelKeyStr] = Field(..., min_length=1, max_length=6)
    explosion_reason: str
    suggested_bgm_mood: Literal["tension", "action", "emotional", "epic"] = "tension"


class AnalysisDimension(_StrictModel):
    dim_id: str
    heading: str
    thesis: str
    evidence_panel_keys: list[PanelKeyStr] = Field(default_factory=list)


class EditorialPlan(_StrictModel):
    schema_version: str = "1.0"
    project_id: str
    core_thesis: str
    title_candidates: list[str] = Field(..., min_length=3, max_length=5)
    selected_title: str = ""
    opening_hook: str
    opening_hook_panel_keys: list[PanelKeyStr] = Field(default_factory=list)
    highlight_clips: list[HighlightClipRange] = Field(..., min_length=1, max_length=4)
    analysis_dimensions: list[AnalysisDimension] = Field(..., min_length=2, max_length=5)
    omitted_plot_notes: list[str] = Field(default_factory=list)
    human_notes: str = ""
    approved: bool = False
    approved_at: str = ""


class VisualDirective(_StrictModel):
    kind: VisualCardKind
    panel_keys: list[PanelKeyStr] = Field(default_factory=list)
    card_headline: str = ""
    card_subtext: str = ""
    annotation_bbox: list[float] | None = None
    compare_labels: list[str] = Field(default_factory=list)
    rendered_card_relpath: RelPathStr = ""

    @field_validator("annotation_bbox")
    @classmethod
    def _bbox_shape(cls, value: list[float] | None) -> list[float] | None:
        if value is not None and (len(value) != 4 or any(not (0.0 <= v <= 1.0) for v in value)):
            raise ValueError("annotation_bbox 必须是 [x1, y1, x2, y2] 且各值位于 [0, 1]")
        return value

    @model_validator(mode="after")
    def _kind_requirements(self) -> VisualDirective:
        if self.kind in ("raw_panel", "annotation_zoom") and len(self.panel_keys) != 1:
            raise ValueError(f"{self.kind} 必须且只能引用 1 个 panel_key")
        if self.kind == "split_compare":
            if len(self.panel_keys) != 2:
                raise ValueError("split_compare 必须引用 2 个 panel_key")
            if len(self.compare_labels) != 2:
                raise ValueError("split_compare 必须提供 2 个 compare_labels")
        if self.kind == "annotation_zoom" and self.annotation_bbox is None:
            raise ValueError("annotation_zoom 必须提供 annotation_bbox")
        return self


class ScriptBeat(_StrictModel):
    beat_id: str
    section_id: str
    track: Literal["commentary", "clip_dialogue"]
    audio_scene: Literal["analysis_dry", "drama_clip"]
    speaker: str
    narration_text: str = Field(..., min_length=2, max_length=160)
    tts_text: str = Field(..., min_length=2, max_length=240)
    emotion: Literal["neutral", "happy", "sad", "angry", "fearful", "disgusted", "surprised", "fluent"] = "neutral"
    emotion_instruction: str = ""
    sound_effect: Literal["", "spacious_echo", "auditorium_echo", "lofi_telephone", "robotic"] = ""
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    visual: VisualDirective
    estimated_duration_ms: int = Field(default=3000, ge=300)

    @field_validator("narration_text")
    @classmethod
    def _narration_is_clean(cls, value: str) -> str:
        if has_control_tags(value):
            raise ValueError("narration_text 禁止包含停顿/SFX/控制标签")
        return value


class ProjectScript(_StrictModel):
    schema_version: str = "1.0"
    project_id: str
    mode: ProjectMode = "deep_commentary"
    selected_title: str
    beats: list[ScriptBeat] = Field(..., min_length=1)
    script_content_hash: str = ""


class ComplianceMetricResult(_StrictModel):
    metric_id: Literal[
        "commentary_char_ratio",
        "unique_panel_quote_ratio",
        "max_consecutive_raw_panels",
        "visual_card_duration_ratio",
        "no_ending_spoiler",
    ]
    label: str
    actual_value: float | int | bool
    threshold_desc: str
    passed: bool
    details: str = ""


class ComplianceReport(_StrictModel):
    schema_version: str = "1.0"
    project_id: str
    script_content_hash: str
    evaluated_at: str
    duration_source: Literal["estimated", "actual_tts"] = "estimated"
    metrics: list[ComplianceMetricResult]
    all_passed: bool
    quoted_panel_keys: list[PanelKeyStr] = Field(default_factory=list)
    total_valid_source_panels: int = 0
    manual_override: bool = False
    override_reason: str = ""

    @model_validator(mode="after")
    def _override_reason_required(self) -> ComplianceReport:
        if self.manual_override and len(self.override_reason.strip()) < 6:
            raise ValueError("manual_override=True 时 override_reason 至少 6 个字符")
        return self


class BgmSegment(_StrictModel):
    segment_id: str
    audio_scene: Literal["analysis_dry", "drama_clip"]
    bgm_relpath: RelPathStr
    start_ms: int = Field(..., ge=0)
    end_ms: int = Field(..., gt=0)
    target_gain_db: float = -18.0
    fade_in_ms: int = 600
    fade_out_ms: int = 600

    @model_validator(mode="after")
    def _end_after_start(self) -> BgmSegment:
        if self.end_ms <= self.start_ms:
            raise ValueError("BGM end_ms 必须大于 start_ms")
        return self


class SfxPlacement(_StrictModel):
    sfx_key: str
    audio_relpath: RelPathStr
    at_ms: int = Field(..., ge=0)
    gain_db: float = -6.0


class TimelineBeatEntry(_StrictModel):
    beat_id: str
    start_ms: int = Field(..., ge=0)
    end_ms: int = Field(..., gt=0)
    audio_scene: Literal["analysis_dry", "drama_clip"]
    visual_relpath: RelPathStr
    visual_kind: VisualCardKind
    tts_audio_relpath: RelPathStr
    subtitle_text: str

    @field_validator("subtitle_text")
    @classmethod
    def _subtitle_clean(cls, value: str) -> str:
        if has_control_tags(value):
            raise ValueError("subtitle_text 禁止包含停顿/SFX/控制标签")
        return value

    @model_validator(mode="after")
    def _end_after_start(self) -> TimelineBeatEntry:
        if self.end_ms <= self.start_ms:
            raise ValueError("Timeline beat end_ms 必须大于 start_ms")
        return self


class RenderTimeline(_StrictModel):
    schema_version: str = "1.0"
    project_id: str
    script_content_hash: str
    width: int = 1920
    height: int = 1080
    fps: int = 30
    total_duration_ms: int = Field(..., gt=0)
    beats: list[TimelineBeatEntry]
    bgm_segments: list[BgmSegment] = Field(default_factory=list)
    sfx_events: list[SfxPlacement] = Field(default_factory=list)


def compute_tts_cache_fingerprint(
    *,
    model: str,
    voice_id: str,
    tts_text: str,
    emotion: str,
    emotion_instruction: str = "",
    sound_effect: str = "",
    speed: float = 1.0,
    pitch: int = 0,
    language: str = "zh-CN",
    provider: str = "minimax",
) -> str:
    """Return the stable 32-hex TTS cache key for all voice-relevant inputs."""
    payload: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "voice_id": voice_id,
        "language": language,
        "tts_text": normalize_tts_text(tts_text),
        "emotion": emotion,
        "emotion_instruction": emotion_instruction,
        "sound_effect": sound_effect,
        "speed": round(float(speed), 2),
        "pitch": int(pitch),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
