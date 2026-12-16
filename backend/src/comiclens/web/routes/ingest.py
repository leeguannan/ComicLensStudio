"""M4.5-T1: Web 语料入库接口。

四个能力：

* ``POST /api/corpus/catalog/preview`` 解析远程目录，返回建议的 ``series_id``
  与话次清单；
* ``POST /api/corpus/ingest/remote`` 提交多话异步入库任务（S1 抓图 → S2 切图
  → S3 识图）；
* ``POST /api/corpus/ingest/upload`` 浏览器本地上传（ZIP 多话包 / 单话多图），
  零命令行路径输入；
* ``GET /api/ingest-jobs/{job_id}` 与 ``GET /api/ingest-jobs/{job_id}/events``
  暴露任务快照与 SSE 实时进度。

安全红线：ZIP 逐条校验成员路径（拒绝绝对路径、``..`` 穿越与符号链接），上传
只接受白名单扩展名并限制大小；所有响应与报错经 ``_scrub`` 脱敏，绝不泄露服务器
本机绝对路径。
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import stat
import tempfile
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...core.io_utils import write_bytes_atomic
from ...core.schemas import EpisodeCatalogItem, SeriesCatalog
from ...corpus.s0_catalog import (
    CatalogError,
    catalog_path_for,
    ensure_character_registry,
    fetch_series_catalog,
    normalize_catalog_url,
    parse_episode_selection,
    save_catalog,
)
from ...corpus.s1_crawler import (
    MAX_IMAGE_BYTES,
    ImageValidationError,
    image_filename,
    raw_dir_for,
    validate_image_bytes,
)
from ...studio.project_store import PROJECT_FILE
from .workspace import _episode_ingest_status, _read_json_file
from ..ingest_runner import IngestBusyError, IngestEpisodeTask, IngestJobRunner
from ..server import ApiError, _scrub, safe_series_id, series_root_of

router = APIRouter(prefix="/api")

#: 单次 ZIP 上传上限（工单口径 500MB）。
MAX_ZIP_BYTES = 500 * 1024 * 1024
#: ZIP 成员数量上限，防御 zip bomb。
MAX_ZIP_MEMBERS = 5000
#: ZIP 解压后总体积上限。
MAX_ZIP_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024

#: 允许入库的图片扩展名白名单。
ALLOWED_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_EPISODE_DIR_PATTERNS = (
    re.compile(r"^ep[_\-\s]?0*(\d{1,4})$", re.IGNORECASE),
    re.compile(r"^episode[_\-\s]?0*(\d{1,4})$", re.IGNORECASE),
    re.compile(r"^第\s*0*(\d{1,4})\s*[话話화]?$"),
    re.compile(r"^0*(\d{1,4})\s*[话話화]$"),
    re.compile(r"^0*(\d{1,4})$"),
)


class UnsafeArchiveError(ValueError):
    """Raised when a ZIP member violates the path-safety rules."""


class CatalogPreviewRequest(BaseModel):
    source_url: str = Field(..., min_length=1)
    series_id: str | None = None
    series_title: str | None = None


class RemoteIngestRequest(BaseModel):
    series_id: str = Field(..., min_length=1)
    series_title: str = ""
    source_url: str = ""
    episodes: str = Field(..., min_length=1)
    vision_model: str | None = None


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _natural_key(name: str) -> tuple[tuple[int, Any], ...]:
    """Natural sort key so ``img2.png`` sorts before ``img10.png``."""
    key: list[tuple[int, Any]] = []
    for part in re.split(r"(\d+)", name):
        if part.isdigit():
            key.append((0, int(part)))
        elif part:
            key.append((1, part.lower()))
    return tuple(key)


def _episode_no_from_dir(name: str) -> int | None:
    """Recognise ``ep_001`` / ``01`` / ``第1话`` style episode folders."""
    cleaned = name.strip()
    if not cleaned:
        return None
    for pattern in _EPISODE_DIR_PATTERNS:
        matched = pattern.match(cleaned)
        if matched:
            value = int(matched.group(1))
            return value if value >= 1 else None
    return None


def _safe_member_parts(raw_name: str) -> list[str]:
    """Validate one archive member path and return its safe path segments.

    Raises :class:`UnsafeArchiveError` for absolute paths, Windows drive
    prefixes, ``..`` traversal segments and NUL bytes.
    """
    normalized = raw_name.replace("\\", "/")
    if "\x00" in normalized:
        raise UnsafeArchiveError("压缩包成员名非法")
    if normalized.startswith("/"):
        raise UnsafeArchiveError("压缩包包含绝对路径成员")
    if _WINDOWS_DRIVE_RE.match(normalized):
        raise UnsafeArchiveError("压缩包包含绝对路径成员")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise UnsafeArchiveError("压缩包包含路径穿越成员")
    return parts


def _is_symlink_member(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return bool(mode) and stat.S_ISLNK(mode)


def _is_skippable_member(parts: list[str]) -> bool:
    """``__MACOSX/`` 与隐藏文件直接跳过。"""
    if not parts:
        return True
    if parts[0] == "__MACOSX":
        return True
    return any(part.startswith(".") for part in parts)


def _episode_for_parts(parts: list[str], *, default_episode_no: int) -> int:
    """Resolve the episode number a member belongs to."""
    for part in parts[:-1]:
        detected = _episode_no_from_dir(part)
        if detected is not None:
            return detected
    return default_episode_no


def _read_catalog_or_none(series_root: Path) -> SeriesCatalog | None:
    path = catalog_path_for(series_root)
    if not path.is_file():
        return None
    try:
        return SeriesCatalog.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return None


def _merge_episode(catalog: SeriesCatalog, item: EpisodeCatalogItem) -> None:
    for existing in catalog.episodes:
        if existing.episode_no == item.episode_no:
            merged = list(dict.fromkeys([*existing.ingested_stages, *item.ingested_stages]))
            existing.ingested_stages = merged
            existing.title = item.title or existing.title
            existing.source_url = item.source_url or existing.source_url
            existing.published_date = item.published_date or existing.published_date
            existing.is_locked = item.is_locked
            return
    catalog.episodes.append(item)
    catalog.episodes.sort(key=lambda entry: entry.episode_no)


def _runner(request: Request) -> IngestJobRunner:
    runner = getattr(request.app.state, "ingest_runner", None)
    if runner is None:  # pragma: no cover - defensive
        raise ApiError(500, "入库引擎未初始化")
    return runner


def _http_client(request: Request):
    """Return the shared HTTP client, or ``None`` when the app has none."""
    return getattr(request.app.state, "http_client", None)


@asynccontextmanager
async def _acquire_http_client(request: Request):
    """Async context yielding a usable HTTP client for the current request."""
    client = _http_client(request)
    if client is not None:
        yield client
        return
    from ...core.http_client import build_client

    client = build_client()
    try:
        yield client
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 目录预览
# ---------------------------------------------------------------------------
@router.post("/corpus/catalog/preview")
async def post_catalog_preview(
    request: Request, body: CatalogPreviewRequest
) -> dict[str, Any]:
    """Parse a remote series list page and report the episode inventory."""
    source_url = body.source_url.strip()
    if not source_url.lower().startswith(("http://", "https://")):
        raise ApiError(400, "source_url 必须以 http:// 或 https:// 开头")
    try:
        async with _acquire_http_client(request) as client:
            catalog = await fetch_series_catalog(
                client,
                source_url,
                series_id=body.series_id,
                series_title=body.series_title,
            )
    except CatalogError as exc:
        raise ApiError(400, _scrub(str(exc), request)) from exc
    except Exception as exc:  # noqa: BLE001 - network / parsing failures
        raise ApiError(502, _scrub(f"目录解析失败：{exc}", request)) from exc

    series_id = safe_series_id(catalog.series_id)
    local = _read_catalog_or_none(request.app.state.workspace_root / series_id)
    local_stages: dict[int, list[str]] = {
        item.episode_no: list(item.ingested_stages) for item in (local.episodes if local else [])
    }
    episodes = []
    for item in catalog.episodes:
        stages = local_stages.get(item.episode_no, [])
        episodes.append(
            {
                "episode_no": item.episode_no,
                "title": item.title,
                "is_locked": item.is_locked,
                "already_ingested": bool(stages),
                "ingested_stages": stages,
            }
        )
    return {
        "suggested_series_id": series_id,
        "series_title": catalog.series_title,
        "source_platform": catalog.source_platform,
        "source_url": catalog.source_url,
        "episode_count": len(episodes),
        "episodes": episodes,
    }


# ---------------------------------------------------------------------------
# 远程入库
# ---------------------------------------------------------------------------
@router.post("/corpus/ingest/remote", status_code=202)
async def post_ingest_remote(
    request: Request, body: RemoteIngestRequest
) -> dict[str, Any]:
    """Submit a background multi-episode ingest job."""
    series_id = safe_series_id(body.series_id)
    try:
        episode_nos = parse_episode_selection(body.episodes)
    except ValueError as exc:
        raise ApiError(422, _scrub(f"话次范围不合法：{exc}", request)) from exc
    if not episode_nos:
        raise ApiError(422, "话次范围为空")

    source_url = body.source_url.strip()
    series_root = series_root_of(request, series_id, must_exist=False)
    (series_root / "corpus").mkdir(parents=True, exist_ok=True)

    local = _read_catalog_or_none(series_root)
    remote: SeriesCatalog | None = None
    if source_url:
        if not source_url.lower().startswith(("http://", "https://")):
            raise ApiError(400, "source_url 必须以 http:// 或 https:// 开头")
        try:
            async with _acquire_http_client(request) as client:
                remote = await fetch_series_catalog(
                    client,
                    source_url,
                    series_id=series_id,
                    series_title=body.series_title or None,
                )
        except CatalogError as exc:
            if local is None or not local.episodes:
                raise ApiError(400, _scrub(str(exc), request)) from exc
            remote = None
        except Exception as exc:  # noqa: BLE001 - network failures
            if local is None or not local.episodes:
                raise ApiError(502, _scrub(f"目录解析失败：{exc}", request)) from exc
            remote = None

    series_title = (
        body.series_title
        or (remote.series_title if remote else "")
        or (local.series_title if local else "")
        or series_id
    )
    catalog = SeriesCatalog(
        schema_version="1.0",
        series_id=series_id,
        series_title=series_title,
        source_platform=(
            remote.source_platform if remote else (local.source_platform if local else "local")
        ),
        source_url=(
            normalize_catalog_url(source_url)
            if source_url
            else (remote.source_url if remote else (local.source_url if local else ""))
        ),
        source_language=(
            remote.source_language if remote else (local.source_language if local else "ko")
        ),
        episodes=[],
    )
    if local:
        for item in local.episodes:
            catalog.episodes.append(item.model_copy(deep=True))
    if remote:
        for item in remote.episodes:
            _merge_episode(catalog, item.model_copy(deep=True))

    known = {item.episode_no: item for item in catalog.episodes}
    tasks: list[IngestEpisodeTask] = []
    for episode_no in episode_nos:
        item = known.get(episode_no)
        if item is None:
            raise ApiError(422, f"目录中不存在第 {episode_no} 话")
        tasks.append(IngestEpisodeTask(episode_no=episode_no, episode=item))

    save_catalog(series_root, catalog)
    ensure_character_registry(series_root, series_id)

    runner = _runner(request)
    try:
        job = runner.submit(
            series_id=series_id,
            series_title=series_title,
            mode="remote",
            tasks=tasks,
            vision_model=body.vision_model,
        )
    except IngestBusyError as exc:
        raise ApiError(409, f"该系列已有入库任务进行中（job_id={exc.job_id}）") from exc
    return {"job_id": job.job_id, "status": job.status, "snapshot": job.snapshot()}


# ---------------------------------------------------------------------------
# 本地上传
# ---------------------------------------------------------------------------
def _write_raw_images(series_root: Path, episode_no: int, payloads: list[bytes]) -> list[str]:
    """Write validated image bytes into ``01_raw`` and return the file names."""
    raw_dir = raw_dir_for(series_root, episode_no)
    raw_dir.mkdir(parents=True, exist_ok=True)
    stored: list[str] = []
    for index, data in enumerate(payloads, start=1):
        fmt = validate_image_bytes(data)
        name = image_filename(index, fmt)
        write_bytes_atomic(raw_dir / name, data)
        stored.append(name)
    return stored


def _process_zip_archive(
    zip_path: Path, series_root: Path, *, default_episode_no: int
) -> dict[int, list[str]]:
    """Validate then extract a ZIP archive into ``corpus/episodes/ep_NNN/01_raw``.

    The whole archive is validated *before* a single byte is written, so a
    malicious archive can never leave a partial or out-of-tree write behind.
    """
    plan: list[tuple[int, str, str]] = []
    total_size = 0
    with zipfile.ZipFile(zip_path) as archive:
        members = archive.infolist()
        if len(members) > MAX_ZIP_MEMBERS:
            raise UnsafeArchiveError("压缩包成员过多")
        for info in members:
            if info.is_dir():
                continue
            if _is_symlink_member(info):
                raise UnsafeArchiveError("压缩包包含符号链接成员")
            parts = _safe_member_parts(info.filename)
            if not parts or _is_skippable_member(parts):
                continue
            suffix = Path(parts[-1]).suffix.lower()
            if suffix not in ALLOWED_IMAGE_SUFFIXES:
                continue
            total_size += int(info.file_size)
            if total_size > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise UnsafeArchiveError("压缩包解压后体积超过上限")
            episode_no = _episode_for_parts(parts, default_episode_no=default_episode_no)
            if episode_no < 1:
                raise UnsafeArchiveError("压缩包内含非法话次号")
            plan.append((episode_no, info.filename, suffix))

        if not plan:
            raise UnsafeArchiveError("压缩包内没有可用的漫画图片")

        # Pass 1: validate every image payload before writing anything.
        for episode_no, member_name, _suffix in plan:
            with archive.open(member_name) as handle:
                data = handle.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise ImageValidationError(f"图片超过大小上限（{len(data)} 字节）")
            try:
                validate_image_bytes(data)
            except ImageValidationError as exc:
                raise ImageValidationError(f"{Path(member_name).name}：{exc}") from exc

        # Pass 2: write the validated images into the workspace.
        grouped: dict[int, list[bytes]] = {}
        for episode_no, member_name, _suffix in plan:
            with archive.open(member_name) as handle:
                data = handle.read(MAX_IMAGE_BYTES + 1)
            grouped.setdefault(episode_no, []).append(data)

    stored: dict[int, list[str]] = {}
    for episode_no, payloads in sorted(grouped.items()):
        stored[episode_no] = _write_raw_images(series_root, episode_no, payloads)
    return stored


async def _store_upload(upload: UploadFile, *, max_bytes: int) -> tuple[Path, int]:
    """Stream one upload into a temporary file, enforcing the size limit."""
    folder = Path(tempfile.mkdtemp(prefix="cls_ingest_"))
    target = folder / "payload.bin"
    size = 0
    try:
        with target.open("wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ApiError(413, f"上传文件超过大小上限（{max_bytes // (1024 * 1024)}MB）")
                handle.write(chunk)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder, size


@router.post("/corpus/ingest/upload", status_code=202)
async def post_ingest_upload(
    request: Request,
    series_id: str = Form(...),
    series_title: str = Form(""),
    upload_mode: str = Form(...),
    episode_no: str | None = Form(None),
    files: list[UploadFile] = File(...),
) -> dict[str, Any]:
    """Accept a browser upload (ZIP archive or single-episode images)."""
    safe_id = safe_series_id(series_id)
    mode = (upload_mode or "").strip().lower()
    if mode not in {"zip", "images"}:
        raise ApiError(422, "upload_mode 只支持 zip 或 images")
    if not files:
        raise ApiError(422, "请至少选择一个文件")

    resolved_episode = 1
    if mode == "images":
        if episode_no is None or not str(episode_no).strip():
            raise ApiError(422, "images 模式必须提供 episode_no")
        try:
            resolved_episode = int(str(episode_no).strip())
        except ValueError as exc:
            raise ApiError(422, "episode_no 必须为正整数") from exc
        if resolved_episode < 1:
            raise ApiError(422, "episode_no 必须为正整数")

    series_root = series_root_of(request, safe_id, must_exist=False)
    (series_root / "corpus").mkdir(parents=True, exist_ok=True)

    stored: dict[int, list[str]] = {}
    if mode == "zip":
        upload = files[0]
        name = (upload.filename or "").strip()
        if Path(name).suffix.lower() != ".zip":
            raise ApiError(422, "zip 模式只接受 .zip 压缩包")
        if len(files) > 1:
            raise ApiError(422, "zip 模式请只上传一个压缩包")
        folder, _size = await _store_upload(upload, max_bytes=MAX_ZIP_BYTES)
        try:
            stored = await asyncio.to_thread(
                _process_zip_archive,
                folder / "payload.bin",
                series_root,
                default_episode_no=resolved_episode,
            )
        except UnsafeArchiveError as exc:
            raise ApiError(400, _scrub(str(exc), request)) from exc
        except ImageValidationError as exc:
            raise ApiError(422, _scrub(f"图片校验失败：{exc}", request)) from exc
        except zipfile.BadZipFile as exc:
            raise ApiError(422, "压缩包已损坏，无法解析") from exc
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    else:
        payloads: list[tuple[str, bytes]] = []
        for upload in files:
            name = (upload.filename or "").strip()
            if not name:
                raise ApiError(422, "存在无名文件")
            suffix = Path(name).suffix.lower()
            if suffix not in ALLOWED_IMAGE_SUFFIXES:
                raise ApiError(422, f"不支持的文件类型：{suffix or name}")
            data = await upload.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise ApiError(413, "单张图片超过大小上限（32MB）")
            try:
                validate_image_bytes(data)
            except ImageValidationError as exc:
                raise ApiError(422, _scrub(f"图片校验失败：{exc}", request)) from exc
            payloads.append((name, data))
        payloads.sort(key=lambda item: _natural_key(item[0]))
        stored = {
            resolved_episode: _write_raw_images(
                series_root, resolved_episode, [data for _name, data in payloads]
            )
        }

    if not stored:
        raise ApiError(422, "没有可入库的图片")

    catalog = _read_catalog_or_none(series_root) or SeriesCatalog(
        schema_version="1.0",
        series_id=safe_id,
        series_title=series_title or safe_id,
        source_platform="local",
        source_url="",
        source_language="ko",
        episodes=[],
    )
    catalog.series_id = safe_id
    if series_title:
        catalog.series_title = series_title
    for number in sorted(stored):
        _merge_episode(
            catalog,
            EpisodeCatalogItem(
                episode_no=number,
                title=f"第{number}话",
                source_url=f"local://ep_{number:03d}",
                published_date="",
                is_locked=False,
                ingested_stages=["s1_raw"],
            ),
        )
    save_catalog(series_root, catalog)
    ensure_character_registry(series_root, safe_id)

    tasks = [
        IngestEpisodeTask(episode_no=number, episode=None) for number in sorted(stored)
    ]
    runner = _runner(request)
    try:
        job = runner.submit(
            series_id=safe_id,
            series_title=catalog.series_title,
            mode="upload",
            tasks=tasks,
            vision_model=None,
        )
    except IngestBusyError as exc:
        raise ApiError(409, f"该系列已有入库任务进行中（job_id={exc.job_id}）") from exc
    return {
        "job_id": job.job_id,
        "status": job.status,
        "episodes": sorted(stored),
        "snapshot": job.snapshot(),
    }


# ---------------------------------------------------------------------------
# 任务查询与 SSE
# ---------------------------------------------------------------------------
@router.get("/ingest-jobs/{job_id}")
async def get_ingest_job(request: Request, job_id: str) -> dict[str, Any]:
    runner = _runner(request)
    snapshot = runner.snapshot(job_id)
    if snapshot is None:
        raise ApiError(404, "入库任务不存在")
    return snapshot


@router.get("/series/{series_id}/ingest-jobs/active")
async def get_active_ingest_job(request: Request, series_id: str) -> dict[str, Any]:
    """返回该系列当前正在运行/排队的入库任务快照，供前端刷新后接回进度条。"""
    safe_series_id(series_id)
    series_root = series_root_of(request, series_id, must_exist=False)
    if not series_root.is_dir() and not (series_root / "corpus").is_dir():
        raise ApiError(404, f"系列不存在：{series_id}")
    runner = _runner(request)
    job = runner.active_job_for(series_id)
    if job is None:
        return {"active": False, "job": None}
    return {"active": True, "job": job.snapshot()}


@router.get("/ingest-jobs/{job_id}/events")
async def get_ingest_job_events(request: Request, job_id: str) -> StreamingResponse:
    runner = _runner(request)
    if runner.get_job(job_id) is None:
        raise ApiError(404, "入库任务不存在")

    async def _stream():
        try:
            async for frame in runner.sse_frames(job_id):
                if await request.is_disconnected():
                    break
                yield frame
        except Exception:  # noqa: BLE001 - client disconnected
            return

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/series/{series_id}/episodes")
async def get_series_episodes(request: Request, series_id: str) -> dict[str, Any]:
    """List every catalog episode with ingest status, usage and a thumbnail URL."""
    series_root = series_root_of(request, series_id)
    catalog = _read_catalog_or_none(series_root)
    if catalog is None:  # pragma: no cover - series_root_of already checks
        raise ApiError(404, "系列不存在或缺少语料")

    used_by: dict[int, list[str]] = {}
    projects_dir = series_root / "projects"
    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir(), key=lambda p: p.name):
            project_file = child / PROJECT_FILE
            if not child.is_dir() or not project_file.is_file():
                continue
            data = _read_json_file(project_file)
            if not isinstance(data, dict):
                continue
            episodes = data.get("source_episodes")
            if not isinstance(episodes, list):
                continue
            for number in episodes:
                if isinstance(number, int) and not isinstance(number, bool):
                    used_by.setdefault(number, [])
                    if child.name not in used_by[number]:
                        used_by[number].append(child.name)

    episodes: list[dict[str, Any]] = []
    ready_count = 0
    partial_count = 0
    for item in catalog.episodes:
        ingest_status = _episode_ingest_status(
            series_root, item.episode_no, list(item.ingested_stages)
        )
        if ingest_status == "ready":
            ready_count += 1
        elif ingest_status == "partial":
            partial_count += 1
        panels_path = (
            series_root
            / "corpus"
            / "episodes"
            / f"ep_{item.episode_no:03d}"
            / "02_panels"
            / "panels.json"
        )
        vision_path = (
            series_root
            / "corpus"
            / "episodes"
            / f"ep_{item.episode_no:03d}"
            / "03_vision"
            / "vision.json"
        )
        valid_panel_count = 0
        total_panels = 0
        thumbnail_url = ""
        if panels_path.is_file():
            try:
                manifest = json.loads(panels_path.read_text(encoding="utf-8"))
            except Exception:
                manifest = {}
            total_panels = int(manifest.get("total_panels") or 0)
            valid_panel_count = int(manifest.get("valid_panel_count") or 0)
            for panel in manifest.get("panels") or []:
                if (
                    not panel.get("is_blank")
                    and not panel.get("is_ultra_thin")
                    and not panel.get("is_blacklisted")
                    and panel.get("image_relpath")
                ):
                    thumbnail_url = f"/api/media/{series_id}/{panel['image_relpath']}"
                    break
        vision_panel_count = 0
        if vision_path.is_file():
            try:
                vision = json.loads(vision_path.read_text(encoding="utf-8"))
                vision_panel_count = len(vision.get("panels") or [])
            except Exception:
                vision_panel_count = 0
        episodes.append(
            {
                "episode_no": item.episode_no,
                "title": item.title,
                "source_url": item.source_url,
                "is_locked": item.is_locked,
                "ingested_stages": list(item.ingested_stages),
                "total_panels": total_panels,
                "valid_panel_count": valid_panel_count,
                "vision_panel_count": vision_panel_count,
                "thumbnail_url": thumbnail_url,
                "ingest_status": ingest_status,
                "used_by_projects": sorted(used_by.get(item.episode_no, [])),
            }
        )
    return {
        "series_id": catalog.series_id,
        "series_title": catalog.series_title,
        "episode_count": len(episodes),
        "ready_count": ready_count,
        "partial_count": partial_count,
        "episodes": episodes,
    }
