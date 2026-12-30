"""Typer CLI. Thin: parses input, confirms with the human, calls the orchestrator, prints results."""

from __future__ import annotations

import functools
import json
import os
import pwd
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, NoReturn, TypeVar

import typer

from auto_mate import git, reports
from auto_mate.config import Config, load_config
from auto_mate.doctor import run_doctor
from auto_mate.errors import ConfigError, AutoMateError, NotFoundError
from auto_mate.executors.base import Executor
from auto_mate.executors.claude import ClaudeCodeExecutor
from auto_mate.home import ENV_HOME, Home, Project
from auto_mate.locks import is_locked
from auto_mate.models import AgentExecution, AgentRole, Approver, Task, TaskStatus
from auto_mate.orchestrator import Orchestrator
from auto_mate.session import Session, open_session
from auto_mate.smoke import run_smoke
from auto_mate.plane import PlaneClient, publish
from auto_mate.skills import install_skill
from auto_mate.stats import Tally, clock, compact, summarize
from auto_mate.store import Store
from auto_mate.textsafe import strip_control
from auto_mate.tickets import TicketDraft, TicketStore, parse_draft, ticket_status

app = typer.Typer(
    help="Auto-Mate: a plan -> implement -> verify -> evaluate loop driven by Claude Code, with a human approval gate.",
    no_args_is_help=True,
    add_completion=False,
)
task_app = typer.Typer(help="Inspect tasks.", no_args_is_help=True)
project_app = typer.Typer(help="Manage registered projects (one per git repository).", no_args_is_help=True)
plan_app = typer.Typer(help="Review the investigation of a task and decide: approve, revise or reject. Nothing is implemented before you approve.", no_args_is_help=True)
ticket_app = typer.Typer(help="Tickets: validated feature/bug requests the loop can run (see /build-fix-refactor-chore).", no_args_is_help=True)
app.add_typer(task_app, name="task")
app.add_typer(project_app, name="project")
app.add_typer(plan_app, name="plan")
app.add_typer(ticket_app, name="ticket")

RepoOpt = Annotated[Path | None, typer.Option("--repo", "-r", help="Path inside the target git repository (default: current directory).")]
YesOpt = Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")]

_STATUS_COLOR = {
    TaskStatus.COMPLETED: typer.colors.GREEN, TaskStatus.AWAITING_APPROVAL: typer.colors.YELLOW, TaskStatus.AWAITING_PLAN_APPROVAL: typer.colors.YELLOW,
    TaskStatus.FAILED: typer.colors.RED, TaskStatus.CANCELLED: typer.colors.MAGENTA,
}  # fmt: skip


def make_executor(cfg: Config) -> Executor:
    """The single place an execution engine is chosen (tests replace it)."""
    return ClaudeCodeExecutor(cfg.claude, cfg.routing)


# ------------------------------------------------------------------ plumbing


F = TypeVar("F", bound=Callable[..., Any])


def guarded(fn: F) -> F:
    """Turn platform errors into one actionable line and a non-zero exit code."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except AutoMateError as exc:
            typer.secho(f"error: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from exc

    return wrapper  # type: ignore[return-value]


@app.callback()
def main(
    ctx: typer.Context,
    home: Annotated[Path | None, typer.Option("--home", envvar=ENV_HOME, help="Platform home (default: ~/.auto-mate).")] = None,
) -> None:
    ctx.obj = Home(home)


def _home(ctx: typer.Context) -> Home:
    return ctx.obj


def _open(ctx: typer.Context, repo: Path | None) -> Session:
    session = open_session(_home(ctx), repo or Path.cwd())
    if session.newly_registered:
        typer.echo(f"Registered project {session.project.slug} for {session.repo}")
    return session


def _find_session(ctx: typer.Context, repo: Path | None, has: Callable[[Project], bool], missing: str) -> Session:
    """Open the project that owns something: the given/current repo first, then every registered project."""
    home = _home(ctx)
    try:
        session: Session | None = open_session(home, repo or Path.cwd(), register=False)
    except AutoMateError:
        if repo is not None:
            raise
        session = None
    if session is not None:
        if has(session.project):
            return session
        session.close()
    for project in home.projects():
        if has(project):
            return open_session(home, project.repo_path, register=False)
    raise NotFoundError(missing)


def _has_task(task_id: str) -> Callable[[Project], bool]:
    def has(project: Project) -> bool:
        if not project.db_path.exists():
            return False
        store = Store(project.db_path)
        try:
            store.get_task(task_id)
            return True
        except NotFoundError:
            return False
        finally:
            store.close()

    return has


def _open_for_task(ctx: typer.Context, task_id: str, repo: Path | None) -> Session:
    return _find_session(ctx, repo, _has_task(task_id), f"no task {task_id!r} found in any project; see `auto-mate history --all-projects`")


def _open_for_ticket(ctx: typer.Context, ticket_id: str, repo: Path | None) -> Session:
    return _find_session(ctx, repo, lambda p: TicketStore(p.tickets_dir).exists(ticket_id), f"no ticket {ticket_id!r} found in any project")


def _orchestrator(session: Session) -> Orchestrator:
    orch = Orchestrator(session, make_executor(session.cfg))
    for task in orch.recover_interrupted():
        typer.secho(f"note: task {task.task_id} was left running by a process that is gone; marked FAILED (interrupted).", fg=typer.colors.YELLOW)
    return orch


def _kb(size: int) -> str:
    return f"{size / 1024:.0f} KB" if size >= 1024 else f"{size} B"


def _usage_cells(e: AgentExecution) -> list[str]:
    if e.usage is None:
        return ["-", "-", "-"]
    t = e.usage.total()
    return [compact(t.input), compact(t.output), f"{compact(t.cache_read)}/{compact(t.cache_write)}"]


def _when(dt: Any) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S") if dt else "-"


def _status(status: TaskStatus) -> str:
    return typer.style(status.value, fg=_STATUS_COLOR.get(status))


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(cell: object) -> str:
    return _ANSI.sub("", str(cell))  # display width must ignore colour codes


def _table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [max(len(_plain(c)) for c in col) for col in zip(headers, *rows, strict=False)]
    def line(cells: list[str]) -> str:
        return "  ".join(str(c) + " " * (w - len(_plain(c))) for c, w in zip(cells, widths, strict=True)).rstrip()
    return "\n".join([line([typer.style(h, bold=True) for h in headers]), *(line(r) for r in rows)])


def _safe(text: object) -> str:
    """Text from an agent, a repository, a test run or a ticket is untrusted: no terminal control sequences."""
    return strip_control(str(text))


def _approver() -> Approver:
    """Who is making this decision. The name is the account the operating system reports, not the USER variable, which anyone can
    set. A decision is "interactive" only when a terminal is attached, so a script that calls this CLI says so in the record."""
    try:
        name = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        name = f"uid {os.getuid()}"
    return Approver(name=name, interactive=sys.stdin.isatty() and sys.stdout.isatty())


def _foreground(session: Session, task_id: str, call: Callable[[], Task]) -> NoReturn:
    """Run a step of the loop in this terminal; Ctrl-C leaves the task recorded as interrupted and resumable."""
    try:
        done = call()
    except KeyboardInterrupt:
        typer.secho(f"\nInterrupted. {task_id} is recorded as FAILED (interrupted); the worktree is kept.", fg=typer.colors.YELLOW)
        typer.echo(f"  inspect: auto-mate task show {task_id}\n  resume:  auto-mate resume {task_id}")
        raise typer.Exit(130) from None
    raise typer.Exit(_print_outcome(session, done))


def _print_outcome(session: Session, task: Task) -> int:
    report = session.project.task_dir(session.cfg, task.task_id) / "final-report.md"
    if task.status is TaskStatus.AWAITING_PLAN_APPROVAL:
        typer.secho(f"\nInvestigation ready. Task {task.task_id} is waiting for your decision (nothing has been implemented).", fg=typer.colors.YELLOW, bold=True)
        typer.echo(f"  review:  auto-mate plan show {task.task_id}")
        typer.echo(f"  accept:  auto-mate plan approve {task.task_id}")
        typer.echo(f"  change:  auto-mate plan revise {task.task_id} --feedback ...")
        typer.echo(f"  decline: auto-mate plan reject {task.task_id} --reason ...")
        code = 0
    elif task.status is TaskStatus.AWAITING_APPROVAL:
        typer.secho(f"\nVerified. Task {task.task_id} is waiting for your approval (nothing committed, merged or pushed).", fg=typer.colors.YELLOW, bold=True)
        typer.echo(f"  review:  cd {task.worktree_path} && git diff {task.base_sha}")
        typer.echo(f"  accept:  auto-mate approve {task.task_id}")
        typer.echo(f"  decline: auto-mate reject {task.task_id} --reason ...")
        code = 0
    elif task.status is TaskStatus.CANCELLED:
        typer.secho(f"\nTask {task.task_id} cancelled: {_safe(task.failure_reason)}", fg=typer.colors.MAGENTA, bold=True)
        code = 3
    else:
        typer.secho(f"\nTask {task.task_id} {task.status.value}: {_safe(task.failure_reason)}", fg=typer.colors.RED, bold=True)
        if task.failure_class in {"interrupted", "usage_limit", "timeout", "agent_execution", "configuration"}:
            typer.echo(f"  after fixing the cause: auto-mate resume {task.task_id}")
        code = 1
    typer.echo(f"  report:  {report}")
    return code


# ----------------------------------------------------------------- commands


@app.command()
@guarded
def init(ctx: typer.Context) -> None:
    """Create the platform home and a default config."""
    home = _home(ctx)
    created = home.init()
    typer.echo(f"{'Created' if created else 'Already initialised:'} {home.root}")
    typer.echo(f"Global config: {home.config_path}")
    typer.echo("Next: `auto-mate doctor --repo PATH`, then configure verification checks for the project "
               "(see examples/python.yaml and docs/configuration.md).")  # fmt: skip


@app.command()
@guarded
def doctor(ctx: typer.Context, repo: RepoOpt = None) -> None:
    """Check prerequisites: Python, git, Claude Code CLI and login, config, and (with --repo) the repository."""
    results = run_doctor(_home(ctx), repo)
    marks = {"ok": typer.style("ok  ", fg=typer.colors.GREEN), "warn": typer.style("warn", fg=typer.colors.YELLOW), "fail": typer.style("FAIL", fg=typer.colors.RED)}
    for r in results:
        typer.echo(f"[{marks[r.status]}] {r.name}: {r.detail}")
    if any(r.status == "fail" for r in results):
        raise typer.Exit(1)


@app.command()
@guarded
def run(
    ctx: typer.Context,
    task: Annotated[str | None, typer.Option("--task", "-t", help="What to build or fix, in plain language.")] = None,
    ticket: Annotated[str | None, typer.Option("--ticket", help="Run a ticket from `ticket create`: its acceptance criteria are binding. Replaces --task/--criterion.")] = None,
    repo: RepoOpt = None,
    criterion: Annotated[list[str] | None, typer.Option("--criterion", "-c", help="An acceptance criterion (repeatable). If none: the planner proposes some, and they become binding only when you approve the plan.")] = None,
    max_iterations: Annotated[int | None, typer.Option(help="Override the iteration limit for this task.")] = None,
    model: Annotated[str | None, typer.Option(help="Pin a model alias for every invocation (bypasses routing).")] = None,
    effort: Annotated[str | None, typer.Option(help="Pin an effort level: low, medium, high, xhigh, max.")] = None,
) -> None:
    """Start a task in an isolated git worktree: investigate the code and stop for your approval of the plan. Nothing is implemented before you approve."""
    if ticket and (task or criterion):
        raise ConfigError("--ticket supplies the description and acceptance criteria; drop --task/--criterion (edit the ticket instead)")
    if not ticket and not task:
        raise ConfigError("give --task TEXT, or --ticket ID for a ticket made with /build-fix-refactor-chore")
    session = _open(ctx, repo)
    description, criteria, ticket_id = task or "", criterion or [], None
    if ticket:  # only this project's tickets: `run` changes this repository, so it never guesses another one
        found = TicketStore(session.project.tickets_dir).get(ticket)
        description, criteria, ticket_id = found.task_description(), found.acceptance_criteria, found.ticket_id
    orch = _orchestrator(session)
    created = orch.create_task(description, criteria, max_iterations=max_iterations, pinned_model=model, pinned_effort=effort, ticket_id=ticket_id)
    typer.echo(f"Task {created.task_id} on branch {created.branch}\nWorktree: {created.worktree_path}")
    if ticket_id:
        typer.echo(f"Ticket: {ticket_id} ({len(criteria)} binding acceptance criteria)")
    _foreground(session, created.task_id, lambda: orch.run(created.task_id))


@task_app.command("show")
@guarded
def task_show(ctx: typer.Context, task_id: str, repo: RepoOpt = None) -> None:
    """Show a task: state, timeline, iterations and agent invocations."""
    session = _open_for_task(ctx, task_id, repo)
    orch = _orchestrator(session)
    t = session.store.get_task(task_id)
    typer.echo(f"Task {t.task_id}  [{_status(t.status)}]  project {session.project.slug}")
    typer.echo(f"  requirement: {_safe(t.task_description)}")
    for c in t.acceptance_criteria:
        typer.echo(f"    - {_safe(c)}")
    typer.echo(f"  branch {t.branch}  base {t.base_sha}\n  worktree {t.worktree_path}")
    if t.ticket_id:
        typer.echo(f"  ticket: {t.ticket_id}")
    typer.echo(f"  iteration {t.current_iteration}/{t.maximum_iterations}  approval: {t.approval_status.value}  created {_when(t.created_at)}")
    if t.failure_reason:
        typer.echo(f"  {t.failure_class}: {_safe(t.failure_reason)}")
    decisions = session.store.list_approvals(task_id)
    if decisions:
        typer.echo("\nHuman decisions:\n" + _table(["when", "decision", "by", "detail"],
            [[_when(a.at), a.decision.replace("_", " "), _safe(a.approver) + reports.describe_origin(a.interactive), _safe(" ".join(a.detail.split())[:80])] for a in decisions]))  # fmt: skip
    typer.echo("\nTimeline:")
    for tr in session.store.transitions(task_id):
        typer.echo(f"  {_when(tr.at)}  {tr.from_status.value if tr.from_status else '-':<18} -> {tr.to_status.value:<18} {_safe(tr.reason or '')}")
    its = session.store.list_iterations(task_id)
    if its:
        typer.echo("\nIterations:\n" + _table(["#", "implementation", "verification", "score", "completed"],
            [[str(i.iteration_number), i.implementation_status, i.verification_status, f"{i.evaluation_score:.0f}" if i.evaluation_score is not None else "-", _when(i.completed_at)] for i in its]))  # fmt: skip
    ex = session.store.list_executions(task_id)
    if ex:
        typer.echo("\nAgent invocations:\n" + _table(["role", "tier", "model", "effort", "status", "exit", "in", "out", "cache r/w", "cost~$", "why"],
            [[e.agent_role.value + (" (repair)" if e.attempt > 1 else ""), e.tier or "-", e.model or "-", e.effort or "-", e.execution_status.value, str(e.exit_code), *_usage_cells(e), f"{e.cost_usd:.3f}" if e.cost_usd is not None else "-", e.routing_reason or "-"] for e in ex]))  # fmt: skip
    typer.echo(f"\nReport: {orch.write_reports(task_id)}")


@task_app.command("iteration")
@guarded
def task_iteration(ctx: typer.Context, task_id: str, number: int, repo: RepoOpt = None) -> None:
    """Show one iteration in detail: checks, review, scores, gates and the feedback it produced."""
    session = _open_for_task(ctx, task_id, repo)
    it = next((i for i in session.store.list_iterations(task_id) if i.iteration_number == number), None)
    if it is None:
        raise NotFoundError(f"task {task_id} has no iteration {number}")
    view = reports.load_iteration(session.project.task_dir(session.cfg, task_id), it)
    typer.echo(f"Iteration {number}: implementation={it.implementation_status} verification={it.verification_status} score={it.evaluation_score}")
    if view.claims:
        typer.echo(f"\nImplementer claims (unverified): {_safe(view.claims.summary)}")
    if view.verification:
        typer.echo("\nChecks:\n" + _table(["check", "kind", "required", "status", "exit", "log"],
            [[c.name, c.kind, "yes" if c.required else "no", c.status.value, str(c.exit_code), c.output_path or "-"] for c in view.verification.checks]))  # fmt: skip
        if view.verification.review:
            typer.echo(f"\nVerifier: {_safe(view.verification.review.summary)}")
        elif view.verification.review_error:
            typer.echo(f"\nVerifier review unavailable: {_safe(view.verification.review_error)}")
    if view.evaluation:
        ev = view.evaluation
        typer.echo(f"\nScore {ev.total_score:.1f} -> {ev.recommendation}")
        typer.echo(_table(["criterion", "score", "source"], [[k, f"{v:.0f}", ev.score_sources[k]] for k, v in ev.criterion_scores.items()]))
        typer.echo("\nGates:\n" + _table(["gate", "result", "detail"], [[g.name, "PASS" if g.passed else "FAIL", g.detail] for g in ev.gates]))
        if ev.feedback.items:
            typer.echo(f"\nFeedback sent to the next iteration ({_safe(ev.feedback.summary)}):")
            for f in ev.feedback.items:
                typer.echo(f"  - {_safe(f.problem)}" + (f" [{_safe(f.file)}]" if f.file else ""))
                for label, value in (("expected", f.expected), ("actual", f.actual), ("try", f.suggestion)):
                    if value:
                        typer.echo(f"      {label}: {_safe(value[:300])}")
    for e in (e for e in session.store.list_executions(task_id) if e.iteration_id == it.iteration_id):
        typer.echo(f"\n{e.agent_role.value} log: {e.output_reference}")


@app.command()
@guarded
def history(
    ctx: typer.Context,
    repo: RepoOpt = None,
    all_projects: Annotated[bool, typer.Option("--all-projects", help="List tasks from every registered project.")] = False,
    limit: Annotated[int, typer.Option(help="Most recent tasks to show per project.")] = 20,
) -> None:
    """Execution history, newest first (current project by default)."""
    home = _home(ctx)
    rows: list[list[str]] = []
    if all_projects:
        for project in home.projects():
            store = Store(project.db_path)
            rows += [_history_row(project.slug, t) for t in store.list_tasks(limit=limit)]
            store.close()
    else:
        session = open_session(home, repo or Path.cwd(), register=False)
        _orchestrator(session)  # reconciles tasks whose process died
        rows = [_history_row(session.project.slug, t) for t in session.store.list_tasks(limit=limit)]
    if not rows:
        typer.echo("No tasks yet.")
        return
    typer.echo(_table(["task", "project", "status", "iter", "score", "created", "requirement"], rows))


def _history_row(slug: str, t: Task) -> list[str]:
    score = f"{t.final_result.score:.0f}" if t.final_result and t.final_result.score is not None else "-"
    return [t.task_id, slug, _status(t.status), f"{t.current_iteration}/{t.maximum_iterations}", score, _when(t.created_at), _safe(t.task_description[:60])]


def _load_stats(store: Store, limit: int | None) -> tuple[list[Task], list[AgentExecution]]:
    tasks = store.list_tasks(limit=limit)
    return tasks, [e for t in tasks for e in store.list_executions(t.task_id)]


def _token_cells(t: Tally, per: int = 1) -> list[str]:
    return [compact(t.input / per), compact(t.output / per), compact(t.cache_read / per), compact(t.cache_write / per), f"{t.cost_usd / per:.3f}"]


@app.command()
@guarded
def stats(
    ctx: typer.Context,
    repo: RepoOpt = None,
    all_projects: Annotated[bool, typer.Option("--all-projects", help="Count every registered project.")] = False,
    limit: Annotated[int | None, typer.Option(help="Only the most recent N tasks per project.")] = None,
) -> None:
    """Where the tokens and money went: per agent role and model, and what one approved task cost."""
    home = _home(ctx)
    tasks: list[Task] = []
    executions: list[AgentExecution] = []
    if all_projects:
        label = "all projects"
        for project in home.projects():
            if not project.db_path.exists():
                continue
            store = Store(project.db_path)
            more_tasks, more = _load_stats(store, limit)
            store.close()
            tasks += more_tasks
            executions += more
    else:
        session = open_session(home, repo or Path.cwd(), register=False)
        _orchestrator(session)  # reconciles tasks whose process died
        label = session.project.slug
        tasks, executions = _load_stats(session.store, limit)
    if not tasks:
        typer.echo("No tasks yet.")
        return
    s = summarize(tasks, executions)
    typer.echo(f"{_safe(label)}: {s.tasks} task(s) ({s.approved} approved, {s.failed} failed, {s.tasks - s.approved - s.failed} other); "
               f"{s.total.calls} model call(s), {s.total.repairs} repair(s)")  # fmt: skip
    if not s.total.calls:
        return
    rows = [[r.value, str(t.calls), str(t.repairs), *_token_cells(t), clock(t.seconds)] for r in AgentRole if (t := s.by_role.get(r.value))]
    rows.append(["total", str(s.total.calls), str(s.total.repairs), *_token_cells(s.total), clock(s.total.seconds)])
    typer.echo("\n" + _table(["role", "calls", "repairs", "input", "output", "cache read", "cache write", "cost~$", "time"], rows))
    if s.by_model:
        typer.echo("\n" + _table(["model", "input", "output", "cache read", "cache write", "cost~$"], [[_safe(name), *_token_cells(t)] for name, t in sorted(s.by_model.items())]))
    if s.approved:
        typer.echo(f"\nPer approved task (all spend, including failed and rejected tasks, divided by the {s.approved} approved):\n"
                   + _table(["input", "output", "cache read", "cache write", "cost~$"], [_token_cells(s.total, s.approved)]))  # fmt: skip
    else:
        typer.echo("\nNo task has been approved yet, so there is no per-task figure.")
    if s.total.no_data:
        typer.echo(f"\n{s.total.no_data} of {s.total.calls} call(s) reported no tokens (recorded before token tracking, timed out, interrupted, or failed before "
                   "the CLI answered): their tokens are missing above.")  # fmt: skip
    typer.secho("\ncost~$ is the CLI's own estimate at API prices; on a subscription login it is not what you are billed.", dim=True)


@app.command()
@guarded
def report(ctx: typer.Context, task_id: str, repo: RepoOpt = None) -> None:
    """Print the engineering report for a task (regenerated from stored state)."""
    session = _open_for_task(ctx, task_id, repo)
    path = _orchestrator(session).write_reports(task_id)
    typer.echo(path.read_text())
    typer.echo(f"(saved at {path})")


@app.command()
@guarded
def approve(
    ctx: typer.Context, task_id: str, repo: RepoOpt = None,
    commit: Annotated[bool | None, typer.Option("--commit/--no-commit", help="Commit to the task branch (asked interactively if omitted; never merges or pushes).")] = None,
    message: Annotated[str | None, typer.Option("--message", "-m", help="Commit message.")] = None,
    yes: YesOpt = False,
) -> None:
    """Human approval gate. Marks a verified task COMPLETED, and optionally commits to its task branch."""
    session = _open_for_task(ctx, task_id, repo)
    orch = _orchestrator(session)
    t = session.store.get_task(task_id)
    if t.status is not TaskStatus.AWAITING_APPROVAL:
        raise ConfigError(f"task {task_id} is {t.status.value}; only a task awaiting approval can be approved")
    assert t.worktree_path and t.base_sha
    snap = git.snapshot(Path(t.worktree_path), t.base_sha)
    typer.echo(f"Changes in {t.worktree_path}:\n{snap.diff_stat or '(untracked files only)'}")
    for f in snap.files_changed:
        typer.echo(f"  {f}")
    typer.echo(f"Full report: {session.project.task_dir(session.cfg, task_id) / 'final-report.md'}")
    if not yes and not typer.confirm("Mark this task approved?", default=False):
        typer.echo("Not approved. The task is still awaiting approval.")
        raise typer.Exit(1)
    if commit is None:
        commit = False if yes else typer.confirm(f"Commit these changes to branch {t.branch}? (local only: nothing is merged or pushed)", default=False)
    if commit and message is None and not yes:
        message = typer.prompt("Commit message", default=t.task_description.splitlines()[0][:72])
    done = orch.approve(task_id, commit=commit, message=message, approver=_approver())
    typer.secho(f"Approved. Task {task_id} is {done.status.value}.", fg=typer.colors.GREEN, bold=True)
    typer.echo(f"Committed {done.committed_sha} on {done.branch}. Merging is up to you." if done.committed_sha else f"Changes are uncommitted in {done.worktree_path}.")


@app.command()
@guarded
def reject(ctx: typer.Context, task_id: str, reason: Annotated[str, typer.Option("--reason", help="Why the result is not accepted.")], repo: RepoOpt = None) -> None:
    """Decline a verified task. Nothing is committed; the worktree stays for inspection until `clean`."""
    session = _open_for_task(ctx, task_id, repo)
    done = _orchestrator(session).reject(task_id, reason, approver=_approver())
    typer.echo(f"Task {task_id} is {done.status.value} (rejected).")


@app.command()
@guarded
def cancel(ctx: typer.Context, task_id: str, repo: RepoOpt = None) -> None:
    """Cancel a task. A running task is signalled and stops its agent cleanly; the worktree is kept."""
    session = _open_for_task(ctx, task_id, repo)
    done = _orchestrator(session).cancel(task_id)
    typer.echo(f"Task {task_id} is {done.status.value}.")


@app.command()
@guarded
def resume(ctx: typer.Context, task_id: str, repo: RepoOpt = None, yes: YesOpt = False) -> None:
    """Explicit recovery of a FAILED task. Shows what was found in the repository first, then asks."""
    session = _open_for_task(ctx, task_id, repo)
    orch = _orchestrator(session)
    info = orch.inspect_for_resume(task_id)
    typer.echo(f"Task {task_id} stopped in {info.interrupted_phase.value} (iteration {info.iteration}): {info.failure_class}: {_safe(info.failure_reason)}")
    typer.echo(f"Worktree changes right now: {len(info.git.files_changed)} file(s)")
    for f in info.git.files_changed[:15]:
        typer.echo(f"  {_safe(f)}")
    for e in info.recent_executions:
        typer.echo(f"  last {e.agent_role.value}: {e.execution_status.value} (exit {e.exit_code})")
    if not yes and not typer.confirm("Resume from there? Partial work is kept and the agent is told what happened.", default=False):
        raise typer.Exit(1)
    done = orch.resume(task_id)
    raise typer.Exit(_print_outcome(session, done))


@app.command()
@guarded
def clean(ctx: typer.Context, task_id: str, repo: RepoOpt = None, force: Annotated[bool, typer.Option("--force", help="Discard uncommitted work and delete the branch.")] = False) -> None:
    """Remove a finished task's worktree. The branch is kept if it holds commits. History and reports are never deleted."""
    session = _open_for_task(ctx, task_id, repo)
    deleted = _orchestrator(session).clean(task_id, force=force)
    typer.echo("Worktree removed." + (" Branch deleted." if deleted else " Branch kept (it holds commits)."))


@app.command("smoke-test")
@guarded
def smoke_test(ctx: typer.Context) -> None:
    """Optional live check: one cheap real Claude Code call proving the integration works (uses a little quota)."""
    cfg = load_config(global_path=_home(ctx).config_path)
    result = run_smoke(make_executor(cfg))
    typer.secho("Claude Code integration works.", fg=typer.colors.GREEN, bold=True)
    typer.echo(f"  model={result.model} effort={result.effort} cost~${result.cost_usd or 0:.4f} time={result.duration_seconds:.1f}s")
    if result.usage:
        t = result.usage.total()
        typer.echo(f"  tokens: input {compact(t.input)}, output {compact(t.output)}, cache read {compact(t.cache_read)}, cache write {compact(t.cache_write)}"
                   " (for a near-empty call this is roughly the fixed cost of every invocation)")  # fmt: skip


# --------------------------------------------------------------------- plan


def _plan_session(ctx: typer.Context, task_id: str, repo: Path | None) -> tuple[Session, Orchestrator]:
    session = _open_for_task(ctx, task_id, repo)
    return session, _orchestrator(session)


@plan_app.command("show")
@guarded
def plan_show(ctx: typer.Context, task_id: str, repo: RepoOpt = None) -> None:
    """Print the latest investigation report: the evidence, impact, security assessment, proposed changes and scope."""
    session, orch = _plan_session(ctx, task_id, repo)
    t = session.store.get_task(task_id)
    if not t.plan_version:
        raise ConfigError(f"task {task_id} has no investigation yet (it is {t.status.value}); `auto-mate task show {task_id}` explains why")
    path = reports.investigation_md(session.project.task_dir(session.cfg, task_id), t.plan_version)
    typer.echo(_safe(path.read_text()))
    request = orch.scope_request(task_id)
    if request is not None:
        typer.secho(f"Scope request (iteration {request.iteration}): the implementer went beyond the approved plan.", fg=typer.colors.YELLOW, bold=True)
        for f in request.files:
            typer.echo(f"  outside scope: {_safe(f)}")
        for r in request.reasons:
            typer.echo(f"  implementer said: {_safe(r)}")
    typer.echo(f"({path}; status {t.status.value}; {'approved ' + _when(t.plan_approved_at) if t.plan_approved_at else 'not approved'})")


@plan_app.command("approve")
@guarded
def plan_approve(ctx: typer.Context, task_id: str, repo: RepoOpt = None, yes: YesOpt = False) -> None:
    """Approve exactly the investigation `plan show` prints, then run the loop. Asks first (default: No)."""
    session, orch = _plan_session(ctx, task_id, repo)
    report = orch.proposal(task_id)
    t = session.store.get_task(task_id)
    request = orch.scope_request(task_id)
    typer.echo(f"Investigation v{t.plan_version} of {task_id}: {len(report.current_behavior)} observations, "
               f"{len(report.discrepancies)} discrepancies ({sum(d.relevant_to_request for d in report.discrepancies)} relevant), "
               f"{sum(a.level == 'high' for a in report.impact)} high-impact area(s), {len(report.plan.steps)} step(s)")  # fmt: skip
    typer.echo("Acceptance criteria" + (" (yours)" if t.acceptance_criteria else " proposed by the planner (binding once you approve)") + ":")
    for c in report.plan.acceptance_criteria:
        typer.echo(f"  - {_safe(c)}")
    if request is not None:
        typer.echo("You are being asked to EXTEND the approved scope with these files the implementer already changed:")
        for f in request.files:
            typer.echo(f"  + {_safe(f)}")
    else:
        typer.echo(f"Files in scope ({len(report.files_in_scope)}); changes outside them will stop the run and ask you again:")
        for f in report.files_in_scope[:20]:
            typer.echo(f"  {_safe(f)}")
    typer.echo(f"Full report: auto-mate plan show {task_id}")
    if not yes and not typer.confirm("Approve this plan and let the implementer start? (nothing is committed, merged or pushed)", default=False):
        typer.echo("Not approved. The task is still waiting for your decision.")
        raise typer.Exit(1)
    _foreground(session, task_id, lambda: orch.approve_plan(task_id, _approver()))


@plan_app.command("reject")
@guarded
def plan_reject(ctx: typer.Context, task_id: str, reason: Annotated[str, typer.Option("--reason", help="Why the plan is not accepted.")], repo: RepoOpt = None) -> None:
    """Decline the investigation. Nothing was implemented (or work stays in the worktree until `clean`); the task is cancelled."""
    session, orch = _plan_session(ctx, task_id, repo)
    done = orch.reject_plan(task_id, reason, _approver())
    typer.echo(f"Task {task_id} is {done.status.value} (plan rejected).")


@plan_app.command("revise")
@guarded
def plan_revise(ctx: typer.Context, task_id: str, feedback: Annotated[str, typer.Option("--feedback", help="What the planner should change or look at again.")], repo: RepoOpt = None) -> None:
    """Ask the planner to investigate again with your feedback. The result is a new version you must approve."""
    session, orch = _plan_session(ctx, task_id, repo)
    _foreground(session, task_id, lambda: orch.revise_plan(task_id, feedback, _approver()))


# ------------------------------------------------------------------- tickets


@ticket_app.command("schema")
def ticket_schema() -> None:
    """Print the JSON Schema of a ticket: exactly what `ticket create` accepts."""
    typer.echo(json.dumps(TicketDraft.model_json_schema(), indent=2))


@ticket_app.command("create")
@guarded
def ticket_create(
    ctx: typer.Context, repo: RepoOpt = None,
    file: Annotated[Path | None, typer.Option("--file", "-f", help="Ticket JSON file (default: read stdin).")] = None,
    attach: Annotated[list[Path] | None, typer.Option("--attach", "-a", help="An evidence image (PNG, JPEG, GIF or WebP; repeatable, at most 5, 5 MB each).")] = None,
) -> None:
    """Validate a ticket (JSON on stdin or --file) and save it, with any evidence images, in the current project. Nothing is run or sent anywhere."""
    try:
        raw = file.read_text() if file else sys.stdin.read()
    except OSError as exc:
        raise ConfigError(f"cannot read {file}: {exc}") from exc
    if not raw.strip():
        raise ConfigError("no ticket JSON received: pipe it on stdin or pass --file (see `auto-mate ticket schema`)")
    draft = parse_draft(raw)  # validated before anything is registered or written
    session = _open(ctx, repo)
    ticket = TicketStore(session.project.tickets_dir).create(draft, attach or [])
    images = f", {len(ticket.attachments)} image(s)" if ticket.attachments else ""
    typer.secho(f"Created ticket {ticket.ticket_id} ({ticket.kind}, {len(ticket.acceptance_criteria)} acceptance criteria{images}) in project {session.project.slug}", fg=typer.colors.GREEN)
    typer.echo(f"  run it:   auto-mate run --ticket {ticket.ticket_id}\n  mirror:   auto-mate ticket publish {ticket.ticket_id} --dry-run")


@ticket_app.command("list")
@guarded
def ticket_list(ctx: typer.Context, repo: RepoOpt = None) -> None:
    """List this project's tickets, newest first, with their derived status."""
    session = open_session(_home(ctx), repo or Path.cwd(), register=False)
    tickets = TicketStore(session.project.tickets_dir).list()
    if not tickets:
        typer.echo("No tickets yet. Create one with /build-fix-refactor-chore in Claude Code, or `auto-mate ticket create`.")
        return
    typer.echo(_table(["ticket", "kind", "priority", "status", "plane", "title"], [
        [t.ticket_id, t.kind, t.priority, ticket_status(session.store.tasks_for_ticket(t.ticket_id)),
         next((f"#{r.sequence_id}" if r.sequence_id else "yes" for r in t.external if r.system == "plane"), "-"), _safe(t.title[:60])]
        for t in tickets
    ]))  # fmt: skip


@ticket_app.command("show")
@guarded
def ticket_show(ctx: typer.Context, ticket_id: str, repo: RepoOpt = None) -> None:
    """Show a ticket and the tasks that ran it."""
    session = _open_for_ticket(ctx, ticket_id, repo)
    t = TicketStore(session.project.tickets_dir).get(ticket_id)
    tasks = session.store.tasks_for_ticket(ticket_id)
    typer.echo(f"{t.ticket_id}  [{ticket_status(tasks)}]  {t.kind}, priority {t.priority}\n  {_safe(t.title)}\n\n{_safe(t.summary)}")
    if t.kind == "bug":
        typer.echo("\nSteps to reproduce:\n" + "\n".join(f"  {n}. {s}" for n, s in enumerate(t.repro_steps, 1)))
        typer.echo(f"Expected: {t.expected_behavior}\nActual:   {t.actual_behavior}")
    for heading, items in (("Acceptance criteria (binding)", t.acceptance_criteria), ("Constraints", t.constraints), ("Out of scope", t.out_of_scope), ("Affected areas", t.affected_areas)):
        if items:
            typer.echo(f"\n{heading}:\n" + "\n".join(f"  - {i}" for i in items))
    if t.attachments:
        typer.echo(f"\nImages (in {TicketStore(session.project.tickets_dir).attachments_dir(ticket_id)}):\n" + "\n".join(f"  - {a.file}  {_safe(a.name)} ({a.mime}, {_kb(a.size)})" + (" [in Plane]" if a.plane_asset_id else "") for a in t.attachments))
    for ref in t.external:
        typer.echo(f"\nPublished to {ref.system}: work item {ref.external_id}" + (f" (#{ref.sequence_id})" if ref.sequence_id else "") + f" on {_when(ref.published_at)}")
    if tasks:
        typer.echo("\nTasks:\n" + _table(["task", "status", "iterations", "created"], [[x.task_id, _status(x.status), f"{x.current_iteration}/{x.maximum_iterations}", _when(x.created_at)] for x in tasks]))


@ticket_app.command("publish")
@guarded
def ticket_publish(
    ctx: typer.Context, ticket_id: str, repo: RepoOpt = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be created and where; send nothing.")] = False,
    yes: YesOpt = False,
) -> None:
    """Create a Plane work item from a ticket (once) and upload its images. Sends the ticket text and images to Plane, so it asks first."""
    session = _open_for_ticket(ctx, ticket_id, repo)
    plane_cfg = session.cfg.integrations.plane
    if plane_cfg is None:
        raise ConfigError("Plane is not configured. Add integrations.plane (base_url, workspace_slug, project_id) to ~/.auto-mate/config.yaml "
                          "or the project's config.yaml; see docs/configuration.md. A repository's own config file cannot set it.")  # fmt: skip
    store = TicketStore(session.project.tickets_dir)
    ticket = store.get(ticket_id)
    client = PlaneClient(plane_cfg)
    existing = next((r for r in ticket.external if r.system == "plane"), None)
    pending = [a for a in ticket.attachments if not a.plane_asset_id]
    if existing and not pending:
        raise ConfigError(f"ticket {ticket_id} was already published to Plane; refusing to create a duplicate")
    what = f"Plane work item #{existing.sequence_id or existing.external_id} already exists; would upload the images it is missing" if existing else "Would create a Plane work item"
    typer.echo(f"{what}:\n  where:    {plane_cfg.base_url}  workspace {plane_cfg.workspace_slug}  project {plane_cfg.project_id}")
    typer.echo(f"  title:    {_safe(ticket.title)}\n  priority: {ticket.priority}\n  content:  summary, {len(ticket.acceptance_criteria)} acceptance criteria"
               + (", reproduction" if ticket.kind == "bug" else "") + f"\n  api key:  ${plane_cfg.api_key_env} is {'set' if client.api_key_present() else 'NOT set'}")  # fmt: skip
    for a in pending:
        typer.echo(f"  image:    {_safe(a.name)} ({a.mime}, {_kb(a.size)})")
    if pending:
        typer.echo(f"  The images are uploaded as they are, with any metadata inside them. Look at them first: {store.attachments_dir(ticket_id)}")
    if dry_run:
        typer.echo("Dry run: nothing was sent.")
        return
    question = "Send this ticket and its image(s) to Plane?" if pending and not existing else "Upload the image(s) to Plane?" if existing else "Send this ticket to Plane?"
    if not yes and not typer.confirm(question, default=False):
        typer.echo("Not published.")
        raise typer.Exit(1)
    ref = publish(store, client, ticket_id)
    typer.secho(f"Published: Plane work item {ref.external_id}" + (f" (#{ref.sequence_id})" if ref.sequence_id else "") + (f", {len(pending)} image(s) uploaded" if pending else ""), fg=typer.colors.GREEN)


@app.command("install-skill")
@guarded
def install_skill_cmd(
    skills_dir: Annotated[Path | None, typer.Option("--dir", help="Skills directory (default: ~/.claude/skills, available in every repo).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite a differing existing SKILL.md.")] = False,
) -> None:
    """Install the /build-fix-refactor-chore slash command for Claude Code."""
    done = install_skill(skills_dir, force=force)
    typer.echo(f"Skill {done.status}: {done.path}")
    typer.echo("Open Claude Code in your repository and type /build-fix-refactor-chore")
    if shutil.which("auto-mate") is None:
        typer.secho("warning: `auto-mate` is not on your PATH, so the skill cannot call it. Install it with `uv tool install .` from this repository.", fg=typer.colors.YELLOW)


# ------------------------------------------------------------------ projects


def _task_count(project: Project) -> int:
    store = Store(project.db_path)
    try:
        return len(store.list_tasks())
    finally:
        store.close()


@project_app.command("list")
@guarded
def project_list(ctx: typer.Context) -> None:
    """List registered projects."""
    projects = _home(ctx).projects()
    if not projects:
        typer.echo("No projects yet. A project is registered the first time you `run` against a repository.")
        return
    typer.echo(_table(["project", "repository", "tasks"], [[p.slug, str(p.repo_path) + ("" if p.repo_path.exists() else "  (missing)"), str(_task_count(p))] for p in projects]))


@project_app.command("show")
@guarded
def project_show(ctx: typer.Context, slug: str) -> None:
    """Show where a project's private state lives."""
    p = _home(ctx).find(slug)
    typer.echo(f"{p.slug}\n  repository: {p.repo_path}\n  directory:  {p.dir}\n  database:   {p.db_path}\n  config:     {p.config_path}\n  notes:      {p.notes_path}\n  tasks:      {_task_count(p)}")


@project_app.command("remove")
@guarded
def project_remove(
    ctx: typer.Context, slug: str,
    purge: Annotated[bool, typer.Option("--purge", help="Also delete the project's database, reports and worktrees.")] = False,
    yes: YesOpt = False,
) -> None:
    """Deregister a project. Data is kept unless --purge (which asks first). Task branches in the repo are never deleted."""
    home = _home(ctx)
    p = home.find(slug)
    if any(is_locked(path) for path in home.locks_dir.glob(f"{slug}__*.lock")):
        raise ConfigError(f"project {slug} has a running task; cancel it first")
    if not purge:
        (p.dir / "project.json").unlink()
        typer.echo(f"Deregistered {slug}. Its data is kept in {p.dir}; running a task against the repository registers it again.")
        return
    if not yes and not typer.confirm(f"Permanently delete {p.dir} ({_task_count(p)} task(s), reports and worktrees)?", default=False):
        raise typer.Exit(1)
    shutil.rmtree(p.dir)
    if p.repo_path.exists():
        git.git(["worktree", "prune"], p.repo_path, check=False)
    typer.echo(f"Purged {slug}. Branches named auto-mate/* in the repository were left in place.")


if __name__ == "__main__":
    app()
