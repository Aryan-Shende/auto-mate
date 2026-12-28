"""Project context injected into planner/implementer prompts.

Two sources, both private to one project: the user's ``notes.md`` and a history
derived from the task table's *structured* fields. Free-form agent text is never
included, so a bad agent output cannot poison later prompts.
"""

from __future__ import annotations

from loop_engineering.config import ContextConfig
from loop_engineering.home import Project
from loop_engineering.models import Task


def _history_line(task: Task) -> str:
    result = task.final_result
    outcome = result.outcome if result else task.status.value
    parts = [f"- {task.task_id} [{outcome}] {task.task_description[:160]!r}"]
    if result:
        if result.score is not None:
            parts.append(f"score={result.score:.0f}")
        if result.files_changed:
            parts.append("files=" + ",".join(result.files_changed[:10]))
        if result.failed_gates:
            parts.append("failed_gates=" + ",".join(result.failed_gates))
        if result.failed_checks:
            parts.append("failed_checks=" + ",".join(result.failed_checks))
    return " ".join(parts)


def render_context(project: Project, cfg: ContextConfig, finished_tasks: list[Task]) -> str:
    """``finished_tasks`` must be newest first; older history is dropped to fit ``max_bytes``."""
    sections: list[str] = []
    if cfg.hints:
        sections.append("Repository hints:\n" + "\n".join(f"- {h}" for h in cfg.hints))
    if project.notes_path.exists():
        notes = project.notes_path.read_text().strip()
        if notes:
            sections.append("Project notes (written by the repository owner):\n" + notes)
    text = "\n\n".join(sections)
    history: list[str] = []
    for task in finished_tasks:
        line = _history_line(task)
        candidate = text + "\n\nPrevious tasks in this project (newest first):\n" + "\n".join([*history, line])
        if len(candidate.encode()) > cfg.max_bytes:
            break
        history.append(line)
    if history:
        text += "\n\nPrevious tasks in this project (newest first):\n" + "\n".join(history)
    return text.encode()[: cfg.max_bytes].decode(errors="ignore")
