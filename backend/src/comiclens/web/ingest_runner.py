"""M4.5-T1: Web 语料入库任务执行器（S1 抓图 → S2 切图 → S3 识图）。

一个入库任务负责某一系列若干话次的完整入库链路，按话次串行推进、不同系列
完全并行。红线：

* 同步的 OpenCV/Pillow 切图与解压一律走 ``asyncio.to_thread``，绝不阻塞
  FastAPI 事件循环，保证 SSE 进度可以实时推送；
* 每一个对外可见的字符串都经过脱敏，服务器本机绝对路径不会泄露到接口响应
  或 SSE 帧里；
* 重跑同一话次时复用 ``_global_cache/vision/`` 单格内容哈希缓存，未命中才计
  入 VLM 调用。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, load_config
from ..core.http_client import build_client
from ..core.schemas import CharacterRegistry, SeriesCatalog
from ..corpus.s0_catalog import (
    catalog_path_for,
    characters_path_for,
    save_catalog,
)
from ..corpus.s1_crawler import crawl_episode, raw_dir_for
from ..corpus.s2_segmenter import panels_dir_for, segment_episode
from ..corpus.s3_vision import DEFAULT_VISION_MODEL, VisionStats, extract_episode_vision
from .job_runner import scrub_text

__all__ = [
    "ACTIVE_STATUSES",
    "STAGE_CRAWL",
    "STAGE_DONE",
    "STAGE_SEGMENT",
    "STAGE_VISION",
    "TERMINAL_STATUSES",
    "IngestBusyError",
    "IngestEpisodeTask",
    "IngestJob",
    "IngestJobRunner",
]

TERMINAL_STATUSES = frozenset({"succeeded", "failed"})
ACTIVE_STATUSES = frozenset({"queued", "running"})

STAGE_CRAWL = "s1_crawl"
STAGE_SEGMENT = "s2_segment"
STAGE_VISION = "s3_vision"
STAGE_DONE = "done"

_CATALOG_STAGE_BY_STAGE = {
    STAGE_CRAWL: "s1_raw",
    STAGE_SEGMENT: "s2_panels",
    STAGE_VISION: "s3_vision",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class IngestBusyError(RuntimeError):
    """Raised when a series already has an active ingest job."""

    def __init__(self, *, job_id: str, series_id: str) -> None:
        super().__init__(f"系列 {series_id} 已有入库任务进行中（job_id={job_id}）")
        self.job_id = job_id
        self.series_id = series_id


@dataclass
class IngestEpisodeTask:
    """One episode scheduled inside an ingest job.

    ``episode`` 为 ``None`` 表示原始图片已经落盘（浏览器上传模式），此时跳过
    S1 抓图，直接进入 S2 切图。
    """

    episode_no: int
    episode: Any | None = None


@dataclass
class IngestJob:
    """State of one background ingest job."""

    job_id: str
    series_id: str
    series_title: str = ""
    mode: str = "remote"
    status: str = "queued"
    stage: str = "queued"
    progress: int = 0
    current_episode: int = 0
    total_episodes: int = 0
    succeeded_episodes: list[int] = field(default_factory=list)
    failed_episodes: list[int] = field(default_factory=list)
    episode_results: list[dict[str, Any]] = field(default_factory=list)
    total_panels: int = 0
    valid_panels: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    vlm_calls: int = 0
    error: str = ""
    message: str = ""
    vision_model: str = ""
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    started_at: str = ""
    finished_at: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    seq: int = 0

    def snapshot(self) -> dict[str, Any]:
        """Public snapshot shared by the REST endpoint and the SSE stream."""
        return {
            "job_id": self.job_id,
            "series_id": self.series_id,
            "series_title": self.series_title,
            "mode": self.mode,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "current_episode": self.current_episode,
            "total_episodes": self.total_episodes,
            "succeeded_episodes": list(self.succeeded_episodes),
            "failed_episodes": list(self.failed_episodes),
            "episode_results": [dict(item) for item in self.episode_results],
            "total_panels": self.total_panels,
            "valid_panels": self.valid_panels,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "vlm_calls": self.vlm_calls,
            "error": self.error,
            "message": self.message,
            "vision_model": self.vision_model,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "events": [dict(event) for event in self.events],
        }


class IngestJobRunner:
    """Background scheduler for web corpus ingest jobs."""

    def __init__(
        self,
        workspace_root: Path | str,
        *,
        http_client: Any | None = None,
        llm_client: Any | None = None,
        config: AppConfig | None = None,
        crawl_concurrency: int = 8,
        sse_poll_interval_s: float = 0.05,
    ) -> None:
        self._workspace_root = Path(workspace_root)
        self._http_client = http_client
        self._llm_client = llm_client
        self._config = config
        self._crawl_concurrency = crawl_concurrency
        self._sse_poll_interval_s = sse_poll_interval_s
        self._jobs: dict[str, IngestJob] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    @property
    def workspace_root(self) -> Path:
        return self._workspace_root

    def get_job(self, job_id: str) -> IngestJob | None:
        return self._jobs.get(job_id)

    def snapshot(self, job_id: str) -> dict[str, Any] | None:
        job = self._jobs.get(job_id)
        return job.snapshot() if job is not None else None

    def active_job_for(self, series_id: str) -> IngestJob | None:
        for job in self._jobs.values():
            if job.series_id == series_id and job.status in ACTIVE_STATUSES:
                return job
        return None

    def list_jobs(self, *, series_id: str | None = None) -> list[dict[str, Any]]:
        jobs = [
            job
            for job in self._jobs.values()
            if series_id is None or job.series_id == series_id
        ]
        jobs.sort(key=lambda job: job.created_at)
        return [job.snapshot() for job in jobs]

    # ------------------------------------------------------------------
    # 提交
    # ------------------------------------------------------------------
    def submit(
        self,
        *,
        series_id: str,
        series_title: str = "",
        mode: str = "remote",
        tasks: list[IngestEpisodeTask],
        vision_model: str | None = None,
    ) -> IngestJob:
        """Submit one ingest job; raises :class:`IngestBusyError` when busy."""
        active = self.active_job_for(series_id)
        if active is not None:
            raise IngestBusyError(job_id=active.job_id, series_id=series_id)
        job = IngestJob(
            job_id=f"ingest_{uuid.uuid4().hex[:12]}",
            series_id=series_id,
            series_title=series_title,
            mode=mode,
            total_episodes=len(tasks),
            vision_model=vision_model or DEFAULT_VISION_MODEL,
        )
        self._jobs[job.job_id] = job
        self._emit(job, "job_queued", f"已排队：{series_title or series_id}", stage="queued", progress=0)
        loop = asyncio.get_running_loop()
        self._tasks[job.job_id] = loop.create_task(self._run(job, list(tasks)))
        return job

    async def shutdown(self) -> None:
        """Cancel every running job (used on application shutdown)."""
        pending = list(self._tasks.values())
        for task in pending:
            if not task.done():
                task.cancel()
        for task in pending:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover - defensive
                pass
        self._tasks.clear()

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    async def _run(self, job: IngestJob, tasks: list[IngestEpisodeTask]) -> None:
        series_root = self._workspace_root / job.series_id
        http = self._http_client
        owns_http = False
        llm = self._llm_client
        owns_llm = False
        try:
            job.status = "running"
            job.started_at = _utc_now()
            self._emit(
                job,
                "job_started",
                f"开始入库：{job.series_title or job.series_id}",
                stage=STAGE_CRAWL if any(task.episode is not None for task in tasks) else STAGE_SEGMENT,
                progress=0,
            )
            if llm is None:
                llm = self._build_llm_client()
                owns_llm = True
            if http is None and any(task.episode is not None for task in tasks):
                http = build_client()
                await http.__aenter__()
                owns_http = True

            total = max(1, len(tasks))
            for index, task in enumerate(tasks, start=1):
                job.current_episode = task.episode_no
                self._emit(
                    job,
                    "episode_started",
                    f"第 {task.episode_no} 话开始处理",
                    progress=self._episode_progress(index - 1, total),
                )
                outcome = await self._run_episode(
                    job,
                    task,
                    series_root=series_root,
                    http=http,
                    llm=llm,
                )
                job.episode_results.append(outcome)
                if outcome["status"] == "succeeded":
                    job.succeeded_episodes.append(task.episode_no)
                else:
                    job.failed_episodes.append(task.episode_no)
                job.total_panels += int(outcome["panels_total"])
                job.valid_panels += int(outcome["valid_panels"])
                job.cache_hits += int(outcome["cache_hits"])
                job.cache_misses += int(outcome["cache_misses"])
                job.vlm_calls += int(outcome["vlm_calls"])
                self._emit(
                    job,
                    "episode_finished" if outcome["status"] == "succeeded" else "episode_failed",
                    f"第 {task.episode_no} 话"
                    + ("完成" if outcome["status"] == "succeeded" else f"失败：{outcome['error']}"),
                    progress=self._episode_progress(index, total),
                    data=outcome,
                )

            job.progress = 100
            if job.failed_episodes and not job.succeeded_episodes:
                job.status = "failed"
                job.error = f"全部 {len(job.failed_episodes)} 话入库失败"
            else:
                job.status = "succeeded"
                job.error = ""
            self._emit(
                job,
                "done",
                "入库完成" if job.status == "succeeded" else "入库失败",
                stage=STAGE_DONE,
                progress=100,
                status=job.status,
            )
        except asyncio.CancelledError:
            job.status = "failed"
            job.error = "任务被取消"
            raise
        except Exception as exc:
            job.status = "failed"
            job.error = self._scrub(f"{type(exc).__name__}: {exc}")
            self._emit(job, "failed", job.error, status="failed", progress=job.progress)
        finally:
            job.finished_at = _utc_now()
            if owns_http and http is not None:
                try:
                    await http.aclose()
                except Exception:  # pragma: no cover - defensive
                    pass
            if owns_llm and llm is not None and hasattr(llm, "aclose"):
                try:
                    await llm.aclose()
                except Exception:  # pragma: no cover - defensive
                    pass

    async def _run_episode(
        self,
        job: IngestJob,
        task: IngestEpisodeTask,
        *,
        series_root: Path,
        http: Any | None,
        llm: Any | None,
    ) -> dict[str, Any]:
        episode_no = int(task.episode_no)
        outcome: dict[str, Any] = {
            "episode_no": episode_no,
            "status": "failed",
            "stages": [],
            "panels_total": 0,
            "valid_panels": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "vlm_calls": 0,
            "images": 0,
            "error": "",
        }
        raw_dir = raw_dir_for(series_root, episode_no)
        try:
            if task.episode is not None:
                self._emit(job, STAGE_CRAWL, f"第 {episode_no} 话：抓取原图", stage=STAGE_CRAWL)
                result = await crawl_episode(
                    http,
                    task.episode,
                    raw_dir,
                    concurrency=self._crawl_concurrency,
                )
                outcome["images"] = len(result.saved) + len(result.skipped)
                if result.failures:
                    detail = "；".join(str(item.get("error", "")) for item in result.failures)
                    outcome["error"] = self._scrub(f"抓图失败：{detail}")
                    self._emit(
                        job,
                        STAGE_CRAWL,
                        f"第 {episode_no} 话抓图失败：{detail}",
                        stage=STAGE_CRAWL,
                    )
                    return outcome
                outcome["stages"].append(_CATALOG_STAGE_BY_STAGE[STAGE_CRAWL])
            else:
                outcome["images"] = len(list(raw_dir.glob("*"))) if raw_dir.is_dir() else 0
                outcome["stages"].append(_CATALOG_STAGE_BY_STAGE[STAGE_CRAWL])

            self._emit(job, STAGE_SEGMENT, f"第 {episode_no} 话：切分镜", stage=STAGE_SEGMENT)
            # 同步的 OpenCV/Pillow 切图必须离开事件循环，否则 SSE 会被卡死。
            records = await asyncio.to_thread(
                segment_episode,
                raw_dir,
                panels_dir_for(series_root, episode_no),
                series_id=job.series_id,
                episode_no=episode_no,
            )
            outcome["panels_total"] = len(records)
            outcome["valid_panels"] = sum(1 for record in records if record.is_valid)
            outcome["stages"].append(_CATALOG_STAGE_BY_STAGE[STAGE_SEGMENT])
            if not records:
                outcome["error"] = "切图失败：未切出任何分镜"
                self._emit(job, STAGE_SEGMENT, f"第 {episode_no} 话切图失败", stage=STAGE_SEGMENT)
                return outcome

            self._emit(job, STAGE_VISION, f"第 {episode_no} 话：识图", stage=STAGE_VISION)
            stats = VisionStats()
            await extract_episode_vision(
                llm,
                series_root=series_root,
                series_id=job.series_id,
                episode_no=episode_no,
                vision_model=job.vision_model or DEFAULT_VISION_MODEL,
                series_title=job.series_title,
                characters=self._load_characters(series_root),
                stats_out=stats,
            )
            outcome["cache_hits"] = stats.cache_hits
            outcome["cache_misses"] = stats.cache_misses
            outcome["vlm_calls"] = stats.vlm_calls
            outcome["stages"].append(_CATALOG_STAGE_BY_STAGE[STAGE_VISION])
            outcome["status"] = "succeeded"
            self._emit(
                job,
                STAGE_VISION,
                f"第 {episode_no} 话识图完成（缓存命中 {stats.cache_hits}，VLM 调用 {stats.vlm_calls}）",
                stage=STAGE_VISION,
            )
            self._mark_episode_ingested(series_root, episode_no, outcome["stages"])
            return outcome
        except Exception as exc:
            outcome["status"] = "failed"
            outcome["error"] = self._scrub(f"{type(exc).__name__}: {exc}")
            self._emit(
                job,
                "episode_failed",
                f"第 {episode_no} 话处理失败：{outcome['error']}",
                stage=job.stage,
            )
            return outcome

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _episode_progress(done: int, total: int) -> int:
        if total <= 0:
            return 0
        return max(0, min(100, int(100 * done / total)))

    def _scrub(self, text: str) -> str:
        return scrub_text(text, self._workspace_root)

    def _build_llm_client(self) -> Any:
        from ..providers.llm_bailian import BailianClient

        config = self._config or load_config()
        return BailianClient(config=config)

    def _load_characters(self, series_root: Path) -> CharacterRegistry | None:
        path = characters_path_for(series_root)
        if not path.is_file():
            return None
        try:
            return CharacterRegistry.model_validate(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except Exception:
            return None

    def _mark_episode_ingested(
        self, series_root: Path, episode_no: int, stages: list[str]
    ) -> None:
        path = catalog_path_for(series_root)
        if not path.is_file():
            return
        try:
            catalog = SeriesCatalog.model_validate(
                json.loads(path.read_text(encoding="utf-8"))
            )
        except Exception:
            return
        changed = False
        for item in catalog.episodes:
            if item.episode_no != episode_no:
                continue
            merged = list(dict.fromkeys([*item.ingested_stages, *stages]))
            if merged != list(item.ingested_stages):
                item.ingested_stages = merged
                changed = True
        if changed:
            save_catalog(series_root, catalog)

    def _emit(
        self,
        job: IngestJob,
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
            "current_episode": job.current_episode,
            "message": job.message,
            "timestamp": now,
        }
        if data is not None:
            event["data"] = dict(data)
        job.events.append(event)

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
