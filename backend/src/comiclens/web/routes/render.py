"""M4-T3: compliance gate, async render job queue and SSE routes."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ...core.config import AppConfig
from ...studio.compliance import (
    ComplianceBlockedError,
    StaleComplianceReportError,
    apply_manual_override,
    assert_export_allowed,
    evaluate_script_compliance,
)
from ...studio.project_store import (
    compute_script_content_hash,
    load_compliance_report,
    load_script,
    project_root_for,
    save_compliance_report,
)
from ...studio.renderer import DRAFT_OUTPUT_RELPATH, FINAL_OUTPUT_RELPATH
from ..job_runner import (
    ProjectBusyError,
    RenderJobRunner,
    normalize_bgm_arg,
    scrub_text,
)
from ..server import ApiError, _scrub, safe_series_id, series_root_of
from .editorial import _app_config, _body_dict, _resolve_project

router = APIRouter(prefix="/api")

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_MIN_OVERRIDE_REASON_CHARS = 6


# ---------------------------------------------------------------------------
# 公共工具
# ---------------------------------------------------------------------------


def _iso_mtime(path: Path) -> str:
    return (
        datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _media_url(series_id: str, project_id: str, relpath: str) -> str:
    return f"/api/media/{series_id}/projects/{project_id}/{relpath}"


def _load_script_or_404(request: Request, series_root: Path, project_id: str) -> Any:
    try:
        return load_script(series_root, project_id)
    except FileNotFoundError as exc:
        raise ApiError(404, "尚未生成双轨脚本（script.json 不存在），请先生成剧本") from exc
    except (ValueError, TypeError) as exc:
        raise ApiError(500, "双轨脚本文件损坏：" + _scrub(str(exc), request)) from exc


def _failed_metrics(report: Any) -> list[dict[str, Any]]:
    return [
        metric.model_dump(mode="json")
        for metric in report.metrics
        if not metric.passed
    ]


def _compliance_payload(report: Any, *, stale: bool, live_hash: str) -> dict[str, Any]:
    return {
        "compliance_report": report.model_dump(mode="json"),
        "stale": stale,
        "script_content_hash": live_hash,
        "all_passed": bool(report.all_passed),
        "manual_override": bool(report.manual_override),
        "override_reason": report.override_reason,
        "failed_metrics": _failed_metrics(report),
    }


def _fresh_report(request: Request, series_root: Path, project: Any, script: Any) -> tuple[Any, bool]:
    """Return a report matching the live script hash, re-evaluating when stale.

    Returns ``(report, stale)`` where ``stale`` is True when the on-disk report
    was missing or out of date and has just been re-evaluated and saved.
    """
    live_hash = compute_script_content_hash(script)
    stored = None
    try:
        stored = load_compliance_report(series_root, project.project_id)
    except FileNotFoundError:
        stored = None
    except (ValueError, TypeError) as exc:
        raise ApiError(500, "合规报告文件损坏：" + _scrub(str(exc), request)) from exc

    if stored is not None and stored.script_content_hash == live_hash:
        return stored, False

    # 落盘报告缺失 / 哈希过期 → 以估算时长实时重评并原子落盘。
    try:
        fresh = evaluate_script_compliance(series_root, project, script)
    except Exception as exc:  # noqa: BLE001
        raise ApiError(500, "合规评估失败：" + _scrub(str(exc), request)) from exc
    save_compliance_report(series_root, project.project_id, fresh)
    return fresh, True


def _get_runner(request: Request) -> RenderJobRunner:
    runner = getattr(request.app.state, "render_runner", None)
    if isinstance(runner, RenderJobRunner):
        return runner
    if runner is not None and hasattr(runner, "submit") and hasattr(runner, "snapshot"):
        return runner
    cfg = _app_config(request)
    if not isinstance(cfg, AppConfig):
        cfg = AppConfig()
    runner = RenderJobRunner(
        request.app.state.workspace_root,
        tts_client=getattr(request.app.state, "tts_client", None),
        config=cfg,
        ffmpeg_bin=getattr(request.app.state, "ffmpeg_bin", "ffmpeg"),
    )
    request.app.state.render_runner = runner
    return runner


# ---------------------------------------------------------------------------
# 卡点 #3：合规查询 / 人工放行
# ---------------------------------------------------------------------------


@router.get("/projects/{series_id}/{project_id}/compliance")
def get_compliance(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    script = _load_script_or_404(request, series_root, project.project_id)
    live_hash = compute_script_content_hash(script)
    report, stale = _fresh_report(request, series_root, project, script)
    return _compliance_payload(report, stale=stale, live_hash=live_hash)


@router.post("/projects/{series_id}/{project_id}/compliance/override")
async def post_compliance_override(
    series_id: str, project_id: str, request: Request
) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    script = _load_script_or_404(request, series_root, project.project_id)
    body = await _body_dict(request, required=False)
    reason_raw = body.get("override_reason")
    reason = reason_raw.strip() if isinstance(reason_raw, str) else ""
    if len(reason) < _MIN_OVERRIDE_REASON_CHARS:
        raise ApiError(
            422,
            f"人工强制放行理由不能少于 {_MIN_OVERRIDE_REASON_CHARS} 个字符（当前 {len(reason)} 字）",
        )

    live_hash = compute_script_content_hash(script)
    report, _stale = _fresh_report(request, series_root, project, script)
    try:
        overridden = apply_manual_override(report, reason)
    except ValueError as exc:
        raise ApiError(422, _scrub(str(exc), request)) from exc
    save_compliance_report(series_root, project.project_id, overridden)
    return _compliance_payload(overridden, stale=False, live_hash=live_hash)


# ---------------------------------------------------------------------------
# 卡点 #3：提交渲染任务
# ---------------------------------------------------------------------------


@router.post("/projects/{series_id}/{project_id}/render")
async def post_render(series_id: str, project_id: str, request: Request) -> JSONResponse:
    series_root, project = _resolve_project(request, series_id, project_id)
    body = await _body_dict(request, required=False)

    mode_raw = body.get("mode", "draft")
    mode = mode_raw.strip().lower() if isinstance(mode_raw, str) else mode_raw
    if mode not in {"draft", "final"}:
        raise ApiError(422, "mode 仅支持 draft 或 final")
    mode = str(mode)

    script = _load_script_or_404(request, series_root, project.project_id)

    # 提交前同步校验：终版必须通过合规门禁（红灯未放行直接 409）。
    if mode == "final":
        live_hash = compute_script_content_hash(script)
        try:
            report, _stale = _fresh_report(request, series_root, project, script)
            assert_export_allowed(report, live_hash)
        except ComplianceBlockedError as exc:
            failed = [metric.model_dump(mode="json") for metric in exc.failed_metrics]
            raise ApiError(
                409,
                "合规门禁阻断终版导出，未通过指标："
                + ("、".join(f"{m['metric_id']}:{m['label']}" for m in failed) or "（未知）"),
                extra={
                    "failed_metrics": failed,
                    "failed_metric_ids": [m["metric_id"] for m in failed],
                },
            ) from exc
        except StaleComplianceReportError as exc:
            raise ApiError(
                409,
                "合规报告与当前剧本不一致，请刷新合规状态后重试",
                extra={"report_hash": exc.report_hash, "current_hash": exc.current_hash},
            ) from exc

    # BGM 归一化：绝对/相对路径统一转成 series_root 相对路径（必要时复制进全局缓存）。
    bgm_config: dict[str, str] = {}
    try:
        analysis = normalize_bgm_arg(body.get("bgm_analysis"), series_root, "analysis")
        drama = normalize_bgm_arg(body.get("bgm_drama"), series_root, "drama")
    except FileNotFoundError as exc:
        raise ApiError(422, _scrub(str(exc), request)) from exc
    if analysis:
        bgm_config["analysis_dry"] = analysis
    if drama:
        bgm_config["drama_clip"] = drama

    runner = _get_runner(request)
    try:
        job = runner.submit(
            series_root,
            series_id,
            project.project_id,
            mode=mode,
            bgm_config=bgm_config or None,
        )
    except ProjectBusyError as exc:
        raise ApiError(
            409,
            f"该项目已有渲染任务进行中（job_id={exc.job_id}），请等待其结束后再提交",
            extra={"job_id": exc.job_id},
        ) from exc
    except ValueError as exc:
        raise ApiError(422, _scrub(str(exc), request)) from exc

    snapshot = runner.snapshot(job.job_id) if hasattr(job, "job_id") else job.snapshot()
    if snapshot is None:  # pragma: no cover - defensive
        raise ApiError(500, "渲染任务创建失败")
    return JSONResponse(status_code=202, content=snapshot)


# ---------------------------------------------------------------------------
# 任务查询 / SSE / 产出
# ---------------------------------------------------------------------------


def _runner_or_404(request: Request, job_id: str) -> tuple[RenderJobRunner, dict[str, Any]]:
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ApiError(400, "非法 job_id")
    runner = _get_runner(request)
    snapshot = runner.snapshot(job_id)
    if snapshot is None:
        raise ApiError(404, f"任务不存在：{job_id}")
    return runner, snapshot


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request) -> dict[str, Any]:
    _runner, snapshot = _runner_or_404(request, job_id)
    return snapshot


@router.get("/jobs/{job_id}/events")
async def get_job_events(job_id: str, request: Request) -> StreamingResponse:
    runner, _snapshot = _runner_or_404(request, job_id)

    async def _stream():
        try:
            async for frame in runner.sse_frames(job_id):
                if await request.is_disconnected():
                    break
                yield frame
        except Exception:  # noqa: BLE001 - client disconnected / task torn down
            return

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _output_entry(
    series_root: Path, series_id: str, project_id: str, draft: bool
) -> dict[str, Any]:
    relpath = DRAFT_OUTPUT_RELPATH if draft else FINAL_OUTPUT_RELPATH
    project_root = project_root_for(series_root, project_id)
    path = project_root / relpath
    if path.is_file():
        return {
            "mode": "draft" if draft else "final",
            "ready": True,
            "relpath": f"projects/{project_id}/{relpath}",
            "url": _media_url(series_id, project_id, relpath),
            "size_bytes": path.stat().st_size,
            "updated_at": _iso_mtime(path),
        }
    return {
        "mode": "draft" if draft else "final",
        "ready": False,
        "relpath": f"projects/{project_id}/{relpath}",
        "url": None,
        "size_bytes": 0,
        "updated_at": "",
    }


@router.get("/projects/{series_id}/{project_id}/outputs")
def get_outputs(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    return {
        "series_id": series_id,
        "project_id": project.project_id,
        "draft": _output_entry(series_root, series_id, project.project_id, draft=True),
        "final": _output_entry(series_root, series_id, project.project_id, draft=False),
    }
