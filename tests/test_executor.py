"""Integration tests for the Claude Code adapter against a fake `claude` executable."""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

import pytest

from fakes import FAKE_CLI
from auto_mate.config import ClaudeConfig, RoutingConfig
from auto_mate.errors import ConfigError, FailureClass
from auto_mate.executors.base import ExecutionRequest
from auto_mate.executors.claude import ClaudeCodeExecutor
from auto_mate.models import AgentRole, Effort, ModelTokens, RunStatus, Tier



@pytest.fixture
def fake_cli(tmp_path: Path) -> Path:
    path = tmp_path / "fake-claude"
    path.write_text(FAKE_CLI)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def log(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "invocation.json"
    monkeypatch.setenv("FAKE_LOG", str(path))
    return path


def make_executor(fake: Path, auth: str = "subscription", environ: dict | None = None) -> ClaudeCodeExecutor:
    env = {**os.environ, **(environ or {})}
    return ClaudeCodeExecutor(ClaudeConfig(executable=str(fake), auth=auth), RoutingConfig(), environ=env)


def request(tmp_path: Path, prompt: str = "OK go", **kw) -> ExecutionRequest:
    data = dict(role=AgentRole.IMPLEMENTER, prompt=prompt, cwd=tmp_path, tier=Tier.STANDARD, timeout_seconds=30,
                allowed_tools=["Read", "Bash(git diff *)"], json_schema={"type": "object"}, max_budget_usd=2.5)  # fmt: skip
    return ExecutionRequest(**{**data, **kw})


def recorded(log: Path) -> dict:
    return json.loads(log.read_text())


# ------------------------------------------------------------------ success


def test_success_normalizes_structured_output_cost_and_metadata(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path))
    assert result.ok and result.exit_code == 0 and result.failure_class is None
    assert result.structured_output == {"ok": True} and result.cost_usd == 0.02
    assert (result.model, result.effort) == ("sonnet", "medium")
    assert result.session_id == "s1" and result.completed_at >= result.started_at


def test_token_usage_comes_from_the_per_model_tally(fake_cli, log, tmp_path):
    usage = make_executor(fake_cli).execute(request(tmp_path)).usage
    assert usage is not None and set(usage.models) == {"sonnet-x", "haiku-x"}
    assert usage.models["sonnet-x"] == ModelTokens(input=100, output=60, cache_read=300, cache_write=200, cost_usd=0.015)
    # the top-level block of the same payload says 5 input / 40 output: only the per-model tally is complete
    assert usage.total() == ModelTokens(input=110, output=65, cache_read=300, cache_write=200)
    assert (usage.turns, usage.api_ms) == (3, 1500)


def test_token_usage_falls_back_to_the_top_level_block_under_the_requested_model(fake_cli, log, tmp_path):
    usage = make_executor(fake_cli).execute(request(tmp_path, prompt="FALLBACK go")).usage
    assert usage is not None and usage.models == {"sonnet": ModelTokens(input=5, output=40, cache_read=300, cache_write=200)}


def test_a_reply_without_token_data_still_succeeds_and_records_none(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="NOUSAGE go"))
    assert result.ok and result.usage is None and result.cost_usd == 0.02


def test_corrupt_token_data_never_breaks_the_run(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="HOSTILE go"))
    assert result.ok and result.structured_output == {"ok": True}  # the run is unaffected
    assert result.usage is not None and set(result.usage.models) == {"odd", "big"}  # the non-object entry is ignored
    assert result.usage.models["odd"] == ModelTokens()  # Infinity, negative, text and bool all count as nothing
    assert result.usage.models["big"].input == 10**12 and result.usage.models["big"].cost_usd is None  # clamped; not a usable amount
    assert (result.usage.turns, result.usage.api_ms) == (None, None)


def test_a_failed_call_still_reports_what_it_spent(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="BUDGET go"))
    assert result.status is RunStatus.FAILED and result.usage is not None and result.usage.total().output == 65


def test_a_timed_out_call_has_no_token_data(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="SLEEP", timeout_seconds=1))
    assert result.status is RunStatus.TIMED_OUT and result.usage is None


def test_command_is_an_isolated_argv_array_and_prompt_goes_via_stdin(fake_cli, log, tmp_path):
    make_executor(fake_cli).execute(request(tmp_path, prompt="OK secret-prompt-body"))
    seen = recorded(log)
    argv = seen["argv"]
    assert "secret-prompt-body" not in " ".join(argv) and seen["prompt"] == "OK secret-prompt-body"
    assert seen["cwd"] == str(tmp_path.resolve())
    for flag in ("--no-session-persistence", "--strict-mcp-config"):
        assert flag in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--setting-sources") + 1] == ""  # no settings sources: not the user's, not the target repo's
    assert argv[argv.index("--tools") + 1] == "Bash,Read"
    assert argv[argv.index("--allowedTools") + 1 :][:2] == ["Read", "Bash(git diff *)"]
    assert argv[argv.index("--max-budget-usd") + 1] == "2.5"
    assert json.loads(argv[argv.index("--json-schema") + 1]) == {"type": "object"}


def test_explicit_tool_list_is_offered_separately_from_permission_rules(fake_cli, log, tmp_path):
    make_executor(fake_cli).execute(request(tmp_path, tools=["Read", "Grep", "Glob"], allowed_tools=["Read(./**)"]))
    argv = recorded(log)["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"  # Grep/Glob offered...
    assert argv[argv.index("--allowedTools") + 1 :][:1] == ["Read(./**)"]  # ...but only governed by the scoped Read rule
    make_executor(fake_cli).execute(request(tmp_path, tools=[], allowed_tools=[]))
    assert recorded(log)["argv"][recorded(log)["argv"].index("--tools") + 1] == ""  # no tools at all


def test_isolation_and_permission_flags_are_identical_for_every_role_tier_model_and_effort(fake_cli, log, tmp_path):
    """Security requirements are never model-specific: only --model and --effort may differ between invocations."""
    from auto_mate.config import build_config
    from auto_mate.permissions import tools_for

    cfg = build_config({"verification": {"checks": [{"name": "t", "kind": "test", "command": ["pytest", "-q"]}]}})
    ex = make_executor(fake_cli)

    def without_model_flags(argv: list[str]) -> list[str]:
        out, skip = [], False
        for a in argv[1:]:  # argv[0] is the executable path
            if skip:
                skip = False
            elif a in ("--model", "--effort"):
                skip = True
            else:
                out.append(a)
        return out

    for role in AgentRole:
        policy = tools_for(role, cfg)
        shapes = set()
        for tier in Tier:
            for pin in (None, "haiku", "sonnet", "opus"):
                for effort in (None, Effort.LOW, Effort.MAX):
                    req = request(tmp_path, role=role, tier=tier, model_override=pin, effort=effort, tools=policy.offered,
                                  allowed_tools=policy.allow, disallowed_tools=policy.deny)  # fmt: skip
                    argv, _, _ = ex.build_command(req)
                    shapes.add(tuple(without_model_flags(argv)))
        assert len(shapes) == 1, f"{role.value}: security-relevant flags vary with the model"
        (shape,) = shapes
        assert shape[shape.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in shape


def test_tier_effort_and_model_pin_resolution(fake_cli, log, tmp_path):
    ex = make_executor(fake_cli)
    deep = ex.execute(request(tmp_path, tier=Tier.DEEP, effort=Effort.MAX))
    assert (deep.model, deep.effort) == ("opus", "max")
    pinned = ex.execute(request(tmp_path, tier=Tier.ECONOMY, model_override="sonnet"))
    assert (pinned.model, pinned.effort) == ("sonnet", "low")


def test_model_outside_allowed_models_is_a_config_error_before_any_process_runs(fake_cli, log, tmp_path):
    ex = ClaudeCodeExecutor(
        ClaudeConfig(executable=str(fake_cli)),
        RoutingConfig(allowed_models=["haiku", "sonnet", "opus"]),
    )
    with pytest.raises(ConfigError, match="allowed_models"):
        ex.execute(request(tmp_path, model_override="mystery"))
    assert not log.exists()


# --------------------------------------------------------- env / secrets


def test_child_env_strips_api_keys_and_secret_looking_vars_by_default(fake_cli, log, tmp_path):
    env = {"ANTHROPIC_API_KEY": "sk-ant-x", "GITHUB_TOKEN": "g", "AWS_SECRET_ACCESS_KEY": "a",
           "CLAUDE_CODE_OAUTH_TOKEN": "oauth", "HTTPS_PROXY": "http://p"}  # fmt: skip
    make_executor(fake_cli, environ=env).execute(request(tmp_path))
    child = recorded(log)["env"]
    for stripped in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY"):
        assert stripped not in child
    assert child["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth" and child["HTTPS_PROXY"] == "http://p"
    assert child["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1" and child["PYTHONDONTWRITEBYTECODE"] == "1"


def test_api_key_auth_mode_keeps_only_the_anthropic_key(fake_cli, log, tmp_path):
    env = {"ANTHROPIC_API_KEY": "sk-ant-x", "GITHUB_TOKEN": "g"}
    make_executor(fake_cli, auth="api_key", environ=env).execute(request(tmp_path))
    child = recorded(log)["env"]
    assert child["ANTHROPIC_API_KEY"] == "sk-ant-x" and "GITHUB_TOKEN" not in child


# ------------------------------------------------------------------ failures


def test_nonzero_exit_is_a_failed_agent_execution_with_redacted_output(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="EXIT2"))
    assert result.status is RunStatus.FAILED and result.exit_code == 2
    assert result.failure_class is FailureClass.AGENT_EXECUTION
    assert "abcdefghijklmnop" not in result.stderr and "abcdefghijklmnop" not in (result.error_message or "")


def test_rejected_model_is_a_configuration_error_even_though_subtype_says_success(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="MODEL404"))
    assert result.status is RunStatus.FAILED and result.failure_class is FailureClass.CONFIGURATION
    assert not result.failure_class.retryable


def test_usage_limit_is_its_own_non_retryable_class(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="LIMIT"))
    assert result.failure_class is FailureClass.USAGE_LIMIT and "Resets at 5pm" in result.error_message


def test_budget_cap_is_an_agent_execution_failure(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="BUDGET"))
    assert result.failure_class is FailureClass.AGENT_EXECUTION and "error_max_budget_usd" in result.error_message


def test_unparseable_output_is_a_failure_not_a_crash(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="GARBAGE"))
    assert result.status is RunStatus.FAILED and "not a JSON object" in result.error_message


def test_missing_structured_output_keeps_result_text_for_the_agent_layer(fake_cli, log, tmp_path):
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="TEXTJSON"))
    assert result.ok and result.structured_output is None and json.loads(result.result_text) == {"a": 1}


def test_timeout_kills_the_child_and_reports_timeout(fake_cli, log, tmp_path):
    started = time.monotonic()
    result = make_executor(fake_cli).execute(request(tmp_path, prompt="SLEEP", timeout_seconds=1))
    assert time.monotonic() - started < 15
    assert result.status is RunStatus.TIMED_OUT and result.failure_class is FailureClass.TIMEOUT
    assert not result.failure_class.retryable
    with pytest.raises(ProcessLookupError):
        os.kill(recorded(log)["pid"], 0)


def test_interruption_kills_the_child_and_propagates(fake_cli, log, tmp_path):
    def interrupt(*_):
        raise KeyboardInterrupt

    ex = make_executor(fake_cli)
    ex.discover()  # probe the CLI first: on a slow machine the alarm must not fire before the child process exists
    old = signal.signal(signal.SIGALRM, interrupt)
    signal.setitimer(signal.ITIMER_REAL, 1.0)
    try:
        with pytest.raises(KeyboardInterrupt):
            ex.execute(request(tmp_path, prompt="SLEEP", timeout_seconds=60))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(recorded(log)["pid"], 0)


# ----------------------------------------------------------------- discovery


def test_missing_cli_is_an_actionable_config_error(tmp_path):
    ex = ClaudeCodeExecutor(ClaudeConfig(executable="definitely-not-installed-claude"), RoutingConfig())
    with pytest.raises(ConfigError, match="not found on PATH"):
        ex.discover()


def test_cli_without_isolation_flags_is_refused(fake_cli, log, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_FLAGS", "--print --output-format --permission-mode --allowedTools")
    with pytest.raises(ConfigError, match=r"--strict-mcp-config|--setting-sources"):
        make_executor(fake_cli).discover()


def test_optional_flags_degrade_gracefully_when_the_cli_lacks_them(fake_cli, log, tmp_path, monkeypatch):
    monkeypatch.setenv(
        "FAKE_FLAGS",
        "--print --output-format --permission-mode --allowedTools --setting-sources --strict-mcp-config --no-session-persistence",
    )
    result = make_executor(fake_cli).execute(request(tmp_path))
    argv = recorded(log)["argv"]
    assert result.ok and result.effort is None and result.model is None
    for flag in ("--effort", "--model", "--max-budget-usd", "--json-schema", "--tools"):
        assert flag not in argv


def test_discovery_reads_version_and_caches(fake_cli):
    ex = make_executor(fake_cli)
    caps = ex.discover()
    assert caps.version.startswith("9.9.9") and caps.has("--effort")
    assert ex.discover() is caps
