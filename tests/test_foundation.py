"""Unit tests: models, state machine, config, redaction, context, locks."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from conftest import PYTEST_CHECK, make_task
from auto_mate.config import REPO_ALLOWED_KEYS, build_config, load_config
from auto_mate.context import render_context
from auto_mate.errors import ConfigError, FailureClass, InvalidTransition
from auto_mate.home import Home
from auto_mate.locks import FileLock, is_locked
from auto_mate.logs import RedactingFormatter
from auto_mate.models import FinalResult, Plan, TaskStatus as S
from auto_mate.redact import REDACTED, redact
from auto_mate.state import TRANSITIONS, check_transition


# ------------------------------------------------------------------- models


def test_task_rejects_short_description():
    with pytest.raises(ValidationError):
        make_task(task_description="fix it")


def test_task_rejects_duplicate_criteria_and_bad_iterations():
    with pytest.raises(ValidationError):
        make_task(acceptance_criteria=["a", "a"])
    with pytest.raises(ValidationError):
        make_task(maximum_iterations=0)


def test_plan_requires_criteria_and_steps():
    with pytest.raises(ValidationError):
        Plan(summary="s", acceptance_criteria=[], steps=[])


def test_only_implementation_and_verification_failures_retry():
    retryable = {fc for fc in FailureClass if fc.retryable}
    assert retryable == {FailureClass.IMPLEMENTATION, FailureClass.VERIFICATION}


# ------------------------------------------------------------- state machine


def test_happy_path_is_legal():
    path = [S.CREATED, S.PLANNING, S.AWAITING_PLAN_APPROVAL, S.IMPLEMENTING, S.VERIFYING, S.EVALUATING, S.AWAITING_APPROVAL, S.COMPLETED]
    for a, b in zip(path, path[1:]):
        check_transition(a, b)


def test_no_route_into_implementation_avoids_the_human_plan_gate():
    """Security invariant: every path from CREATED to any implementation state passes through AWAITING_PLAN_APPROVAL."""
    gate, work = S.AWAITING_PLAN_APPROVAL, {S.IMPLEMENTING, S.VERIFYING, S.EVALUATING, S.ITERATING, S.AWAITING_APPROVAL, S.COMPLETED}
    reachable, frontier = {S.CREATED}, [S.CREATED]
    while frontier:  # search the graph WITHOUT passing through the gate
        for nxt in TRANSITIONS[frontier.pop()]:
            if nxt is not gate and nxt not in reachable:
                reachable.add(nxt)
                frontier.append(nxt)
    assert not reachable & work, f"implementation reachable without approval: {sorted(s.value for s in reachable & work)}"
    assert S.IMPLEMENTING not in TRANSITIONS[S.PLANNING] and S.IMPLEMENTING not in TRANSITIONS[S.CREATED]
    assert gate in TRANSITIONS[S.PLANNING] and gate in TRANSITIONS[S.IMPLEMENTING]  # first proposal, and a scope request
    assert not gate.active and not gate.terminal  # nothing runs while a human decides, and the task is not finished


def test_plan_gate_exits_are_exactly_approve_revise_and_abort():
    assert TRANSITIONS[S.AWAITING_PLAN_APPROVAL] == frozenset({S.IMPLEMENTING, S.VERIFYING, S.PLANNING, S.FAILED, S.CANCELLED})


def test_retry_cycle_is_legal():
    for a, b in [(S.EVALUATING, S.ITERATING), (S.ITERATING, S.IMPLEMENTING)]:
        check_transition(a, b)


@pytest.mark.parametrize("terminal", [S.COMPLETED, S.FAILED, S.CANCELLED])
def test_terminal_states_cannot_reenter_active_execution(terminal):
    assert terminal.terminal and TRANSITIONS[terminal] == frozenset()
    for target in S:
        with pytest.raises(InvalidTransition):
            check_transition(terminal, target)


def test_skipping_states_is_illegal():
    with pytest.raises(InvalidTransition):
        check_transition(S.CREATED, S.IMPLEMENTING)
    with pytest.raises(InvalidTransition):
        check_transition(S.VERIFYING, S.AWAITING_APPROVAL)


def test_explicit_recovery_only_from_failed_into_active_phase():
    check_transition(S.FAILED, S.IMPLEMENTING, recovery=True)
    with pytest.raises(InvalidTransition):
        check_transition(S.COMPLETED, S.IMPLEMENTING, recovery=True)
    with pytest.raises(InvalidTransition):
        check_transition(S.CANCELLED, S.PLANNING, recovery=True)
    with pytest.raises(InvalidTransition):
        check_transition(S.FAILED, S.COMPLETED, recovery=True)


# -------------------------------------------------------------------- config


def test_defaults_validate_but_are_not_runnable_without_checks():
    cfg = build_config()
    assert cfg.loop.max_iterations == 5
    with pytest.raises(ConfigError, match="no required 'test' check"):
        cfg.validate_runnable()


def test_runnable_with_test_check(cfg):
    cfg.validate_runnable()


def test_weights_must_sum_to_100():
    with pytest.raises(ConfigError, match="sum to 100"):
        build_config({"evaluation": {"weights": {
            "acceptance_criteria": 50, "automated_tests": 25, "regression_safety": 20,
            "code_quality": 15, "documentation": 10}}})  # fmt: skip


def test_shell_string_command_is_rejected_with_hint():
    with pytest.raises(ConfigError, match="shell string"):
        build_config({"verification": {"checks": [{"name": "t", "kind": "test", "command": ["pytest -q"]}]}})


def test_read_only_roles_cannot_get_write_tools_or_write_git():
    with pytest.raises(ConfigError, match="read-only"):
        build_config({"permissions": {"verifier": {"allowed_tools": ["Read", "Edit"]}}})
    with pytest.raises(ConfigError, match="not a read-only git command"):
        build_config({"permissions": {"planner": {"allowed_tools": ["Read"], "allowed_bash": ["Bash(git push *)"]}}})


def test_unknown_keys_are_rejected():
    with pytest.raises(ConfigError, match="claude.exectuable: Extra inputs"):
        build_config({"claude": {"exectuable": "claude"}})


def test_tier_models_must_be_in_allowed_models():
    with pytest.raises(ConfigError, match="outside allowed_models"):
        build_config({"routing": {"allowed_models": ["sonnet"]}})


def test_repo_file_cannot_set_safety_keys(tmp_path: Path):
    for bad in ({"permissions": {}}, {"claude": {"auth": "api_key"}}, {"evaluation": {"gates": {}}},
                {"verification": {"env_extra": ["X"]}}):  # fmt: skip
        with pytest.raises(ConfigError, match="not allowed"):
            load_config(repo_overrides=bad)
    assert set(REPO_ALLOWED_KEYS) == {"verification", "context"}


def test_layer_precedence_project_beats_repo_beats_global(tmp_path: Path):
    g, p = tmp_path / "g.yaml", tmp_path / "p.yaml"
    g.write_text("loop: {max_iterations: 7}\nverification: {timeout_seconds: 100}\n")
    p.write_text("verification: {timeout_seconds: 300}\n")
    cfg = load_config(
        global_path=g, project_path=p, repo_overrides={"verification": {"timeout_seconds": 200, "checks": [PYTEST_CHECK]}}
    )
    assert cfg.loop.max_iterations == 7
    assert cfg.verification.timeout_seconds == 300
    assert cfg.verification.checks[0].name == "tests"


def test_bad_yaml_is_a_config_error(tmp_path: Path):
    g = tmp_path / "g.yaml"
    g.write_text("a: [unclosed\n")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(global_path=g)


# ------------------------------------------------------- redaction + logging


@pytest.mark.parametrize(
    "secret",
    ["sk-ant-api03-abcdefghijklmnop", "ghp_" + "a" * 36, "AKIAABCDEFGHIJKLMNOP", "Bearer abcdefghijklmnopqrstuv"],
)
def test_known_secret_shapes_are_redacted(secret):
    assert secret not in redact(f"token is {secret} ok")


def test_secret_assignments_are_redacted_but_plain_text_is_not():
    assert "hunter2" not in redact("DB_PASSWORD=hunter2 and API_KEY: abc123")
    assert redact("nothing secret here") == "nothing secret here"
    assert REDACTED in redact("MY_TOKEN=xyz")
    assert redact("**Data and secrets:** none involved") == "**Data and secrets:** none involved"  # markdown, not an assignment


def test_log_formatter_redacts_message_and_extras():
    record = logging.LogRecord("auto_mate.x", logging.INFO, "f", 1, "key=%s", ("sk-ant-api03-abcdefghijklmnop",), None)
    record.note = "GITHUB_TOKEN=abc"
    for as_json in (True, False):
        out = RedactingFormatter(json_format=as_json).format(record)
        assert "abcdefghijklmnop" not in out and "GITHUB_TOKEN=abc" not in out


# ------------------------------------------------------------------- context


def test_context_has_notes_and_structured_history_only(project, store):
    project.notes_path.write_text("Use tabs.")
    done = make_task("t1", status=S.COMPLETED, final_result=FinalResult(outcome="COMPLETED", iterations=2, score=91, files_changed=["a.py"]))
    out = render_context(project, build_config().context, [done])
    assert "Use tabs." in out and "t1 [COMPLETED]" in out and "files=a.py" in out


def test_context_is_capped_and_drops_oldest_history(project):
    tasks = [make_task(f"t{i}", final_result=FinalResult(outcome="FAILED", iterations=1)) for i in range(50)]
    cfg = build_config({"context": {"max_bytes": 600}}).context
    out = render_context(project, cfg, tasks)
    assert len(out.encode()) <= 600 and "t0 " in out and "t49" not in out


# --------------------------------------------------------------------- locks


def test_lock_excludes_second_holder_and_releases(tmp_path: Path):
    path = tmp_path / "x.lock"
    first = FileLock(path)
    assert first.acquire() and is_locked(path)
    assert not FileLock(path).acquire()
    first.release()
    assert not is_locked(path)


# --------------------------------------------------- names that are public contracts


def test_home_is_chosen_by_AUTO_MATE_HOME_and_the_old_variable_is_not_silently_honoured(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("LOOP_ENGINEERING_HOME", str(tmp_path / "old"))  # the pre-rename name
    monkeypatch.delenv("AUTO_MATE_HOME", raising=False)
    assert Home().root == Path.home() / ".auto-mate"  # default location, not the old variable's value
    monkeypatch.setenv("AUTO_MATE_HOME", str(tmp_path / "new"))
    assert Home().root == tmp_path / "new"
