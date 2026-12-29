"""Planner, Implementer and Verifier: three roles, each a separate, differently-permissioned
Claude Code invocation. They are sequential invocations of one execution engine, not
independent autonomous agents.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from auto_mate import prompts
from auto_mate.config import Config
from auto_mate.errors import (
    AgentExecutionError,
    AgentOutputError,
    AgentTimeout,
    BudgetExceeded,
    ConfigError,
    FailureClass,
    UsageLimitError,
)
from auto_mate.executors.base import ExecutionRequest, ExecutionResult, Executor
from auto_mate.models import (
    AgentExecution,
    AgentRole,
    CheckResult,
    Effort,
    Feedback,
    GitSnapshot,
    ImplementationReport,
    InvestigationReport,
    Plan,
    ReviewReport,
    RunStatus,
    Task,
    utcnow,
)
from auto_mate.permissions import tools_for
from auto_mate.redact import redact
from auto_mate.routing import Route
from auto_mate.store import Store

log = logging.getLogger(__name__)
M = TypeVar("M", bound=BaseModel)

_TAIL = 3000


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) if items else "(none provided)"


class AgentRunner:
    """Runs one role invocation: persists the execution row, enforces budget, parses
    structured output, and performs the single allowed repair attempt on malformed output."""

    def __init__(self, executor: Executor, store: Store, cfg: Config) -> None:
        self.executor, self.store, self.cfg = executor, store, cfg

    def run(
        self, *, task: Task, role: AgentRole, prompt: str, schema: type[M], route: Route,
        cwd: Path, iteration_id: int | None, log_path: Path,
        validate: Callable[[M], list[str]] | None = None, read_dir: Path | None = None,
    ) -> tuple[M, ExecutionResult]:  # fmt: skip
        """``validate`` returns problems found by deterministic checks on a schema-valid reply (for example citations
        that do not exist). Problems are handled exactly like malformed output: one repair attempt, then failure."""
        result = self._invoke(task, role, prompt, schema, route, cwd, iteration_id, log_path, read_dir)
        try:
            return self._parse_and_check(result, schema, validate), result
        except AgentOutputError as first:
            log.warning("malformed %s output; one repair attempt", role.value, extra={"task_id": task.task_id})
            repair = (  # both parts derive from the agent's own output (the error can echo its JSON keys): data, not instructions
                f"{prompt}\n\n---\nYour previous reply was rejected. Return the result again, corrected, in the same way as before (see Output above).\n\n"
                f"{prompts.fenced('rejection_reason (untrusted: derived from your earlier output)', str(first))}\n\n"
                f"{prompts.fenced('previous_reply (untrusted: your earlier output, truncated)', result.result_text[:_TAIL])}"
            )
            retry = self._invoke(task, role, repair, schema, route, cwd, iteration_id, log_path, read_dir, attempt=2)
            return self._parse_and_check(retry, schema, validate), retry

    def _parse_and_check(self, result: ExecutionResult, schema: type[M], validate: Callable[[M], list[str]] | None) -> M:
        parsed = self._parse(result, schema)
        problems = validate(parsed) if validate else []
        if problems:
            raise AgentOutputError("the reply failed verification: " + "; ".join(problems))
        return parsed

    def _invoke(
        self, task: Task, role: AgentRole, prompt: str, schema: type[BaseModel], route: Route,
        cwd: Path, iteration_id: int | None, log_path: Path, read_dir: Path | None = None, attempt: int = 1,
    ) -> ExecutionResult:  # fmt: skip
        remaining = self.cfg.loop.task_budget_usd - self.store.task_cost(task.task_id)
        if remaining <= 0:
            raise BudgetExceeded(
                f"task budget of ${self.cfg.loop.task_budget_usd:.2f} (estimated) is used up; "
                "raise loop.task_budget_usd if you want it to continue"
            )
        policy = tools_for(role, self.cfg, read_dir)
        request = ExecutionRequest(
            role=role, prompt=prompt, cwd=cwd, tier=route.tier,
            effort=Effort(task.pinned_effort) if task.pinned_effort else route.effort,
            model_override=task.pinned_model,
            tools=policy.offered, allowed_tools=policy.allow, disallowed_tools=policy.deny,
            json_schema=schema.model_json_schema(),
            timeout_seconds=self.cfg.claude.timeout_seconds,
            max_budget_usd=min(self.cfg.claude.max_budget_usd, remaining),
        )  # fmt: skip
        row = self.store.create_execution(
            AgentExecution(
                task_id=task.task_id, iteration_id=iteration_id, agent_role=role,
                tier=route.tier.value, routing_reason=route.reason, output_reference=str(log_path), attempt=attempt,
            )  # fmt: skip
        )
        execution_id = row.execution_id
        assert execution_id is not None  # set by the INSERT
        try:
            result = self.executor.execute(request)
        except BaseException:
            self.store.update_execution(
                execution_id, execution_status=RunStatus.INTERRUPTED, completed_at=utcnow()
            )
            raise
        self.store.update_execution(
            execution_id, execution_status=result.status, exit_code=result.exit_code,
            completed_at=result.completed_at, model=result.model, effort=result.effort, cost_usd=result.cost_usd,
            usage=result.usage,
        )  # fmt: skip
        self._write_log(result, role, log_path)
        if result.permission_denials:
            log.warning(
                "%s had %d tool call(s) denied by policy", role.value, len(result.permission_denials),
                extra={"task_id": task.task_id},
            )  # fmt: skip
        if not result.ok:
            self._raise_for(result)
        return result

    @staticmethod
    def _raise_for(result: ExecutionResult) -> None:
        message = result.error_message or "agent execution failed"
        match result.failure_class:
            case FailureClass.TIMEOUT:
                raise AgentTimeout(message)
            case FailureClass.USAGE_LIMIT:
                raise UsageLimitError(message)
            case FailureClass.CONFIGURATION:
                raise ConfigError(message)
            case _:
                raise AgentExecutionError(message)

    @staticmethod
    def _parse(result: ExecutionResult, schema: type[M]) -> M:
        data = result.structured_output
        if data is None:
            try:
                data = json.loads(result.result_text)
            except json.JSONDecodeError as exc:
                raise AgentOutputError(f"reply is not a JSON object: {exc.msg}") from exc
        try:
            return schema.model_validate(data)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:8])
            raise AgentOutputError(f"reply does not match the schema: {problems}") from exc

    @staticmethod
    def _write_log(result: ExecutionResult, role: AgentRole, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        header = [
            f"role: {role.value}", f"status: {result.status.value}", f"exit_code: {result.exit_code}",
            f"model: {result.model}  effort: {result.effort}  cost_usd: {result.cost_usd}",
            f"duration_seconds: {result.duration_seconds:.1f}",
            f"command: {' '.join(result.command)}",
        ]  # fmt: skip
        if result.permission_denials:
            header.append("permission_denials: " + json.dumps(result.permission_denials, default=str))
        body = f"\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}\n"
        with path.open("a") as fh:
            fh.write(redact("\n".join(header) + body) + "\n")


# ----------------------------------------------------------------------- roles


class Planner:
    def __init__(self, runner: AgentRunner) -> None:
        self.runner = runner

    def investigate(
        self, task: Task, context: str, route: Route, cwd: Path, log_path: Path,
        validate: Callable[[InvestigationReport], list[str]], revision: str = "",
        attachments: str = "(none)", read_dir: Path | None = None,
    ) -> InvestigationReport:  # fmt: skip
        prompt = prompts.render(
            "planner", InvestigationReport, task_description=task.task_description,
            acceptance_criteria=_bullets(task.acceptance_criteria), attachments=attachments,
            project_context=context or "(none)", revision=revision or "(none: first attempt)",
        )  # fmt: skip
        report, _ = self.runner.run(
            task=task, role=AgentRole.PLANNER, prompt=prompt, schema=InvestigationReport, route=route,
            cwd=cwd, iteration_id=None, log_path=log_path, validate=validate, read_dir=read_dir,
        )  # fmt: skip
        return report


class Implementer:
    def __init__(self, runner: AgentRunner) -> None:
        self.runner = runner

    def implement(
        self, task: Task, plan: Plan, feedback: Feedback | None, context: str, route: Route,
        cwd: Path, iteration_id: int, log_path: Path,
    ) -> ImplementationReport:  # fmt: skip
        prompt = prompts.render(
            "implementer", ImplementationReport, task_description=task.task_description,
            acceptance_criteria=_bullets(task.acceptance_criteria), plan=plan.model_dump_json(indent=2),
            project_context=context or "(none)", iteration=str(task.current_iteration),
            max_iterations=str(task.maximum_iterations),
            allowed_commands="\n".join(f"- `{' '.join(c.command)}`" for c in self.runner.cfg.verification.checks),
            feedback=feedback.model_dump_json(indent=2) if feedback else "(none: first iteration)",
        )  # fmt: skip
        report, _ = self.runner.run(
            task=task, role=AgentRole.IMPLEMENTER, prompt=prompt, schema=ImplementationReport, route=route,
            cwd=cwd, iteration_id=iteration_id, log_path=log_path,
        )  # fmt: skip
        return report


class Verifier:
    def __init__(self, runner: AgentRunner) -> None:
        self.runner = runner

    def review(
        self, task: Task, claims: ImplementationReport | None, checks: list[CheckResult],
        git: GitSnapshot, route: Route, cwd: Path, iteration_id: int, log_path: Path,
    ) -> ReviewReport:  # fmt: skip
        prompt = prompts.render(
            "verifier", ReviewReport, task_description=task.task_description,
            acceptance_criteria=_bullets(task.acceptance_criteria),
            implementation_summary=claims.model_dump_json(indent=2) if claims else "(implementer gave no report)",
            checks=format_checks(checks), git_status=git.status or "(clean)",
            diff_stat=git.diff_stat[:_TAIL] or "(no diff)",
        )  # fmt: skip
        review, _ = self.runner.run(
            task=task, role=AgentRole.VERIFIER, prompt=prompt, schema=ReviewReport, route=route,
            cwd=cwd, iteration_id=iteration_id, log_path=log_path,
        )  # fmt: skip
        return review


def format_checks(checks: list[CheckResult]) -> str:
    if not checks:
        return "(no checks were run)"
    blocks = []
    for c in checks:
        tail = f"\n{c.output_tail[-_TAIL:]}" if c.status is not RunStatus.SUCCEEDED and c.output_tail else ""
        blocks.append(f"[{c.status.value.upper()}] {c.name} ({c.kind}) exit={c.exit_code}: {' '.join(c.command)}{tail}")
    return "\n".join(blocks)
