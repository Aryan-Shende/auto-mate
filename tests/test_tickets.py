"""Tickets: validation, per-project store, task linkage, and the DB migration for existing installs."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from conftest import make_task
from auto_mate.errors import ConfigError, NotFoundError
from auto_mate.home import Home
from auto_mate.store import SCHEMA, Store
from auto_mate.tickets import MAX_IMAGE_BYTES, MAX_IMAGES, ExternalRef, Ticket, TicketDraft, TicketStore, new_ticket_id, parse_draft

FEATURE = {
    "kind": "feature",
    "title": "Retry failed HTTP requests",
    "summary": "Callers lose data when a transient 5xx happens; the client should retry.",
    "acceptance_criteria": ["Failed requests are retried up to 3 times with exponential backoff", "A unit test covers the retry path"],
    "constraints": ["No new dependencies"],
    "out_of_scope": ["Retrying POST requests"],
    "affected_areas": ["client/http.py"],
    "priority": "high",
}
BUG = {
    "kind": "bug",
    "title": "Crash on empty config file",
    "summary": "Starting with an empty config.yaml raises a KeyError instead of using defaults.",
    "acceptance_criteria": ["An empty config.yaml loads with defaults", "A regression test fails before the fix and passes after"],
    "repro_steps": ["Create an empty config.yaml", "Run the app"],
    "expected_behavior": "App starts with default settings",
    "actual_behavior": "KeyError: 'server'",
}


PNG = b"\x89PNG\r\n\x1a\n" + b"png-body" * 4
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body" * 4
GIF = b"GIF89a" + b"gif-body" * 4
WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"webp-body" * 4


def image(directory: Path, name: str = "shot.png", data: bytes = PNG) -> Path:
    path = directory / name
    path.write_bytes(data)
    return path


def draft(**overrides) -> dict:
    return {**FEATURE, **overrides}


# ---------------------------------------------------------------- validation


def test_valid_feature_and_bug_parse():
    assert TicketDraft.model_validate(FEATURE).priority == "high"
    bug = TicketDraft.model_validate(BUG)
    assert bug.kind == "bug" and bug.priority == "medium"  # default


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        ({"acceptance_criteria": []}, "acceptance_criteria"),
        ({"acceptance_criteria": ["   ", ""]}, "at least one acceptance criterion"),
        ({"acceptance_criteria": ["ok"]}, "meaningful statements"),
        ({"acceptance_criteria": ["same thing here", "same thing here"]}, "duplicates"),
        ({"title": "  hi "}, "title"),  # padding must not satisfy the minimum length
        ({"summary": "short"}, "summary"),
        ({"kind": "chore"}, "kind"),
        ({"priority": "asap"}, "priority"),
        ({"mystery_field": 1}, "mystery_field"),
    ],
)
def test_invalid_tickets_are_rejected_naming_the_field(overrides, needle):
    with pytest.raises(ConfigError, match=needle):
        parse_draft(json.dumps(draft(**overrides)))


def test_a_bug_needs_a_reproduction():
    for missing in ("repro_steps", "expected_behavior", "actual_behavior"):
        broken = {k: v for k, v in BUG.items() if k != missing}
        with pytest.raises(ConfigError, match=f"a bug ticket needs {missing}"):
            parse_draft(json.dumps(broken))
    with pytest.raises(ConfigError, match="repro_steps, expected_behavior, actual_behavior"):
        parse_draft(json.dumps({k: v for k, v in BUG.items() if k not in ("repro_steps", "expected_behavior", "actual_behavior")}))


def test_malformed_json_gives_a_positioned_error():
    with pytest.raises(ConfigError, match=r"not valid JSON.*line 1"):
        parse_draft("{not json")


def test_whitespace_is_normalised_and_blank_list_items_dropped():
    d = parse_draft(json.dumps(draft(title="  Retry   failed   requests ", constraints=["  keep   it small ", "", "  "])))
    assert d.title == "Retry failed requests" and d.constraints == ["keep it small"]


def test_the_schema_the_interviewer_reads_documents_every_field():
    schema = TicketDraft.model_json_schema()
    assert set(schema["required"]) == {"kind", "title", "summary", "acceptance_criteria"}
    assert all("description" in schema["properties"][f] for f in ("title", "acceptance_criteria", "out_of_scope", "repro_steps"))
    assert "ticket_id" not in schema["properties"]  # platform-assigned, never supplied


# --------------------------------------------------------------------- store


@pytest.fixture
def tickets(project) -> TicketStore:
    return TicketStore(project.tickets_dir)


def test_create_get_list_roundtrip_newest_first(tickets: TicketStore):
    first = tickets.create(TicketDraft.model_validate(FEATURE))
    second = tickets.create(TicketDraft.model_validate(BUG))
    assert first.ticket_id.startswith("tkt-") and first.ticket_id != second.ticket_id
    assert tickets.get(first.ticket_id) == first
    assert [t.ticket_id for t in tickets.list()] == [second.ticket_id, first.ticket_id]
    assert not list(tickets.dir.glob(".tmp-*"))  # atomic writer leaves no temp files


def test_unknown_and_malicious_ids_are_not_found_not_path_traversal(tickets: TicketStore, tmp_path: Path):
    (tmp_path / "outside.json").write_text("{}")
    for bad in ("tkt-nope", "../outside", "..", "a/b", ""):
        with pytest.raises(NotFoundError):
            tickets.get(bad)
        assert not tickets.exists(bad)


def test_a_hand_edited_invalid_ticket_is_reported_not_trusted(tickets: TicketStore):
    t = tickets.create(TicketDraft.model_validate(FEATURE))
    path = tickets.dir / f"{t.ticket_id}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "acceptance_criteria": []}))
    with pytest.raises(ConfigError, match="corrupt or was edited"):
        tickets.get(t.ticket_id)


def test_external_reference_is_persisted(tickets: TicketStore):
    t = tickets.create(TicketDraft.model_validate(FEATURE))
    tickets.add_external(t.ticket_id, ExternalRef(system="plane", external_id="uuid-1", sequence_id=42))
    got = tickets.get(t.ticket_id)
    assert [(e.system, e.external_id, e.sequence_id) for e in got.external] == [("plane", "uuid-1", 42)]


def test_tickets_are_isolated_per_project(home: Home, tmp_path: Path):
    a, b = home.project(tmp_path / "repo-a"), home.project(tmp_path / "repo-b")
    TicketStore(a.tickets_dir).create(TicketDraft.model_validate(FEATURE))
    assert len(TicketStore(a.tickets_dir).list()) == 1 and TicketStore(b.tickets_dir).list() == []


def test_empty_store_lists_nothing(tickets: TicketStore):
    assert tickets.list() == []


def test_ids_have_a_sortable_timestamp_prefix_and_a_fixed_shape():
    # Not asserting uniqueness of random ids here: 16 random bits per second collide by chance (~2% for 50 ids).
    # The real guarantee, that a collision can never overwrite a ticket, is tested below.
    ids = [new_ticket_id() for _ in range(20)]
    assert all(re.fullmatch(r"tkt-\d{8}-\d{6}-[0-9a-f]{4}", i) for i in ids)
    assert [i[:19] for i in ids] == sorted(i[:19] for i in ids)  # the timestamp part never goes backwards


def test_a_colliding_id_is_regenerated_and_never_overwrites_an_existing_ticket(tickets: TicketStore, monkeypatch):
    first = tickets.create(TicketDraft.model_validate(FEATURE))
    fresh = "tkt-20261228-000000-ffff"
    ids = iter([first.ticket_id, first.ticket_id, fresh])  # two collisions, then a free id
    monkeypatch.setattr("auto_mate.tickets.new_ticket_id", lambda: next(ids))
    second = tickets.create(TicketDraft.model_validate({**FEATURE, "title": "A different ticket entirely"}))
    assert second.ticket_id == fresh
    assert tickets.get(first.ticket_id) == first  # the original is intact, not overwritten
    assert {t.ticket_id for t in tickets.list()} == {first.ticket_id, fresh}


# ----------------------------------------------------------- task description


def test_task_description_leads_with_the_title_and_carries_every_hint():
    from auto_mate.tickets import Ticket

    t = Ticket(ticket_id="tkt-1", **BUG, constraints=["keep API stable"], out_of_scope=["rewrite config"], affected_areas=["config.py"])
    text = t.task_description()
    assert text.splitlines()[0] == "Crash on empty config file"  # becomes the commit subject on approval
    for needle in ("tkt-1 (bug, priority medium)", "1. Create an empty config.yaml", "Expected: App starts", "Actual: KeyError", "- config.py", "- keep API stable", "- rewrite config"):
        assert needle in text
    assert "Steps to reproduce" not in Ticket(ticket_id="tkt-2", **FEATURE).task_description()


# ------------------------------------------------------------- task linkage


def test_tasks_link_to_tickets_and_are_found_by_ticket(store: Store):
    store.create_task(make_task("t1", ticket_id="tkt-a"))
    store.create_task(make_task("t2", ticket_id="tkt-a"))
    store.create_task(make_task("t3"))
    assert [t.task_id for t in store.tasks_for_ticket("tkt-a")] == ["t1", "t2"]
    assert store.get_task("t3").ticket_id is None and store.tasks_for_ticket("nope") == []


# ----------------------------------------------------------------- migration

OLD_TASKS_TABLE = """
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY, repository_path TEXT NOT NULL, task_description TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL, status TEXT NOT NULL, current_iteration INTEGER NOT NULL,
    maximum_iterations INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, final_result TEXT,
    base_sha TEXT, branch TEXT, worktree_path TEXT, failure_class TEXT, failure_reason TEXT,
    approval_status TEXT NOT NULL, committed_sha TEXT, pinned_model TEXT, pinned_effort TEXT, pid INTEGER
);
"""


def test_existing_database_without_ticket_id_is_upgraded_without_losing_data(tmp_path: Path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(OLD_TASKS_TABLE)
    db.execute(
        "INSERT INTO tasks VALUES ('old-1','/r','An old task from before tickets','[\"c1\"]','COMPLETED',2,5,"
        "'2026-12-01T00:00:00+00:00','2026-12-01T00:00:00+00:00',NULL,'abc','auto-mate/old-1','/w',NULL,NULL,'approved',NULL,NULL,NULL,NULL)"
    )
    db.commit()
    db.close()

    store = Store(path)  # opening runs the migration
    old = store.get_task("old-1")
    assert old.ticket_id is None and old.task_description == "An old task from before tickets" and old.current_iteration == 2
    store.create_task(make_task("new-1", ticket_id="tkt-x"))
    assert store.get_task("new-1").ticket_id == "tkt-x"
    store.close()
    Store(path).close()  # idempotent: a second open must not fail on the existing column


def test_fresh_database_already_has_the_column():
    assert "ticket_id TEXT" in SCHEMA


# ------------------------------------------------------------ evidence images


@pytest.fixture
def tickets(tmp_path) -> TicketStore:
    return TicketStore(tmp_path / "tickets")


@pytest.mark.parametrize(("data", "mime", "ext"), [(PNG, "image/png", ".png"), (JPEG, "image/jpeg", ".jpg"), (GIF, "image/gif", ".gif"), (WEBP, "image/webp", ".webp")])
def test_images_are_stored_under_generated_names_with_their_hash(tickets: TicketStore, tmp_path, data, mime, ext):
    t = tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path, "My Screenshot (1).bin", data)])
    (a,) = t.attachments
    assert (a.mime, a.file.endswith(ext), a.size) == (mime, True, len(data)) and re.fullmatch(r"[0-9a-f]{16}\.\w+", a.file)
    assert a.name == "My_Screenshot_1" + ext  # display name: cleaned, and the extension follows the CONTENT, not the original name
    assert tickets.read_attachment(t.ticket_id, a) == data
    assert (tickets.attachments_dir(t.ticket_id) / a.file).stat().st_mode & 0o777 == 0o600
    assert tickets.get(t.ticket_id).attachments == [a]


@pytest.mark.parametrize("name", ['q"uote.png', "new\nline.png", ".hidden.png", "semi;colon.png", "ünï cödé.png", "a\r\nX-Evil: 1.png"])
def test_a_hostile_file_name_cannot_reach_the_stored_name_or_a_header(tickets: TicketStore, tmp_path, name):
    t = tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path, name)])
    (a,) = t.attachments
    assert re.fullmatch(r"[A-Za-z0-9._-]+", a.name) and not a.name.startswith(".")  # safe to put in a form header and a prompt
    assert [p.name for p in tickets.attachments_dir(t.ticket_id).iterdir()] == [a.file]  # the copy's name is generated from the content


def test_a_hand_edited_ticket_cannot_point_an_attachment_outside_its_folder(tickets: TicketStore, tmp_path):
    t = tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path)])
    path = tickets.dir / f"{t.ticket_id}.json"
    data = json.loads(path.read_text())
    data["attachments"][0]["file"] = "../../../etc/passwd"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="corrupt or was edited"):
        tickets.get(t.ticket_id)


@pytest.mark.parametrize(("name", "data", "why"), [
    ("notes.png", b"just some text", "not a PNG, JPEG, GIF or WebP"),
    ("vector.png", b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>', "not a PNG, JPEG, GIF or WebP"),
    ("empty.png", b"", "not a PNG, JPEG, GIF or WebP"),
    ("big.png", PNG + b"0" * MAX_IMAGE_BYTES, "larger than"),
])  # fmt: skip
def test_only_real_images_within_the_size_limit_are_accepted(tickets: TicketStore, tmp_path, name, data, why):
    with pytest.raises(ConfigError, match=why):
        tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path, name, data)])
    assert tickets.list() == [] and not tickets.dir.exists()  # nothing was written


def test_a_missing_file_a_directory_and_a_symlink_to_a_non_image_are_refused(tickets: TicketStore, tmp_path):
    secret = tmp_path / "id_rsa"
    secret.write_text("pretend this file holds a private key")
    (tmp_path / "link.png").symlink_to(secret)
    (tmp_path / "dir.png").mkdir()
    for bad, why in (("gone.png", "cannot read image"), ("dir.png", "not a regular file"), ("link.png", "not a PNG")):
        with pytest.raises(ConfigError, match=why):
            tickets.create(TicketDraft.model_validate(FEATURE), [tmp_path / bad])
    assert not tickets.dir.exists()


def test_too_many_and_duplicate_images_are_refused(tickets: TicketStore, tmp_path):
    many = [image(tmp_path, f"{i}.png", PNG + bytes([i])) for i in range(MAX_IMAGES + 1)]
    with pytest.raises(ConfigError, match=f"at most {MAX_IMAGES}"):
        tickets.create(TicketDraft.model_validate(FEATURE), many)
    with pytest.raises(ConfigError, match="same image"):
        tickets.create(TicketDraft.model_validate(FEATURE), [many[0], image(tmp_path, "copy.png", PNG + bytes([0]))])
    assert len(tickets.create(TicketDraft.model_validate(FEATURE), many[:MAX_IMAGES]).attachments) == MAX_IMAGES


def test_a_failure_while_saving_leaves_no_ticket_and_no_stray_images(tickets: TicketStore, tmp_path, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(tickets, "_write", broken)
    with pytest.raises(OSError, match="disk full"):
        tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path)])
    assert not any(tickets.dir.iterdir())


def test_stored_images_are_rechecked_when_used(tickets: TicketStore, tmp_path):
    t = tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path, "a.png", PNG), image(tmp_path, "b.png", PNG + b"2")])
    a, b = t.attachments
    folder = tickets.attachments_dir(t.ticket_id)
    (folder / a.file).write_bytes(PNG[:-1] + b"X")  # same size, different content
    with pytest.raises(ConfigError, match="missing or was changed"):
        tickets.read_attachment(t.ticket_id, a)
    twin = tmp_path / "twin.png"
    twin.write_bytes((folder / b.file).read_bytes())  # byte-for-byte the same image, so only the "is it a link" check can tell
    (folder / b.file).unlink()
    (folder / b.file).symlink_to(twin)  # a link, even to an identical image, is not the stored file
    with pytest.raises(ConfigError, match="missing or was changed"):
        tickets.read_attachment(t.ticket_id, b)


def test_a_ticket_saved_before_images_existed_still_loads_and_mark_uploaded_is_recorded(tickets: TicketStore, tmp_path):
    t = tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path)])
    path = tickets.dir / f"{t.ticket_id}.json"
    data = json.loads(path.read_text())
    del data["attachments"]
    path.write_text(json.dumps(data))
    assert tickets.get(t.ticket_id).attachments == []
    tickets.create(TicketDraft.model_validate(FEATURE))  # and a plain ticket needs no images folder
    t2 = tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path)])
    tickets.mark_uploaded(t2.ticket_id, t2.attachments[0].sha256, "asset-9")
    assert tickets.get(t2.ticket_id).attachments[0].plane_asset_id == "asset-9" and isinstance(tickets.get(t2.ticket_id), Ticket)
