"""flock-based locks: released automatically by the OS if the holder dies.

A held task lock is the platform's definition of "this task has a live process";
a task in an active state whose lock is free was interrupted. POSIX only.
"""

from __future__ import annotations

import fcntl
import time
from pathlib import Path
from types import TracebackType

from loop_engineering.errors import LoopEngineeringError


class FileLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self, timeout: float = 0.0) -> bool:
        """Try to take the lock, polling for up to ``timeout`` seconds. False if still held."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = self.path.open("a")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd  # type: ignore[assignment]
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    fd.close()
                    return False
                time.sleep(0.05)

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            self._fd.close()  # type: ignore[attr-defined]
            self._fd = None

    def __enter__(self) -> FileLock:
        if not self.acquire(timeout=60):
            raise LoopEngineeringError(f"timed out waiting for lock {self.path.name}")
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.release()


def is_locked(path: Path) -> bool:
    if not path.exists():
        return False
    probe = FileLock(path)
    if probe.acquire():
        probe.release()
        return False
    return True
