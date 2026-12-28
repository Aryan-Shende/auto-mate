"""Scripted stand-in for the Claude Code executor. No process, no network, no subscription."""

from __future__ import annotations

import sys
from collections import deque
from collections.abc import Callable
from typing import Any

from loop_engineering.errors import FailureClass
from loop_engineering.executors.base import ExecutionRequest, ExecutionResult, Executor
from loop_engineering.models import RunStatus, utcnow

Step = Callable[[ExecutionRequest], ExecutionResult] | BaseException


def result(
    structured: dict[str, Any] | None = None,
    *,
    text: str = "",
    status: RunStatus = RunStatus.SUCCEEDED,
    failure: FailureClass | None = None,
    error: str | None = None,
    cost: float | None = 0.01,
    denials: list[Any] | None = None,
    exit_code: int | None = 0,
) -> ExecutionResult:
    now = utcnow()
    return ExecutionResult(
        status=status, failure_class=failure, error_message=error, exit_code=exit_code,
        structured_output=structured, result_text=text, cost_usd=cost, model="fake-model", effort="medium",
        permission_denials=denials or [], command=["fake-claude"], started_at=now, completed_at=now,
    )  # fmt: skip


def failure(kind: FailureClass, message: str = "boom") -> ExecutionResult:
    status = RunStatus.TIMED_OUT if kind is FailureClass.TIMEOUT else RunStatus.FAILED
    return result(status=status, failure=kind, error=message, exit_code=1, cost=None)


class FakeExecutor(Executor):
    """Each ``execute`` call consumes the next scripted step. A step is a result, a callable
    ``request -> result`` (which may also edit the worktree), or an exception to raise."""

    def __init__(self, *steps: Step | ExecutionResult) -> None:
        self.steps: deque[Any] = deque(steps)
        self.requests: list[ExecutionRequest] = []

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        self.requests.append(request)
        if not self.steps:
            raise AssertionError(f"unscripted {request.role.value} invocation #{len(self.requests)}")
        step = self.steps.popleft()
        if isinstance(step, BaseException):
            raise step
        return step(request) if callable(step) else step

    @property
    def roles(self) -> list[str]:
        return [r.role.value for r in self.requests]


FAKE_CLI = f"""#!{sys.executable}
import json, os, sys, time

HELP_FLAGS = os.environ.get("FAKE_FLAGS", "--print --output-format --permission-mode --allowedTools "
    "--setting-sources --strict-mcp-config --no-session-persistence --model --effort --tools "
    "--json-schema --max-budget-usd --disallowedTools")
if "--version" in sys.argv:
    print("9.9.9 (Fake Claude)"); sys.exit(0)
if "--help" in sys.argv:
    print("Usage: claude [options]\\n" + "\\n".join("  " + f + " <v>" for f in HELP_FLAGS.split())); sys.exit(0)

if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "team", "email": "secret@example.com"}})); sys.exit(0)

prompt = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "w") as fh:
    json.dump({{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "prompt": prompt, "pid": os.getpid()}}, fh)

base = {{"type": "result", "session_id": "s1", "total_cost_usd": 0.02, "permission_denials": []}}
mode = prompt.split()[0]
if mode == "SLEEP":
    time.sleep(60)
elif mode == "EXIT2":
    sys.stderr.write("boom ANTHROPIC_API_KEY=sk-ant-api03-abcdefghijklmnop\\n"); sys.exit(2)
elif mode == "GARBAGE":
    print("not json at all")
elif mode == "MODEL404":
    print(json.dumps({{**base, "is_error": True, "subtype": "success", "api_error_status": 404,
        "result": "There's an issue with the selected model (x). It may not exist."}}))
elif mode == "LIMIT":
    print(json.dumps({{**base, "is_error": True, "subtype": "success", "api_error_status": 429,
        "result": "Claude usage limit reached. Resets at 5pm."}}))
elif mode == "BUDGET":
    print(json.dumps({{**base, "is_error": True, "subtype": "error_max_budget_usd", "result": "budget hit"}}))
elif mode == "TEXTJSON":
    print(json.dumps({{**base, "is_error": False, "subtype": "success", "result": '{{"a": 1}}'}}))
else:
    print(json.dumps({{**base, "is_error": False, "subtype": "success", "result": "{{}}",
                       "structured_output": {{"ok": True}}}}))
"""
