"""Twilio WhatsApp webhook, served by ``viola serve`` (aiohttp).

Routes (registered by :func:`register_twilio_routes` when Twilio credentials are set):

- ``POST /twilio/webhook``: inbound message ("A message comes in" in the Twilio console)
- ``GET  /twilio/webhook``: plain-text probe
- ``POST /twilio/status``:  optional outbound status callback (acknowledged, ignored)

Inbound flow: verify ``X-Twilio-Signature`` → record the 24-hour window
(:mod:`viola.notify.window`) → drop duplicate ``MessageSid`` → rate-limit
per sender → reply ``202`` at once → generate and send the reply in a background task
(Twilio waits only ~15 s for the webhook; the LLM may take longer).

The session and billed user are both ``wa:<E.164>``, taken from the verified ``From``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from aiohttp import web
from loguru import logger

from viola import billing
from viola.api.twilio_media import ingest_twilio_media_lines
from viola.command.builtin import is_new_session_command
from viola.config.paths import get_media_dir
from viola.infra.redis.guards import (
    GuardUnavailableError,
    claim_once,
    inbound_allowed,
    session_turn_lock,
)
from viola.notify.window import record_inbound
from viola.settings import Settings, get_settings
from viola.utils.helpers import looks_like_html_response

FALLBACK_REPLY = (
    "抱歉，我暫時未能回覆，請稍後再試。\n"
    "Sorry, I can't reply right now. Please try again later."
)

WEBHOOK_PATH = "/twilio/webhook"
STATUS_PATH = "/twilio/status"
DEDUP_TTL_S = 24 * 3600
RATE_LIMIT_MAX = 30
RATE_LIMIT_WINDOW_S = 60.0

_TASKS_KEY = web.AppKey("twilio_tasks", set)


# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------


def _twilio_signature(auth_token: str, url: str, params: Mapping[str, str]) -> str:
    """Twilio's algorithm: URL + sorted ``key+value`` pairs, HMAC-SHA1, base64."""
    payload = url + "".join(f"{key}{params[key]}" for key in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def _url_variants(url: str) -> list[str]:
    """Twilio may sign the URL with or without the default port; accept both."""
    parts = urlsplit(url)
    variants = [url]
    default_port = {"https": 443, "http": 80}.get(parts.scheme)
    if parts.port is None and default_port:
        netloc = f"{parts.hostname}:{default_port}"
        variants.append(urlunsplit(parts._replace(netloc=netloc)))
    elif parts.port is not None and parts.port == default_port:
        variants.append(urlunsplit(parts._replace(netloc=parts.hostname or "")))
    return variants


def verify_twilio_signature(
    auth_token: str, url: str, params: Mapping[str, str], signature: str
) -> bool:
    if not auth_token or not signature:
        return False
    return any(
        hmac.compare_digest(_twilio_signature(auth_token, candidate, params), signature)
        for candidate in _url_variants(url)
    )


def _public_url(request: web.Request, settings: Settings) -> str:
    """The URL Twilio called: ``PUBLIC_BASE_URL`` + path, or the request URL in development."""
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/") + request.path_qs
    return str(request.url)


# ---------------------------------------------------------------------------
# Inbound message helpers
# ---------------------------------------------------------------------------


def build_inbound_plaintext(
    *,
    body: str,
    profile_name: str,
    sender_mobile_digits: str | None,
    button_payload: str | None,
    media_urls: list[str],
    media_content_types: list[str | None],
    lat: str | None,
    lon: str | None,
) -> str:
    """Build text for the agent; media lines match ``viola.api.twilio_media`` conventions."""
    parts: list[str] = []
    if profile_name:
        parts.append(f"[User profile name: {profile_name}]")
    if sender_mobile_digits:
        parts.append(f"[Sender mobile_digits: {sender_mobile_digits}]")
    if lat and lon:
        parts.append(f"[Location: lat={lat}, lon={lon}]")
    if button_payload:
        parts.append(f"[Quick reply: {button_payload}]")
    main = (body or "").strip()
    if main:
        parts.append(main)
    for i, url in enumerate(media_urls):
        parts.append(f"[media:{i}:{url}]")
        ct = media_content_types[i] if i < len(media_content_types) else None
        if ct:
            parts.append(f"[media_content_type:{i}:{ct}]")
    return "\n".join(parts).strip() or "(empty message)"


def whatsapp_sender_to_mobile_digits(sender: str) -> str | None:
    """Twilio ``From`` like ``whatsapp:+85264760285`` → ``85264760285``."""
    s = sender.strip()
    if s.lower().startswith("whatsapp:"):
        s = s[9:].strip()
    digits = "".join(c for c in s if c.isdigit())
    if len(digits) < 8:
        return None
    return digits


def twilio_sender_from_form(form: Mapping[str, Any]) -> str | None:
    """WhatsApp sender from a Twilio inbound POST (``From``, else ``WaId``)."""
    raw = form.get("From")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    waid = str(form.get("WaId") or "").strip()
    if not waid:
        return None
    return waid if waid.startswith("whatsapp:") else f"whatsapp:+{waid.lstrip('+')}"


def _diagnosis(request: web.Request, form: Mapping[str, Any]) -> str:
    """Safe log line when the Twilio payload is unexpected."""
    keys = sorted(form.keys())
    ct = request.headers.get("content-type") or ""
    hints: list[str] = []
    if not keys:
        hints.append(
            "empty form: Twilio posts application/x-www-form-urlencoded; check the "
            "reverse proxy and that the console uses POST"
        )
    elif ("MessageStatus" in keys or "SmsStatus" in keys) and "From" not in keys:
        hints.append(
            f"looks like a status callback: point status callbacks at {STATUS_PATH}"
        )
    elif "application/json" in ct.lower():
        hints.append("JSON body: Twilio Messaging posts form fields, not JSON")
    hint = (" " + "; ".join(hints)) if hints else ""
    return f"content-type={ct!r} keys={keys!r}{hint}"


def _looks_like_llm_error(reply_text: str) -> bool:
    text = (reply_text or "").strip()
    return text.startswith("Error calling LLM:") or text.startswith("Error:")


def _reply_text(response: Any) -> str:
    if response is None:
        return ""
    return str(getattr(response, "content", response) or "").strip()


# ---------------------------------------------------------------------------
# Background reply pipeline
# ---------------------------------------------------------------------------


async def _reply_pipeline(app: web.Application, form: dict[str, str]) -> None:
    from viola.api.whatsapp_response_template import (
        TwilioHttpResult,
        send_typing_indicator,
        send_whatsapp_message_back,
    )

    sender = twilio_sender_from_form(form) or ""
    mobile_digits = whatsapp_sender_to_mobile_digits(sender)
    if not mobile_digits:
        logger.warning("Cannot derive a phone number from sender={!r}; ignoring", sender)
        return

    user_id = f"wa:+{mobile_digits}"
    session_key = user_id
    billing.set_billing_context(user_id, session_key)

    body = form.get("Body", "")
    media_urls: list[str] = []
    media_types: list[str | None] = []
    while url := form.get(f"MediaUrl{len(media_urls)}"):
        media_types.append(form.get(f"MediaContentType{len(media_urls)}") or None)
        media_urls.append(url)
    msg_sid = (form.get("MessageSid") or form.get("SmsMessageSid") or "").strip()
    mg_sid = (form.get("MessagingServiceSid") or "").strip() or None

    logger.info(
        "WhatsApp turn start session={} body_preview={!r} media={}",
        session_key, body[:120], len(media_urls),
    )
    if msg_sid:
        await send_typing_indicator(msg_sid)

    if is_new_session_command(body.strip()):
        # The command router matches the whole message; metadata headers would block it.
        text = body.strip()
    else:
        text = build_inbound_plaintext(
            body=body,
            profile_name=form.get("ProfileName", ""),
            sender_mobile_digits=mobile_digits,
            button_payload=form.get("ButtonPayload") or None,
            media_urls=media_urls,
            media_content_types=media_types,
            lat=form.get("Latitude") or None,
            lon=form.get("Longitude") or None,
        )

    agent_loop = app["agent_loop"]
    timeout_s: float = app.get("request_timeout", 120.0)
    locks: dict[str, asyncio.Lock] = app["session_locks"]
    try:
        text, media_paths = await ingest_twilio_media_lines(text, get_media_dir("api"))
        async with session_turn_lock(
            session_key, locks.setdefault(session_key, asyncio.Lock()), ttl_s=int(2 * timeout_s)
        ):
            response = await asyncio.wait_for(
                agent_loop.process_direct(
                    content=text,
                    media=media_paths or None,
                    session_key=session_key,
                    channel="api",
                    chat_id=mobile_digits,
                ),
                timeout=timeout_s,
            )
        reply = _reply_text(response)
        if not reply:
            reply = FALLBACK_REPLY
        elif looks_like_html_response(reply) or _looks_like_llm_error(reply):
            logger.error("Suppressed error reply for {}: {!r}", session_key, reply[:120])
            reply = FALLBACK_REPLY
    except Exception:
        logger.exception("Agent turn failed for {}", session_key)
        reply = FALLBACK_REPLY

    try:
        result = await send_whatsapp_message_back(
            reply, sender, webhook_messaging_service_sid=mg_sid
        )
    except Exception:
        logger.exception("Twilio send failed for {}", session_key)
        return
    if isinstance(result, TwilioHttpResult) and result.status_code >= 400:
        logger.error(
            "Twilio send error status={} detail={}", result.status_code, result.content
        )


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------


async def handle_twilio_webhook(request: web.Request) -> web.Response:
    settings = get_settings()
    form = {str(k): str(v) for k, v in (await request.post()).items()}

    signature = request.headers.get("X-Twilio-Signature", "")
    if not verify_twilio_signature(
        settings.twilio_auth_token, _public_url(request, settings), form, signature
    ):
        logger.warning(
            "Rejected Twilio webhook with a bad or missing signature (signed URL should be {}). "
            "Check PUBLIC_BASE_URL and TWILIO_AUTH_TOKEN.",
            _public_url(request, settings),
        )
        return web.Response(status=403, text="invalid signature")

    sender = twilio_sender_from_form(form)
    if not sender:
        logger.warning("Twilio webhook without a sender. {}", _diagnosis(request, form))
        return web.Response(status=200)

    msg_sid = (form.get("MessageSid") or form.get("SmsMessageSid") or "").strip()
    try:
        # Every verified inbound message (re)opens the 24-hour window, duplicates included.
        await record_inbound(sender)
        if msg_sid and not await claim_once(f"twilio:{msg_sid}", ttl_s=DEDUP_TTL_S):
            logger.info("Duplicate Twilio MessageSid={} ignored", msg_sid)
            return web.Response(status=200)
        if not await inbound_allowed(
            f"from:{sender}", max_hits=RATE_LIMIT_MAX, window_s=RATE_LIMIT_WINDOW_S
        ):
            logger.warning("Rate limit hit for {}", sender)
            return web.Response(status=429)
    except GuardUnavailableError:
        return web.Response(status=503)

    task = asyncio.create_task(_reply_pipeline(request.app, form))
    tasks: set[asyncio.Task] = request.app[_TASKS_KEY]
    tasks.add(task)

    def _done(done: asyncio.Task) -> None:
        tasks.discard(done)
        if not done.cancelled() and done.exception() is not None:
            logger.opt(exception=done.exception()).error("WhatsApp pipeline crashed")

    task.add_done_callback(_done)
    logger.info("Twilio webhook accepted MessageSid={} sender={}", msg_sid or "(none)", sender)
    return web.Response(status=202)


async def handle_twilio_probe(_request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def handle_twilio_status(_request: web.Request) -> web.Response:
    return web.Response(status=204)


async def _cancel_pipelines(app: web.Application) -> None:
    tasks = list(app[_TASKS_KEY])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def register_twilio_routes(app: web.Application) -> None:
    app[_TASKS_KEY] = set()
    app.router.add_post(WEBHOOK_PATH, handle_twilio_webhook)
    app.router.add_get(WEBHOOK_PATH, handle_twilio_probe)
    app.router.add_post(STATUS_PATH, handle_twilio_status)
    app.on_shutdown.append(_cancel_pipelines)
