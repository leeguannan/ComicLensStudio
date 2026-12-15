"""M4-T3: in-memory async render job scheduler for the review console.

A job runs the complete M3 chain (visual cards -> TTS -> timeline -> native
FFmpeg render) in a background asyncio task.  Jobs are keyed by
``(series_id, project_id)``: one active job per project, while different
projects may render in parallel.  Progress is exposed as an append-only event
log that the SSE endpoint streams until the job reaches a terminal state.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..studio.renderer import render_project
from ..studio.timeline_builder import build_timeline
from ..studio.tts_engine import synthesize_project_tts
from ..studio.visual_cards import render_project_visual_cards

TERMINAL_STATUSES = frozenset({"succeeded", "failed"})
ACTIVE_STATUSES = frozenset({"queued", "running"})

STAGE_VISUAL_CARDS = "visual_cards"
STAGE_TTS = "tts"
STAGE_TIMELINE = "timeline"
STAGE_RENDER = "render"
STAGE_DONE = "done"

_ABS_PATH_RE = re.compile(
    r"(?<![\w.])/(?:Users|home|tmp|var|private|Volumes)/[^\s\"'：:）)]*"
)
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'：:）)]*")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def scrub_text(text: str, workspace_root: Path | str | None = None) -> str:
    """Replace host absolute path fragments with safe placeholders."""
    if not text:
        return text
    cleaned = str(text)
    roots: list[str] = []
    if workspace_root is not None:
        roots.append(str(workspace_root))
    try:
        roots.append(str(Path.home()))
    except Exception:  # pragma: no cover - defensive
        pass
    for value in sorted({item for item in roots if item and len(item) > 1}, key=len, reverse=True):
        cleaned = cleaned.replace(value, "<workspace>")
    cleaned = _ABS_PATH_RE.sub("<path>", cleaned)
    cleaned = _WINDOWS_PATH_RE.sub("<path>", cleaned)
    return cleaned


class ProjectBusyError(RuntimeError):
    """Raised when submitting a render for a project that already has an active job."""

    def __init__(self, *, job_id: str, project_id: str) -> None:
        super().__init__(f"项目 {project_id} 已有渲染任务进行中（job_id={job_id}）")
        self.job_id = job_id
        self.project_id = project_id


def normalize_bgm_arg(value: str | None, series_root: Path, key: str) -> str | None:
    """Normalize a user-supplied BGM path to a series-relative path.

    Absolute host paths are copied into ``series_root/_global_cache/bgm/`` so
    that no absolute path ever enters persisted timeline JSON.
    """
    if not value:
        return None
    raw = Path(str(value)).expanduser()
    if not raw.is_absolute():
        candidate = series_root / raw
        if candidate.is_file():
            return raw.as_posix()
        raw = candidate
    if not raw.is_file():
        raise FileNotFoundError(f"找不到 BGM 文件：{value}")
    try:
        rel = raw.resolve().relative_to(series_root.resolve())
        return rel.as_posix()
    except ValueError:
        pass
    target_dir = series_root / "_global_cache" / "bgm"
    target_dir.mkdir(parents=True, exist_ok=True)
    suffix = raw.suffix or ".wav"
    target = target_dir / f"{key}{suffix}"
    if not target.is_file() or target.stat().st_size != raw.stat().st_size:
        shutil.copyfile(raw, target)
    return target.relative_to(series_root).as_posix()


@dataclass
class RenderJob:
    """Mutable in-memory snapshot of one render job."""

    job_id: str
    series_id: str
    project_id: str
    mode: str
    status: str = "queued"
    stage: str = STAGE_VISUAL_CARDS
    progress: int = 0
    message: str = "已入队，等待执行"
    error: str = ""
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    output_url: str = ""
    output_relpath: str = ""
    duration_ms: int = 0
    timeline_duration_ms: int = 0
    tts_cache_hit_rate: float = 0.0
    tts_cache_hits: int = 0
    tts_cache_misses: int = 0
    segment_cache_hit_rate: float = 0.0
    segment_cache_hits: int = 0
    segment_cache_misses: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)
    seq: int = 0
    updated_at: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "series_id": self.series_id,
            "project_id": self.project_id,
            "mode": self.mode,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "message": self.message,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
            "output_url": self.output_url,
            "output_relpath": self.output_relpath,
            "duration_ms": self.duration_ms,
            "timeline_duration_ms": self.timeline_duration_ms,
            "tts_cache_hit_rate": round(self.tts_cache_hit_rate, 4),
            "tts_cache_hits": self.tts_cache_hits,
            "tts_cache_misses": self.tts_cache_misses,
            "segment_cache_hit_rate": round(self.segment_cache_hit_rate, 4),
            "segment_cache_hits": self.segment_cache_hits,
            "segment_cache_misses": self.segment_cache_misses,
            "events": [dict(event) for event in self.events],
        }


class RenderJobRunner:
    """In-memory scheduler for background render jobs (one active per project)."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        tts_client: Any | None = None,
        config: Any | None = None,
        ffmpeg_bin: str = "ffmpeg",
        visual_cards_fn: Callable[..., Any] | None = None,
        synthesize_fn: Callable[..., Any] | None = None,
        build_timeline_fn: Callable[..., Any] | None = None,
        render_fn: Callable[..., Any] | None = None,
        sse_poll_interval_s: float = 0.05,
    ) -> None:
        self._workspace_root = Path(workspace_root).expanduser().resolve()
        self._tts_client = tts_client
        self._config = config
        self._ffmpeg_bin = ffmpeg_bin
        self._visual_cards_fn = visual_cards_fn or render_project_visual_cards
        self._synthesize_fn = synthesize_fn or synthesize_project_tts
        self._build_timeline_fn = build_timeline_fn or build_timeline
        self._render_fn = render_fn or render_project
        self._sse_poll_interval_s = sse_poll_interval_s
        self._jobs: dict[str, RenderJob] = {}
        self._active_by_project: dict[tuple[str, str], str] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    # ------------------------------------------------------------------
    # 提交与查询
    # ------------------------------------------------------------------

    def submit(
        self,
        series_root: str | Path,
        series_id: str,
        project_id: str,
        *,
        mode: str = "draft",
        bgm_config: Mapping[str, str] | None = None,
    ) -> RenderJob:
        """Create a queued job and schedule it on the current event loop."""
        if mode not in {"draft", "final"}:
            raise ValueError(f"不支持的渲染模式：{mode!r}")
        key = (series_id, project_id)
        active_id = self._active_by_project.get(key)
        if active_id is not None:
            existing = self._jobs.get(active_id)
            if existing is not None and existing.status in ACTIVE_STATUSES:
                raise ProjectBusyError(job_id=active_id, project_id=project_id)
            self._active_by_project.pop(key, None)

        job_id = f"job_{uuid.uuid4().hex[:16]}"
        now = _utc_now()
        job = RenderJob(
            job_id=job_id,
            series_id=series_id,
            project_id=project_id,
            mode=mode,
            created_at=now,
            updated_at=now,
        )
        self._jobs[job_id] = job
        self._active_by_project[key] = job_id
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - submit is always called on a loop
            self._active_by_project.pop(key, None)
            raise
        task = loop.create_task(
            self._run(job, Path(series_root).expanduser().resolve(), dict(bgm_config or {}))
        )
        self._tasks[job_id] = task
        return job

    def get_job(self, job_id: str) -> RenderJob | None:
        return self._jobs.get(job_id)

    def snapshot(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        return job.snapshot() if job is not None else None

    def active_job_for(self, series_id: str, project_id: str) -> str | None:
        active_id = self._active_by_project.get((series_id, project_id))
        if active_id is None:
            return None
        job = self._jobs.get(active_id)
        if job is None or job.status not in ACTIVE_STATUSES:
            return None
        return active_id

    def list_jobs(self) -> list[dict[str, Any]]:
        return [job.snapshot() for job in self._jobs.values()]

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # 内部：事件与执行
    # ------------------------------------------------------------------

    def _scrub(self, text: str) -> str:
        return scrub_text(text, self._workspace_root)

    def _emit(
        self,
        job: RenderJob,
        etype: str,
        message: str = "",
        *,
        stage: str | None = None,
        progress: int | None = None,
        status: str | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        if stage is not None:
            job.stage = stage
        if progress is not None:
            job.progress = max(0, min(100, int(progress)))
        if status is not None:
            job.status = status
        if message:
            job.message = self._scrub(message)
        job.seq += 1
        now = _utc_now()
        job.updated_at = now
        event: dict[str, Any] = {
            "seq": job.seq,
            "type": etype,
            "job_id": job.job_id,
            "status": job.status,
            "stage": job.stage,
            "progress": job.progress,
            "message": job.message,
            "timestamp": now,
        }
        if data:
            for key, value in data.items():
                event[key] = value
        job.events.append(event)

    async def _run(
        self,
        job: RenderJob,
        series_root: Path,
        bgm_config: dict[str, str],
    ) -> None:
        key = (job.series_id, job.project_id)
        try:
            job.status = "running"
            job.started_at = _utc_now()
            draft = job.mode == "draft"
            mode_label = "草稿 960x540@15fps" if draft else "终版 1920x1080@30fps"

            # 1) 视觉卡预渲染
            self._emit(
                job, "stage", "开始预渲染视觉卡（title_card / annotation_zoom / split_compare）",
                stage=STAGE_VISUAL_CARDS, progress=5,
            )
            rendered_script = await asyncio.to_thread(
                self._visual_cards_fn, series_root, job.project_id
            )
            card_count = 0
            beats = getattr(rendered_script, "beats", None) or []
            for beat in beats:
                visual = getattr(beat, "visual", None)
                if visual is not None and getattr(visual, "rendered_card_relpath", ""):
                    card_count += 1
            self._emit(
                job, "progress", f"视觉卡预渲染完成（渲染卡片 {card_count} 张）",
                stage=STAGE_VISUAL_CARDS, progress=25,
            )

            # 2) 多音色 TTS 全局缓存合成
            self._emit(
                job, "stage", "开始多音色 TTS 配音合成（全局缓存，M3-T2/T3）",
                stage=STAGE_TTS, progress=35,
            )
            manifest = await self._synthesize_fn(
                series_root,
                job.project_id,
                client=self._tts_client,
                config=self._config,
            )
            hits = int(getattr(manifest, "cache_hits", 0) or 0)
            misses = int(getattr(manifest, "cache_misses", 0) or 0)
            total = hits + misses
            job.tts_cache_hits = hits
            job.tts_cache_misses = misses
            job.tts_cache_hit_rate = (hits / total) if total else 0.0
            self._emit(
                job,
                "progress",
                f"TTS 合成完成（缓存命中 {hits}/{total}，时长口径 actual_tts）",
                stage=STAGE_TTS,
                progress=60,
                data={"tts_cache_hit_rate": round(job.tts_cache_hit_rate, 4)},
            )

            # 3) 时间轴与双声场混音规划
            self._emit(
                job, "stage", "开始组装时间轴与双声场 BGM/SFX 规划",
                stage=STAGE_TIMELINE, progress=65,
            )
            timeline = await asyncio.to_thread(
                self._build_timeline_fn,
                series_root,
                job.project_id,
                manifest,
                bgm_config=bgm_config or None,
            )
            job.timeline_duration_ms = int(getattr(timeline, "total_duration_ms", 0) or 0)
            self._emit(
                job,
                "progress",
                f"时间轴完成（总时长 {job.timeline_duration_ms / 1000:.2f}s）",
                stage=STAGE_TIMELINE,
                progress=75,
                data={"timeline_duration_ms": job.timeline_duration_ms},
            )

            # 4) 原生 FFmpeg 渲染与封装
            self._emit(
                job, "stage", f"开始原生 FFmpeg 渲染与封装（{mode_label}）",
                stage=STAGE_RENDER, progress=80,
            )
            result = await asyncio.to_thread(
                self._render_fn,
                series_root,
                job.project_id,
                draft=draft,
                ffmpeg_bin=self._ffmpeg_bin,
            )
            output_relpath = str(getattr(result, "output_relpath", "") or "")
            if not output_relpath:
                output_relpath = "05_out/draft.mp4" if draft else "05_out/final.mp4"
            job.output_relpath = output_relpath
            job.output_url = (
                f"/api/media/{job.series_id}/projects/{job.project_id}/{output_relpath}"
            )
            job.duration_ms = int(getattr(result, "duration_ms", 0) or job.timeline_duration_ms)
            seg_hits = int(getattr(result, "segment_cache_hits", 0) or 0)
            seg_misses = int(getattr(result, "segment_cache_misses", 0) or 0)
            seg_total = seg_hits + seg_misses
            job.segment_cache_hits = seg_hits
            job.segment_cache_misses = seg_misses
            job.segment_cache_hit_rate = (
                float(getattr(result, "segment_cache_hit_rate", 0.0))
                if seg_total
                else 0.0
            )
            self._emit(
                job,
                "progress",
                f"成片封装完成：{output_relpath}",
                stage=STAGE_RENDER,
                progress=95,
                data={
                    "output_url": job.output_url,
                    "duration_ms": job.duration_ms,
                    "segment_cache_hit_rate": round(job.segment_cache_hit_rate, 4),
                },
            )

            job.finished_at = _utc_now()
            self._emit(
                job,
                "done",
                "渲染任务完成",
                stage=STAGE_DONE,
                progress=100,
                status="succeeded",
                data={
                    "output_url": job.output_url,
                    "duration_ms": job.duration_ms,
                    "tts_cache_hit_rate": round(job.tts_cache_hit_rate, 4),
                    "segment_cache_hit_rate": round(job.segment_cache_hit_rate, 4),
                },
            )
        except asyncio.CancelledError:
            job.status = "failed"
            job.error = "渲染任务被取消"
            job.finished_at = _utc_now()
            self._emit(job, "error", job.error, status="failed")
            self._emit(job, "done", "渲染任务已取消", status="failed")
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced through job snapshot
            job.status = "failed"
            job.error = self._scrub(f"{type(exc).__name__}: {exc}")
            job.finished_at = _utc_now()
            self._emit(job, "error", f"渲染失败：{job.error}", status="failed")
            self._emit(job, "done", "渲染任务失败终止", status="failed")
        finally:
            if self._active_by_project.get(key) == job.job_id:
                self._active_by_project.pop(key, None)
            self._tasks.pop(job.job_id, None)

    # ------------------------------------------------------------------
    # SSE
    # ------------------------------------------------------------------

    def sse_frames(self, job_id: str):
        """Async generator yielding SSE frames for a job until it terminates."""
        return self._sse_generator(job_id)

    async def _sse_generator(self, job_id: str):
        job = self._jobs.get(job_id)
        if job is None:
            return
        last_seq = 0
        while True:
            # 快照拷贝，避免迭代期间事件追加导致遗漏或重复
            pending = [dict(event) for event in job.events if event["seq"] > last_seq]
            for event in pending:
                last_seq = int(event["seq"])
                payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                yield f"event: {event['type']}\ndata: {payload}\n\n"
            if job.status in TERMINAL_STATUSES and not any(
                event["seq"] > last_seq for event in job.events
            ):
                return
            await asyncio.sleep(self._sse_poll_interval_s)
