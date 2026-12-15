"""M1-T7: end-to-end batch ingest (S1 -> S2 -> S3) and CLI tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from comiclens import cli
from comiclens.corpus.pipeline import IngestReport, ingest_episodes
from comiclens.corpus.s0_catalog import import_local_catalog, load_catalog, local_episode_dirs
from comiclens.providers.llm_base import ChatMessage, LLMResponse


def _panel_image(color: tuple[int, int, int] = (0, 0, 0)) -> np.ndarray:
    image = np.full((600, 450, 3), 255, dtype=np.uint8)
    cv2.circle(image, (225, 300), 120, color, -1)
    return image


def _white(width: int = 450, height: int = 100) -> np.ndarray:
    return np.full((height, width, 3), 255, dtype=np.uint8)


def _write_png(path: Path, image: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", image)
    assert ok
    path.write_bytes(encoded.tobytes())


def _make_episode_folder(ep_dir: Path, *, tone: int = 0) -> None:
    """Two valid panels per episode, one per raw page."""
    _write_png(ep_dir / "001.png", np.vstack([_panel_image((tone, tone, tone)), _white()]))
    _write_png(ep_dir / "002.png", np.vstack([_white(), _panel_image((tone + 30, tone + 30, tone + 30))]))


def _make_local_source(root: Path, episodes: int = 5) -> Path:
    for number in range(1, episodes + 1):
        _make_episode_folder(root / f"ep_{number:03d}", tone=number * 25)
    return root


class CountingVisionClient:
    """Mock Bailian client that answers every requested panel key."""

    def __init__(self) -> None:
        self.calls: int = 0
        self.panel_keys: list[str] = []

    async def chat(self, messages: list[ChatMessage], *, model: str, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        parts = messages[0].content
        assert isinstance(parts, list)
        keys: list[str] = []
        for part in parts:
            if part.type == "text" and part.text.startswith("【待抽取面板"):
                keys.append(part.text.split("：", 1)[1].rstrip("】"))
        self.panel_keys.extend(keys)
        panels = []
        for key in keys:
            episode_no, panel_no = key.split(":p_")
            panels.append(
                {
                    "panel_key": key,
                    "scene_summary": f"第{episode_no}话第{panel_no}格：雨夜街道上的对峙。",
                    "characters_visible": ["短发黑衣男子"],
                    "dramatic_score": 4,
                    "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
                    "dialogues": [
                        {
                            "speaker": "短发黑衣男子",
                            "kind": "dialogue",
                            "original_text": "지나갈 수 없어.",
                            "translated_text": "你不能过去。",
                            "emotion": "tense",
                            "bbox_norm": None,
                        }
                    ],
                    "non_story_type": "none",
                    "is_transition_blank": False,
                }
            )
        return LLMResponse(
            content=json.dumps({"panels": panels}, ensure_ascii=False),
            model=model,
        )


def _iter_json_strings(value: Any):
    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_json_strings(item)
    elif isinstance(value, str):
        yield value


def _assert_no_absolute_paths(workspace: Path, forbidden_prefix: str) -> int:
    count = 0
    for path in sorted(workspace.rglob("*.json")):
        document = json.loads(path.read_text("utf-8"))
        for value in _iter_json_strings(document):
            assert not value.startswith(("/", "~")), f"{path}: 绝对路径 {value!r}"
            assert forbidden_prefix not in value, f"{path}: 出现宿主机绝对路径 {value!r}"
        count += 1
    return count


def test_five_episode_e2e_ingest_resolve_and_zero_call_rerun(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = _make_local_source(tmp_path / "source", episodes=5)
    workspace = tmp_path / "ws"
    client = CountingVisionClient()

    code = cli.main(
        [
            "ingest",
            "--series",
            "demo",
            "--source",
            str(source),
            "--episodes",
            "1-5",
            "--title",
            "雨夜追踪",
            "--workspace",
            str(workspace),
        ],
        llm_client=client,
    )
    out = capsys.readouterr().out
    assert code == 0, out
    assert "成功 5 话" in out
    assert "总格数 10，有效格数 10" in out
    assert client.calls == 5  # one batch call per episode (2 panels each)
    assert client.calls > 0

    series_root = workspace / "demo"
    for number in range(1, 6):
        episode_dir = series_root / "corpus" / "episodes" / f"ep_{number:03d}"
        assert list((episode_dir / "01_raw").glob("*.png"))
        assert (episode_dir / "02_panels" / "panels.json").is_file()
        assert (episode_dir / "03_vision" / "vision.json").is_file()
    assert (series_root / "corpus" / "catalog.json").is_file()
    assert (series_root / "corpus" / "characters.json").is_file()

    catalog = load_catalog(series_root)
    assert catalog.series_id == "demo"
    assert [item.episode_no for item in catalog.episodes] == [1, 2, 3, 4, 5]
    assert all(
        item.ingested_stages == ["s1_raw", "s2_panels", "s3_vision"] for item in catalog.episodes
    )

    json_count = _assert_no_absolute_paths(workspace, str(tmp_path))
    assert json_count >= 12  # catalog + characters + 5 x (panels + vision)

    # resolve --json resolves the logical key to the right image and vision record
    resolve_code = cli.main(
        [
            "resolve",
            "--series",
            "demo",
            "--panel",
            "ep003:p_002",
            "--workspace",
            str(workspace),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert resolve_code == 0
    assert payload["panel_key"] == "ep003:p_002"
    assert payload["image_relpath"] == "corpus/episodes/ep_003/02_panels/p_002.png"
    assert Path(payload["image_path"]).is_file()
    assert payload["vision"] is not None
    assert payload["vision"]["panel_key"] == "ep003:p_002"
    assert "雨夜街道上的对峙" in payload["vision"]["scene_summary"]
    assert payload["vision"]["dialogues"][0]["translated_text"] == "你不能过去。"

    # human-readable resolve output
    text_code = cli.main(
        ["resolve", "--series", "demo", "--panel", "ep003:p_002", "--workspace", str(workspace)]
    )
    text_out = capsys.readouterr().out
    assert text_code == 0
    assert "panel_key: ep003:p_002" in text_out
    assert "scene_summary:" in text_out

    # second ingest: cache hits must cause strictly 0 new VLM calls
    second_client = CountingVisionClient()
    second_code = cli.main(
        [
            "ingest",
            "--series",
            "demo",
            "--source",
            str(source),
            "--episodes",
            "1-5",
            "--title",
            "雨夜追踪",
            "--workspace",
            str(workspace),
        ],
        llm_client=second_client,
    )
    second_out = capsys.readouterr().out
    assert second_code == 0, second_out
    assert second_client.calls == 0
    assert "VLM 调用 0" in second_out
    assert "VLM 缓存命中 10" in second_out


def test_placeholder_commands_are_cleared(capsys: pytest.CaptureFixture[str]) -> None:
    """M4-T3 之后所有 CLI 子命令正式可用，不再存在占位命令。"""
    assert cli.PLACEHOLDER_COMMANDS == ()
    for name in ["ingest", "resolve", "plan", "approve-plan", "script", "audit", "render", "serve"]:
        assert name in cli.build_parser()._subparsers._group_actions[0].choices  # type: ignore[attr-defined]


def test_placeholder_commands_parsed_by_build_parser() -> None:
    parser = cli.build_parser()
    for name in ["ingest", "resolve", "plan", "script", "render", "serve"]:
        if name == "serve":
            # M4-T3：serve 已正式实现，使用其官方参数解析
            argv = [name, "--port", "8123"]
        elif name == "ingest":
            argv = [name, "--series", "s", "--source", "/tmp/x"]
        elif name in ("plan", "script"):
            argv = [name, "--series", "s", "--project", "p1"]
        elif name == "render":
            argv = [name, "--series", "s", "--project", "p1", "--draft"]
        else:
            argv = [name, "--series", "s", "--panel", "ep001:p_001"]
        assert parser.parse_args(argv).command == name


def test_ingest_episodes_report_and_catalog_progress(tmp_path: Path) -> None:
    source = _make_local_source(tmp_path / "source", episodes=3)
    series_root = tmp_path / "ws" / "iso"
    import_local_catalog(source, series_root, "iso", "隔离测试")
    local_sources = local_episode_dirs(source)

    client = CountingVisionClient()
    report = asyncio.run(
        ingest_episodes(series_root, "iso", "1-3", local_sources=local_sources, llm_client=client)
    )
    assert isinstance(report, IngestReport)
    assert report.ok
    assert report.succeeded == [1, 2, 3]
    assert report.failed == []
    assert report.total_panels == 6
    assert report.valid_panels == 6
    assert report.cache_hits == 0
    assert report.cache_misses == 6
    assert report.vlm_calls == 3
    assert report.elapsed_s >= 0.0
    assert "成功 3 话" in report.summary()

    catalog = load_catalog(series_root)
    assert all(item.ingested_stages == ["s1_raw", "s2_panels", "s3_vision"] for item in catalog.episodes)

    # only re-ingest ep 2: catalog keeps ep 1 and ep 3 progress intact
    rerun_client = CountingVisionClient()
    second = asyncio.run(
        ingest_episodes(
            series_root,
            "iso",
            [2],
            local_sources={2: local_sources[2]},
            llm_client=rerun_client,
        )
    )
    assert second.ok and second.vlm_calls == 0
    catalog = load_catalog(series_root)
    assert all(item.ingested_stages == ["s1_raw", "s2_panels", "s3_vision"] for item in catalog.episodes)


def test_one_episode_failure_does_not_destroy_other_outputs(tmp_path: Path) -> None:
    source = _make_local_source(tmp_path / "source", episodes=3)
    series_root = tmp_path / "ws" / "iso"
    import_local_catalog(source, series_root, "iso", "隔离测试")
    local_sources = local_episode_dirs(source)
    del local_sources[3]  # force S1 failure for ep 3

    client = CountingVisionClient()
    report = asyncio.run(
        ingest_episodes(
            series_root,
            "iso",
            "1-3",
            local_sources=local_sources,
            llm_client=client,
            concurrency=1,
        )
    )
    assert not report.ok
    assert report.succeeded == [1, 2]
    assert report.failed == [3]
    assert report.vlm_calls == 2
    for number in (1, 2):
        assert (series_root / "corpus" / "episodes" / f"ep_{number:03d}" / "03_vision" / "vision.json").is_file()
    failed = [result for result in report.results if result.episode_no == 3][0]
    assert not failed.ok and failed.error
    catalog = load_catalog(series_root)
    by_no = {item.episode_no: item for item in catalog.episodes}
    assert by_no[1].ingested_stages == ["s1_raw", "s2_panels", "s3_vision"]
    assert by_no[2].ingested_stages == ["s1_raw", "s2_panels", "s3_vision"]
    assert by_no[3].ingested_stages == []


def test_ingest_rejects_unknown_series_or_episode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = _make_local_source(tmp_path / "source", episodes=2)
    workspace = tmp_path / "ws"
    # unknown episode in an otherwise valid source -> CLI fails with non-zero exit
    code = cli.main(
        [
            "ingest",
            "--series",
            "demo",
            "--source",
            str(source),
            "--episodes",
            "9",
            "--workspace",
            str(workspace),
        ],
        llm_client=CountingVisionClient(),
    )
    assert code != 0
    assert "不存在" in capsys.readouterr().err


def test_resolve_unknown_panel_fails_cleanly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = _make_local_source(tmp_path / "source", episodes=1)
    workspace = tmp_path / "ws"
    assert (
        cli.main(
            [
                "ingest",
                "--series",
                "demo",
                "--source",
                str(source),
                "--episodes",
                "1",
                "--workspace",
                str(workspace),
            ],
            llm_client=CountingVisionClient(),
        )
        == 0
    )
    capsys.readouterr()
    code = cli.main(
        ["resolve", "--series", "demo", "--panel", "ep001:p_099", "--workspace", str(workspace)]
    )
    assert code != 0
    assert "comiclens resolve 失败" in capsys.readouterr().err
