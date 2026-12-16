"""Stage 1: download or copy an episode's raw images into the corpus.

Remote pages are parsed for ordered image URLs and every downloaded file is
validated by magic bytes and Pillow before it replaces the final name. Local
episode folders import the same way without touching the network. All corpus
episode artifacts live under ``series_root/corpus/episodes/ep_NNN/``; no
absolute machine path is persisted in any metadata file.
"""

from __future__ import annotations

import asyncio
import io
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup
from PIL import Image

from ..core.http_client import headers_for_url, is_naver_url
from .s0_catalog import iter_local_images

__all__ = [
    "IMAGE_MAGIC",
    "IMAGE_EXTENSIONS",
    "MAX_IMAGE_BYTES",
    "CrawlerError",
    "ImageValidationError",
    "CrawlResult",
    "is_non_comic_static_url",
    "detect_image_format",
    "validate_image_bytes",
    "parse_image_urls",
    "image_filename",
    "raw_dir_for",
    "download_images",
    "import_local_episode",
    "crawl_episode",
    "crawl_episodes",
]


IMAGE_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "jpeg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"BM", "bmp"),
)

IMAGE_EXTENSIONS: dict[str, str] = {
    "jpeg": ".jpg",
    "png": ".png",
    "gif": ".gif",
    "webp": ".webp",
    "bmp": ".bmp",
}

MAX_IMAGE_BYTES = 32 * 1024 * 1024

_IMAGE_URL_RE = re.compile(
    r"^https?://[^\s\"']+\.(?:jpe?g|png|gif|webp|bmp)(?:\?[^\s\"']*)?$", re.IGNORECASE
)
_PLACEHOLDER_URL_RE = re.compile(
    r"(?:bg_transparency|placeholder|spacer|loading|blank)[^/]*\.(?:jpe?g|png|gif|webp)",
    re.IGNORECASE,
)
_NAVER_NON_COMIC_STATIC_RE = re.compile(
    r"/static/(?:agerate|images)/"
    r"|age_(?:\d+|all)_(?:white|black)\.(?:jpe?g|png|gif|webp)$",
    re.IGNORECASE,
)


def is_non_comic_static_url(url: str) -> bool:
    """Whether the URL is a Naver age-rating or static UI asset."""
    return is_naver_url(url) and bool(_NAVER_NON_COMIC_STATIC_RE.search(url))


class CrawlerError(RuntimeError):
    """Stage 1 download flow failure."""


class ImageValidationError(CrawlerError):
    """Image bytes failed magic-byte or Pillow verification."""


@dataclass
class CrawlResult:
    """One episode's raw download outcome."""

    episode_no: int
    episode_id: str
    raw_dir: Path
    saved: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)
    failures: list[dict[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures

    @property
    def total(self) -> int:
        return len(self.saved) + len(self.skipped) + len(self.failures)


def detect_image_format(data: bytes) -> str | None:
    if not data:
        return None
    for magic, fmt in IMAGE_MAGIC:
        if data.startswith(magic):
            return fmt
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def validate_image_bytes(data: bytes, *, deep_verify: bool = True) -> str:
    """Validate bytes by magic bytes and (optionally) a full Pillow verify."""
    if not data:
        raise ImageValidationError("图片内容为空")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageValidationError(f"图片超过大小上限（{len(data)} 字节）")
    fmt = detect_image_format(data)
    if fmt is None:
        raise ImageValidationError(f"图片头非法，前 16 字节：{data[:16]!r}")
    if deep_verify:
        try:
            with Image.open(io.BytesIO(data)) as image:
                image.verify()
        except Exception as exc:  # Pillow raises several different exception types
            raise ImageValidationError(f"图片内容损坏：{exc}") from exc
    return fmt


def parse_image_urls(html: str) -> list[str]:
    """Extract ordered, de-duplicated image URLs from a viewer page."""
    soup = BeautifulSoup(html, "lxml")
    container = soup.select_one(
        "#_imageList, div._imageList, div.image_list, div.viewer_img, #imageList, "
        "#toonLayer, div.toon_view_lst"
    )
    nodes = container.find_all("img") if container is not None else soup.find_all("img")
    urls: list[str] = []
    seen: set[str] = set()
    for node in nodes:
        src = (
            node.get("data-url")
            or node.get("data-src")
            or node.get("data-original")
            or node.get("data-lazy-src")
            or node.get("src")
            or ""
        ).strip()
        if not src or src.startswith("data:"):
            continue
        if _PLACEHOLDER_URL_RE.search(src):
            continue
        if is_non_comic_static_url(src):
            continue
        if not _IMAGE_URL_RE.match(src):
            continue
        if src in seen:
            continue
        seen.add(src)
        urls.append(src)
    return urls


def image_filename(index: int, fmt: str) -> str:
    return f"{index:03d}{IMAGE_EXTENSIONS.get(fmt, '.bin')}"


def raw_dir_for(series_dir: str | Path, episode_no: int) -> Path:
    return Path(series_dir) / "corpus" / "episodes" / f"ep_{episode_no:03d}" / "01_raw"


def _find_existing(raw_dir: Path, index: int) -> Path | None:
    for extension in IMAGE_EXTENSIONS.values():
        candidate = raw_dir / f"{index:03d}{extension}"
        if candidate.is_file():
            try:
                validate_image_bytes(candidate.read_bytes(), deep_verify=False)
            except ImageValidationError:
                continue
            return candidate
    return None


async def _fetch_and_store(
    client: httpx.AsyncClient,
    url: str,
    raw_dir: Path,
    index: int,
    *,
    deep_verify: bool,
    default_headers: dict[str, str] | None = None,
) -> tuple[Path | None, str | None]:
    headers = {**(default_headers or {}), **(headers_for_url(url) or {})}
    try:
        response = await client.get(url, headers=headers or None)
    except httpx.HTTPError as exc:
        return None, f"请求失败：{exc}"
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}"
    data = response.content
    expected = response.headers.get("content-length")
    if expected and expected.isdigit() and int(expected) != len(data):
        return None, f"响应体不完整（content-length={expected}，实际 {len(data)} 字节）"
    try:
        fmt = validate_image_bytes(data, deep_verify=deep_verify)
    except ImageValidationError as exc:
        return None, str(exc)
    target = raw_dir / image_filename(index, fmt)
    temp = raw_dir / f".{target.name}.part"
    temp.write_bytes(data)
    temp.replace(target)
    return target, None


async def _download_one(
    client: httpx.AsyncClient,
    url: str,
    raw_dir: Path,
    index: int,
    *,
    semaphore: asyncio.Semaphore,
    deep_verify: bool,
    default_headers: dict[str, str] | None = None,
) -> tuple[Path | None, str | None, bool]:
    async with semaphore:
        existing = _find_existing(raw_dir, index)
        if existing is not None:
            return existing, None, True
        path, error = await _fetch_and_store(
            client, url, raw_dir, index, deep_verify=deep_verify, default_headers=default_headers
        )
        return path, error, False


async def download_images(
    client: httpx.AsyncClient,
    urls: list[str],
    raw_dir: str | Path,
    *,
    concurrency: int = 8,
    deep_verify: bool = True,
    default_headers: dict[str, str] | None = None,
    on_progress: Callable[[int, int, int], Any] | None = None,
) -> tuple[list[Path], list[Path], list[dict[str, str]]]:
    """Download images concurrently; return ``(saved, skipped, failures)``."""
    target_dir = Path(raw_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    total = len(urls)
    lock = asyncio.Lock()
    done_count = 0
    skipped_count = 0

    async def _one(index: int, url: str) -> tuple[Path | None, str | None, bool]:
        nonlocal done_count, skipped_count
        outcome = await _download_one(
            client, url, target_dir, index, semaphore=semaphore, deep_verify=deep_verify
            , default_headers=default_headers
        )
        async with lock:
            done_count += 1
            if outcome[2]:
                skipped_count += 1
            current_done, current_skipped = done_count, skipped_count
        if on_progress is not None:
            try:
                on_progress(current_done, total, current_skipped)
            except Exception:  # noqa: BLE001 - 进度回调绝不能影响下载主流程
                pass
        return outcome

    outcomes = await asyncio.gather(*(_one(index, url) for index, url in enumerate(urls, start=1)))
    saved: list[Path] = []
    skipped: list[Path] = []
    failures: list[dict[str, str]] = []
    for url, (path, error, was_skipped) in zip(urls, outcomes):
        if error:
            failures.append({"url": url, "error": error})
            continue
        if path is None:
            failures.append({"url": url, "error": "未知失败"})
            continue
        (skipped if was_skipped else saved).append(path)
    return saved, skipped, failures


def import_local_episode(
    local_dir: str | Path,
    raw_dir: str | Path,
    *,
    episode_no: int = 1,
    episode_id: str = "",
    deep_verify: bool = True,
) -> CrawlResult:
    """Copy a local image folder into ``01_raw`` without persisting paths."""
    source = Path(local_dir).expanduser().resolve()
    target_dir = Path(raw_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    result = CrawlResult(episode_no=episode_no, episode_id=episode_id, raw_dir=target_dir)
    if not source.is_dir():
        result.failures.append({"url": "local://source", "error": "本地目录不存在"})
        return result
    images = iter_local_images(source)
    if not images:
        result.failures.append({"url": "local://source", "error": "本地目录没有可用图片"})
        return result
    for index, image in enumerate(images, start=1):
        data = image.read_bytes()
        try:
            fmt = validate_image_bytes(data, deep_verify=deep_verify)
        except ImageValidationError as exc:
            result.failures.append({"url": f"local://episode/{index:03d}", "error": str(exc)})
            continue
        target = target_dir / image_filename(index, fmt)
        temp = target_dir / f".{target.name}.part"
        temp.write_bytes(data)
        temp.replace(target)
        result.saved.append(target)
    return result


async def crawl_episode(
    client: httpx.AsyncClient,
    episode: object,
    raw_dir: str | Path,
    *,
    concurrency: int = 8,
    deep_verify: bool = True,
    imported_source_dir: Path | None = None,
    on_progress: Callable[[int, int, int], Any] | None = None,
) -> CrawlResult:
    """Fetch one catalog episode's images into ``raw_dir``.

    ``episode`` is an ``EpisodeCatalogItem``; it is duck-typed here to avoid a
    circular import. A supplied ``imported_source_dir`` short-circuits all network
    access for a locally provided episode folder.
    """
    episode_no = int(getattr(episode, "episode_no"))
    episode_source = str(getattr(episode, "source_url", "") or "").strip()
    target_dir = Path(raw_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    result = CrawlResult(episode_no=episode_no, episode_id="", raw_dir=target_dir)

    if imported_source_dir is not None:
        local_result = import_local_episode(
            imported_source_dir,
            target_dir,
            episode_no=episode_no,
            deep_verify=deep_verify,
        )
        result.saved, result.failures = local_result.saved, local_result.failures
        return result

    if episode_source.startswith("local://"):
        result.failures.append(
            {"url": episode_source, "error": "本地话次缺来源目录映射；不能从 catalog 反推本机路径"}
        )
        return result

    if bool(getattr(episode, "is_locked", False)) or not episode_source:
        result.failures.append(
            {"url": episode_source, "error": "该话次为付费/锁定章节，跳过下载"}
        )
        return result

    viewer_headers = headers_for_url(episode_source) or None
    try:
        response = await client.get(episode_source, headers=viewer_headers)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        result.failures.append({"url": episode_source, "error": f"观看页抓取失败：{exc}"})
        return result

    urls = parse_image_urls(response.text)
    if not urls:
        result.failures.append({"url": episode_source, "error": "观看页未解析到图片直链"})
        return result

    saved, skipped, failures = await download_images(
        client,
        urls,
        target_dir,
        concurrency=concurrency,
        deep_verify=deep_verify,
        default_headers=viewer_headers,
        on_progress=on_progress,
    )
    result.saved, result.skipped, result.failures = saved, skipped, failures
    return result


async def crawl_episodes(
    client: httpx.AsyncClient | None,
    episodes: list[object],
    series_dir: str | Path,
    *,
    concurrency: int = 8,
    deep_verify: bool = True,
    local_sources: Mapping[int, Path] | None = None,
    episode_concurrency: int | None = None,
) -> list[CrawlResult]:
    """Fetch all episodes concurrently with one semaphore across episodes.

    Local episode folders are supplied explicitly via ``local_sources`` keyed
    by ``episode_no`` because catalog entries only keep logical source IDs.
    A failure in one episode becomes a ``CrawlResult.failures`` entry and does
    not cancel the others.
    """
    semaphore = asyncio.Semaphore(max(1, episode_concurrency or concurrency))
    sources = local_sources or {}

    async def run_one(episode: object) -> CrawlResult:
        episode_no = int(getattr(episode, "episode_no"))
        async with semaphore:
            try:
                return await crawl_episode(
                    client,  # type: ignore[arg-type]
                    episode,
                    raw_dir_for(series_dir, episode_no),
                    concurrency=concurrency,
                    deep_verify=deep_verify,
                    imported_source_dir=sources.get(episode_no),
                )
            except Exception as exc:  # isolate one episode's unexpected failure
                return CrawlResult(
                    episode_no=episode_no,
                    episode_id="",
                    raw_dir=raw_dir_for(series_dir, episode_no),
                    failures=[{"url": "", "error": f"{type(exc).__name__}: {exc}"}],
                )

    return list(await asyncio.gather(*(run_one(episode) for episode in episodes)))
