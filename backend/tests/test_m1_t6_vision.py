"""M1-T6: batch VLM vision extraction and per-panel content-hash cache."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from comiclens.corpus.s2_segmenter import segment_episode
from comiclens.corpus.s3_vision import (
    cache_dir_for,
    cache_key_for,
    cache_path_for,
    extract_episode_vision,
    prompt_version,
    slice_tall_panel,
    VisionStats,
)
from comiclens.core.schemas import (
    CharacterRegistry,
    CharacterVoiceEntry,
    EpisodePanelsManifest,
    EpisodeVisionManifest,
)
from comiclens.providers.llm_base import ChatMessage, LLMResponse


def _panel_image(height: int = 600, radius: int = 120, color: tuple[int, int, int] = (0, 0, 0)) -> np.ndarray:
    image = np.full((height, 450, 3), 255, dtype=np.uint8)
    cv2.circle(image, (450 // 2, height // 2), radius, color, -1)
    return image


def _blank_image(width: int = 450) -> np.ndarray:
    waste = np.full((600, width, 3), 255, dtype=np.uint8)
    waste[80:, 150:165] = 210
    return waste


def _write_png(path: Path, image: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", image)
    assert ok
    path.write_bytes(encoded.tobytes())


def _make_episode(series_root: Path) -> Path:
    """Create a synthetic 4-panel episode: 1 blank + 3 valid."""
    raw_dir = series_root / "corpus" / "episodes" / "ep_001" / "01_raw"
    white = np.full((100, 450, 3), 255, dtype=np.uint8)
    _write_png(raw_dir / "001.png", np.vstack([_panel_image(color=(0, 0, 0)), white]))
    _write_png(raw_dir / "002.png", _blank_image())
    _write_png(raw_dir / "003.png", np.vstack([white, _panel_image(color=(40, 40, 40))]))
    _write_png(raw_dir / "004.png", np.vstack([white, _panel_image(color=(90, 90, 90))]))
    return raw_dir


class FakeBailian:
    """Mock BailianClient counting every actual VLM chat call."""

    def __init__(self, *, korean_translation: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.korean_translation = korean_translation

    async def chat(self, messages: list[ChatMessage], *, model: str, **kwargs: Any) -> LLMResponse:
        self.calls.append({"model": model, "kwargs": kwargs, "messages": messages})
        content = messages[0].content
        parts = content if isinstance(content, list) else []
        labels: list[str] = []
        for part in parts:
            if part.type == "text" and part.text.startswith("【待抽取面板"):
                labels.append(part.text.split("：", 1)[1].rstrip("】"))
        if labels:
            panels = [self._payload(key, color_offset=len(self.calls)) for key in labels]
            return LLMResponse(
                content="```json\n" + json.dumps({"panels": panels}, ensure_ascii=False) + "\n```",
                model=model,
            )
        prompt_text = "\n".join(part.text for part in parts if part.type == "text")
        key = (
            prompt_text.split("待抽取面板")[1].split("：")[1].split("】")[0].strip()
            if "待抽取面板" in prompt_text
            else "ep001:p_001"
        )
        return LLMResponse(
            content=json.dumps(
                {"panels": [self._payload(key, color_offset=len(self.calls))]}, ensure_ascii=False
            ),
            model=model,
        )

    def _payload(self, key: str, *, color_offset: int) -> dict[str, Any]:
        translated = (
            "이 사람은 진짜 범인이야?"
            if self.korean_translation
            else f"这格展示人物正在行动（编号{color_offset}）。"
        )
        return {
            "panel_key": key,
            "scene_summary": "雨夜街道上，男子抬起手挡住去路。",
            "characters_visible": ["短发黑衣男子"],
            "dramatic_score": 4,
            "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
            "dialogues": [
                {
                    "speaker": "短发黑衣男子",
                    "kind": "dialogue",
                    "original_text": "지나갈 수 없어.",
                    "translated_text": translated,
                    "emotion": "tense",
                    "bbox_norm": None,
                }
            ],
            "non_story_type": "none",
            "is_transition_blank": False,
        }


def _run(coro):
    return asyncio.run(coro)


def test_first_run_sends_only_valid_panels_and_writes_valid_manifest(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    raw_dir = _make_episode(series_root)
    records = segment_episode(
        raw_dir,
        series_root / "corpus" / "episodes" / "ep_001" / "02_panels",
        series_id="s1",
        episode_no=1,
    )
    assert len(records) == 4
    assert sum(1 for r in records if r.is_valid) == 3
    assert any(r.is_blank for r in records)

    client = FakeBailian()
    manifest = _run(
        extract_episode_vision(
            client,
            series_root=series_root,
            series_id="s1",
            episode_no=1,
            series_title="雨夜追踪",
        )
    )

    assert isinstance(manifest, EpisodeVisionManifest)
    assert len(manifest.panels) == 3
    assert all(record.panel_key != "ep001:p_002" for record in manifest.panels)
    assert {record.panel_key for record in manifest.panels} == {
        "ep001:p_001",
        "ep001:p_003",
        "ep001:p_004",
    }
    assert all(record.dramatic_score == 4 for record in manifest.panels)
    assert all(record.dialogues[0].original_text for record in manifest.panels)
    assert all(record.dialogues[0].translated_text for record in manifest.panels)

    # three valid panels fit one batch call (default batch size 4)
    assert len(client.calls) == 1
    vision_path = series_root / "corpus" / "episodes" / "ep_001" / "03_vision" / "vision.json"
    reloaded = EpisodeVisionManifest.model_validate(json.loads(vision_path.read_text("utf-8")))
    assert len(reloaded.panels) == 3
    assert "s1" == reloaded.series_id
    cache_files = list(cache_dir_for(series_root).glob("*.json"))
    assert len(cache_files) == 3
    assert str(tmp_path) not in vision_path.read_text("utf-8")


def test_second_run_and_deleted_manifest_hit_cache_with_zero_vlm_calls(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    raw_dir = _make_episode(series_root)
    panels_dir = series_root / "corpus" / "episodes" / "ep_001" / "02_panels"
    segment_episode(raw_dir, panels_dir, series_id="s1", episode_no=1)

    first_client = FakeBailian()
    _run(extract_episode_vision(first_client, series_root=series_root, series_id="s1", episode_no=1))
    assert len(first_client.calls) == 1

    second_client = FakeBailian()
    second = _run(
        extract_episode_vision(second_client, series_root=series_root, series_id="s1", episode_no=1)
    )
    assert len(second_client.calls) == 0
    assert len(second.panels) == 3

    vision_path = series_root / "corpus" / "episodes" / "ep_001" / "03_vision" / "vision.json"
    vision_path.unlink()
    third_client = FakeBailian()
    third = _run(
        extract_episode_vision(third_client, series_root=series_root, series_id="s1", episode_no=1)
    )
    assert len(third_client.calls) == 0
    assert vision_path.is_file()
    assert {record.panel_key for record in third.panels} == {
        "ep001:p_001",
        "ep001:p_003",
        "ep001:p_004",
    }


def test_changed_panel_content_reextracts_only_that_panel(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    raw_dir = _make_episode(series_root)
    panels_dir = series_root / "corpus" / "episodes" / "ep_001" / "02_panels"
    records = segment_episode(raw_dir, panels_dir, series_id="s1", episode_no=1)
    first_client = FakeBailian()
    _run(extract_episode_vision(first_client, series_root=series_root, series_id="s1", episode_no=1))

    target = [r for r in records if r.is_valid][1]
    raw_page = raw_dir / f"{target.panel_index:03d}.png"
    raw_image = cv2.imread(str(raw_page))
    assert raw_image is not None
    cv2.circle(raw_image, (220, 180), 40, (220, 20, 20), -1)
    ok, encoded = cv2.imencode(".png", raw_image)
    assert ok
    raw_page.write_bytes(encoded.tobytes())

    refreshed = segment_episode(raw_dir, panels_dir, series_id="s1", episode_no=1)
    changed = [r for r in refreshed if r.panel_key == target.panel_key][0]
    assert changed.content_sha256 != target.content_sha256

    second_client = FakeBailian()
    manifest = _run(
        extract_episode_vision(second_client, series_root=series_root, series_id="s1", episode_no=1)
    )
    assert len(second_client.calls) == 1  # only the one changed invalid-cache miss
    assert len(manifest.panels) == 3


def test_korean_translation_residue_records_warnings_and_cache_key_shape(tmp_path: Path) -> None:
    series_root = tmp_path / "series"
    raw_dir = _make_episode(series_root)
    panels_dir = series_root / "corpus" / "episodes" / "ep_001" / "02_panels"
    segment_episode(raw_dir, panels_dir, series_id="s1", episode_no=1)
    client = FakeBailian(korean_translation=True)
    manifest = _run(
        extract_episode_vision(client, series_root=series_root, series_id="s1", episode_no=1, batch_size=1)
    )
    assert len(manifest.panels) == 3
    assert all(record.dialogues[0].original_text for record in manifest.panels)
    assert all(
        any("translated_text" in warning for warning in record.untranslated_warnings)
        for record in manifest.panels
    )
    assert all(
        not any(warning.endswith(".original_text") for warning in record.untranslated_warnings)
        for record in manifest.panels
    )

    version = prompt_version()
    panels = EpisodePanelsManifest.model_validate(json.loads((panels_dir / "panels.json").read_text("utf-8")))
    panel = [item for item in panels.panels if item.is_valid][0]
    expected = hashlib.sha256(
        f"{panel.content_sha256}|qwen3.7-plus|{version}".encode("utf-8")
    ).hexdigest()[:32]
    assert cache_key_for(panel.content_sha256, vision_model="qwen3.7-plus", prompt_version_value=version) == expected
    path = cache_path_for(series_root, panel.content_sha256, vision_model="qwen3.7-plus", prompt_version_value=version)
    assert path.name == f"{expected}.json"
    assert len(expected) == 32


def test_tall_panel_slices_and_character_registry_injection(tmp_path: Path) -> None:
    tall = np.full((3600, 800, 3), 255, dtype=np.uint8)
    cv2.rectangle(tall, (70, 100), (700, 3400), (0, 0, 0), 14)
    path = tmp_path / "tall.png"
    _write_png(path, tall)
    tiles = slice_tall_panel(path)
    assert len(tiles) >= 2
    assert all(tile.image.width <= 1024 for tile in tiles)
    assert all(tile.image.height <= 1600 for tile in tiles)
    assert tiles[0].top == 0 and tiles[-1].bottom == tall.shape[0]
    assert all(ta.bottom > tb.top for ta, tb in zip(tiles, tiles[1:]))
    assert slice_tall_panel(tmp_path / "missing.png") == []

    series_root = tmp_path / "series"
    raw_dir = _make_episode(series_root)
    panels_dir = series_root / "corpus" / "episodes" / "ep_001" / "02_panels"
    segment_episode(raw_dir, panels_dir, series_id="s1", episode_no=1)
    registry = CharacterRegistry(
        series_id="s1",
        characters=[
            CharacterVoiceEntry(
                character_id="c1",
                canonical_name="林夏",
                gender="female",
                visual_notes="黑色短发，穿红风衣",
                voice_id="v1",
            )
        ],
    )
    client = FakeBailian()
    _run(
        extract_episode_vision(
            client, series_root=series_root, series_id="s1", episode_no=1, characters=registry
        )
    )
    from comiclens.corpus.s3_vision import _characters_block

    block = _characters_block(registry)
    assert "林夏" in block and "黑色短发" in block
    first_prompt = client.calls[0]["messages"][0].content[0].text
    assert "林夏" in first_prompt and "黑色短发" in first_prompt
    assert str(tmp_path) not in first_prompt


def test_cache_is_content_hash_and_prompt_version_scoped(tmp_path: Path) -> None:
    root = tmp_path / "series"
    root.mkdir(parents=True)
    sha_a = "a" * 64
    sha_b = "b" * 64
    path_a = cache_path_for(root, sha_a, vision_model="qwen3.7-plus", prompt_version_value="v1")
    path_b = cache_path_for(root, sha_b, vision_model="qwen3.7-plus", prompt_version_value="v1")
    path_model = cache_path_for(root, sha_a, vision_model="qwen4-max", prompt_version_value="v1")
    path_version = cache_path_for(root, sha_a, vision_model="qwen3.7-plus", prompt_version_value="v2")
    assert len({path_a, path_b, path_model, path_version}) == 4
    assert path_a.parent == root / "_global_cache" / "vision"


def _write_batch_episode_with_tall_panel(series_root: Path) -> None:
    """Write one episode: two normal panels + one 800x3600 tall panel."""
    episode_dir = series_root / "corpus" / "episodes" / "ep_001"
    panels_dir = episode_dir / "02_panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    normal_a = _panel_image(height=600, radius=100, color=(10, 10, 10))
    normal_b = _panel_image(height=600, radius=90, color=(60, 60, 60))
    tall = np.full((3600, 800, 3), 255, dtype=np.uint8)
    cv2.rectangle(tall, (70, 100), (700, 3400), (0, 0, 0), 14)
    _write_png(panels_dir / "p_001.png", normal_a)
    _write_png(panels_dir / "p_002.png", tall)
    _write_png(panels_dir / "p_003.png", normal_b)
    panels = [
        {
            "panel_key": "ep001:p_001",
            "episode_no": 1,
            "panel_index": 1,
            "image_relpath": "corpus/episodes/ep_001/02_panels/p_001.png",
            "width": 450,
            "height": 600,
            "content_sha256": "1" * 64,
        },
        {
            "panel_key": "ep001:p_002",
            "episode_no": 1,
            "panel_index": 2,
            "image_relpath": "corpus/episodes/ep_001/02_panels/p_002.png",
            "width": 800,
            "height": 3600,
            "content_sha256": "2" * 64,
        },
        {
            "panel_key": "ep001:p_003",
            "episode_no": 1,
            "panel_index": 3,
            "image_relpath": "corpus/episodes/ep_001/02_panels/p_003.png",
            "width": 450,
            "height": 600,
            "content_sha256": "3" * 64,
        },
    ]
    manifest = {
        "schema_version": "1.0",
        "series_id": "s1",
        "episode_no": 1,
        "total_panels": 3,
        "valid_panel_count": 3,
        "panels": panels,
    }
    (panels_dir / "panels.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


class DroppingBatchFake(FakeBailian):
    """Fake VLM whose multi-panel response intentionally omits one panel key."""

    def __init__(self, *, drop_key: str) -> None:
        super().__init__()
        self.drop_key = drop_key
        self.requested_keys: list[list[str]] = []

    async def chat(self, messages: list[ChatMessage], *, model: str, **kwargs: Any) -> LLMResponse:
        parts = messages[0].content if isinstance(messages[0].content, list) else []
        labels: list[str] = []
        for part in parts:
            if part.type == "text" and part.text.startswith("【待抽取面板"):
                labels.append(part.text.split("：", 1)[1].rstrip("】"))
        self.requested_keys.append(labels)
        if len(labels) > 1 and self.drop_key in labels:
            self.calls.append({"model": model, "kwargs": kwargs, "messages": messages})
            kept = [key for key in labels if key != self.drop_key]
            panels = [self._payload(key, color_offset=len(self.calls)) for key in kept]
            return LLMResponse(
                content=json.dumps({"panels": panels}, ensure_ascii=False),
                model=model,
            )
        return await super().chat(messages, model=model, **kwargs)


def test_batch_mode_slices_tall_panel_passes_characters_and_counts_all_calls(
    tmp_path: Path,
) -> None:
    series_root = tmp_path / "series"
    _write_batch_episode_with_tall_panel(series_root)
    registry = CharacterRegistry(
        series_id="s1",
        characters=[
            CharacterVoiceEntry(
                character_id="c1",
                canonical_name="林夏",
                gender="female",
                visual_notes="黑色短发，穿红风衣",
                voice_id="v1",
            )
        ],
    )
    client = DroppingBatchFake(drop_key="ep001:p_003")
    stats = VisionStats()
    manifest = _run(
        extract_episode_vision(
            client,
            series_root=series_root,
            series_id="s1",
            episode_no=1,
            characters=registry,
            batch_size=4,
            stats_out=stats,
        )
    )

    tall_tiles = slice_tall_panel(
        series_root / "corpus" / "episodes" / "ep_001" / "02_panels" / "p_002.png"
    )
    assert len(tall_tiles) >= 2

    # Tall panel went through per-tile calls, never a packed multi-panel request.
    tall_requests = [keys for keys in client.requested_keys if "ep001:p_002" in keys]
    assert len(tall_requests) == len(tall_tiles)
    assert all(len(keys) == 1 for keys in tall_requests)

    # Characters hints reached tall-panel slice prompts and the fallback call.
    fallback_requests = [keys for keys in client.requested_keys if keys == ["ep001:p_003"]]
    assert len(fallback_requests) == 1
    for call in client.calls:
        prompt = call["messages"][0].content[0].text
        assert "林夏" in prompt and "黑色短发" in prompt

    # The dropped panel fell back to a single-panel call; every call is counted.
    assert stats.vlm_calls == len(client.calls)
    assert stats.vlm_calls == len(tall_tiles) + 1 + 1
    assert {record.panel_key for record in manifest.panels} == {
        "ep001:p_001",
        "ep001:p_002",
        "ep001:p_003",
    }
    assert str(tmp_path) not in manifest.model_dump_json()
