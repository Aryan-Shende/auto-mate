"""Prompt templates (src/loop_engineering/prompts/*.md) rendered with string.Template."""

from __future__ import annotations

import json
from importlib import resources
from string import Template

from pydantic import BaseModel


def schema_text(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), indent=2)


def render(name: str, model: type[BaseModel], **values: str) -> str:
    """Render prompts/<name>.md. Raises KeyError if the template needs a value that is missing."""
    template = (resources.files("loop_engineering") / "prompts" / f"{name}.md").read_text()
    return Template(template).substitute(schema=schema_text(model), **values)
