"""Stage two: dual-track scriptwriter with deterministic post-processing.

The LLM (Bailian ``qwen3.7-plus`` with ``qwen-plus`` fallback) turns an
approved ``EditorialPlan`` into a ``ProjectScript``.  Nothing in the script is
trusted as-is: commentary/dialogue routing, clean subtitle text, annotation
bbox fallbacks, deterministic duration estimation, hallucinated-panel rejection
and the automatic five-gate compliance evaluation are all enforced here.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, load_config
from ..core.normalize import clean_control_tags, count_clean_chars, has_control_tags
from ..core.panel_resolver import PanelNotFoundError, PanelResolver
from ..core.schemas import (
    ComplianceReport,
    EditorialPlan,
    ProjectScript,
    ScriptBeat,
    VisualDirective,
)
from ..providers.llm_base import ChatMessage, LLMTruncatedError, parse_json_response
from .compliance import ComplianceGuard
from .corpus_digest import build_scriptwriter_context
from .planner import build_characters_roster, resolve_series_title
from .project_store import (
    compute_script_content_hash,
    load_editorial_plan,
    load_project,
    load_script,
    save_compliance_report,
    save_script,
)

__all__ = [
    "PlanNotApprovedError",
    "ScriptValidationError",
    "PROMPT_PATH",
    "SCRIPT_FALLBACK_MODELS",
    "DEFAULT_ANNOTATION_BBOX",
    "default_prompt_path",
    "generate_script",
    "extract_focused_review_cards",
]

PROMPT_PATH = Path(__file__).resolve().parents[3] / "prompts" / "scriptwriter_commentary.md"
SCRIPT_FALLBACK_MODELS = ("qwen-plus",)
DEFAULT_ANNOTATION_BBOX = [0.15, 0.15, 0.85, 0.85]
SCRIPT_MAX_TOKENS = 16384
SCRIPT_TRUNCATION_RETRY_HINT = (
    "上一次输出超出长度限制，请保持总拍数在 45–65 拍且每拍文案精炼，输出完整合法 JSON"
)
logger = logging.getLogger(__name__)

PAUSE_TAG_RE = re.compile(r"<#\s*(\d+(?:\.\d+)?)\s*#>")
EMOTIONS = frozenset(
    {"neutral", "happy", "sad", "angry", "fearful", "disgusted", "surprised", "fluent"}
)
SOUND_EFFECTS = frozenset({"", "spacious_echo", "auditorium_echo", "lofi_telephone", "robotic"})
TRACKS = frozenset({"commentary", "clip_dialogue"})
VISUAL_KINDS = frozenset({"title_card", "annotation_zoom", "split_compare", "raw_panel"})


class PlanNotApprovedError(RuntimeError):
    """Checkpoint #1 is a hard human gate: unapproved plans cannot be scripted."""


class ScriptValidationError(RuntimeError):
    """Raised when the model's script cannot be normalized into a valid ProjectScript."""


def default_prompt_path() -> Path:
    return PROMPT_PATH


def _valid_bbox(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if any(not math.isfinite(number) or not (0.0 <= number <= 1.0) for number in numbers):
        return None
    return numbers


def _plan_selected_keys(plan: EditorialPlan) -> list[str]:
    """All panel keys referenced by the approved plan, in plan order."""
    keys: list[str] = []
    for key in plan.opening_hook_panel_keys:
        if key not in keys:
            keys.append(key)
    for clip in plan.highlight_clips:
        for key in clip.panel_keys:
            if key not in keys:
                keys.append(key)
    for dimension in plan.analysis_dimensions:
        for key in dimension.evidence_panel_keys:
            if key not in keys:
                keys.append(key)
    return keys


def _build_prompt(
    *,
    series_title: str,
    selected_title: str,
    core_thesis: str,
    human_notes: str,
    editorial_plan_json: str,
    source_episodes: Sequence[int],
    total_valid_panels: int,
    quote_budget: int,
    tail_spoiler_keys: Sequence[str],
    scriptwriter_context: str,
    characters_roster: str = "",
    template: str | None = None,
) -> str:
    text = template if template is not None else default_prompt_path().read_text(encoding="utf-8")
    blacklist = "、".join(tail_spoiler_keys) if tail_spoiler_keys else "（无）"
    replacements = {
        "{{SERIES_TITLE}}": series_title or "（未命名作品）",
        "{{SELECTED_TITLE}}": selected_title or "（未选择标题）",
        "{{CORE_THESIS}}": core_thesis,
        "{{HUMAN_NOTES}}": human_notes.strip() or "（无补充观点）",
        "{{EDITORIAL_PLAN_JSON}}": editorial_plan_json,
        "{{SOURCE_EPISODES}}": ", ".join(f"ep{number:03d}" for number in source_episodes),
        "{{TOTAL_VALID_PANELS}}": str(total_valid_panels),
        "{{QUOTE_BUDGET}}": str(quote_budget),
        "{{TAIL_SPOILER_BLACKLIST}}": blacklist,
        "{{SCRIPTWRITER_CONTEXT}}": scriptwriter_context,
        "{{CHARACTERS_ROSTER}}": characters_roster,
    }
    for marker, value in replacements.items():
        text = text.replace(marker, value)
    return text


def _estimate_duration_ms(narration_text: str, tts_text: str, speed: float) -> int:
    """Deterministic estimate: clean char count x 220ms / speed + pause buffer."""
    clean_chars = count_clean_chars(narration_text) or count_clean_chars(tts_text)
    pause_ms = 0.0
    for match in PAUSE_TAG_RE.finditer(tts_text or ""):
        try:
            pause_ms += float(match.group(1)) * 1000.0
        except ValueError:  # pragma: no cover - regex guarantees numeric capture
            continue
    effective_speed = float(speed) if float(speed) > 0 else 1.0
    estimate = clean_chars * 220.0 / effective_speed + pause_ms
    return max(800, int(round(estimate)))


def _normalize_visual(
    raw_visual: Any,
    *,
    resolver: PanelResolver,
    valid_keys: set[str],
    beat_label: str,
) -> VisualDirective:
    if not isinstance(raw_visual, dict):
        raise ScriptValidationError(f"{beat_label} 缺少 visual 指令")
    kind = raw_visual.get("kind")
    if kind not in VISUAL_KINDS:
        raise ScriptValidationError(f"{beat_label} 的 visual.kind 非法：{kind!r}")

    raw_keys = raw_visual.get("panel_keys")
    if raw_keys is None:
        raw_keys = []
    if not isinstance(raw_keys, list):
        raise ScriptValidationError(f"{beat_label} 的 visual.panel_keys 必须是列表")
    panel_keys: list[str] = []
    for key in raw_keys:
        if not isinstance(key, str):
            raise ScriptValidationError(f"{beat_label} 的 panel_key 非字符串：{key!r}")
        if key not in valid_keys:
            raise ScriptValidationError(f"{beat_label} 引用了来源话次中不存在的 panel_key：{key}")
        if key not in panel_keys:
            panel_keys.append(key)

    if kind in ("raw_panel", "annotation_zoom"):
        if len(panel_keys) != 1:
            raise ScriptValidationError(f"{beat_label} 的 {kind} 必须且只能引用 1 个 panel_key")
    elif kind == "split_compare":
        if len(panel_keys) != 2:
            raise ScriptValidationError(f"{beat_label} 的 split_compare 必须引用 2 个 panel_key")

    annotation_bbox: list[float] | None = None
    if kind == "annotation_zoom":
        annotation_bbox = _valid_bbox(raw_visual.get("annotation_bbox"))
        if annotation_bbox is None:
            vision = resolver.resolve_vision(panel_keys[0])
            fallback = _valid_bbox(vision.key_focus_bbox) if vision is not None else None
            annotation_bbox = fallback if fallback is not None else list(DEFAULT_ANNOTATION_BBOX)

    compare_labels: list[str] = []
    if kind == "split_compare":
        raw_labels = raw_visual.get("compare_labels")
        if not isinstance(raw_labels, list) or len(raw_labels) != 2:
            raise ScriptValidationError(f"{beat_label} 的 split_compare 必须提供 2 个 compare_labels")
        compare_labels = [str(label).strip() or f"对比 {index + 1}" for index, label in enumerate(raw_labels)]

    return VisualDirective(
        kind=kind,
        panel_keys=panel_keys,
        card_headline=str(raw_visual.get("card_headline") or ""),
        card_subtext=str(raw_visual.get("card_subtext") or ""),
        annotation_bbox=annotation_bbox,
        compare_labels=compare_labels,
    )


def _normalize_beat(
    raw: Any,
    *,
    index: int,
    resolver: PanelResolver,
    valid_keys: set[str],
) -> ScriptBeat:
    if not isinstance(raw, dict):
        raise ScriptValidationError(f"第 {index} 拍不是 JSON 对象")
    beat_id = str(raw.get("beat_id") or f"b{index:03d}").strip() or f"b{index:03d}"
    label = f"拍 {beat_id}"

    track = raw.get("track")
    if track not in TRACKS:
        raise ScriptValidationError(f"{label} 的 track 非法：{track!r}")

    raw_narration = raw.get("narration_text")
    if not isinstance(raw_narration, str):
        raise ScriptValidationError(f"{label} 缺少 narration_text")
    narration_text = raw_narration.strip()
    if has_control_tags(narration_text):
        # Subtitle side stays clean; the TTS side is never written back here.
        narration_text = clean_control_tags(narration_text).strip()
    if len(narration_text) < 2:
        raise ScriptValidationError(f"{label} 清洗控制标签后的 narration_text 长度不足 2")
    if len(narration_text) > 160:
        raise ScriptValidationError(f"{label} 的 narration_text 超过 160 字符上限（{len(narration_text)}）")

    raw_tts = raw.get("tts_text")
    tts_text = raw_tts.strip() if isinstance(raw_tts, str) else ""
    if not tts_text:
        tts_text = narration_text
    if len(tts_text) < 2:
        raise ScriptValidationError(f"{label} 清洗后的 tts_text 长度不足 2")
    if len(tts_text) > 240:
        raise ScriptValidationError(f"{label} 的 tts_text 超过 240 字符上限（{len(tts_text)}）")

    if track == "commentary":
        speaker = "narrator"
        audio_scene = "analysis_dry"
    else:
        speaker = str(raw.get("speaker") or "").strip() or "unknown"
        audio_scene = "drama_clip"

    emotion = str(raw.get("emotion") or "neutral")
    if emotion not in EMOTIONS:
        emotion = "neutral"
    sound_effect = str(raw.get("sound_effect") or "")
    if sound_effect not in SOUND_EFFECTS:
        sound_effect = ""
    try:
        speed = float(raw.get("speed") if raw.get("speed") is not None else 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    speed = min(2.0, max(0.5, speed))

    visual = _normalize_visual(
        raw.get("visual"),
        resolver=resolver,
        valid_keys=valid_keys,
        beat_label=label,
    )

    return ScriptBeat(
        beat_id=beat_id,
        section_id=str(raw.get("section_id") or "body"),
        track=track,  # type: ignore[arg-type]
        audio_scene=audio_scene,  # type: ignore[arg-type]
        speaker=speaker,
        narration_text=narration_text,
        tts_text=tts_text,
        emotion=emotion,  # type: ignore[arg-type]
        emotion_instruction=str(raw.get("emotion_instruction") or ""),
        sound_effect=sound_effect,  # type: ignore[arg-type]
        speed=speed,
        visual=visual,
        estimated_duration_ms=_estimate_duration_ms(narration_text, tts_text, speed),
    )


def _extract_raw_beats(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        beats = raw.get("beats")
        if isinstance(beats, list):
            return beats
    raise ScriptValidationError("scriptwriter 返回的 JSON 必须是含 beats 列表的对象")


async def generate_script(
    client: Any,
    *,
    series_root: str | Path,
    project_id: str,
    config: AppConfig | None = None,
    prompt_template: str | None = None,
) -> tuple[ProjectScript, ComplianceReport]:
    """Generate, normalize, persist and compliance-audit a dual-track script."""
    root = Path(series_root).expanduser().resolve()
    cfg = config or load_config()
    project = load_project(root, project_id)
    if project.mode != "deep_commentary":
        raise NotImplementedError("promo_hook 将在 v2 阶段实现")

    plan = load_editorial_plan(root, project_id)
    if plan.approved is not True:
        raise PlanNotApprovedError(
            "编辑策划尚未通过人工签核（approved=False），请先执行 approve-plan / approve_editorial_plan"
        )

    resolver = PanelResolver(root)
    valid_panels = resolver.list_valid_panels(project.source_episodes)
    valid_keys = {panel.panel_key for panel in valid_panels}
    selected_keys = _plan_selected_keys(plan)
    context = build_scriptwriter_context(
        root,
        project.source_episodes,
        selected_keys,
        tail_ratio=project.thresholds.ending_spoiler_tail_ratio,
    )
    selected_title = plan.selected_title or (
        plan.title_candidates[0] if plan.title_candidates else ""
    )
    prompt = _build_prompt(
        series_title=resolve_series_title(root, project.series_id),
        selected_title=selected_title,
        core_thesis=plan.core_thesis,
        human_notes=plan.human_notes,
        editorial_plan_json=json.dumps(plan.model_dump(mode="json"), ensure_ascii=False, indent=2),
        source_episodes=project.source_episodes,
        total_valid_panels=len(valid_panels),
        quote_budget=math.floor(len(valid_panels) * project.thresholds.max_unique_panel_quote_ratio),
        tail_spoiler_keys=context.tail_spoiler_keys,
        scriptwriter_context=context.text,
        characters_roster=build_characters_roster(root, project.source_episodes),
        template=prompt_template,
    )
    response = await client.chat(
        [ChatMessage(role="user", content=prompt)],
        model=cfg.model.script_model,
        fallbacks=list(SCRIPT_FALLBACK_MODELS),
        temperature=0.65,
        max_tokens=SCRIPT_MAX_TOKENS,
        enable_thinking=False,
    )
    content = str(getattr(response, "content", "") or "").strip()
    if not content:
        raise ScriptValidationError("百炼 scriptwriter 返回空内容")
    truncated = str(getattr(response, "finish_reason", "") or "") == "length"
    raw: Any = None
    if not truncated:
        try:
            raw = parse_json_response(
                content, finish_reason=str(getattr(response, "finish_reason", "") or "")
            )
        except LLMTruncatedError:
            truncated = True
    if truncated:
        logger.warning(
            "scriptwriter 输出被截断，要求压缩拍数后重试一次（max_tokens=%s）",
            SCRIPT_MAX_TOKENS,
        )
        retry_messages = [
            ChatMessage(role="user", content=prompt),
            ChatMessage(role="user", content=SCRIPT_TRUNCATION_RETRY_HINT),
        ]
        response = await client.chat(
            retry_messages,
            model=cfg.model.script_model,
            fallbacks=list(SCRIPT_FALLBACK_MODELS),
            temperature=0.65,
            max_tokens=SCRIPT_MAX_TOKENS,
            enable_thinking=False,
        )
        content = str(getattr(response, "content", "") or "").strip()
        if not content:
            raise ScriptValidationError("百炼 scriptwriter 降级重试返回空内容")
        raw = parse_json_response(
            content, finish_reason=str(getattr(response, "finish_reason", "") or "")
        )
    raw_beats = _extract_raw_beats(raw)
    if not raw_beats:
        raise ScriptValidationError("scriptwriter 返回的 beats 为空")

    beats: list[ScriptBeat] = []
    seen_ids: set[str] = set()
    for index, raw_beat in enumerate(raw_beats, start=1):
        beat = _normalize_beat(raw_beat, index=index, resolver=resolver, valid_keys=valid_keys)
        if beat.beat_id in seen_ids:
            beat = beat.model_copy(update={"beat_id": f"{beat.beat_id}_{index}"})
            if beat.beat_id in seen_ids:
                beat = beat.model_copy(update={"beat_id": f"b{index:03d}"})
        seen_ids.add(beat.beat_id)
        beats.append(beat)

    script = ProjectScript(
        project_id=project.project_id,
        mode="deep_commentary",
        selected_title=selected_title,
        beats=beats,
    )
    script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
    script = ProjectScript.model_validate(script.model_dump(mode="json"))
    save_script(root, project_id, script)

    report = ComplianceGuard(root, project, resolver=resolver).evaluate(script)
    save_compliance_report(root, project_id, report)
    return script, report


def _collect_dialogue_text(dialogues: Sequence[Any], field: str) -> str:
    chunks: list[str] = []
    for item in dialogues:
        if isinstance(item, dict):
            value = str(item.get(field, "") or "").strip()
        else:
            value = str(getattr(item, field, "") or "").strip()
        if value and value not in chunks:
            chunks.append(value)
    return " / ".join(chunks)


def extract_focused_review_cards(
    series_root: str | Path, project_id: str
) -> list[dict[str, Any]]:
    """Selective HITL data source: only panels actually referenced by script.json."""
    root = Path(series_root).expanduser().resolve()
    load_project(root, project_id)  # fail fast on bad project ids / uninitialized projects
    script = load_script(root, project_id)
    resolver = PanelResolver(root)

    beat_ids_by_key: dict[str, list[str]] = {}
    for beat in script.beats:
        for key in beat.visual.panel_keys:
            ids = beat_ids_by_key.setdefault(key, [])
            if beat.beat_id not in ids:
                ids.append(beat.beat_id)

    cards: list[dict[str, Any]] = []
    for key, beat_ids in beat_ids_by_key.items():
        try:
            record = resolver.resolve_record(key)
        except PanelNotFoundError as exc:
            raise ScriptValidationError(f"剧本引用的 panel_key 在语料中不存在：{key}") from exc
        vision = resolver.resolve_vision(key)
        dialogues = vision.dialogues if vision is not None else []
        cards.append(
            {
                "panel_key": key,
                "image_relpath": record.image_relpath,
                "original_text": _collect_dialogue_text(dialogues, "original_text"),
                "translated_text": _collect_dialogue_text(dialogues, "translated_text"),
                "scene_summary": vision.scene_summary if vision is not None else "",
                "key_focus_bbox": (
                    list(vision.key_focus_bbox)
                    if vision is not None and vision.key_focus_bbox is not None
                    else None
                ),
                "beat_ids": list(beat_ids),
            }
        )
    return cards
