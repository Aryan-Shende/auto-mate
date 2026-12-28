"""Deterministic verification: run repository-approved checks and inspect git state.

Commands come only from configuration (never from an agent), run as argv arrays with a
minimal environment, in the task worktree, with a hard timeout.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path

from auto_mate.config import CheckConfig, VerificationConfig
from auto_mate.errors import ConfigError
from auto_mate.models import CheckResult, RunStatus
from auto_mate.procs import terminate_group
from auto_mate.redact import redact

_MAX_LOG_CHARS = 1_000_000
_TAIL_CHARS = 6000


def check_env(cfg: VerificationConfig, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Allow-listed environment only: secrets and the caller's virtualenv never leak into checks."""
    source = os.environ if environ is None else environ
    wanted = {*cfg.env_allowlist, *cfg.env_extra}
    env = {k: v for k, v in source.items() if k in wanted}
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # a check run must not leave .pyc files that look like out-of-scope changes
    return env


def run_check(
    check: CheckConfig, cwd: Path, cfg: VerificationConfig, output_path: Path, environ: Mapping[str, str] | None = None
) -> CheckResult:
    timeout = check.timeout_seconds or cfg.timeout_seconds
    started = time.monotonic()
    try:
        proc = subprocess.Popen(  # noqa: S603 - argv from trusted config, never a shell
            check.command, cwd=cwd, env=check_env(cfg, environ), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )  # fmt: skip
    except FileNotFoundError as exc:
        raise ConfigError(
            f"verification check {check.name!r}: executable {check.command[0]!r} not found "
            f"(PATH is restricted to {cfg.env_allowlist}; add variables via verification.env_extra)"
        ) from exc

    status = RunStatus.SUCCEEDED
    try:
        output = proc.communicate(timeout=timeout)[0] or ""
    except subprocess.TimeoutExpired:
        output = terminate_group(proc)[0] + f"\n[auto-mate] killed after {timeout}s timeout\n"
        status = RunStatus.TIMED_OUT
    except BaseException:
        terminate_group(proc)
        raise
    if status is RunStatus.SUCCEEDED and proc.returncode != 0:
        status = RunStatus.FAILED

    output = redact(output[-_MAX_LOG_CHARS:])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(output)
    return CheckResult(
        name=check.name, kind=check.kind, command=check.command, required=check.required, status=status,
        exit_code=None if status is RunStatus.TIMED_OUT else proc.returncode,
        duration_seconds=time.monotonic() - started, output_path=str(output_path),
        output_tail=output[-_TAIL_CHARS:],
    )  # fmt: skip


def run_checks(cfg: VerificationConfig, cwd: Path, out_dir: Path) -> list[CheckResult]:
    return [run_check(check, cwd, cfg, out_dir / f"check-{check.name}.log") for check in cfg.checks]
