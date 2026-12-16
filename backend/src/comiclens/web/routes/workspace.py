"""Workspace, series, character registry, project creation and media routes."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import ValidationError

from ...core.config import AppConfig, load_config
from ...core.io_utils import write_bytes_atomic, write_json_atomic
from ...core.schemas import (
    CharacterRegistry,
    CharacterVoiceEntry,
    ProjectConfig,
    SeriesCatalog,
    validate_relpath,
)
from ...providers.tts_base import TTSError
from ...providers.tts_minimax import (
    DEFAULT_VOICE,
    MINIMAX_PITCH_RANGE,
    MINIMAX_VOICES,
    wav_duration_ms,
)
from ...studio.project_store import (
    ProjectStoreError,
    init_project,
    load_compliance_report,
    load_editorial_plan,
    load_project,
    validate_project_id,
)
from ...studio.tts_engine import (
    TTS_CACHE_RELDIR,
    load_character_registry,
    save_character_registry,
)
from ..server import (
    APP_VERSION,
    ApiError,
    _scrub,
    safe_series_id,
    series_root_of,
)

router = APIRouter(prefix="/api")

_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
}

#: BGM 允许的音频扩展名（工单口径：WAV / MP3 / M4A / OGG）。
BGM_SUFFIXES = frozenset({".wav", ".mp3", ".m4a", ".ogg"})

#: 单个 BGM 文件大小上限（工单口径 50MB）。
MAX_BGM_BYTES = 50 * 1024 * 1024

#: 系列内 BGM 目录（相对 series_root）。
BGM_DIR_REL = "_global_cache/bgm"

#: 角色发现时忽略的泛称（大小写不敏感）。
_GENERIC_SPEAKERS = frozenset(
    item.casefold()
    for item in (
        "",
        "旁白",
        "解说",
        "未知",
        "未知角色",
        "路人",
        "群众",
        "众人",
        "画外音",
        "narrator",
        "unknown",
    )
)
_SAMPLE_LINE_LIMIT = 2
_SAMPLE_LINE_CHARS = 40
_PREVIEW_DEFAULT_TEXT = "你好，这是当前角色的配音音色试听效果。"
_PREVIEW_TEXT_LIMIT = 80
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _\-()]{0,79}$")
_EPISODE_DIR_RE = re.compile(r"^ep_(\d+)$")
_PANEL_EPISODE_RE = re.compile(r"^ep(\d+):")


def _iso_mtime(path: Path) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _read_catalog(series_root: Path) -> SeriesCatalog | None:
    path = series_root / "corpus" / "catalog.json"
    if not path.is_file():
        return None
    try:
        return SeriesCatalog.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def _series_title(series_root: Path, series_id: str) -> str:
    catalog = _read_catalog(series_root)
    if catalog is not None and catalog.series_title.strip():
        return catalog.series_title
    return series_id


def _project_summary(series_root: Path, project_dir: Path) -> dict[str, Any] | None:
    project_file = project_dir / "project.json"
    if not project_file.is_file():
        return None
    try:
        project = load_project(series_root, project_dir.name)
    except (OSError, ValueError, TypeError, ProjectStoreError):
        return None
    plan_approved = False
    try:
        plan_approved = bool(load_editorial_plan(series_root, project_dir.name).approved)
    except (OSError, ValueError, TypeError, FileNotFoundError):
        plan_approved = False
    compliance_passed = False
    try:
        report = load_compliance_report(series_root, project_dir.name)
        compliance_passed = bool(report.all_passed)
    except (OSError, ValueError, TypeError, FileNotFoundError):
        compliance_passed = False
    out_dir = project_dir / "05_out"
    return {
        "project_id": project.project_id,
        "mode": project.mode,
        "source_episodes": list(project.source_episodes),
        "plan_approved": plan_approved,
        "compliance_passed": compliance_passed,
        "has_draft": (out_dir / "draft.mp4").is_file(),
        "has_final": (out_dir / "final.mp4").is_file(),
    }


def _summarize_series(series_root: Path) -> dict[str, Any] | None:
    catalog = _read_catalog(series_root)
    if catalog is None:
        return None
    ingested_episodes: list[int] = []
    partial_episodes: list[int] = []
    for item in catalog.episodes:
        episode_dir = series_root / "corpus" / "episodes" / f"ep_{item.episode_no:03d}"
        status = _episode_ingest_status(series_root, item.episode_no, item.ingested_stages)
        if status == "ready":
            ingested_episodes.append(item.episode_no)
        elif status == "partial":
            partial_episodes.append(item.episode_no)
    projects: list[dict[str, Any]] = []
    projects_dir = series_root / "projects"
    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir():
                continue
            try:
                validate_project_id(child.name)
            except ValueError:
                continue
            summary = _project_summary(series_root, child)
            if summary is not None:
                projects.append(summary)
    return {
        "series_id": catalog.series_id,
        "series_title": catalog.series_title,
        "episode_count": len(catalog.episodes),
        "ingested_episodes": ingested_episodes,
        "ingested_count": len(ingested_episodes),
        "partial_episodes": partial_episodes,
        "projects": projects,
    }


def _read_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


async def _request_json_object(request: Request, *, required: bool) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        if required:
            raise ApiError(422, "请求体不能为空")
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ApiError(422, "请求体必须是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "请求体必须是 JSON 对象")
    return payload


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ApiError(422, "apply 必须是布尔值（true / false）")


def _clean_speaker(raw: Any) -> str:
    """Normalize one speaker name; return ``""`` for empty / generic labels."""
    if not isinstance(raw, str):
        return ""
    name = re.sub(r"\s+", " ", raw).strip()
    if not name or name.casefold() in _GENERIC_SPEAKERS:
        return ""
    if len(name) > 40:
        return ""
    return name


def _add_sample_line(samples: list[str], raw_line: Any) -> None:
    if not isinstance(raw_line, str):
        return
    line = re.sub(r"\s+", " ", raw_line).strip()
    if not line:
        return
    if len(line) > _SAMPLE_LINE_CHARS:
        line = line[:_SAMPLE_LINE_CHARS]
    if line in samples or len(samples) >= _SAMPLE_LINE_LIMIT:
        return
    samples.append(line)


def _discover_speaker_stats(series_root: Path) -> dict[str, dict[str, Any]]:
    """Scan this series' vision dialogues and clip_dialogue beats for real speakers."""
    stats: dict[str, dict[str, Any]] = {}

    def _entry(name: str) -> dict[str, Any]:
        return stats.setdefault(
            name, {"appearances": 0, "episodes": set(), "sample_lines": []}
        )

    episodes_dir = series_root / "corpus" / "episodes"
    if episodes_dir.is_dir():
        for episode_dir in sorted(episodes_dir.iterdir(), key=lambda p: p.name):
            vision_path = episode_dir / "03_vision" / "vision.json"
            if not episode_dir.is_dir() or not vision_path.is_file():
                continue
            data = _read_json_file(vision_path)
            if not isinstance(data, dict):
                continue
            episode_no = 0
            match = _EPISODE_DIR_RE.fullmatch(episode_dir.name)
            if match:
                episode_no = int(match.group(1))
            elif isinstance(data.get("episode_no"), int) and not isinstance(
                data.get("episode_no"), bool
            ):
                episode_no = int(data["episode_no"])
            panels = data.get("panels")
            if not isinstance(panels, list):
                continue
            for panel in panels:
                if not isinstance(panel, dict):
                    continue
                dialogues = panel.get("dialogues")
                if not isinstance(dialogues, list):
                    continue
                for dialogue in dialogues:
                    if not isinstance(dialogue, dict):
                        continue
                    name = _clean_speaker(dialogue.get("speaker"))
                    if not name:
                        continue
                    item = _entry(name)
                    item["appearances"] += 1
                    if episode_no > 0:
                        item["episodes"].add(episode_no)
                    _add_sample_line(
                        item["sample_lines"],
                        dialogue.get("translated_text") or dialogue.get("original_text"),
                    )

    projects_dir = series_root / "projects"
    if projects_dir.is_dir():
        for project_dir in sorted(projects_dir.iterdir(), key=lambda p: p.name):
            script_path = project_dir / "02_script" / "script.json"
            if not project_dir.is_dir() or not script_path.is_file():
                continue
            data = _read_json_file(script_path)
            if not isinstance(data, dict):
                continue
            beats = data.get("beats")
            if not isinstance(beats, list):
                continue
            for beat in beats:
                if not isinstance(beat, dict) or beat.get("track") != "clip_dialogue":
                    continue
                name = _clean_speaker(beat.get("speaker"))
                if not name:
                    continue
                item = _entry(name)
                item["appearances"] += 1
                visual = beat.get("visual")
                keys = visual.get("panel_keys") if isinstance(visual, dict) else None
                if isinstance(keys, list):
                    for key in keys:
                        if not isinstance(key, str):
                            continue
                        match = _PANEL_EPISODE_RE.match(key)
                        if match:
                            item["episodes"].add(int(match.group(1)))
                _add_sample_line(
                    item["sample_lines"],
                    beat.get("narration_text") or beat.get("tts_text"),
                )
    return stats


def _registered_name_set(registry: CharacterRegistry) -> set[str]:
    names: set[str] = set()
    for entry in registry.characters:
        names.add(entry.canonical_name.casefold())
        names.update(alias.casefold() for alias in entry.aliases if alias)
    return names


def _discovery_stats_payload(stats: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        name: {
            "appearances": int(item["appearances"]),
            "episodes": sorted(item["episodes"]),
            "sample_lines": list(item["sample_lines"]),
        }
        for name, item in stats.items()
    }


def _episode_ingest_status(
    series_root: Path, episode_no: int, stages: list[str] | None = None
) -> str:
    """ready = 切图+识图齐全；partial = 只落了一部分；none = 未入库。"""
    episode_dir = series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"
    panels_path = episode_dir / "02_panels" / "panels.json"
    vision_path = episode_dir / "03_vision" / "vision.json"

    panels = _read_json_file(panels_path) if panels_path.is_file() else None
    vision = _read_json_file(vision_path) if vision_path.is_file() else None
    vision_count = 0
    if isinstance(vision, dict):
        raw_panels = vision.get("panels")
        vision_count = len(raw_panels) if isinstance(raw_panels, list) else 0
    valid_panels = 0
    if isinstance(panels, dict):
        try:
            valid_panels = int(panels.get("valid_panel_count") or 0)
        except (TypeError, ValueError):
            valid_panels = 0

    if (
        panels_path.is_file()
        and vision_path.is_file()
        and vision_count > 0
        and (valid_panels <= 0 or vision_count >= valid_panels)
    ):
        return "ready"
    raw_dir = episode_dir / "01_raw"
    has_raw = raw_dir.is_dir() and any(
        child.is_file() and not child.name.startswith(".") for child in raw_dir.iterdir()
    )
    if has_raw or panels_path.is_file():
        return "partial"
    if stages and any(stage in {"s1_raw", "s2_panels", "s3_vision"} for stage in stages):
        return "partial"
    return "none"


def _workspace_listing(request: Request) -> list[dict[str, Any]]:
    root: Path = request.app.state.workspace_root
    items: list[dict[str, Any]] = []
    if not root.is_dir():
        return items
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith("."):
            continue
        try:
            safe_series_id(child.name)
        except ApiError:
            continue
        summary = _summarize_series(child)
        if summary is not None:
            items.append(summary)
    return items


def _bgm_dir(series_root: Path) -> Path:
    """Return the per-series BGM cache directory (series-scoped, no absolute path)."""
    return series_root / "_global_cache" / "bgm"


def _bgm_entry(series_root: Path, series_id: str, path: Path) -> dict[str, Any]:
    """Build one BGM list item with relative paths only (never absolute)."""
    relpath = path.relative_to(series_root).as_posix()
    return {
        "filename": path.name,
        "relpath": relpath,
        "size_bytes": path.stat().st_size,
        "audio_url": f"/api/media/{series_id}/{relpath}",
    }


def _sanitize_bgm_filename(raw: str) -> str:
    """Validate and sanitize an uploaded BGM filename.

    Rejects path separators, ``..`` traversal and unsupported extensions;
    keeps letters, digits, CJK characters, hyphens and underscores.
    """
    name = (raw or "").strip()
    if not name:
        raise ApiError(422, "BGM 文件名不能为空")
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise ApiError(400, "BGM 文件名不合法")
    suffix = Path(name).suffix.lower()
    if suffix not in BGM_SUFFIXES:
        allowed = " / ".join(sorted(BGM_SUFFIXES))
        raise ApiError(400, f"仅支持 {allowed} 格式的 BGM 文件")
    stem = name[: -len(suffix)]
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in stem)
    cleaned = cleaned.strip("_") or "bgm"
    return f"{cleaned[:64]}{suffix}"


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": APP_VERSION}


@router.get("/series")
def list_series(request: Request) -> list[dict[str, Any]]:
    return _workspace_listing(request)


@router.get("/series/{series_id}/characters")
def get_characters(series_id: str, request: Request) -> dict[str, Any]:
    series_root = series_root_of(request, series_id)
    registry = load_character_registry(series_root, series_id=series_id)
    payload = registry.model_dump(mode="json")
    stats = _discover_speaker_stats(series_root)
    registered = _registered_name_set(registry)
    unregistered = [name for name in stats if name.casefold() not in registered]
    payload["series_title"] = _series_title(series_root, series_id)
    payload["unregistered_count"] = len(unregistered)
    return payload


@router.post("/series/{series_id}/characters/discover")
async def discover_characters(
    series_id: str,
    request: Request,
    apply: bool | None = Query(default=None),
) -> dict[str, Any]:
    """Auto-discover speakers from this series' corpus; never overwrite saved voices."""
    series_root = series_root_of(request, series_id)
    body = await _request_json_object(request, required=False)
    if "apply" in body and body["apply"] is not None:
        apply_flag = _parse_bool(body["apply"])
    elif apply is not None:
        apply_flag = bool(apply)
    else:
        apply_flag = True

    registry = load_character_registry(series_root, series_id=series_id)
    stats = _discover_speaker_stats(series_root)
    registered = _registered_name_set(registry)
    ranked = sorted(
        stats.items(),
        key=lambda item: (-int(item[1]["appearances"]), item[0]),
    )

    existing_ids = {entry.character_id for entry in registry.characters}
    used_voice_ids = {entry.voice_id for entry in registry.characters if entry.voice_id}
    used_voice_ids.add(registry.narrator_voice_id or DEFAULT_VOICE)
    candidate_voices = [voice[0] for voice in MINIMAX_VOICES if voice[0] not in used_voice_ids]

    discovered: list[dict[str, Any]] = []
    added_count = 0
    next_serial = 1
    for name, item in ranked:
        already = name.casefold() in registered
        if not already:
            while f"char_{next_serial:02d}" in existing_ids:
                next_serial += 1
            character_id = f"char_{next_serial:02d}"
            next_serial += 1
            voice_id = candidate_voices.pop(0) if candidate_voices else ""
            try:
                registry.characters.append(
                    CharacterVoiceEntry(
                        character_id=character_id,
                        canonical_name=name,
                        gender="unknown",
                        voice_id=voice_id,
                    )
                )
            except ValidationError as exc:  # pragma: no cover - defensive
                raise ApiError(422, "角色发现结果校验失败", extra={"errors": _safe_errors(exc)}) from exc
            registered.add(name.casefold())
            existing_ids.add(character_id)
            if voice_id:
                used_voice_ids.add(voice_id)
            added_count += 1
        discovered.append(
            {
                "canonical_name": name,
                "already_registered": already,
                "appearances": int(item["appearances"]),
                "episodes": sorted(item["episodes"]),
                "sample_lines": list(item["sample_lines"]),
            }
        )

    if apply_flag and added_count > 0:
        save_character_registry(series_root, registry)

    return {
        "series_id": series_id,
        "series_title": _series_title(series_root, series_id),
        "added_count": added_count,
        "total_discovered": len(discovered),
        "registry": registry.model_dump(mode="json"),
        "discovered": discovered,
        "stats": _discovery_stats_payload(stats),
    }


@router.get("/voices")
def get_voices() -> dict[str, Any]:
    """MiniMax 系统音色目录（真实可用 ID，前端按推荐旁白/男声/女声分组）。"""
    voices = [
        {
            "voice_id": voice_id,
            "label": label,
            "gender": gender,
            "recommended_for_narrator": voice_id == DEFAULT_VOICE,
        }
        for voice_id, label, gender in MINIMAX_VOICES
    ]
    return {"default_narrator_voice_id": DEFAULT_VOICE, "voices": voices}


def _voice_preview_payload(
    body: dict[str, Any],
) -> tuple[str, str, float, int, str]:
    voice_id = str(body.get("voice_id") or "").strip()
    if not voice_id:
        raise ApiError(422, "voice_id 不能为空")
    if not _VOICE_ID_RE.fullmatch(voice_id):
        raise ApiError(422, "voice_id 含有非法字符或长度超限")

    raw_text = body.get("text")
    if raw_text is None:
        text = _PREVIEW_DEFAULT_TEXT
    elif isinstance(raw_text, str):
        text = raw_text.strip()
        if not text:
            text = _PREVIEW_DEFAULT_TEXT
    else:
        raise ApiError(422, "text 必须是字符串")
    if len(text) > _PREVIEW_TEXT_LIMIT:
        raise ApiError(422, f"试听文本不能超过 {_PREVIEW_TEXT_LIMIT} 字")

    speed_raw = body.get("speed", 1.0)
    if isinstance(speed_raw, bool) or not isinstance(speed_raw, (int, float)):
        raise ApiError(422, "speed 必须是 0.5–2.0 之间的数值")
    speed = float(speed_raw)
    if not (0.5 <= speed <= 2.0):
        raise ApiError(422, "speed 必须是 0.5–2.0 之间的数值")

    pitch_raw = body.get("pitch", 0)
    if isinstance(pitch_raw, bool) or not isinstance(pitch_raw, int):
        raise ApiError(422, "pitch 必须是 -12–12 之间的整数")
    pitch = int(pitch_raw)
    low, high = MINIMAX_PITCH_RANGE
    if not (low <= pitch <= high):
        raise ApiError(422, f"pitch 必须是 {low}–{high} 之间的整数")

    raw_series = body.get("series_id")
    if raw_series is None or (isinstance(raw_series, str) and not raw_series.strip()):
        series_id = "voice_preview"
    elif isinstance(raw_series, str):
        series_id = safe_series_id(raw_series.strip())
    else:
        raise ApiError(422, "series_id 必须是字符串")
    return voice_id, text, speed, pitch, series_id


def _preview_fingerprint(
    *,
    model: str,
    voice_id: str,
    text: str,
    speed: float,
    pitch: int,
) -> str:
    raw = json.dumps(
        {
            "model": model,
            "voice_id": voice_id,
            "text": text,
            "speed": round(float(speed), 2),
            "pitch": int(pitch),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _app_config(request: Request) -> AppConfig:
    cfg = getattr(request.app.state, "config", None)
    if isinstance(cfg, AppConfig):
        return cfg
    try:
        return load_config()
    except (OSError, ValueError, TypeError):
        return AppConfig()


@router.post("/voices/preview")
async def preview_voice(request: Request) -> dict[str, Any]:
    """MiniMax 音色试听（全局缓存：同参数第二次直接命中，不再调用供应商）。"""
    body = await _request_json_object(request, required=True)
    voice_id, text, speed, pitch, series_id = _voice_preview_payload(body)

    cfg = _app_config(request)
    tts_cfg = cfg.tts
    model = tts_cfg.model or "speech-2.8-hd"
    language = tts_cfg.language or "zh-CN"
    series_root = series_root_of(request, series_id, must_exist=False)
    cache_dir = series_root / TTS_CACHE_RELDIR
    fingerprint = _preview_fingerprint(
        model=model, voice_id=voice_id, text=text, speed=speed, pitch=pitch
    )
    cache_path = cache_dir / f"preview_{fingerprint}.wav"
    meta_path = cache_path.with_suffix(".meta.json")
    audio_relpath = f"{TTS_CACHE_RELDIR}/{cache_path.name}"
    audio_url = f"/api/media/{series_id}/{audio_relpath}"

    if cache_path.is_file() and cache_path.stat().st_size > 0:
        duration_ms = 0
        if meta_path.is_file():
            meta = _read_json_file(meta_path)
            if isinstance(meta, dict):
                try:
                    duration_ms = int(meta.get("duration_ms") or 0)
                except (TypeError, ValueError):
                    duration_ms = 0
        if duration_ms <= 0:
            duration_ms = wav_duration_ms(cache_path.read_bytes(), 32000)
        return {
            "voice_id": voice_id,
            "text": text,
            "speed": speed,
            "pitch": pitch,
            "audio_url": audio_url,
            "duration_ms": duration_ms,
            "cache_hit": True,
        }

    client = getattr(request.app.state, "tts_client", None)
    owned = client is None
    if owned:
        if not (cfg.minimax_api_key or "").strip() and not _env_minimax_key():
            raise ApiError(503, "未配置 MINIMAX_API_KEY，无法试听音色")
        from ...providers.tts_minimax import MiniMaxTTS

        client = MiniMaxTTS(
            api_key=cfg.minimax_api_key or None,
            group_id=cfg.minimax_group_id or None,
            model=model,
        )
    try:
        result = await client.synthesize(
            text,
            voice_id=voice_id,
            emotion="neutral",
            language=language,
            speed=speed,
            pitch=pitch,
        )
    except TTSError as exc:
        message = _scrub(str(exc), request)
        if "MINIMAX_API_KEY" in message:
            raise ApiError(503, "未配置 MINIMAX_API_KEY，无法试听音色") from exc
        raise ApiError(502, "音色试听合成失败：" + message) from exc
    finally:
        if owned and hasattr(client, "aclose"):
            try:
                await client.aclose()
            except Exception:  # pragma: no cover
                pass

    write_bytes_atomic(cache_path, result.audio_bytes)
    duration_ms = int(
        result.duration_ms or wav_duration_ms(result.audio_bytes, result.sample_rate)
    )
    write_json_atomic(
        meta_path,
        {
            "fingerprint": fingerprint,
            "voice_id": voice_id,
            "text": text,
            "model": model,
            "language": language,
            "speed": speed,
            "pitch": pitch,
            "duration_ms": duration_ms,
        },
    )
    return {
        "voice_id": voice_id,
        "text": text,
        "speed": speed,
        "pitch": pitch,
        "audio_url": audio_url,
        "duration_ms": duration_ms,
        "cache_hit": False,
    }


def _env_minimax_key() -> str:
    import os

    return (os.environ.get("MINIMAX_API_KEY") or "").strip()


@router.put("/series/{series_id}/characters")
async def put_characters(series_id: str, request: Request) -> dict[str, Any]:
    series_root = series_root_of(request, series_id)
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(422, "请求体必须是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "角色表必须是 JSON 对象")
    data = dict(payload)
    data.setdefault("series_id", series_id)
    if data.get("series_id") != series_id:
        raise ApiError(422, "角色表 series_id 与请求路径不一致")
    try:
        registry = CharacterRegistry.model_validate(data)
    except ValidationError as exc:
        raise ApiError(422, "角色表校验失败", extra={"errors": _safe_errors(exc)}) from exc
    save_character_registry(series_root, registry)
    return registry.model_dump(mode="json")


def _safe_errors(exc: ValidationError) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for error in exc.errors():
        result.append(
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "参数不合法")),
                "type": str(error.get("type", "value_error")),
            }
        )
    return result


@router.post("/series/{series_id}/projects", status_code=201)
async def create_project(series_id: str, request: Request) -> dict[str, Any]:
    series_root = series_root_of(request, series_id)
    try:
        payload = await request.json()
    except Exception as exc:
        raise ApiError(422, "请求体必须是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ApiError(422, "请求体必须是 JSON 对象")
    mode = str(payload.get("mode") or "deep_commentary")
    if mode == "promo_hook":
        raise ApiError(501, "promo_hook 模式将在 v2 阶段实现，当前仅支持 deep_commentary")
    if mode != "deep_commentary":
        raise ApiError(400, f"不支持的 mode：{mode}")
    project_id = str(payload.get("project_id") or "").strip()
    if not project_id:
        raise ApiError(422, "project_id 不能为空")
    try:
        validate_project_id(project_id)
    except ValueError as exc:
        raise ApiError(422, str(exc)) from exc
    episodes_raw = payload.get("source_episodes")
    if not isinstance(episodes_raw, list) or not episodes_raw:
        raise ApiError(422, "source_episodes 必须是非空整数列表")
    try:
        source_episodes = [int(item) for item in episodes_raw]
    except (TypeError, ValueError) as exc:
        raise ApiError(422, "source_episodes 必须为正整数列表") from exc
    if not all(isinstance(item, int) and not isinstance(item, bool) and item >= 1 for item in source_episodes):
        raise ApiError(422, "source_episodes 必须为正整数列表")
    try:
        config: ProjectConfig = init_project(
            series_root,
            series_id=series_id,
            project_id=project_id,
            source_episodes=source_episodes,
            mode=mode,
            thresholds=payload.get("thresholds"),
        )
    except NotImplementedError as exc:
        raise ApiError(501, str(exc)) from exc
    except ProjectStoreError as exc:
        raise ApiError(400, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(422, str(exc)) from exc
    return config.model_dump(mode="json")


@router.get("/series/{series_id}/bgm")
def list_bgm(series_id: str, request: Request) -> dict[str, Any]:
    """List the series-scoped BGM assets (relative paths only)."""
    series_root = series_root_of(request, series_id)
    bgm_dir = _bgm_dir(series_root)
    items: list[dict[str, Any]] = []
    if bgm_dir.is_dir():
        for child in sorted(bgm_dir.iterdir(), key=lambda p: p.name):
            if not child.is_file():
                continue
            if child.suffix.lower() not in BGM_SUFFIXES:
                continue
            items.append(_bgm_entry(series_root, series_id, child))
    return {"series_id": series_id, "items": items}


@router.post("/series/{series_id}/bgm/upload")
async def upload_bgm(
    series_id: str,
    request: Request,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    """Upload one BGM asset into ``series_root/_global_cache/bgm/``."""
    series_root = series_root_of(request, series_id)
    safe_name = _sanitize_bgm_filename(file.filename or "")
    payload = bytearray()
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        payload.extend(chunk)
        if len(payload) > MAX_BGM_BYTES:
            raise ApiError(413, "BGM 文件超过 50MB 上限")
    if not payload:
        raise ApiError(422, "BGM 文件为空")
    target = _bgm_dir(series_root) / safe_name
    write_bytes_atomic(target, bytes(payload))
    return _bgm_entry(series_root, series_id, target)


@router.get("/media/{series_id}/{relpath:path}")
def get_media(series_id: str, relpath: str, request: Request) -> FileResponse:
    """Serve a series-scoped asset; rejects traversal, absolute and unknown types."""
    try:
        safe_series_id(series_id)
        series_root = series_root_of(request, series_id)
    except ApiError:
        raise
    if "\x00" in relpath or "\\" in relpath:
        raise ApiError(400, "媒体路径不合法")
    try:
        validate_relpath(relpath)
    except ValueError as exc:
        raise ApiError(400, "媒体路径不合法") from exc
    if relpath.startswith("/") or (len(relpath) > 1 and relpath[1] == ":"):
        raise ApiError(400, "媒体路径不合法")
    target = (series_root / relpath).resolve()
    try:
        target.relative_to(series_root)
    except ValueError as exc:
        raise ApiError(403, "媒体路径越界") from exc
    suffix = target.suffix.lower()
    if suffix not in _MEDIA_TYPES:
        raise ApiError(403, "仅允许访问图片 / WAV / MP4 资产")
    if not target.is_file():
        raise ApiError(404, "媒体文件不存在")
    media_type = _MEDIA_TYPES.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=media_type, filename=None)
