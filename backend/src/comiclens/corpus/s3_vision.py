"""Stage 3: VLM vision extraction for valid panels with content-hash caching.

The cache key is ``sha256(f"{content_sha256}|{vision_model}|{prompt_version}")[:32]``
stored under ``series_root/_global_cache/vision/``. Only valid panels (not blank,
ultra-thin or blacklisted) are sent to the vision model. Cached results are reused
across runs, even if the episode's ``03_vision/vision.json`` was removed.

An optional ``CharacterRegistry`` is the only contextual input; it is injected
into the prompt solely for name disambiguation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from ..core.io_utils import write_json_atomic
from ..core.normalize import detect_untranslated, untranslated_field_warnings
from ..core.schemas import (
    CharacterRegistry,
    DialogueBubble,
    EpisodePanelsManifest,
    EpisodeVisionManifest,
    PanelRecord,
    PanelVisionRecord,
)
from ..providers.image_utils import encode_pil_data_url
from ..providers.llm_base import ChatMessage, ContentPart, parse_json_response

logger = logging.getLogger(__name__)

__all__ = [
    "PROMPT_VERSION",
    "DEFAULT_VISION_MODEL",
    "TALL_PANEL_SLICE_THRESHOLD",
    "TALL_PANEL_SLICE_WIDTH",
    "TALL_PANEL_SLICE_HEIGHT",
    "TALL_PANEL_SLICE_OVERLAP",
    "VisionError",
    "PanelTile",
    "VisionStats",
    "PanelsManifestMissingError",
    "PROMPTS_DIR",
    "prompt_version",
    "load_prompt_template",
    "cache_dir_for",
    "cache_key_for",
    "cache_path_for",
    "slice_tall_panel",
    "extract_episode_vision",
]

PROMPT_VERSION = "v1"
DEFAULT_VISION_MODEL = "qwen3.7-plus"

TALL_PANEL_SLICE_THRESHOLD = 1800
TALL_PANEL_SLICE_WIDTH = 1024
TALL_PANEL_SLICE_HEIGHT = 1600
TALL_PANEL_SLICE_OVERLAP = 250
TALL_PANEL_SLICE_MIN_HEIGHT = 400

DEFAULT_BATCH_SIZE = 4

#: ``backend/prompts`` next to ``src/`` — four parents from this module file.
PROMPTS_DIR = Path(__file__).resolve().parents[3] / "prompts"
VISION_MANIFEST_FILENAME = "vision.json"


class VisionError(RuntimeError):
    """Vision extraction failure."""


class PanelsManifestMissingError(VisionError):
    """``02_panels/panels.json`` is missing or unreadable."""


@dataclass(frozen=True)
class PanelTile:
    """One in-memory slice of a very tall panel."""

    image: Image.Image
    top: int
    bottom: int
    total_height: int
    index: int
    count: int


@dataclass
class VisionStats:
    """Counters for one extraction run."""

    cache_hits: int = 0
    cache_misses: int = 0
    vlm_calls: int = 0
    skipped_invalid: int = 0
    panels: int = 0


@dataclass
class _ExtractOutcome:
    records: list[PanelVisionRecord] = field(default_factory=list)
    stats: VisionStats = field(default_factory=VisionStats)


def prompt_version(prompt_path: str | Path | None = None) -> str:
    """Return a stable prompt fingerprint (template SHA-256 prefix + version)."""
    path = Path(prompt_path) if prompt_path is not None else PROMPTS_DIR / "vision_extract_batch.md"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:8]
    return f"{PROMPT_VERSION}-{digest}"


def load_prompt_template(prompt_path: str | Path | None = None) -> str:
    path = Path(prompt_path) if prompt_path is not None else PROMPTS_DIR / "vision_extract_batch.md"
    return path.read_text(encoding="utf-8")


def cache_dir_for(series_root: str | Path) -> Path:
    return Path(series_root) / "_global_cache" / "vision"


def cache_key_for(content_sha256: str, *, vision_model: str, prompt_version_value: str) -> str:
    raw = f"{content_sha256}|{vision_model}|{prompt_version_value}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def cache_path_for(
    series_root: str | Path,
    content_sha256: str,
    *,
    vision_model: str,
    prompt_version_value: str,
) -> Path:
    return cache_dir_for(series_root) / (
        f"{cache_key_for(content_sha256, vision_model=vision_model, prompt_version_value=prompt_version_value)}.json"
    )


def _load_cached(path: Path, *, panel_key: str, content_sha256: str) -> PanelVisionRecord | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("content_sha256") != content_sha256:
        return None
    payload = dict(payload)
    payload["panel_key"] = panel_key
    try:
        return PanelVisionRecord.model_validate(payload)
    except Exception:  # cache written by an older schema shape
        return None


def _write_cache(path: Path, record: PanelVisionRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, record.model_dump(mode="json"))


def slice_tall_panel(image_path: str | Path) -> list[PanelTile]:
    """Slice a tall image into overlapping in-memory tiles (read-only on disk)."""
    try:
        with Image.open(image_path) as raw:
            image = ImageOps.exif_transpose(raw).convert("RGB")
    except Exception:
        return []
    width, height = image.size
    if not width or not height or height <= TALL_PANEL_SLICE_THRESHOLD:
        return []
    if width > TALL_PANEL_SLICE_WIDTH:
        scale = TALL_PANEL_SLICE_WIDTH / float(width)
        image = image.resize(
            (TALL_PANEL_SLICE_WIDTH, max(1, round(height * scale))),
            Image.Resampling.LANCZOS,
        )
        width, height = image.size
    span = TALL_PANEL_SLICE_HEIGHT - TALL_PANEL_SLICE_OVERLAP
    count = max(1, math.ceil((height - TALL_PANEL_SLICE_OVERLAP) / span))
    if count == 1:
        ranges = [(0, height)]
    else:
        stride = (height - TALL_PANEL_SLICE_HEIGHT) / (count - 1)
        ranges = [
            (round(index * stride), min(height, round(index * stride) + TALL_PANEL_SLICE_HEIGHT))
            for index in range(count)
        ]
    return [
        PanelTile(
            image=image.crop((0, begin, width, end)),
            top=begin,
            bottom=end,
            total_height=height,
            index=index,
            count=len(ranges),
        )
        for index, (begin, end) in enumerate(ranges)
    ]


#: Backwards-friendly alias used in earlier notes.
_slice_tall_panel = slice_tall_panel


def _characters_block(
    characters: CharacterRegistry | None,
) -> str:
    if characters is None or not characters.characters:
        return "（无参考名单；遇到无法确认的人物请使用外貌占位描述）"
    lines: list[str] = []
    for entry in characters.characters:
        parts = [f"- {entry.canonical_name}"]
        if entry.aliases:
            parts.append(f"别名：{'、'.join(entry.aliases)}")
        parts.append(f"性别：{entry.gender}")
        if entry.visual_notes:
            parts.append(f"外貌：{entry.visual_notes}")
        lines.append("；".join(parts))
    return "\n".join(lines)


def _build_messages(
    *,
    template: str,
    series_title: str,
    episode_no: int,
    panels: list[tuple[PanelRecord, Path, PanelTile | None]],
    characters_block: str = "（无参考名单）",
) -> list[ChatMessage]:
    keys = [panel.panel_key for panel, _, _ in panels]
    text = (
        template.replace("{{SERIES_TITLE}}", series_title)
        .replace("{{EPISODE_NO}}", str(episode_no))
        .replace("{{PANEL_COUNT}}", str(len(panels)))
        .replace("{{TARGET_PANEL_KEYS}}", ", ".join(keys))
        .replace("{{CHARACTERS}}", characters_block)
    )
    parts: list[ContentPart] = [ContentPart(type="text", text=text)]
    for slot, (panel, image_path, tile) in enumerate(panels, start=1):
        parts.append(
            ContentPart(
                type="text",
                text=f"【待抽取面板 {slot}/{len(panels)}：{panel.panel_key}】",
            )
        )
        if tile is not None:
            data_url = encode_pil_data_url(tile.image)
        else:
            with Image.open(image_path) as raw:
                image = ImageOps.exif_transpose(raw).convert("RGB")
                longest = max(image.size)
                if longest > 1280:
                    ratio = 1280 / float(longest)
                    image = image.resize(
                        (max(1, round(image.width * ratio)), max(1, round(image.height * ratio))),
                        Image.Resampling.LANCZOS,
                    )
                data_url = encode_pil_data_url(image)
        parts.append(ContentPart(type="image_url", image_url=data_url))
    return [ChatMessage(role="user", content=parts)]


def _coerce_bbox(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if any(not (0.0 <= item <= 1.0) for item in numbers):
        return None
    return numbers


def _normalize_dialogue(raw: Any) -> DialogueBubble | None:
    if not isinstance(raw, dict):
        return None
    kind = raw.get("kind", "dialogue")
    if kind == "sfx":
        kind = "sfx_text"
    allowed_kinds = {"dialogue", "thought", "narration_box", "sfx_text", "sign"}
    if kind not in allowed_kinds:
        kind = "dialogue"
    original = str(raw.get("original_text", "") or "").strip()
    translated = str(
        raw.get("translated_text", raw.get("text", "")) or ""
    ).strip()
    speaker = str(raw.get("speaker", raw.get("speaker_guess", "unknown")) or "unknown").strip()
    bbox = raw.get("bbox_norm")
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        bbox = None
    emotion = str(raw.get("emotion", "neutral") or "neutral").strip()
    if emotion not in {
        "calm",
        "happy",
        "angry",
        "sad",
        "shocked",
        "whisper",
        "tense",
        "neutral",
    }:
        emotion = "neutral"
    try:
        return DialogueBubble(
            speaker=speaker or "unknown",
            kind=kind,
            original_text=original,
            translated_text=translated,
            emotion=emotion,
            bbox_norm=list(bbox) if bbox is not None else None,
        )
    except Exception:
        return None


def _record_from_payload(
    payload: dict[str, Any],
    *,
    panel: PanelRecord,
    vision_model: str,
    prompt_version_value: str,
) -> PanelVisionRecord:
    dialogues: list[DialogueBubble] = []
    raw_dialogues = payload.get("dialogues")
    if isinstance(raw_dialogues, list):
        for raw in raw_dialogues:
            bubble = _normalize_dialogue(raw)
            if bubble is not None:
                dialogues.append(bubble)
    score_raw = payload.get("dramatic_score", 1)
    try:
        score = int(round(float(score_raw)))
    except (TypeError, ValueError):
        score = 1
    score = max(1, min(5, score))
    focused = _coerce_bbox(payload.get("key_focus_bbox"))
    if focused is None:
        focused = _coerce_bbox(payload.get("focus_region"))
    characters = payload.get("characters_visible")
    if not isinstance(characters, list):
        characters = []
    record = PanelVisionRecord(
        panel_key=panel.panel_key,
        content_sha256=panel.content_sha256,
        vision_model=vision_model,
        prompt_version=prompt_version_value,
        scene_summary=str(payload.get("scene_summary", "") or "").strip(),
        characters_visible=[str(item) for item in characters if isinstance(item, str)],
        dramatic_score=score,
        key_focus_bbox=focused,
        dialogues=dialogues,
        untranslated_warnings=[],
    )
    warnings = untranslated_field_warnings(record)
    if warnings:
        record = record.model_copy(update={"untranslated_warnings": warnings})
    return record


def _extract_panels_payload(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise VisionError(f"模型返回的 JSON 结构异常：{type(data).__name__}")
    items = data.get("panels")
    if items is None:
        return [data]
    if not isinstance(items, list) or not items:
        raise VisionError("模型返回的 panels 为空")
    return [dict(item) for item in items if isinstance(item, dict)]


def _merge_tile_payloads(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-tile results of one tall panel into one payload."""
    if not payloads:
        return {}
    if len(payloads) == 1:
        return payloads[0]
    merged = dict(payloads[0])
    summaries = [str(item.get("scene_summary", "") or "") for item in payloads]
    merged["scene_summary"] = "；".join(item for item in summaries if item)[:400]
    dialogues: list[Any] = []
    seen: set[tuple[str, str]] = set()
    for item in payloads:
        for dialogue in item.get("dialogues", []) or []:
            if not isinstance(dialogue, dict):
                continue
            key = (
                str(dialogue.get("original_text", "")),
                str(dialogue.get("translated_text", dialogue.get("text", ""))),
            )
            if key in seen:
                continue
            seen.add(key)
            dialogues.append(dialogue)
    merged["dialogues"] = dialogues
    scores = []
    for item in payloads:
        try:
            scores.append(int(round(float(item.get("dramatic_score", 1)))))
        except (TypeError, ValueError):
            pass
    if scores:
        merged["dramatic_score"] = max(scores)
    characters: list[str] = []
    for item in payloads:
        for name in item.get("characters_visible", []) or []:
            if isinstance(name, str) and name not in characters:
                characters.append(name)
    merged["characters_visible"] = characters
    return merged


async def _extract_panel(
    client: Any,
    *,
    panel: PanelRecord,
    image_path: Path,
    template: str,
    series_title: str,
    episode_no: int,
    vision_model: str,
    prompt_version_value: str,
    characters_block: str = "（无参考名单）",
) -> tuple[PanelVisionRecord, int]:
    tiles = slice_tall_panel(image_path)
    if tiles:
        tile_payloads: list[dict[str, Any]] = []
        calls = 0
        for tile in tiles:
            messages = _build_messages(
                template=template,
                series_title=series_title,
                episode_no=episode_no,
                panels=[(panel, image_path, tile)],
                characters_block=characters_block,
            )
            response = await client.chat(
                messages,
                model=vision_model,
                temperature=0.2,
                max_tokens=4000,
                enable_thinking=False,
            )
            calls += 1
            content = str(getattr(response, "content", "") or "").strip()
            if not content:
                raise VisionError(f"视觉模型 {vision_model} 返回空内容")
            data = parse_json_response(content)
            items = _extract_panels_payload(data)
            tile_payloads.extend(items)
        payload = _merge_tile_payloads(tile_payloads)
        record = _record_from_payload(
            payload, panel=panel, vision_model=vision_model, prompt_version_value=prompt_version_value
        )
        return record, calls

    messages = _build_messages(
        template=template,
        series_title=series_title,
        episode_no=episode_no,
        panels=[(panel, image_path, None)],
        characters_block=characters_block,
    )
    response = await client.chat(
        messages,
        model=vision_model,
        temperature=0.2,
        max_tokens=4000,
        enable_thinking=False,
    )
    content = str(getattr(response, "content", "") or "").strip()
    if not content:
        raise VisionError(f"视觉模型 {vision_model} 返回空内容")
    data = parse_json_response(content)
    items = _extract_panels_payload(data)
    payload = items[0] if items else {}
    record = _record_from_payload(
        payload, panel=panel, vision_model=vision_model, prompt_version_value=prompt_version_value
    )
    return record, 1


async def extract_episode_vision(
    client: Any,
    *,
    series_root: str | Path,
    series_id: str,
    episode_no: int,
    vision_model: str = DEFAULT_VISION_MODEL,
    prompt_version_value: str | None = None,
    series_title: str = "",
    characters: CharacterRegistry | None = None,
    batch_size: int | None = None,
    prompt_path: str | Path | None = None,
    write_cache: bool = True,
    stats_out: VisionStats | None = None,
    on_progress: Callable[[dict[str, Any]], Any] | None = None,
) -> EpisodeVisionManifest:
    """Extract vision records for every valid panel of an episode.

    Cached panels are served from ``_global_cache/vision/`` without touching the
    VLM; only cache misses are batched into calls.
    """
    root = Path(series_root)
    panels_manifest_path = (
        root / "corpus" / "episodes" / f"ep_{episode_no:03d}" / "02_panels" / "panels.json"
    )
    if not panels_manifest_path.is_file():
        raise PanelsManifestMissingError(f"缺少切图清单：{panels_manifest_path}")
    try:
        panels_manifest = EpisodePanelsManifest.model_validate(
            json.loads(panels_manifest_path.read_text(encoding="utf-8"))
        )
    except Exception as exc:
        raise PanelsManifestMissingError(f"切图清单不合法：{exc}") from exc
    version = prompt_version_value or prompt_version(prompt_path)
    template = load_prompt_template(prompt_path)

    records: list[PanelVisionRecord] = []
    stats = VisionStats(panels=len(panels_manifest.panels))
    misses: list[PanelRecord] = []
    for panel in panels_manifest.panels:
        if not panel.is_valid:
            stats.skipped_invalid += 1
            continue
        cached_path = cache_path_for(
            root,
            panel.content_sha256,
            vision_model=vision_model,
            prompt_version_value=version,
        )
        cached = _load_cached(
            cached_path, panel_key=panel.panel_key, content_sha256=panel.content_sha256
        )
        if cached is not None:
            records.append(cached)
            stats.cache_hits += 1
        else:
            misses.append(panel)

    stats.cache_misses = len(misses)
    size = max(1, int(batch_size or DEFAULT_BATCH_SIZE))
    character_block = _characters_block(characters)
    tall_misses: list[PanelRecord] = []
    normal_misses: list[PanelRecord] = []
    for panel in misses:
        if slice_tall_panel(root / panel.image_relpath):
            tall_misses.append(panel)
        else:
            normal_misses.append(panel)

    def _notify(
        phase: str,
        done_panels: int,
        *,
        batch_index: int = 0,
        total_batches: int = 0,
    ) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                {
                    "phase": phase,
                    "done_panels": done_panels,
                    "total_valid_panels": stats.panels - stats.skipped_invalid,
                    "cache_hits": stats.cache_hits,
                    "cache_misses": stats.cache_misses,
                    "vlm_calls": stats.vlm_calls,
                    "batch_index": batch_index,
                    "total_batches": total_batches,
                }
            )
        except Exception:  # noqa: BLE001 - 进度回调绝不能影响识图主流程
            pass

    total_batches = len(tall_misses) + (
        (len(normal_misses) + size - 1) // size if normal_misses else 0
    )
    batches_done = 0
    _notify("cache_check", stats.cache_hits, total_batches=total_batches)

    # Tall panels must never be squeezed into a multi-panel batch: each tall
    # panel is sliced into overlapping tiles and extracted one panel at a time.
    for panel in tall_misses:
        image_path = root / panel.image_relpath
        record, calls = await _extract_panel(
            client,
            panel=panel,
            image_path=image_path,
            template=template,
            series_title=series_title,
            episode_no=episode_no,
            vision_model=vision_model,
            prompt_version_value=version,
            characters_block=character_block,
        )
        stats.vlm_calls += calls
        if write_cache:
            _write_cache(
                cache_path_for(
                    root,
                    panel.content_sha256,
                    vision_model=vision_model,
                    prompt_version_value=version,
                ),
                record,
            )
        records.append(record)
        batches_done += 1
        _notify(
            "tall_panel",
            stats.cache_hits + batches_done,
            batch_index=batches_done,
            total_batches=total_batches,
        )

    for offset in range(0, len(normal_misses), size):
        group = normal_misses[offset : offset + size]
        if len(group) == 1:
            panel = group[0]
            image_path = root / panel.image_relpath
            record, calls = await _extract_panel(
                client,
                panel=panel,
                image_path=image_path,
                template=template,
                series_title=series_title,
                episode_no=episode_no,
                vision_model=vision_model,
                prompt_version_value=version,
                characters_block=character_block,
            )
            stats.vlm_calls += calls
            if write_cache:
                _write_cache(
                    cache_path_for(
                        root,
                        panel.content_sha256,
                        vision_model=vision_model,
                        prompt_version_value=version,
                    ),
                    record,
                )
            records.append(record)
            batches_done += 1
            _notify(
                "vlm_batch",
                stats.cache_hits + batches_done,
                batch_index=batches_done,
                total_batches=total_batches,
            )
            continue

        # Multi-panel single call; fall back to per-panel calls if the model's
        # response cannot be matched back to the requested panel keys.
        entries: list[tuple[PanelRecord, Path, PanelTile | None]] = []
        for panel in group:
            entries.append((panel, root / panel.image_relpath, None))
        messages = _build_messages(
            template=template,
            series_title=series_title,
            episode_no=episode_no,
            panels=entries,
            characters_block=character_block,
        )
        response = await client.chat(
            messages,
            model=vision_model,
            temperature=0.2,
            max_tokens=6000,
            enable_thinking=False,
        )
        stats.vlm_calls += 1
        content = str(getattr(response, "content", "") or "").strip()
        if not content:
            raise VisionError(f"视觉模型 {vision_model} 返回空内容")
        data = parse_json_response(content)
        items = _extract_panels_payload(data)
        by_key = {
            str(item.get("panel_key", item.get("panel_id", ""))): item for item in items
        }
        ordered: list[PanelVisionRecord | None] = []
        for panel in group:
            payload = by_key.get(panel.panel_key)
            if payload is None:
                ordered.append(None)
                continue
            record = _record_from_payload(
                payload,
                panel=panel,
                vision_model=vision_model,
                prompt_version_value=version,
            )
            if write_cache:
                _write_cache(
                    cache_path_for(
                        root,
                        panel.content_sha256,
                        vision_model=vision_model,
                        prompt_version_value=version,
                    ),
                    record,
                )
            ordered.append(record)
        missing = [
            (panel, record)
            for panel, record in zip(group, ordered)
            if record is None
        ]
        for panel, record in zip(group, ordered):
            if record is not None:
                records.append(record)
        for panel, _ in missing:
            image_path = root / panel.image_relpath
            record, calls = await _extract_panel(
                client,
                panel=panel,
                image_path=image_path,
                template=template,
                series_title=series_title,
                episode_no=episode_no,
                vision_model=vision_model,
                prompt_version_value=version,
                characters_block=character_block,
            )
            stats.vlm_calls += calls
            if write_cache:
                _write_cache(
                    cache_path_for(
                        root,
                        panel.content_sha256,
                        vision_model=vision_model,
                        prompt_version_value=version,
                    ),
                    record,
                )
            records.append(record)
        batches_done += 1
        _notify(
            "vlm_batch",
            stats.cache_hits + batches_done,
            batch_index=batches_done,
            total_batches=total_batches,
        )

    order = {panel.panel_key: index for index, panel in enumerate(panels_manifest.panels)}
    records.sort(key=lambda record: order.get(record.panel_key, 0))
    manifest = EpisodeVisionManifest(
        series_id=series_id,
        episode_no=episode_no,
        vision_model=vision_model,
        prompt_version=version,
        panels=records,
    )
    vision_dir = root / "corpus" / "episodes" / f"ep_{episode_no:03d}" / "03_vision"
    vision_dir.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        vision_dir / VISION_MANIFEST_FILENAME, manifest.model_dump(mode="json")
    )
    if stats_out is not None:
        stats_out.cache_hits = stats.cache_hits
        stats_out.cache_misses = stats.cache_misses
        stats_out.vlm_calls = stats.vlm_calls
        stats_out.skipped_invalid = stats.skipped_invalid
        stats_out.panels = stats.panels
    return manifest
