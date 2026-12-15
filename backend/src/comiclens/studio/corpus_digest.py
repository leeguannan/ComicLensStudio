"""Cross-episode corpus digest builders for Plane 2 planning and scripting.

The planner sees a compact one-line-per-panel digest of every valid panel in the
source episodes (with the trailing spoiler zone of the final episode tagged).
The scriptwriter sees full vision details only for the selected panels and a
per-episode narrative compression for everything else, keeping context small.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.panel_resolver import PanelResolver
from ..core.schemas import (
    EpisodePanelsManifest,
    EpisodeVisionManifest,
    PanelRecord,
    PanelVisionRecord,
)
from .project_store import compute_tail_spoiler_keys

__all__ = [
    "PlannerDigest",
    "SelectedPanelDetail",
    "EpisodeDigestSummary",
    "ScriptwriterContext",
    "build_planner_digest",
    "build_scriptwriter_context",
]


@dataclass
class PlannerDigest:
    """Compact planner input plus bookkeeping for deterministic guardrails."""

    text: str
    total_valid_panels: int
    valid_panel_keys: list[str]
    tail_spoiler_keys: list[str]
    high_drama_panel_keys: list[str]
    panel_scores: dict[str, int] = field(default_factory=dict)
    source_episodes: list[int] = field(default_factory=list)


@dataclass
class SelectedPanelDetail:
    """Full vision detail for one script-selected panel."""

    panel_key: str
    episode_no: int = 1
    panel_index: int = 1
    image_relpath: str = ""
    dramatic_score: int = 1
    scene_summary: str = ""
    characters_visible: list[str] = field(default_factory=list)
    key_focus_bbox: list[float] | None = None
    dialogues: list[dict[str, Any]] = field(default_factory=list)

    @property
    def original_text(self) -> str:
        return _join_dialogue_field(self.dialogues, "original_text")

    @property
    def translated_text(self) -> str:
        return _join_dialogue_field(self.dialogues, "translated_text")

    def to_dict(self) -> dict[str, Any]:
        return {
            "panel_key": self.panel_key,
            "episode_no": self.episode_no,
            "panel_index": self.panel_index,
            "image_relpath": self.image_relpath,
            "dramatic_score": self.dramatic_score,
            "scene_summary": self.scene_summary,
            "characters_visible": list(self.characters_visible),
            "key_focus_bbox": self.key_focus_bbox,
            "dialogues": [dict(item) for item in self.dialogues],
            "original_text": self.original_text,
            "translated_text": self.translated_text,
        }


@dataclass
class EpisodeDigestSummary:
    """Compressed narrative line for one non-selected episode."""

    episode_no: int
    panel_count: int
    summary: str


@dataclass
class ScriptwriterContext:
    """Scriptwriter input: full detail for selected panels, compression for the rest."""

    text: str
    selected_panels: list[SelectedPanelDetail]
    episode_summaries: list[EpisodeDigestSummary]
    unselected_panel_keys: list[str]
    tail_spoiler_keys: list[str]
    source_episodes: list[int]


def _join_dialogue_field(dialogues: Sequence[Any], key: str) -> str:
    chunks: list[str] = []
    for item in dialogues:
        if isinstance(item, dict):
            value = str(item.get(key, "") or "").strip()
        else:
            value = str(getattr(item, key, "") or "").strip()
        if value and value not in chunks:
            chunks.append(value)
    return " / ".join(chunks)


def _load_episode(
    series_root: Path, episode_no: int
) -> tuple[EpisodePanelsManifest | None, EpisodeVisionManifest | None]:
    episode_dir = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"
    panels_path = episode_dir / "02_panels" / "panels.json"
    vision_path = episode_dir / "03_vision" / "vision.json"
    panels: EpisodePanelsManifest | None = None
    vision: EpisodeVisionManifest | None = None
    if panels_path.is_file():
        panels = EpisodePanelsManifest.model_validate(
            json.loads(panels_path.read_text(encoding="utf-8"))
        )
    if vision_path.is_file():
        vision = EpisodeVisionManifest.model_validate(
            json.loads(vision_path.read_text(encoding="utf-8"))
        )
    return panels, vision


def _collect_valid_panels(
    series_root: Path, source_episodes: Sequence[int]
) -> tuple[list[PanelRecord], dict[str, PanelVisionRecord], dict[int, EpisodeDigestSummary]]:
    valid_panels: list[PanelRecord] = []
    vision_by_key: dict[str, PanelVisionRecord] = {}
    for episode_no in source_episodes:
        panels, vision = _load_episode(series_root, episode_no)
        if panels is None:
            continue
        if vision is not None:
            for record in vision.panels:
                vision_by_key[record.panel_key] = record
        for panel in panels.panels:
            if panel.is_valid:
                valid_panels.append(panel)
    return valid_panels, vision_by_key, {}


def build_planner_digest(
    series_root: str | Path,
    source_episodes: Sequence[int],
    *,
    tail_ratio: float = 0.15,
) -> PlannerDigest:
    """Build the compact one-line-per-panel digest for the planner."""
    root = Path(series_root).expanduser().resolve()
    episodes = sorted({int(item) for item in source_episodes})
    resolver = PanelResolver(root)
    valid_panels, vision_by_key, _ = _collect_valid_panels(root, episodes)
    tail_keys = compute_tail_spoiler_keys(resolver, episodes, tail_ratio)
    tail_set = set(tail_keys)

    lines: list[str] = []
    high_drama: list[str] = []
    scores: dict[str, int] = {}
    for panel in valid_panels:
        vision = vision_by_key.get(panel.panel_key)
        score = vision.dramatic_score if vision is not None else 1
        scores[panel.panel_key] = score
        summary = (vision.scene_summary if vision is not None else "").strip() or "（无画面描述）"
        dialogues = vision.dialogues if vision is not None else []
        if dialogues:
            spoken_chunks: list[str] = []
            for bubble in dialogues:
                original = bubble.original_text.strip()
                translated = bubble.translated_text.strip()
                if translated and original and translated != original:
                    chunk = f"{translated}（原文：{original}）"
                else:
                    chunk = translated or original
                if chunk and chunk not in spoken_chunks:
                    spoken_chunks.append(chunk)
            spoken = " / ".join(spoken_chunks) or "（无对白）"
        else:
            spoken = "（无对白）"
        tag = "[禁止引用-结局禁区] " if panel.panel_key in tail_set else ""
        lines.append(f"{tag}[{panel.panel_key}|剧烈度{score}] {summary}｜{spoken}")
        if score >= 4 and panel.panel_key not in tail_set:
            high_drama.append(panel.panel_key)

    return PlannerDigest(
        text="\n".join(lines),
        total_valid_panels=len(valid_panels),
        valid_panel_keys=[panel.panel_key for panel in valid_panels],
        tail_spoiler_keys=tail_keys,
        high_drama_panel_keys=high_drama,
        panel_scores=scores,
        source_episodes=episodes,
    )


def _episode_summary(
    episode_no: int, panels: list[PanelRecord], vision_by_key: dict[str, PanelVisionRecord]
) -> EpisodeDigestSummary:
    """Compress all valid panels of one episode into a single narrative line."""
    parts: list[str] = []
    for panel in panels:
        vision = vision_by_key.get(panel.panel_key)
        if vision is None:
            parts.append(f"{panel.panel_key}:（无识图记录）")
            continue
        summary = vision.scene_summary.strip() or "（无画面描述）"
        parts.append(f"{panel.panel_key}(剧烈度{vision.dramatic_score}):{summary}")
    return EpisodeDigestSummary(
        episode_no=episode_no,
        panel_count=len(panels),
        summary="；".join(parts),
    )


def build_scriptwriter_context(
    series_root: str | Path,
    source_episodes: Sequence[int],
    selected_panel_keys: Sequence[str],
    *,
    tail_ratio: float = 0.15,
) -> ScriptwriterContext:
    """Build full-detail selected panels plus compressed narrative for the rest."""
    root = Path(series_root).expanduser().resolve()
    episodes = sorted({int(item) for item in source_episodes})
    resolver = PanelResolver(root)
    valid_panels, vision_by_key, _ = _collect_valid_panels(root, episodes)
    valid_by_key = {panel.panel_key: panel for panel in valid_panels}
    all_valid_keys = [panel.panel_key for panel in valid_panels]
    tail_keys = compute_tail_spoiler_keys(resolver, episodes, tail_ratio)

    ordered_selected: list[str] = []
    for key in selected_panel_keys:
        if key in valid_by_key and key not in ordered_selected:
            ordered_selected.append(key)
    selected_set = set(ordered_selected)

    selected_details: list[SelectedPanelDetail] = []
    for key in ordered_selected:
        panel = valid_by_key[key]
        vision = vision_by_key.get(key)
        selected_details.append(
            SelectedPanelDetail(
                panel_key=key,
                episode_no=panel.episode_no,
                panel_index=panel.panel_index,
                image_relpath=panel.image_relpath,
                dramatic_score=vision.dramatic_score if vision is not None else 1,
                scene_summary=vision.scene_summary if vision is not None else "",
                characters_visible=list(vision.characters_visible) if vision is not None else [],
                key_focus_bbox=vision.key_focus_bbox if vision is not None else None,
                dialogues=[
                    bubble.model_dump(mode="json") for bubble in (vision.dialogues if vision is not None else [])
                ],
            )
        )

    summaries: list[EpisodeDigestSummary] = []
    for episode_no in episodes:
        remaining = [
            valid_by_key[key]
            for key in all_valid_keys
            if valid_by_key[key].episode_no == episode_no and key not in selected_set
        ]
        if remaining:
            summaries.append(_episode_summary(episode_no, remaining, vision_by_key))

    lines: list[str] = ["## 选中分镜完整识图详情", ""]
    for detail in selected_details:
        lines.append(f"[{detail.panel_key}|剧烈度{detail.dramatic_score}] {detail.scene_summary}")
        lines.append(f"  角色：{'、'.join(detail.characters_visible) or '（无）'}")
        lines.append(f"  重点框：{detail.key_focus_bbox}")
        lines.append(f"  对白原文：{detail.original_text or '（无）'}")
        lines.append(f"  对白意译：{detail.translated_text or '（无）'}")
        for bubble in detail.dialogues:
            lines.append(
                f"    - {bubble.get('speaker', 'unknown')}（{bubble.get('emotion', 'neutral')}）: "
                f"{bubble.get('translated_text', '')}"
            )
        lines.append("")
    lines.append("## 其余分镜剧情压缩脉络（仅作上下文，不可引用未选中格作为高光切片）")
    for summary in summaries:
        lines.append(f"[ep{summary.episode_no:03d}|{summary.panel_count}格] {summary.summary}")
    unselected = [key for key in all_valid_keys if key not in selected_set]
    return ScriptwriterContext(
        text="\n".join(lines),
        selected_panels=selected_details,
        episode_summaries=summaries,
        unselected_panel_keys=unselected,
        tail_spoiler_keys=tail_keys,
        source_episodes=episodes,
    )
