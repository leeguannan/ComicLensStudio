"""HTTP access policy for WEBTOON and Naver Webtoon.

WEBTOON image hosts enforce Referer checks; Naver Webtoon requires the mobile
referer and a mobile user agent. :func:`headers_for_url` derives the headers
from the URL so callers do not need site-specific branches.
"""

from __future__ import annotations

from urllib.parse import urlparse

import httpx

DEFAULT_REFERER = "https://www.webtoons.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT_S = 30.0

NAVER_REFERER = "https://m.comic.naver.com/"
NAVER_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)

_NAVER_HOST_SUFFIXES = (
    "comic.naver.com",
    "image-comic.pstatic.net",
    "shared-comic.pstatic.net",
)
_WEBTOON_HOST_SUFFIXES = ("webtoons.com",)


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


def is_naver_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(host) and _host_matches(host, _NAVER_HOST_SUFFIXES)


def is_webtoon_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return bool(host) and _host_matches(host, _WEBTOON_HOST_SUFFIXES)


def headers_for_url(url: str) -> dict[str, str]:
    """Return the site-specific request headers for ``url``."""
    if is_naver_url(url):
        return {"Referer": NAVER_REFERER, "User-Agent": NAVER_USER_AGENT}
    if is_webtoon_url(url):
        return {"Referer": DEFAULT_REFERER, "User-Agent": DEFAULT_USER_AGENT}
    return {}


def build_client(
    *,
    referer: str | None = DEFAULT_REFERER,
    timeout: float = DEFAULT_TIMEOUT_S,
    http2: bool = False,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """Create an async HTTP client carrying default request headers."""
    merged: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
    }
    if referer:
        merged["Referer"] = referer
    if headers:
        merged.update(headers)
    return httpx.AsyncClient(
        headers=merged,
        timeout=timeout,
        follow_redirects=True,
        http2=http2,
    )
