"""ComicLens Studio unified CLI entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .core.config import load_config
from .core.http_client import build_client
from .core.panel_resolver import PanelResolver, PanelNotFoundError
from .core.schemas import SeriesCatalog
from .corpus.pipeline import ingest_episodes
from .corpus.s0_catalog import (
    CatalogError,
    ensure_character_registry,
    fetch_series_catalog,
    import_local_catalog,
    load_catalog,
    local_episode_dirs,
    save_catalog,
)

__all__ = ["build_parser", "main"]

PLACEHOLDER_COMMANDS = ("plan", "script", "render", "serve")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="comiclens",
        description="ComicLens Studio：条漫语料引擎与 16:9 深度漫评工作台",
    )
    sub = parser.add_subparsers(dest="command")

    p_ingest = sub.add_parser("ingest", help="批量入库：S1 抓取 → S2 切图 → S3 识图")
    p_ingest.add_argument("--series", required=True, help="系列 ID（如 my_series）")
    p_ingest.add_argument("--source", required=True, help="目录页 URL 或本地话次图片根目录")
    p_ingest.add_argument("--episodes", default="1", help="话次范围，如 1-5 或 1-5,8")
    p_ingest.add_argument("--title", default="", help="系列标题（本地源缺省时可用）")
    p_ingest.add_argument("--workspace", default=None, help="工作区目录（缺省取 CLS_WORKSPACE / 配置）")
    p_ingest.add_argument("--vision-model", default=None, help="识图模型（缺省取配置）")
    p_ingest.add_argument("--concurrency", type=int, default=4, help="话间并发数")
    p_ingest.add_argument("--crawl-concurrency", type=int, default=8, help="抓图并发数")
    p_ingest.add_argument("--batch-size", type=int, default=None, help="VLM 批量识图每批格数")

    p_resolve = sub.add_parser("resolve", help="按全局复合键解析分镜图片与识图信息")
    p_resolve.add_argument("--series", required=True)
    p_resolve.add_argument("--panel", required=True, help="全局复合键，如 ep001:p_012")
    p_resolve.add_argument("--workspace", default=None, help="工作区目录")
    p_resolve.add_argument("--json", action="store_true", help="以 JSON 输出")

    for name in PLACEHOLDER_COMMANDS:
        sub.add_parser(name, help=f"{name}（后续里程碑实现）")

    return parser


def _workspace_dir(workspace: str | None) -> Path:
    raw = workspace or os.environ.get("CLS_WORKSPACE") or load_config().workspace
    return Path(raw).expanduser().resolve()


def _safe_series_id(series_id: str) -> str:
    if not series_id or series_id in {".", ".."} or any(sep in series_id for sep in ("/", "\\")):
        raise ValueError(f"非法的系列 ID：{series_id!r}")
    return series_id


async def _ensure_catalog(
    series_id: str,
    source: str,
    title: str,
    series_root: Path,
    *,
    http_client: Any | None = None,
) -> tuple[SeriesCatalog, dict[int, Path] | None]:
    """Resolve (or build) the series catalog and return local episode sources."""
    source_path = Path(source).expanduser()
    is_local = source_path.is_dir()
    local_sources: dict[int, Path] | None = None
    existing: SeriesCatalog | None = None
    if series_root.is_dir():
        try:
            loaded = load_catalog(series_root)
            if loaded.series_id == series_id and loaded.episodes:
                existing = loaded
        except (CatalogError, ValueError):
            existing = None

    if is_local:
        local_sources = local_episode_dirs(source_path)
        if existing is not None:
            return existing, local_sources
        catalog = import_local_catalog(
            source_path,
            series_root,
            series_id,
            title or source_path.name,
        )
        ensure_character_registry(series_root, series_id)
        return catalog, local_sources

    if existing is not None:
        return existing, None

    owns_client = http_client is None
    client = http_client or build_client(referer=None)
    try:
        if owns_client:
            await client.__aenter__()
        catalog = await fetch_series_catalog(
            client,
            source,
            series_id=series_id,
            series_title=title or None,
        )
        if catalog.series_id != series_id:
            catalog = catalog.model_copy(update={"series_id": series_id})
        save_catalog(series_root, catalog)
        ensure_character_registry(series_root, series_id)
        return catalog, None
    finally:
        if owns_client:
            await client.__aexit__(None, None, None)


async def _cmd_ingest(
    args: argparse.Namespace,
    *,
    llm_client: Any | None = None,
    http_client: Any | None = None,
) -> int:
    try:
        series_id = _safe_series_id(args.series)
    except ValueError as exc:
        print(f"comiclens ingest 失败：{exc}", file=sys.stderr)
        return 1
    series_root = _workspace_dir(args.workspace) / series_id
    try:
        _, local_sources = await _ensure_catalog(
            series_id,
            args.source,
            args.title,
            series_root,
            http_client=http_client,
        )
    except Exception as exc:
        print(f"comiclens ingest 失败：{exc}", file=sys.stderr)
        return 1

    try:
        report = await ingest_episodes(
            series_root,
            series_id,
            args.episodes,
            local_sources=local_sources,
            http_client=http_client,
            llm_client=llm_client,
            vision_model=args.vision_model,
            concurrency=args.concurrency,
            crawl_concurrency=args.crawl_concurrency,
            batch_size=args.batch_size,
        )
    except Exception as exc:
        print(f"comiclens ingest 失败：{exc}", file=sys.stderr)
        return 1

    report_ok = all(result.ok for result in report.results)
    stream = sys.stdout if report_ok else sys.stderr
    print(report.summary(), file=stream)
    return 0 if report_ok else 1


def _cmd_resolve(args: argparse.Namespace) -> int:
    try:
        series_id = _safe_series_id(args.series)
        resolver = PanelResolver(_workspace_dir(args.workspace) / series_id)
        record = resolver.resolve_record(args.panel)
        image_path = resolver.resolve_image(args.panel)
        vision = resolver.resolve_vision(args.panel)
    except (ValueError, PanelNotFoundError) as exc:
        print(f"comiclens resolve 失败：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"comiclens resolve 失败：{exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = {
            "panel_key": record.panel_key,
            "episode_no": record.episode_no,
            "panel_index": record.panel_index,
            "image_relpath": record.image_relpath,
            "image_path": str(image_path),
            "width": record.width,
            "height": record.height,
            "is_valid": record.is_valid,
            "vision": vision.model_dump(mode="json") if vision is not None else None,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"panel_key: {record.panel_key}")
    print(f"image: {record.image_relpath} ({record.width}x{record.height})")
    print(f"image_path: {image_path}")
    print(f"is_valid: {record.is_valid}")
    if vision is None:
        print("vision: （暂无识图记录）")
        return 0
    print(f"vision_model: {vision.vision_model}")
    print(f"scene_summary: {vision.scene_summary}")
    print(f"characters_visible: {', '.join(vision.characters_visible) or '（无）'}")
    print(f"dramatic_score: {vision.dramatic_score}")
    for dialogue in vision.dialogues:
        print(
            f"[{dialogue.kind}/{dialogue.emotion}] {dialogue.speaker}: "
            f"{dialogue.original_text} -> {dialogue.translated_text}"
        )
    return 0


def main(
    argv: "Sequence[str] | None" = None,
    *,
    llm_client: Any | None = None,
    http_client: Any | None = None,
) -> int:
    parser = build_parser()
    args, _unknown = parser.parse_known_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    if args.command in PLACEHOLDER_COMMANDS:
        print(
            f"comiclens {args.command}：尚未在 M1 实现，将在后续里程碑提供。",
            file=sys.stderr,
        )
        return 2
    if args.command == "ingest":
        return asyncio.run(
            _cmd_ingest(args, llm_client=llm_client, http_client=http_client)
        )
    if args.command == "resolve":
        return _cmd_resolve(args)
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
