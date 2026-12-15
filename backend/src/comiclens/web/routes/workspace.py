"""Workspace, series, character registry, project creation and media routes."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse
from pydantic import ValidationError

from ...core.schemas import CharacterRegistry, ProjectConfig, SeriesCatalog, validate_relpath
from ...studio.project_store import (
    ProjectStoreError,
    init_project,
    load_compliance_report,
    load_editorial_plan,
    load_project,
    validate_project_id,
)
from ...studio.tts_engine import (
    load_character_registry,
    save_character_registry,
)
from ..server import (
    APP_VERSION,
    ApiError,
    safe_series_id,
    series_root_of,
)

router = APIRouter(prefix="/api")

_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".wav": "audio/wav",
    ".mp4": "video/mp4",
}


def _iso_mtime(path: Path) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _read_catalog(series_root: Path) -> SeriesCatalog | None:
    path = series_root / "corpus" / "catalog.json"
    if not path.is_file():
        return None
    try:
        return SeriesCatalog.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def _project_summary(series_root: Path, project_dir: Path) -> dict[str, Any] | None:
    project_file = project_dir / "project.json"
    if not project_file.is_file():
        return None
    try:
        project = load_project(series_root, project_dir.name)
    except (OSError, ValueError, TypeError, ProjectStoreError):
        return None
    plan_approved = False
    try:
        plan_approved = bool(load_editorial_plan(series_root, project_dir.name).approved)
    except (OSError, ValueError, TypeError, FileNotFoundError):
        plan_approved = False
    compliance_passed = False
    try:
        report = load_compliance_report(series_root, project_dir.name)
        compliance_passed = bool(report.all_passed)
    except (OSError, ValueError, TypeError, FileNotFoundError):
        compliance_passed = False
    out_dir = project_dir / "05_out"
    return {
        "project_id": project.project_id,
        "mode": project.mode,
        "source_episodes": list(project.source_episodes),
        "plan_approved": plan_approved,
        "compliance_passed": compliance_passed,
        "has_draft": (out_dir / "draft.mp4").is_file(),
        "has_final": (out_dir / "final.mp4").is_file(),
    }


def _summarize_series(series_root: Path) -> dict[str, Any] | None:
    catalog = _read_catalog(series_root)
    if catalog is None:
        return None
    ingested_episodes: list[int] = []
    for item in catalog.episodes:
        episode_dir = series_root / "corpus" / "episodes" / f"ep_{item.episode_no:03d}"
        if (episode_dir / "02_panels" / "panels.json").is_file():
            ingested_episodes.append(item.episode_no)
    projects: list[dict[str, Any]] = []
    projects_dir = series_root / "projects"
    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir():
                continue
            try:
                validate_project_id(child.name)
            except ValueError:
                continue
            summary = _project_summary(series_root, child)
            if summary is not None:
                projects.append(summary)
    return {
        "series_id": catalog.series_id,
        "series_title": catalog.series_title,
        "episode_count": len(catalog.episodes),
        "ingested_episodes": ingested_episodes,
        "projects": projects,
    }


def _workspace_listing(request: Request) -> list[dict[str, Any]]:
    root: Path = request.app.state.workspace_root
    items: list[dict[str, Any]] = []
    if not root.is_dir():
        return items
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            safe_series_id(child.name)
        except ApiError:
            continue
        summary = _summarize_series(child)
        if summary is not None:
            items.append(summary)
    return items


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": APP_VERSION}


@router.get("/series")
def list_series(request: Request) -> list[dict[str, Any]]:
    return _workspace_listing(request)


@router.get("/series/{series_id}/characters")
def get_characters(series_id: str, request: Request) -> dict[str, Any]:
    series_root = series_root_of(request, series_id)
    registry = load_character_registry(series_root, series_id=series_id)
    return registry.model_dump(mode="json")


@router.put("/series/{series_id}/characters")
async def put_characters(series_id: str, request: Request) -> dict[str, Any]:
    series_root = series_root_of(request, series_id)
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(422, "请求体必须是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "角色表必须是 JSON 对象")
    data = dict(payload)
    data.setdefault("series_id", series_id)
    if data.get("series_id") != series_id:
        raise ApiError(422, "角色表 series_id 与请求路径不一致")
    try:
        registry = CharacterRegistry.model_validate(data)
    except ValidationError as exc:
        raise ApiError(422, "角色表校验失败", extra={"errors": _safe_errors(exc)}) from exc
    save_character_registry(series_root, registry)
    return registry.model_dump(mode="json")


def _safe_errors(exc: ValidationError) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for error in exc.errors():
        result.append(
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "参数不合法")),
                "type": str(error.get("type", "value_error")),
            }
        )
    return result


@router.post("/series/{series_id}/projects", status_code=201)
async def create_project(series_id: str, request: Request) -> dict[str, Any]:
    series_root = series_root_of(request, series_id)
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(422, "请求体必须是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "请求体必须是 JSON 对象")
    mode = str(payload.get("mode") or "deep_commentary")
    if mode == "promo_hook":
        raise ApiError(501, "promo_hook 模式将在 v2 阶段实现，当前仅支持 deep_commentary")
    if mode != "deep_commentary":
        raise ApiError(400, f"不支持的 mode：{mode}")
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise ApiError(422, "project_id 不能为空")
    try:
        validate_project_id(project_id)
    except ValueError as exc:
        raise ApiError(422, str(exc)) from exc
    episodes_raw = payload.get("source_episodes")
    if not isinstance(episodes_raw, list) or not episodes_raw:
        raise ApiError(422, "source_episodes 必须是非空整数列表")
    try:
        source_episodes = [int(item) for item in episodes_raw]
    except (TypeError, ValueError) as exc:
        raise ApiError(422, "source_episodes 必须为正整数列表") from exc
    if not all(isinstance(item, int) and not isinstance(item, bool) and item >= 1 for item in source_episodes):
        raise ApiError(422, "source_episodes 必须为正整数列表")
    try:
        config: ProjectConfig = init_project(
            series_root,
            series_id=series_id,
            project_id=project_id,
            source_episodes=source_episodes,
            mode=mode,
            thresholds=payload.get("thresholds"),
        )
    except NotImplementedError as exc:
        raise ApiError(501, str(exc)) from exc
    except ProjectStoreError as exc:
        raise ApiError(400, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(422, str(exc)) from exc
    return config.model_dump(mode="json")


@router.get("/media/{series_id}/{relpath:path}")
def get_media(series_id: str, relpath: str, request: Request) -> FileResponse:
    """Serve a series-scoped asset; rejects traversal, absolute and unknown types."""
    try:
        safe_series_id(series_id)
        series_root = series_root_of(request, series_id)
    except ApiError:
        raise
    if "\x00" in relpath or "\\" in relpath:
        raise ApiError(400, "媒体路径不合法")
    try:
        validate_relpath(relpath)
    except ValueError as exc:
        raise ApiError(400, "媒体路径不合法") from exc
    if relpath.startswith("/") or (len(relpath) > 1 and relpath[1] == ":"):
        raise ApiError(400, "媒体路径不合法")
    target = (series_root / relpath).resolve()
    try:
        target.relative_to(series_root)
    except ValueError as exc:
        raise ApiError(403, "媒体路径越界") from exc
    suffix = target.suffix.lower()
    if suffix not in _MEDIA_TYPES:
        raise ApiError(403, "仅允许访问图片 / WAV / MP4 资产")
    if not target.is_file():
        raise ApiError(404, "媒体文件不存在")
    media_type = _MEDIA_TYPES.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=media_type, filename=None)
