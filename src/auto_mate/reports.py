"""Per-task report directory: task.json, plan.json, iterations/iteration-N/*, final-report.md.

Everything written here passes through redaction. Large raw logs are separate files that the
database only references.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from auto_mate.evaluation import failed_tests
from auto_mate.models import (
    AgentExecution,
    Approval,
    Evaluation,
    Evidence,
    ImplementationReport,
    InvestigationReport,
    Iteration,
    Plan,
    RunStatus,
    Task,
    TaskStatus,
    VerificationReport,
)
from auto_mate.investigation import count_citations
from auto_mate.redact import redact
from auto_mate.textsafe import strip_control


def iteration_dir(task_dir: Path, number: int) -> Path:
    return task_dir / "iterations" / f"iteration-{number}"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(strip_control(redact(text)))  # agent/repo text must not be able to spoof what a terminal shows


def write_model(path: Path, model: BaseModel) -> None:
    _write(path, model.model_dump_json(indent=2))


def investigation_json(task_dir: Path, version: int) -> Path:
    return task_dir / f"investigation-v{version}.json"


def investigation_md(task_dir: Path, version: int) -> Path:
    return task_dir / f"investigation-v{version}.md"


def write_investigation(task_dir: Path, version: int, report: InvestigationReport, task: Task) -> Path:
    """Versioned artifacts: JSON (hashed, drives the run) and Markdown (what the human reads). Returns the JSON path."""
    write_model(investigation_json(task_dir, version), report)
    _write(investigation_md(task_dir, version), render_investigation(task, version, report))
    return investigation_json(task_dir, version)


def write_task(task_dir: Path, task: Task) -> None:
    write_model(task_dir / "task.json", task)


M = TypeVar("M", bound=BaseModel)


def load_model(path: Path, cls: type[M]) -> M | None:
    return cls.model_validate_json(path.read_text()) if path.exists() else None


@dataclass
class IterationView:
    iteration: Iteration
    claims: ImplementationReport | None
    verification: VerificationReport | None
    evaluation: Evaluation | None


def load_iteration(task_dir: Path, iteration: Iteration) -> IterationView:
    d = iteration_dir(task_dir, iteration.iteration_number)
    return IterationView(
        iteration,
        load_model(d / "implementation.json", ImplementationReport),
        load_model(d / "verification.json", VerificationReport),
        load_model(d / "evaluation.json", Evaluation),
    )


# ------------------------------------------------------------------ final report


def _table(header: list[str], rows: list[list[str]]) -> str:
    line = lambda cells: "| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in cells) + " |"  # noqa: E731
    return "\n".join([line(header), line(["---"] * len(header)), *(line(r) for r in rows)])


def _ev(e: Evidence) -> str:
    return f"`{e.path}:{e.lines}` \"{e.quote}\""


def _when(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else "-"


def render_investigation(task: Task, version: int, report: InvestigationReport) -> str:
    out = [f"# Investigation v{version}: {task.task_id}", "",
           f"- Request: {task.task_description.splitlines()[0]}", f"- Repository: `{task.repository_path}` at base `{task.base_sha}`",
           *([f"- Ticket: {task.ticket_id}"] if task.ticket_id else []),
           f"- Citations: {count_citations(report)}, each checked by the platform against the base commit (path, lines, quote)", ""]  # fmt: skip
    out += ["## Current behaviour (from the code)", ""]
    for o in report.current_behavior:
        out += [f"- {o.statement}", *(f"  - {_ev(e)}" for e in o.evidence)]
    out += ["", "## Discrepancies (documentation, comments or the request versus the code)", ""]
    if report.discrepancies:
        for d in report.discrepancies:
            out += [f"- **{'RELEVANT' if d.relevant_to_request else 'not relevant to this request'}.** Claimed: {d.claim}",
                    f"  - claim: {_ev(d.claim_evidence)}", f"  - actually: {d.actual}", *(f"  - {_ev(e)}" for e in d.actual_evidence)]  # fmt: skip
    else:
        out += ["_None reported._"]
    if report.plan.image_notes:
        out += ["", "## What the ticket images show (the planner's reading: compare it with the images)", ""]
        if task.ticket_id:
            out += [f"The images are listed by `auto-mate ticket show {task.ticket_id}`. The implementer cannot see them; it gets only this text.", ""]
        for n in report.plan.image_notes:
            out += [f"- `{n.file}`: {n.shows}", f"  - against the code: {n.against_code}"]
    out += ["", "## Impact", "", _table(["area", "impact", "why"], [[a.area, a.level.upper(), a.reason] for a in report.impact])]
    sec = report.security
    out += ["", "## Security assessment", "", f"- **Authorization:** {sec.authorization}", f"- **Input handling and injection:** {sec.input_handling}",
            f"- **Data and secrets:** {sec.data_and_secrets}", f"- **Other risks:** {sec.other_risks}"]  # fmt: skip
    plan = report.plan
    out += ["", "## Proposed changes", "", plan.summary, ""]
    out += [f"{n}. {st.description} _(complexity {st.complexity}; files: {', '.join(st.files) or 'n/a'})_" for n, st in enumerate(plan.steps, 1)]
    out += ["", f"Overall complexity: **{plan.overall_complexity}**", "", "## Acceptance criteria"
            + (" (binding once you approve)" if not task.acceptance_criteria else " (yours; binding)"), ""]
    out += [f"- {c}" for c in plan.acceptance_criteria]
    out += ["", "## Verification plan and regression risks", ""]
    out += [f"- verify: {v}" for v in plan.verification_requirements] + [f"- risk: {r}" for r in plan.regression_risks] or ["_None listed._"]
    out += ["", "## Files in scope (changes outside this list stop the run and need approval again)", ""]
    out += [f"- `{f}`" for f in report.files_in_scope]
    out += ["", "## Decision", "", f"Nothing has been changed yet. Review, then: `auto-mate plan approve {task.task_id}`, "
            f"`auto-mate plan revise {task.task_id} --feedback \"...\"`, or `auto-mate plan reject {task.task_id} --reason \"...\"`.", ""]  # fmt: skip
    return redact("\n".join(out))


def _approval_text(task: Task) -> str:
    match task.status:
        case TaskStatus.AWAITING_PLAN_APPROVAL:
            return (
                "**Investigation complete, waiting for human approval of the plan.** Nothing has been implemented, committed, merged or pushed.\n\n"
                f"Review: `auto-mate plan show {task.task_id}`, then `auto-mate plan approve {task.task_id}`."
            )
        case TaskStatus.AWAITING_APPROVAL:
            return (
                "**Verified, waiting for human approval.** Nothing has been committed, merged or pushed.\n\n"
                f"Review: `cd {task.worktree_path} && git diff {task.base_sha}`\n"
                f"Then: `auto-mate approve {task.task_id}` (optionally commits to branch `{task.branch}`) "
                f"or `auto-mate reject {task.task_id} --reason ...`."
            )
        case TaskStatus.COMPLETED:
            commit = f"Committed {task.committed_sha} on branch `{task.branch}`." if task.committed_sha else \
                f"Approved; changes left uncommitted in `{task.worktree_path}`."  # fmt: skip
            return f"**Approved by a human.** {commit} Nothing was merged or pushed; merging is up to you."
        case TaskStatus.CANCELLED:
            return f"**Not approved** ({task.approval_status.value}): {task.failure_reason or 'cancelled'}."
        case _:
            return f"**No approval requested.** Task is {task.status.value}: {task.failure_reason or 'see history'}."


def describe_origin(interactive: bool | None) -> str:
    return "" if interactive is None else " (from a terminal)" if interactive else " (NOT from a terminal: a script or another program ran the command)"


def _one_line(text: str) -> str:
    return " ".join(text.split())[:200]


def render_final_report(
    task: Task, plan: Plan | None, views: list[IterationView], executions: list[AgentExecution],
    investigation: InvestigationReport | None = None, approvals: list[Approval] | None = None,
) -> str:
    last = views[-1] if views else None
    ev = last.evaluation if last else None
    verification = last.verification if last else None
    out = [f"# Engineering report: {task.task_id}", ""]
    out += [f"- Status: **{task.status.value}**" + (f" ({task.failure_class}: {task.failure_reason})" if task.failure_reason and task.status is TaskStatus.FAILED else ""),
            f"- Repository: `{task.repository_path}`", f"- Branch: `{task.branch}` (base `{task.base_sha}`)",
            f"- Iterations: {task.current_iteration} of {task.maximum_iterations}",
            *([f"- Ticket: {task.ticket_id}"] if task.ticket_id else []), ""]  # fmt: skip

    out += ["## Original requirement", "", task.task_description, "", "Acceptance criteria:"]
    out += [f"- {c}" for c in task.acceptance_criteria] or ["- (none)"]

    out += ["", "## Investigation and plan approval", ""]
    if task.plan_version and investigation:
        state = f"approved {_when(task.plan_approved_at)}" if task.plan_approved_at else "**not approved**"
        out += [f"- Version {task.plan_version} ({state}); content hash `{(task.plan_hash or '')[:16]}`",
                f"- {count_citations(investigation)} citations checked against the base commit; {len(investigation.files_in_scope)} files in approved scope",
                f"- Revisions or scope extensions: {task.plan_version - 1}", f"- Full report: `investigation-v{task.plan_version}.md`"]  # fmt: skip
    else:
        out += ["_No investigation was recorded (the task predates plan approval or failed before one existed)._"]
    out += ["", "## Human decisions", ""]
    out += [f"- {_when(a.at)}: {a.decision.replace('_', ' ')} by {a.approver}{describe_origin(a.interactive)}: {_one_line(a.detail)}" for a in approvals or []]
    out += [] if approvals else ["_None recorded (none yet, or the task predates the record)._"]
    out += ["", "## Implementation summary", ""]
    out += [last.claims.summary if last and last.claims else "_No implementation report was produced._"]
    if plan:
        out += ["", f"Plan: {plan.summary}"]

    files = verification.git.files_changed if verification else []
    out += ["", "## Files changed", ""] + ([f"- `{f}`" for f in files] or ["_None._"])
    if verification and verification.git.diff_stat:
        out += ["", "```", verification.git.diff_stat, "```"]

    out += ["", "## Iteration history", ""]
    rows = [[str(v.iteration.iteration_number), v.iteration.implementation_status, v.iteration.verification_status,
             f"{v.iteration.evaluation_score:.0f}" if v.iteration.evaluation_score is not None else "-",
             ", ".join(g.name for g in v.evaluation.gates if not g.passed) or "-" if v.evaluation else "-"] for v in views]  # fmt: skip
    out += [_table(["#", "implementation", "verification", "score", "failed gates"], rows) if rows else "_No iterations ran._"]

    out += ["", "## Tests executed (latest verification)", ""]
    checks = verification.checks if verification else []
    out += [_table(["check", "kind", "required", "status", "exit", "seconds"],
                   [[c.name, c.kind, "yes" if c.required else "no", c.status.value, str(c.exit_code), f"{c.duration_seconds:.1f}"] for c in checks])
            if checks else "_No checks ran._"]  # fmt: skip
    passed = [c for c in checks if c.status is RunStatus.SUCCEEDED]
    failed = [c for c in checks if c.status is not RunStatus.SUCCEEDED]
    out += ["", f"Checks passed: {len(passed)}. Checks failed: {len(failed)}."]
    for c in failed:
        ids = failed_tests(c.output_tail)
        out += [f"- `{c.name}` {c.status.value}" + (": " + ", ".join(f"`{i}`" for i, _ in ids[:10]) if ids else "")]

    out += ["", "## Evaluation", ""]
    if ev:
        out += [f"Total score: **{ev.total_score:.1f}** / 100 (recommendation: {ev.recommendation})", ""]
        out += [_table(["criterion", "score", "source"], [[k, f"{v:.0f}", ev.score_sources[k]] for k, v in ev.criterion_scores.items()]), ""]
        out += [_table(["mandatory gate", "result", "detail"], [[g.name, "PASS" if g.passed else "FAIL", g.detail] for g in ev.gates])]
    else:
        out += ["_No evaluation was produced._"]

    out += ["", "## Critical findings", ""]
    out += [f"- {f.message}" + (f" (`{f.file}`)" if f.file else "") for f in (ev.critical_findings if ev else [])] or ["_None._"]

    out += ["", "## Remaining limitations", ""]
    limits = [f"Implementer left unresolved: {u}" for u in (last.claims.unresolved if last and last.claims else [])]
    limits += [f"Non-critical finding: {f.message}" for f in (ev.non_critical_findings if ev else [])]
    limits += [f"Optional check {c.name} {c.status.value}" for c in failed if not c.required]
    limits += ["The verifier agent reviews statically and cannot run tests itself; test results come from the platform's own check runs."]
    out += [f"- {x}" for x in limits]

    out += ["", "## Agent invocations", ""]
    out += [_table(["role", "tier", "model", "effort", "status", "cost (est. USD)", "routing reason"],
                   [[e.agent_role.value, e.tier or "-", e.model or "-", e.effort or "-", e.execution_status.value,
                     f"{e.cost_usd:.3f}" if e.cost_usd is not None else "-", e.routing_reason or "-"] for e in executions])
            if executions else "_None._"]  # fmt: skip

    out += ["", "## Human approval", "", _approval_text(task), ""]
    return redact("\n".join(out))


def write_final_report(task_dir: Path, text: str) -> Path:
    path = task_dir / "final-report.md"
    _write(path, text)
    return path
