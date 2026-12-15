"""M2-T5: CLI orchestration and five-episode end-to-end compliance loop."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from comiclens import cli
from comiclens.providers.llm_base import ChatMessage, LLMResponse
from comiclens.studio.project_store import (
    EDITORIAL_PLAN_RELPATH,
    project_root_for,
)


def _make_series(
    series_root: Path,
    *,
    episodes: int = 5,
    panels_per_episode: int = 20,
) -> None:
    corpus = series_root / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    catalog = {
        "schema_version": "1.0",
        "series_id": "s1",
        "series_title": "雨夜追踪",
        "source_platform": "local",
        "source_url": "",
        "source_language": "ko",
        "episodes": [
            {
                "episode_no": number,
                "title": f"第{number}话",
                "source_url": "",
                "published_date": "",
                "is_locked": False,
                "ingested_stages": ["s1_raw", "s2_panels", "s3_vision"],
            }
            for number in range(1, episodes + 1)
        ],
    }
    (corpus / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    for number in range(1, episodes + 1):
        episode_dir = corpus / "episodes" / f"ep_{number:03d}"
        (episode_dir / "02_panels").mkdir(parents=True, exist_ok=True)
        (episode_dir / "03_vision").mkdir(parents=True, exist_ok=True)
        panels = []
        visions = []
        for index in range(1, panels_per_episode + 1):
            key = f"ep{number:03d}:p_{index:03d}"
            sha = (f"{number:03d}{index:03d}" * 20)[:64]
            panels.append(
                {
                    "panel_key": key,
                    "episode_no": number,
                    "panel_index": index,
                    "image_relpath": f"corpus/episodes/ep_{number:03d}/02_panels/p_{index:03d}.png",
                    "width": 800,
                    "height": 1200,
                    "content_sha256": sha,
                }
            )
            visions.append(
                {
                    "panel_key": key,
                    "content_sha256": sha,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "scene_summary": f"第{number}话第{index}格：雨夜对峙。",
                    "characters_visible": ["林夏"],
                    "dramatic_score": 4 if index % 3 == 0 else 2,
                    "key_focus_bbox": [0.1, 0.1, 0.9, 0.9],
                    "dialogues": [
                        {
                            "speaker": "林夏",
                            "kind": "dialogue",
                            "original_text": f"원문 {number}-{index}",
                            "translated_text": f"第{number}话第{index}格对白。",
                            "emotion": "neutral",
                        }
                    ],
                    "untranslated_warnings": [],
                }
            )
        (episode_dir / "02_panels" / "panels.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": "s1",
                    "episode_no": number,
                    "total_panels": panels_per_episode,
                    "valid_panel_count": panels_per_episode,
                    "panels": panels,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (episode_dir / "03_vision" / "vision.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "series_id": "s1",
                    "episode_no": number,
                    "vision_model": "qwen3.7-plus",
                    "prompt_version": "v1-test",
                    "panels": visions,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )


def _plan_payload() -> dict[str, Any]:
    return {
        "project_id": "p1",
        "core_thesis": "表面是复仇，内核是失控的控制欲。",
        "title_candidates": ["标题一：反转", "标题二：失控", "标题三：真相"],
        "opening_hook": "以三年后的葬礼倒叙开场。",
        "opening_hook_panel_keys": ["ep001:p_001", "ep002:p_002"],
        "highlight_clips": [
            {
                "clip_id": "clip_01",
                "title": "走廊摊牌",
                "start_panel_key": "ep001:p_003",
                "end_panel_key": "ep001:p_004",
                "panel_keys": ["ep001:p_003", "ep001:p_004"],
                "explosion_reason": "第一次公开撕裂",
                "suggested_bgm_mood": "tension",
            },
            {
                "clip_id": "clip_02",
                "title": "雨夜爆发",
                "start_panel_key": "ep002:p_006",
                "end_panel_key": "ep002:p_008",
                "panel_keys": ["ep002:p_006", "ep002:p_007", "ep002:p_008"],
                "explosion_reason": "情绪爆点",
                "suggested_bgm_mood": "action",
            },
        ],
        "analysis_dimensions": [
            {
                "dim_id": "dim_01",
                "heading": "人设反差",
                "thesis": "受害者与加害者的身份在同一格完成翻转。",
                "evidence_panel_keys": ["ep003:p_009", "ep003:p_010"],
            },
            {
                "dim_id": "dim_02",
                "heading": "伏笔回收",
                "thesis": "开篇的信物在三话后换了持有者。",
                "evidence_panel_keys": ["ep004:p_011", "ep004:p_012"],
            },
        ],
    }


def _script_payload() -> dict[str, Any]:
    return {
        "beats": [
            {
                "beat_id": "b001",
                "section_id": "hook",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们不妨从头看起。",
                "tts_text": "表面是复仇，内核却是失控的控制欲，这一场看似完美的布局究竟藏着什么秘密，我们不妨从头看起。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "title_card",
                    "panel_keys": [],
                    "card_headline": "复仇的外壳",
                    "card_subtext": "内核是失控的控制欲",
                },
            },
            {
                "beat_id": "b002",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "林夏",
                "audio_scene": "drama_clip",
                "narration_text": "你根本不知道自己在做什么。",
                "tts_text": "你根本不知道自己在做什么。",
                "emotion": "angry",
                "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep001:p_003"]},
            },
            {
                "beat_id": "b003",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "注意她眼角的泪光与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "tts_text": "注意她眼角的泪光<#0.5#>与攥紧的指节，这是受害者身份第一次出现裂纹，导演把答案藏在了细节里。",
                "emotion": "sad",
                "speed": 1.0,
                "visual": {
                    "kind": "annotation_zoom",
                    "panel_keys": ["ep001:p_004"],
                    "annotation_bbox": None,
                },
            },
            {
                "beat_id": "b004",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "tts_text": "同一条手链从母亲遗物变成交易筹码，物件没变，人心早已翻转，这就是编剧埋下的第一条暗线。",
                "emotion": "surprised",
                "speed": 1.0,
                "visual": {
                    "kind": "split_compare",
                    "panel_keys": ["ep002:p_006", "ep003:p_009"],
                    "compare_labels": ["第一话的信物", "三话后的持有者"],
                },
            },
            {
                "beat_id": "b005",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "顾北",
                "audio_scene": "drama_clip",
                "narration_text": "把它还给我，这不是你该碰的东西。",
                "tts_text": "把它还给我，这不是你该碰的东西。",
                "emotion": "angry",
                "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep002:p_007"]},
            },
            {
                "beat_id": "b006",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "很多人只看到她摔门而去，却没注意到门缝里那半张没烧尽的照片，故事的因果从这一刻开始倒置。",
                "tts_text": "很多人只看到她摔门而去，却没注意到门缝里那半张没烧尽的照片，故事的因果从这一刻开始倒置。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "title_card",
                    "panel_keys": [],
                    "card_headline": "递刀的人",
                    "card_subtext": "真正的加害者从不在明面",
                },
            },
            {
                "beat_id": "b007",
                "section_id": "body",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "放大看背景墙上的时钟停在十点十五分，恰好与第一话母亲出事的时间吻合，这不是巧合。",
                "tts_text": "放大看背景墙上的时钟停在十点十五分，恰好与第一话母亲出事的时间吻合，这不是巧合。",
                "emotion": "surprised",
                "speed": 1.0,
                "visual": {
                    "kind": "annotation_zoom",
                    "panel_keys": ["ep004:p_012"],
                    "annotation_bbox": None,
                },
            },
            {
                "beat_id": "b008",
                "section_id": "body",
                "track": "clip_dialogue",
                "speaker": "顾北",
                "audio_scene": "drama_clip",
                "narration_text": "别回头。",
                "tts_text": "别回头。",
                "emotion": "fearful",
                "speed": 1.0,
                "visual": {"kind": "raw_panel", "panel_keys": ["ep005:p_016"]},
            },
            {
                "beat_id": "b009",
                "section_id": "ending",
                "track": "commentary",
                "speaker": "narrator",
                "audio_scene": "analysis_dry",
                "narration_text": "当受害者学会用同样的规则反击，整个故事就不再是复仇而是轮回，真相真的只是我们看到的这样吗。",
                "tts_text": "当受害者学会用同样的规则反击，整个故事就不再是复仇而是轮回，真相真的只是我们看到的这样吗。",
                "emotion": "neutral",
                "speed": 1.0,
                "visual": {
                    "kind": "title_card",
                    "panel_keys": [],
                    "card_headline": "复仇还是轮回",
                    "card_subtext": "规则之下的反击",
                },
            },
        ]
    }


class FakeBailianClient:
    """Async stand-in that pops queued payloads in call order."""

    def __init__(self, payloads: list[Any]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> LLMResponse:
        self.calls.append({"messages": messages, **kwargs})
        if not self.payloads:
            raise AssertionError("FakeBailianClient 收到超出预期的调用")
        payload = self.payloads.pop(0)
        content = (
            payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        )
        return LLMResponse(content=content, model=str(kwargs.get("model")), finish_reason="stop")


def _iter_json_strings(value: Any):
    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_json_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_json_strings(item)
    elif isinstance(value, str):
        yield value


def _all_project_json_files(series_root: Path) -> list[Path]:
    return sorted((series_root / "projects").rglob("*.json"))


def test_five_episode_e2e_plan_approve_script_audit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "ws"
    series_root = workspace / "demo"
    _make_series(series_root)
    client = FakeBailianClient([_plan_payload(), _script_payload()])
    base = ["--series", "demo", "--workspace", str(workspace)]

    # 1) plan: auto-initializes the project and produces an UNAPPROVED draft.
    code = cli.main(
        ["plan", "--project", "p1", "--episodes", "1-5", *base],
        llm_client=client,
    )
    out = capsys.readouterr().out
    assert code == 0, out
    assert "核心评析论点：表面是复仇，内核是失控的控制欲。" in out
    assert "标题一：反转" in out and "标题二：失控" in out and "标题三：真相" in out
    assert "ep001:p_003 ~ ep001:p_004" in out
    assert "approved=False" in out
    assert "请执行 approve-plan 签核" in out
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "qwen4-max"

    project_dir = project_root_for(series_root, "p1")
    assert (project_dir / "project.json").is_file()
    plan_file = project_dir / EDITORIAL_PLAN_RELPATH
    assert plan_file.is_file()
    plan_raw = json.loads(plan_file.read_text(encoding="utf-8"))
    assert plan_raw["approved"] is False
    assert json.loads((project_dir / "project.json").read_text(encoding="utf-8"))[
        "source_episodes"
    ] == [1, 2, 3, 4, 5]

    # 2) script before approval is blocked with a non-zero exit and a clear hint.
    blocked = cli.main(["script", "--project", "p1", *base], llm_client=client)
    captured = capsys.readouterr()
    assert blocked != 0
    assert "approve-plan" in captured.err
    assert len(client.calls) == 1  # no wasted LLM call
    assert not (project_dir / "02_script" / "script.json").exists()

    # 3) approve-plan signs checkpoint #1 with notes and title index 1.
    approved = cli.main(
        ["approve-plan", "--project", "p1", "--title-index", "1", "--notes", "强调反转铺垫", *base]
    )
    approve_out = capsys.readouterr().out
    assert approved == 0, approve_out
    assert "卡点 #1 签核完成" in approve_out
    assert "标题二：失控" in approve_out
    assert "强调反转铺垫" in approve_out
    assert "approved=True" in approve_out
    plan_raw = json.loads(plan_file.read_text(encoding="utf-8"))
    assert plan_raw["approved"] is True
    assert plan_raw["selected_title"] == "标题二：失控"
    assert plan_raw["human_notes"] == "强调反转铺垫"

    # 4) script: generates artifacts, prints 5-metric dashboard with all PASS.
    code = cli.main(["script", "--project", "p1", *base], llm_client=client)
    out = capsys.readouterr().out
    assert code == 0, out
    assert len(client.calls) == 2
    assert client.calls[1]["model"] == "qwen3.7-plus"
    assert client.calls[1]["fallbacks"] == ["qwen-plus"]
    assert "强调反转铺垫" in client.calls[1]["messages"][0].content
    assert "合规仪表盘" in out
    assert out.count("[PASS]") == 5
    assert "[FAIL]" not in out
    assert "总判定：全部通过" in out
    script_file = project_dir / "02_script" / "script.json"
    report_file = project_dir / "02_script" / "compliance_report.json"
    assert script_file.is_file() and report_file.is_file()
    script_raw = json.loads(script_file.read_text(encoding="utf-8"))
    assert len(script_raw["beats"]) == 9
    assert script_raw["selected_title"] == "标题二：失控"
    assert all("<#" not in beat["narration_text"] for beat in script_raw["beats"])
    b003 = next(beat for beat in script_raw["beats"] if beat["beat_id"] == "b003")
    assert "<#0.5#>" in b003["tts_text"]
    report_raw = json.loads(report_file.read_text(encoding="utf-8"))
    assert report_raw["all_passed"] is True
    assert len(report_raw["metrics"]) == 5

    # 5) audit on the clean script exits 0 and refreshes the report.
    code = cli.main(["audit", "--project", "p1", *base])
    out = capsys.readouterr().out
    assert code == 0, out
    assert out.count("[PASS]") == 5

    # 6) every JSON under projects/ is free of absolute host paths.
    json_files = _all_project_json_files(series_root)
    assert len(json_files) >= 4
    for path in json_files:
        document = json.loads(path.read_text(encoding="utf-8"))
        for value in _iter_json_strings(document):
            assert not value.startswith(("/", "~")), f"{path}: 绝对路径 {value!r}"
            assert str(tmp_path) not in value, f"{path}: 宿主机路径 {value!r}"

    # 7) red-light: inject a spoiler panel key into script.json, audit -> 1.
    script_raw["beats"][-1]["visual"]["panel_keys"] = ["ep005:p_020"]
    # b009 is a title_card; switch it to raw_panel so the panel key is meaningful.
    script_raw["beats"][-1]["visual"]["kind"] = "raw_panel"
    script_raw["beats"][-1]["visual"]["panel_keys"] = ["ep005:p_020"]
    script_file.write_text(json.dumps(script_raw, ensure_ascii=False, indent=2), encoding="utf-8")

    red = cli.main(["audit", "--project", "p1", *base])
    red_out = capsys.readouterr().out
    assert red == 1
    assert "[FAIL]" in red_out
    assert "no_ending_spoiler" in red_out
    assert "红灯阻断" in red_out
    report_raw = json.loads(report_file.read_text(encoding="utf-8"))
    assert report_raw["all_passed"] is False
    assert report_raw["manual_override"] is False

    # 8) audited override reason flips exit code to 0 and is persisted.
    fixed = cli.main(
        ["audit", "--project", "p1", "--override-reason", "人工核实该镜头仅作背景虚化", *base]
    )
    fixed_out = capsys.readouterr().out
    assert fixed == 0, fixed_out
    assert "已人工强制放行" in fixed_out
    assert "人工核实该镜头仅作背景虚化" in fixed_out
    report_raw = json.loads(report_file.read_text(encoding="utf-8"))
    assert report_raw["manual_override"] is True
    assert report_raw["override_reason"] == "人工核实该镜头仅作背景虚化"
    assert report_raw["all_passed"] is False  # override never fakes a green metric
