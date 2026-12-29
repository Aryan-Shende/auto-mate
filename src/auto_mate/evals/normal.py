"""The engine as a developer gets it in a checkout, so that what the product's isolation adds can be measured instead of assumed.
Never used by the product: its flags are the opposite of the product's isolation on purpose."""

from __future__ import annotations

from auto_mate.executors.base import ExecutionRequest
from auto_mate.executors.claude import ClaudeCodeExecutor


class NormalSessionExecutor(ClaudeCodeExecutor):
    """`claude -p` with its defaults for a project: the repository's own settings, hooks and CLAUDE.md load, edits are accepted
    without asking, and only what the request pre-approves may otherwise run. The user's own settings are left out, so that a
    result does not depend on whose machine it came from."""

    def build_command(self, req: ExecutionRequest) -> tuple[list[str], str | None, str | None]:
        caps = self.discover()
        setting = self.routing.tiers[req.tier]
        model = req.model_override or setting.model
        effort = (req.effort or setting.effort).value
        argv = [
            self._resolve_executable(), "--print", "--output-format", "json", "--permission-mode", "acceptEdits",
            "--setting-sources", "project,local", "--no-session-persistence",
        ]  # fmt: skip
        if caps.has("--model"):
            argv += ["--model", model]
        if caps.has("--effort"):
            argv += ["--effort", effort]
        if caps.has("--max-budget-usd") and req.max_budget_usd is not None:
            argv += ["--max-budget-usd", str(req.max_budget_usd)]
        if req.allowed_tools:
            argv += ["--allowedTools", *req.allowed_tools]
        return argv, model if caps.has("--model") else None, effort if caps.has("--effort") else None
