"""Image preprocessing: proportional resize + Base64 data URL encoding."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps

MAX_VISION_EDGE = 1280
DEFAULT_QUALITY = 85
DATA_URL_PREFIX = "data:image/jpeg;base64,"
PNG_DATA_URL_PREFIX = "data:image/png;base64,"

ImageFormat = Literal["JPEG", "PNG"]

__all__ = [
    "MAX_VISION_EDGE",
    "DEFAULT_QUALITY",
    "DATA_URL_PREFIX",
    "PNG_DATA_URL_PREFIX",
    "load_image",
    "resize_for_vision",
    "encode_pil_data_url",
    "encode_image_data_url",
    "decode_data_url_size",
]


def load_image(path: str | Path) -> Image.Image:
    """Open an image, fix EXIF orientation and convert to RGB."""
    with Image.open(path) as raw:
        image = ImageOps.exif_transpose(raw)
        return image.convert("RGB")


def resize_for_vision(image: Image.Image, *, max_edge: int = MAX_VISION_EDGE) -> Image.Image:
    """Proportionally shrink so the longest edge is <= max_edge; never upscale."""
    width, height = image.size
    longest = max(width, height)
    if longest <= 0 or longest <= max_edge:
        return image
    ratio = max_edge / longest
    target = (max(1, round(width * ratio)), max(1, round(height * ratio)))
    return image.resize(target, Image.Resampling.LANCZOS)


def encode_pil_data_url(
    image: Image.Image,
    *,
    quality: int = DEFAULT_QUALITY,
    format: ImageFormat = "JPEG",
) -> str:
    """Encode an in-memory PIL image as a Base64 data URL (no resizing)."""
    buffer = io.BytesIO()
    if format == "PNG":
        image.save(buffer, format="PNG")
        payload = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"{PNG_DATA_URL_PREFIX}{payload}"
    image.save(buffer, format="JPEG", quality=quality)
    payload = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"{DATA_URL_PREFIX}{payload}"


def encode_image_data_url(
    path: str | Path,
    *,
    max_edge: int = MAX_VISION_EDGE,
    quality: int = DEFAULT_QUALITY,
    format: ImageFormat = "JPEG",
) -> str:
    """Resize an image file and encode it as a Base64 data URL."""
    image = resize_for_vision(load_image(path), max_edge=max_edge)
    return encode_pil_data_url(image, quality=quality, format=format)


def decode_data_url_size(data_url: str) -> tuple[int, int]:
    """Decode the pixel dimensions of a generated data URL."""
    if data_url.startswith(DATA_URL_PREFIX):
        prefix = DATA_URL_PREFIX
    elif data_url.startswith(PNG_DATA_URL_PREFIX):
        prefix = PNG_DATA_URL_PREFIX
    else:
        raise ValueError("不是本模块生成的 JPEG/PNG Data URL")
    raw = base64.b64decode(data_url[len(prefix):])
    with Image.open(io.BytesIO(raw)) as image:
        return image.size
