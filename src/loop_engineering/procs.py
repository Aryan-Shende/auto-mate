"""Shared subprocess helper: never leave a child (or its children) running."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess


def terminate_group(proc: subprocess.Popen[str]) -> tuple[str, str]:
    """SIGTERM the process group, escalate to SIGKILL after 5s, and return what it had printed.
    The child must have been started with ``start_new_session=True`` so the group is its own."""
    for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, None)):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
        try:
            out, err = proc.communicate(timeout=grace)
            return out or "", err or ""
        except subprocess.TimeoutExpired:
            continue
    return "", ""
