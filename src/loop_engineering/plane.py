"""Plane work-item client (stdlib only: no new dependency).

API facts, from https://developers.plane.so (not yet verified against a live Plane workspace):
``POST /api/v1/workspaces/{workspace_slug}/projects/{project_id}/work-items/`` with header ``X-API-Key``;
only ``name`` is required; ``external_source``/``external_id`` link to another system; 60 requests/minute.
"""

from __future__ import annotations

import html
import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from loop_engineering import __version__
from loop_engineering.config import PlaneConfig
from loop_engineering.errors import ConfigError, IntegrationError
from loop_engineering.redact import redact
from loop_engineering.tickets import ExternalRef, Ticket, TicketStore

EXTERNAL_SOURCE = "loop-engineering"
_MAX_BODY = 1_000_000
_ERROR_EXCERPT = 300


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib resends custom headers (our API key) to a redirect target. Refuse to follow redirects at all."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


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
        f"<p><em>Created from Loop Engineering ticket {e(ticket.ticket_id)} ({e(ticket.kind)}).</em></p>",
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

    def _request(self, method: str, body: dict[str, Any] | None = None) -> tuple[int, bytes]:
        headers = {"X-API-Key": self._api_key(), "Accept": "application/json", "User-Agent": f"loop-engineering/{__version__}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.collection_url, data=data, method=method, headers=headers)  # noqa: S310 - scheme validated in config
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
    """Create the Plane work item once. A ticket that already has a Plane reference is never sent again."""
    ticket = tickets.get(ticket_id)
    if any(ref.system == "plane" for ref in ticket.external):
        raise ConfigError(f"ticket {ticket_id} was already published to Plane; refusing to create a duplicate")
    ref = client.create_work_item(ticket)
    try:
        tickets.add_external(ticket_id, ref)
    except Exception as exc:
        raise IntegrationError(
            f"the Plane work item WAS created (id {ref.external_id}) but saving its link to ticket {ticket_id} failed: {exc}. "
            "Do not publish again; add the link by hand or delete the work item in Plane."
        ) from exc
    return ref
