"""Claude Code CLI adapter.

Capabilities are discovered from the installed CLI's ``--help`` instead of assumed.
Safety-critical flags (permission mode, tool allow-list, session/config isolation) are
mandatory: if the installed CLI lacks one, the adapter refuses to run rather than run
without isolation. Prompts go through stdin, so they never appear in argv or ``ps``.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from auto_mate.config import ClaudeConfig, RoutingConfig
from auto_mate.errors import AgentExecutionError, ConfigError, FailureClass
from auto_mate.executors.base import ExecutionRequest, ExecutionResult, Executor
from auto_mate.models import ModelTokens, RunStatus, Usage, utcnow
from auto_mate.procs import terminate_group
from auto_mate.redact import SECRET_ENV_NAME, redact

REQUIRED_FLAGS = (
    "--print",
    "--output-format",
    "--permission-mode",
    "--allowedTools",
    "--setting-sources",
    "--strict-mcp-config",
    "--no-session-persistence",
)
_FLAG_RE = re.compile(r"(?<![\w-])--[A-Za-z][\w-]*")
_API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_USAGE_LIMIT = re.compile(r"usage limit|rate limit|limit reached|too many requests|quota", re.I)
_AUTH_PROBLEM = re.compile(r"not logged in|please run /login|invalid api key|authentication", re.I)
_MODEL_PROBLEM = re.compile(r"issue with the selected model|model .{0,60}(not found|does not exist|invalid)", re.I)


@dataclass(frozen=True)
class CliCapabilities:
    version: str
    flags: frozenset[str]

    def has(self, flag: str) -> bool:
        return flag in self.flags


def _base_tool(spec: str) -> str:
    return spec.split("(", 1)[0]


def _classify_failure(payload: dict[str, Any] | None, exit_code: int | None, stderr: str) -> tuple[FailureClass, str]:
    text = str((payload or {}).get("result") or "") or stderr.strip() or f"exit code {exit_code}"
    status = (payload or {}).get("api_error_status")
    if status == 404 or _MODEL_PROBLEM.search(text):
        return FailureClass.CONFIGURATION, f"model rejected by Claude Code: {text}"
    if status in (401, 403) or _AUTH_PROBLEM.search(text):
        return FailureClass.CONFIGURATION, f"Claude Code authentication problem (run `claude auth login`): {text}"
    if status == 429 or _USAGE_LIMIT.search(text):
        return FailureClass.USAGE_LIMIT, f"usage limit reached: {text}"
    subtype = (payload or {}).get("subtype")
    prefix = f"{subtype}: " if subtype and subtype != "success" else ""
    return FailureClass.AGENT_EXECUTION, f"{prefix}{text}"


_MAX_TOKENS = 10**12  # no real call comes near this; it keeps a corrupt payload from overflowing later arithmetic and display


def _count(value: Any) -> int:
    """A token count from untrusted JSON: anything that is not a plain non-negative number counts as 0. Never raises."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return min(max(int(value), 0), _MAX_TOKENS)


def _dollars(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        amount = float(value)
    except OverflowError:  # JSON allows integers of any size
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def _usage(payload: dict[str, Any], requested_model: str | None) -> Usage | None:
    """Token counts from the CLI's result object.

    ``modelUsage`` is the complete per-model tally (live check, Claude Code 2.1.220: its costs add up to ``total_cost_usd``
    exactly). The top-level ``usage`` block counted fewer tokens for the same call, so it is only a fallback."""
    models: dict[str, ModelTokens] = {}
    per_model = payload.get("modelUsage")
    if isinstance(per_model, dict):
        for name, m in per_model.items():
            if isinstance(m, dict):
                models[str(name)] = ModelTokens(
                    input=_count(m.get("inputTokens")), output=_count(m.get("outputTokens")),
                    cache_read=_count(m.get("cacheReadInputTokens")), cache_write=_count(m.get("cacheCreationInputTokens")),
                    cost_usd=_dollars(m.get("costUSD")),
                )  # fmt: skip
    block = payload.get("usage")
    if not models and isinstance(block, dict):
        models[requested_model or "unknown"] = ModelTokens(
            input=_count(block.get("input_tokens")), output=_count(block.get("output_tokens")),
            cache_read=_count(block.get("cache_read_input_tokens")), cache_write=_count(block.get("cache_creation_input_tokens")),
        )  # fmt: skip
    if not models:
        return None
    return Usage(models=models, turns=_count(payload.get("num_turns")) or None, api_ms=_count(payload.get("duration_api_ms")) or None)


class ClaudeCodeExecutor(Executor):
    def __init__(
        self, cfg: ClaudeConfig, routing: RoutingConfig, environ: Mapping[str, str] | None = None
    ) -> None:
        self.cfg = cfg
        self.routing = routing
        self._environ = dict(os.environ if environ is None else environ)
        self._caps: CliCapabilities | None = None

    # -------------------------------------------------------------- discovery

    def _resolve_executable(self) -> str:
        path = shutil.which(self.cfg.executable)
        if path is None:
            raise ConfigError(
                f"Claude Code CLI {self.cfg.executable!r} not found on PATH. Install it "
                "(https://docs.claude.com/en/docs/claude-code) or set claude.executable in the config."
            )
        return path

    def _run_probe(self, exe: str, arg: str) -> str:
        try:
            proc = subprocess.run([exe, arg], capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ConfigError(f"`{exe} {arg}` failed: {exc}") from exc
        return proc.stdout + proc.stderr

    def discover(self) -> CliCapabilities:
        if self._caps is None:
            exe = self._resolve_executable()
            version = self._run_probe(exe, "--version").strip().splitlines()[0:1]
            flags = frozenset(_FLAG_RE.findall(self._run_probe(exe, "--help")))
            missing = [f for f in REQUIRED_FLAGS if f not in flags]
            if missing:
                raise ConfigError(
                    f"installed Claude Code CLI does not support required flags {missing}; "
                    "upgrade it (`claude update`). The platform will not run agents without isolation flags."
                )
            self._caps = CliCapabilities(version=version[0] if version else "unknown", flags=flags)
        return self._caps

    def auth_status(self) -> dict[str, Any] | None:
        """Login method/plan from `claude auth status`. Account identifiers are dropped on purpose."""
        try:
            proc = subprocess.run(  # noqa: S603
                [self._resolve_executable(), "auth", "status"], capture_output=True, text=True, timeout=30, check=False
            )
            data = json.loads(proc.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, ConfigError):
            return None
        if not isinstance(data, dict):
            return None
        return {k: data.get(k) for k in ("loggedIn", "authMethod", "subscriptionType") if k in data}

    # ---------------------------------------------------------------- command

    def build_command(self, req: ExecutionRequest) -> tuple[list[str], str | None, str | None]:
        caps = self.discover()
        setting = self.routing.tiers[req.tier]
        model = req.model_override or setting.model
        if self.routing.allowed_models and model not in self.routing.allowed_models:
            raise ConfigError(f"model {model!r} is not in routing.allowed_models {self.routing.allowed_models}")
        effort = (req.effort or setting.effort).value

        # `--setting-sources ""` loads NO settings at all. `project` would load the target repository's own
        # `.claude/settings.json` (its hooks run commands as the user at session start, in every role) and its
        # CLAUDE.md (obeyed as instructions, outside our prompt fences). Verified live against Claude Code 2.1.220.
        argv = [
            self._resolve_executable(), "--print", "--output-format", "json",
            "--permission-mode", "dontAsk",  # never prompt, never bypass: unlisted tools are denied
            "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config",
        ]  # fmt: skip
        used_model = used_effort = None
        if caps.has("--model"):
            argv += ["--model", model]
            used_model = model
        if caps.has("--effort"):
            argv += ["--effort", effort]
            used_effort = effort
        if caps.has("--tools"):
            offered = req.tools if req.tools is not None else sorted({_base_tool(t) for t in req.allowed_tools})
            argv += ["--tools", ",".join(offered)]
        if caps.has("--json-schema") and req.json_schema is not None:
            argv += ["--json-schema", json.dumps(req.json_schema)]
        if caps.has("--max-budget-usd") and req.max_budget_usd is not None:
            argv += ["--max-budget-usd", str(req.max_budget_usd)]
        if req.allowed_tools:
            argv += ["--allowedTools", *req.allowed_tools]
        if req.disallowed_tools and caps.has("--disallowedTools"):
            argv += ["--disallowedTools", *req.disallowed_tools]
        return argv, used_model, used_effort

    def child_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for name, value in self._environ.items():
            if name in _API_KEY_VARS:
                if self.cfg.auth == "api_key":
                    env[name] = value
            elif name == "CLAUDE_CODE_OAUTH_TOKEN" or not SECRET_ENV_NAME.search(name):
                env[name] = value
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"  # every invocation is a fresh, stateless context
        env["PYTHONDONTWRITEBYTECODE"] = "1"  # agents run python too; keep bytecode out of the worktree
        return env

    # -------------------------------------------------------------- execution

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        argv, model, effort = self.build_command(request)
        started, clock = utcnow(), time.monotonic()
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv array, never a shell
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=request.cwd, env=self.child_env(), text=True, start_new_session=True,
            )  # fmt: skip
        except OSError as exc:
            raise AgentExecutionError(f"could not start Claude Code: {exc}") from exc

        timed_out = False
        try:
            stdout, stderr = proc.communicate(request.prompt, timeout=request.timeout_seconds)
        except subprocess.TimeoutExpired:
            stdout, stderr = terminate_group(proc)
            timed_out = True
        except BaseException:  # Ctrl-C, SIGTERM-driven cancellation, anything: never orphan the child
            terminate_group(proc)
            raise

        fields: dict[str, Any] = {
            "exit_code": proc.returncode, "stdout": redact(stdout), "stderr": redact(stderr),
            "duration_seconds": time.monotonic() - clock, "model": model, "effort": effort,
            "command": argv, "started_at": started, "completed_at": utcnow(),
        }  # fmt: skip
        if timed_out:
            return ExecutionResult(
                status=RunStatus.TIMED_OUT, failure_class=FailureClass.TIMEOUT,
                error_message=f"exceeded {request.timeout_seconds}s timeout", **fields,
            )  # fmt: skip
        return self._normalize(stdout, stderr, proc.returncode, fields)

    @staticmethod
    def _normalize(stdout: str, stderr: str, exit_code: int | None, fields: dict[str, Any]) -> ExecutionResult:
        try:
            parsed = json.loads(stdout)
            payload = parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            payload = None

        if payload is None:
            failure, message = _classify_failure(None, exit_code, stderr)
            if exit_code == 0:
                message = "Claude Code returned output that is not a JSON object"
            return ExecutionResult(
                status=RunStatus.FAILED, failure_class=failure, error_message=redact(message), **fields
            )

        common: dict[str, Any] = {
            "cost_usd": payload.get("total_cost_usd"),
            "usage": _usage(payload, fields.get("model")),
            "session_id": payload.get("session_id"),
            "permission_denials": payload.get("permission_denials") or [],
            "result_text": str(payload.get("result") or ""),
        }
        if payload.get("is_error") or exit_code != 0:
            failure, message = _classify_failure(payload, exit_code, stderr)
            return ExecutionResult(
                status=RunStatus.FAILED, failure_class=failure, error_message=redact(message), **common, **fields
            )
        structured = payload.get("structured_output")
        return ExecutionResult(
            status=RunStatus.SUCCEEDED,
            structured_output=structured if isinstance(structured, dict) else None,
            **common,
            **fields,
        )
