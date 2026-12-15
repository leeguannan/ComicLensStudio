"""M4-T2: Gate #1 (editorial plan sign-off) and Gate #2 (selective HITL script) APIs."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from pydantic import ValidationError

from ...core.config import AppConfig, load_config
from ...core.io_utils import write_bytes_atomic, write_json_atomic
from ...core.panel_resolver import PanelNotFoundError, PanelResolver
from ...core.schemas import (
    CharacterRegistry,
    EditorialPlan,
    ProjectConfig,
    ProjectScript,
    ScriptBeat,
    compute_tts_cache_fingerprint,
    validate_relpath,
)
from ...providers.llm_base import ProviderError
from ...studio.compliance import evaluate_script_compliance
from ...studio.planner import PlanValidationError, approve_editorial_plan, generate_editorial_plan
from ...studio.project_store import (
    ProjectStoreError,
    compute_script_content_hash,
    load_compliance_report,
    load_editorial_plan,
    load_project,
    load_script,
    project_root_for,
    save_compliance_report,
    save_editorial_plan,
    save_script,
)
from ...studio.scriptwriter import (
    PlanNotApprovedError,
    ScriptValidationError,
    extract_focused_review_cards,
    generate_script,
)
from ...studio.tts_engine import (
    TTS_CACHE_RELDIR,
    _meta_payload,
    _read_meta,
    _resolve_tts_config,
    _serialize_word_timings,
    apply_pronunciation_overrides,
    load_character_registry,
    resolve_voice_id,
    resolve_voice_pitch,
    strip_inline_sfx,
)
from ..server import ApiError, _scrub, safe_series_id, series_root_of

router = APIRouter(prefix="/api")

_PREVIEW_OVERRIDE_FIELDS = (
    "tts_text",
    "speaker",
    "emotion",
    "emotion_instruction",
    "sound_effect",
    "speed",
)


# ---------------------------------------------------------------------------
# 公共解析 / 映射工具
# ---------------------------------------------------------------------------


def _app_config(request: Request) -> AppConfig:
    cfg = getattr(request.app.state, "config", None)
    if isinstance(cfg, AppConfig):
        return cfg
    try:
        return load_config()
    except (OSError, ValueError, TypeError):
        return AppConfig()


def _resolve_project(request: Request, series_id: str, project_id: str) -> tuple[Path, ProjectConfig]:
    safe_series_id(series_id)
    safe_series_id(project_id)
    try:
        series_root = series_root_of(request, series_id)
    except ApiError:
        raise
    project_dir = project_root_for(series_root, project_id)
    if not (project_dir / "project.json").is_file():
        raise ApiError(404, f"项目不存在或未初始化：{project_id}")
    try:
        project = load_project(series_root, project_id)
    except FileNotFoundError as exc:
        raise ApiError(404, f"项目不存在或未初始化：{project_id}") from exc
    except (ValueError, TypeError, ProjectStoreError) as exc:
        raise ApiError(500, "项目配置损坏：" + _scrub(str(exc), request)) from exc
    if project.series_id != series_id:
        raise ApiError(400, "项目配置 series_id 与请求路径不一致")
    return series_root, project


async def _body_dict(request: Request, *, required: bool) -> dict[str, Any]:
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


def _validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    return [
        {
            "loc": [str(part) for part in error.get("loc", ())],
            "msg": str(error.get("msg", "参数不合法")),
            "type": str(error.get("type", "value_error")),
        }
        for error in exc.errors()
    ]


def _media_url(series_id: str, relpath: str) -> str:
    validate_relpath(relpath)
    return f"/api/media/{series_id}/{relpath.lstrip('/')}"


def _plan_thumbnail_keys(plan: EditorialPlan) -> list[str]:
    keys: list[str] = []

    def _add_many(values: Iterable[str]) -> None:
        for value in values:
            if value not in keys:
                keys.append(value)

    _add_many(plan.opening_hook_panel_keys)
    for clip in plan.highlight_clips:
        _add_many(clip.panel_keys)
    for dim in plan.analysis_dimensions:
        _add_many(dim.evidence_panel_keys)
    return keys


def _build_thumbnail_map(
    series_root: Path, series_id: str, keys: Iterable[str]
) -> tuple[dict[str, str], list[str]]:
    resolver = PanelResolver(series_root)
    mapping: dict[str, str] = {}
    missing: list[str] = []
    for key in keys:
        try:
            record = resolver.resolve_record(key)
        except (PanelNotFoundError, ValueError):
            missing.append(key)
            continue
        mapping[key] = _media_url(series_id, record.image_relpath)
    return mapping, missing


def _valid_panel_count(series_root: Path, project: ProjectConfig) -> int:
    try:
        return len(PanelResolver(series_root).list_valid_panels(project.source_episodes))
    except Exception:  # pragma: no cover - corrupted corpus is surfaced by project load
        return 0


def _plan_payload(request: Request, series_root: Path, project: ProjectConfig) -> dict[str, Any]:
    safe_series_id(project.series_id)
    try:
        plan = load_editorial_plan(series_root, project.project_id)
    except FileNotFoundError as exc:
        raise ApiError(404, "尚未生成编辑策划（editorial_plan.json 不存在），请先生成策划") from exc
    except (ValueError, TypeError) as exc:
        raise ApiError(500, "编辑策划文件损坏：" + _scrub(str(exc), request)) from exc
    thumbnails, missing = _build_thumbnail_map(
        series_root, project.series_id, _plan_thumbnail_keys(plan)
    )
    return {
        "project": project.model_dump(mode="json"),
        "editorial_plan": plan.model_dump(mode="json"),
        "panel_thumbnails": thumbnails,
        "missing_panel_keys": missing,
        "total_valid_panels": _valid_panel_count(series_root, project),
    }


def _hitl_stats(series_root: Path, project: ProjectConfig, selected_count: int) -> dict[str, Any]:
    total = _valid_panel_count(series_root, project)
    skipped = max(total - selected_count, 0)
    ratio = round(skipped / total, 4) if total > 0 else 0.0
    return {
        "selected_panel_count": selected_count,
        "total_valid_panels": total,
        "skipped_panel_count": skipped,
        "skip_ratio": ratio,
    }


def _focused_cards(series_root: Path, project: ProjectConfig) -> list[dict[str, Any]]:
    cards = extract_focused_review_cards(series_root, project.project_id)
    enriched: list[dict[str, Any]] = []
    for card in cards:
        item = dict(card)
        item["image_url"] = _media_url(project.series_id, str(card.get("image_relpath") or ""))
        enriched.append(item)
    return enriched


def _script_payload(
    request: Request, series_root: Path, project: ProjectConfig, script: ProjectScript
) -> dict[str, Any]:
    report = None
    try:
        report = load_compliance_report(series_root, project.project_id)
    except FileNotFoundError:
        report = None
    except (ValueError, TypeError) as exc:
        raise ApiError(500, "合规报告文件损坏：" + _scrub(str(exc), request)) from exc
    if report is None or report.script_content_hash != script.script_content_hash:
        report = evaluate_script_compliance(series_root, project, script)
        save_compliance_report(series_root, project.project_id, report)
    cards = _focused_cards(series_root, project)
    return {
        "script": script.model_dump(mode="json"),
        "compliance_report": report.model_dump(mode="json"),
        "focused_review_cards": cards,
        "hitl_stats": _hitl_stats(series_root, project, len(cards)),
    }


def _load_script_or_404(request: Request, series_root: Path, project: ProjectConfig) -> ProjectScript:
    try:
        return load_script(series_root, project.project_id)
    except FileNotFoundError as exc:
        raise ApiError(404, "尚未生成双轨脚本（script.json 不存在），请先生成剧本") from exc
    except (ValueError, TypeError) as exc:
        raise ApiError(500, "双轨脚本文件损坏：" + _scrub(str(exc), request)) from exc


async def _with_llm_client(request: Request, call: Any) -> Any:
    """Run an LLM-backed generation coroutine with injectable client lifecycle."""
    client = getattr(request.app.state, "llm_client", None)
    owned = client is None
    if owned:
        from ...providers.llm_bailian import BailianClient

        cfg = _app_config(request)
        client = BailianClient(config=cfg)
        if not getattr(client, "api_key", ""):
            try:
                await client.aclose()
            except Exception:  # pragma: no cover
                pass
            raise ApiError(503, "未配置 DASHSCOPE_API_KEY，无法调用百炼生成接口")
    try:
        return await call(client)
    finally:
        if owned and hasattr(client, "aclose"):
            try:
                await client.aclose()
            except Exception:  # pragma: no cover
                pass


def _map_generation_error(request: Request, exc: Exception) -> ApiError:
    detail = _scrub(str(exc), request) or "生成失败"
    if isinstance(exc, PlanNotApprovedError):
        return ApiError(409, detail)
    if isinstance(exc, FileNotFoundError):
        return ApiError(404, detail)
    if isinstance(exc, (PlanValidationError, ScriptValidationError, ValidationError, ValueError)):
        return ApiError(422, "生成内容未通过校验：" + detail)
    if isinstance(exc, NotImplementedError):
        return ApiError(501, detail)
    if isinstance(exc, ProviderError):
        return ApiError(502, "上游模型调用失败：" + detail)
    return ApiError(500, "生成失败：" + detail)


# ---------------------------------------------------------------------------
# 卡点 #1：选题签核
# ---------------------------------------------------------------------------


@router.get("/projects/{series_id}/{project_id}/plan")
def get_plan(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    return _plan_payload(request, series_root, project)


@router.post("/projects/{series_id}/{project_id}/plan/generate")
async def post_plan_generate(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    body = await _body_dict(request, required=False)

    async def _run(client: Any) -> EditorialPlan:
        return await generate_editorial_plan(
            client,
            series_root=series_root,
            project_id=project.project_id,
            config=None,
            prompt_template=body.get("prompt_template") if isinstance(body.get("prompt_template"), str) else None,
        )

    try:
        await _with_llm_client(request, _run)
    except ApiError:
        raise
    except Exception as exc:
        raise _map_generation_error(request, exc) from exc
    return _plan_payload(request, series_root, project)


@router.put("/projects/{series_id}/{project_id}/plan")
async def put_plan(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    body = await _body_dict(request, required=True)
    raw = body.get("editorial_plan") if isinstance(body.get("editorial_plan"), dict) else body
    if not isinstance(raw, dict):
        raise ApiError(422, "editorial_plan 必须是 JSON 对象")
    data = dict(raw)
    data["project_id"] = project.project_id
    # 签核态只能通过 /plan/approve 显式流转，PUT 不接受客户端伪造。
    data.pop("approved", None)
    data.pop("approved_at", None)
    try:
        plan = EditorialPlan.model_validate(data)
    except ValidationError as exc:
        return _raise_from_pydantic(request, exc, "编辑策划校验失败")

    existing: EditorialPlan | None = None
    try:
        existing = load_editorial_plan(series_root, project.project_id)
    except FileNotFoundError:
        existing = None
    except (ValueError, TypeError):
        existing = None

    valid_keys = {
        item.panel_key
        for item in PanelResolver(series_root).list_valid_panels(project.source_episodes)
    }
    referenced = _plan_thumbnail_keys(plan)
    invalid_keys = [key for key in referenced if key not in valid_keys]
    if invalid_keys:
        raise ApiError(
            422,
            "编辑策划引用了不存在或未入库的 panel_key：" + "、".join(invalid_keys),
        )

    keep_approval = False
    approved_at = ""
    if existing is not None and existing.approved is True:
        old_core = existing.model_dump(mode="json", exclude={"approved", "approved_at"})
        new_core = plan.model_dump(mode="json", exclude={"approved", "approved_at"})
        if old_core == new_core:
            keep_approval = True
            approved_at = existing.approved_at
    final_plan = plan.model_copy(
        update={
            "approved": keep_approval,
            "approved_at": approved_at if keep_approval else "",
        }
    )
    final_plan = EditorialPlan.model_validate(final_plan.model_dump(mode="json"))
    save_editorial_plan(series_root, project.project_id, final_plan)
    return _plan_payload(request, series_root, project)


@router.post("/projects/{series_id}/{project_id}/plan/approve")
async def post_plan_approve(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    body = await _body_dict(request, required=False)
    existing: EditorialPlan | None = None
    try:
        existing = load_editorial_plan(series_root, project.project_id)
    except FileNotFoundError:
        existing = None
    except (ValueError, TypeError) as exc:
        raise ApiError(500, "编辑策划文件损坏：" + _scrub(str(exc), request)) from exc

    selected_title = body.get("selected_title")
    title_index = body.get("title_index")
    human_notes = body.get("human_notes")
    if human_notes is not None and not isinstance(human_notes, str):
        raise ApiError(422, "human_notes 必须是字符串")
    if selected_title is not None and not isinstance(selected_title, str):
        raise ApiError(422, "selected_title 必须是字符串")
    if title_index is not None and (
        isinstance(title_index, bool) or not isinstance(title_index, int)
    ):
        raise ApiError(422, "title_index 必须是整数")

    kwargs: dict[str, Any] = {}
    if selected_title is not None:
        if not selected_title.strip():
            raise ApiError(422, "selected_title 不能为空")
        kwargs["selected_title"] = selected_title
        if human_notes is not None:
            kwargs["human_notes"] = human_notes
    elif title_index is not None:
        kwargs["title_index"] = title_index
        if human_notes is not None:
            kwargs["human_notes"] = human_notes
    else:
        current_title = (existing.selected_title if existing is not None else "").strip()
        if current_title:
            kwargs["selected_title"] = current_title
            if human_notes is not None:
                kwargs["human_notes"] = human_notes
        else:
            kwargs["title_index"] = 0
            if human_notes is not None:
                kwargs["human_notes"] = human_notes
    try:
        approve_editorial_plan(series_root, project.project_id, **kwargs)
    except FileNotFoundError as exc:
        raise ApiError(404, "尚未生成编辑策划（editorial_plan.json 不存在），请先生成策划") from exc
    except IndexError as exc:
        raise ApiError(422, _scrub(str(exc), request)) from exc
    except ValueError as exc:
        raise ApiError(422, _scrub(str(exc), request)) from exc
    return _plan_payload(request, series_root, project)


# ---------------------------------------------------------------------------
# 卡点 #2：精选译文与双轨精校
# ---------------------------------------------------------------------------


@router.get("/projects/{series_id}/{project_id}/script")
def get_script(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    script = _load_script_or_404(request, series_root, project)
    return _script_payload(request, series_root, project, script)


@router.post("/projects/{series_id}/{project_id}/script/generate")
async def post_script_generate(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    body = await _body_dict(request, required=False)

    async def _run(client: Any) -> tuple[ProjectScript, Any]:
        return await generate_script(
            client,
            series_root=series_root,
            project_id=project.project_id,
            config=None,
            prompt_template=body.get("prompt_template") if isinstance(body.get("prompt_template"), str) else None,
        )

    try:
        await _with_llm_client(request, _run)
    except ApiError:
        raise
    except Exception as exc:
        raise _map_generation_error(request, exc) from exc
    script = _load_script_or_404(request, series_root, project)
    return _script_payload(request, series_root, project, script)


@router.put("/projects/{series_id}/{project_id}/script")
async def put_script(series_id: str, project_id: str, request: Request) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    body = await _body_dict(request, required=True)
    raw = body.get("script") if isinstance(body.get("script"), dict) else body
    if not isinstance(raw, dict):
        raise ApiError(422, "script 必须是 JSON 对象")

    # 读取旧剧本仅用于提供更友好的对比提示；即使不存在也允许首次落盘。
    old_hash: str | None = None
    try:
        old_hash = load_script(series_root, project.project_id).script_content_hash
    except Exception:
        old_hash = None

    data = dict(raw)
    data["project_id"] = project.project_id
    data["script_content_hash"] = ""
    beats = data.get("beats")
    if isinstance(beats, list):
        data["beats"] = [dict(beat) if isinstance(beat, dict) else beat for beat in beats]
    try:
        script = ProjectScript.model_validate(data)
    except ValidationError as exc:
        return _raise_from_pydantic(request, exc, "双轨脚本校验失败")
    content_hash = compute_script_content_hash(script)
    script = script.model_copy(update={"script_content_hash": content_hash})
    script = ProjectScript.model_validate(script.model_dump(mode="json"))

    # 保存前校验剧本引用的全部 panel_key 必须存在于已入库语料。
    known = {
        item.panel_key
        for item in PanelResolver(series_root).list_valid_panels(project.source_episodes)
    }
    unknown = sorted(
        {
            key
            for beat in script.beats
            for key in beat.visual.panel_keys
            if key not in known
        }
    )
    if unknown:
        raise ApiError(422, "剧本引用了不存在或未入库的 panel_key：" + "、".join(unknown))

    save_script(series_root, project.project_id, script)
    report = evaluate_script_compliance(series_root, project, script)
    save_compliance_report(series_root, project.project_id, report)
    del old_hash  # 响应始终携带最新评估结果
    return _script_payload(request, series_root, project, script)


@router.post("/projects/{series_id}/{project_id}/beats/{beat_id}/preview-tts")
async def preview_beat_tts(
    series_id: str, project_id: str, beat_id: str, request: Request
) -> dict[str, Any]:
    series_root, project = _resolve_project(request, series_id, project_id)
    script = _load_script_or_404(request, series_root, project)
    body = await _body_dict(request, required=False)

    source_beat: ScriptBeat | None = None
    for beat in script.beats:
        if beat.beat_id == beat_id:
            source_beat = beat
            break
    if source_beat is None:
        raise ApiError(404, f"剧本中不存在 beat：{beat_id}")

    updates: dict[str, Any] = {}
    for field in _PREVIEW_OVERRIDE_FIELDS:
        if field in body and body[field] is not None:
            updates[field] = body[field]
    try:
        trial_beat = ScriptBeat.model_validate(
            source_beat.model_copy(update=updates).model_dump(mode="json")
        )
    except ValidationError as exc:
        return _raise_from_pydantic(request, exc, "试听参数校验失败")

    registry: CharacterRegistry = load_character_registry(
        series_root, series_id=project.series_id
    )
    tts_cfg = _resolve_tts_config(_app_config(request))
    voice_id = resolve_voice_id(trial_beat, registry)
    pitch = resolve_voice_pitch(trial_beat, registry)
    spoken = apply_pronunciation_overrides(
        trial_beat.tts_text, registry.pronunciation_overrides
    )
    synth_text = strip_inline_sfx(spoken)
    if not synth_text.strip():
        raise ApiError(422, "试听文本清洗后为空，请检查 tts_text")

    from ...providers.tts_minimax import wav_duration_ms

    fingerprint = compute_tts_cache_fingerprint(
        model=tts_cfg.model,
        voice_id=voice_id,
        tts_text=synth_text,
        emotion=trial_beat.emotion,
        emotion_instruction=trial_beat.emotion_instruction,
        sound_effect=trial_beat.sound_effect,
        speed=trial_beat.speed,
        pitch=pitch,
        language=tts_cfg.language,
    )
    cache_dir = series_root / TTS_CACHE_RELDIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{fingerprint}.wav"

    cache_hit = False
    duration_ms = 0
    if cache_path.is_file():
        meta = _read_meta(cache_path)
        if meta is not None:
            cache_hit = True
            try:
                duration_ms = int(meta.get("duration_ms") or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            if duration_ms <= 0:
                duration_ms = wav_duration_ms(cache_path.read_bytes(), 32000)

    if not cache_hit:
        client = getattr(request.app.state, "tts_client", None)
        owned = client is None
        if owned:
            from ...providers.tts_minimax import MiniMaxTTS

            client = MiniMaxTTS(model=tts_cfg.model)
        try:
            result = await client.synthesize(
                synth_text,
                voice_id=voice_id,
                emotion=trial_beat.emotion,
                emotion_instruction=trial_beat.emotion_instruction,
                language=tts_cfg.language,
                sound_effect=trial_beat.sound_effect,
                speed=trial_beat.speed,
                pitch=pitch,
                subtitle_enable=True,
            )
        except ProviderError as exc:
            raise ApiError(502, "TTS 试听合成失败：" + _scrub(str(exc), request)) from exc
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
            cache_path.with_suffix(".meta.json"),
            _meta_payload(
                fingerprint=fingerprint,
                beat_id=trial_beat.beat_id,
                voice_id=voice_id,
                model=tts_cfg.model,
                language=tts_cfg.language,
                emotion=trial_beat.emotion,
                emotion_instruction=trial_beat.emotion_instruction,
                sound_effect=trial_beat.sound_effect,
                speed=trial_beat.speed,
                synth_text=synth_text,
                duration_ms=duration_ms,
                word_timings=_serialize_word_timings(result.word_timings),
            ),
        )

    audio_url = _media_url(project.series_id, f"{TTS_CACHE_RELDIR}/{fingerprint}.wav")
    return {
        "beat_id": trial_beat.beat_id,
        "voice_id": voice_id,
        "fingerprint": fingerprint,
        "duration_ms": int(duration_ms),
        "cache_hit": bool(cache_hit),
        "audio_url": audio_url,
    }


def _raise_from_pydantic(request: Request, exc: ValidationError, prefix: str) -> Any:
    errors = [
        {
            "loc": item["loc"],
            "msg": _scrub(item["msg"], request),
            "type": item["type"],
        }
        for item in _validation_errors(exc)
    ]
    raise ApiError(422, prefix, extra={"errors": errors})
