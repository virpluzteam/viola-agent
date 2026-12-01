"""Proactive WhatsApp delivery for ``viola serve`` background tasks (cron, heartbeat).

Every send goes through :func:`viola.notify.send`, so the 24-hour rule and idempotency
apply: text inside the window, an approved template outside it, otherwise nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from loguru import logger

from viola.notify.window import normalize_number

if TYPE_CHECKING:
    from viola.session.manager import SessionManager


def whatsapp_recipient_from_session_key(session_key: str | None) -> str | None:
    """Map a WhatsApp session key to a Twilio ``whatsapp:+...`` recipient.

    Accepts ``wa:+<E.164>`` (the webhook's session key) and the older ``api:<digits>``.
    """
    if not session_key:
        return None
    prefix, _, chat_id = session_key.partition(":")
    if prefix not in ("wa", "api"):
        return None
    chat_id = chat_id.strip()
    if not chat_id or chat_id == "default":
        return None
    number = normalize_number(chat_id)
    return f"whatsapp:{number}" if number else None


def whatsapp_recipient_for_job(
    *,
    session_key: str | None,
    channel_meta: dict | None,
) -> str | None:
    """Resolve outbound WhatsApp recipient from cron/heartbeat job metadata."""
    meta = channel_meta or {}
    explicit = meta.get("whatsapp_recipient") or meta.get("whatsappRecipient")
    if isinstance(explicit, str) and explicit.strip():
        number = normalize_number(explicit)
        return f"whatsapp:{number}" if number else None
    return whatsapp_recipient_from_session_key(session_key)


async def deliver_whatsapp_text(
    text: str,
    *,
    session_key: str | None,
    idempotency_key: str,
    channel_meta: dict | None = None,
    session_manager: SessionManager | None = None,
    template_id: str | None = None,
    template_variables: dict[str, Any] | None = None,
    locale: str | None = None,
) -> bool:
    """Send *text* (or, outside the window, *template_id*) via :func:`viola.notify.send`.

    Mirrors what the customer received into the session. Returns True when sent.
    """
    from viola import notify

    recipient = whatsapp_recipient_for_job(session_key=session_key, channel_meta=channel_meta)
    if not recipient or not text.strip():
        return False

    if template_id:
        from viola.notify.catalog import load_catalogue

        template = load_catalogue().get(template_id)
        if template is None or template.resolve_variables(template_variables)[1]:
            # A deployer's own catalogue may not have it; the text can still go in-window.
            template_id, template_variables = None, None

    try:
        result = await notify.send(
            recipient,
            template_id=template_id,
            variables=template_variables,
            locale=locale,
            fallback_text=text,
            idempotency_key=idempotency_key,
        )
    except Exception:
        logger.exception("Proactive WhatsApp send failed (key={})", idempotency_key)
        return False

    if not result.ok:
        logger.warning(
            "Proactive WhatsApp message not sent (key={} status={}): {}",
            idempotency_key, result.status, result.reason,
        )
        return False
    if result.replayed:
        return True

    if session_manager and session_key and result.rendered:
        session = session_manager.get_or_create(session_key)
        session.add_message("assistant", result.rendered, _channel_delivery=True)
        session_manager.save(session)
    return True
