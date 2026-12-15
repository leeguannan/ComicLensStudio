"""M1-T5: segmentation and filtering of a synthetic vertical episode."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2
import numpy as np

from comiclens.corpus.s2_segmenter import (
    is_ultra_thin_panel_geometry,
    panels_dir_for,
    segment_episode,
)
from comiclens.core.panel_resolver import PanelResolver
from comiclens.core.schemas import EpisodePanelsManifest

WIDTH = 450


def _valid_panel(height: int = 600, radius: int = 120) -> np.ndarray:
    image = np.full((height, WIDTH, 3), 255, dtype=np.uint8)
    cv2.circle(image, (WIDTH // 2, height // 2), radius, (0, 0, 0), -1)
    return image


def _blank_panel(height: int = 600) -> np.ndarray:
    waste = np.full((height, WIDTH, 3), 255, dtype=np.uint8)
    waste[80:, 150:165] = 210
    return waste


def _thin_strip(height: int = 40) -> np.ndarray:
    strip = np.full((height, WIDTH, 3), 255, dtype=np.uint8)
    strip[:, ::16] = 20
    strip[::8, :] = 30
    return strip


def _white(height: int) -> np.ndarray:
    return np.full((height, WIDTH, 3), 255, dtype=np.uint8)


def _write(path: Path, canvas: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", canvas)
    assert ok
    path.write_bytes(encoded.tobytes())


def test_segment_episode_manifest_and_resolver(tmp_path: Path) -> None:
    raw_dir = tmp_path / "corpus" / "episodes" / "ep_001" / "01_raw"
    _write(raw_dir / "001.png", np.vstack([_valid_panel(), _white(100)]))
    _write(raw_dir / "002.png", _blank_panel())
    _write(raw_dir / "003.png", np.vstack([_white(100), _valid_panel()]))
    _write(raw_dir / "004.png", np.vstack([_white(100), _thin_strip(), _white(100)]))

    panels_dir = panels_dir_for(tmp_path, 1)
    assert panels_dir == tmp_path / "corpus" / "episodes" / "ep_001" / "02_panels"
    panels = segment_episode(
        raw_dir,
        panels_dir,
        series_id="local_demo",
        episode_no=1,
        blacklist_hashes=(),
    )

    manifest_path = panels_dir / "panels.json"
    raw_text = manifest_path.read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_text
    assert "corpus/episodes/ep_001/02_panels/" in raw_text
    manifest = EpisodePanelsManifest.model_validate(json.loads(raw_text))

    assert manifest.total_panels == len(panels) == 4
    valid = [panel for panel in panels if panel.is_valid]
    assert len(valid) == 2
    assert manifest.valid_panel_count == 2
    assert [panel.panel_key for panel in panels] == [
        "ep001:p_001",
        "ep001:p_002",
        "ep001:p_003",
        "ep001:p_004",
    ]

    for index, panel in enumerate(panels, start=1):
        image_path = tmp_path / panel.image_relpath
        assert image_path.is_file()
        assert image_path.name == f"p_{index:03d}.png"
        assert panel.content_sha256 == hashlib.sha256(image_path.read_bytes()).hexdigest()
        assert panel.episode_no == 1
        assert panel.panel_index == index

    assert panels[1].is_blank and not panels[1].is_valid
    assert not any(panel.is_blank for panel in valid)
    assert panels[3].is_ultra_thin and not panels[3].is_valid
    assert not any(panel.is_blacklisted for panel in panels)
    assert panels[3].height <= 150
    assert panels[3].width / panels[3].height >= 7.5

    resolver = PanelResolver(tmp_path)
    resolved = resolver.resolve_image("ep001:p_001")
    assert resolved == raw_dir.parent / "02_panels" / "p_001.png"
    record = resolver.resolve_record("ep001:p_002")
    assert record.is_blank
    listed = resolver.list_valid_panels([1])
    assert [panel.panel_key for panel in listed] == ["ep001:p_001", "ep001:p_003"]
    assert all(panel.image_relpath.startswith("corpus/") for panel in listed)


def test_ultra_thin_geometry_thresholds() -> None:
    assert is_ultra_thin_panel_geometry(750, 100)
    assert not is_ultra_thin_panel_geometry(320, 150)
    assert not is_ultra_thin_panel_geometry(320, 151)
    assert not is_ultra_thin_panel_geometry(600, 100)
    assert not is_ultra_thin_panel_geometry(0, 10)
