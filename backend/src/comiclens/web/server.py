"""FastAPI application factory for the ComicLens Studio M4 review console.

All JSON responses are built from relative paths only. The workspace root never
leaves the server; error handlers scrub any accidental absolute path from error
messages.
"""

from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

APP_VERSION = "0.1.0"

#: A series id is a single directory name under the workspace root.
_SERIES_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class ApiError(Exception):
    """Structured API error carrying a safe (path-free) user-facing detail."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.extra = dict(extra or {})


def safe_series_id(series_id: str) -> str:
    """Validate a series id against traversal / separators / drive prefixes."""
    if (
        not isinstance(series_id, str)
        or not _SERIES_ID_RE.fullmatch(series_id)
        or series_id in {".", ".."}
    ):
        raise ApiError(400, "非法 series_id（只允许字母、数字、下划线和连字符）")
    return series_id


def ensure_workspace(workspace_root: str | Path | None = None) -> Path:
    """Resolve the workspace root (explicit arg → CLS_WORKSPACE → config)."""
    raw: str | Path | None = workspace_root
    if raw is None:
        raw = os.environ.get("CLS_WORKSPACE") or None
    if raw is None:
        from ..core.config import load_config

        raw = load_config().workspace
    root = Path(raw).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def workspace_root_of(request: Request) -> Path:
    return request.app.state.workspace_root  # type: ignore[no-any-return]


def series_root_of(request: Request, series_id: str, *, must_exist: bool = True) -> Path:
    """Resolve ``workspace_root / series_id`` with strict containment checks."""
    safe_id = safe_series_id(series_id)
    root: Path = request.app.state.workspace_root
    candidate = (root / safe_id).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:  # pragma: no cover - regex already blocks escapes
        raise ApiError(400, "非法 series_id") from exc
    if must_exist and not (candidate / "corpus" / "catalog.json").is_file():
        raise ApiError(404, f"系列不存在或缺少语料：{safe_id}")
    return candidate


def _scrub(text: str, request: Request | None = None) -> str:
    """Replace any server-side absolute path fragments with safe placeholders."""
    if not text:
        return text
    roots: list[str] = []
    if request is not None:
        try:
            roots.append(str(request.app.state.workspace_root))
        except Exception:  # pragma: no cover - defensive
            pass
    try:
        roots.append(str(Path.home()))
    except Exception:  # pragma: no cover
        pass
    cleaned = text
    for value in sorted({item for item in roots if item and len(item) > 1}, key=len, reverse=True):
        cleaned = cleaned.replace(value, "<workspace>")
    cleaned = re.sub(r"(?<![\w.])/(?:Users|home|tmp|var|private|Volumes)/[^\s\"'：:）)]*", "<path>", cleaned)
    cleaned = re.sub(r"[A-Za-z]:\\[^\s\"'：:）)]*", "<path>", cleaned)
    return cleaned


def _looks_like_media_traversal(raw_path: str) -> bool:
    """Detect raw traversal / absolute-path injection on the media route.

    Runs before Starlette routing so that a client-side normalised ``..`` cannot
    silently fall through to an unrelated route.
    """
    decoded = unquote(raw_path, errors="replace")
    if "\x00" in decoded:
        return True
    if not decoded.startswith("/api/media/"):
        return False
    rest = decoded[len("/api/media/") :]
    if rest.startswith("/") or "\\" in rest or _WINDOWS_DRIVE_RE.match(rest):
        return True
    parts = rest.split("/")
    if any(part in {".", ".."} for part in parts) or len(parts) < 3:
        return True
    return False


def _json_safe_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    safe: list[dict[str, Any]] = []
    for error in exc.errors():
        safe.append(
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "参数不合法")),
                "type": str(error.get("type", "value_error")),
            }
        )
    return safe


def install_exception_handlers(app: FastAPI) -> None:
    """Unified JSON error envelope; never leaks server paths or tracebacks."""

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        payload: dict[str, Any] = {"detail": _scrub(exc.detail, request)}
        for key, value in exc.extra.items():
            if isinstance(value, str):
                payload[key] = _scrub(value, request)
            else:
                payload[key] = value
        return JSONResponse(status_code=exc.status_code, content=payload)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "请求参数校验失败",
                "errors": [
                    {
                        "loc": item["loc"],
                        "msg": _scrub(item["msg"], request),
                        "type": item["type"],
                    }
                    for item in _json_safe_errors(exc)
                ],
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) else "请求失败"
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": _scrub(detail, request)},
            headers=getattr(exc, "headers", None) or None,
        )

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:  # pragma: no cover
        return JSONResponse(
            status_code=500,
            content={"detail": "服务器内部错误，请联系管理员查看服务端日志"},
        )


def _repo_frontend_dist() -> Path:
    """Return the repository default frontend build directory."""
    return Path(__file__).resolve().parents[4] / "frontend" / "dist"


def resolve_frontend_dist(frontend_dist: str | Path | None = None) -> Path | None:
    """Resolve the frontend build directory.

    Priority: explicit argument → ``CLS_FRONTEND_DIST`` → repository default
    ``frontend/dist``. Returns ``None`` when the candidate does not exist or
    does not contain ``index.html`` (i.e. the frontend was never built).
    """
    if frontend_dist is not None:
        candidate = Path(frontend_dist)
    elif os.environ.get("CLS_FRONTEND_DIST"):
        candidate = Path(os.environ["CLS_FRONTEND_DIST"])
    else:
        candidate = _repo_frontend_dist()
    try:
        resolved = candidate.expanduser().resolve()
    except OSError:  # pragma: no cover - defensive
        return None
    if not (resolved / "index.html").is_file():
        return None
    return resolved


def _mount_frontend(app: FastAPI, dist_dir: Path) -> None:
    """Mount the built frontend: ``/assets`` static files + SPA history fallback."""
    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
    index_file = dist_dir / "index.html"

    @app.get("/{spa_path:path}", include_in_schema=False)
    async def _spa_fallback(spa_path: str) -> FileResponse:
        """Serve files from the build; unknown routes fall back to index.html."""
        if spa_path == "api" or spa_path.startswith("api/"):
            raise StarletteHTTPException(status_code=404, detail="接口不存在")
        candidate = (dist_dir / spa_path).resolve()
        try:
            candidate.relative_to(dist_dir)
        except ValueError:
            candidate = index_file
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index_file)


def create_app(
    workspace_root: str | Path | None = None,
    *,
    llm_client: Any | None = None,
    tts_client: Any | None = None,
    render_runner: Any | None = None,
    http_client: Any | None = None,
    ingest_runner: Any | None = None,
    frontend_dist: str | Path | None = None,
) -> FastAPI:
    """Build the FastAPI app rooted at ``workspace_root``.

    ``llm_client`` / ``tts_client`` / ``render_runner`` are dependency-injection
    seams for tests (M4-T2 / M4-T3 routes read them from ``app.state``).
    ``http_client`` / ``ingest_runner`` are the M4.5-T1 seams for the corpus
    ingest pipeline (directory preview + background ingest jobs).
    ``frontend_dist`` points at a built frontend (``frontend/dist``); when it is
    absent the API-only behaviour is preserved 100%.
    """
    resolved_root = ensure_workspace(workspace_root)

    @asynccontextmanager
    async def _lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        yield
        runner = getattr(app.state, "ingest_runner", None)
        if runner is not None and hasattr(runner, "shutdown"):
            await runner.shutdown()

    app = FastAPI(
        title="ComicLens Studio Review Console",
        version=APP_VERSION,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=_lifespan,
    )
    app.state.workspace_root = resolved_root
    app.state.llm_client = llm_client
    app.state.tts_client = tts_client
    app.state.render_runner = render_runner
    app.state.http_client = http_client
    app.state.config = None

    if ingest_runner is None:
        from .ingest_runner import IngestJobRunner

        ingest_runner = IngestJobRunner(
            resolved_root,
            http_client=http_client,
            llm_client=llm_client,
        )
    app.state.ingest_runner = ingest_runner

    origins = [
        item.strip()
        for item in os.environ.get(
            "CLS_CORS_ORIGINS",
            "http://127.0.0.1:5173,http://localhost:5173",
        ).split(",")
        if item.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _media_guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        raw_path = request.scope.get("raw_path", b"")
        raw_text = raw_path.decode("latin-1") if isinstance(raw_path, bytes) else str(raw_path)
        if _looks_like_media_traversal(raw_text) or _looks_like_media_traversal(request.url.path):
            return JSONResponse(status_code=400, content={"detail": "媒体路径不合法"})
        return await call_next(request)

    install_exception_handlers(app)

    from .routes.editorial import router as editorial_router
    from .routes.ingest import router as ingest_router
    from .routes.render import router as render_router
    from .routes.workspace import router as workspace_router

    app.include_router(workspace_router)
    app.include_router(editorial_router)
    app.include_router(render_router)
    app.include_router(ingest_router)

    resolved_frontend = resolve_frontend_dist(frontend_dist)
    app.state.frontend_dist = resolved_frontend
    if resolved_frontend is not None:
        _mount_frontend(app, resolved_frontend)

    return app
