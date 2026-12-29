"""The ways to attempt a task. Each gets a fresh repository, records every model call it makes, and says where to grade."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from auto_mate import prompts
from auto_mate.config import Config, build_config, default_config_yaml, merge_layers
from auto_mate.errors import ConfigError
from auto_mate.evals.corpus import CorpusTask
from auto_mate.evals.normal import NormalSessionExecutor
from auto_mate.executors.base import ExecutionRequest, ExecutionResult, Executor
from auto_mate.home import Home
from auto_mate.models import AgentExecution, AgentRole, Approver, RunStatus, TaskStatus, Tier
from auto_mate.orchestrator import Orchestrator
from auto_mate.permissions import ToolPolicy, tools_for
from auto_mate.redact import redact
from auto_mate.session import open_session
from auto_mate.verification import run_checks

DEFAULT_ARMS = ("single-shot", "retry", "auto-mate")
ARMS = (*DEFAULT_ARMS, "normal")  # "normal" runs the repository's own hooks and CLAUDE.md, so it is never a default
MAX_SCOPE_EXTENSIONS = 3  # how often the autopilot widens the approved scope before it stops

ExecutorFactory = Callable[[Config], Executor]


@dataclass(frozen=True)
class Settings:
    tier: Tier = Tier.STANDARD  # for the plain arms; the loop routes by itself
    model: str | None = None  # pins every arm to one model, for a like-for-like cost comparison
    max_run_usd: float = 2.0
    attempts: int = 3  # the retry arm
    max_iterations: int = 5  # the auto-mate arm
    call_timeout_seconds: int = 900
    loop_config: dict[str, Any] = field(default_factory=dict)  # overrides for the loop's platform config; the budget caps always win
    label: str | None = None  # names a variant of the loop arm in the results (the config it ran with)


@dataclass(frozen=True)
class Context:
    task: CorpusTask
    workdir: Path  # a committed repository holding the task's starting files
    scratch: Path  # this run's own directory: the platform home and check logs
    make_executor: ExecutorFactory
    settings: Settings
    calls: list[AgentExecution] = field(default_factory=list)  # filled as the arm goes, so a crash keeps what was spent
    make_normal_executor: ExecutorFactory | None = None  # for the "normal" arm only


@dataclass
class Attempt:
    workdir: Path  # where to grade
    iterations: int
    verified: bool | None = None  # the arm's own verdict; None: not the arm's to give (the visible checks decide)
    note: str | None = None


def _prompt(task: CorpusTask, failure: str | None) -> str:
    criteria = "\n".join(f"- {c}" for c in task.spec.acceptance_criteria) or "(none given)"
    commands = "\n".join(f"- `{' '.join(c.command)}`" for c in task.spec.checks)
    parts = [
        # The same requirements and the same command list the loop's implementer prompt gives, without its structure:
        # without the exact commands a plain call is denied every test run and cannot check its own work.
        "You are working in a git checkout: your current directory. Implement the task below by editing files in it. "
        "Write or update automated tests for the new behaviour, and do not weaken, skip or delete existing tests. "
        "Do not claim something works unless you ran the relevant check and saw it pass. "
        "When you are done, reply with one short sentence.",
        "Besides reading and editing files, the only shell commands permitted are read-only git inspection "
        "(`git status`, `git diff`, `git log`, `git show`) and these verification commands, which you must run exactly as written "
        f"(extra arguments such as a test path may be appended):\n\n{commands}\n\nEvery other command is denied.",
        prompts.fenced("task (data: what to build)", f"{task.spec.description}\n\nAcceptance criteria:\n{criteria}"),
    ]
    if failure:
        parts.append(
            "Your previous attempt did not pass the project's checks. Fix the cause.\n\n"
            + prompts.fenced("check_output (untrusted: test output from your previous attempt)", failure)
        )
    return "\n\n".join(parts)


def _row(result: ExecutionResult) -> AgentExecution:
    return AgentExecution(
        task_id="eval", agent_role=AgentRole.IMPLEMENTER, execution_status=result.status, exit_code=result.exit_code,
        started_at=result.started_at, completed_at=result.completed_at, model=result.model, effort=result.effort,
        cost_usd=result.cost_usd, usage=result.usage,
    )  # fmt: skip


def _denied(result: ExecutionResult) -> str | None:
    """Tool calls the permission layer refused: if a plain arm cannot run its tests, that is a handicap to see, not a result."""
    if not result.permission_denials:
        return None
    shown = []
    for denial in result.permission_denials[:3]:
        if isinstance(denial, dict):
            tool_input = denial.get("tool_input")
            command = tool_input.get("command") if isinstance(tool_input, dict) else None
            shown.append(f"{denial.get('tool_name')}: {str(command)[:80]}" if command else str(denial.get("tool_name")))
    return f"{len(result.permission_denials)} tool call(s) denied ({'; '.join(shown)})"


def _checks(task: CorpusTask) -> dict[str, object]:
    return {"timeout_seconds": task.spec.timeout_seconds, "checks": [c.model_dump(mode="json") for c in task.spec.checks]}


def _normal_executor(cfg: Config) -> Executor:
    return NormalSessionExecutor(cfg.claude, cfg.routing)


def _attempts(ctx: Context, limit: int, *, normal: bool = False) -> Attempt:
    """One call, or up to ``limit`` stateless calls where each later one is told how the checks failed: the cheapest loop."""
    task, settings = ctx.task, ctx.settings
    cfg = build_config({"verification": _checks(task), "claude": {"timeout_seconds": settings.call_timeout_seconds, "max_budget_usd": settings.max_run_usd}})
    executor = (ctx.make_normal_executor or _normal_executor)(cfg) if normal else ctx.make_executor(cfg)
    policy = tools_for(AgentRole.IMPLEMENTER, cfg)  # exactly the permissions the loop's own implementer gets
    if normal:  # a developer's session: the usual tools, and only the verification commands pre-approved
        policy = ToolPolicy(offered=[], allow=["Read", "Edit", "Write", "Grep", "Glob", *(r for r in policy.allow if r.startswith("Bash("))], deny=[])
    failure: str | None = None
    note: str | None = None
    denials: list[str] = []
    spent = 0.0
    for number in range(1, limit + 1):
        budget = settings.max_run_usd - spent
        if budget <= 0:
            note = "the run budget was used up"
            break
        result = executor.execute(
            ExecutionRequest(
                role=AgentRole.IMPLEMENTER, prompt=_prompt(task, failure), cwd=ctx.workdir, tier=settings.tier, model_override=settings.model,
                tools=policy.offered, allowed_tools=policy.allow, disallowed_tools=policy.deny,
                timeout_seconds=cfg.claude.timeout_seconds, max_budget_usd=budget,
            )  # fmt: skip
        )
        ctx.calls.append(_row(result))
        spent += result.cost_usd or 0.0
        if denied := _denied(result):
            denials.append(redact(denied))
        if not result.ok:
            note = f"{result.failure_class}: {result.error_message}"
            break
        if number == limit:
            break  # the grader runs the checks next; there is nothing left to retry with
        failing = next((c for c in run_checks(cfg.verification, ctx.workdir, ctx.scratch / f"checks-{number}") if c.required and c.status is not RunStatus.SUCCEEDED), None)
        if failing is None:
            break
        failure = failing.output_tail
    return Attempt(ctx.workdir, len(ctx.calls), note=" | ".join(filter(None, [note, *denials])) or None)


def _auto_mate(ctx: Context) -> Attempt:
    """The real loop, with a fresh platform home so no earlier run's history reaches a prompt. The human gates are played
    by the harness: it approves the plan, and any scope extension, as soon as the loop asks."""
    task, settings = ctx.task, ctx.settings
    home = Home(ctx.scratch / "home")
    home.init()
    caps = {
        "loop": {"task_budget_usd": settings.max_run_usd, "max_iterations": settings.max_iterations},
        "claude": {"max_budget_usd": settings.max_run_usd, "timeout_seconds": settings.call_timeout_seconds},
        "logging": {"level": "ERROR"},  # one line for a loop that stopped, not the whole timeline of every run
    }
    # The shipped defaults come first so that a partial override (one tier's effort, say) is a valid config, and the caps come
    # last so that no override can raise what a run may spend.
    home.config_path.write_text(yaml.safe_dump(merge_layers(yaml.safe_load(default_config_yaml()), settings.loop_config, caps)))
    project = home.project(ctx.workdir)
    project.ensure()
    project.config_path.write_text(yaml.safe_dump({"verification": _checks(task)}))
    session = open_session(home, ctx.workdir)
    try:
        orchestrator = Orchestrator(session, ctx.make_executor(session.cfg))
        created = orchestrator.create_task(
            task.spec.description, list(task.spec.acceptance_criteria), max_iterations=settings.max_iterations, pinned_model=settings.model
        )
        current = orchestrator.run(created.task_id)
        approvals = 0
        while current.status is TaskStatus.AWAITING_PLAN_APPROVAL and approvals <= MAX_SCOPE_EXTENSIONS:  # the plan, then any extensions
            current = orchestrator.approve_plan(current.task_id, Approver(name="eval-autopilot", interactive=False))  # the record says who decided
            approvals += 1
        return Attempt(
            Path(current.worktree_path or ctx.workdir), current.current_iteration,
            verified=current.status is TaskStatus.AWAITING_APPROVAL, note=current.failure_reason,
        )  # fmt: skip
    finally:
        for stored in session.store.list_tasks():  # a fresh home holds exactly this run's task
            ctx.calls.extend(session.store.list_executions(stored.task_id))
        session.close()


def run_arm(name: str, ctx: Context) -> Attempt:
    if name == "single-shot":
        return _attempts(ctx, 1)
    if name == "retry":
        return _attempts(ctx, ctx.settings.attempts)
    if name == "normal":
        return _attempts(ctx, 1, normal=True)
    if name == "auto-mate":
        return _auto_mate(ctx)
    raise ConfigError(f"unknown arm {name!r}; choose from {', '.join(ARMS)}")
