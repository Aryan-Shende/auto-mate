"""The record of who made each human decision: plan approved, rejected or revised, result approved or rejected."""

from __future__ import annotations

import os
import pwd
import sqlite3
import sys

import pytest
from conftest import make_task
from fakes import FakeExecutor
from harness import CRITERIA, TASK, implement, make_orchestrator, plan_step, review

from auto_mate import cli
from auto_mate.models import Approval, Approver, TaskStatus
from auto_mate.store import Store

ALICE = Approver(name="alice", interactive=True)
SCRIPT = Approver(name="ci-user", interactive=False)


def to_the_result_gate(home, git_repo, approver=ALICE):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), implement(), review()))
    task = orch.create_task(TASK, CRITERIA)
    assert orch.run(task.task_id).status is TaskStatus.AWAITING_PLAN_APPROVAL
    assert orch.approve_plan(task.task_id, approver).status is TaskStatus.AWAITING_APPROVAL
    return orch, task.task_id


def test_the_store_keeps_decisions_in_order_with_what_is_known_about_who_made_them(store: Store):
    store.create_task(make_task())
    for who, how in (("alice", True), ("ci-user", False), ("unknown", None)):
        store.add_approval(Approval(task_id="t1", decision="plan_approved", detail="x", approver=who, interactive=how))
    assert [(a.approver, a.interactive) for a in store.list_approvals("t1")] == [("alice", True), ("ci-user", False), ("unknown", None)]


def test_a_database_without_the_table_gets_it_when_opened_and_older_data_is_untouched(tmp_path):
    path = tmp_path / "loop.db"
    store = Store(path)
    store.create_task(make_task())
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE approvals")  # what a database from before the record looks like
    reopened = Store(path)
    assert reopened.list_approvals("t1") == [] and reopened.get_task("t1").task_id == "t1"


def test_plan_and_result_approvals_record_who_what_and_whether_it_was_a_terminal(home, git_repo):
    orch, tid = to_the_result_gate(home, git_repo, ALICE)
    assert orch.approve(tid, approver=SCRIPT).status is TaskStatus.COMPLETED
    plan, result = orch.store.list_approvals(tid)
    task = orch.store.get_task(tid)
    assert (plan.decision, plan.approver, plan.interactive) == ("plan_approved", "alice", True)
    assert plan.detail == f"plan v1 sha256:{task.plan_hash[:16]}"  # exactly the plan that was shown
    assert (result.decision, result.approver, result.interactive) == ("result_approved", "ci-user", False)
    assert "result after iteration 1" in result.detail and "plan v1" in result.detail and "not committed" in result.detail


def test_a_decision_made_without_naming_anyone_is_recorded_as_unknown(home, git_repo):
    orch, tid = to_the_result_gate(home, git_repo, approver=None)
    orch.approve(tid)
    assert [(a.approver, a.interactive) for a in orch.store.list_approvals(tid)] == [("unknown", None), ("unknown", None)]


def test_rejecting_a_result_a_plan_or_asking_for_a_revision_is_recorded_too(home, git_repo):
    orch, tid = to_the_result_gate(home, git_repo)
    orch.reject(tid, "not what I meant", approver=ALICE)
    assert [(a.decision, a.detail) for a in orch.store.list_approvals(tid)][-1] == ("result_rejected", "not what I meant")

    orch2 = make_orchestrator(home, git_repo, FakeExecutor(plan_step(), plan_step()))
    first = orch2.create_task(TASK, CRITERIA)
    orch2.run(first.task_id)
    orch2.revise_plan(first.task_id, "also look at the README", ALICE)
    assert orch2.store.list_approvals(first.task_id)[-1].decision == "plan_revised"
    orch2.reject_plan(first.task_id, "too broad", SCRIPT)
    last = orch2.store.list_approvals(first.task_id)[-1]
    assert (last.decision, last.detail, last.approver, last.interactive) == ("plan_rejected", "too broad", "ci-user", False)


def test_the_final_report_lists_the_decisions_and_says_when_a_terminal_was_not_involved(home, git_repo):
    orch, tid = to_the_result_gate(home, git_repo, ALICE)
    orch.approve(tid, approver=SCRIPT)
    text = (orch.session.project.task_dir(orch.cfg, tid) / "final-report.md").read_text()
    assert "## Human decisions" in text
    assert "plan approved by alice (from a terminal)" in text
    assert "result approved by ci-user (NOT from a terminal: a script or another program ran the command)" in text


def test_a_report_with_no_decisions_says_so(home, git_repo):
    orch = make_orchestrator(home, git_repo, FakeExecutor(plan_step()))
    task = orch.create_task(TASK, CRITERIA)
    orch.run(task.task_id)
    text = (orch.session.project.task_dir(orch.cfg, task.task_id) / "final-report.md").read_text()
    assert "## Human decisions" in text and "None recorded" in text


# ------------------------------------------------------------------ the command line


class Terminal:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.mark.parametrize("stdin, stdout, expected", [(True, True, True), (True, False, False), (False, True, False), (False, False, False)])
def test_a_decision_counts_as_interactive_only_when_both_ends_are_a_terminal(monkeypatch, stdin, stdout, expected):
    monkeypatch.setattr(sys, "stdin", Terminal(stdin))
    monkeypatch.setattr(sys, "stdout", Terminal(stdout))
    assert cli._approver().interactive is expected


def test_the_name_is_the_account_the_system_reports_and_not_a_variable_anyone_can_set(monkeypatch):
    for variable in ("USER", "LOGNAME", "USERNAME"):
        monkeypatch.setenv(variable, "mallory")
    assert cli._approver().name == pwd.getpwuid(os.getuid()).pw_name != "mallory"
