"""Structured, redacting logging."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from loop_engineering.config import LoggingConfig
from loop_engineering.redact import redact

_RESERVED = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


class RedactingFormatter(logging.Formatter):
    def __init__(self, *, json_format: bool) -> None:
        super().__init__()
        self.json_format = json_format

    def format(self, record: logging.LogRecord) -> str:
        message = redact(record.getMessage())
        if record.exc_info:
            message += "\n" + redact(self.formatException(record.exc_info))
        extra = {k: v for k, v in record.__dict__.items() if k not in _RESERVED}
        stamp = self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z")
        if self.json_format:
            payload = {"ts": stamp, "level": record.levelname, "logger": record.name, "msg": message}
            payload.update({k: redact(str(v)) for k, v in extra.items()})
            return json.dumps(payload)
        suffix = "".join(f" {k}={redact(str(v))}" for k, v in extra.items())
        return f"{stamp} {record.levelname:<7} {record.name}: {message}{suffix}"


def setup_logging(cfg: LoggingConfig, log_file: Path | None = None) -> None:
    root = logging.getLogger("loop_engineering")
    root.setLevel(cfg.level)
    root.handlers.clear()
    root.propagate = False
    console = logging.StreamHandler()
    console.setFormatter(RedactingFormatter(json_format=False))  # humans read the terminal
    root.addHandler(console)
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        to_file = logging.FileHandler(log_file)
        to_file.setFormatter(RedactingFormatter(json_format=cfg.json_format))  # machines read the file
        root.addHandler(to_file)
