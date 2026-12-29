"""Deterministic checks on an investigation report. None of this trusts the model.

- Citations are verified against the BASE commit (``git show <sha>:<path>``), never a working tree, so a path can
  not traverse out of the repository and the answer cannot change under us.
- Scope compares the files an implementer really changed with the files the human approved.
- The report's content hash binds a human's approval to exactly what they were shown.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

from auto_mate import git
from auto_mate.models import Evidence, InvestigationReport

MAX_BLOB_BYTES = 1_000_000  # a cited file larger than this is not verified (and is reported, never silently trusted)
MAX_TOTAL_BYTES = 20_000_000  # across all citations, so a hostile report cannot make us read gigabytes
LINE_SLACK = 3  # a quote may sit this many lines outside the cited range (models miscount by a line or two)
MAX_PROBLEMS = 12


def _norm(text: str) -> str:
    return " ".join(text.split())


def _evidence(report: InvestigationReport) -> Iterator[tuple[str, Evidence]]:
    for i, o in enumerate(report.current_behavior):
        for j, e in enumerate(o.evidence):
            yield f"current_behavior[{i}].evidence[{j}]", e
    for i, d in enumerate(report.discrepancies):
        yield f"discrepancies[{i}].claim_evidence", d.claim_evidence
        for j, e in enumerate(d.actual_evidence):
            yield f"discrepancies[{i}].actual_evidence[{j}]", e
    for i, a in enumerate(report.impact):
        for j, e in enumerate(a.evidence):
            yield f"impact[{i}].evidence[{j}]", e


def count_citations(report: InvestigationReport) -> int:
    return sum(1 for _ in _evidence(report))


def _blob(repo: Path, base_sha: str, path: str) -> tuple[int, str] | None:
    """``(size, text)`` of the file at ``base_sha``; None if the path is not a regular blob there. The text is left empty
    for a file too large to verify, so the size is what tells that apart from a file that really is empty."""
    spec = f"{base_sha}:{path}"
    if git.git(["cat-file", "-t", spec], repo, check=False).strip() != "blob":
        return None
    size = git.git(["cat-file", "-s", spec], repo, check=False).strip()
    if not size.isdigit():
        return None
    if int(size) > MAX_BLOB_BYTES:
        return int(size), ""  # too large to verify: reported by the caller, never silently trusted
    return int(size), git.git(["show", spec], repo, check=False)


def verify_image_notes(report: InvestigationReport, files: list[str]) -> list[str]:
    """Every ticket image gets exactly one note, and no note names an image that was not listed. Empty means it checks out."""
    named = [n.file for n in report.plan.image_notes]
    problems = [f"plan.image_notes has no note for the ticket image {f!r}" for f in files if f not in named]
    problems += [f"plan.image_notes names {f!r}, which is not a listed ticket image" for f in dict.fromkeys(named) if f not in files]
    problems += [f"plan.image_notes has more than one note for {f!r}" for f in dict.fromkeys(named) if named.count(f) > 1]
    return problems


def verify_evidence(report: InvestigationReport, repo: Path, base_sha: str) -> list[str]:
    """Every problem found, most useful first; empty means every citation checks out."""
    problems: list[str] = []
    cache: dict[str, tuple[int, str] | None] = {}
    spent = 0
    short = base_sha[:7]
    for label, ev in _evidence(report):
        if ev.path not in cache:
            cache[ev.path] = loaded = _blob(repo, base_sha, ev.path)
            spent += len(loaded[1]) if loaded else 0
        blob = cache[ev.path]
        if spent > MAX_TOTAL_BYTES:
            problems.append("the report cites too much code to verify; cite fewer, more specific places")
            break
        if blob is None:
            problems.append(f"{label}: '{ev.path}' is not a file at {short} (cite files that exist in the repository)")
            continue
        size, text = blob
        if size > MAX_BLOB_BYTES:
            problems.append(f"{label}: '{ev.path}' is larger than {MAX_BLOB_BYTES} bytes and cannot be verified; cite a smaller file")
            continue
        if size == 0:  # an empty __init__.py is common, and it was once reported as "too large", which cost a whole repair call
            problems.append(f"{label}: '{ev.path}' is empty, so there is nothing to quote; cite a file that has content")
            continue
        lines = text.splitlines()
        start, _, end = ev.lines.partition("-")
        first, last = int(start), int(end or start)
        if last > len(lines):
            problems.append(f"{label}: lines {ev.lines} are past the end of '{ev.path}' ({len(lines)} lines)")
            continue
        window = "\n".join(lines[max(0, first - 1 - LINE_SLACK) : last + LINE_SLACK])
        if _norm(ev.quote) not in _norm(window):
            where = "the quote does appear elsewhere in that file; fix the line range" if _norm(ev.quote) in _norm(text) else (
                "the quote does not appear in that file at all; quote text that is really there"
            )
            problems.append(f"{label}: lines {ev.lines} of '{ev.path}' do not contain the quote ({where})")
    if len(problems) > MAX_PROBLEMS:
        problems = [*problems[:MAX_PROBLEMS], f"... and {len(problems) - MAX_PROBLEMS} more"]
    return problems


# ---------------------------------------------------------------------------- scope


def files_outside_scope(changed: list[str], scope: list[str]) -> list[str]:
    """Changed files the approved plan did not list. An entry ending in '/' covers everything under it."""

    def covered(path: str) -> bool:
        return any(path == entry or (entry.endswith("/") and path.startswith(entry)) for entry in scope)

    return sorted({f for f in changed if not covered(f)})


def extended(report: InvestigationReport, extra: list[str]) -> InvestigationReport:
    return report.model_copy(update={"files_in_scope": list(dict.fromkeys([*report.files_in_scope, *extra]))})


# ----------------------------------------------------------------------------- hash


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
