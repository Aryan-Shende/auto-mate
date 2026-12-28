"""Integration tests: the deterministic check runner (real subprocesses)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from auto_mate.config import CheckConfig, VerificationConfig
from auto_mate.errors import ConfigError
from auto_mate.models import RunStatus
from auto_mate.verification import check_env, run_check, run_checks

PY = sys.executable


def check(name="t", code="print('hi')", **kw) -> CheckConfig:
    return CheckConfig(name=name, kind=kw.pop("kind", "test"), command=[PY, "-c", code], **kw)


def cfg(**kw) -> VerificationConfig:
    return VerificationConfig(**kw)


def test_passing_check_records_exit_code_output_and_log_file(tmp_path: Path):
    r = run_check(check(code="print('all good')"), tmp_path, cfg(), tmp_path / "out" / "c.log")
    assert r.status is RunStatus.SUCCEEDED and r.exit_code == 0 and r.required
    assert "all good" in r.output_tail and "all good" in Path(r.output_path).read_text()


def test_failing_check_reports_its_exit_code_and_output(tmp_path: Path):
    r = run_check(check(code="import sys; print('FAILED test_x - boom'); sys.exit(3)"), tmp_path, cfg(), tmp_path / "c.log")
    assert r.status is RunStatus.FAILED and r.exit_code == 3 and "boom" in r.output_tail


def test_timeout_kills_the_whole_process_group(tmp_path: Path):
    """The check spawns a grandchild; on timeout BOTH must die. Death is proven by the grandchild's heartbeat stopping,
    not by os.kill(pid, 0): that succeeds on a killed-but-unreaped zombie, so it would depend on the machine's init."""
    beat = tmp_path / "heartbeat"
    grandchild = f"import time\nwhile True:\n    open({str(beat)!r}, 'w').write(str(time.monotonic()))\n    time.sleep(0.05)"
    code = f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, '-c', {grandchild!r}])\ntime.sleep(60)"
    started = time.monotonic()
    r = run_check(check(code=code, timeout_seconds=5), tmp_path, cfg(), tmp_path / "c.log")
    assert time.monotonic() - started < 30
    assert r.status is RunStatus.TIMED_OUT and r.exit_code is None and "timeout" in r.output_tail
    assert beat.exists(), "the grandchild never started, so this test proved nothing"
    time.sleep(0.5)
    first = beat.read_text()
    time.sleep(0.5)
    assert beat.read_text() == first, "the grandchild is still running after the timeout"


def test_missing_executable_is_a_configuration_error_not_a_test_failure(tmp_path: Path):
    bad = CheckConfig(name="x", kind="test", command=["definitely-not-a-real-binary"])
    with pytest.raises(ConfigError, match="not found"):
        run_check(bad, tmp_path, cfg(), tmp_path / "c.log")


def test_environment_is_allowlisted_and_secrets_never_reach_checks(tmp_path: Path):
    environ = {"PATH": "/usr/bin", "HOME": "/h", "GITHUB_TOKEN": "ghp_secret", "VIRTUAL_ENV": "/venv", "PROJECT_FLAG": "1"}
    assert check_env(cfg(), environ) == {"PATH": "/usr/bin", "HOME": "/h", "PYTHONDONTWRITEBYTECODE": "1"}
    assert check_env(cfg(env_extra=["PROJECT_FLAG"]), environ)["PROJECT_FLAG"] == "1"
    code = "import os; print('seen:' + str(os.environ.get('GITHUB_TOKEN')))"
    os.environ["GITHUB_TOKEN"] = "ghp_" + "a" * 36
    try:
        r = run_check(check(code=code), tmp_path, cfg(), tmp_path / "c.log")
    finally:
        del os.environ["GITHUB_TOKEN"]
    assert "seen:None" in r.output_tail


def test_output_is_redacted_before_it_is_stored(tmp_path: Path):
    r = run_check(check(code="print('API_KEY=sk-ant-api03-abcdefghijklmnop')"), tmp_path, cfg(), tmp_path / "c.log")
    assert "abcdefghijklmnop" not in r.output_tail and "abcdefghijklmnop" not in Path(r.output_path).read_text()


def test_command_is_never_run_through_a_shell(tmp_path: Path):
    r = run_check(check(code="import sys; print(sys.argv)"), tmp_path, cfg(), tmp_path / "c.log")
    marker = tmp_path / "pwned"
    injected = CheckConfig(name="i", kind="test", command=[PY, "-c", "print('ok')", f"; touch {marker}"])
    run_check(injected, tmp_path, cfg(), tmp_path / "i.log")
    assert r.status is RunStatus.SUCCEEDED and not marker.exists()


def test_run_checks_runs_all_even_after_a_failure_and_keeps_order(tmp_path: Path):
    v = cfg(checks=[check("a", "import sys; sys.exit(1)"), check("b", "pass", kind="lint", required=False)])
    results = run_checks(v, tmp_path, tmp_path / "logs")
    assert [(r.name, r.status, r.required) for r in results] == [
        ("a", RunStatus.FAILED, True), ("b", RunStatus.SUCCEEDED, False)]  # fmt: skip
    assert (tmp_path / "logs" / "check-a.log").exists()
