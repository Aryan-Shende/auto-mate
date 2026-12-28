"""Evaluation: deterministic scoring, mandatory gates, structured feedback.

Gates are computed from data only. A passing score can never override a failed gate:
``recommendation`` is "approve" only when every enabled gate passes AND the score
meets the threshold. Deterministic results (checks, git) and AI judgement (the
verifier's review) stay separate inputs; each score records which one it came from.
"""

from __future__ import annotations

import re
from typing import Literal

from loop_engineering.config import WEIGHT_KEYS, EvaluationConfig
from loop_engineering.models import (
    CriterionAssessment,
    Evaluation,
    Feedback,
    FeedbackItem,
    Finding,
    GateResult,
    RunStatus,
    VerificationReport,
)

MAX_FEEDBACK_ITEMS = 20
_TAIL = 1500
# pytest-style short summary lines: "FAILED tests/test_x.py::test_y - AssertionError: 3 != 4"
_FAILED_LINE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)(?:\s+-\s+(.*))?$", re.M)


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def failed_tests(output: str) -> list[tuple[str, str]]:
    return [(m.group(1), (m.group(2) or "").strip()) for m in _FAILED_LINE.finditer(output)]


def evaluate(cfg: EvaluationConfig, criteria: list[str], report: VerificationReport) -> Evaluation:
    review = report.review
    checks = report.checks
    failed_required = [c for c in checks if c.required and c.status is not RunStatus.SUCCEEDED]

    assessed = {_norm(a.criterion): a for a in review.criteria} if review else {}
    unmet = [c for c in criteria if not (a := assessed.get(_norm(c))) or not a.met]

    # ------------------------------------------------------------------ scores
    passed = sum(1 for c in checks if c.status is RunStatus.SUCCEEDED)
    scores = {
        "automated_tests": 100.0 * passed / len(checks) if checks else 0.0,
        "acceptance_criteria": 0.0, "regression_safety": 0.0, "code_quality": 0.0, "documentation": 0.0,
    }  # fmt: skip
    if review:
        met_ratio = 100.0 * (len(criteria) - len(unmet)) / len(criteria) if criteria else 100.0
        scores["acceptance_criteria"] = min(review.scores.acceptance_criteria, met_ratio)  # AI cannot out-score its own verdicts
        scores["regression_safety"] = review.scores.regression_safety
        scores["code_quality"] = review.scores.code_quality
        scores["documentation"] = review.scores.documentation
    ordered = {k: scores[k] for k in WEIGHT_KEYS}
    total = sum(cfg.weights[k] * ordered[k] / 100 for k in WEIGHT_KEYS)
    sources: dict[str, Literal["deterministic", "ai"]] = {
        k: ("deterministic" if k == "automated_tests" else "ai") for k in WEIGHT_KEYS
    }

    # ------------------------------------------------------------------- gates
    critical_ai = [f for f in (review.findings if review else []) if f.severity == "critical"]
    other_ai = [f for f in (review.findings if review else []) if f.severity != "critical"]
    gates: list[GateResult] = []
    enabled = cfg.gates
    if enabled.all_required_checks_pass:
        names = [f"{c.name} ({c.status.value})" for c in failed_required]
        gates.append(GateResult(name="all_required_checks_pass", passed=not failed_required,
                                detail="all required checks passed" if not failed_required else "failed: " + ", ".join(names)))  # fmt: skip
    if enabled.non_empty_diff:
        gates.append(GateResult(name="non_empty_diff", passed=report.git.has_changes,
                                detail="changes present" if report.git.has_changes else "implementation produced no changes"))  # fmt: skip
    if enabled.no_critical_findings:
        if review is None:
            gates.append(GateResult(name="no_critical_findings", passed=False, detail=report.review_error or "verifier review unavailable"))
        else:
            gates.append(GateResult(name="no_critical_findings", passed=not critical_ai,
                                    detail="no critical findings" if not critical_ai else f"{len(critical_ai)} critical finding(s)"))  # fmt: skip
    if enabled.all_criteria_met:
        gates.append(GateResult(name="all_criteria_met", passed=review is not None and not unmet,
                                detail="every criterion met" if review is not None and not unmet else f"unmet: {unmet or criteria}"))  # fmt: skip

    # ---------------------------------------------------------------- findings
    synthesized = [
        Finding(severity="critical", message=f"Required check '{c.name}' {c.status.value} (exit {c.exit_code})",
                expected="check passes with exit code 0", actual=f"{c.status.value}, exit {c.exit_code}")
        for c in failed_required
    ]  # fmt: skip
    if enabled.non_empty_diff and not report.git.has_changes:
        synthesized.append(Finding(severity="critical", message="Implementation produced no changes"))
    critical = [*synthesized, *critical_ai]

    all_pass = all(g.passed for g in gates)
    recommendation: Literal["approve", "iterate"] = "approve" if all_pass and total >= cfg.pass_threshold else "iterate"
    feedback = Feedback() if recommendation == "approve" else _build_feedback(report, unmet, assessed, gates, total, cfg.pass_threshold, critical_ai, other_ai)  # fmt: skip
    return Evaluation(
        criterion_scores=ordered, score_sources=sources, total_score=round(total, 2), gates=gates,
        critical_findings=critical, non_critical_findings=other_ai, feedback=feedback, recommendation=recommendation,
    )  # fmt: skip


def _build_feedback(
    report: VerificationReport, unmet: list[str], assessed: dict[str, CriterionAssessment],
    gates: list[GateResult], total: float, threshold: float, critical_ai: list[Finding], other_ai: list[Finding],
) -> Feedback:  # fmt: skip
    items: list[FeedbackItem] = []
    for c in (c for c in report.checks if c.required and c.status is not RunStatus.SUCCEEDED):
        command = " ".join(c.command)
        for test_id, message in failed_tests(c.output_tail)[:10]:
            items.append(FeedbackItem(
                problem=f"{c.kind} failure: {test_id}", file=test_id.split("::")[0], expected="test passes",
                actual=message or "failed (see check output)",
                suggestion=f"Reproduce with `{command}`, then fix the cause in the code under test (do not weaken the test).",
            ))  # fmt: skip
        # Always include the raw tail too: summary lines are often truncated and the full assertion detail matters.
        items.append(FeedbackItem(
            problem=f"check '{c.name}' ({c.kind}) {c.status.value}", expected="exit code 0",
            actual=f"exit {c.exit_code}; output tail:\n{c.output_tail[-_TAIL:]}",
            suggestion=f"Run `{command}` and fix what it reports.",
        ))  # fmt: skip
    if not report.git.has_changes:
        items.append(FeedbackItem(problem="no changes were made", suggestion="Implement the plan; the worktree is unchanged."))
    for criterion in unmet:
        a = assessed.get(_norm(criterion))
        items.append(FeedbackItem(
            problem="acceptance criterion not met", criterion=criterion, expected=criterion,
            actual=a.evidence if a else "the verifier did not assess this criterion",
            suggestion="Implement or fix the behaviour so the criterion is demonstrably satisfied, with a test.",
        ))  # fmt: skip
    for f in [*critical_ai, *other_ai]:
        if f.severity != "minor":
            items.append(FeedbackItem(problem=f.message, file=f.file, criterion=f.criterion, expected=f.expected, actual=f.actual, suggestion=f.suggestion))  # fmt: skip
    failed_gates = [g.name for g in gates if not g.passed]
    summary = f"score {total:.0f}/{threshold:.0f} needed; failed gates: {', '.join(failed_gates) or 'none'}"
    return Feedback(summary=summary, items=items[:MAX_FEEDBACK_ITEMS])
