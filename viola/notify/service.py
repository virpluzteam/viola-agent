"""``notify.send``: proactive WhatsApp messages that follow the 24-hour rule.

Decision order:

1. Inside the 24-hour window and ``fallback_text`` given → send the text.
2. Otherwise, a ``template_id`` whose ContentSid is approved for ``locale`` (or, failing
   that, for ``en``) → send the template.
3. Otherwise → do not send. ``template_required`` (window closed, no approved template)
   is a rule, not a failure: the reason is returned and logged.

Every call carries an ``idempotency_key``; see :mod:`viola.notify.store`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

from loguru import logger

from viola.notify import store
from viola.notify.catalog import (
    APPROVED,
    DEFAULT_LOCALE,
    TemplateDef,
    load_catalogue,
    load_sid_map,
    map_key,
)
from viola.notify.window import normalize_number, window_open

SENT = "sent"
TEMPLATE_REQUIRED = "template_required"
TWILIO_ERROR = "twilio_error"
CONFLICT = "idempotency_conflict"
IN_PROGRESS = "in_progress"
INVALID = "invalid_request"

HTTP_STATUS = {
    SENT: 200,
    TEMPLATE_REQUIRED: 422,
    TWILIO_ERROR: 502,
    CONFLICT: 409,
    IN_PROGRESS: 409,
    INVALID: 400,
}


@dataclass
class NotifyResult:
    status: str
    idempotency_key: str = ""
    mode: str | None = None  # "text" | "template"
    to: str | None = None
    template_id: str | None = None
    locale: str | None = None
    content_sid: str | None = None
    message_sids: list[str] = field(default_factory=list)
    reason: str | None = None
    replayed: bool = False
    # What the customer sees (text, or the rendered template); not returned over HTTP.
    rendered: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == SENT

    @property
    def http_status(self) -> int:
        return HTTP_STATUS.get(self.status, 500)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("rendered", None)
        return data


class NotifyRequestError(ValueError):
    """The request itself is wrong (HTTP 400)."""


def _body_hash(
    to: str,
    template_id: str | None,
    variables: dict[str, Any] | None,
    locale: str,
    fallback_text: str | None,
) -> str:
    canonical = json.dumps(
        {
            "to": to,
            "template_id": template_id,
            "variables": {str(k): str(v) for k, v in (variables or {}).items()},
            "locale": locale,
            "fallback_text": fallback_text,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _validate(
    to: str,
    template_id: str | None,
    variables: dict[str, Any] | None,
    fallback_text: str | None,
    idempotency_key: str,
) -> tuple[str, TemplateDef | None]:
    if not idempotency_key or not idempotency_key.strip():
        raise NotifyRequestError("idempotency_key is required")
    if len(idempotency_key) > 255:
        raise NotifyRequestError("idempotency_key is longer than 255 characters")
    number = normalize_number(to)
    if not number:
        raise NotifyRequestError("'to' must be a WhatsApp number in E.164 form, e.g. +85212345678")
    if not template_id and not (fallback_text or "").strip():
        raise NotifyRequestError("give template_id, fallback_text, or both")
    if variables is not None and not isinstance(variables, dict):
        raise NotifyRequestError("variables must be an object")
    template = None
    if template_id:
        template = load_catalogue().get(template_id)
        if template is None:
            raise NotifyRequestError(f"unknown template_id {template_id!r}")
        _, missing = template.resolve_variables(variables)
        if missing:
            raise NotifyRequestError(
                f"template {template_id!r} needs variables {', '.join(missing)}"
            )
    return number, template


def _approved_sid(template: TemplateDef, locale: str) -> tuple[str | None, str | None, str]:
    """``(content_sid, locale used, reason when none)``."""
    sid_map = load_sid_map()
    reasons: list[str] = []
    for candidate in dict.fromkeys((locale, DEFAULT_LOCALE)):
        if candidate not in template.locales:
            reasons.append(f"{candidate}: not in the catalogue")
            continue
        entry = sid_map.get(map_key(template.template_id, candidate)) or {}
        sid = str(entry.get("sid") or "")
        status = str(entry.get("status") or "").lower()
        if sid and status == APPROVED:
            return sid, candidate, ""
        if not sid:
            reasons.append(f"{candidate}: no ContentSid (run `viola templates sync`)")
        else:
            reasons.append(
                f"{candidate}: approval status is {status or 'unknown'} "
                "(run `viola templates status`)"
            )
    return None, None, "; ".join(reasons)


async def send(
    to: str,
    template_id: str | None = None,
    variables: dict[str, Any] | None = None,
    locale: str | None = None,
    fallback_text: str | None = None,
    *,
    idempotency_key: str,
) -> NotifyResult:
    """Send one proactive WhatsApp message under the 24-hour rule.

    Raises :class:`NotifyRequestError` for a malformed request and
    :class:`viola.infra.redis.guards.GuardUnavailableError` when the window cannot be
    checked in production (Redis down). Every other outcome is a :class:`NotifyResult`.
    """
    locale = (locale or DEFAULT_LOCALE).strip() or DEFAULT_LOCALE
    number, template = _validate(to, template_id, variables, fallback_text, idempotency_key)
    body_hash = _body_hash(number, template_id, variables, locale, fallback_text)

    claimed, existing = store.claim(idempotency_key, body_hash)
    if not claimed:
        assert existing is not None
        if existing.body_hash != body_hash:
            return NotifyResult(
                status=CONFLICT,
                idempotency_key=idempotency_key,
                to=number,
                reason="this idempotency_key was used with a different request",
            )
        if existing.status == store.SENDING:
            return NotifyResult(
                status=IN_PROGRESS,
                idempotency_key=idempotency_key,
                to=number,
                reason="another request with this idempotency_key is still sending",
            )
        stored = dict(existing.result or {})
        stored.pop("replayed", None)
        known = set(NotifyResult.__dataclass_fields__)
        return NotifyResult(**{k: v for k, v in stored.items() if k in known}, replayed=True)

    try:
        result = await _deliver(number, template, variables, locale, fallback_text)
    except BaseException:
        store.finish(idempotency_key, store.FAILED)
        raise
    result.idempotency_key = idempotency_key
    store.finish(
        idempotency_key,
        store.SENT if result.ok else store.FAILED,
        message_sids=result.message_sids,
        result=result.to_dict(),
    )
    return result


async def _deliver(
    number: str,
    template: TemplateDef | None,
    variables: dict[str, Any] | None,
    locale: str,
    fallback_text: str | None,
) -> NotifyResult:
    from viola.api import whatsapp_response_template as twilio

    text = (fallback_text or "").strip()
    is_open = await window_open(number)

    if is_open and text:
        response = await twilio.send_whatsapp_message_back(text, f"whatsapp:{number}")
        return _from_twilio(response, NotifyResult(
            status=SENT, mode="text", to=number, locale=locale, rendered=text
        ))

    if template is not None:
        sid, used_locale, why_not = _approved_sid(template, locale)
        if sid and used_locale:
            values, _ = template.resolve_variables(variables)
            response = await twilio.send_whatsapp_template_message_back(
                sid, values, f"whatsapp:{number}"
            )
            return _from_twilio(response, NotifyResult(
                status=SENT,
                mode="template",
                to=number,
                template_id=template.template_id,
                locale=used_locale,
                content_sid=sid,
                rendered=template.render(used_locale, values),
            ))
        why_text = "no fallback_text was given" if is_open else "24-hour window is closed"
        reason = (
            f"{why_text} and template {template.template_id!r} is not approved ({why_not})"
        )
    elif is_open:  # pragma: no cover - _validate requires text or a template
        reason = "nothing to send"
    else:
        reason = "24-hour window is closed and no template_id was given"

    logger.warning("notify: not sending to {}: {}", number, reason)
    return NotifyResult(
        status=TEMPLATE_REQUIRED,
        to=number,
        template_id=template.template_id if template else None,
        locale=locale,
        reason=reason,
    )


def _from_twilio(response: Any, result: NotifyResult) -> NotifyResult:
    status_code = int(getattr(response, "status_code", 500))
    content = getattr(response, "content", {}) or {}
    if status_code >= 400:
        result.status = TWILIO_ERROR
        result.reason = str(content.get("message") or f"Twilio returned HTTP {status_code}")
        result.rendered = None
        logger.error("notify: Twilio refused message to {}: {}", result.to, result.reason)
        return result
    result.message_sids = [str(s) for s in content.get("sids") or []]
    logger.info(
        "notify: sent {} to {} sids={}", result.mode, result.to, ",".join(result.message_sids)
    )
    return result
