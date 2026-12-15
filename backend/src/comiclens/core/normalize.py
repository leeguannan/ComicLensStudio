"""Text normalization and validation helpers shared across both planes.

This module never copies ``tts_text`` back into ``narration_text``: it only
inspects text. Dependency-free so both the corpus and studio layers can use it.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "CONTROL_TAG_RE",
    "clean_control_tags",
    "has_control_tags",
    "count_clean_chars",
    "normalize_tts_text",
    "contains_hangul",
    "contains_kana",
    "contains_latin_text",
    "detect_untranslated",
    "untranslated_field_warnings",
]


CONTROL_TAG_RE = re.compile(r"<#.*?#>|\[sfx:[^\]]+\]|</|<#|#>|\[sfx:")
_SFX_INLINE_RE = re.compile(r"\[sfx:[^\]]+\]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{3,}")


def clean_control_tags(text: str | None) -> str:
    """Remove TTS/SFX control tags, leaving plain text behind."""
    return CONTROL_TAG_RE.sub("", text or "")


def has_control_tags(text: str | None) -> bool:
    """Return True when ``text`` carries any forbidden control tag marker."""
    return bool(text and CONTROL_TAG_RE.search(text))


def count_clean_chars(text: str | None) -> int:
    """Count readable characters after removing control tags and punctuation."""
    if not text:
        return 0
    stripped = clean_control_tags(text)
    return len(re.sub(r"[\W_]+", "", stripped, flags=re.UNICODE))


def normalize_tts_text(text: str) -> str:
    """Normalize TTS text for cache addressing (inline SFX tags are stripped)."""
    without_sfx = _SFX_INLINE_RE.sub("", text or "")
    return re.sub(r"\s+", " ", without_sfx).strip()


def contains_hangul(text: str | None) -> bool:
    """Detect residual Hangul characters."""
    return bool(text and _HANGUL_RE.search(text))


def contains_kana(text: str | None) -> bool:
    """Detect residual Hiragana / Katakana characters."""
    return bool(text and _KANA_RE.search(text))


def contains_latin_text(text: str | None) -> bool:
    """Detect a Latin word of at least three letters (potential untranslated English)."""
    return bool(text and _LATIN_WORD_RE.search(text))


def detect_untranslated(text: str | None) -> list[str]:
    """Return the ISO language codes whose untranslated residue is present."""
    languages: list[str] = []
    if contains_hangul(text):
        languages.append("ko")
    if contains_kana(text):
        languages.append("ja")
    if contains_latin_text(text):
        languages.append("en")
    return languages


def untranslated_field_warnings(value: Any) -> list[str]:
    """Return field paths that still contain untranslated foreign text.

    ``original_text`` is intentionally excluded: it is expected to preserve the
    source language. ``translated_text`` and other Chinese-facing prose are
    checked.
    """
    from .schemas import PanelVisionRecord

    if not isinstance(value, PanelVisionRecord):
        return []
    warnings: list[str] = []
    if detect_untranslated(value.scene_summary):
        warnings.append("scene_summary")
    for index, bubble in enumerate(value.dialogues):
        if detect_untranslated(bubble.translated_text):
            warnings.append(f"dialogues[{index}].translated_text")
        if detect_untranslated(bubble.speaker):
            warnings.append(f"dialogues[{index}].speaker")
    return warnings
