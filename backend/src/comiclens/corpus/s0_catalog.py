"""Stage 0: series catalog parsing, local import and corpus registration.

Produces ``<series_root>/corpus/catalog.json`` (SeriesCatalog) and initialises
an empty ``corpus/characters.json``. Local sources are stored as logical
``local://ep_NNN`` identifiers; no machine absolute paths are persisted.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from bs4.element import Tag

from ..core.http_client import headers_for_url
from ..core.io_utils import write_json_atomic
from ..core.schemas import (
    CharacterRegistry,
    EpisodeCatalogItem,
    SeriesCatalog,
    validate_relpath,
)

MAX_PAGES = 200
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})

__all__ = [
    "MAX_PAGES",
    "IMAGE_SUFFIXES",
    "CatalogError",
    "EpisodeRange",
    "parse_episode_range",
    "parse_range_header",
    "parse_episode_selection",
    "normalize_catalog_url",
    "series_id_from_url",
    "series_title_from_url",
    "CatalogParser",
    "fetch_series_catalog",
    "iter_local_images",
    "local_episode_dirs",
    "import_local_catalog",
    "catalog_path_for",
    "characters_path_for",
    "load_catalog",
    "save_catalog",
    "ensure_character_registry",
    "local_episode_source",
]


class CatalogError(RuntimeError):
    """Stage 0 catalog fetch or registration failure."""


@dataclass(frozen=True)
class EpisodeRange:
    """Episode number range such as ``1-50``."""

    start: int
    end: int

    @property
    def count(self) -> int:
        return max(0, self.end - self.start + 1)

    def contains(self, episode_no: int) -> bool:
        return self.start <= episode_no <= self.end

    def __str__(self) -> str:
        return f"{self.start}-{self.end}"


_RANGE_RE = re.compile(r"(?P<start>\d{1,4})\s*[-~～—]\s*(?P<end>\d{1,4})")
_DATE_LIKE_RE = re.compile(r"^\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?$")
_RANGE_HEADER_RE = re.compile(
    r"^(?:episodes?|chapters?|ch\.|no\.?)?\s*(?P<start>\d{1,4})\s*[-~～—]\s*(?P<end>\d{1,4})"
    r"(?:\s*(?:话|회|eps?))?$",
    re.IGNORECASE,
)
_EPISODE_NO_TEXT_RE = re.compile(r"(?:episode|ep\.?|第)\s*#?\s*(?P<no>\d{1,4})", re.IGNORECASE)


def parse_episode_range(text: str) -> EpisodeRange | None:
    if not text:
        return None
    stripped = text.strip()
    if _DATE_LIKE_RE.match(stripped):
        return None
    match = _RANGE_RE.search(stripped)
    if not match:
        return None
    start, end = int(match.group("start")), int(match.group("end"))
    if end < start:
        start, end = end, start
    return EpisodeRange(start, end)


def parse_range_header(text: str) -> EpisodeRange | None:
    if not text:
        return None
    stripped = " ".join(text.split())
    if _DATE_LIKE_RE.match(stripped):
        return None
    match = _RANGE_HEADER_RE.match(stripped)
    if not match:
        return None
    start, end = int(match.group("start")), int(match.group("end"))
    if end < start:
        start, end = end, start
    return EpisodeRange(start, end)


def parse_episode_selection(spec: str) -> list[int]:
    """Parse ``"1-5,8,10-12"`` into a sorted, de-duplicated list of ints."""
    numbers: set[int] = set()
    for chunk in re.split(r"[,，\s]+", (spec or "").strip()):
        if not chunk:
            continue
        rng = parse_episode_range(chunk)
        if rng is not None:
            if rng.start < 1:
                raise ValueError(f"话次必须从 1 开始：{chunk!r}")
            numbers.update(range(rng.start, rng.end + 1))
            continue
        if chunk.isdigit():
            value = int(chunk)
            if value < 1:
                raise ValueError(f"话次必须为正整数：{chunk!r}")
            numbers.add(value)
            continue
        raise ValueError(f"无法解析话次区间：{chunk!r}")
    return sorted(numbers)


def _slug_from_url(url: str) -> str:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    parts = [part for part in parts if part.lower() not in {"en", "zh", "kr", "ja"}]
    if parts and parts[-1].lower() in {"list", "viewer", "detail"}:
        parts = parts[:-1]
    slug = parts[-1] if parts else ""
    return re.sub(r"[^0-9a-zA-Z]+", "_", slug).strip("_").lower()


def _naver_title_id(url: str) -> str | None:
    if "naver" not in (urlparse(url).hostname or "").lower():
        return None
    query = parse_qs(urlparse(url).query)
    raw = (query.get("titleId") or [""])[0].strip()
    return raw if raw.isdigit() else None


def normalize_catalog_url(url: str) -> str:
    """Normalise any Naver entry URL to the mobile ascending list page."""
    if not url:
        return url
    title_id = _naver_title_id(url)
    if title_id is None:
        return url
    return f"https://m.comic.naver.com/webtoon/list?titleId={title_id}&sortOrder=ASC"


def series_id_from_url(list_url: str) -> str:
    query = parse_qs(urlparse(list_url).query)
    title_no = (query.get("title_no") or [""])[0]
    if title_no.isdigit():
        return f"wt_{title_no}"
    title_id = _naver_title_id(list_url)
    if title_id is not None:
        return f"nv_{title_id}"
    slug = _slug_from_url(list_url)
    return f"wt_{slug}" if slug else "wt_unknown"


def series_title_from_url(list_url: str) -> str:
    title_id = _naver_title_id(list_url)
    if title_id is not None:
        return f"Naver Webtoon {title_id}"
    slug = _slug_from_url(list_url)
    if not slug:
        return "未命名作品"
    return " ".join(word.capitalize() for word in slug.split("_"))


_TITLE_SELECTORS = (
    ".subj",
    ".episode_title",
    ".title .name",
    ".tit",
    ".title",
    "strong",
    "p",
)
_DATE_SELECTORS = (
    ".date",
    ".date_wrap",
    ".subj_date",
    ".info .date",
    ".txt_date",
    "time",
)
_EPISODE_LINK_MARKERS = ("/viewer", "episode_no=", "/webtoon/detail", "/detail?")
_EPISODE_ITEM_SELECTORS = (
    "li._episodeItem",
    "li.detail_list_item",
    "ul.detail_list > li",
    "tr.detail_list_item",
    "ul.section_episode_list > li.item",
    "ul.section_episode_list > li",
)


def _is_episode_link(href: str) -> bool:
    return any(marker in href for marker in _EPISODE_LINK_MARKERS)


def _episode_no_from_url(href: str) -> int | None:
    parsed = urlparse(href)
    query = parse_qs(parsed.query)
    for key in ("episode_no", "no"):
        raw = (query.get(key) or [""])[0]
        if raw.isdigit():
            return int(raw)
    match = re.search(r"/ep-(\d+)", parsed.path)
    if match:
        return int(match.group(1))
    return None


def _episode_no_from_text(text: str) -> int | None:
    match = _EPISODE_NO_TEXT_RE.search(text or "")
    return int(match.group("no")) if match else None


def _episode_item_containers(soup: BeautifulSoup) -> list[Tag]:
    containers: list[Tag] = []
    seen: set[int] = set()
    for selector in _EPISODE_ITEM_SELECTORS:
        for node in soup.select(selector):
            if id(node) in seen:
                continue
            seen.add(id(node))
            containers.append(node)
    return containers


def _episode_no_from_attr(container: Tag) -> int | None:
    for attribute in ("data-episode-no", "data-episodeid", "data-no", "data-volume-no"):
        raw = (container.get(attribute) or "").strip()
        if raw.isdigit():
            return int(raw)
    return None


def _container_of(anchor: Tag) -> Tag:
    return anchor.find_parent("li") or anchor.find_parent("tr") or anchor.find_parent("div") or anchor


def _extract_title(container: Tag, anchor: Tag) -> str:
    for selector in _TITLE_SELECTORS:
        node = container.select_one(selector)
        if node is None:
            continue
        text = node.get_text(" ", strip=True)
        if text and not _DATE_LIKE_RE.match(text):
            return text
    text = (anchor.get("title") or "").strip()
    return text or anchor.get_text(" ", strip=True)


def _extract_date(container: Tag) -> str:
    for selector in _DATE_SELECTORS:
        node = container.select_one(selector)
        if node is not None:
            text = node.get_text(" ", strip=True)
            if text:
                return text
    return ""


def _is_locked(container: Tag) -> bool:
    classes = " ".join(container.get("class") or []).lower()
    if "lock" in classes:
        return True
    if container.select_one("[class*='lock' i]") is not None:
        return True
    text = container.get_text(" ", strip=True).lower()
    return any(marker in text for marker in ("preview", "locked", "members only", "유료만화", "쿠키"))


def _is_placeholder_href(href: str) -> bool:
    stripped = (href or "").strip()
    return not stripped or stripped.startswith("#") or stripped.lower().startswith("javascript")


def _is_disabled_anchor(anchor: Tag) -> bool:
    if anchor.has_attr("disabled"):
        return True
    classes = [str(value).lower() for value in (anchor.get("class") or [])]
    return any("disabled" in value for value in classes)


def _contains_episode_link(tag: Tag) -> bool:
    return any(_is_episode_link((a.get("href") or "").strip()) for a in tag.find_all("a"))


def _viewer_url_for(list_url: str, href: str) -> str:
    if _is_placeholder_href(href):
        return ""
    return urljoin(list_url, href)


class CatalogParser:
    """Series catalog HTML -> structured episode items."""

    @staticmethod
    def parse_series_title(html: str) -> str:
        soup = BeautifulSoup(html, "lxml")
        for selector in ("h1.subj", "h1", "meta[property='og:title']", "title"):
            node = soup.select_one(selector)
            if node is None:
                continue
            text = (node.get("content") or "").strip() if node.name == "meta" else node.get_text(" ", strip=True)
            if not text:
                continue
            text = re.split(r"\s*[|｜]\s*WEBTOON", text, flags=re.IGNORECASE)[0].strip()
            text = re.split(r"\s*::\s*", text)[0].strip()
            text = re.split(r"\s+(?:[-–]\s*)?네이버\s*웹툰$", text)[0].strip()
            if text:
                return text
        return ""

    @staticmethod
    def parse_episodes(html: str, *, list_url: str, series_id: str) -> list[EpisodeCatalogItem]:
        soup = BeautifulSoup(html, "lxml")
        items: dict[int, EpisodeCatalogItem] = {}
        current_range: EpisodeRange | None = None
        offset = 0
        item_ids = {id(node) for node in _episode_item_containers(soup)}

        for tag in soup.find_all(True):
            if tag.name == "a":
                href = (tag.get("href") or "").strip()
                parent_item = tag.find_parent("li")
                if item_ids and (parent_item is None or id(parent_item) not in item_ids):
                    continue
                if _is_placeholder_href(href):
                    if parent_item is None or not _is_locked(parent_item):
                        continue
                    episode_no = _episode_no_from_attr(parent_item)
                    if episode_no is None:
                        continue
                    _record_episode(
                        items,
                        _container_of(tag),
                        tag,
                        list_url=list_url,
                        episode_no=episode_no,
                        href="",
                    )
                    continue
                if not _is_episode_link(href):
                    continue
                container = _container_of(tag)
                episode_no = (
                    _episode_no_from_attr(container)
                    or _episode_no_from_url(href)
                    or _episode_no_from_text(tag.get_text(" ", strip=True))
                    or _episode_no_from_text(container.get_text(" ", strip=True))
                )
                if episode_no is None:
                    if current_range is None:
                        continue
                    episode_no = current_range.start + offset
                    offset += 1
                elif current_range is not None and current_range.contains(episode_no):
                    offset = episode_no - current_range.start + 1
                _record_episode(
                    items,
                    container,
                    tag,
                    list_url=list_url,
                    episode_no=episode_no,
                    href=href,
                )
                continue

            if _contains_episode_link(tag):
                continue
            text = " ".join(tag.get_text(" ", strip=True).split())
            if not text or len(text) > 40:
                continue
            header = parse_range_header(text)
            if header is not None:
                current_range = header
                offset = 0
        return sorted(items.values(), key=lambda item: item.episode_no)

    @staticmethod
    def parse_next_page_url(html: str, current_url: str) -> str | None:
        soup = BeautifulSoup(html, "lxml")
        for anchor in soup.find_all("a"):
            if _is_disabled_anchor(anchor):
                continue
            href = (anchor.get("href") or "").strip()
            if _is_placeholder_href(href):
                continue
            rel = [value.lower() for value in (anchor.get("rel") or [])]
            classes = " ".join(anchor.get("class") or []).lower()
            text = anchor.get_text(" ", strip=True).lower()
            if (
                "next" in rel
                or "next" in classes
                or text in {"next", ">", "»", "next »", "다음", "다음 페이지"}
                or text.startswith("다음")
            ):
                return urljoin(current_url, href)
        return None

    @staticmethod
    def parse_page_urls(html: str, current_url: str) -> list[str]:
        soup = BeautifulSoup(html, "lxml")
        urls: list[str] = []
        seen: set[str] = set()
        for scope in soup.select("div.paginate, ul.paginate, nav.paginate, div.paging_type2"):
            for anchor in scope.find_all("a"):
                if _is_disabled_anchor(anchor):
                    continue
                href = (anchor.get("href") or "").strip()
                if _is_placeholder_href(href):
                    continue
                absolute = urljoin(current_url, href)
                if absolute == current_url or absolute in seen:
                    continue
                seen.add(absolute)
                urls.append(absolute)
        next_url = CatalogParser.parse_next_page_url(html, current_url)
        if next_url and next_url != current_url and next_url not in seen:
            urls.append(next_url)
        return urls


def _record_episode(
    items: dict[int, EpisodeCatalogItem],
    container: Tag,
    anchor: Tag,
    *,
    list_url: str,
    episode_no: int,
    href: str,
) -> None:
    if episode_no in items:
        return
    items[episode_no] = EpisodeCatalogItem(
        episode_no=episode_no,
        title=_extract_title(container, anchor),
        source_url=_viewer_url_for(list_url, href),
        published_date=_extract_date(container),
        is_locked=_is_locked(container),
    )


async def _fetch_catalog_page(
    client: httpx.AsyncClient,
    url: str,
    *,
    retries: int = 2,
    backoff_s: float = 1.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> str | None:
    headers = headers_for_url(url) or None
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            response = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            last_error = exc
            if attempt < retries:
                await sleep(backoff_s * (2**attempt))
                continue
            raise CatalogError(f"目录页抓取失败：{url}（{type(exc).__name__}: {exc}）") from exc
        if response.status_code == 404:
            return None
        if response.status_code == 200:
            return response.text
        if response.status_code >= 500 and attempt < retries:
            last_error = RuntimeError(f"HTTP {response.status_code}")
            await sleep(backoff_s * (2**attempt))
            continue
        raise CatalogError(f"目录页抓取失败：{url}（HTTP {response.status_code}）")
    raise CatalogError(f"目录页抓取失败：{url}（{last_error}）")


async def fetch_series_catalog(
    client: httpx.AsyncClient,
    list_url: str,
    *,
    series_id: str | None = None,
    series_title: str | None = None,
    max_pages: int = MAX_PAGES,
    concurrency: int = 8,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> SeriesCatalog:
    """Fetch a paginated series list and merge it into a SeriesCatalog."""
    start_url = normalize_catalog_url(list_url)
    parsed = urlparse(start_url)
    platform = "naver" if "naver" in (parsed.hostname or "") else "webtoon"
    resolved_id = series_id or series_id_from_url(start_url)
    resolved_title = series_title or series_title_from_url(start_url)
    items: dict[int, EpisodeCatalogItem] = {}
    visited: set[str] = set()
    pending: list[str] = [start_url]
    pages = 0
    title_locked = False

    while pending and pages < max_pages:
        batch = [url for url in pending if url not in visited][:concurrency]
        if not batch:
            break
        visited.update(batch)
        pages += len(batch)
        htmls = await asyncio.gather(*(_fetch_catalog_page(client, url, sleep=sleep) for url in batch))
        for url, html in zip(batch, htmls):
            if html is None:
                continue
            if not title_locked:
                parsed_title = CatalogParser.parse_series_title(html)
                if parsed_title:
                    resolved_title = parsed_title
                    title_locked = True
            for item in CatalogParser.parse_episodes(html, list_url=url, series_id=resolved_id):
                items.setdefault(item.episode_no, item)
            for nxt in CatalogParser.parse_page_urls(html, url):
                if nxt not in visited and nxt not in pending:
                    pending.append(nxt)

    if not items:
        raise CatalogError(f"目录页未解析到任何话次：{start_url}")

    ordered = sorted(items.values(), key=lambda item: item.episode_no)
    for index, item in enumerate(ordered, start=1):
        item.episode_no = index
    return SeriesCatalog(
        series_id=resolved_id,
        series_title=resolved_title,
        source_platform=platform,
        source_url=start_url,
        episodes=ordered,
    )


def iter_local_images(folder: Path) -> list[Path]:
    """Return image files in ``folder`` sorted by name."""
    if not folder.is_dir():
        return []
    return sorted(
        path
        for path in folder.iterdir()
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    )


def _episode_no_from_folder(name: str, fallback: int) -> int:
    match = re.search(r"(\d+)", name)
    return int(match.group(1)) if match else fallback


def catalog_path_for(series_root: Path | str) -> Path:
    return Path(series_root) / "corpus" / "catalog.json"


def characters_path_for(series_root: Path | str) -> Path:
    return Path(series_root) / "corpus" / "characters.json"


def save_catalog(series_root: Path | str, catalog: SeriesCatalog) -> Path:
    return write_json_atomic(catalog_path_for(series_root), catalog.model_dump(mode="json"))


def load_catalog(series_root: Path | str) -> SeriesCatalog:
    path = catalog_path_for(series_root)
    if not path.is_file():
        raise CatalogError(f"目录文件不存在：{path.name}")
    import json

    return SeriesCatalog.model_validate(json.loads(path.read_text(encoding="utf-8")))


def ensure_character_registry(series_root: Path | str, series_id: str) -> Path:
    path = characters_path_for(series_root)
    if not path.is_file():
        write_json_atomic(path, CharacterRegistry(series_id=series_id).model_dump(mode="json"))
    return path


def local_episode_source(local_root: Path | str) -> tuple[bool, int]:
    """Inspect a local import root and report whether it holds subfolders."""
    root = Path(local_root).expanduser().resolve()
    if not root.is_dir():
        raise CatalogError("本地源目录不存在")
    subdirs = [p for p in root.iterdir() if p.is_dir() and iter_local_images(p)]
    return bool(subdirs), len(subdirs)


def _local_episode_dirs(root: Path) -> list[tuple[int, Path]]:
    """Return ``(episode_no, ep_dir)`` for a local source root.

    Subdirectories each hold one episode; a flat folder of images is episode 1.
    """
    subdirs = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name)
    image_dirs = [p for p in subdirs if iter_local_images(p)]
    if image_dirs:
        used: dict[int, int] = {}
        pairs: list[tuple[int, Path]] = []
        for fallback_index, folder in enumerate(image_dirs, start=1):
            number = _episode_no_from_folder(folder.name, fallback_index)
            if number < 1:
                number = fallback_index
            used[number] = used.get(number, 0) + 1
            while number in used and used[number] > 1:
                number += 1
                used[number] = used.get(number, 0) + 1
            pairs.append((number, folder))
        return sorted(pairs, key=lambda pair: pair[0])
    if iter_local_images(root):
        return [(1, root)]
    return []


def local_episode_dirs(local_root: str | Path) -> dict[int, Path]:
    """Public mapping ``episode_no -> folder`` for a local corpus source."""
    root = Path(local_root).expanduser().resolve()
    if not root.is_dir():
        raise CatalogError("本地源目录不存在")
    return {number: folder for number, folder in _local_episode_dirs(root)}


def import_local_catalog(
    local_dir: str | Path,
    series_root: Path | str,
    series_id: str,
    series_title: str,
    *,
    source_language: str = "other",
) -> SeriesCatalog:
    """Register a local folder of episodes as a local series.

    Writes ``corpus/catalog.json`` and initialises ``corpus/characters.json``.
    Only logical ``local://ep_NNN`` identifiers are persisted for local sources.
    """
    root = Path(local_dir).expanduser().resolve()
    if not root.is_dir():
        raise CatalogError("本地源目录不存在")
    pairs = _local_episode_dirs(root)
    if not pairs:
        raise CatalogError("本地源目录没有可用图片")
    episodes = [
        EpisodeCatalogItem(
            episode_no=episode_no,
            title=folder.name,
            source_url=f"local://ep_{episode_no:03d}",
        )
        for episode_no, folder in pairs
    ]
    catalog = SeriesCatalog(
        series_id=series_id,
        series_title=series_title,
        source_platform="local",
        source_url=f"local://{series_id}",
        source_language=source_language,  # type: ignore[arg-type]
        episodes=episodes,
    )
    save_catalog(series_root, catalog)
    ensure_character_registry(series_root, series_id)
    return catalog
