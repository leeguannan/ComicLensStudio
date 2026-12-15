"""M3-T1: pre-render non ``raw_panel`` beats to 1920x1080 PNG cards.

Every beat whose ``visual.kind`` is ``title_card`` / ``annotation_zoom`` /
``split_compare`` is rendered once with Pillow (+ OpenCV/numpy helpers) into
``projects/{project_id}/03_visuals/cards/``. The renderer (M3-T5) later drops
the whole card onto the frame, so the studio plane never runs Pillow during
video encoding.

Red lines honoured here:

- 16:9 only: every card is exactly 1920x1080.
- No absolute paths ever land on disk: ``rendered_card_relpath`` is stored
  relative to ``project_root`` (``03_visuals/cards/<file>.png``).
- Re-render is idempotent: the output filename embeds a content hash, so a
  second run with identical inputs reuses the existing file untouched.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import uuid
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from ..core.schemas import ProjectScript, ScriptBeat, parse_panel_key
from ..core.panel_resolver import PanelResolver
from .project_store import load_project, load_script, project_root_for, save_script

__all__ = [
    "CARD_WIDTH",
    "CARD_HEIGHT",
    "render_project_visual_cards",
]

CARD_WIDTH = 1920
CARD_HEIGHT = 1080

CARDS_RELPATH = "03_visuals/cards"

#: Palette shared by the three card kinds (dark slate base + signal red).
BASE_BG = (14, 17, 23)  # #0E1117
ACCENT_RED = (230, 57, 70)  # #E63946
HIGHLIGHT_RED = (255, 59, 48)  # #FF3B30
TEXT_PRIMARY = (242, 245, 249)  # #F2F5F9
TEXT_SECONDARY = (154, 164, 178)  # #9AA4B2
TEXT_MUTED = (147, 160, 180)  # #93A0B4
PANEL_BG = (11, 14, 20)  # #0B0E14
DIVIDER = (42, 49, 64)  # #2A3140

_FONT_CACHE: dict[tuple[str, int], Any] = {}

#: Font discovery order: bundled assets first, then per-OS system fonts.
_SYSTEM_FONT_CANDIDATES: tuple[str, ...] = (
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    # Linux
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallback.ttf",
    # Windows
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
)


def _bundled_fonts_dir() -> Path:
    """``backend/assets/fonts`` resolved from this module's location."""
    return Path(__file__).resolve().parents[3] / "assets" / "fonts"


def _find_font_file() -> Path | None:
    """Locate a usable CJK-capable font file, or ``None`` for the bitmap fallback."""
    fonts_dir = _bundled_fonts_dir()
    if fonts_dir.is_dir():
        for pattern in ("*.ttf", "*.otf", "*.ttc", "*.otc"):
            matches = sorted(fonts_dir.glob(pattern))
            if matches:
                return matches[0]
    for candidate in _SYSTEM_FONT_CANDIDATES:
        if Path(candidate).is_file():
            return Path(candidate)
    return None


def _load_font(size: int) -> Any:
    """Load a font at ``size``; never raises (bitmap fallback for headless CI)."""
    key = ("any", size)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    font_file = _find_font_file()
    font: Any = None
    if font_file is not None:
        try:
            font = ImageFont.truetype(str(font_file), size=size, index=0)
        except OSError:
            font = None
    if font is None:
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:  # pragma: no cover - older Pillow without size kwarg
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _write_bytes_atomic(path: Path, data: bytes) -> Path:
    """Atomically write binary content (same-fs temp + ``os.replace``)."""
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _wrap_text(text: str, font: Any, max_width: int, max_lines: int = 3) -> list[str]:
    """Greedy wrap: CJK char-by-char, Latin word-by-word."""
    if not text:
        return []
    is_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in text)
    tokens = list(text) if is_cjk else text.split(" ")
    lines: list[str] = []
    current = ""
    for token in tokens:
        separator = "" if is_cjk else " "
        trial = token if not current else current + separator + token
        if not current or font.getlength(trial) <= max_width:
            current = trial
            continue
        lines.append(current)
        current = token
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current)
    return lines[:max_lines]


def _vignette(size: tuple[int, int], strength: float = 0.5) -> np.ndarray:
    """Radial darkening mask (1.0 = untouched, 0.0 = full strength at corners)."""
    width, height = size
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    radius_x, radius_y = width / 2.0, height / 2.0
    dist = np.sqrt(((xs - radius_x) / radius_x) ** 2 + ((ys - radius_y) / radius_y) ** 2)
    alpha = np.clip((dist - 0.55) / 0.45, 0.0, 1.0) * strength
    return alpha.astype(np.float32)


def _apply_vignette(img: Image.Image, strength: float = 0.5) -> Image.Image:
    alpha = _vignette(img.size, strength)
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    arr = arr * (1.0 - alpha[..., None])
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")


def _contain(
    img: Image.Image,
    box: tuple[int, int, int, int],
    bg: tuple[int, int, int] = PANEL_BG,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Scale ``img`` into ``box`` keeping aspect; return (canvas, placed rect)."""
    x1, y1, x2, y2 = box
    target_w, target_h = x2 - x1, y2 - y1
    scale = min(target_w / img.width, target_h / img.height)
    new_w, new_h = max(1, round(img.width * scale)), max(1, round(img.height * scale))
    placed = (
        x1 + (target_w - new_w) // 2,
        y1 + (target_h - new_h) // 2,
        x1 + (target_w - new_w) // 2 + new_w,
        y1 + (target_h - new_h) // 2 + new_h,
    )
    canvas = Image.new("RGB", (target_w, target_h), bg)
    canvas.paste(img.resize((new_w, new_h), Image.LANCZOS), (placed[0] - x1, placed[1] - y1))
    return canvas, placed


def _darken(img: Image.Image, factor: float = 0.72) -> Image.Image:
    arr = np.asarray(img.convert("RGB"), dtype=np.float32) * factor
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")


def _bbox_rect(placed: tuple[int, int, int, int], bbox: list[float]) -> tuple[int, int, int, int]:
    """Map a normalized [0,1] annotation bbox onto a placed image rect."""
    px1, py1, px2, py2 = placed
    return (
        round(px1 + bbox[0] * (px2 - px1)),
        round(py1 + bbox[1] * (py2 - py1)),
        round(px1 + bbox[2] * (px2 - px1)),
        round(py1 + bbox[3] * (py2 - py1)),
    )


# ---------------------------------------------------------------------------
# Card renderers
# ---------------------------------------------------------------------------


def _render_title_card(beat: ScriptBeat) -> Image.Image:
    """Deep-slate title card: vignette base, red spine, section label, headline."""
    visual = beat.visual
    headline = visual.card_headline or beat.narration_text[:28]
    img = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), BASE_BG)
    img = _apply_vignette(img, strength=0.55)
    draw = ImageDraw.Draw(img)

    draw.rectangle([0, 0, 26, CARD_HEIGHT], fill=ACCENT_RED)

    label_font = _load_font(36)
    draw.text((96, 56), beat.section_id, font=label_font, fill=TEXT_MUTED)

    headline_font = _load_font(78)
    lines = _wrap_text(headline, headline_font, max_width=CARD_WIDTH - 240, max_lines=3)
    line_height = 96
    total_h = line_height * len(lines)
    top = (CARD_HEIGHT - total_h) // 2 - 40
    for index, line in enumerate(lines):
        draw.text(
            ((CARD_WIDTH - headline_font.getlength(line)) // 2, top + index * line_height),
            line,
            font=headline_font,
            fill=TEXT_PRIMARY,
        )

    if visual.card_subtext:
        sub_font = _load_font(40)
        sub_lines = _wrap_text(visual.card_subtext, sub_font, max_width=CARD_WIDTH - 320, max_lines=2)
        sub_top = top + total_h + 56
        for index, line in enumerate(sub_lines):
            draw.text(
                ((CARD_WIDTH - sub_font.getlength(line)) // 2, sub_top + index * 52),
                line,
                font=sub_font,
                fill=TEXT_SECONDARY,
            )
    return img


def _render_annotation_zoom(
    beat: ScriptBeat,
    resolver: PanelResolver,
) -> Image.Image:
    """Left half shows the panel with a red highlight; right half zooms the crop."""
    visual = beat.visual
    panel_key = visual.panel_keys[0]
    source = resolver.resolve_image(panel_key)
    source_img = Image.open(source).convert("RGB")

    img = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), PANEL_BG)
    draw = ImageDraw.Draw(img)

    left_box = (48, 48, 1104, 912)  # left canvas ~55% width
    left_img, placed = _contain(source_img, left_box)
    left_img = _darken(left_img, factor=0.72)
    img.paste(left_img, (left_box[0], left_box[1]))
    draw.rectangle(left_box, outline=DIVIDER, width=3)

    highlight = _bbox_rect(placed, visual.annotation_bbox)
    draw.rectangle(highlight, outline=HIGHLIGHT_RED, width=6)

    right_box = (1136, 48, 1872, 912)  # right canvas ~38% width
    bbox_px = (
        round(visual.annotation_bbox[0] * source_img.width),
        round(visual.annotation_bbox[1] * source_img.height),
        round(visual.annotation_bbox[2] * source_img.width),
        round(visual.annotation_bbox[3] * source_img.height),
    )
    crop = source_img.crop(bbox_px)
    zoom_img, _ = _contain(crop, right_box)
    img.paste(zoom_img, (right_box[0], right_box[1]))
    draw.rectangle(right_box, outline=DIVIDER, width=3)

    mid = (highlight[1] + highlight[3]) // 2
    draw.line([(highlight[2], mid), (right_box[0], mid)], fill=HIGHLIGHT_RED, width=3)

    strip_h = 190
    strip_w = right_box[2] - right_box[0]
    strip = Image.new("RGBA", (strip_w, strip_h), (10, 13, 19, 232))
    strip_draw = ImageDraw.Draw(strip)
    # 先写字、最后再 paste：否则文字画在已分离的 strip 上不会出现在成图上。
    headline_font = _load_font(40)
    sub_font = _load_font(30)
    headline_lines = _wrap_text(
        visual.card_headline or beat.narration_text[:24],
        headline_font,
        max_width=strip_w - 56,
        max_lines=2,
    )
    cursor_y = 12
    for line in headline_lines:
        strip_draw.text((28, cursor_y), line, font=headline_font, fill=TEXT_PRIMARY)
        cursor_y += 46
    if visual.card_subtext:
        sub_lines = _wrap_text(visual.card_subtext, sub_font, max_width=strip_w - 56, max_lines=2)
        for line in sub_lines:
            if cursor_y + 36 > strip_h:
                break
            strip_draw.text((28, cursor_y + 2), line, font=sub_font, fill=TEXT_SECONDARY)
            cursor_y += 36
    img.paste(strip, (right_box[0], right_box[1] + (right_box[3] - right_box[1]) - strip_h), strip)

    episode_no, _ = parse_panel_key(panel_key)
    badge_font = _load_font(28)
    badge_text = f"EP.{episode_no:03d}"
    draw.rectangle(
        [left_box[0] + 24, left_box[1] + 24, left_box[0] + 24 + badge_font.getlength(badge_text) + 28, left_box[1] + 68],
        fill=(20, 24, 33),
    )
    draw.text((left_box[0] + 38, left_box[1] + 32), badge_text, font=badge_font, fill=TEXT_SECONDARY)
    return img


def _render_split_compare(beat: ScriptBeat, resolver: PanelResolver) -> Image.Image:
    """Two panels side by side with episode badges, compare labels and a VS divider."""
    visual = beat.visual
    left_key, right_key = visual.panel_keys[0], visual.panel_keys[1]
    left_img = Image.open(resolver.resolve_image(left_key)).convert("RGB")
    right_img = Image.open(resolver.resolve_image(right_key)).convert("RGB")

    img = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), PANEL_BG)
    draw = ImageDraw.Draw(img)

    title_font = _load_font(54)
    draw.rectangle([0, 0, CARD_WIDTH, 120], fill=BASE_BG)
    draw.line([(0, 120), (CARD_WIDTH, 120)], fill=ACCENT_RED, width=4)
    title = visual.card_headline or beat.narration_text[:28]
    draw.text(((CARD_WIDTH - title_font.getlength(title)) // 2, 34), title, font=title_font, fill=TEXT_PRIMARY)

    left_box = (60, 120, 930, 880)
    right_box = (990, 120, 1860, 880)
    left_img, _ = _contain(left_img, left_box)
    right_img, _ = _contain(right_img, right_box)
    img.paste(left_img, (left_box[0], left_box[1]))
    img.paste(right_img, (right_box[0], right_box[1]))
    draw.rectangle(left_box, outline=DIVIDER, width=3)
    draw.rectangle(right_box, outline=DIVIDER, width=3)

    labels = visual.compare_labels or ["", ""]
    left_no, _ = parse_panel_key(left_key)
    right_no, _ = parse_panel_key(right_key)
    badge_font = _load_font(28)
    label_font = _load_font(38)
    for box, panel_no, label in (
        (left_box, left_no, labels[0]),
        (right_box, right_no, labels[1]),
    ):
        badge_text = f"EP.{panel_no:03d}"
        draw.rectangle(
            [box[0] + 24, box[1] + 24, box[0] + 24 + badge_font.getlength(badge_text) + 28, box[1] + 68],
            fill=(20, 24, 33),
        )
        draw.text((box[0] + 38, box[1] + 32), badge_text, font=badge_font, fill=TEXT_SECONDARY)
        if label:
            draw.text(
                ((box[0] + box[2]) // 2 - label_font.getlength(label) // 2, box[3] + 28),
                label,
                font=label_font,
                fill=TEXT_PRIMARY,
            )

    draw.line([(960, 120), (960, 880)], fill=DIVIDER, width=4)
    vs_font = _load_font(64)
    draw.text((960 - vs_font.getlength("VS") // 2, 470), "VS", font=vs_font, fill=ACCENT_RED)
    return img


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _source_sha256(resolver: PanelResolver, panel_key: str) -> str:
    image_path = resolver.resolve_image(panel_key)
    digest = hashlib.sha256()
    with open(image_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _card_content_hash(beat: ScriptBeat, source_hashes: dict[str, str]) -> str:
    """8-hex content hash covering kind, panels, source bytes and copy fields."""
    visual = beat.visual
    payload: dict[str, object] = {
        "kind": visual.kind,
        "panel_keys": list(visual.panel_keys),
        "source_image_sha256": [source_hashes.get(key) for key in visual.panel_keys],
        "card_headline": visual.card_headline,
        "card_subtext": visual.card_subtext,
        "annotation_bbox": list(visual.annotation_bbox) if visual.annotation_bbox else [],
        "compare_labels": list(visual.compare_labels),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]


def render_project_visual_cards(
    series_root: Path | str,
    project_id: str,
    *,
    resolver: PanelResolver | None = None,
    force: bool = False,
) -> ProjectScript:
    """Render every non ``raw_panel`` beat of a project and backfill relpaths.

    ``raw_panel`` beats are left untouched: the renderer draws the original
    panel image directly. Existing cards whose content hash matches are reused
    verbatim, so re-running the orchestration never rewrites a PNG.
    """
    series_root = Path(series_root)
    if resolver is None:
        resolver = PanelResolver(series_root)

    load_project(series_root, project_id)  # fail fast on unknown project
    script = load_script(series_root, project_id)
    project_root = project_root_for(series_root, project_id)
    cards_dir = project_root / CARDS_RELPATH
    cards_dir.mkdir(parents=True, exist_ok=True)
    referenced: set[str] = set()

    for beat in script.beats:
        if beat.visual is None or beat.visual.kind == "raw_panel":
            continue

        source_hashes = {key: _source_sha256(resolver, key) for key in beat.visual.panel_keys}
        content_hash = _card_content_hash(beat, source_hashes)
        filename = f"{beat.beat_id}_{beat.visual.kind}_{content_hash}.png"
        relpath = f"{CARDS_RELPATH}/{filename}"
        target = cards_dir / filename

        if force or not target.is_file():
            if beat.visual.kind == "title_card":
                card = _render_title_card(beat)
            elif beat.visual.kind == "annotation_zoom":
                card = _render_annotation_zoom(beat, resolver)
            elif beat.visual.kind == "split_compare":
                card = _render_split_compare(beat, resolver)
            else:  # pragma: no cover - schema locks the kind enum
                raise ValueError(f"未知视觉指令类型：{beat.visual.kind}")
            buffer = io.BytesIO()
            card.save(buffer, format="PNG")
            _write_bytes_atomic(target, buffer.getvalue())

        beat.visual.rendered_card_relpath = relpath
        referenced.add(filename)

    # 清理孤儿卡片：内容哈希变化后旧文件不再被任何拍引用，删除避免堆积。
    for stale in cards_dir.glob("*.png"):
        if stale.name not in referenced:
            stale.unlink()

    save_script(series_root, project_id, script)
    return script
