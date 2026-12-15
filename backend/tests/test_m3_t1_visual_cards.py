"""M3-T1: visual card pre-rendering (Pillow, 16:9, idempotent)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from comiclens.core.panel_resolver import PanelResolver
from comiclens.core.schemas import ProjectScript, ScriptBeat, VisualDirective
from comiclens.studio.project_store import (
    init_project,
    project_root_for,
    save_script,
)
from comiclens.studio.visual_cards import render_project_visual_cards


def _write_episode_corpus(series_root: Path, *, episode_no: int, panel_count: int) -> None:
    episode_dir = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"
    panels_dir = episode_dir / "02_panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    panels: list[dict[str, Any]] = []
    for index in range(1, panel_count + 1):
        key = f"ep{episode_no:03d}:p_{index:03d}"
        image_path = panels_dir / f"p_{index:03d}.png"
        arr = np.full((600, 400, 3), ((episode_no * 40 + index * 12) % 255, (index * 25) % 255, 90), dtype=np.uint8)
        Image.fromarray(arr, "RGB").save(image_path)
        panels.append(
            {
                "panel_key": key,
                "episode_no": episode_no,
                "panel_index": index,
                "image_relpath": f"corpus/episodes/ep_{episode_no:03d}/02_panels/p_{index:03d}.png",
                "width": 400,
                "height": 600,
                "content_sha256": (f"{episode_no:03d}{index:03d}" * 20)[:64],
                "is_blank": False,
                "is_ultra_thin": False,
                "is_blacklisted": False,
            }
        )
    (panels_dir / "panels.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "test_series",
                "episode_no": episode_no,
                "total_panels": len(panels),
                "valid_panel_count": len(panels),
                "panels": panels,
            }
        ),
        encoding="utf-8",
    )
    vision_dir = episode_dir / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    (vision_dir / "vision.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "test_series",
                "episode_no": episode_no,
                "vision_model": "test-model",
                "prompt_version": "v1",
                "panels": [],
            }
        ),
        encoding="utf-8",
    )
    (series_root / "corpus" / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "test_series",
                "total_episodes": 2,
                "episodes": [{"episode_no": 1}, {"episode_no": 5}],
            }
        ),
        encoding="utf-8",
    )


def _make_script() -> ProjectScript:
    beats = [
        ScriptBeat(
            beat_id="b_001",
            section_id="s_opening",
            track="commentary",
            audio_scene="analysis_dry",
            speaker="旁白",
            narration_text="欢迎来到本期深度漫评，我们从这场戏的开场说起。",
            tts_text="欢迎来到本期深度漫评，我们从这场戏的开场说起。",
            emotion="neutral",
            visual=VisualDirective(kind="title_card", panel_keys=[]),
        ),
        ScriptBeat(
            beat_id="b_002",
            section_id="s_zoom",
            track="commentary",
            audio_scene="analysis_dry",
            speaker="旁白",
            narration_text="注意左上角这个细节，它是本场戏的关键伏笔。",
            tts_text="注意左上角这个细节，它是本场戏的关键伏笔。",
            emotion="neutral",
            visual=VisualDirective(
                kind="annotation_zoom",
                panel_keys=["ep001:p_003"],
                annotation_bbox=[0.1, 0.1, 0.45, 0.4],
                card_headline="关键伏笔",
                card_subtext="左上角的道具细节",
            ),
        ),
        ScriptBeat(
            beat_id="b_003",
            section_id="s_compare",
            track="commentary",
            audio_scene="drama_clip",
            speaker="旁白",
            narration_text="对比两话的同名场景，构图发生了明显变化。",
            tts_text="对比两话的同名场景，构图发生了明显变化。",
            emotion="neutral",
            visual=VisualDirective(
                kind="split_compare",
                panel_keys=["ep001:p_001", "ep005:p_002"],
                compare_labels=["第一话", "第五话"],
                card_headline="同名场景对比",
            ),
        ),
        ScriptBeat(
            beat_id="b_004",
            section_id="s_raw",
            track="commentary",
            audio_scene="analysis_dry",
            speaker="旁白",
            narration_text="这里直接展示原画，不做处理。",
            tts_text="这里直接展示原画，不做处理。",
            emotion="neutral",
            visual=VisualDirective(kind="raw_panel", panel_keys=["ep001:p_002"]),
        ),
    ]
    return ProjectScript(project_id="proj_test", mode="deep_commentary", selected_title="测试选题", beats=beats)


def _setup_project(workspace: Path) -> tuple[Path, ProjectScript]:
    series_root = workspace / "test_series"
    _write_episode_corpus(series_root, episode_no=1, panel_count=4)
    _write_episode_corpus(series_root, episode_no=5, panel_count=4)
    init_project(series_root, series_id="test_series", project_id="proj_test", source_episodes=[1, 5])
    script = _make_script()
    save_script(series_root, "proj_test", script)
    return series_root, script


def test_render_all_card_kinds(workspace_root: Path) -> None:
    series_root, script = _setup_project(workspace_root)
    before_hash = script.script_content_hash

    result = render_project_visual_cards(series_root, "proj_test")

    cards_dir = project_root_for(series_root, "proj_test") / "03_visuals" / "cards"
    card_files = sorted(cards_dir.glob("*.png"))
    assert len(card_files) == 3  # raw_panel 拍位不产卡

    for path in card_files:
        with Image.open(path) as img:
            assert img.size == (1920, 1080)
            arr = np.asarray(img.convert("RGB"))
            assert arr.std() > 0  # 非纯色

    title = next(p for p in card_files if "title_card" in p.name)
    zoom = next(p for p in card_files if "annotation_zoom" in p.name)
    compare = next(p for p in card_files if "split_compare" in p.name)

    # annotation_zoom 必须带红色高亮框像素（#FF3B30 附近）
    zoom_arr = np.asarray(Image.open(zoom).convert("RGB"))
    red_mask = (zoom_arr[:, :, 0] > 200) & (zoom_arr[:, :, 1] < 120) & (zoom_arr[:, :, 2] < 120)
    assert red_mask.sum() > 50
    # M3-HOTFIX 回归：右下批注区（x∈[1136,1872], y∈[722,912]）必须真实渲染出文案像素，
    # 而不是后画在已分离的 RGBA 小图上（原实现在 paste 后才写文字，成片看不到批注）。
    strip = zoom_arr[722:912, 1136:1872]
    light_text = (strip[:, :, 0] > 150) & (strip[:, :, 1] > 150) & (strip[:, :, 2] > 150)
    assert int(light_text.sum()) > 400, f"annotation_zoom 批注区缺少亮色文字像素：{int(light_text.sum())}"

    # rendered_card_relpath 均为合法相对路径，且文件确实存在
    beat_by_id = {beat.beat_id: beat for beat in result.beats}
    for beat_id, kind in (("b_001", "title_card"), ("b_002", "annotation_zoom"), ("b_003", "split_compare")):
        relpath = beat_by_id[beat_id].visual.rendered_card_relpath
        assert relpath.startswith("03_visuals/cards/")
        assert not relpath.startswith("/")
        assert (project_root_for(series_root, "proj_test") / relpath).is_file()
    assert beat_by_id["b_004"].visual.rendered_card_relpath == ""

    # 编排不得改动 script_content_hash
    assert result.script_content_hash == before_hash


def test_render_is_idempotent(workspace_root: Path) -> None:
    series_root, _ = _setup_project(workspace_root)
    render_project_visual_cards(series_root, "proj_test")

    cards_dir = project_root_for(series_root, "proj_test") / "03_visuals" / "cards"
    before = {p.name: p.stat().st_mtime_ns for p in sorted(cards_dir.glob("*.png"))}

    render_project_visual_cards(series_root, "proj_test")

    after = {p.name: p.stat().st_mtime_ns for p in sorted(cards_dir.glob("*.png"))}
    assert before == after  # 同内容哈希 → 复用，不重写


def test_render_reuses_existing_card_when_panel_edited(workspace_root: Path) -> None:
    """改动一拍的批注文案时，其余卡片文件名与内容保持不变（哈希复用）。"""
    series_root, _ = _setup_project(workspace_root)
    render_project_visual_cards(series_root, "proj_test")
    cards_dir = project_root_for(series_root, "proj_test") / "03_visuals" / "cards"
    before = {p.name: p.read_bytes() for p in sorted(cards_dir.glob("*.png"))}

    script = json.loads((project_root_for(series_root, "proj_test") / "02_script" / "script.json").read_text(encoding="utf-8"))
    for beat in script["beats"]:
        if beat["beat_id"] == "b_002":
            beat["visual"]["card_subtext"] = "新的批注文案"
    save_script(series_root, "proj_test", ProjectScript.model_validate(script))

    render_project_visual_cards(series_root, "proj_test")

    after = {p.name: p.read_bytes() for p in sorted(cards_dir.glob("*.png"))}
    assert len(after) == len(before)
    before_zoom = {n: b for n, b in before.items() if "b_002_annotation_zoom" in n}
    after_zoom = {n: b for n, b in after.items() if "b_002_annotation_zoom" in n}
    assert len(before_zoom) == 1 and len(after_zoom) == 1
    assert before_zoom != after_zoom  # 文案变了 → 新哈希新文件
    for name in before:
        if "b_002_annotation_zoom" not in name:
            assert after[name] == before[name]  # 其余卡片字节级复用


def test_raw_panel_beats_never_render(workspace_root: Path) -> None:
    series_root, _ = _setup_project(workspace_root)
    render_project_visual_cards(series_root, "proj_test")
    cards_dir = project_root_for(series_root, "proj_test") / "03_visuals" / "cards"
    assert not any("b_004" in p.name for p in cards_dir.glob("*.png"))
    resolver = PanelResolver(series_root)
    assert resolver.resolve_image("ep001:p_002").is_file()
