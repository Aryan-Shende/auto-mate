"""Prompt templates (src/loop_engineering/prompts/*.md) rendered with string.Template."""

from __future__ import annotations

import json
import re
from importlib import resources
from string import Template

from pydantic import BaseModel

# The templates wrap untrusted text in `<<<DATA name` ... `DATA>>>` blocks. Untrusted text must not be able to close
# a block early or open a forged one (say, a fake "authoritative" checks block), so lookalikes are rewritten to a
# visible bracketed form. This is a mitigation for the model, not a security boundary: what limits an agent that is
# misled anyway is its permission set (read-only roles, worktree-confined files, no network, platform-run checks).
_OPENER = re.compile(r"(<{3})(\s*DATA)", re.IGNORECASE)
_CLOSER = re.compile(r"(DATA\s*)(>{3})", re.IGNORECASE)


def neutralize(text: str) -> str:
    """`DATA>>>` becomes `DATA[>>>]` and `<<<DATA` becomes `[<<<]DATA`. Idempotent; other text is untouched."""
    return _CLOSER.sub(r"\1[\2]", _OPENER.sub(r"[\1]\2", text))


def fenced(name: str, text: str) -> str:
    """An untrusted-data block for text that is not rendered through a template (e.g. the repair prompt)."""
    return f"<<<DATA {name}\n{neutralize(text)}\nDATA>>>"


def schema_text(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), indent=2)


def render(name: str, model: type[BaseModel], **values: str) -> str:
    """Render prompts/<name>.md. Every value is data and is neutralised here, once, so no call site can forget.
    Raises KeyError if the template needs a value that is missing."""
    template = (resources.files("loop_engineering") / "prompts" / f"{name}.md").read_text()
    return Template(template).substitute(schema=schema_text(model), **{k: neutralize(v) for k, v in values.items()})
