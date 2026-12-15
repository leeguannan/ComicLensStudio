"""Plane 2 project workspace management for ComicLens Studio.

A project lives at ``series_root / "projects" / project_id`` and aggregates a
range of already-ingested corpus episodes into one film. This module owns the
project directory layout, atomic persistence of the locked artifacts
(``project.json``, editorial plan, script, compliance report), the deterministic
script content hash and the last-episode spoiler boundary.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.io_utils import write_json_atomic
from ..core.panel_resolver import PanelResolver
from ..core.schemas import (
    ComplianceReport,
    ComplianceThresholds,
    EditorialPlan,
    ProjectConfig,
    ProjectScript,
)

__all__ = [
    "ProjectStoreError",
    "project_root_for",
    "validate_project_id",
    "init_project",
    "load_project",
    "save_editorial_plan",
    "load_editorial_plan",
    "save_script",
    "load_script",
    "save_compliance_report",
    "load_compliance_report",
    "compute_script_content_hash",
    "compute_tail_spoiler_keys",
]

PROJECT_FILE = "project.json"
EDITORIAL_PLAN_RELPATH = "01_plan/editorial_plan.json"
SCRIPT_RELPATH = "02_script/script.json"
COMPLIANCE_REPORT_RELPATH = "02_script/compliance_report.json"
PROJECT_SUBDIRS = (
    "01_plan",
    "02_script",
    "03_visuals/cards",
    "04_timeline",
    "05_out",
)


class ProjectStoreError(RuntimeError):
    """Project workspace is invalid or incomplete."""


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with a ``Z`` suffix."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def validate_project_id(project_id: str) -> str:
    """Reject empty, separator-carrying and traversing project ids."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError("project_id 不能为空")
    if project_id in {".", ".."}:
        raise ValueError(f"非法 project_id：{project_id!r}")
    if any(sep in project_id for sep in ("/", "\\")) or ".." in project_id:
        raise ValueError(f"非法 project_id：{project_id!r}（禁止路径分隔符与 ..）")
    if project_id != project_id.strip():
        raise ValueError(f"非法 project_id：{project_id!r}")
    return project_id


def project_root_for(series_root: str | Path, project_id: str) -> Path:
    """Return ``series_root / "projects" / project_id`` after validation."""
    safe_id = validate_project_id(project_id)
    return Path(series_root).expanduser().resolve() / "projects" / safe_id


def _normalize_source_episodes(source_episodes: Sequence[int]) -> list[int]:
    episodes: list[int] = []
    for item in source_episodes:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            raise ValueError(f"source_episodes 必须为正整数：{item!r}")
        episodes.append(item)
    if not episodes:
        raise ValueError("source_episodes 不能为空")
    return sorted(set(episodes))


def _corpus_paths(series_root: Path, episode_no: int) -> tuple[Path, Path, Path]:
    episode_dir = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"
    return (
        episode_dir / "02_panels" / "panels.json",
        episode_dir / "03_vision" / "vision.json",
        episode_dir,
    )


def _validate_corpus_ready(series_root: Path, source_episodes: Sequence[int]) -> None:
    catalog_path = series_root / "corpus" / "catalog.json"
    if not catalog_path.is_file():
        raise ProjectStoreError(f"缺少语料目录：corpus/catalog.json（{catalog_path.name}）")
    try:
        catalog_raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        catalog_episodes = {int(item["episode_no"]) for item in catalog_raw.get("episodes", [])}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ProjectStoreError(f"catalog.json 不合法：{exc}") from exc

    for episode_no in source_episodes:
        if episode_no not in catalog_episodes:
            raise ProjectStoreError(f"source_episodes 中的话次不存在于 catalog.json：ep{episode_no:03d}")
        panels_path, vision_path, _ = _corpus_paths(series_root, episode_no)
        if not panels_path.is_file():
            raise ProjectStoreError(f"话次 ep{episode_no:03d} 缺少 panels.json")
        if not vision_path.is_file():
            raise ProjectStoreError(f"话次 ep{episode_no:03d} 缺少 vision.json")


def init_project(
    series_root: str | Path,
    *,
    series_id: str,
    project_id: str,
    source_episodes: Sequence[int],
    mode: str = "deep_commentary",
    thresholds: ComplianceThresholds | Mapping[str, Any] | None = None,
) -> ProjectConfig:
    """Create (or refresh) a project workspace and atomically write project.json."""
    if mode == "promo_hook":
        raise NotImplementedError("promo_hook 将在 v2 阶段实现")
    if mode != "deep_commentary":
        raise ValueError(f"不支持的项目模式：{mode!r}")
    validate_project_id(project_id)
    if not isinstance(series_id, str) or not series_id.strip():
        raise ValueError("series_id 不能为空")

    root = Path(series_root).expanduser().resolve()
    episodes = _normalize_source_episodes(source_episodes)
    _validate_corpus_ready(root, episodes)

    if thresholds is None:
        threshold_config = ComplianceThresholds()
    elif isinstance(thresholds, ComplianceThresholds):
        threshold_config = thresholds
    else:
        threshold_config = ComplianceThresholds.model_validate(dict(thresholds))

    config = ProjectConfig(
        project_id=project_id,
        series_id=series_id,
        mode="deep_commentary",  # type: ignore[arg-type]
        source_episodes=episodes,
        thresholds=threshold_config,
        created_at=utc_now_iso(),
    )
    project_root = project_root_for(root, project_id)
    for subdir in PROJECT_SUBDIRS:
        (project_root / subdir).mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        project_root / PROJECT_FILE,
        config.model_dump(mode="json"),
    )
    return config


def _load_model(path: Path, model: type, label: str):
    if not path.is_file():
        raise FileNotFoundError(f"找不到{label}：{path.name}")
    data = json.loads(path.read_text(encoding="utf-8"))
    return model.model_validate(data)


def _save_model(path: Path, value: Any) -> Path:
    return write_json_atomic(path, value.model_dump(mode="json"))


def load_project(series_root: str | Path, project_id: str) -> ProjectConfig:
    root = project_root_for(series_root, project_id)
    return _load_model(root / PROJECT_FILE, ProjectConfig, "项目配置 project.json")


def save_editorial_plan(
    series_root: str | Path, project_id: str, plan: EditorialPlan
) -> Path:
    root = project_root_for(series_root, project_id)
    return _save_model(root / EDITORIAL_PLAN_RELPATH, plan)


def load_editorial_plan(series_root: str | Path, project_id: str) -> EditorialPlan:
    root = project_root_for(series_root, project_id)
    return _load_model(root / EDITORIAL_PLAN_RELPATH, EditorialPlan, "选题策划 editorial_plan.json")


def save_script(series_root: str | Path, project_id: str, script: ProjectScript) -> Path:
    root = project_root_for(series_root, project_id)
    return _save_model(root / SCRIPT_RELPATH, script)


def load_script(series_root: str | Path, project_id: str) -> ProjectScript:
    root = project_root_for(series_root, project_id)
    return _load_model(root / SCRIPT_RELPATH, ProjectScript, "双轨脚本 script.json")


def save_compliance_report(
    series_root: str | Path, project_id: str, report: ComplianceReport
) -> Path:
    root = project_root_for(series_root, project_id)
    return _save_model(root / COMPLIANCE_REPORT_RELPATH, report)


def load_compliance_report(series_root: str | Path, project_id: str) -> ComplianceReport:
    root = project_root_for(series_root, project_id)
    return _load_model(
        root / COMPLIANCE_REPORT_RELPATH, ComplianceReport, "合规审计报告 compliance_report.json"
    )


def compute_script_content_hash(script: ProjectScript) -> str:
    """SHA-256 (lowercase hex) over the canonical JSON of the script content.

    ``visual.rendered_card_relpath`` is a *derived* field backfilled by the
    M3 visual-card pre-render step (its filename embeds a content hash of the
    copy it was rendered from).  Per the M3-T1 spec, backfilling that path
    must NOT change ``script_content_hash`` — otherwise every render would
    invalidate the compliance report and any audited manual override.  The
    field is therefore excluded from the fingerprint payload; the copy it
    derives from (``card_headline`` / ``card_subtext`` / ``panel_keys`` /
    ``annotation_bbox`` / ``compare_labels``) is still covered.
    """
    beats: list[dict[str, Any]] = []
    for beat in script.beats:
        data = beat.model_dump(mode="json")
        visual = data.get("visual")
        if isinstance(visual, dict):
            visual.pop("rendered_card_relpath", None)
        beats.append(data)
    payload = {
        "project_id": script.project_id,
        "mode": script.mode,
        "selected_title": script.selected_title,
        "beats": beats,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_tail_spoiler_keys(
    resolver: PanelResolver,
    source_episodes: Sequence[int],
    tail_ratio: float = 0.15,
) -> list[str]:
    """Return panel keys in the final episode's trailing spoiler zone."""
    episodes = list(source_episodes)
    if not episodes or tail_ratio <= 0:
        return []
    last_ep = max(episodes)
    valid_panels = resolver.list_valid_panels([last_ep])
    if not valid_panels:
        return []
    count = max(1, math.ceil(len(valid_panels) * float(tail_ratio)))
    return [panel.panel_key for panel in valid_panels[-count:]]
