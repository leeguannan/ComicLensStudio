"""Five hard compliance gates for Mode A (deep_commentary) scripts.

All metrics are deterministic. ``ComplianceGuard`` computes a locked
``ComplianceReport``; ``assert_export_allowed`` is the single blocking entry
used by the CLI and the future renderer. Manual overrides are persisted in the
report with an auditable reason.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.normalize import count_clean_chars
from ..core.panel_resolver import PanelResolver
from ..core.schemas import (
    ComplianceMetricResult,
    ComplianceReport,
    ProjectConfig,
    ProjectScript,
)
from .project_store import (
    compute_script_content_hash,
    compute_tail_spoiler_keys,
    load_project,
    utc_now_iso,
)

__all__ = [
    "ComplianceBlockedError",
    "StaleComplianceReportError",
    "ComplianceGuard",
    "evaluate_script_compliance",
    "assert_export_allowed",
    "apply_manual_override",
    "format_compliance_dashboard",
]

QUOTE_KINDS = frozenset({"raw_panel", "annotation_zoom", "split_compare"})
CARD_KINDS = frozenset({"title_card", "annotation_zoom", "split_compare"})


class ComplianceBlockedError(RuntimeError):
    """Raised when export is blocked by failed compliance metrics."""

    def __init__(self, failed_metrics: Sequence[ComplianceMetricResult]) -> None:
        self.failed_metrics = list(failed_metrics)
        labels = "、".join(
            f"{metric.metric_id}:{metric.label}" for metric in self.failed_metrics
        ) or "（未知）"
        super().__init__(f"合规门禁阻断导出，未通过指标：{labels}")


class StaleComplianceReportError(RuntimeError):
    """Raised when the compliance report does not match the current script hash."""

    def __init__(self, report_hash: str, current_hash: str) -> None:
        self.report_hash = report_hash
        self.current_hash = current_hash
        super().__init__(
            f"合规报告已过期：报告 hash={report_hash[:12] or '空'} 与当前剧本 hash="
            f"{current_hash[:12]} 不一致，请先重新执行 audit"
        )


def _ratio(numerator: float, denominator: float) -> float:
    if denominator <= 0:
        return 0.0
    return numerator / denominator


def _quoted_panel_keys(script: ProjectScript) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    for beat in script.beats:
        if beat.visual.kind in QUOTE_KINDS:
            for key in beat.visual.panel_keys:
                if key not in seen:
                    seen.add(key)
                    keys.append(key)
    return keys


def _max_consecutive_raw_panels(script: ProjectScript) -> int:
    """Longest run of distinct raw_panel keys, reset by any visual reconstruction."""
    current_run = 0
    max_run = 0
    last_raw_pk: str | None = None
    for beat in script.beats:
        kind = beat.visual.kind
        if kind == "raw_panel":
            pk = beat.visual.panel_keys[0] if beat.visual.panel_keys else ""
            if pk != last_raw_pk:
                current_run += 1
            last_raw_pk = pk
            if current_run > max_run:
                max_run = current_run
        elif kind in CARD_KINDS:
            current_run = 0
            last_raw_pk = None
    return max_run


class ComplianceGuard:
    """Deterministic evaluator for the five locked compliance metrics."""

    def __init__(
        self,
        series_root: str | Path,
        project: ProjectConfig | str,
        *,
        resolver: PanelResolver | None = None,
    ) -> None:
        self.series_root = Path(series_root).expanduser().resolve()
        if isinstance(project, str):
            self.project = load_project(self.series_root, project)
        else:
            self.project = project
        self.resolver = resolver or PanelResolver(self.series_root)

    @classmethod
    def from_project(cls, series_root: str | Path, project_id: str) -> ComplianceGuard:
        return cls(series_root, project_id)

    def evaluate(
        self,
        script: ProjectScript,
        *,
        actual_durations_ms: Mapping[str, int] | None = None,
    ) -> ComplianceReport:
        """Compute the five metrics and return a fresh ComplianceReport."""
        thresholds = self.project.thresholds
        beats = list(script.beats)

        # 1. commentary char ratio
        total_chars = sum(count_clean_chars(beat.narration_text) for beat in beats)
        commentary_chars = sum(
            count_clean_chars(beat.narration_text)
            for beat in beats
            if beat.track == "commentary"
        )
        commentary_ratio = _ratio(commentary_chars, total_chars)
        commentary_passed = total_chars > 0 and commentary_ratio >= thresholds.min_commentary_char_ratio

        # 2. unique panel quote ratio
        quoted_keys = _quoted_panel_keys(script)
        valid_panels = self.resolver.list_valid_panels(self.project.source_episodes)
        total_valid = len(valid_panels)
        quote_ratio = _ratio(len(quoted_keys), total_valid) if total_valid > 0 else 1.0
        quote_passed = total_valid > 0 and quote_ratio <= thresholds.max_unique_panel_quote_ratio

        # 3. max consecutive raw panels
        max_run = _max_consecutive_raw_panels(script)
        run_passed = max_run <= thresholds.max_consecutive_raw_panels

        # 4. visual card duration ratio
        duration_source: str = "estimated" if actual_durations_ms is None else "actual_tts"
        durations: list[int] = []
        for beat in beats:
            if actual_durations_ms is not None and beat.beat_id in actual_durations_ms:
                durations.append(max(0, int(actual_durations_ms[beat.beat_id])))
            else:
                durations.append(max(0, int(beat.estimated_duration_ms)))
        total_duration = sum(durations)
        card_duration = sum(
            duration
            for beat, duration in zip(beats, durations)
            if beat.visual.kind in CARD_KINDS
        )
        card_ratio = _ratio(card_duration, total_duration)
        card_passed = total_duration > 0 and card_ratio >= thresholds.min_visual_card_duration_ratio

        # 5. no ending spoiler
        forbidden = set(
            compute_tail_spoiler_keys(
                self.resolver,
                self.project.source_episodes,
                thresholds.ending_spoiler_tail_ratio,
            )
        )
        violations = [key for key in quoted_keys if key in forbidden]
        spoiler_passed = not violations
        spoiler_details = (
            f"违规引用结局禁区格：{', '.join(violations)}" if violations else "未引用末话结局禁区格"
        )

        metrics = [
            ComplianceMetricResult(
                metric_id="commentary_char_ratio",
                label="原创评析旁白字数占比",
                actual_value=round(commentary_ratio, 4),
                threshold_desc=f">= {thresholds.min_commentary_char_ratio:.2f}",
                passed=commentary_passed,
                details=f"commentary {commentary_chars} / total {total_chars} 字",
            ),
            ComplianceMetricResult(
                metric_id="unique_panel_quote_ratio",
                label="原画去重引用格数占比",
                actual_value=round(quote_ratio, 4),
                threshold_desc=f"<= {thresholds.max_unique_panel_quote_ratio:.2f}",
                passed=quote_passed,
                details=f"引用 {len(quoted_keys)} / 有效格 {total_valid}",
            ),
            ComplianceMetricResult(
                metric_id="max_consecutive_raw_panels",
                label="连续原画格数上限",
                actual_value=max_run,
                threshold_desc=f"<= {thresholds.max_consecutive_raw_panels}",
                passed=run_passed,
                details=f"最长连续原画 {max_run} 格",
            ),
            ComplianceMetricResult(
                metric_id="visual_card_duration_ratio",
                label="视觉批注/观点卡时长占比",
                actual_value=round(card_ratio, 4),
                threshold_desc=f">= {thresholds.min_visual_card_duration_ratio:.2f}",
                passed=card_passed,
                details=f"卡片 {card_duration} / 总时长 {total_duration} ms（{duration_source}）",
            ),
            ComplianceMetricResult(
                metric_id="no_ending_spoiler",
                label="结尾悬念留白校验",
                actual_value=spoiler_passed,
                threshold_desc="未引用末话末尾结局禁区",
                passed=spoiler_passed,
                details=spoiler_details,
            ),
        ]
        return ComplianceReport(
            project_id=self.project.project_id,
            script_content_hash=compute_script_content_hash(script),
            duration_source=duration_source,  # type: ignore[arg-type]
            evaluated_at=utc_now_iso(),
            metrics=metrics,
            all_passed=all(metric.passed for metric in metrics),
            quoted_panel_keys=quoted_keys,
            total_valid_source_panels=total_valid,
        )


def evaluate_script_compliance(
    series_root: str | Path,
    project: ProjectConfig | str,
    script: ProjectScript,
    *,
    actual_durations_ms: Mapping[str, int] | None = None,
) -> ComplianceReport:
    """Functional wrapper around :meth:`ComplianceGuard.evaluate`."""
    return ComplianceGuard(series_root, project).evaluate(
        script, actual_durations_ms=actual_durations_ms
    )


def assert_export_allowed(report: ComplianceReport, current_script_hash: str) -> None:
    """Block export on stale reports or failed metrics without a manual override."""
    if report.script_content_hash != current_script_hash:
        raise StaleComplianceReportError(report.script_content_hash, current_script_hash)
    if not report.all_passed and not report.manual_override:
        failed = [metric for metric in report.metrics if not metric.passed]
        raise ComplianceBlockedError(failed)


def apply_manual_override(report: ComplianceReport, reason: str) -> ComplianceReport:
    """Return a copy of the report with an audited manual override (reason >= 6 chars)."""
    if not isinstance(reason, str) or len(reason.strip()) < 6:
        raise ValueError("人工强制放行必须填写不少于 6 个字符的理由")
    return report.model_copy(
        update={
            "manual_override": True,
            "override_reason": reason.strip(),
        }
    )


def format_compliance_dashboard(report: ComplianceReport) -> str:
    """Render a readable 5-metric traffic-light dashboard for CLI output."""
    lines = [
        f"=== 合规仪表盘（模式 A）project={report.project_id} ===",
        f"脚本指纹：{report.script_content_hash[:16]}…  评估时间：{report.evaluated_at}",
        f"时长口径：{report.duration_source}",
    ]
    for metric in report.metrics:
        lamp = "[PASS]" if metric.passed else "[FAIL]"
        actual = metric.actual_value
        if isinstance(actual, bool):
            shown = "通过" if actual else "不通过"
        elif isinstance(actual, float):
            shown = f"{actual:.4f}"
        else:
            shown = str(actual)
        lines.append(
            f"{lamp} {metric.metric_id} — {metric.label}：{shown}（阈值 {metric.threshold_desc}）"
            f"｜{metric.details}"
        )
    if report.all_passed:
        lines.append("总判定：全部通过，允许进入后续导出流程。")
    elif report.manual_override:
        lines.append(
            f"总判定：存在红灯，已人工强制放行；理由：{report.override_reason}"
        )
    else:
        failed = [metric.metric_id for metric in report.metrics if not metric.passed]
        lines.append(f"总判定：红灯阻断导出，失败指标：{', '.join(failed)}")
    return "\n".join(lines)
