"""Plane work-item client (stdlib only: no new dependency).

API facts, from https://developers.plane.so (not yet verified against a live Plane workspace):
``POST /api/v1/workspaces/{workspace_slug}/projects/{project_id}/work-items/`` with header ``X-API-Key``;
only ``name`` is required; ``external_source``/``external_id`` link to another system; 60 requests/minute.
Images: ``POST .../work-items/{id}/attachments/`` (name, type, size) answers ``upload_data`` {url, fields} and ``asset_id``;
the bytes go as multipart form-data (fields first, ``file`` last) to that storage url, with no API key; then
``PATCH .../attachments/{asset_id}/`` with ``is_uploaded: true``. The reply keys come from Plane's source, the rest from
its docs; none of it is verified against a live workspace.
"""

from __future__ import annotations

import html
import json
import os
import re
import secrets
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

from auto_mate import __version__
from auto_mate.config import _LOCAL_HOSTS, PlaneConfig
from auto_mate.errors import ConfigError, IntegrationError
from auto_mate.redact import redact
from auto_mate.tickets import ExternalRef, Ticket, TicketStore

EXTERNAL_SOURCE = "auto-mate"
_MAX_BODY = 1_000_000
_ERROR_EXCERPT = 300
_ID = re.compile(r"[A-Za-z0-9_-]+")
_FIELD = re.compile(r"[A-Za-z0-9._-]+")
_S3_CODE = re.compile(rb"<Code>([A-Za-z0-9]+)</Code>")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib resends custom headers (our API key) to a redirect target. Refuse to follow redirects at all."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _upload_credentials(raw: bytes) -> tuple[str, dict[str, str], str]:
    """(storage url, form fields, attachment id) from Plane's reply, or an error if it is not exactly that. The fields
    are a credential and are never printed or logged."""
    bad = IntegrationError("Plane's upload credentials were not in the expected shape (upload_data.url, upload_data.fields, asset_id); nothing was uploaded")
    try:
        data = json.loads(raw)
        url, fields, asset_id = data["upload_data"]["url"], data["upload_data"]["fields"], data["asset_id"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise bad from None
    if not (isinstance(url, str) and isinstance(asset_id, str) and _ID.fullmatch(asset_id) and isinstance(fields, dict)):
        raise bad
    if not all(isinstance(k, str) and _FIELD.fullmatch(k) and k.lower() != "file" and isinstance(v, str) for k, v in fields.items()):
        raise bad
    return url, fields, asset_id


def ticket_html(ticket: Ticket) -> str:
    """Plane renders `description_html`. Everything user-supplied is escaped."""
    e = html.escape

    def section(title: str, items: list[str], ordered: bool = False) -> str:
        if not items:
            return ""
        tag = "ol" if ordered else "ul"
        return f"<h3>{e(title)}</h3><{tag}>" + "".join(f"<li>{e(i)}</li>" for i in items) + f"</{tag}>"

    parts = [f"<h3>Summary</h3><p>{e(ticket.summary)}</p>"]
    if ticket.kind == "bug":
        parts += [section("Steps to reproduce", ticket.repro_steps, ordered=True),
                  f"<h3>Expected</h3><p>{e(ticket.expected_behavior or '')}</p>",
                  f"<h3>Actual</h3><p>{e(ticket.actual_behavior or '')}</p>"]  # fmt: skip
    parts += [
        section("Acceptance criteria", ticket.acceptance_criteria),
        section("Constraints", ticket.constraints),
        section("Out of scope", ticket.out_of_scope),
        section("Affected areas", ticket.affected_areas),
        f"<p><em>Created from Auto-Mate ticket {e(ticket.ticket_id)} ({e(ticket.kind)}).</em></p>",
    ]  # fmt: skip
    return "".join(parts)


class PlaneClient:
    def __init__(self, cfg: PlaneConfig, environ: Mapping[str, str] | None = None) -> None:
        self.cfg = cfg
        self._environ = os.environ if environ is None else environ

    # ---------------------------------------------------------------- plumbing

    @property
    def collection_url(self) -> str:
        c = self.cfg
        return f"{c.base_url}/api/v1/workspaces/{quote(c.workspace_slug)}/projects/{quote(c.project_id)}/work-items/"

    def api_key_present(self) -> bool:
        return bool(self._environ.get(self.cfg.api_key_env, "").strip())

    def _api_key(self) -> str:
        key = self._environ.get(self.cfg.api_key_env, "").strip()
        if not key:
            raise ConfigError(
                f"Plane API key not found: set the {self.cfg.api_key_env} environment variable "
                "(Plane: Profile Settings > Personal Access Tokens). It is never read from a config file."
            )
        return key

    def _request(self, method: str, body: dict[str, Any] | None = None, url: str | None = None) -> tuple[int, bytes]:
        headers = {"X-API-Key": self._api_key(), "Accept": "application/json", "User-Agent": f"auto-mate/{__version__}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url or self.collection_url, data=data, method=method, headers=headers)  # noqa: S310 - scheme validated in config
        try:
            with _OPENER.open(request, timeout=self.cfg.timeout_seconds) as response:
                return response.status, response.read(_MAX_BODY)
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc) from None  # `from None`: the original carries request headers
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise IntegrationError(f"could not reach Plane at {self.cfg.base_url}: {redact(str(reason))}") from None

    def _http_error(self, exc: urllib.error.HTTPError) -> IntegrationError:
        code = exc.code
        try:
            raw = exc.read(_ERROR_EXCERPT * 4).decode(errors="replace")
        except OSError:
            raw = ""
        detail = raw
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                detail = str(parsed.get("detail") or parsed.get("error") or parsed)
        except json.JSONDecodeError:
            pass
        detail = redact(detail)[:_ERROR_EXCERPT]
        c = self.cfg
        if code in (401, 403):
            return IntegrationError(f"Plane rejected the API key (HTTP {code}). Check ${c.api_key_env} and that the key can write work items (scope projects.work_items:write).")
        if code == 404:
            return IntegrationError(f"Plane could not find workspace {c.workspace_slug!r} / project {c.project_id!r} (HTTP 404). Check integrations.plane workspace_slug, project_id and base_url.")
        if code == 409:
            return IntegrationError(f"Plane reports a conflict, so this ticket may already exist there as a work item: {detail}")
        if code == 429:
            reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            when = ""
            if reset and reset.isdigit():
                when = f"; the limit resets at {datetime.fromtimestamp(int(reset), UTC):%H:%M:%S} UTC"
            return IntegrationError(f"Plane rate limit reached (60 requests/minute){when}")
        if 300 <= code < 400:
            return IntegrationError(f"Plane redirected the request (HTTP {code}); redirects are not followed so the API key is never forwarded. Check base_url.")
        if code >= 500:
            return IntegrationError(f"Plane had a server error (HTTP {code}); try again later. {detail}".strip())
        return IntegrationError(f"Plane returned HTTP {code}: {detail}")

    # --------------------------------------------------------------------- API

    def check(self) -> None:
        """Read-only: confirms the URL, workspace, project and key work, without creating anything."""
        self._request("GET")

    def attach_file(self, work_item_id: str, name: str, mime: str, data: bytes) -> str:
        """Plane's presigned upload, in three steps: ask Plane for upload credentials, POST the bytes to the storage address
        it names, tell Plane the file arrived. Returns the attachment id. Plane chooses the storage host, so the API key is
        never sent there and redirects are not followed."""
        item_url = f"{self.collection_url}{quote(work_item_id, safe='')}/attachments/"
        _, raw = self._request("POST", {"name": name, "type": mime, "size": len(data), "external_source": EXTERNAL_SOURCE}, url=item_url)
        url, fields, asset_id = _upload_credentials(raw)
        self._upload_to_storage(url, fields, name, mime, data)
        self._request("PATCH", {"is_uploaded": True}, url=f"{item_url}{asset_id}/")
        return asset_id

    def _upload_to_storage(self, url: str, fields: dict[str, str], name: str, mime: str, data: bytes) -> None:
        target = urlparse(url)
        if (target.scheme != "https" and not (target.scheme == "http" and target.hostname in _LOCAL_HOSTS)) or not target.hostname or target.username or target.password:
            raise IntegrationError(
                f"Plane named an upload address that is not a plain https URL ({target.scheme or '?'}://{target.hostname or '?'}), so the image was not sent. "
                "Plane's file storage must be reachable over https (a self-hosted Plane with plain-http storage is refused)."
            )
        boundary = secrets.token_hex(16)
        body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
        body += data + f"\r\n--{boundary}--\r\n".encode()
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": f"auto-mate/{__version__}"}  # no API key: the credentials are in the form
        request = urllib.request.Request(url, data=body, method="POST", headers=headers)  # noqa: S310 - scheme checked above
        where = target.hostname
        try:
            with _OPENER.open(request, timeout=self.cfg.timeout_seconds) as response:
                if not 200 <= response.status < 300:
                    raise IntegrationError(f"the file storage at {where} answered HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            code = _S3_CODE.search(exc.read(2000))
            why = f" ({code.group(1).decode()})" if code else ""
            redirected = " It redirected the upload, and redirects are not followed." if 300 <= exc.code < 400 else ""
            raise IntegrationError(f"the file storage at {where} rejected the upload with HTTP {exc.code}{why}.{redirected}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise IntegrationError(f"could not reach the file storage at {where}: {redact(str(getattr(exc, 'reason', exc)))}") from None

    def create_work_item(self, ticket: Ticket) -> ExternalRef:
        status, raw = self._request("POST", {
            "name": ticket.title, "description_html": ticket_html(ticket), "priority": ticket.priority,
            "external_source": EXTERNAL_SOURCE, "external_id": ticket.ticket_id,
        })  # fmt: skip
        try:
            data = json.loads(raw)
            work_item_id, sequence = data["id"], data.get("sequence_id")
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise IntegrationError(f"Plane answered HTTP {status} but the response was not a work item: {redact(raw[:_ERROR_EXCERPT].decode(errors='replace'))}") from exc
        if not isinstance(work_item_id, str) or not work_item_id:
            raise IntegrationError(f"Plane answered HTTP {status} without a work item id")
        return ExternalRef(system="plane", external_id=work_item_id, sequence_id=sequence if isinstance(sequence, int) else None)


def publish(tickets: TicketStore, client: PlaneClient, ticket_id: str) -> ExternalRef:
    """Create the Plane work item once, then upload the ticket's images. A ticket that already has a Plane reference is
    never created again; publishing it again only uploads the images that did not make it the first time."""
    ticket = tickets.get(ticket_id)
    ref = next((r for r in ticket.external if r.system == "plane"), None)
    pending = [a for a in ticket.attachments if not a.plane_asset_id]
    if ref and not pending:
        raise ConfigError(f"ticket {ticket_id} was already published to Plane; refusing to create a duplicate")
    files = [(a, tickets.read_attachment(ticket_id, a)) for a in pending]  # verified before anything is sent: no half-published ticket
    if ref is None:
        ref = client.create_work_item(ticket)
        try:
            tickets.add_external(ticket_id, ref)
        except Exception as exc:
            raise IntegrationError(
                f"the Plane work item WAS created (id {ref.external_id}) but saving its link to ticket {ticket_id} failed: {exc}. "
                "Do not publish again; add the link by hand or delete the work item in Plane."
            ) from exc
    for attachment, data in files:
        try:
            asset_id = client.attach_file(ref.external_id, attachment.name, attachment.mime, data)
            tickets.mark_uploaded(ticket_id, attachment.sha256, asset_id)
        except Exception as exc:
            raise IntegrationError(
                f"the Plane work item exists (id {ref.external_id}) but uploading {attachment.name} failed: {exc}. "
                f"Run `auto-mate ticket publish {ticket_id}` again to upload the remaining images; the work item is not created twice."
            ) from exc
    return ref
