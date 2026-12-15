"""M1-T7: batch corpus ingest orchestrator (S1 -> S2 -> S3)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.config import AppConfig, load_config
from ..core.http_client import build_client
from ..core.schemas import CharacterRegistry, EpisodeCatalogItem, SeriesCatalog
from ..providers.llm_bailian import BailianClient
from .s0_catalog import CatalogError, load_catalog, save_catalog
from .s1_crawler import crawl_episodes
from .s2_segmenter import panels_dir_for, segment_episode
from .s3_vision import VisionStats, extract_episode_vision

__all__ = [
    "EpisodeIngestResult",
    "IngestReport",
    "parse_episode_selection",
    "ingest_episodes",
]

STAGE_RAW = "s1_raw"
STAGE_PANELS = "s2_panels"
STAGE_VISION = "s3_vision"


def parse_episode_selection(spec: "str | Iterable[int]") -> list[int]:
    """Normalize ``"1-5,8"`` or an integer iterable into a sorted unique list."""
    if isinstance(spec, str):
        from .s0_catalog import parse_episode_selection as _parse

        return _parse(spec)
    numbers = sorted({int(item) for item in spec})
    if not numbers or any(number < 1 for number in numbers):
        raise ValueError("话次必须为正整数")
    return numbers


@dataclass
class EpisodeIngestResult:
    """Per-episode outcome of the S1 -> S2 -> S3 chain."""

    episode_no: int
    ok: bool
    stages: list[str] = field(default_factory=list)
    panels_total: int = 0
    panels_valid: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    vlm_calls: int = 0
    error: str = ""


@dataclass
class IngestReport:
    """Structured summary returned by :func:`ingest_episodes`."""

    series_id: str
    results: list[EpisodeIngestResult] = field(default_factory=list)
    elapsed_s: float = 0.0

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.results)

    @property
    def succeeded(self) -> list[int]:
        return [result.episode_no for result in self.results if result.ok]

    @property
    def failed(self) -> list[int]:
        return [result.episode_no for result in self.results if not result.ok]

    @property
    def total_panels(self) -> int:
        return sum(result.panels_total for result in self.results)

    @property
    def valid_panels(self) -> int:
        return sum(result.panels_valid for result in self.results)

    @property
    def cache_hits(self) -> int:
        return sum(result.cache_hits for result in self.results)

    @property
    def cache_misses(self) -> int:
        return sum(result.cache_misses for result in self.results)

    @property
    def vlm_calls(self) -> int:
        return sum(result.vlm_calls for result in self.results)

    def summary(self) -> str:
        lines = [
            f"系列 {self.series_id}：成功 {len(self.succeeded)} 话"
            f"（{', '.join(f'ep{n:03d}' for n in self.succeeded) or '无'}），"
            f"失败 {len(self.failed)} 话"
            f"（{', '.join(f'ep{n:03d}' for n in self.failed) or '无'}）",
            f"总格数 {self.total_panels}，有效格数 {self.valid_panels}，"
            f"VLM 缓存命中 {self.cache_hits}，缓存未命中 {self.cache_misses}，"
            f"VLM 调用 {self.vlm_calls}，耗时 {self.elapsed_s:.2f}s",
        ]
        for result in self.results:
            if result.ok:
                lines.append(
                    f"  ep{result.episode_no:03d}: ok stages={','.join(result.stages)} "
                    f"panels={result.panels_valid}/{result.panels_total} "
                    f"cache_hits={result.cache_hits} cache_misses={result.cache_misses} "
                    f"vlm_calls={result.vlm_calls}"
                )
            else:
                lines.append(f"  ep{result.episode_no:03d}: FAILED stages={','.join(result.stages)} error={result.error}")
        return "\n".join(lines)


def _load_characters(series_root: Path) -> CharacterRegistry | None:
    path = series_root / "corpus" / "characters.json"
    if not path.is_file():
        return None
    import json

    try:
        return CharacterRegistry.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return None


async def _ingest_one(
    *,
    series_root: Path,
    catalog: SeriesCatalog,
    episode: EpisodeCatalogItem,
    http_client: Any,
    llm_client: Any,
    local_sources: Mapping[int, Path] | None,
    vision_model: str,
    crawl_concurrency: int,
    batch_size: int | None,
    characters: CharacterRegistry | None,
) -> EpisodeIngestResult:
    episode_no = episode.episode_no
    result = EpisodeIngestResult(episode_no=episode_no, ok=False)
    try:
        crawl = await crawl_episodes(
            http_client,
            [episode],
            series_root,
            concurrency=crawl_concurrency,
            local_sources=local_sources,
            episode_concurrency=1,
        )
        crawl_result = crawl[0]
        if not crawl_result.ok:
            details = "; ".join(f"{item.get('url', '')}: {item.get('error', '')}" for item in crawl_result.failures)
            result.error = f"S1 抓取失败：{details or '未知错误'}"
            return result
        if not (crawl_result.saved or crawl_result.skipped):
            result.error = "S1 抓取失败：没有可用图片"
            return result
        result.stages.append(STAGE_RAW)

        raw_dir = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}" / "01_raw"
        records = segment_episode(
            raw_dir,
            panels_dir_for(series_root, episode_no),
            series_id=catalog.series_id,
            episode_no=episode_no,
        )
        result.panels_total = len(records)
        result.panels_valid = sum(1 for record in records if record.is_valid)
        if not records:
            result.error = "S2 切图失败：没有切出任何分镜"
            return result
        result.stages.append(STAGE_PANELS)

        stats = VisionStats()
        await extract_episode_vision(
            llm_client,
            series_root=series_root,
            series_id=catalog.series_id,
            episode_no=episode_no,
            vision_model=vision_model,
            series_title=catalog.series_title,
            characters=characters,
            batch_size=batch_size,
            stats_out=stats,
        )
        result.cache_hits = stats.cache_hits
        result.cache_misses = stats.cache_misses
        result.vlm_calls = stats.vlm_calls
        result.stages.append(STAGE_VISION)
        result.ok = True
        return result
    except Exception as exc:  # isolate one episode's failure
        result.ok = False
        result.error = f"{type(exc).__name__}: {exc}"
        return result


async def ingest_episodes(
    series_root: str | Path,
    series_id: str,
    episodes: "Sequence[int] | str",
    *,
    local_sources: "Mapping[int, Path] | None" = None,
    http_client: Any | None = None,
    llm_client: Any | None = None,
    config: AppConfig | None = None,
    vision_model: str | None = None,
    concurrency: int = 4,
    crawl_concurrency: int = 8,
    batch_size: int | None = None,
    characters: CharacterRegistry | None = None,
    update_catalog: bool = True,
) -> IngestReport:
    """Ingest the selected episodes through S1, S2 and S3.

    Episodes run concurrently with a shared semaphore; there is no series-wide
    lock. One episode's failure is recorded in its result and never discards
    the artifacts or progress of the other episodes.
    """
    started = time.perf_counter()
    root = Path(series_root).expanduser().resolve()
    numbers = parse_episode_selection(episodes)
    catalog = load_catalog(root)
    if catalog.series_id != series_id:
        raise CatalogError(f"目录中的 series_id 为 {catalog.series_id!r}，与请求的 {series_id!r} 不一致")
    episodes_by_no = {item.episode_no: item for item in catalog.episodes}
    missing = [number for number in numbers if number not in episodes_by_no]
    if missing:
        raise CatalogError(f"目录中不存在话次：{', '.join(str(n) for n in missing)}")

    cfg = config or load_config()
    resolved_vision_model = vision_model or cfg.model.vision_model
    registry = characters if characters is not None else _load_characters(root)

    owns_http = False
    http = http_client
    if http is None:
        http = build_client(referer=None)
        await http.__aenter__()
        owns_http = True
    owns_llm = False
    llm = llm_client
    if llm is None:
        llm = BailianClient(config=cfg)
        owns_llm = True

    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def run_one(episode: EpisodeCatalogItem) -> EpisodeIngestResult:
        async with semaphore:
            return await _ingest_one(
                series_root=root,
                catalog=catalog,
                episode=episode,
                http_client=http,
                llm_client=llm,
                local_sources=local_sources,
                vision_model=resolved_vision_model,
                crawl_concurrency=crawl_concurrency,
                batch_size=batch_size,
                characters=registry,
            )

    try:
        results = list(
            await asyncio.gather(*(run_one(episodes_by_no[number]) for number in numbers))
        )
        if owns_llm and hasattr(llm, "aclose"):
            await llm.aclose()
            owns_llm = False
    finally:
        if owns_llm and hasattr(llm, "aclose"):
            await llm.aclose()
        if owns_http and http is not None:
            await http.__aexit__(None, None, None)

    report = IngestReport(
        series_id=series_id,
        results=results,
        elapsed_s=time.perf_counter() - started,
    )

    if update_catalog:
        by_no = {result.episode_no: result for result in results}
        updated_episodes: list[EpisodeCatalogItem] = []
        for item in catalog.episodes:
            result = by_no.get(item.episode_no)
            if result is None:
                updated_episodes.append(item)
                continue
            stages = list(result.stages)
            updated_episodes.append(
                item.model_copy(update={"ingested_stages": stages})
            )
        updated = catalog.model_copy(update={"episodes": updated_episodes})
        save_catalog(root, updated)

    return report
