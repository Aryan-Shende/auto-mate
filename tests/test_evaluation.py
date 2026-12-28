"""Unit tests: evaluation scoring, mandatory gates, structured feedback."""

from __future__ import annotations

from loop_engineering.config import EvaluationConfig, GatesConfig
from loop_engineering.evaluation import MAX_FEEDBACK_ITEMS, evaluate
from loop_engineering.models import (
    CheckResult,
    CriterionAssessment,
    Finding,
    GitSnapshot,
    ReviewReport,
    RunStatus,
    Scores,
    VerificationReport,
)

CRITERIA = ["greet() returns a string", "greet() handles empty names"]
GOOD_DIFF = GitSnapshot(status=" M a.py", diff_stat="a.py | 2 +-", files_changed=["a.py"], has_changes=True)


def chk(name="tests", status=RunStatus.SUCCEEDED, required=True, kind="test", tail="") -> CheckResult:
    return CheckResult(name=name, kind=kind, command=["pytest", "-q"], required=required, status=status,
                       exit_code=0 if status is RunStatus.SUCCEEDED else 1, output_tail=tail)  # fmt: skip


def review(met=(True, True), score=100.0, findings=()) -> ReviewReport:
    return ReviewReport(
        summary="s", criteria=[CriterionAssessment(criterion=c, met=m, evidence=f"evidence for {c}") for c, m in zip(CRITERIA, met)],
        findings=list(findings),
        scores=Scores(acceptance_criteria=score, regression_safety=score, code_quality=score, documentation=score),
    )  # fmt: skip


def report(checks=None, rev="default", git=GOOD_DIFF) -> VerificationReport:
    return VerificationReport(checks=checks if checks is not None else [chk()], git=git, review=review() if rev == "default" else rev)


CFG = EvaluationConfig()


def test_everything_good_is_approved_with_a_full_score_and_no_feedback():
    ev = evaluate(CFG, CRITERIA, report())
    assert ev.recommendation == "approve" and ev.total_score == 100 and all(g.passed for g in ev.gates)
    assert ev.feedback.items == [] and ev.critical_findings == []
    assert ev.score_sources["automated_tests"] == "deterministic" and ev.score_sources["code_quality"] == "ai"


def test_failed_mandatory_gate_blocks_approval_despite_a_high_score():
    """Acceptance scenario 9: score is high, a required check still fails."""
    checks = [chk("t1"), chk("t2"), chk("t3"), chk("t4"), chk("t5", RunStatus.FAILED)]
    ev = evaluate(CFG, CRITERIA, report(checks))
    assert ev.total_score >= CFG.pass_threshold  # 95
    assert ev.recommendation == "iterate"
    assert [g.name for g in ev.gates if not g.passed] == ["all_required_checks_pass"]
    assert any("t5" in f.message for f in ev.critical_findings)


def test_failing_optional_check_lowers_the_score_but_not_the_gate():
    ev = evaluate(CFG, CRITERIA, report([chk(), chk("types", RunStatus.FAILED, required=False, kind="typecheck")]))
    assert all(g.passed for g in ev.gates) and ev.criterion_scores["automated_tests"] == 50.0 and ev.total_score == 87.5
    assert ev.recommendation == "approve"


def test_score_below_threshold_iterates_even_when_all_gates_pass():
    ev = evaluate(CFG, CRITERIA, report(rev=review(score=40)))
    assert all(g.passed for g in ev.gates) and ev.total_score < CFG.pass_threshold and ev.recommendation == "iterate"


def test_timed_out_required_check_fails_the_gate():
    ev = evaluate(CFG, CRITERIA, report([chk(status=RunStatus.TIMED_OUT)]))
    assert ev.recommendation == "iterate" and "timed_out" in ev.gates[0].detail


def test_empty_diff_fails_its_gate_and_is_critical():
    ev = evaluate(CFG, CRITERIA, report(git=GitSnapshot()))
    assert not next(g for g in ev.gates if g.name == "non_empty_diff").passed
    assert any("no changes" in f.message for f in ev.critical_findings)
    assert any("no changes" in i.problem for i in ev.feedback.items)


def test_critical_ai_finding_fails_its_gate_and_noncritical_ones_do_not():
    crit = Finding(severity="critical", message="SQL injection", file="db.py", expected="parameterised", actual="f-string", suggestion="use params")
    minor = Finding(severity="minor", message="naming")
    ev = evaluate(CFG, CRITERIA, report(rev=review(findings=[crit, minor])))
    assert ev.recommendation == "iterate" and ev.critical_findings == [crit] and ev.non_critical_findings == [minor]
    item = next(i for i in ev.feedback.items if i.problem == "SQL injection")
    assert (item.file, item.expected, item.actual, item.suggestion) == ("db.py", "parameterised", "f-string", "use params")
    assert not any(i.problem == "naming" for i in ev.feedback.items)
    ok = evaluate(CFG, CRITERIA, report(rev=review(findings=[minor])))
    assert ok.recommendation == "approve"


def test_unmet_criterion_fails_the_gate_and_caps_the_acceptance_score():
    ev = evaluate(CFG, CRITERIA, report(rev=review(met=(True, False), score=100)))
    assert not next(g for g in ev.gates if g.name == "all_criteria_met").passed
    assert ev.criterion_scores["acceptance_criteria"] == 50.0  # the AI cannot out-score its own verdicts
    item = next(i for i in ev.feedback.items if i.criterion == CRITERIA[1])
    assert "evidence for" in item.actual


def test_a_criterion_the_verifier_skipped_counts_as_unmet_and_matching_ignores_case_and_spacing():
    partial = ReviewReport(
        summary="s", criteria=[CriterionAssessment(criterion="  GREET()   returns a STRING ", met=True, evidence="e")],
        scores=Scores(acceptance_criteria=100, regression_safety=100, code_quality=100, documentation=100),
    )  # fmt: skip
    ev = evaluate(CFG, CRITERIA, report(rev=partial))
    assert "greet() handles empty names" in ev.gates[-1].detail and "returns a string" not in ev.gates[-1].detail
    skipped = next(i for i in ev.feedback.items if i.criterion == CRITERIA[1])
    assert "did not assess" in skipped.actual


def test_missing_review_fails_closed():
    ev = evaluate(CFG, CRITERIA, VerificationReport(checks=[chk()], git=GOOD_DIFF, review=None, review_error="malformed"))
    assert ev.recommendation == "iterate" and ev.criterion_scores["acceptance_criteria"] == 0
    assert {g.name for g in ev.gates if not g.passed} == {"no_critical_findings", "all_criteria_met"}


def test_disabled_gates_are_skipped_and_custom_weights_apply():
    cfg = EvaluationConfig(gates=GatesConfig(non_empty_diff=False, all_criteria_met=False),
                           weights={"acceptance_criteria": 0, "automated_tests": 100, "regression_safety": 0, "code_quality": 0, "documentation": 0})  # fmt: skip
    ev = evaluate(cfg, CRITERIA, report(git=GitSnapshot(), rev=review(met=(False, False))))
    assert {g.name for g in ev.gates} == {"all_required_checks_pass", "no_critical_findings"}
    assert ev.total_score == 100 and ev.recommendation == "approve"


def test_failing_pytest_tests_become_precise_feedback_items():
    tail = ("FAILED tests/test_greet.py::test_empty - AssertionError: assert '' == 'Hello, stranger'\n"
            "FAILED tests/test_greet.py::test_type - TypeError: bad\n1 failed")  # fmt: skip
    ev = evaluate(CFG, CRITERIA, report([chk(status=RunStatus.FAILED, tail=tail)]))
    first = next(i for i in ev.feedback.items if "test_empty" in i.problem)
    assert first.file == "tests/test_greet.py" and "Hello, stranger" in first.actual
    assert first.expected == "test passes" and "pytest -q" in first.suggestion
    assert any("test_type" in i.problem for i in ev.feedback.items)
    tail_item = next(i for i in ev.feedback.items if i.problem.startswith("check 'tests'"))
    assert "Hello, stranger" in tail_item.actual  # full output is always included, not just the summary line


def test_unparseable_failure_falls_back_to_output_tail_with_a_rerun_hint():
    ev = evaluate(CFG, CRITERIA, report([chk(status=RunStatus.FAILED, tail="Traceback ... ImportError: nope")]))
    item = ev.feedback.items[0]
    assert "ImportError: nope" in item.actual and "Run `pytest -q`" in item.suggestion and item.expected == "exit code 0"


def test_feedback_is_capped_and_summarises_the_failure():
    tail = "\n".join(f"FAILED tests/t.py::test_{i} - boom" for i in range(40))
    findings = [Finding(severity="major", message=f"issue {i}") for i in range(30)]
    ev = evaluate(CFG, CRITERIA, report([chk(status=RunStatus.FAILED, tail=tail)], rev=review(findings=findings)))
    assert len(ev.feedback.items) == MAX_FEEDBACK_ITEMS
    assert "all_required_checks_pass" in ev.feedback.summary
