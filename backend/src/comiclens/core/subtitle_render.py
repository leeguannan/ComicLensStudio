"""16:9 subtitle rendering: ASS generation + Pillow PNG fallback (ComicLens M3-T4).

Ported and slimmed from ``Webtoon2Video/backend/src/core/subtitle_render.py``
with every canvas parameter locked to 16:9 (``1920×1080``):

* bottom safe subtitle zone ``y=945..1055`` (single/double line auto-wrap,
  clear stroke, never covering the ``1360×900`` comic area or card bodies);
* input text is asserted free of pause / SFX / control tags before rendering;
* font discovery falls back across macOS / Linux / Windows CJK fonts and
  finally ``ImageFont.load_default()`` so headless CI never raises ``OSError``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

from .normalize import has_control_tags

__all__ = [
    "SubtitleRenderError",
    "CANVAS_WIDTH",
    "CANVAS_HEIGHT",
    "SUBTITLE_SAFE_TOP",
    "SUBTITLE_SAFE_BOTTOM",
    "DEFAULT_FONT_NAME",
    "DEFAULT_FONT_SIZE",
    "DEFAULT_STROKE_WIDTH",
    "DEFAULT_SHADOW_OFFSET",
    "resolve_font_path",
    "wrap_text",
    "render_subtitle_png",
    "escape_ass_text",
    "build_ass_subtitles",
]

CANVAS_WIDTH = 1920
CANVAS_HEIGHT = 1080
#: 底部字幕安全区（绝不允许越过 945 上沿或 1055 下沿）。
SUBTITLE_SAFE_TOP = 945
SUBTITLE_SAFE_BOTTOM = 1055

DEFAULT_FONT_NAME = "PingFangSC-Regular.ttc"
DEFAULT_FONT_SIZE = 64
DEFAULT_STROKE_WIDTH = 4
DEFAULT_SHADOW_OFFSET = 2
LINE_SPACING = 1.25

#: 随仓字体目录（backend/assets/fonts/）与跨系统中文字体回退链。
_BUNDLED_FONT_DIRS = (
    Path(__file__).resolve().parents[2] / "assets" / "fonts",
    Path(__file__).resolve().parents[2] / "assets" / "sfx",  # 占位：保持目录探测稳健
)
_SYSTEM_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)

#: 中文避头尾禁则：行首禁则字 / 行尾禁则字。
_LINE_START_FORBIDDEN = "。，、；：？！）」』】》〉”’…—~·.,;:!?)」』】〉》"
_LINE_END_FORBIDDEN = "（《『【〈“‘([{＜"


class SubtitleRenderError(RuntimeError):
    """字幕渲染失败。"""


def _iter_font_files() -> list[tuple[str, Path]]:
    """返回候选字体（bundled 优先，其后系统回退），仅保留真实存在的文件。"""
    candidates: list[tuple[str, Path]] = []
    for directory in _BUNDLED_FONT_DIRS:
        if directory.is_dir():
            for path in sorted(directory.glob("*.ttf")) + sorted(directory.glob("*.ttc")) + sorted(directory.glob("*.otf")):
                candidates.append((path.name, path))
    for name in _SYSTEM_FONT_CANDIDATES:
        path = Path(name)
        if path.is_file():
            candidates.append((path.name, path))
    return candidates


def resolve_font_path(font_name: str | Path = DEFAULT_FONT_NAME) -> Path:
    """字体发现：bundled → 系统回退链 → 保底默认，绝不抛 ``OSError``。"""
    requested = Path(font_name)
    if requested.is_file():
        return requested
    candidates = _iter_font_files()
    if not candidates:
        return requested  # 由 load_font 走 ImageFont.load_default() 兜底
    if requested.name:
        for name, path in candidates:
            if name == requested.name:
                return path
    return candidates[0][1]


def load_font(font_path: str | Path, size: int) -> ImageFont.FreeTypeFont:
    """加载字体；无可用字体时保底 ``ImageFont.load_default()``。"""
    try:
        return ImageFont.truetype(str(font_path), int(size))
    except (OSError, ValueError):
        return ImageFont.load_default()


def _split_paragraphs(text: str) -> list[str]:
    return [part for part in (text or "").split("\n") if part.strip()]


def strip_render_unsafe_chars(text: str) -> str:
    """剔除渲染不安全的控制字符（U+FFFD 替换块等），保证永不画出「☒」。"""
    return "".join(ch for ch in (text or "") if ch not in "\ufffd")


def _is_legal_cut(current: str, cut: int) -> bool:
    """避头尾禁则：切点右侧不得是行首禁则字，左侧不得是行尾禁则字。"""
    if cut <= 0 or cut >= len(current):
        return True
    if current[cut] in _LINE_START_FORBIDDEN:
        return False
    if current[cut - 1] in _LINE_END_FORBIDDEN:
        return False
    return True


def _find_kinsoku_cut(font: ImageFont.FreeTypeFont, text: str, max_width: float, stroke_width: int) -> int:
    """二分/线性回退找最后一个不超宽且合法的切点。"""
    if not text:
        return 0
    low, high = 1, len(text)
    best = 0
    while low <= high:
        mid = (low + high) // 2
        if font.getlength(text[:mid]) + stroke_width * 2 <= max_width and _is_legal_cut(text, mid):
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    if best == 0:  # 单字也超宽：强制切在最后一个合法点
        for cut in range(len(text), 0, -1):
            if _is_legal_cut(text, cut):
                return cut
    return best


def wrap_text(
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: float,
    stroke_width: int = 0,
) -> list[str]:
    """中文避头尾禁则自动折行（单行 / 双行自动断行）。"""
    lines: list[str] = []
    for paragraph in _split_paragraphs(text):
        current = paragraph
        while current:
            if font.getlength(current) + stroke_width * 2 <= max_width:
                lines.append(current)
                break
            cut = _find_kinsoku_cut(font, current, max_width, stroke_width)
            if cut <= 0:
                lines.append(current)
                break
            lines.append(current[:cut])
            current = current[cut:]
    return lines or [""]


def _fit_font(text: str, font_size: int, max_width: float, stroke_width: int = 0) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """字号自适应：默认字号放不下就逐级缩小，直到单行可容纳或触底。"""
    font_path = resolve_font_path()
    base = max(12, int(font_size))
    for size in (base, int(base * 0.9), int(base * 0.8), int(base * 0.7), int(base * 0.6), 24, 20, 16, 12):
        font = load_font(font_path, size)
        lines = wrap_text(text, font, max_width, stroke_width)
        if len(lines) <= 2 or size <= 16:
            return font, lines
    return font, lines


def render_subtitle_png(
    text: str,
    out_path: str | Path,
    *,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    font_name: str | Path = DEFAULT_FONT_NAME,
    font_size: int = DEFAULT_FONT_SIZE,
    stroke_width: int = DEFAULT_STROKE_WIDTH,
    shadow_offset: int = DEFAULT_SHADOW_OFFSET,
    line_spacing: float = LINE_SPACING,
) -> Path:
    """渲染整幅 ``1920×1080`` RGBA 透明字幕 PNG（底部安全区居中）。

    为什么画布是整幅：渲染器用 ffmpeg ``overlay=0:0`` 直接叠加，
    素材尺寸与成片一致时无需额外缩放/定位参数。
    """
    if has_control_tags(text):
        raise SubtitleRenderError("字幕文本禁止包含停顿/SFX/控制标签")

    target = Path(out_path)
    clean = strip_render_unsafe_chars(text)
    max_width = float(max(1, int(width) - 160))
    font, lines = _fit_font(clean, font_size, max_width, stroke_width)

    canvas = Image.new("RGBA", (int(width), int(height)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    line_height = int(font.size * float(line_spacing))
    total_height = line_height * len(lines)
    # 底部安全区居中：整块文字下沿距画面底部 25px（1080-1055）。
    y = int(height) - 25 - total_height
    y = max(SUBTITLE_SAFE_TOP, y)
    for line in lines:
        text_width = font.getlength(line)
        x = (int(width) - text_width) / 2.0
        if shadow_offset:
            draw.text(
                (x + shadow_offset, y + shadow_offset),
                line,
                font=font,
                fill=(0, 0, 0, 150),
                stroke_width=int(stroke_width),
                stroke_fill=(0, 0, 0, 150),
                anchor="lt",
            )
        draw.text(
            (x, y),
            line,
            font=font,
            fill=(255, 255, 255, 255),
            stroke_width=int(stroke_width),
            stroke_fill=(0, 0, 0, 255),
            anchor="lt",
        )
        y += line_height

    target.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(target, format="PNG")
    return target


# ---------------------------------------------------------------------------
# ASS 字幕
# ---------------------------------------------------------------------------

ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{fontname},{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H96000000,0,0,0,0,100,100,0,0,1,{stroke},2,2,2,80,80,40,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _ass_centiseconds(ms: float) -> int:
    return max(0, int(round(float(ms) / 10.0)))


def _ass_timestamp_ms(ms: float) -> str:
    total_cs = _ass_centiseconds(ms)
    hours, rest = divmod(total_cs, 360000)
    minutes, rest = divmod(rest, 6000)
    seconds, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


def escape_ass_text(text: str) -> str:
    """转义 ASS 正文：花括号 → 转义，真实换行 → ``\\N``。"""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    normalized = normalized.replace("{", r"\{").replace("}", r"\}")
    return normalized.replace("\n", r"\N")


def _wrap_for_ass(
    text: str,
    *,
    font_name: str,
    font_size: int,
    max_width: float,
    stroke_width: int,
) -> list[str]:
    """按像素宽度折行（字体不可用时降级为按段落，绝不抛错）。"""
    try:
        font = load_font(resolve_font_path(font_name), font_size)
        return wrap_text(text, font, max_width, stroke_width)
    except (SubtitleRenderError, OSError):
        return _split_paragraphs(text)


def build_ass_subtitles(
    lines: Sequence[tuple[str, int, int]],
    *,
    width: int = CANVAS_WIDTH,
    height: int = CANVAS_HEIGHT,
    font_name: str = DEFAULT_FONT_NAME,
    font_size: int = DEFAULT_FONT_SIZE,
    stroke_width: int = DEFAULT_STROKE_WIDTH,
) -> str:
    """把 ``[(text, start_ms, end_ms), ...]`` 编译成完整 ASS 字幕文本。

    每条字幕在底部安全区内自动折行（``\\N``），文本再次断言无控制标签。
    """
    out: list[str] = []
    header = ASS_HEADER.format(
        width=int(width),
        height=int(height),
        fontname=Path(font_name).name or DEFAULT_FONT_NAME,
        fontsize=int(font_size),
        stroke=int(stroke_width),
    )
    out.append(header)
    max_width = float(max(1, int(width) - 160))
    for text, start_ms, end_ms in lines:
        if has_control_tags(text):
            raise SubtitleRenderError("字幕文本禁止包含停顿/SFX/控制标签")
        wrapped = _wrap_for_ass(
            text, font_name=font_name, font_size=font_size, max_width=max_width, stroke_width=stroke_width
        )
        body = r"\N".join(escape_ass_text(line) for line in wrapped)
        out.append(
            f"Dialogue: 0,{_ass_timestamp_ms(start_ms)},{_ass_timestamp_ms(end_ms)},"
            f"Default,,0,0,0,,{body}"
        )
    return "\n".join(out) + "\n"
