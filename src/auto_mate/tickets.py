"""Tickets: the validated hand-off between the interview (a human conversation) and the loop.

A ticket carries what the loop must not guess: the problem and, above all, *binding acceptance
criteria*. ``TicketDraft`` is what an interviewer supplies; ``Ticket`` adds platform-assigned fields.
Tickets are per-project JSON files, written atomically. Whether a ticket is "done" is not stored: it is
derived from the tasks that reference it, so the two can never disagree.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, ValidationInfo, field_validator, model_validator

from auto_mate.errors import ConfigError, NotFoundError
from auto_mate.models import Model, Task, TaskStatus, utcnow

Kind = Literal["feature", "bug"]
Priority = Literal["urgent", "high", "medium", "low", "none"]
ImageMime = Literal["image/png", "image/jpeg", "image/gif", "image/webp"]

_MIN_ITEM = 5
MAX_IMAGES = 5
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # Plane's default upload limit
# What a file IS is decided by its first bytes, never its name. SVG is deliberately absent: it can carry script.
_IMAGE_MAGIC: tuple[tuple[bytes, ImageMime, str], ...] = ((b"\x89PNG\r\n\x1a\n", "image/png", ".png"), (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
                (b"GIF87a", "image/gif", ".gif"), (b"GIF89a", "image/gif", ".gif"))  # fmt: skip


def _clean_items(items: list[str], field: str) -> list[str]:
    cleaned = [" ".join(i.split()) for i in items if i and i.strip()]
    if len(set(cleaned)) != len(cleaned):
        raise ValueError(f"{field} must not contain duplicates")
    return cleaned


class TicketDraft(Model):
    """Everything an interviewer supplies. Printed by `auto-mate ticket schema`."""

    kind: Kind
    title: str = Field(min_length=5, max_length=120, description="Short imperative summary, e.g. 'Retry failed HTTP requests'.")
    summary: str = Field(min_length=10, description="The problem and why it matters (feature: who needs what and why; bug: what is broken).")
    acceptance_criteria: list[str] = Field(
        min_length=1,
        description="Binding definition of done. Each item must be observable and testable. Bugs include a regression-test criterion.",
    )
    out_of_scope: list[str] = Field(default_factory=list, description="Things the implementer must NOT do.")
    constraints: list[str] = Field(default_factory=list, description="Compatibility, performance, security or style constraints.")
    affected_areas: list[str] = Field(default_factory=list, description="Modules, files or components likely involved (hints, not limits).")
    repro_steps: list[str] = Field(default_factory=list, description="Bugs: ordered steps to reproduce.")
    expected_behavior: str | None = Field(default=None, description="Bugs: what should happen.")
    actual_behavior: str | None = Field(default=None, description="Bugs: what happens instead.")
    priority: Priority = "medium"

    @field_validator("title", "summary", "expected_behavior", "actual_behavior", mode="before")
    @classmethod
    def _strip(cls, v: object) -> object:
        # "before": normalise whitespace first so min_length judges the real content, not padding.
        return " ".join(v.split()) if isinstance(v, str) else v

    @field_validator("acceptance_criteria")
    @classmethod
    def _criteria(cls, v: list[str]) -> list[str]:
        items = _clean_items(v, "acceptance_criteria")
        if not items:
            raise ValueError("at least one acceptance criterion is required")
        short = [i for i in items if len(i) < _MIN_ITEM]
        if short:
            raise ValueError(f"acceptance criteria must be meaningful statements, got {short}")
        return items

    @field_validator("out_of_scope", "constraints", "affected_areas", "repro_steps")
    @classmethod
    def _lists(cls, v: list[str], info: ValidationInfo) -> list[str]:
        return _clean_items(v, str(info.field_name))

    @model_validator(mode="after")
    def _bugs_need_a_reproduction(self) -> TicketDraft:
        if self.kind == "bug":
            missing = [
                name for name, value in (
                    ("repro_steps", self.repro_steps), ("expected_behavior", self.expected_behavior),
                    ("actual_behavior", self.actual_behavior),
                ) if not value
            ]  # fmt: skip
            if missing:
                raise ValueError(f"a bug ticket needs {', '.join(missing)}")
        return self


class ExternalRef(Model):
    system: Literal["plane"]
    external_id: str
    sequence_id: int | None = None
    published_at: datetime = Field(default_factory=utcnow)


class Attachment(Model):
    """An evidence image kept with the ticket. `file` is generated from the content hash (never taken from the user, so
    it cannot name another path); `name` is display-only."""

    file: str = Field(pattern=r"^[0-9a-f]{16}\.(png|jpg|gif|webp)$")
    name: str = Field(max_length=80)
    mime: ImageMime
    size: int = Field(gt=0, le=MAX_IMAGE_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    plane_asset_id: str | None = None  # set once Plane has the file, so a retry never uploads it twice


class Ticket(TicketDraft):
    ticket_id: str
    created_at: datetime = Field(default_factory=utcnow)
    external: list[ExternalRef] = Field(default_factory=list)
    attachments: list[Attachment] = Field(default_factory=list)

    def task_description(self) -> str:
        """Text the loop receives as the task. The first line is the title (it becomes the commit subject)."""
        lines = [self.title, "", f"Ticket {self.ticket_id} ({self.kind}, priority {self.priority})", "", self.summary]
        if self.kind == "bug":
            lines += ["", "Steps to reproduce:", *(f"{n}. {s}" for n, s in enumerate(self.repro_steps, 1))]
            lines += [f"Expected: {self.expected_behavior}", f"Actual: {self.actual_behavior}"]
        for heading, items in (("Affected areas (hints)", self.affected_areas), ("Constraints", self.constraints), ("Out of scope", self.out_of_scope)):
            if items:
                lines += ["", f"{heading}:", *(f"- {i}" for i in items)]
        return "\n".join(lines)


def new_ticket_id() -> str:
    return "tkt-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def parse_draft(raw: str) -> TicketDraft:
    """Validate interviewer JSON. Errors name every bad field so the interviewer can fix them in one go."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"ticket is not valid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})") from exc
    try:
        return TicketDraft.model_validate(data)
    except ValidationError as exc:
        problems = [f"  {'.'.join(str(p) for p in e['loc']) or 'ticket'}: {e['msg']}" for e in exc.errors()]
        raise ConfigError("invalid ticket:\n" + "\n".join(problems)) from exc


def sniff_image(data: bytes) -> tuple[ImageMime, str] | None:
    """(mime, extension) of a supported image, judged by content only."""
    for magic, mime, ext in _IMAGE_MAGIC:
        if data.startswith(magic):
            return mime, ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


def _load_images(paths: Sequence[Path]) -> list[tuple[Attachment, bytes]]:
    """Validate every image before anything is written. A file that is not a real image is refused even if the user named it."""
    if len(paths) > MAX_IMAGES:
        raise ConfigError(f"at most {MAX_IMAGES} images can be attached to a ticket, got {len(paths)}")
    loaded: list[tuple[Attachment, bytes]] = []
    seen: set[str] = set()
    for path in paths:
        try:
            resolved = path.expanduser().resolve(strict=True)
            if not resolved.is_file():
                raise ConfigError(f"{path} is not a regular file")
            with resolved.open("rb") as fh:
                data = fh.read(MAX_IMAGE_BYTES + 1)
        except OSError as exc:
            raise ConfigError(f"cannot read image {path}: {exc.strerror or exc}") from exc
        if len(data) > MAX_IMAGE_BYTES:
            raise ConfigError(f"{path} is larger than the {MAX_IMAGE_BYTES // (1024 * 1024)} MB limit for a ticket image")
        kind = sniff_image(data)
        if kind is None:
            raise ConfigError(f"{path} is not a PNG, JPEG, GIF or WebP image (judged by its content, not its name)")
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            raise ConfigError(f"{path} is the same image as another --attach")
        seen.add(digest)
        mime, ext = kind
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", resolved.stem).strip("._")[:60] or "image"
        loaded.append((Attachment(file=f"{digest[:16]}{ext}", name=f"{stem}{ext}", mime=mime, size=len(data), sha256=digest), data))
    return loaded


class TicketStore:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def _path(self, ticket_id: str) -> Path:
        if not ticket_id.replace("-", "").isalnum():
            raise NotFoundError(f"invalid ticket id {ticket_id!r}")  # also blocks path traversal
        return self.dir / f"{ticket_id}.json"

    def exists(self, ticket_id: str) -> bool:
        try:
            return self._path(ticket_id).exists()
        except NotFoundError:
            return False

    def _write(self, ticket: Ticket) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(ticket.model_dump_json(indent=2))
            os.replace(tmp, self._path(ticket.ticket_id))  # atomic: readers never see a half-written ticket
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def attachments_dir(self, ticket_id: str) -> Path:
        self._path(ticket_id)  # validates the id
        return self.dir / ticket_id / "attachments"

    def create(self, draft: TicketDraft, images: Sequence[Path] = ()) -> Ticket:
        loaded = _load_images(images)
        ticket_id = new_ticket_id()
        while self.exists(ticket_id):
            ticket_id = new_ticket_id()
        ticket = Ticket(ticket_id=ticket_id, attachments=[a for a, _ in loaded], **draft.model_dump())
        try:
            if loaded:
                folder = self.attachments_dir(ticket_id)
                folder.mkdir(parents=True, mode=0o700)
                for attachment, data in loaded:
                    target = folder / attachment.file
                    target.write_bytes(data)
                    target.chmod(0o600)
            self._write(ticket)  # last: a ticket file only ever points at images that are already in place
        except BaseException:
            shutil.rmtree(self.dir / ticket_id, ignore_errors=True)
            raise
        return ticket

    def read_attachment(self, ticket_id: str, attachment: Attachment) -> bytes:
        """The stored bytes, re-checked at the moment of use: a regular file (not a link) with the recorded size and hash.
        Anything else fails closed, because these bytes go to Plane and in front of an agent."""
        path = self.attachments_dir(ticket_id) / attachment.file
        try:
            ok = stat.S_ISREG(path.lstat().st_mode)
            data = path.read_bytes() if ok else b""
        except OSError:
            ok, data = False, b""
        if not ok or len(data) != attachment.size or hashlib.sha256(data).hexdigest() != attachment.sha256:
            raise ConfigError(f"image {attachment.name} of ticket {ticket_id} is missing or was changed after the ticket was created ({path})")
        return data

    def mark_uploaded(self, ticket_id: str, sha256: str, asset_id: str) -> Ticket:
        ticket = self.get(ticket_id)
        items = [a.model_copy(update={"plane_asset_id": asset_id}) if a.sha256 == sha256 else a for a in ticket.attachments]
        updated = ticket.model_copy(update={"attachments": items})
        self._write(updated)
        return updated

    def get(self, ticket_id: str) -> Ticket:
        path = self._path(ticket_id)
        if not path.exists():
            raise NotFoundError(f"no ticket {ticket_id!r} in this project; see `auto-mate ticket list`")
        try:
            return Ticket.model_validate_json(path.read_text())
        except ValidationError as exc:
            raise ConfigError(f"ticket file {path} is corrupt or was edited into an invalid state: {exc.error_count()} problem(s)") from exc

    def list(self) -> list[Ticket]:
        if not self.dir.exists():
            return []
        tickets = [self.get(p.stem) for p in self.dir.glob("tkt-*.json")]
        return sorted(tickets, key=lambda t: (t.created_at, t.ticket_id), reverse=True)

    def add_external(self, ticket_id: str, ref: ExternalRef) -> Ticket:
        ticket = self.get(ticket_id)
        updated = ticket.model_copy(update={"external": [*ticket.external, ref]})
        self._write(updated)
        return updated


def ticket_status(tasks: list[Task]) -> str:
    """Derived, never stored: a ticket is as done as the tasks that reference it say it is."""
    if any(t.status is TaskStatus.COMPLETED for t in tasks):
        return "done"
    if any(t.status is TaskStatus.AWAITING_APPROVAL for t in tasks):
        return "awaiting approval"
    if any(t.status is TaskStatus.AWAITING_PLAN_APPROVAL for t in tasks):
        return "awaiting plan approval"
    if any(t.status.active or t.status is TaskStatus.CREATED for t in tasks):
        return "in progress"
    if tasks:
        return f"open (last run {max(tasks, key=lambda t: (t.created_at, t.task_id)).status.value.lower()})"
    return "open"
