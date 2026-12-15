"""M3-T6: full-chain render E2E via the CLI (visual cards → TTS → timeline → render)."""

from __future__ import annotations

import io
import json
import math
import wave
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from comiclens import cli
from comiclens.core.schemas import ProjectScript, compute_tts_cache_fingerprint
from comiclens.providers.tts_base import TTSResult, WordTiming
from comiclens.studio.project_store import (
    compute_script_content_hash,
    init_project,
    project_root_for,
    save_script,
)


# ---------------------------------------------------------------------------
# 合成测试语料（2 话 × 10 格，含可用 PNG 原画）
# ---------------------------------------------------------------------------


def _sine_wav(duration_ms: int, *, freq: float = 440.0, sample_rate: int = 32000) -> bytes:
    frames = int(sample_rate * duration_ms / 1000)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        for i in range(frames):
            value = int(12000 * math.sin(2 * math.pi * freq * i / sample_rate))
            handle.writeframesraw(value.to_bytes(2, "little", signed=True))
    return buf.getvalue()


def _make_corpus(series_root: Path, *, episodes: int = 2, panels: int = 10) -> None:
    corpus = series_root / "corpus"
    (corpus / "episodes").mkdir(parents=True, exist_ok=True)
    (corpus / "catalog.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "series_id": "demo",
                "series_title": "渲染端到端测试",
                "source_platform": "local",
                "source_url": "",
                "source_language": "zh",
                "episodes": [
                    {"episode_no": n, "title": f"第{n}话", "source_url": "",
                     "published_date": "", "is_locked": False,
                     "ingested_stages": ["s1_raw", "s2_panels", "s3_vision"]}
                    for n in range(1, episodes + 1)
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    for number in range(1, episodes + 1):
        episode_dir = corpus / "episodes" / f"ep_{number:03d}"
        (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)
        (episode_dir / "03_vision").mkdir(parents=True, exist_ok=True)
        panel_payload, vision_payload = [], []
        for index in range(1, panels + 1):
            key = f"ep{number:03d}:p_{index:03d}"
            Image.new(
                "RGB", (400, 600), ((number * 60) % 255, (index * 25) % 255, 90)
            ).save(episode_dir / "02_panels" / f"p_{index:03d}.png")
            sha = (f"{number:03d}{index:03d}" * 20)[:64]
            panel_payload.append(
                {
                    "panel_key": key,
                    "episode_no": number,
                    "panel_index": index,
                    "image_relpath": f"corpus/episodes/ep_{number:03d}/02_panels/p_{index:03d}.png",
                    "width": 400,
                    "height": 600,
                    "content_sha256": sha,
                    "is_blank": False,
                    "is_ultra_thin": False,
                    "is_blacklisted": False,
                }
            )
            vision_payload.append(
                {
                    "panel_key": key,
                    "content_sha256": sha,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "scene_summary": f"第{number}话第{index}格：雨夜对峙。",
                    "characters_visible": ["林夏"],
                    "dramatic_score": 2,
                    "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
                    "dialogues": [],
                    "untranslated_warnings": [],
                }
            )
        (episode_dir / "02_panels" / "panels.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": "demo",
                    "episode_no": number,
                    "total_panels": panels,
                    "valid_panel_count": panels,
                    "panels": panel_payload,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (episode_dir / "03_vision" / "vision.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": "demo",
                    "episode_no": number,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "panels": vision_payload,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


def _green_payload() -> dict[str, Any]:
    """3 拍：title_card + raw_panel + annotation_zoom；旁白占比高、卡片时长占比高。"""
    return {
        "schema_version": "1.0",
        "project_id": "p_e2e",
        "mode": "deep_commentary",
        "selected_title": "雨夜追踪：深度漫评",
        "beats": [
            {
                "beat_id": "b1", "section_id": "s1", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "narrator",
                "narration_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制。",
                "tts_text": "这一格的构图把整个故事的压迫感拉到了极致，镜头语言非常克制。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "title_card", "panel_keys": [],
                           "card_headline": "构图即态度", "card_subtext": "雨夜追踪深度漫评"},
                "estimated_duration_ms": 3000,
            },
            {
                "beat_id": "b2", "section_id": "s1", "track": "clip_dialogue",
                "audio_scene": "drama_clip", "speaker": "林夏",
                "narration_text": "她的这句台词信息量极大。",
                "tts_text": "她的这句台词信息量极大。[sfx:whoosh]",
                "emotion": "sad", "emotion_instruction": "低声说",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_003"],
                           "card_headline": "", "card_subtext": ""},
                "estimated_duration_ms": 2500,
            },
            {
                "beat_id": "b3", "section_id": "s2", "track": "commentary",
                "audio_scene": "analysis_dry", "speaker": "narrator",
                "narration_text": "对比上一话，节奏明显收紧了，这是作者刻意为之。",
                "tts_text": "对比上一话，节奏明显收紧了，这是作者刻意为之。",
                "emotion": "neutral", "emotion_instruction": "",
                "sound_effect": "", "speed": 1.0,
                "visual": {"kind": "annotation_zoom", "panel_keys": ["ep001:p_004"],
                           "card_headline": "红圈批注", "card_subtext": "注意她握刀的手",
                           "annotation_bbox": [0.2, 0.3, 0.8, 0.7]},
                "estimated_duration_ms": 3000,
            },
        ],
    }


def _red_payload() -> dict[str, Any]:
    payload = _green_payload()
    payload["beats"][0]["narration_text"] = "这一格构图很紧张，镜头语言克制而有力。"
    payload["beats"][0]["tts_text"] = "这一格构图很紧张，镜头语言克制而有力。"
    payload["beats"][2]["narration_text"] = "这里直接放原画，不做批注。"
    payload["beats"][2]["tts_text"] = "这里直接放原画，不做批注。"
    payload["beats"][2]["visual"] = {"kind": "raw_panel", "panel_keys": ["ep002:p_002"],
                                     "card_headline": "", "card_subtext": ""}
    return payload


class FakeMiniMaxTTS:
    """Mock MiniMax：写已知 2500ms 的 WAV，并记录调用次数。"""

    def __init__(self, *, duration_ms: int = 2500) -> None:
        self.duration_ms = duration_ms
        self.calls: list[dict[str, Any]] = []

    async def synthesize(
        self, text, *, voice_id, emotion="neutral", emotion_instruction="",
        language="zh-CN", sound_effect="", speed=1.0, pitch=0,
        subtitle_enable=False,
    ) -> TTSResult:
        self.calls.append({"text": text, "voice_id": voice_id, "emotion": emotion,
                           "instruction": emotion_instruction, "language": language})
        return TTSResult(
            audio_bytes=_sine_wav(self.duration_ms),
            sample_rate=32000,
            audio_format="wav",
            duration_ms=self.duration_ms,
            word_timings=(WordTiming(text="这一格", start_ms=0, end_ms=1200),),
            voice_id=voice_id,
            model="speech-2.8-hd",
        )


def _seed_project(
    workspace: Path, *, red: bool = False, override: bool = False
) -> tuple[Path, Path, str]:
    series_root = workspace / "demo"
    _make_corpus(series_root)
    init_project(series_root, series_id="demo", project_id="p_e2e", source_episodes=[1, 2])
    payload = _red_payload() if red else _green_payload()
    script = ProjectScript.model_validate({**payload, "script_content_hash": ""})
    script = script.model_copy(update={"script_content_hash": compute_script_content_hash(script)})
    save_script(series_root, "p_e2e", script)
    if override:
        code = cli.main(
            ["audit", "--series", "demo", "--project", "p_e2e",
             "--override-reason", "人工核实红灯镜头仅作剧情铺垫", "--workspace", str(workspace)]
        )
        assert code == 0
    return workspace, series_root, "p_e2e"


def _iter_json_strings(value: Any):
    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_json_strings(item)
    elif isinstance(value, str):
        yield value


def _assert_no_absolute_paths(series_root: Path, host_root: Path) -> None:
    for path in (series_root / "projects").rglob("*.json"):
        document = json.loads(path.read_text(encoding="utf-8"))
        for value in _iter_json_strings(document):
            assert not value.startswith(("/", "~")), f"{path}: 绝对路径 {value!r}"
            assert str(host_root) not in value, f"{path}: 宿主机绝对路径 {value!r}"


# ---------------------------------------------------------------------------
# 1. 红灯剧本：draft 通过 / final 阻断
# ---------------------------------------------------------------------------


def test_red_script_draft_allowed_final_blocked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, series_root, pid = _seed_project(tmp_path / "ws", red=True)
    base = ["--series", "demo", "--project", pid, "--workspace", str(workspace)]

    # 红灯先显式 audit 一次，确保 report 存在且为红灯
    assert cli.main(["audit", *base]) == 1
    capsys.readouterr()

    draft_code = cli.main(["render", "--draft", *base], tts_client=FakeMiniMaxTTS())
    draft_out = capsys.readouterr().out
    assert draft_code == 0, draft_out
    assert "模式：draft" in draft_out
    assert "05_out/draft.mp4" in draft_out
    assert "TTS 缓存命中率" in draft_out and "渲染段缓存命中率" in draft_out
    assert "合规状态" in draft_out

    project_dir = project_root_for(series_root, pid)
    assert (project_dir / "05_out" / "draft.mp4").is_file()
    assert (project_dir / "04_timeline" / "timeline.json").is_file()

    # 红灯且无人工放行 → final 必须非 0 且明确阻断原因，不得产出 final.mp4
    final_code = cli.main(["render", "--final", *base], tts_client=FakeMiniMaxTTS())
    captured = capsys.readouterr()
    assert final_code != 0
    assert "合规" in captured.err and ("阻断" in captured.err or "红灯" in captured.err)
    assert not (project_dir / "05_out" / "final.mp4").exists()


# ---------------------------------------------------------------------------
# 2. 绿灯剧本：final 全链路产物齐备
# ---------------------------------------------------------------------------


def test_green_script_final_e2e_artifacts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace, series_root, pid = _seed_project(tmp_path / "ws")
    base = ["--series", "demo", "--project", pid, "--workspace", str(workspace)]
    fake = FakeMiniMaxTTS()

    code = cli.main(["render", "--final", *base], tts_client=fake)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "模式：final" in out
    assert "05_out/final.mp4" in out
    assert "TTS 缓存命中率" in out and "渲染段缓存命中率" in out
    assert "绿灯通过" in out
    assert len(fake.calls) == 3  # 3 拍首次全部合成

    project_dir = project_root_for(series_root, pid)
    cards = sorted((project_dir / "03_visuals" / "cards").glob("*.png"))
    assert len(cards) == 2  # title_card + annotation_zoom（raw_panel 不产卡）
    assert any("title_card" in p.name for p in cards)
    assert any("annotation_zoom" in p.name for p in cards)

    tts_wavs = sorted((series_root / "_global_cache" / "tts").glob("*.wav"))
    assert len(tts_wavs) == 3

    timeline_raw = json.loads((project_dir / "04_timeline" / "timeline.json").read_text(encoding="utf-8"))
    assert len(timeline_raw["beats"]) == 3
    assert len(timeline_raw.get("sfx_events", [])) >= 1 or timeline_raw.get("bgm_segments") == []
    assert (project_dir / "05_out" / "final.mp4").is_file()

    report_raw = json.loads((project_dir / "02_script" / "compliance_report.json").read_text(encoding="utf-8"))
    assert report_raw["duration_source"] == "actual_tts"
    assert report_raw["all_passed"] is True

    _assert_no_absolute_paths(series_root, tmp_path)

    # 二次 final：TTS 100% 缓存命中，Mock 调用 0 次
    fake2 = FakeMiniMaxTTS()
    code2 = cli.main(["render", "--final", *base], tts_client=fake2)
    out2 = capsys.readouterr().out
    assert code2 == 0, out2
    assert len(fake2.calls) == 0
    assert "TTS 缓存命中率：100.0%" in out2


def test_red_script_with_manual_override_can_export_final(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, series_root, pid = _seed_project(tmp_path / "ws", red=True, override=True)
    base = ["--series", "demo", "--project", pid, "--workspace", str(workspace)]

    code = cli.main(["render", "--final", *base], tts_client=FakeMiniMaxTTS())
    out = capsys.readouterr().out
    assert code == 0, out
    assert "05_out/final.mp4" in out
    assert "人工放行理由" in out
    assert (project_root_for(series_root, pid) / "05_out" / "final.mp4").is_file()


def test_render_bgm_absolute_arg_is_relativized_on_disk(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, series_root, pid = _seed_project(tmp_path / "ws")
    bgm = tmp_path / "host_bgm.wav"
    bgm.write_bytes(_sine_wav(6000, freq=220.0))
    base = ["--series", "demo", "--project", pid, "--workspace", str(workspace)]

    code = cli.main(
        ["render", "--draft", "--bgm-analysis", str(bgm), "--bgm-drama", str(bgm), *base],
        tts_client=FakeMiniMaxTTS(),
    )
    out = capsys.readouterr().out
    assert code == 0, out
    timeline_raw = json.loads(
        (project_root_for(series_root, pid) / "04_timeline" / "timeline.json").read_text(encoding="utf-8")
    )
    assert len(timeline_raw["bgm_segments"]) == 3
    for segment in timeline_raw["bgm_segments"]:
        assert segment["bgm_relpath"].startswith("_global_cache/bgm/")
        assert not segment["bgm_relpath"].startswith("/")
    assert (series_root / "_global_cache" / "bgm" / "analysis.wav").is_file()
    _assert_no_absolute_paths(series_root, tmp_path)


def test_render_rejects_missing_bgm(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workspace, _, pid = _seed_project(tmp_path / "ws")
    code = cli.main(
        ["render", "--draft", "--bgm-analysis", str(tmp_path / "nope.wav"),
         "--series", "demo", "--project", pid, "--workspace", str(workspace)],
        tts_client=FakeMiniMaxTTS(),
    )
    captured = capsys.readouterr()
    assert code != 0
    assert "找不到 BGM" in captured.err


def test_render_requires_exactly_one_gate(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["render", "--series", "demo", "--project", "p_e2e"])
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# 3. 真实 FFmpeg 端到端冒烟（@pytest.mark.slow）
# ---------------------------------------------------------------------------


def _ffmpeg_available() -> bool:
    import shutil as _shutil

    return bool(_shutil.which("ffmpeg") and _shutil.which("ffprobe"))


def _ffprobe(path: Path) -> dict[str, Any]:
    import subprocess

    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.slow
@pytest.mark.skipif(not _ffmpeg_available(), reason="本机无 ffmpeg/ffprobe")
def test_real_ffmpeg_render_e2e_final_and_draft(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, series_root, pid = _seed_project(tmp_path / "ws")
    bgm_dir = series_root / "_global_cache" / "bgm"
    bgm_dir.mkdir(parents=True, exist_ok=True)
    (bgm_dir / "analysis.wav").write_bytes(_sine_wav(8000, freq=220.0))
    (bgm_dir / "drama.wav").write_bytes(_sine_wav(8000, freq=330.0))
    base = ["--series", "demo", "--project", pid, "--workspace", str(workspace)]
    bgm_args = ["--bgm-analysis", "_global_cache/bgm/analysis.wav",
                "--bgm-drama", "_global_cache/bgm/drama.wav"]

    final_code = cli.main(["render", "--final", *bgm_args, *base], tts_client=FakeMiniMaxTTS())
    final_out = capsys.readouterr().out
    assert final_code == 0, final_out

    project_dir = project_root_for(series_root, pid)
    final_mp4 = project_dir / "05_out" / "final.mp4"
    assert final_mp4.is_file()

    info = _ffprobe(final_mp4)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (video["width"], video["height"]) == (1920, 1080)
    assert video["codec_name"] == "h264"
    assert audio["codec_name"] == "aac"
    assert abs(float(info["format"]["duration"]) - 8.8) < 0.5

    # 草稿同链路（允许复用缓存，但输出 960x540@15fps）
    draft_code = cli.main(["render", "--draft", *bgm_args, *base], tts_client=FakeMiniMaxTTS())
    assert draft_code == 0, capsys.readouterr().out
    draft_mp4 = project_dir / "05_out" / "draft.mp4"
    assert draft_mp4.is_file()
    draft_info = _ffprobe(draft_mp4)
    draft_video = next(s for s in draft_info["streams"] if s["codec_type"] == "video")
    assert (draft_video["width"], draft_video["height"]) == (960, 540)
    assert next(s for s in draft_info["streams"] if s["codec_type"] == "audio")["codec_name"] == "aac"
