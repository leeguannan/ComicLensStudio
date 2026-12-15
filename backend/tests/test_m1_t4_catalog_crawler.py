"""M1-T4: catalog parsing, image crawler and local multi-episode import."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import httpx
import pytest
import respx
from PIL import Image

from comiclens.corpus.s0_catalog import (
    CatalogParser,
    import_local_catalog,
    local_episode_dirs,
    parse_episode_selection,
)
from comiclens.corpus.s1_crawler import (
    crawl_episodes,
    raw_dir_for,
    validate_image_bytes,
)
from comiclens.core.panel_resolver import PanelResolver


def _png_bytes(size: tuple[int, int] = (40, 60), color: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_parse_episode_selection_ranges_and_dedup() -> None:
    assert parse_episode_selection("1-5,7") == [1, 2, 3, 4, 5, 7]
    assert parse_episode_selection("3,1-3,2, 5-5") == [1, 2, 3, 5]
    assert parse_episode_selection("1-3，5") == [1, 2, 3, 5]
    assert parse_episode_selection("9-7") == [7, 8, 9]
    with pytest.raises(ValueError):
        parse_episode_selection("abc")
    with pytest.raises(ValueError):
        parse_episode_selection("0-3")


LIST_PAGE_1 = """
<html><head><title>My Series | WEBTOON</title></head><body>
<h1 class="subj">My Series</h1>
<ul>
 <li>
   <a href="/en/romance/my-series/episode-2/viewer?title_no=4321&episode_no=2"><p class="subj">Episode 2</p></a>
   <span class="date">2024-01-02</span>
 </li>
 <li>
   <a href="/en/romance/my-series/episode-1/viewer?title_no=4321&episode_no=1"><p class="subj">Episode 1</p></a>
   <span class="date">2024-01-01</span>
 </li>
</ul>
<div class="paginate"><a class="next" href="/en/romance/my-series/list?title_no=4321&page=2">Next</a></div>
</body></html>
"""
LIST_PAGE_2 = """
<html><body><h1 class="subj">My Series</h1><ul>
 <li><a href="/en/romance/my-series/episode-3/viewer?title_no=4321&episode_no=3"><p class="subj">Episode 3</p></a></li>
</ul></body></html>
"""
LIST_URL = "https://www.webtoons.com/en/romance/my-series/list?title_no=4321"


def test_catalog_parser_orders_and_reads_pagination() -> None:
    items = CatalogParser.parse_episodes(LIST_PAGE_1, list_url=LIST_URL, series_id="wt_4321")
    assert [item.episode_no for item in items] == [1, 2]
    assert [item.title for item in items] == ["Episode 1", "Episode 2"]
    assert items[0].source_url.endswith("/episode-1/viewer?title_no=4321&episode_no=1")
    next_urls = CatalogParser.parse_page_urls(LIST_PAGE_1, LIST_URL)
    assert any("page=2" in url for url in next_urls)
    assert CatalogParser.parse_series_title(LIST_PAGE_1) == "My Series"


@respx.mock
def test_fetch_series_catalog_merges_paginated_pages(tmp_path: Path) -> None:
    respx.get(LIST_URL).mock(return_value=httpx.Response(200, text=LIST_PAGE_1))
    respx.get(
        "https://www.webtoons.com/en/romance/my-series/list?title_no=4321&page=2"
    ).mock(return_value=httpx.Response(200, text=LIST_PAGE_2))
    from comiclens.corpus.s0_catalog import fetch_series_catalog, save_catalog

    async def scenario():
        async with httpx.AsyncClient() as client:
            return await fetch_series_catalog(client, LIST_URL)

    catalog = asyncio.run(scenario())
    assert catalog.series_id == "wt_4321"
    assert [ep.episode_no for ep in catalog.episodes] == [1, 2, 3]
    assert [ep.title for ep in catalog.episodes] == ["Episode 1", "Episode 2", "Episode 3"]
    save_catalog(tmp_path, catalog)
    assert str(tmp_path) not in (tmp_path / "corpus" / "catalog.json").read_text("utf-8")


@respx.mock
def test_remote_crawl_referer_corrupt_bytes_and_second_run(tmp_path: Path) -> None:
    viewer_url = "https://www.webtoons.com/en/romance/my-series/episode-1/viewer?title_no=4321&episode_no=1"
    good_url = "https://image-comic.pcdn.co/wp-content/uploads/2024/01/001.png"
    bad_url = "https://image-comic.pcdn.co/wp-content/uploads/2024/01/002.png"
    viewer_html = (
        '<div id="_imageList">'
        f'<img data-url="{good_url}" src="data:image/gif;base64,AAAA"/>'
        f'<img src="{bad_url}"/>'
        '<img src="https://image-comic.pcdn.co/placeholder.png"/>'
        "</div>"
    )
    respx.get(viewer_url).mock(return_value=httpx.Response(200, text=viewer_html))

    referers: list[str] = []
    good_calls = {"count": 0}
    png = _png_bytes()

    def image_response(request: httpx.Request) -> httpx.Response:
        referers.append(request.headers.get("referer", ""))
        if request.url.path.endswith("/001.png"):
            good_calls["count"] += 1
            return httpx.Response(200, content=png)
        return httpx.Response(200, content=b"not an image at all")

    respx.get(good_url).mock(side_effect=image_response)
    respx.get(bad_url).mock(side_effect=image_response)

    from comiclens.core.schemas import EpisodeCatalogItem
    from comiclens.corpus.s1_crawler import crawl_episode

    episode = EpisodeCatalogItem(episode_no=1, title="Episode 1", source_url=viewer_url)
    raw_dir = raw_dir_for(tmp_path, 1)
    async def scenario():
        async with httpx.AsyncClient(follow_redirects=True) as client:
            first = await crawl_episode(client, episode, raw_dir)
            second = await crawl_episode(client, episode, raw_dir)
            return first, second

    first, second = asyncio.run(scenario())
    assert len(first.saved) == 1
    assert first.saved[0].name == "001.png"
    assert len(first.failures) == 1
    assert referers and all(ref == "https://www.webtoons.com/" for ref in referers)
    assert good_calls["count"] == 1

    assert [p.name for p in second.skipped] == ["001.png"]
    assert good_calls["count"] == 1  # existing valid image is never requested again
    assert len(second.failures) == 1  # index 2 still invalid

    assert validate_image_bytes(first.saved[0].read_bytes()) == "png"
    assert raw_dir == tmp_path / "corpus" / "episodes" / "ep_001" / "01_raw"
    assert not list(raw_dir.glob("*.part"))


def test_local_multi_episode_import_no_absolute_paths(tmp_path: Path) -> None:
    local = tmp_path / "local_source"
    (local / "ep_001").mkdir(parents=True)
    (local / "ep_002").mkdir(parents=True)
    (local / "ep_001" / "a.png").write_bytes(_png_bytes(color=(1, 2, 3)))
    (local / "ep_001" / "b.png").write_bytes(_png_bytes(color=(4, 5, 6)))
    (local / "ep_002" / "c.png").write_bytes(_png_bytes(color=(7, 8, 9)))

    series_root = tmp_path / "series"
    catalog = import_local_catalog(local, series_root, "local_demo", "本地样例")
    assert [ep.episode_no for ep in catalog.episodes] == [1, 2]
    assert catalog.source_url == "local://local_demo"
    assert [ep.source_url for ep in catalog.episodes] == ["local://ep_001", "local://ep_002"]

    saved_catalog = json.loads((series_root / "corpus" / "catalog.json").read_text("utf-8"))
    assert str(tmp_path) not in json.dumps(saved_catalog, ensure_ascii=False)
    assert (series_root / "corpus" / "characters.json").is_file()

    sources = local_episode_dirs(local)
    assert sorted(sources) == [1, 2]
    results = asyncio.run(
        crawl_episodes(
            None,
            catalog.episodes,
            series_root,
            local_sources=sources,
            episode_concurrency=2,
            concurrency=4,
        )
    )
    assert all(result.ok for result in results)
    assert len(list((raw_dir_for(series_root, 1)).glob("*.png"))) == 2
    assert len(list((raw_dir_for(series_root, 2)).glob("*.png"))) == 1
    assert (raw_dir_for(series_root, 1) / "001.png").read_bytes() == _png_bytes(color=(1, 2, 3))
    assert all(str(tmp_path) not in str(p) for p in saved_catalog["episodes"])


def test_corrupt_magic_bytes_rejected() -> None:
    from comiclens.corpus.s1_crawler import ImageValidationError

    with pytest.raises(ImageValidationError):
        validate_image_bytes(b"<html>blocked</html>")
    with pytest.raises(ImageValidationError):
        validate_image_bytes(b"\x89PNG\r\n\x1a\n" + b"truncated")
