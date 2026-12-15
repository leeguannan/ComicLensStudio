"""M1-T1: atomic IO, site-specific HTTP headers and config loading."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from comiclens.core import io_utils
from comiclens.core.config import load_config
from comiclens.core.http_client import headers_for_url


def test_write_json_atomic_writes_utf8_json(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "state.json"
    returned = io_utils.write_json_atomic(target, {"title": "漫画", "ok": True})

    assert returned == target
    assert json.loads(target.read_text(encoding="utf-8")) == {"title": "漫画", "ok": True}
    assert "漫画" in target.read_text(encoding="utf-8")


def test_write_json_atomic_preserves_existing_file_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "state.json"
    io_utils.write_json_atomic(target, {"version": 1})
    original = target.read_text(encoding="utf-8")

    def _boom(_src: object, _dst: object) -> None:
        raise OSError("simulated interrupt before rename")

    monkeypatch.setattr(io_utils.os, "replace", _boom)
    with pytest.raises(OSError):
        io_utils.write_json_atomic(target, {"version": 2})

    assert target.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob(".*.tmp"))


def test_write_text_atomic_returns_target(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    io_utils.write_text_atomic(target, "hello")
    assert target.read_text(encoding="utf-8") == "hello"


@pytest.mark.parametrize(
    ("url", "expected_referer"),
    [
        ("https://www.webtoons.com/en/fantasy/list?title_no=1", "https://www.webtoons.com/"),
        (
            "https://www.webtoons.com/en/fantasy/episode/viewer?title_no=1&episode_no=3",
            "https://www.webtoons.com/",
        ),
        ("https://m.comic.naver.com/webtoon/list?titleId=812381", "https://m.comic.naver.com/"),
        (
            "https://image-comic.pstatic.net/webtoon/812381/1/insta_001.jpg",
            "https://m.comic.naver.com/",
        ),
    ],
)
def test_headers_for_url_derives_site_referer(url: str, expected_referer: str) -> None:
    headers = headers_for_url(url)
    assert headers["Referer"] == expected_referer
    assert headers["User-Agent"]


def test_headers_for_url_is_empty_for_unrelated_host() -> None:
    assert headers_for_url("https://example.com/image.jpg") == {}


def test_load_config_uses_locked_16_9_and_default_models(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLS_WORKSPACE", "CLS_CONFIG", "DASHSCOPE_API_KEY", "MINIMAX_API_KEY", "MINIMAX_GROUP_ID"):
        monkeypatch.delenv(name, raising=False)

    config = load_config(env={})

    assert (config.video.width, config.video.height, config.video.fps) == (1920, 1080, 30)
    assert (config.video.safe_width, config.video.safe_height, config.video.safe_top) == (1360, 900, 36)
    assert (config.video.draft_width, config.video.draft_height, config.video.draft_fps) == (960, 540, 15)
    assert config.model.vision_model == "qwen3.7-plus"
    assert config.model.planner_model == "qwen4-max"
    assert config.model.planner_fallbacks == ["qwen3.8-max", "qwen3.7-plus", "qwen-plus"]
    assert config.model.script_model == "qwen3.7-plus"
    assert config.model.bailian_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert config.tts.provider == "minimax"
    assert config.tts.model == "speech-2.8-hd"
    assert config.tts.language == "zh-CN"


def test_load_config_applies_environment_overrides() -> None:
    config = load_config(
        env={
            "CLS_WORKSPACE": "/tmp/cls-custom",
            "DASHSCOPE_API_KEY": "ds-key",
            "MINIMAX_API_KEY": "mm-key",
            "MINIMAX_GROUP_ID": "group-1",
        }
    )
    assert config.workspace == "/tmp/cls-custom"
    assert config.dashscope_api_key == "ds-key"
    assert config.minimax_api_key == "mm-key"
    assert config.minimax_group_id == "group-1"


def test_load_config_reads_custom_yaml_and_keeps_defaults(tmp_path: Path) -> None:
    custom = tmp_path / "custom.yaml"
    custom.write_text(
        "tts:\n  language: en-US\nmodel:\n  vision_model: qwen-test-vision\n",
        encoding="utf-8",
    )
    config = load_config(env={"CLS_CONFIG": str(custom)})
    assert config.tts.language == "en-US"
    assert config.model.vision_model == "qwen-test-vision"
    assert config.model.planner_model == "qwen4-max"
    assert config.video.width == 1920
