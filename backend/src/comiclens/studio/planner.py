"""Stage one: cross-episode editorial plan generator with deterministic guardrails.

The LLM (Bailian qwen4-max with fallback chain) proposes an ``EditorialPlan``
from the compact corpus digest. A deterministic post-pass then removes every
hallucinated or ending-spoiler panel key, enforces the 1–6 panel clip limit and
the 20% quote budget, and always persists ``approved=False`` so the AI can never
self-approve checkpoint #1.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, load_config
from ..core.schemas import (
    AnalysisDimension,
    EditorialPlan,
    HighlightClipRange,
)
from ..providers.llm_base import ChatMessage, parse_json_response
from ..providers.llm_base import LLMTruncatedError
from .corpus_digest import build_planner_digest
from .project_store import (
    compute_tail_spoiler_keys,
    load_project,
    utc_now_iso,
    save_editorial_plan,
)

__all__ = [
    "PlanValidationError",
    "PROMPT_PATH",
    "EMPTY_ROSTER_HINT",
    "build_characters_roster",
    "default_prompt_path",
    "generate_editorial_plan",
    "approve_editorial_plan",
    "resolve_series_title",
]

PROMPT_PATH = Path(__file__).resolve().parents[3] / "prompts" / "planner_commentary.md"
PLANNER_MAX_TOKENS = 16384
PLANNER_THINKING_BUDGET = 4096
logger = logging.getLogger(__name__)

MAX_CLIP_PANELS = 6
MAX_HOOK_PANELS = 2
MAX_CLIPS = 4
MAX_DIMENSIONS = 5
MAX_ROSTER_SUPPLEMENTS = 12
EMPTY_ROSTER_HINT = (
    "（本漫暂未登记角色表，请严格使用语料中出现的真实人名或具体关系身份如‘继母’‘父亲’‘警官’，"
    "严禁模糊用‘他/她’）"
)
_GENERIC_SPEAKERS = frozenset(
    {
        "旁白",
        "解说",
        "未知",
        "未知角色",
        "路人",
        "群众",
        "众人",
        "画外音",
        "narrator",
        "unknown",
    }
)


class PlanValidationError(RuntimeError):
    """Raised when the model's plan cannot be made compliant by guardrails."""


def default_prompt_path() -> Path:
    return PROMPT_PATH


def resolve_series_title(series_root: str | Path, series_id: str) -> str:
    """作品名取自语料目录的 catalog.series_title，缺失时回退 series_id。"""
    catalog_path = Path(series_root) / "corpus" / "catalog.json"
    try:
        data = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return series_id
    title = data.get("series_title") if isinstance(data, dict) else None
    if isinstance(title, str) and title.strip():
        return title.strip()
    return series_id


def build_characters_roster(series_root: str | Path, source_episodes: Sequence[int]) -> str:
    """Format the registered character roster plus frequent unregistered speakers.

    Registered entries come from ``corpus/characters.json``; unregistered but
    frequent speakers are mined from the source episodes' vision manifests so
    prompts can call characters by name instead of vague pronouns.
    """
    root = Path(series_root)
    registered_lines: list[str] = []
    registered_keys: set[str] = set()
    characters_path = root / "corpus" / "characters.json"
    try:
        registry = json.loads(characters_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        registry = {}
    entries = registry.get("characters") if isinstance(registry, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("canonical_name") or "").strip()
            if not name:
                continue
            gender = str(entry.get("gender") or "unknown").strip() or "unknown"
            aliases = [
                str(alias).strip()
                for alias in (entry.get("aliases") or [])
                if isinstance(alias, str) and str(alias).strip()
            ]
            alias_text = "、".join(aliases) if aliases else "无"
            registered_lines.append(f"- {name}（性别：{gender}；别名：{alias_text}）")
            registered_keys.add(name.casefold())
            registered_keys.update(alias.casefold() for alias in aliases)

    counts: dict[str, int] = {}
    for episode_no in source_episodes:
        vision_path = (
            root / "corpus" / "episodes" / f"ep_{int(episode_no):03d}" / "03_vision" / "vision.json"
        )
        try:
            vision = json.loads(vision_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        panels = vision.get("panels") if isinstance(vision, dict) else None
        if not isinstance(panels, list):
            continue
        for panel in panels:
            if not isinstance(panel, dict):
                continue
            dialogues = panel.get("dialogues")
            if not isinstance(dialogues, list):
                continue
            for dialogue in dialogues:
                if not isinstance(dialogue, dict):
                    continue
                speaker = str(dialogue.get("speaker") or "").strip()
                if not speaker or speaker.casefold() in _GENERIC_SPEAKERS:
                    continue
                if speaker.casefold() in registered_keys:
                    continue
                counts[speaker] = counts.get(speaker, 0) + 1

    roster_lines = list(registered_lines)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    for speaker, count in ranked[:MAX_ROSTER_SUPPLEMENTS]:
        roster_lines.append(f"- {speaker}（语料中出现 {count} 次）")
    if not roster_lines:
        return EMPTY_ROSTER_HINT
    return "\n".join(roster_lines)


def _build_prompt(
    *,
    series_title: str,
    source_episodes: Sequence[int],
    total_valid_panels: int,
    tail_spoiler_keys: Sequence[str],
    planner_digest: str,
    characters_roster: str = "",
    quote_budget: int | None = None,
    template: str | None = None,
) -> str:
    path = default_prompt_path()
    text = template if template is not None else path.read_text(encoding="utf-8")
    budget = quote_budget if quote_budget is not None else math.floor(total_valid_panels * 0.20)
    blacklist = "、".join(tail_spoiler_keys) if tail_spoiler_keys else "（无）"
    return (
        text.replace("{{SERIES_TITLE}}", series_title or "（未命名作品）")
        .replace("{{SOURCE_EPISODES}}", ", ".join(f"ep{n:03d}" for n in source_episodes))
        .replace("{{TOTAL_VALID_PANELS}}", str(total_valid_panels))
        .replace("{{QUOTE_BUDGET}}", str(budget))
        .replace("{{TAIL_SPOILER_BLACKLIST}}", blacklist)
        .replace("{{PLANNER_DIGEST}}", planner_digest)
        .replace("{{CHARACTERS_ROSTER}}", characters_roster or EMPTY_ROSTER_HINT)
    )


def _unique_in_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _sanitize_panel_keys(keys: Any, *, valid: set[str], forbidden: set[str]) -> list[str]:
    if not isinstance(keys, (list, tuple)):
        return []
    result: list[str] = []
    for key in keys:
        if not isinstance(key, str):
            continue
        if key in valid and key not in forbidden and key not in result:
            result.append(key)
    return result


def _guard_plan(
    raw: dict[str, Any],
    *,
    project_id: str,
    valid_keys: Sequence[str],
    forbidden_keys: set[str],
    budget: int,
) -> EditorialPlan:
    valid_set = set(valid_keys)

    def keep(key: Any) -> str | None:
        if isinstance(key, str) and key in valid_set and key not in forbidden_keys:
            return key
        return None

    raw_clips = raw.get("highlight_clips")
    if not isinstance(raw_clips, list) or not raw_clips:
        raise PlanValidationError("模型返回缺少 highlight_clips 或全部切片无效")

    used: set[str] = set()
    hook_keys = _sanitize_panel_keys(
        raw.get("opening_hook_panel_keys"), valid=valid_set, forbidden=forbidden_keys
    )[:MAX_HOOK_PANELS]

    clips: list[HighlightClipRange] = []
    for index, item in enumerate(raw_clips, start=1):
        if not isinstance(item, dict):
            continue
        keys: list[str] = []
        for key in item.get("panel_keys", []) or []:
            if keep(key) is None or key in keys:
                continue
            keys.append(key)
        if not keys and (item.get("start_panel_key") or item.get("end_panel_key")):
            # When the model only supplied bounds, accept the valid bounded keys.
            start = keep(item.get("start_panel_key"))
            end = keep(item.get("end_panel_key"))
            keys = [k for k in (start, end) if k is not None]
        if not keys:
            continue
        if len(clips) >= MAX_CLIPS:
            break
        keys = keys[:MAX_CLIP_PANELS]
        used.update(keys)
        mood = str(item.get("suggested_bgm_mood") or "tension")
        if mood not in {"tension", "action", "emotional", "epic"}:
            mood = "tension"
        clip_id = str(item.get("clip_id") or f"clip_{index:02d}")
        if any(clip.clip_id == clip_id for clip in clips):
            clip_id = f"{clip_id}_{len(clips) + 1}"
        clips.append(
            HighlightClipRange(
                clip_id=clip_id,
                title=str(item.get("title") or f"高光切片 {index}"),
                start_panel_key=keys[0],
                end_panel_key=keys[-1],
                panel_keys=keys,
                explosion_reason=str(item.get("explosion_reason") or "模型未说明爆发点"),
                suggested_bgm_mood=mood,  # type: ignore[arg-type]
            )
        )

    if not clips:
        raise PlanValidationError("全部高光切片在剔除幻觉格/结局剧透格后为空")

    used.update(hook_keys)

    dimensions = []
    raw_dims = raw.get("analysis_dimensions")
    if not isinstance(raw_dims, list) or len(raw_dims) < 2:
        raise PlanValidationError("模型返回的 analysis_dimensions 少于 2 个")
    for index, item in enumerate(raw_dims, start=1):
        if not isinstance(item, dict):
            continue
        if len(dimensions) >= MAX_DIMENSIONS:
            break
        evidence: list[str] = []
        for key in item.get("evidence_panel_keys", []) or []:
            if keep(key) is None or key in evidence:
                continue
            evidence.append(key)
        evidence = evidence[:2]
        used.update(evidence)
        dimensions.append(
            {
                "dim_id": str(item.get("dim_id") or f"dim_{index:02d}"),
                "heading": str(item.get("heading") or f"维度 {index}"),
                "thesis": str(item.get("thesis") or "（模型未给出论点）"),
                "evidence_panel_keys": evidence,
            }
        )
    if len(dimensions) < 2:
        raise PlanValidationError("有效的 analysis_dimensions 少于 2 个")

    # Global quote budget: keep referenced panels in original order, then
    # prune hook/clips/evidence deterministically to floor(total_valid * 0.20).
    if len(used) > budget:
        surviving = sorted(used, key=lambda key: valid_keys.index(key))[:budget]
        allowed = set(surviving)
        hook_keys = [key for key in hook_keys if key in allowed]
        kept_clips: list[HighlightClipRange] = []
        for clip in clips:
            keys = [key for key in clip.panel_keys if key in allowed]
            if not keys:
                continue
            kept_clips.append(
                HighlightClipRange(
                    clip_id=clip.clip_id,
                    title=clip.title,
                    start_panel_key=keys[0],
                    end_panel_key=keys[-1],
                    panel_keys=keys,
                    explosion_reason=clip.explosion_reason,
                    suggested_bgm_mood=clip.suggested_bgm_mood,
                )
            )
        if not kept_clips:
            raise PlanValidationError("按原画引用预算裁剪后高光切片为空")
        clips = kept_clips
        dimensions = [
            {**dimension, "evidence_panel_keys": [key for key in dimension["evidence_panel_keys"] if key in allowed]}
            for dimension in dimensions
        ]
        used = allowed

    raw_titles = raw.get("title_candidates")
    raw_titles = raw_titles if isinstance(raw_titles, list) else []
    titles = [str(title).strip() for title in raw_titles if str(title).strip()]
    if len(titles) < 3:
        raise PlanValidationError("title_candidates 至少需要 3 个差异化备选标题")
    titles = titles[:5]

    omitted_raw = raw.get("omitted_plot_notes")
    omitted = (
        [str(note) for note in omitted_raw if isinstance(note, str) and note.strip()]
        if isinstance(omitted_raw, list)
        else []
    )

    plan_payload = {
        "project_id": project_id,
        "core_thesis": str(raw.get("core_thesis") or "（模型未给出核心论点）"),
        "title_candidates": titles,
        "opening_hook": str(raw.get("opening_hook") or "（模型未给出开篇钩子）"),
        "opening_hook_panel_keys": hook_keys,
        "highlight_clips": [clip.model_dump(mode="json") for clip in clips],
        "analysis_dimensions": dimensions,
        "omitted_plot_notes": omitted,
        # Deterministic guardrail: the AI never self-approves checkpoint #1.
        "approved": False,
        "approved_at": "",
    }
    return EditorialPlan.model_validate(plan_payload)


async def generate_editorial_plan(
    client: Any,
    *,
    series_root: str | Path,
    project_id: str,
    config: AppConfig | None = None,
    prompt_template: str | None = None,
) -> EditorialPlan:
    """Call Bailian to generate a guarded editorial plan and persist it atomically."""
    root = Path(series_root).expanduser().resolve()
    cfg = config or load_config()
    project = load_project(root, project_id)
    if project.mode != "deep_commentary":
        raise NotImplementedError("promo_hook 将在 v2 阶段实现")

    digest = build_planner_digest(
        root, project.source_episodes, tail_ratio=project.thresholds.ending_spoiler_tail_ratio
    )
    prompt = _build_prompt(
        series_title=resolve_series_title(root, project.series_id),
        source_episodes=project.source_episodes,
        total_valid_panels=digest.total_valid_panels,
        tail_spoiler_keys=digest.tail_spoiler_keys,
        planner_digest=digest.text,
        characters_roster=build_characters_roster(root, project.source_episodes),
        quote_budget=math.floor(digest.total_valid_panels * project.thresholds.max_unique_panel_quote_ratio),
        template=prompt_template,
    )
    messages = [ChatMessage(role="user", content=prompt)]
    response = await client.chat(
        messages,
        model=cfg.model.planner_model,
        fallbacks=cfg.model.planner_fallbacks,
        temperature=0.4,
        max_tokens=PLANNER_MAX_TOKENS,
        enable_thinking=True,
        thinking_budget=PLANNER_THINKING_BUDGET,
    )
    content = str(getattr(response, "content", "") or "").strip()
    if not content:
        raise PlanValidationError("百炼 planner 返回空内容")
    truncated = str(getattr(response, "finish_reason", "") or "") == "length"
    raw: Any = None
    if not truncated:
        try:
            raw = parse_json_response(
                content,
                finish_reason=str(getattr(response, "finish_reason", "") or ""),
            )
        except LLMTruncatedError:
            truncated = True
    if truncated:
        logger.warning("planner 输出被截断，关闭深度思考并重试一次（max_tokens=%s）", PLANNER_MAX_TOKENS)
        response = await client.chat(
            messages,
            model=cfg.model.planner_model,
            fallbacks=cfg.model.planner_fallbacks,
            temperature=0.4,
            max_tokens=PLANNER_MAX_TOKENS,
            enable_thinking=False,
        )
        content = str(getattr(response, "content", "") or "").strip()
        if not content:
            raise PlanValidationError("百炼 planner 降级重试返回空内容")
        raw = parse_json_response(
            content,
            finish_reason=str(getattr(response, "finish_reason", "") or ""),
        )
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        raw = raw[0]
    if not isinstance(raw, dict):
        raise PlanValidationError("planner 返回的 JSON 顶层必须是对象")

    plan = _guard_plan(
        raw,
        project_id=project.project_id,
        valid_keys=digest.valid_panel_keys,
        forbidden_keys=set(digest.tail_spoiler_keys),
        budget=math.floor(digest.total_valid_panels * project.thresholds.max_unique_panel_quote_ratio),
    )
    # Belt-and-braces: force the sign-off gate closed regardless of input JSON.
    plan = plan.model_copy(update={"approved": False, "approved_at": ""})
    save_editorial_plan(root, project_id, plan)
    return plan


def approve_editorial_plan(
    series_root: str | Path,
    project_id: str,
    *,
    selected_title: str | None = None,
    title_index: int = 0,
    human_notes: str | None = None,
) -> EditorialPlan:
    """Human checkpoint #1: select a title, note opinions and approve the plan."""
    from .project_store import load_editorial_plan

    plan = load_editorial_plan(series_root, project_id)
    if selected_title is not None:
        title = selected_title.strip()
        if not title:
            raise ValueError("selected_title 不能为空")
    else:
        if title_index < 0 or title_index >= len(plan.title_candidates):
            raise IndexError(f"title_index 越界：{title_index}（备选标题共 {len(plan.title_candidates)} 个）")
        title = plan.title_candidates[title_index]
    updated = plan.model_copy(
        update={
            "selected_title": title,
            "human_notes": human_notes if human_notes is not None else plan.human_notes,
            "approved": True,
            "approved_at": utc_now_iso(),
        }
    )
    approve_validated = EditorialPlan.model_validate(updated.model_dump(mode="json"))
    save_editorial_plan(series_root, project_id, approve_validated)
    return approve_validated
