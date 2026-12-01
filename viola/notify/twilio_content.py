"""Create WhatsApp templates in the deployer's Twilio account and track their approval.

Used by ``viola templates sync`` and ``viola templates status``. Talks to the Twilio
Content API with ``TWILIO_ACCOUNT_SID`` / ``TWILIO_AUTH_TOKEN``:

- https://www.twilio.com/docs/content/content-api-resources
- https://www.twilio.com/docs/content/create-templates-with-the-content-template-builder

Results go to ``$VIOLA_DATA_DIR/content_sid_map.json`` (see :mod:`viola.notify.catalog`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from viola.notify.catalog import (
    TemplateDef,
    load_catalogue,
    load_sid_map,
    map_key,
    save_sid_map,
    update_entry,
)

CONTENT_API = "https://content.twilio.com/v1/Content"
ACCOUNTS_API = "https://api.twilio.com/2010-04-01/Accounts.json"

# Twilio approval statuses that mean "already submitted, do not submit again".
_SUBMITTED = frozenset({"approved", "pending", "received", "submitted", "in_review"})
_PENDING = frozenset({"pending", "received", "submitted", "in_review"})
_PLACEHOLDER_PREFIX = "HX" + "0" * 30


class ContentApiError(RuntimeError):
    pass


@dataclass
class TemplateReport:
    key: str
    sid: str | None
    status: str
    action: str
    rejection_reason: str = ""


def summary_status(raw: str) -> str:
    """Collapse Twilio's statuses to approved / pending / rejected / not submitted / other."""
    status = (raw or "").lower()
    if status == "approved":
        return "approved"
    if status in _PENDING:
        return "pending"
    if status == "rejected":
        return "rejected"
    if status in {"", "unsubmitted", "unknown"}:
        return "not submitted"
    return status


def _real_sid(sid: str | None) -> bool:
    return bool(sid) and str(sid).startswith("HX") and not str(sid).startswith(_PLACEHOLDER_PREFIX)


def _samples(template: TemplateDef, locale: str) -> dict[str, str]:
    key = "sample_zh_HK" if locale == "zh_HK" else "sample_en"
    return {
        str(v["index"]): str(v.get(key) or v.get("sample_en") or "sample")
        for v in template.variables
    }


def _types(template: TemplateDef, locale: str) -> dict[str, Any]:
    loc = template.locales[locale]
    if template.content_type == "twilio/quick-reply":
        actions = [{"title": a["title"], "id": a["id"]} for a in loc.actions]
        return {
            "twilio/quick-reply": {"body": loc.body, "actions": actions},
            "twilio/text": {"body": loc.body},
        }
    return {"twilio/text": {"body": loc.body}}


def _approval_name(friendly_name: str) -> str:
    return friendly_name.lower().replace("-", "_")


class ContentClient:
    def __init__(self, http: httpx.Client, account_sid: str, auth_token: str) -> None:
        self.http = http
        self.auth = (account_sid, auth_token)

    def check_auth(self) -> None:
        resp = self.http.get(ACCOUNTS_API, auth=self.auth, params={"PageSize": 1})
        if resp.status_code == 401:
            raise ContentApiError(
                "Twilio rejected TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN (HTTP 401). Use the "
                "live Account SID (AC...) and Auth Token from console.twilio.com, not an API "
                "key secret."
            )
        if resp.status_code >= 400:
            raise ContentApiError(f"Twilio account check failed: HTTP {resp.status_code}")

    def create(self, template: TemplateDef, locale: str) -> str:
        loc = template.locales[locale]
        resp = self.http.post(
            CONTENT_API,
            auth=self.auth,
            json={
                "friendly_name": loc.friendly_name,
                "language": locale,
                "variables": _samples(template, locale),
                "types": _types(template, locale),
            },
        )
        if resp.status_code >= 400:
            raise ContentApiError(
                f"creating {map_key(template.template_id, locale)} failed: "
                f"HTTP {resp.status_code} {resp.text}"
            )
        return str(resp.json()["sid"])

    def approval(self, sid: str) -> tuple[str, str]:
        """``(status, rejection_reason)``; status ``unsubmitted`` when never submitted."""
        resp = self.http.get(f"{CONTENT_API}/{sid}/ApprovalRequests", auth=self.auth)
        if resp.status_code == 404:
            return "unsubmitted", ""
        if resp.status_code >= 400:
            raise ContentApiError(f"approval status for {sid}: HTTP {resp.status_code}")
        wa = resp.json().get("whatsapp") or {}
        return (
            str(wa.get("status") or "unsubmitted").lower(),
            str(wa.get("rejection_reason") or ""),
        )

    def submit(self, sid: str, name: str, category: str) -> str:
        resp = self.http.post(
            f"{CONTENT_API}/{sid}/ApprovalRequests/whatsapp",
            auth=self.auth,
            json={"name": name, "category": category},
        )
        if resp.status_code >= 400:
            raise ContentApiError(
                f"submitting {sid} for WhatsApp approval failed: HTTP {resp.status_code} "
                f"{resp.text}"
            )
        return str(resp.json().get("status") or "received").lower()


def _selected(only: str | None) -> list[tuple[TemplateDef, str]]:
    return [
        (template, locale)
        for template in load_catalogue().values()
        if not only or template.template_id.startswith(only)
        for locale in template.locales
    ]


def sync_templates(
    client: ContentClient | None,
    *,
    submit: bool = True,
    dry_run: bool = False,
    only: str | None = None,
    echo: Callable[[str], None] = print,
) -> list[TemplateReport]:
    """Create missing templates, submit them for approval, and record SIDs and statuses.

    A template whose ``friendly_name`` changed in the yaml is created again (Twilio
    templates cannot be edited). The map is saved after every template, so an
    interrupted run loses nothing.
    """
    if not dry_run:
        if client is None:
            raise ContentApiError("a Twilio client is required unless dry_run is set")
        client.check_auth()
    sid_map = load_sid_map()
    reports: list[TemplateReport] = []
    for template, locale in _selected(only):
        key = map_key(template.template_id, locale)
        loc = template.locales[locale]
        entry = sid_map.get(key) or {}
        sid = str(entry.get("sid") or "")
        same_name = entry.get("friendly_name") in (None, loc.friendly_name)
        action = "kept"
        if not (_real_sid(sid) and same_name):
            if dry_run:
                echo(f"[dry-run] would create {key} ({loc.friendly_name})")
                reports.append(TemplateReport(key, None, "not created", "would create"))
                continue
            sid = client.create(template, locale)
            action = "created"
            update_entry(sid_map, key, sid=sid, friendly_name=loc.friendly_name,
                         status="unsubmitted", rejection_reason="")
            save_sid_map(sid_map)
            echo(f"created {key} -> {sid}")
        if dry_run:
            reports.append(TemplateReport(key, sid, str(entry.get("status") or "unknown"), action))
            continue

        status, rejection = client.approval(sid)
        if submit and status not in _SUBMITTED and status != "rejected":
            status = client.submit(sid, _approval_name(loc.friendly_name), template.category)
            action = "submitted" if action == "kept" else "created + submitted"
            echo(f"submitted {key} for WhatsApp approval ({status})")
        elif status == "rejected":
            echo(
                f"{key} was rejected ({rejection or 'no reason given'}): change its body and "
                "friendly_name (e.g. add _v2) and run sync again"
            )
        update_entry(sid_map, key, sid=sid, friendly_name=loc.friendly_name, status=status,
                     rejection_reason=rejection)
        save_sid_map(sid_map)
        reports.append(TemplateReport(key, sid, status, action, rejection))
    return reports


def approval_statuses(
    client: ContentClient,
    *,
    only: str | None = None,
) -> list[TemplateReport]:
    """Ask Twilio for each template's approval status. Read-only: the map is not saved."""
    sid_map = load_sid_map()
    reports: list[TemplateReport] = []
    for template, locale in _selected(only):
        key = map_key(template.template_id, locale)
        sid = str((sid_map.get(key) or {}).get("sid") or "")
        if not _real_sid(sid):
            reports.append(TemplateReport(key, None, "not created", "run `viola templates sync`"))
            continue
        status, rejection = client.approval(sid)
        reports.append(TemplateReport(key, sid, status, "checked", rejection))
    return reports


def refresh_status(
    client: ContentClient,
    *,
    only: str | None = None,
) -> list[TemplateReport]:
    """Ask Twilio for each template's approval status and refresh the map."""
    reports = approval_statuses(client, only=only)
    sid_map = load_sid_map()
    for report in reports:
        if report.sid:
            update_entry(sid_map, report.key, status=report.status,
                         rejection_reason=report.rejection_reason)
    save_sid_map(sid_map)
    return reports
