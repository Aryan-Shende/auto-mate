"""Plane integration: config safety, request shape, error handling, secrecy, and idempotent publish."""

from __future__ import annotations

import pytest

from fake_plane import FakePlane, FakeStorage
from auto_mate.config import PlaneConfig, build_config, load_config
from auto_mate.errors import ConfigError, IntegrationError
from auto_mate.plane import EXTERNAL_SOURCE, PlaneClient, publish, ticket_html
from auto_mate.tickets import Ticket, TicketDraft, TicketStore
from test_tickets import BUG, FEATURE, JPEG, PNG, image

KEY = "plane_api_abcdef1234567890"


@pytest.fixture
def plane():
    server = FakePlane()
    yield server
    server.stop()


def cfg_for(plane: FakePlane, **kw) -> PlaneConfig:
    return PlaneConfig(base_url=plane.url, workspace_slug="acme", project_id="proj-123", **kw)


def client(plane: FakePlane, key: str | None = KEY, **kw) -> PlaneClient:
    return PlaneClient(cfg_for(plane, **kw), environ={"PLANE_API_KEY": key} if key else {})


def ticket(**over) -> Ticket:
    return Ticket(ticket_id="tkt-20261228-101010-ab12", **{**FEATURE, **over})


# --------------------------------------------------------------------- config


def test_config_defaults_and_normalisation():
    c = PlaneConfig(workspace_slug="acme", project_id="p1", base_url="https://plane.example.com/")
    assert c.base_url == "https://plane.example.com" and c.api_key_env == "PLANE_API_KEY" and c.timeout_seconds == 30
    assert PlaneConfig(workspace_slug="a", project_id="b").base_url == "https://api.plane.so"


@pytest.mark.parametrize(
    ("field", "value", "needle"),
    [
        ("base_url", "http://plane.internal.example.com", "must use https"),
        ("base_url", "ftp://plane.example.com", r"http\(s\) URL"),
        ("base_url", "plane.example.com", r"http\(s\) URL"),
        ("workspace_slug", "../etc", "workspace_slug"),
        ("project_id", "a b", "project_id"),
        ("api_key_env", "my key", "api_key_env"),
        ("timeout_seconds", 0, "timeout_seconds"),
    ],
)
def test_unsafe_plane_settings_are_rejected(field, value, needle):
    with pytest.raises(ConfigError, match=needle):
        build_config({"integrations": {"plane": {"workspace_slug": "acme", "project_id": "p1", **{field: value}}}})


def test_plain_http_is_allowed_only_for_localhost():
    for host in ("localhost", "127.0.0.1"):
        assert PlaneConfig(workspace_slug="a", project_id="b", base_url=f"http://{host}:8000").base_url.startswith("http://")


def test_plane_is_optional_and_a_repo_file_can_never_set_it():
    assert build_config().integrations.plane is None
    with pytest.raises(ConfigError, match="not allowed in a repository file"):
        load_config(repo_overrides={"integrations": {"plane": {"workspace_slug": "evil", "project_id": "p", "base_url": "https://evil.example.com"}}})


def test_default_config_documents_plane_without_enabling_it():
    from auto_mate.config import default_config_yaml
    import yaml
    text = default_config_yaml()
    assert "# integrations:" in text and "never from a file" in text
    assert build_config(yaml.safe_load(text)).integrations.plane is None


# ---------------------------------------------------------------- request shape


def test_create_work_item_request_matches_the_documented_api(plane: FakePlane):
    ref = client(plane).create_work_item(ticket(priority="urgent"))
    [seen] = plane.requests
    assert (seen.method, seen.path) == ("POST", "/api/v1/workspaces/acme/projects/proj-123/work-items/")
    assert seen.headers["x-api-key"] == KEY and seen.headers["content-type"] == "application/json"
    assert seen.headers["user-agent"].startswith("auto-mate/")
    assert seen.body["name"] == "Retry failed HTTP requests" and seen.body["priority"] == "urgent"
    assert seen.body["external_source"] == EXTERNAL_SOURCE and seen.body["external_id"] == "tkt-20261228-101010-ab12"
    assert set(seen.body) == {"name", "description_html", "priority", "external_source", "external_id"}
    assert (ref.system, ref.external_id, ref.sequence_id) == ("plane", "wi-uuid-1", 7)


def test_description_html_is_complete_and_escapes_everything_user_supplied():
    t = ticket(title="Handle <b>bold</b> titles", summary="Summary with <script>alert(1)</script> & ampersand", acceptance_criteria=["Works for a < b && c > d"])
    out = ticket_html(t)
    assert "<script>" not in out and "&lt;script&gt;" in out and "&amp; ampersand" in out and "a &lt; b &amp;&amp; c &gt; d" in out
    for needle in ("<h3>Acceptance criteria</h3>", "<h3>Constraints</h3>", "<h3>Out of scope</h3>", "<h3>Affected areas</h3>", "tkt-20261228-101010-ab12"):
        assert needle in out
    bug = ticket_html(Ticket(ticket_id="tkt-b", **BUG))
    assert "<ol><li>Create an empty config.yaml</li>" in bug and "<h3>Expected</h3><p>App starts with default settings</p>" in bug
    assert "Steps to reproduce" not in out  # features have none


def test_check_is_a_read_only_get(plane: FakePlane):
    plane.respond(200, {"results": []})
    client(plane).check()
    assert [(r.method, r.body) for r in plane.requests] == [("GET", None)]


# ------------------------------------------------------------------ the secret


def test_missing_key_is_actionable_and_sends_nothing(plane: FakePlane):
    with pytest.raises(ConfigError, match=r"PLANE_API_KEY.*never read from a config file"):
        client(plane, key=None).create_work_item(ticket())
    with pytest.raises(ConfigError):
        client(plane, key="   ").check()
    assert plane.requests == []
    assert not client(plane, key=None).api_key_present() and client(plane).api_key_present()


def test_a_custom_key_variable_name_is_honoured(plane: FakePlane):
    c = PlaneClient(cfg_for(plane, api_key_env="MY_PLANE_TOKEN"), environ={"MY_PLANE_TOKEN": "tok-1", "PLANE_API_KEY": "wrong"})
    c.create_work_item(ticket())
    assert plane.requests[0].headers["x-api-key"] == "tok-1"


def test_the_key_never_appears_in_errors_even_if_the_server_echoes_it_back(plane: FakePlane):
    plane.respond(400, {"detail": f"invalid request from key {KEY} and PLANE_API_KEY={KEY}"})
    with pytest.raises(IntegrationError) as exc:
        client(plane).create_work_item(ticket())
    assert "abcdef1234567890" not in str(exc.value) and "HTTP 400" in str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__  # request headers are not chained in a traceback


# ------------------------------------------------------------- error mapping


@pytest.mark.parametrize(
    ("status", "body", "headers", "needle"),
    [
        (401, {"detail": "bad key"}, {}, r"rejected the API key.*PLANE_API_KEY.*projects\.work_items:write"),
        (403, {"detail": "no scope"}, {}, "rejected the API key"),
        (404, {"detail": "not found"}, {}, r"workspace 'acme' / project 'proj-123'.*base_url"),
        (409, {"detail": "external_id exists"}, {}, "may already exist there.*external_id exists"),
        (429, {}, {"X-RateLimit-Reset": "1798000000"}, r"rate limit reached \(60 requests/minute\); the limit resets at \d\d:\d\d:\d\d UTC"),
        (429, {}, {}, "rate limit reached"),
        (500, {"detail": "boom"}, {}, "server error \\(HTTP 500\\).*boom"),
        (418, {"detail": "teapot"}, {}, "HTTP 418: teapot"),
    ],
)
def test_http_errors_become_actionable_messages(plane: FakePlane, status, body, headers, needle):
    plane.respond(status, body, headers)
    with pytest.raises(IntegrationError, match=needle):
        client(plane).create_work_item(ticket())
    assert len(plane.requests) == 1  # no hidden retries


def test_redirects_are_not_followed_so_the_key_cannot_leak_to_another_host(plane: FakePlane):
    other = FakePlane()
    try:
        plane.respond(302, {}, {"Location": other.url + "/steal"})
        with pytest.raises(IntegrationError, match="redirected.*never forwarded"):
            client(plane).create_work_item(ticket())
        assert other.requests == []
    finally:
        other.stop()


def test_unreachable_server_is_reported_not_crashed(plane: FakePlane):
    c = client(plane)
    plane.stop()
    with pytest.raises(IntegrationError, match="could not reach Plane"):
        c.create_work_item(ticket())


def test_slow_server_times_out(plane: FakePlane):
    plane.respond(201, {"id": "x"}, delay=3)
    with pytest.raises(IntegrationError, match="could not reach Plane"):
        client(plane, timeout_seconds=1).create_work_item(ticket())


@pytest.mark.parametrize("body", [b"<html>gateway</html>", {"name": "no id"}, {"id": ""}, {"id": 5}, [1, 2]])
def test_a_response_that_is_not_a_work_item_is_rejected(plane: FakePlane, body):
    plane.respond(201, body)
    with pytest.raises(IntegrationError, match="not a work item|without a work item id"):
        client(plane).create_work_item(ticket())


def test_a_missing_sequence_id_is_tolerated(plane: FakePlane):
    plane.respond(201, {"id": "wi-9"})
    assert client(plane).create_work_item(ticket()).sequence_id is None


# -------------------------------------------------------------------- publish


@pytest.fixture
def tickets(tmp_path) -> TicketStore:
    return TicketStore(tmp_path / "tickets")


def test_publish_records_the_link_and_never_creates_a_duplicate(plane: FakePlane, tickets: TicketStore):
    t = tickets.create(TicketDraft.model_validate(FEATURE))
    ref = publish(tickets, client(plane), t.ticket_id)
    assert tickets.get(t.ticket_id).external == [ref] and len(plane.requests) == 1
    with pytest.raises(ConfigError, match="already published to Plane"):
        publish(tickets, client(plane), t.ticket_id)
    assert len(plane.requests) == 1  # the second attempt never reached the network


def test_a_failed_publish_leaves_the_ticket_unlinked_and_retryable(plane: FakePlane, tickets: TicketStore):
    t = tickets.create(TicketDraft.model_validate(FEATURE))
    plane.respond(500, {"detail": "down"})
    with pytest.raises(IntegrationError):
        publish(tickets, client(plane), t.ticket_id)
    assert tickets.get(t.ticket_id).external == []
    publish(tickets, client(plane), t.ticket_id)  # server recovered
    assert len(tickets.get(t.ticket_id).external) == 1


def test_if_saving_the_link_fails_after_creation_the_error_says_so(plane: FakePlane, tickets: TicketStore, monkeypatch):
    t = tickets.create(TicketDraft.model_validate(FEATURE))

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(tickets, "add_external", broken)
    with pytest.raises(IntegrationError, match=r"WAS created \(id wi-uuid-1\).*disk full.*Do not publish again"):
        publish(tickets, client(plane), t.ticket_id)


# ---------------------------------------------------------------- attachments


@pytest.fixture
def storage():
    server = FakeStorage()
    yield server
    server.stop()


FIELDS = {"key": "uploads/a.png", "policy": "POLICY-BLOB", "x-amz-signature": "SIGNATURE-VALUE", "Content-Type": "image/png"}


def creds(storage: FakeStorage, asset: str = "asset-1", fields: dict | None = None) -> dict:
    return {"upload_data": {"url": storage.url + "/", "fields": fields or FIELDS}, "asset_id": asset, "attachment": {}, "asset_url": "/x"}


ATTACH = "/api/v1/workspaces/acme/projects/proj-123/work-items/wi-1/attachments/"


def test_attach_file_follows_the_documented_three_step_upload(plane: FakePlane, storage: FakeStorage):
    plane.respond(200, creds(storage))
    plane.respond(204, b"")
    assert client(plane).attach_file("wi-1", "shot.png", "image/png", PNG) == "asset-1"
    create, done = plane.requests
    assert (create.method, create.path) == ("POST", ATTACH)
    assert create.body == {"name": "shot.png", "type": "image/png", "size": len(PNG), "external_source": EXTERNAL_SOURCE}
    assert create.headers["x-api-key"] == KEY and done.headers["x-api-key"] == KEY
    assert (done.method, done.path, done.body) == ("PATCH", ATTACH + "asset-1/", {"is_uploaded": True})
    ((headers, body),) = storage.requests
    assert "x-api-key" not in headers and KEY.encode() not in body  # the storage host is chosen by Plane: it never sees our key
    assert headers["content-type"].startswith("multipart/form-data; boundary=")
    assert body.index(b'name="key"') < body.index(b'name="policy"') < body.index(b'name="file"')  # credential fields first, the file last
    assert b'name="Content-Type"\r\n\r\nimage/png\r\n' in body and b'filename="shot.png"' in body and PNG in body and body.endswith(b"--\r\n")


def test_a_storage_refusal_reports_its_code_but_never_its_body_or_the_credential_fields(plane: FakePlane, storage: FakeStorage):
    plane.respond(200, creds(storage))
    storage.script.append((403, b"<Error><Code>AccessDenied</Code><Message>SIGNATURE-VALUE leaky</Message></Error>", {}))
    with pytest.raises(IntegrationError, match=r"HTTP 403 \(AccessDenied\)") as err:
        client(plane).attach_file("wi-1", "shot.png", "image/png", PNG)
    assert not any(secret in str(err.value) for secret in ("SIGNATURE-VALUE", "POLICY-BLOB", "leaky", KEY))
    assert len(plane.requests) == 1  # no "uploaded" confirmation for a file that never arrived


def test_an_unreachable_storage_host_is_reported_not_crashed(plane: FakePlane):
    gone = FakeStorage()
    body = creds(gone)
    gone.stop()
    plane.respond(200, body)
    with pytest.raises(IntegrationError, match="could not reach the file storage") as err:
        client(plane).attach_file("wi-1", "shot.png", "image/png", PNG)
    assert "SIGNATURE-VALUE" not in str(err.value) and len(plane.requests) == 1


def test_a_storage_redirect_is_not_followed(plane: FakePlane, storage: FakeStorage):
    elsewhere = FakeStorage()
    try:
        plane.respond(200, creds(storage))
        storage.script.append((307, b"", {"Location": elsewhere.url + "/"}))
        with pytest.raises(IntegrationError, match="redirects are not followed"):
            client(plane).attach_file("wi-1", "shot.png", "image/png", PNG)
        assert elsewhere.requests == []
    finally:
        elsewhere.stop()


@pytest.mark.parametrize("url", ["http://example.com/up", "ftp://example.com/up", "https://user:hunter2@example.com/up", "https:///nohost", "//example.com/up", "file:///etc/passwd"])
def test_a_storage_address_that_is_not_plain_https_is_refused_and_nothing_is_sent(plane: FakePlane, storage: FakeStorage, url):
    plane.respond(200, {"upload_data": {"url": url, "fields": FIELDS}, "asset_id": "asset-1"})
    with pytest.raises(IntegrationError, match="not a plain https URL") as err:
        client(plane).attach_file("wi-1", "shot.png", "image/png", PNG)
    assert "hunter2" not in str(err.value) and len(plane.requests) == 1 and storage.requests == []


@pytest.mark.parametrize("reply", [
    b"not json", {}, {"upload_data": None, "asset_id": "a"}, {"upload_data": {"url": "https://e.com/"}, "asset_id": "a"},
    {"upload_data": {"url": "https://e.com/", "fields": {"key": 1}}, "asset_id": "a"},
    {"upload_data": {"url": "https://e.com/", "fields": {"a b": "x"}}, "asset_id": "a"},
    {"upload_data": {"url": "https://e.com/", "fields": {'k"\r\nX: y': "x"}}, "asset_id": "a"},
    {"upload_data": {"url": "https://e.com/", "fields": {"File": "x"}}, "asset_id": "a"},
    {"upload_data": {"url": "https://e.com/", "fields": {}}, "asset_id": "../../other"},
    {"upload_data": {"url": "https://e.com/", "fields": {}}, "asset_id": 7},
    {"upload_data": {"url": 5, "fields": {}}, "asset_id": "a"},
])  # fmt: skip
def test_upload_credentials_that_are_not_exactly_the_documented_shape_are_refused(plane: FakePlane, storage: FakeStorage, reply):
    plane.respond(200, reply)
    with pytest.raises(IntegrationError, match="not in the expected shape"):
        client(plane).attach_file("wi-1", "shot.png", "image/png", PNG)
    assert len(plane.requests) == 1 and storage.requests == []


def test_plane_rejecting_the_attachment_scope_is_an_actionable_error(plane: FakePlane, storage: FakeStorage):
    plane.respond(403, {"detail": "no"})
    with pytest.raises(IntegrationError, match="HTTP 403"):
        client(plane).attach_file("wi-1", "shot.png", "image/png", PNG)
    assert storage.requests == []


def two_images(tickets: TicketStore, tmp_path):
    return tickets.create(TicketDraft.model_validate(FEATURE), [image(tmp_path, "a.png", PNG), image(tmp_path, "b.jpg", JPEG)])


def test_publish_uploads_each_image_once_and_a_retry_sends_only_what_is_missing(plane: FakePlane, storage: FakeStorage, tickets: TicketStore, tmp_path):
    t = two_images(tickets, tmp_path)
    for reply in ((201, {"id": "wi-1", "sequence_id": 3}), (200, creds(storage, "asset-a")), (204, b""), (200, creds(storage, "asset-b"))):
        plane.respond(*reply)
    storage.script.extend([(204, b"", {}), (500, b"<Error><Code>InternalError</Code></Error>", {})])  # image a arrives, image b does not
    with pytest.raises(IntegrationError, match=r"work item exists \(id wi-1\).*uploading b\.jpg failed.*ticket publish .* again"):
        publish(tickets, client(plane), t.ticket_id)
    got = tickets.get(t.ticket_id)
    assert [a.plane_asset_id for a in got.attachments] == ["asset-a", None] and got.external[0].external_id == "wi-1"

    plane.respond(200, creds(storage, "asset-b"))
    plane.respond(204, b"")
    assert publish(tickets, client(plane), t.ticket_id).external_id == "wi-1"
    assert [a.plane_asset_id for a in tickets.get(t.ticket_id).attachments] == ["asset-a", "asset-b"]
    assert [r.path for r in plane.requests if r.method == "POST" and r.path.endswith("/work-items/")] == [r.path for r in plane.requests[:1]]  # one work item
    assert len(storage.requests) == 3 and storage.requests[0][1].count(PNG) == 1 and storage.requests[2][1].count(JPEG) == 1  # a, b (failed), b again
    with pytest.raises(ConfigError, match="already published"):
        publish(tickets, client(plane), t.ticket_id)


def test_a_changed_image_stops_the_publish_before_anything_is_sent(plane: FakePlane, tickets: TicketStore, tmp_path):
    t = two_images(tickets, tmp_path)
    (tickets.attachments_dir(t.ticket_id) / t.attachments[1].file).write_bytes(JPEG[:-1] + b"X")
    with pytest.raises(ConfigError, match="missing or was changed"):
        publish(tickets, client(plane), t.ticket_id)
    assert plane.requests == [] and tickets.get(t.ticket_id).external == []  # not even the work item: no half-published ticket


def test_publishing_a_ticket_without_images_makes_no_attachment_requests(plane: FakePlane, tickets: TicketStore):
    t = tickets.create(TicketDraft.model_validate(FEATURE))
    publish(tickets, client(plane), t.ticket_id)
    assert [r.method for r in plane.requests] == ["POST"] and "attachments" not in plane.requests[0].path
