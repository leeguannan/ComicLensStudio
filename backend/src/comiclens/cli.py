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
    parse_episode_selection,
    save_catalog,
)
from .providers.llm_bailian import BailianClient
from .studio.compliance import (
    ComplianceBlockedError,
    ComplianceGuard,
    StaleComplianceReportError,
    apply_manual_override,
    format_compliance_dashboard,
)
from .studio.planner import approve_editorial_plan, generate_editorial_plan
from .studio.project_store import (
    compute_script_content_hash,
    init_project,
    load_compliance_report,
    load_project,
    load_script,
    save_compliance_report,
    save_script,
)
from .studio.scriptwriter import PlanNotApprovedError, generate_script
from .studio.renderer import render_project, render_config
from .studio.timeline_builder import build_timeline
from .studio.tts_engine import synthesize_project_tts
from .studio.visual_cards import render_project_visual_cards

__all__ = ["build_parser", "main"]

PLACEHOLDER_COMMANDS: tuple[str, ...] = ()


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

    p_plan = sub.add_parser("plan", help="阶段一：生成跨话选题策划（AI 只出草案，不自动签核）")
    p_plan.add_argument("--series", required=True, help="系列 ID")
    p_plan.add_argument("--project", required=True, help="项目 ID")
    p_plan.add_argument("--episodes", default=None, help="来源话次范围，如 1-5（缺省取项目配置或 1-5）")
    p_plan.add_argument("--workspace", default=None, help="工作区目录")

    p_approve = sub.add_parser("approve-plan", help="卡点 #1：人工签核选题策划并选择标题")
    p_approve.add_argument("--series", required=True, help="系列 ID")
    p_approve.add_argument("--project", required=True, help="项目 ID")
    title_group = p_approve.add_mutually_exclusive_group()
    title_group.add_argument("--title-index", type=int, default=None, help="备选标题序号（从 0 开始）")
    title_group.add_argument("--title", default=None, help="自定义成片标题")
    p_approve.add_argument("--notes", default=None, help="人工补充观点（将注入编剧 Prompt）")
    p_approve.add_argument("--workspace", default=None, help="工作区目录")

    p_script = sub.add_parser("script", help="阶段二：生成双轨评析脚本并自动合规审计")
    p_script.add_argument("--series", required=True, help="系列 ID")
    p_script.add_argument("--project", required=True, help="项目 ID")
    p_script.add_argument("--workspace", default=None, help="工作区目录")

    p_audit = sub.add_parser("audit", help="重新计算脚本指纹并刷新 5 项合规仪表盘")
    p_audit.add_argument("--series", required=True, help="系列 ID")
    p_audit.add_argument("--project", required=True, help="项目 ID")
    p_audit.add_argument("--override-reason", default=None, help="红灯时的人工强制放行理由（>= 6 字）")
    p_audit.add_argument("--workspace", default=None, help="工作区目录")

    p_render = sub.add_parser("render", help="阶段三：预渲染视觉卡 → 配音 → 时间轴 → 原生 FFmpeg 成片")
    p_render.add_argument("--series", required=True)
    p_render.add_argument("--project", required=True)
    gate = p_render.add_mutually_exclusive_group(required=True)
    gate.add_argument("--draft", action="store_true", help="快审草稿 960x540@15fps（允许合规红灯）")
    gate.add_argument("--final", action="store_true", help="终版 1920x1080@30fps（必须通过合规门禁）")
    p_render.add_argument("--bgm-analysis", default=None, help="analysis_dry 声场 BGM 文件")
    p_render.add_argument("--bgm-drama", default=None, help="drama_clip 声场 BGM 文件")
    p_render.add_argument("--workspace", default=None, help="工作区目录")

    for name in PLACEHOLDER_COMMANDS:  # pragma: no cover - 占位命令已全部清零
        sub.add_parser(name, help=f"{name}（后续里程碑实现）")

    p_serve = sub.add_parser("serve", help="启动 M4 审核台 FastAPI 服务（uvicorn）")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（缺省 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=8123, help="监听端口（缺省 8123）")
    p_serve.add_argument("--workspace", default=None, help="工作区目录（缺省取 CLS_WORKSPACE / 配置）")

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
    tts_client: Any | None = None,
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


def _series_root_for(args: argparse.Namespace) -> Path:
    series_id = _safe_series_id(args.series)
    return _workspace_dir(args.workspace) / series_id


def _print_dashboard_and_status(report: Any) -> None:
    print(format_compliance_dashboard(report))


async def _cmd_plan(
    args: argparse.Namespace,
    *,
    llm_client: Any | None = None,
) -> int:
    cfg = load_config()
    try:
        series_root = _series_root_for(args)
    except ValueError as exc:
        print(f"comiclens plan 失败：{exc}", file=sys.stderr)
        return 1

    project_id = args.project
    try:
        try:
            project = load_project(series_root, project_id)
        except FileNotFoundError:
            project = None
        if args.episodes:
            episodes = parse_episode_selection(args.episodes)
            if project is None or list(project.source_episodes) != episodes:
                project = init_project(
                    series_root,
                    series_id=_safe_series_id(args.series),
                    project_id=project_id,
                    source_episodes=episodes,
                )
        elif project is None:
            raise ValueError(
                "项目尚未初始化，请通过 --episodes 指定来源话次范围（如 --episodes 1-5）"
            )

        owns_client = llm_client is None
        client = llm_client if llm_client is not None else BailianClient(config=cfg)
        try:
            plan = await generate_editorial_plan(
                client,
                series_root=series_root,
                project_id=project_id,
                config=cfg,
            )
        finally:
            if owns_client and hasattr(client, "aclose"):
                await client.aclose()
    except Exception as exc:
        print(f"comiclens plan 失败：{exc}", file=sys.stderr)
        return 1

    print(f"项目：series={_safe_series_id(args.series)} project={project_id}")
    print(f"来源话次：{', '.join(f'ep{n:03d}' for n in project.source_episodes)}")
    print(f"核心评析论点：{plan.core_thesis}")
    print("备选标题：")
    for index, title in enumerate(plan.title_candidates):
        print(f"  [{index}] {title}")
    print("高光切片区间：")
    for clip in plan.highlight_clips:
        print(
            f"  - {clip.clip_id}《{clip.title}》"
            f"{clip.start_panel_key} ~ {clip.end_panel_key}"
            f"（{clip.explosion_reason or '情绪爆点'}）"
        )
    print("分析维度：")
    for dimension in plan.analysis_dimensions:
        print(f"  - {dimension.heading}：{dimension.thesis}")
    print("当前签核状态：approved=False（AI 仅出草案，尚未签核）")
    print(
        "请执行 approve-plan 签核："
        f"comiclens approve-plan --series {_safe_series_id(args.series)} "
        f"--project {project_id} --title-index 0"
    )
    return 0


def _cmd_approve_plan(args: argparse.Namespace) -> int:
    try:
        series_root = _series_root_for(args)
        title_index = args.title_index if args.title_index is not None else 0
        plan = approve_editorial_plan(
            series_root,
            args.project,
            selected_title=args.title,
            title_index=title_index,
            human_notes=args.notes,
        )
    except Exception as exc:
        print(f"comiclens approve-plan 失败：{exc}", file=sys.stderr)
        return 1

    print(f"卡点 #1 签核完成：project={plan.project_id}")
    print(f"已选成片标题：{plan.selected_title}")
    print(f"人工补充观点：{plan.human_notes or '（无）'}")
    print(f"approved={plan.approved} approved_at={plan.approved_at}")
    return 0


async def _cmd_script(
    args: argparse.Namespace,
    *,
    llm_client: Any | None = None,
) -> int:
    cfg = load_config()
    try:
        series_root = _series_root_for(args)
        owns_client = llm_client is None
        client = llm_client if llm_client is not None else BailianClient(config=cfg)
        try:
            script, report = await generate_script(
                client,
                series_root=series_root,
                project_id=args.project,
                config=cfg,
            )
        finally:
            if owns_client and hasattr(client, "aclose"):
                await client.aclose()
    except PlanNotApprovedError as exc:
        print(
            f"comiclens script 失败：{exc}。请先执行 approve-plan 完成卡点 #1 签核。",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"comiclens script 失败：{exc}", file=sys.stderr)
        return 1

    total_ms = sum(beat.estimated_duration_ms for beat in script.beats)
    print(f"已生成双轨脚本：project={script.project_id} 标题=《{script.selected_title}》")
    print(f"拍数：{len(script.beats)}  估算总时长：{total_ms / 1000:.1f}s")
    print(f"脚本指纹：{script.script_content_hash}")
    print("产物：02_script/script.json、02_script/compliance_report.json")
    _print_dashboard_and_status(report)
    if not report.all_passed and not report.manual_override:
        print("提示：草稿脚本已保留供人工精校；请修正后执行 comiclens audit 复验。")
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    try:
        series_root = _series_root_for(args)
        project = load_project(series_root, args.project)
        script = load_script(series_root, args.project)
        refreshed_hash = compute_script_content_hash(script)
        if script.script_content_hash != refreshed_hash:
            script = script.model_copy(update={"script_content_hash": refreshed_hash})
            save_script(series_root, args.project, script)
        report = ComplianceGuard(series_root, project).evaluate(script)
        if args.override_reason is not None and not report.all_passed:
            report = apply_manual_override(report, args.override_reason)
        save_compliance_report(series_root, args.project, report)
    except Exception as exc:
        print(f"comiclens audit 失败：{exc}", file=sys.stderr)
        return 1

    _print_dashboard_and_status(report)
    if report.all_passed or report.manual_override:
        return 0
    return 1


def _normalize_bgm_arg(value: str | None, series_root: Path, key: str) -> str | None:
    """把 CLI 传入的 BGM 路径归一为相对 series_root 的相对路径。

    允许用户传本机绝对路径或相对路径；落盘前统一复制进
    ``series_root/_global_cache/bgm/`` 并转为相对路径，保证磁盘 JSON 零绝对路径。
    """
    if not value:
        return None
    import shutil

    raw = Path(value).expanduser()
    if not raw.is_absolute():
        candidate = series_root / raw
        if candidate.is_file():
            return raw.as_posix()
        raw = candidate.expanduser()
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


async def _cmd_render(args: argparse.Namespace, *, tts_client: Any | None = None) -> int:
    try:
        series_root = _series_root_for(args)
        project = load_project(series_root, args.project)
        draft = bool(args.draft)

        # 1) 视觉卡预渲染（rendered_card_relpath 为派生字段，不改变内容指纹）
        render_project_visual_cards(series_root, args.project)

        # 2) 全局缓存多音色 TTS（含真实时长合规复算）
        manifest = await synthesize_project_tts(
            series_root, args.project, client=tts_client
        )

        # 3) 时间轴与双声场 BGM/SFX 规划
        bgm_config: dict[str, str] = {}
        analysis = _normalize_bgm_arg(args.bgm_analysis, series_root, "analysis")
        drama = _normalize_bgm_arg(args.bgm_drama, series_root, "drama")
        if analysis:
            bgm_config["analysis_dry"] = analysis
        if drama:
            bgm_config["drama_clip"] = drama
        timeline = build_timeline(
            series_root, args.project, manifest, bgm_config=bgm_config or None
        )

        # 4) 原生 FFmpeg 渲染（终版在此内部强校验合规门禁）
        cfg = render_config(draft)
        result = render_project(series_root, args.project, draft=draft)

        report = load_compliance_report(series_root, args.project)
        tts_total = manifest.cache_hits + manifest.cache_misses
        tts_hit_rate = (manifest.cache_hits / tts_total) if tts_total else 0.0
        seg_hit_rate = result.segment_cache_hit_rate

        print("=== ComicLens 渲染完成 ===")
        print(f"模式：{cfg.mode}（{cfg.width}x{cfg.height}@{cfg.fps}fps）")
        print(f"项目：{project.project_id}  系列：{project.series_id}")
        print(f"输出文件：{result.output_relpath}")
        print(f"成片时长：{timeline.total_duration_ms / 1000:.2f}s（{timeline.total_duration_ms} ms）")
        print(
            f"TTS 缓存命中率：{tts_hit_rate * 100:.1f}% "
            f"（hits={manifest.cache_hits} misses={manifest.cache_misses}）"
        )
        print(
            f"渲染段缓存命中率：{seg_hit_rate * 100:.1f}% "
            f"（hits={result.segment_cache_hits} misses={result.segment_cache_misses}）"
        )
        compliance_state = "绿灯通过" if report.all_passed else (
            "红灯·人工放行" if report.manual_override else "红灯阻断"
        )
        print(f"合规状态：{compliance_state}（duration_source={report.duration_source}）")
        if report.manual_override and report.override_reason:
            print(f"人工放行理由：{report.override_reason}")
        return 0
    except ComplianceBlockedError as exc:
        print(f"comiclens render 合规阻断：{exc}", file=sys.stderr)
        print("红灯剧本仅允许 --draft 快审；请先修正剧本或执行 comiclens audit --override-reason 放行。", file=sys.stderr)
        return 1
    except StaleComplianceReportError as exc:
        print(f"comiclens render 合规阻断：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"comiclens render 失败：{exc}", file=sys.stderr)
        return 1


def _cmd_serve(args: argparse.Namespace) -> int:
    """启动 FastAPI 审核台（uvicorn）。"""
    import uvicorn

    from .web.server import create_app, ensure_workspace

    workspace = ensure_workspace(_workspace_dir(args.workspace))
    app = create_app(workspace)
    host = str(getattr(args, "host", "127.0.0.1") or "127.0.0.1")
    port = int(getattr(args, "port", 8123) or 8123)
    print(f"ComicLens Studio 审核台启动：http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


def main(
    argv: "Sequence[str] | None" = None,
    *,
    llm_client: Any | None = None,
    http_client: Any | None = None,
    tts_client: Any | None = None,
) -> int:
    parser = build_parser()
    args, _unknown = parser.parse_known_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    if args.command == "serve":
        return _cmd_serve(args)
    if args.command == "ingest":
        return asyncio.run(
            _cmd_ingest(args, llm_client=llm_client, http_client=http_client)
        )
    if args.command == "resolve":
        return _cmd_resolve(args)
    if args.command == "plan":
        return asyncio.run(_cmd_plan(args, llm_client=llm_client))
    if args.command == "approve-plan":
        return _cmd_approve_plan(args)
    if args.command == "script":
        return asyncio.run(_cmd_script(args, llm_client=llm_client))
    if args.command == "audit":
        return _cmd_audit(args)
    if args.command == "render":
        return asyncio.run(_cmd_render(args, tts_client=tts_client))
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
