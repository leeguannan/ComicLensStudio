"""Application configuration loading for ComicLens Studio.

Precedence (lowest to highest): built-in defaults, repository
``config.default.yaml``, an optional override YAML (``CLS_CONFIG`` or an
explicit path), then environment variables.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ModelConfig",
    "VideoConfig",
    "TTSConfig",
    "AppConfig",
    "default_config_path",
    "load_config",
]


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vision_model: str = "qwen3.7-plus"
    planner_model: str = "qwen4-max"
    planner_fallbacks: list[str] = Field(
        default_factory=lambda: ["qwen3.8-max", "qwen3.7-plus", "qwen-plus"]
    )
    script_model: str = "qwen3.7-plus"
    bailian_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"


class VideoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    width: int = 1920
    height: int = 1080
    fps: int = 30
    safe_width: int = 1360
    safe_height: int = 900
    safe_top: int = 36
    draft_width: int = 960
    draft_height: int = 540
    draft_fps: int = 15


class TTSConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Literal["minimax"] = "minimax"
    model: str = "speech-2.8-hd"
    narrator_voice_id: str = "Chinese (Mandarin)_Radio_Host"
    language: str = "zh-CN"


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: str = "./workspace"
    model: ModelConfig = Field(default_factory=ModelConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    dashscope_api_key: str = ""
    minimax_api_key: str = ""
    minimax_group_id: str = ""


_ENV_OVERRIDES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("CLS_WORKSPACE", ("workspace",)),
    ("DASHSCOPE_API_KEY", ("dashscope_api_key",)),
    ("MINIMAX_API_KEY", ("minimax_api_key",)),
    ("MINIMAX_GROUP_ID", ("minimax_group_id",)),
)


def default_config_path() -> Path:
    """Return the repository-root ``config.default.yaml`` path."""
    return Path(__file__).resolve().parents[4] / "config.default.yaml"


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"配置文件不存在：{path}")
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"配置文件顶层必须是 mapping：{path}")
    return loaded


def _deep_merge(base: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(dict(merged[key]), value)
        else:
            merged[key] = value
    return merged


def _set_nested(data: dict[str, Any], keys: tuple[str, ...], value: Any) -> None:
    for key in keys[:-1]:
        data = data.setdefault(key, {})
    data[keys[-1]] = value


def load_config(
    config_path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load configuration with YAML and environment-variable overrides."""
    environ = os.environ if env is None else env
    data: dict[str, Any] = {}
    builtin = default_config_path()
    if builtin.is_file():
        data = _deep_merge(data, _read_yaml(builtin))

    explicit: Path | str | None = config_path
    if explicit is None and environ.get("CLS_CONFIG"):
        explicit = environ["CLS_CONFIG"]
    if explicit is not None:
        data = _deep_merge(data, _read_yaml(Path(explicit).expanduser()))

    for env_name, keys in _ENV_OVERRIDES:
        value = environ.get(env_name)
        if value is not None:
            _set_nested(data, keys, value)
    return AppConfig.model_validate(data)
