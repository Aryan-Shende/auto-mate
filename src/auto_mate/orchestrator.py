"""Core orchestrator: coordinates the whole task lifecycle.

Plan -> implement -> verify -> evaluate -> (iterate | await human approval). It talks only to
the engine-neutral ``Executor`` contract, persists every state change, and never commits,
merges or pushes on its own: a human must approve, and approval commits only to the task branch.
"""

from __future__ import annotations

import logging
import os
import secrets
import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from auto_mate import git, reports
from auto_mate.agents import AgentRunner, Implementer, Planner, Verifier
from auto_mate.context import render_context
from auto_mate.errors import (
    AgentOutputError,
    Cancelled,
    CheckTimeout,
    ConfigError,
    FailureClass,
    InvalidTransition,
    IsolationError,
    NotFoundError,
    AutoMateError,
)
from auto_mate.evaluation import evaluate
from auto_mate.investigation import extended, file_hash, files_outside_scope, verify_evidence, verify_image_notes
from auto_mate.executors.base import Executor
from auto_mate.locks import FileLock, is_locked
from auto_mate.loop import Action, Decision, LoopController
from auto_mate.models import (
    AgentExecution,
    AgentRole,
    Approval,
    ApprovalDecision,
    ApprovalStatus,
    Approver,
    Effort,
    Evaluation,
    Feedback,
    FeedbackItem,
    FinalResult,
    GitSnapshot,
    ImplementationReport,
    InvestigationReport,
    Iteration,
    Model,
    Plan,
    RunStatus,
    ScopeRequest,
    Task,
    TaskStatus,
    VerificationReport,
    VerificationResult,
    utcnow,
)
from auto_mate.reports import IterationView
from auto_mate.routing import (
    Route,
    failure_signature,
    route_implementer,
    route_planner,
    route_verifier,
)
from auto_mate.session import Session
from auto_mate.tickets import TicketStore
from auto_mate.verification import run_checks

log = logging.getLogger(__name__)

# Failures a human may deliberately resume. Exhausting the iteration budget is not resumable.
RESUMABLE = frozenset(
    {
        FailureClass.INTERRUPTED,
        FailureClass.USAGE_LIMIT,
        FailureClass.TIMEOUT,
        FailureClass.AGENT_EXECUTION,
        FailureClass.CONFIGURATION,
    }
)
_PHASE_BEGIN = {
    TaskStatus.CREATED: "plan",
    TaskStatus.PLANNING: "plan",
    TaskStatus.IMPLEMENTING: "implement",
    TaskStatus.VERIFYING: "verify",
    TaskStatus.EVALUATING: "verify",
    TaskStatus.ITERATING: "new_iteration",
}
_MALFORMED = frozenset({"implementer:malformed"})


class ResumeInfo(Model):
    """What the platform found when asked to resume: shown to the human before anything restarts."""

    task_id: str
    interrupted_phase: TaskStatus
    iteration: int
    failure_class: str | None
    failure_reason: str | None
    git: GitSnapshot
    recent_executions: list[AgentExecution]


@dataclass
class _Run:
    task: Task
    task_dir: Path
    context: str
    begin: str
    revision: str = ""  # the human's change request (and any scope note) for a re-investigation
    report: InvestigationReport | None = None  # the approved investigation (always set when implementing)
    plan: Plan | None = None
    failures: list[frozenset[str]] = field(default_factory=list)
    feedback: Feedback | None = None
    iteration: Iteration | None = None
    role: AgentRole | None = None

    @property
    def worktree(self) -> Path:
        assert self.task.worktree_path
        return Path(self.task.worktree_path)


@contextmanager
def _sigterm_cancels() -> Iterator[None]:
    """`auto-mate cancel` signals the running process; turn that into a clean Cancelled."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handler(signum: int, frame: object) -> None:
        raise Cancelled("cancelled by user (SIGTERM)")

    previous = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def new_task_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


class Orchestrator:
    def __init__(self, session: Session, executor: Executor) -> None:
        self.session = session
        self.store = session.store
        self.cfg = session.cfg
        runner = AgentRunner(executor, self.store, self.cfg)
        self.planner, self.implementer, self.verifier = Planner(runner), Implementer(runner), Verifier(runner)

    # ------------------------------------------------------------- helpers

    def _record(self, task_id: str, decision: ApprovalDecision, detail: str, who: Approver | None) -> None:
        who = who or Approver()
        self.store.add_approval(Approval(task_id=task_id, decision=decision, detail=detail[:500], approver=who.name, interactive=who.interactive))

    def _task_dir(self, task_id: str) -> Path:
        return self.session.project.task_dir(self.cfg, task_id)

    def _lock_path(self, task_id: str) -> Path:
        return self.session.home.task_lock_path(self.session.project, task_id)

    def _git_lock(self) -> FileLock:
        return FileLock(self.session.project.dir / "git.lock")  # worktree add/remove on one repo must not race

    def _views(self, task_id: str) -> list[IterationView]:
        task_dir = self._task_dir(task_id)
        return [reports.load_iteration(task_dir, i) for i in self.store.list_iterations(task_id)]

    @staticmethod
    def _signature_of(report: VerificationReport, evaluation: Evaluation) -> frozenset[str]:
        return failure_signature(
            [c.name for c in report.checks if c.required and c.status is not RunStatus.SUCCEEDED],
            [g.name for g in evaluation.gates if not g.passed],
        )

    def _signature(self, view: IterationView) -> frozenset[str]:
        if view.iteration.implementation_status == "malformed_output":
            return _MALFORMED
        if not (view.verification and view.evaluation):
            return frozenset()
        return self._signature_of(view.verification, view.evaluation)

    def _final_result(self, task: Task, outcome: TaskStatus) -> FinalResult:
        views = self._views(task.task_id)
        last = views[-1] if views else None
        ev, ver = (last.evaluation, last.verification) if last else (None, None)
        return FinalResult(
            outcome=outcome.value, iterations=task.current_iteration,
            score=ev.total_score if ev else None,
            files_changed=ver.git.files_changed if ver else [],
            failed_gates=[g.name for g in ev.gates if not g.passed] if ev else [],
            failed_checks=[c.name for c in ver.checks if c.status is not RunStatus.SUCCEEDED] if ver else [],
        )  # fmt: skip

    def write_reports(self, task_id: str) -> Path:
        task = self.store.get_task(task_id)
        task_dir = self._task_dir(task_id)
        reports.write_task(task_dir, task)
        investigation = reports.load_model(reports.investigation_json(task_dir, task.plan_version), InvestigationReport) if task.plan_version else None
        text = reports.render_final_report(
            task, reports.load_model(task_dir / "plan.json", Plan), self._views(task_id), self.store.list_executions(task_id), investigation,
            self.store.list_approvals(task_id),
        )
        return reports.write_final_report(task_dir, text)

    # --------------------------------------------------------------- create

    def create_task(
        self,
        description: str,
        criteria: list[str] | None = None,
        *,
        max_iterations: int | None = None,
        pinned_model: str | None = None,
        pinned_effort: str | None = None,
        ticket_id: str | None = None,
    ) -> Task:
        self.cfg.validate_runnable()
        if pinned_model and self.cfg.routing.allowed_models and pinned_model not in self.cfg.routing.allowed_models:
            raise ConfigError(f"--model {pinned_model!r} is not in routing.allowed_models {self.cfg.routing.allowed_models}")
        if pinned_effort and pinned_effort not in {e.value for e in Effort}:
            raise ConfigError(f"--effort must be one of {[e.value for e in Effort]}")
        repo = self.session.repo
        if self.cfg.isolation.require_clean_source:
            git.require_clean(repo)
        task_id = new_task_id()
        branch = f"auto-mate/{task_id}"
        worktree = self.session.project.worktree_root(self.cfg) / task_id
        base_sha = git.head_sha(repo)
        try:
            task = Task(
                task_id=task_id, repository_path=str(repo), task_description=description,
                acceptance_criteria=criteria or [], maximum_iterations=max_iterations or self.cfg.loop.max_iterations,
                base_sha=base_sha, branch=branch, worktree_path=str(worktree),
                pinned_model=pinned_model, pinned_effort=pinned_effort, ticket_id=ticket_id,
            )  # fmt: skip
        except ValidationError as exc:
            raise ConfigError("invalid task: " + "; ".join(e["msg"] for e in exc.errors())) from exc
        with self._git_lock():
            git.create_worktree(repo, worktree, branch, base_sha)
        self.store.create_task(task)
        reports.write_task(self._task_dir(task_id), task)
        log.info("task created", extra={"task_id": task_id, "branch": branch})
        return task

    # ------------------------------------------------------------------ run

    def run(self, task_id: str) -> Task:
        """Investigate the request and stop at the human plan gate. Nothing is implemented until a human approves."""
        task = self.store.get_task(task_id)
        if task.status is not TaskStatus.CREATED:
            raise InvalidTransition(f"task {task_id} is {task.status.value}; only a CREATED task can be run (use `resume` after a failure)")
        return self._drive(task, "plan")

    def _drive(self, task: Task, begin: str, *, resuming: bool = False, revision: str = "") -> Task:
        if begin != "plan":
            self._approved_report(task)  # fail closed before taking the lock or touching anything
        lock = FileLock(self._lock_path(task.task_id))
        if not lock.acquire():
            raise AutoMateError(f"task {task.task_id} is already running in another process")
        live, cap = self.session.home.live_task_count(), self.cfg.loop.max_concurrent_tasks
        if live > cap:  # ``live`` includes this task's own lock
            lock.release()
            raise ConfigError(f"{live - 1} other task(s) are running and loop.max_concurrent_tasks is {cap}; wait for one to finish")
        run: _Run | None = None
        try:
            self.store.update_task(task.task_id, pid=os.getpid())
            run = self._load_run(task, begin, resuming, revision)
            with _sigterm_cancels():
                self._execute(run)
        except BaseException as exc:
            self._handle_error(run or _Run(task, self._task_dir(task.task_id), "", begin), exc)
        finally:
            try:
                self.write_reports(task.task_id)
            except Exception:
                log.exception("could not write reports", extra={"task_id": task.task_id})
            lock.release()
        return self.store.get_task(task.task_id)

    def _load_run(self, task: Task, begin: str, resuming: bool, revision: str) -> _Run:
        task_dir = self._task_dir(task.task_id)
        finished = [
            t for t in self.store.list_tasks([TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED], limit=20)
            if t.task_id != task.task_id
        ]  # fmt: skip
        run = _Run(task, task_dir, render_context(self.session.project, self.cfg.context, finished), begin, revision)
        if begin != "plan":
            run.report = self._approved_report(task)
            run.plan = run.report.plan.model_copy(update={"acceptance_criteria": task.acceptance_criteria})
        views = self._views(task.task_id)
        done = views if begin == "new_iteration" else views[:-1]  # the iteration in progress has no verdict yet
        run.failures = [self._signature(v) for v in done]
        if done and done[-1].iteration.feedback:
            run.feedback = Feedback.model_validate_json(done[-1].iteration.feedback)
        if resuming and begin == "implement":
            note = FeedbackItem(
                problem="A previous attempt at this step was interrupted and the worktree may contain partial changes.",
                suggestion="Run `git status` and `git diff` first, keep what is correct, and finish the plan. Do not redo or discard good work.",
            )  # fmt: skip
            run.feedback = Feedback(summary=(run.feedback.summary if run.feedback else "Resumed after interruption."), items=[note, *(run.feedback.items if run.feedback else [])])  # fmt: skip
        return run

    # ------------------------------------------------------------- lifecycle

    def _enter(self, run: _Run, target: TaskStatus, reason: str | None = None) -> None:
        current = self.store.get_task(run.task.task_id).status
        if current is target:
            return
        recovery = current is TaskStatus.FAILED
        extra = {"failure_class": None, "failure_reason": None} if recovery else {}
        run.task = self.store.transition(run.task.task_id, target, reason or ("resumed" if recovery else None), recovery=recovery, **extra)

    def _execute(self, run: _Run) -> None:
        if run.begin == "plan":
            self._investigate(run)  # ends at the human gate: this process stops here
        else:
            self._iterate(run, run.begin)

    def _investigate(self, run: _Run) -> None:
        self._enter(run, TaskStatus.PLANNING)
        task = run.task
        assert task.base_sha
        run.role = AgentRole.PLANNER
        route = route_planner(self.cfg.routing, task.task_description, task.acceptance_criteria)
        read_dir, attachments, image_files = self._evidence(task)
        report = self.planner.investigate(
            task, run.context, route, run.worktree, run.task_dir / "planner.log",
            lambda r: [*verify_evidence(r, run.worktree, task.base_sha or ""), *verify_image_notes(r, image_files)],
            run.revision, attachments, read_dir,
        )  # fmt: skip
        if task.acceptance_criteria:  # criteria you supplied are binding: the planner cannot reword or drop them
            report = report.model_copy(update={"plan": report.plan.model_copy(update={"acceptance_criteria": task.acceptance_criteria})})
        version = (task.plan_version or 0) + 1
        path = reports.write_investigation(run.task_dir, version, report, task)
        run.task = self.store.transition(
            task.task_id, TaskStatus.AWAITING_PLAN_APPROVAL, f"investigation v{version} is ready for review",
            plan_version=version, plan_hash=file_hash(path), plan_approved_at=None,
        )  # fmt: skip

    def _evidence(self, task: Task) -> tuple[Path | None, str, list[str]]:
        """The ticket's images for the planner, each re-verified: (the one directory it may read, the listing for its prompt,
        the stored file name of each image, which its plan must write a note about)."""
        none: tuple[Path | None, str, list[str]] = (None, "(none)", [])
        if not task.ticket_id:
            return none
        tickets = TicketStore(self.session.project.tickets_dir)
        try:
            ticket = tickets.get(task.ticket_id)
        except NotFoundError:
            return none  # the ticket file is gone, and its images with it
        if not ticket.attachments:
            return none
        folder = tickets.attachments_dir(ticket.ticket_id).resolve()
        for attachment in ticket.attachments:
            tickets.read_attachment(ticket.ticket_id, attachment)  # fails closed if one was replaced or removed
        listing = "\n".join(f"- {folder / a.file} ({a.mime}, {a.size} bytes), original name {a.name!r}; the plan.image_notes key is the file name {a.file!r}" for a in ticket.attachments)
        return folder, listing, [a.file for a in ticket.attachments]

    def _impl_route(self, run: _Run) -> Route:
        assert run.plan
        return route_implementer(self.cfg.routing, run.plan, run.failures)

    def _iterate(self, run: _Run, begin: str) -> None:
        controller = LoopController(run.task.maximum_iterations)
        task_id = run.task.task_id
        while True:
            if begin == "new_iteration":
                self._enter(run, TaskStatus.IMPLEMENTING)
                number = run.task.current_iteration + 1
                run.iteration = self.store.create_iteration(Iteration(task_id=task_id, iteration_number=number))
                run.task = self.store.update_task(task_id, current_iteration=number)
                begin = "implement"
            else:
                number = run.task.current_iteration
                run.iteration = next(i for i in self.store.list_iterations(task_id) if i.iteration_number == number)
                if run.iteration.completed_at is not None:  # resumed: reopen the iteration that was cut short
                    assert run.iteration.iteration_id is not None
                    reopened: dict[str, str | None] = {"completed_at": None, "verification_status": "pending"}
                    if begin == "implement":
                        reopened["implementation_status"] = "pending"
                    self.store.update_iteration(run.iteration.iteration_id, **reopened)
            iteration_id = run.iteration.iteration_id
            assert iteration_id is not None and run.plan is not None
            idir = reports.iteration_dir(run.task_dir, number)

            if begin == "implement":
                self._enter(run, TaskStatus.IMPLEMENTING)
                run.role = AgentRole.IMPLEMENTER
                try:
                    claims = self.implementer.implement(
                        run.task, run.plan, run.feedback, run.context, self._impl_route(run),
                        run.worktree, iteration_id, idir / "implementation.log",
                    )  # fmt: skip
                except AgentOutputError as err:
                    decision = controller.after_error(number, AgentRole.IMPLEMENTER, err)
                    if decision.action is not Action.ITERATE:
                        raise
                    run.feedback = Feedback(
                        summary="Your previous reply was not valid output for the required schema.",
                        items=[FeedbackItem(problem=str(err), suggestion="Check the worktree state, finish the work, and end with ONLY the required JSON object.")],
                    )  # fmt: skip
                    self.store.update_iteration(
                        iteration_id, implementation_status="malformed_output", verification_status="skipped",
                        feedback=run.feedback.model_dump_json(), completed_at=utcnow(),
                    )  # fmt: skip
                    run.failures.append(_MALFORMED)
                    self.store.transition(task_id, TaskStatus.ITERATING, decision.reason)
                    begin = "new_iteration"
                    continue
                reports.write_model(idir / "implementation.json", claims)
                assert run.report is not None and run.task.base_sha
                outside = files_outside_scope(git.snapshot(run.worktree, run.task.base_sha).files_changed, run.report.files_in_scope)
                if outside or claims.scope_change:  # the approved plan no longer covers this work: a human decides
                    self._request_scope(run, iteration_id, number, outside, claims.scope_change)
                    return
                self.store.update_iteration(iteration_id, implementation_status="completed")
                begin = "verify"

            self._enter(run, TaskStatus.VERIFYING)
            report = self._verify(run, iteration_id, idir)
            self._enter(run, TaskStatus.EVALUATING)
            evaluation = evaluate(self.cfg.evaluation, run.task.acceptance_criteria, report)
            reports.write_model(idir / "evaluation.json", evaluation)
            required_ok = all(c.status is RunStatus.SUCCEEDED for c in report.checks if c.required)
            self.store.update_iteration(
                iteration_id, verification_status="passed" if required_ok else "failed",
                evaluation_score=evaluation.total_score, feedback=evaluation.feedback.model_dump_json(), completed_at=utcnow(),
            )  # fmt: skip

            decision = controller.after_evaluation(number, evaluation)
            if decision.action is Action.AWAIT_APPROVAL:
                run.task = self.store.transition(
                    task_id, TaskStatus.AWAITING_APPROVAL, decision.reason, approval_status=ApprovalStatus.PENDING
                )
                return
            if decision.action is Action.STOP:
                self._stop(run, decision)
                return
            run.failures.append(self._signature_of(report, evaluation))
            run.feedback = evaluation.feedback
            run.task = self.store.transition(task_id, TaskStatus.ITERATING, decision.reason)
            begin = "new_iteration"

    def _verify(self, run: _Run, iteration_id: int, idir: Path) -> VerificationReport:
        task = run.task
        assert task.base_sha
        self.store.delete_verifications(iteration_id)  # makes a post-recovery re-run idempotent
        run.role = None  # deterministic checks: any failure here is not an agent's
        checks = run_checks(self.cfg.verification, run.worktree, idir)
        snapshot = git.snapshot(run.worktree, task.base_sha)
        for c in checks:
            self.store.add_verification(
                VerificationResult(task_id=task.task_id, iteration_id=iteration_id, check_name=c.name, status=c.status,
                                   exit_code=c.exit_code, output_reference=c.output_path)  # fmt: skip
            )
        timed_out = [c.name for c in checks if c.required and c.status is RunStatus.TIMED_OUT]
        if timed_out:
            reports.write_model(idir / "verification.json", VerificationReport(checks=checks, git=snapshot, review_error="skipped: a required check timed out"))
            self.store.update_iteration(iteration_id, verification_status="timeout", completed_at=utcnow())
            raise CheckTimeout(f"required verification check(s) timed out: {', '.join(timed_out)}. Raise the timeout or fix the hang, then `resume`.")
        run.role = AgentRole.VERIFIER
        claims = reports.load_model(idir / "implementation.json", ImplementationReport)
        try:
            review = self.verifier.review(
                task, claims, checks, snapshot, route_verifier(self.cfg.routing, self._impl_route(run)),
                run.worktree, iteration_id, idir / "verification.log",
            )  # fmt: skip
        except AutoMateError as exc:  # keep the deterministic results even though the review failed
            reports.write_model(idir / "verification.json", VerificationReport(checks=checks, git=snapshot, review_error=str(exc)))
            raise
        report = VerificationReport(checks=checks, git=snapshot, review=review)
        reports.write_model(idir / "verification.json", report)
        return report

    # --------------------------------------------------------- stop / errors

    def _handle_error(self, run: _Run, exc: BaseException) -> None:
        decision = LoopController(run.task.maximum_iterations).after_error(run.task.current_iteration, run.role, exc)
        log.error("task stopped: %s", decision.reason, extra={"task_id": run.task.task_id, "failure_class": str(decision.failure_class)})
        self._stop(run, decision)
        if isinstance(exc, KeyboardInterrupt) or decision.failure_class is FailureClass.INTERNAL:
            raise exc  # Ctrl-C keeps its meaning, and real bugs are never hidden

    def _stop(self, run: _Run, decision: Decision) -> None:
        task_id = run.task.task_id
        fc = decision.failure_class or FailureClass.INTERNAL
        current = self.store.get_task(task_id)
        if current.status.terminal:
            return
        self.store.interrupt_running_executions(task_id)
        it = next((i for i in self.store.list_iterations(task_id) if i.iteration_number == current.current_iteration), None)
        if it is not None and it.iteration_id is not None and it.completed_at is None:
            state = "interrupted" if fc in (FailureClass.INTERRUPTED, FailureClass.USER_CANCELLATION) else "failed"
            phase = "implementation_status" if run.role is AgentRole.IMPLEMENTER else "verification_status"
            self.store.update_iteration(it.iteration_id, completed_at=utcnow(), **{phase: state})
        target = TaskStatus.CANCELLED if fc is FailureClass.USER_CANCELLATION else TaskStatus.FAILED
        run.task = self.store.transition(
            task_id, target, decision.reason, failure_class=fc.value, failure_reason=decision.reason,
            final_result=self._final_result(current, target),
        )  # fmt: skip

    # -------------------------------------------------------- the plan gate

    def _approved_report(self, task: Task) -> InvestigationReport:
        """The investigation a human approved, re-checked against its hash. Implementation never starts without it."""
        if task.plan_approved_at is None or task.plan_version is None or task.plan_hash is None:
            raise ConfigError(
                f"task {task.task_id} has no approved plan (it predates plan approval, or approval was withdrawn); "
                "start a new task, or approve its plan with `auto-mate plan approve`"
            )
        path = reports.investigation_json(self._task_dir(task.task_id), task.plan_version)
        if not path.exists() or file_hash(path) != task.plan_hash:
            raise ConfigError(f"the approved investigation of task {task.task_id} changed on disk after it was approved; refusing to implement")
        return InvestigationReport.model_validate_json(path.read_text())

    def _proposed(self, task: Task) -> tuple[InvestigationReport, Path]:
        """The investigation awaiting a decision, checked against the hash recorded when it was proposed."""
        if task.status is not TaskStatus.AWAITING_PLAN_APPROVAL or task.plan_version is None or task.plan_hash is None:
            raise InvalidTransition(f"task {task.task_id} is {task.status.value}; there is no plan waiting for a decision")
        path = reports.investigation_json(self._task_dir(task.task_id), task.plan_version)
        if not path.exists() or file_hash(path) != task.plan_hash:
            raise ConfigError(f"the investigation of task {task.task_id} changed on disk after it was proposed; run `plan revise` to produce a fresh one")
        return InvestigationReport.model_validate_json(path.read_text()), path

    def proposal(self, task_id: str) -> InvestigationReport:
        """The investigation waiting for a decision (hash-checked)."""
        return self._proposed(self.store.get_task(task_id))[0]

    def _gate_came_from(self, task_id: str) -> TaskStatus | None:
        return next((t.from_status for t in reversed(self.store.transitions(task_id)) if t.to_status is TaskStatus.AWAITING_PLAN_APPROVAL), None)

    def scope_request(self, task_id: str) -> ScopeRequest | None:
        """What the implementer did beyond the approved plan, if that is why the task is waiting."""
        task = self.store.get_task(task_id)
        if task.status is not TaskStatus.AWAITING_PLAN_APPROVAL or self._gate_came_from(task_id) is not TaskStatus.IMPLEMENTING:
            return None
        return reports.load_model(self._task_dir(task_id) / "scope-request.json", ScopeRequest)

    def _request_scope(self, run: _Run, iteration_id: int, number: int, files: list[str], reasons: list[str]) -> None:
        request = ScopeRequest(iteration=number, files=files, reasons=reasons)
        reports.write_model(run.task_dir / "scope-request.json", request)
        self.store.update_iteration(iteration_id, implementation_status="scope_exceeded", verification_status="skipped")
        what = f"{len(files)} file(s) outside the approved scope" if files else "needs beyond the approved plan"
        run.task = self.store.transition(
            run.task.task_id, TaskStatus.AWAITING_PLAN_APPROVAL, f"iteration {number}: implementer reported {what}", plan_approved_at=None
        )  # approval is withdrawn: the approved plan no longer covers the work in the worktree

    def approve_plan(self, task_id: str, approver: Approver | None = None) -> Task:
        """A human approves exactly the investigation they were shown (by hash); then the loop runs in this process."""
        task = self.store.get_task(task_id)
        report, _ = self._proposed(task)
        assert task.plan_version is not None
        came_from = self._gate_came_from(task_id)
        fields: dict[str, object] = {}
        criteria = task.acceptance_criteria
        if not criteria:  # the planner's proposed criteria become binding only now, because a human approved them
            try:
                criteria = Task.model_validate({**task.model_dump(), "acceptance_criteria": report.plan.acceptance_criteria}).acceptance_criteria
            except ValidationError as exc:
                raise ConfigError("the proposed acceptance criteria are invalid: " + "; ".join(e["msg"] for e in exc.errors()) + "; use `plan revise`") from exc
            fields["acceptance_criteria"] = criteria
        begin = "new_iteration" if task.current_iteration == 0 else "implement"
        if came_from is TaskStatus.IMPLEMENTING:
            request = self.scope_request(task_id)
            if request is None or not request.files:
                raise InvalidTransition(
                    "the implementer reported needs beyond the approved plan but changed no files outside it: nothing to extend. "
                    "Use `auto-mate plan revise --feedback ...` to re-plan, or `plan reject`."
                )
            report = extended(report, request.files)  # a new version: the human is approving a larger scope
            version = task.plan_version + 1
            path = reports.write_investigation(self._task_dir(task_id), version, report, task)
            fields.update(plan_version=version, plan_hash=file_hash(path))
            begin = "verify"  # the work is already in the worktree
            iteration = next(i for i in self.store.list_iterations(task_id) if i.iteration_number == request.iteration)
            assert iteration.iteration_id is not None
            self.store.update_iteration(iteration.iteration_id, implementation_status="completed", verification_status="pending")
        approved_plan = report.plan.model_copy(update={"acceptance_criteria": criteria})
        reports.write_model(self._task_dir(task_id) / "plan.json", approved_plan)
        self.store.update_task(task_id, plan_approved_at=utcnow(), **fields)
        approved = self.store.get_task(task_id)
        self._record(task_id, "plan_approved", f"plan v{approved.plan_version} sha256:{(approved.plan_hash or '')[:16]}" + ("; scope extension" if came_from is TaskStatus.IMPLEMENTING else ""), approver)
        return self._drive(approved, begin)

    def reject_plan(self, task_id: str, reason: str, approver: Approver | None = None) -> Task:
        task = self.store.get_task(task_id)
        self._proposed(task)
        why = f"plan rejected by human: {reason}"
        task = self.store.transition(
            task_id, TaskStatus.CANCELLED, why, failure_class=FailureClass.USER_CANCELLATION.value, failure_reason=why,
            final_result=self._final_result(task, TaskStatus.CANCELLED),
        )  # fmt: skip
        self._record(task_id, "plan_rejected", reason, approver)
        self.write_reports(task_id)
        return task

    def revise_plan(self, task_id: str, feedback: str, approver: Approver | None = None) -> Task:
        """Ask the planner to investigate again with the human's feedback; ends at the gate again, as a new version."""
        feedback = feedback.strip()
        if not 1 <= len(feedback) <= 2000:
            raise ConfigError("revision feedback must be between 1 and 2000 characters")
        task = self.store.get_task(task_id)
        self._proposed(task)
        note = f"The human reviewing your report asks for this change:\n{feedback}"
        request = self.scope_request(task_id)
        if request is not None:
            note += (
                f"\n\nAlso: while implementing, the implementer changed these files outside the approved scope: {request.files or 'none'} "
                f"and reported: {request.reasons or 'nothing further'}. The worktree holds that in-progress work; describe and cite the ORIGINAL "
                f"code at commit {task.base_sha} (read it with `git show {task.base_sha}:<path>`), and plan to include what is genuinely needed."
            )
        self._record(task_id, "plan_revised", feedback, approver)
        return self._drive(task, "plan", revision=note)

    # ------------------------------------------------------- human decisions

    def approve(self, task_id: str, *, commit: bool = False, message: str | None = None, approver: Approver | None = None) -> Task:
        task = self.store.get_task(task_id)
        if task.status is not TaskStatus.AWAITING_APPROVAL:
            raise InvalidTransition(f"task {task_id} is {task.status.value}; only a task awaiting approval can be approved")
        sha = None
        if commit:
            assert task.branch and task.worktree_path
            default = f"{task.task_description.splitlines()[0][:72]}\n\nAuto-Mate-Task: {task_id}"
            with self._git_lock():
                sha = git.commit_all(Path(task.repository_path), Path(task.worktree_path), task.branch, message or default)
        task = self.store.transition(
            task_id, TaskStatus.COMPLETED, "approved by human", approval_status=ApprovalStatus.APPROVED,
            committed_sha=sha, final_result=self._final_result(task, TaskStatus.COMPLETED),
        )  # fmt: skip
        self._record(task_id, "result_approved", f"result after iteration {task.current_iteration}; plan v{task.plan_version} sha256:{(task.plan_hash or '')[:16]}; " + (f"committed {sha[:10]}" if sha else "not committed"), approver)
        self.write_reports(task_id)
        return task

    def reject(self, task_id: str, reason: str, approver: Approver | None = None) -> Task:
        task = self.store.get_task(task_id)
        if task.status is not TaskStatus.AWAITING_APPROVAL:
            raise InvalidTransition(f"task {task_id} is {task.status.value}; only a task awaiting approval can be rejected")
        task = self.store.transition(
            task_id, TaskStatus.CANCELLED, f"rejected by human: {reason}", approval_status=ApprovalStatus.REJECTED,
            failure_class=FailureClass.USER_CANCELLATION.value, failure_reason=f"rejected by human: {reason}",
            final_result=self._final_result(task, TaskStatus.CANCELLED),
        )  # fmt: skip
        self._record(task_id, "result_rejected", reason, approver)
        self.write_reports(task_id)
        return task

    def cancel(self, task_id: str, wait_seconds: float = 20.0) -> Task:
        task = self.store.get_task(task_id)
        if task.status.terminal:
            raise InvalidTransition(f"task {task_id} already finished ({task.status.value})")
        if is_locked(self._lock_path(task_id)):
            if not task.pid:
                raise AutoMateError("task is running but its pid is unknown; interrupt it from its own terminal")
            os.kill(task.pid, signal.SIGTERM)  # the running process stops its agent and records CANCELLED itself
            deadline = time.monotonic() + wait_seconds
            while is_locked(self._lock_path(task_id)) and time.monotonic() < deadline:
                time.sleep(0.2)
            task = self.store.get_task(task_id)
            if not task.status.terminal:
                raise AutoMateError("cancel signal sent but the task is still shutting down; check `task show` shortly")
            return task
        self.store.interrupt_running_executions(task_id)
        task = self.store.transition(
            task_id, TaskStatus.CANCELLED, "cancelled by user", failure_class=FailureClass.USER_CANCELLATION.value,
            failure_reason="cancelled by user", final_result=self._final_result(task, TaskStatus.CANCELLED),
        )  # fmt: skip
        self.write_reports(task_id)
        return task

    def clean(self, task_id: str, *, force: bool = False) -> bool:
        """Remove the worktree (and the branch unless it holds commits). Returns True if the branch was deleted."""
        task = self.store.get_task(task_id)
        if not task.status.terminal:
            raise InvalidTransition(f"task {task_id} is {task.status.value}; cancel it or let it finish before cleaning")
        assert task.branch and task.worktree_path and task.base_sha
        with self._git_lock():
            return git.remove_worktree(Path(task.repository_path), Path(task.worktree_path), task.branch, task.base_sha, force=force)

    # -------------------------------------------------------------- recovery

    def recover_interrupted(self) -> list[Task]:
        """Active tasks whose process is gone (no task lock held) are marked interrupted, never restarted."""
        recovered = []
        for task in self.store.list_tasks([s for s in TaskStatus if s.active]):
            if is_locked(self._lock_path(task.task_id)):
                continue
            self.store.interrupt_running_executions(task.task_id)
            reason = f"interrupted: no live process was running this task (it was {task.status.value})"
            recovered.append(
                self.store.transition(
                    task.task_id, TaskStatus.FAILED, reason, failure_class=FailureClass.INTERRUPTED.value, failure_reason=reason,
                    final_result=self._final_result(task, TaskStatus.FAILED),
                )  # fmt: skip
            )
            self.write_reports(task.task_id)
        return recovered

    def inspect_for_resume(self, task_id: str) -> ResumeInfo:
        task = self.store.get_task(task_id)
        if task.status is not TaskStatus.FAILED:
            raise InvalidTransition(f"task {task_id} is {task.status.value}; only a FAILED task can be resumed")
        if FailureClass(task.failure_class or "internal") not in RESUMABLE:
            raise InvalidTransition(f"task {task_id} failed with {task.failure_class!r}, which is not resumable; start a new task")
        worktree = Path(task.worktree_path or "")
        if not worktree.exists():
            raise IsolationError(f"worktree {worktree} is gone; cannot resume safely")
        phase = next((t.from_status for t in reversed(self.store.transitions(task_id)) if t.to_status is TaskStatus.FAILED), None)
        if phase not in _PHASE_BEGIN:
            raise InvalidTransition(f"cannot tell which phase task {task_id} was in; start a new task")
        assert task.base_sha
        return ResumeInfo(
            task_id=task_id, interrupted_phase=phase, iteration=task.current_iteration, failure_class=task.failure_class,
            failure_reason=task.failure_reason, git=git.snapshot(worktree, task.base_sha),
            recent_executions=self.store.list_executions(task_id)[-3:],
        )  # fmt: skip

    def resume(self, task_id: str) -> Task:
        """Explicit recovery. Always inspects repository and execution state first; the caller shows
        ``inspect_for_resume`` to the human and only calls this after they agree."""
        info = self.inspect_for_resume(task_id)
        return self._drive(self.store.get_task(task_id), _PHASE_BEGIN[info.interrupted_phase], resuming=True)
