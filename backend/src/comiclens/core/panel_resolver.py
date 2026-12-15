"""Resolve global panel keys against a series corpus on disk."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from .schemas import (
    EpisodePanelsManifest,
    EpisodeVisionManifest,
    PanelRecord,
    PanelVisionRecord,
    parse_panel_key,
    make_panel_key,
    validate_relpath,
)

__all__ = [
    "PanelResolver",
    "PanelNotFoundError",
    "PanelPathError",
    "make_panel_key",
    "parse_panel_key",
]


class PanelNotFoundError(LookupError):
    """Raised when a panel key, manifest or image cannot be resolved."""


class PanelPathError(PanelNotFoundError, ValueError):
    """Raised when a manifest path escapes the series root."""


class PanelResolver:
    """Read-only resolver across episodes of one series corpus."""

    def __init__(self, series_root: Path | str) -> None:
        self.series_root = Path(series_root).expanduser().resolve()

    def _episode_dir(self, episode_no: int) -> Path:
        return self.series_root / "corpus" / "episodes" / f"ep_{episode_no:03d}"

    def _panels_manifest_path(self, episode_no: int) -> Path:
        return self._episode_dir(episode_no) / "02_panels" / "panels.json"

    def _vision_manifest_path(self, episode_no: int) -> Path:
        return self._episode_dir(episode_no) / "03_vision" / "vision.json"

    @staticmethod
    def _read_json(path: Path) -> dict:
        if not path.is_file():
            raise PanelNotFoundError(f"找不到清单文件：{path}")
        return json.loads(path.read_text(encoding="utf-8"))

    def _load_panels(self, episode_no: int) -> EpisodePanelsManifest:
        raw = self._read_json(self._panels_manifest_path(episode_no))
        return EpisodePanelsManifest.model_validate(raw)

    def _load_vision(self, episode_no: int) -> EpisodeVisionManifest | None:
        path = self._vision_manifest_path(episode_no)
        if not path.is_file():
            return None
        return EpisodeVisionManifest.model_validate(json.loads(path.read_text(encoding="utf-8")))

    def _safe_resolve(self, relpath: str) -> Path:
        validate_relpath(relpath)
        target = (self.series_root / relpath).resolve()
        try:
            target.relative_to(self.series_root)
        except ValueError as exc:
            raise PanelPathError(f"清单路径越出 series_root：{relpath!r}") from exc
        return target

    def resolve_record(self, panel_key: str) -> PanelRecord:
        episode_no, _ = parse_panel_key(panel_key)
        try:
            manifest = self._load_panels(episode_no)
        except PanelNotFoundError:
            raise
        for panel in manifest.panels:
            if panel.panel_key == panel_key:
                return panel
        raise PanelNotFoundError(f"panels.json 中没有分镜：{panel_key}")

    def resolve_image(self, panel_key: str) -> Path:
        record = self.resolve_record(panel_key)
        target = self._safe_resolve(record.image_relpath)
        if not target.is_file():
            raise PanelNotFoundError(f"找不到分镜图片：{record.image_relpath}")
        return target

    def resolve_vision(self, panel_key: str) -> PanelVisionRecord | None:
        episode_no, _ = parse_panel_key(panel_key)
        try:
            manifest = self._load_vision(episode_no)
        except PanelNotFoundError:
            return None
        if manifest is None:
            return None
        for panel in manifest.panels:
            if panel.panel_key == panel_key:
                return panel
        return None

    def list_valid_panels(self, episode_nos: Sequence[int]) -> list[PanelRecord]:
        valid: list[PanelRecord] = []
        for episode_no in episode_nos:
            path = self._panels_manifest_path(episode_no)
            if not path.is_file():
                continue
            manifest = self._load_panels(episode_no)
            valid.extend(panel for panel in manifest.panels if panel.is_valid)
        return valid
