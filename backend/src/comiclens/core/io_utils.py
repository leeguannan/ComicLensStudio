"""Atomic file writes.

Every persisted JSON / text artifact goes through :func:`write_text_atomic` or
:func:`write_json_atomic`. The temporary file lives in the target directory so
``os.replace`` is an atomic rename on the same filesystem, and it is removed if
the write fails before the rename.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

__all__ = ["write_text_atomic", "write_json_atomic", "write_bytes_atomic"]


def _temp_path_for(target: Path) -> Path:
    return target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")


def write_text_atomic(path: Path | str, content: str, encoding: str = "utf-8") -> Path:
    """Write ``content`` to ``path`` atomically and return the target path."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _temp_path_for(target)
    try:
        with open(tmp_path, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def write_json_atomic(
    path: Path | str,
    data: Any,
    indent: int | None = 2,
    *,
    ensure_ascii: bool = False,
    newline: bool = False,
) -> Path:
    """Serialize ``data`` as JSON and write it atomically to ``path``."""
    text = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent)
    if newline:
        text += "\n"
    return write_text_atomic(path, text)


def write_bytes_atomic(path: Path | str, content: bytes) -> Path:
    """Write raw bytes (e.g. WAV audio) to ``path`` atomically."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _temp_path_for(target)
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target
