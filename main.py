"""
Twilio WhatsApp webhook → Viola OpenAI-compatible HTTP API.

Prereqs:
  - ``viola serve`` reachable at ``VIOLA_API_BASE`` (default http://127.0.0.1:8900).
  - Twilio env: ``TWILIO_ACCOUNT_SID``, ``TWILIO_AUTH_TOKEN``, and ``TWILIO_WHATSAPP_NUMBER`` or
    ``MESSAGING_SERVICE_SID``.

Install::
    pip install ".[api,twilio,whatsapp_webhook]"
Run::
    uvicorn main:app --host 0.0.0.0 --port 8800

Probe in browser: GET ``http://127.0.0.1:8800/check-webhook`` (plain text). Twilio uses POST.

The handler returns **202 Accepted** immediately (Twilio-friendly) and runs Viola + outbound
WhatsApp in a background task: Twilio only waits ~15s on the callback while the LLM may take longer.

Phase 2 of PLAN.md folds this webhook into ``viola serve`` and adds Twilio signature
verification and MessageSid de-duplication.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from loguru import logger
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from twilio.twiml.messaging_response import MessagingResponse

from viola.api.whatsapp_response_template import (
    TwilioHttpResult,
    send_typing_indicator,
    send_whatsapp_message_back,
)
from viola.command.builtin import is_new_session_command
from viola.infra.redis.guards import inbound_allowed
from viola.utils.helpers import looks_like_html_response

VIOLA_AGENT_DIR = Path(__file__).resolve().parent

FALLBACK_REPLY = (
    "抱歉，我暫時未能回覆，請稍後再試。\n"
    "Sorry, I can't reply right now. Please try again later."
)


class Settings(BaseSettings):
    """Webhook → Viola HTTP client settings (Twilio keys are read by ``whatsapp_response_template``)."""

    model_config = SettingsConfigDict(
        env_file=str(VIOLA_AGENT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    viola_api_base: str = Field(default="http://127.0.0.1:8900")
    # Leave unset so ``viola serve`` uses its own configured model. Sending a mismatched
    # model triggers 400 "Only configured model '<model_name>' is available".
    viola_model: str | None = Field(default=None)
    viola_timeout_s: float = Field(default=120.0)


@lru_cache
def _settings() -> Settings:
    return Settings()


app = FastAPI(title="Viola Twilio WhatsApp webhook", version="0.1.0")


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
    """Build text for Viola; Twilio media lines match ``viola.api.twilio_media`` conventions."""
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


async def call_viola_chat(sender: str, message_text: str, user_id: str | None = None) -> str:
    """POST user text to Viola ``/v1/chat/completions`` (same contract as OpenAI).

    ``user_id`` is sent as the OpenAI ``user`` field so Viola can meter the turn's tokens.
    """
    cfg = _settings()
    url = f"{cfg.viola_api_base.rstrip('/')}/v1/chat/completions"
    session_id = sender.replace("whatsapp:", "").strip() or "unknown"
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": message_text}],
        "session_id": session_id,
    }
    if user_id:
        payload["user"] = user_id
    if cfg.viola_model:
        payload["model"] = cfg.viola_model

    async with httpx.AsyncClient(timeout=cfg.viola_timeout_s) as client:
        response = await client.post(url, json=payload)
        if response.status_code >= 400:
            detail = (response.text or "").strip()
            if (
                response.status_code == 400
                and "Only configured model" in detail
                and "model" in payload
            ):
                sent_model = payload.pop("model", None)
                logger.warning(
                    "Viola model mismatch for sender={!r}; sent_model={!r}. Retrying without model.",
                    sender,
                    sent_model,
                )
                response = await client.post(url, json=payload)
            if response.status_code >= 400:
                logger.error(
                    "Viola chat request failed status={} sender={!r} body={}",
                    response.status_code,
                    sender,
                    (response.text or "").strip()[:500],
                )
                response.raise_for_status()
        data = response.json()

    choices = data.get("choices") or []
    if not choices:
        return ""
    content = (choices[0].get("message") or {}).get("content")
    return str(content).strip() if content else ""


def _whatsapp_sender_to_mobile_digits(sender: str) -> str | None:
    """Twilio ``From`` like ``whatsapp:+85264760285`` → digits ``85264760285``."""
    s = sender.strip()
    if s.lower().startswith("whatsapp:"):
        s = s[9:].strip()
    digits = "".join(c for c in s if c.isdigit())
    if len(digits) < 8:
        return None
    return digits


def _twilio_sender_from_form(form_data: Mapping[str, Any]) -> str | None:
    """Resolve WhatsApp sender JID from Twilio inbound POST (``From`` or ``WaId``)."""
    for key in ("From", "from"):
        raw = form_data.get(key)
        if raw is not None:
            s = str(raw).strip()
            if s:
                return s
    waid = form_data.get("WaId") or form_data.get("waid")
    if waid is None:
        return None
    w = str(waid).strip()
    if not w:
        return None
    if w.startswith("whatsapp:"):
        return w
    return f"whatsapp:+{w.lstrip('+')}"


def _twilio_webhook_diagnosis(request: Request, form_data) -> str:
    """Safe log line when Twilio payload is unexpected."""
    keys = sorted(form_data.keys()) if hasattr(form_data, "keys") else []
    ct = request.headers.get("content-type") or ""
    cl = request.headers.get("content-length") or ""
    hints: list[str] = []
    if not keys:
        hints.append(
            "empty_form — expect application/x-www-form-urlencoded from Twilio; "
            "check reverse-proxy body size/buffering or POST URL (not GET)."
        )
    elif ("MessageStatus" in keys or "SmsStatus" in keys) and "From" not in keys and "WaId" not in keys:
        hints.append(
            "possible_status_callback — inbound webhook URL should be under "
            "\"when a message comes in\"; use another URL for status callbacks."
        )
    elif ct and "application/json" in ct.lower():
        hints.append("json_body — Twilio Messaging posts urlencoded form fields, not JSON.")
    hint_str = (" " + "; ".join(hints)) if hints else ""
    return f"content-type={ct!r} content-length={cl!r} keys={keys!r}{hint_str}"


def _form_to_plain_dict(form_data) -> dict[str, str]:
    """Snapshot Twilio form fields (single string values)."""
    out: dict[str, str] = {}
    for key in form_data.keys():
        val = form_data.get(key)
        if val is None:
            continue
        out[str(key)] = val if isinstance(val, str) else str(val)
    return out


def _log_twilio_send(where: str, result: object) -> None:
    if isinstance(result, TwilioHttpResult):
        if result.status_code >= 400:
            logger.error(
                "{} Twilio API error status={} detail={}",
                where,
                result.status_code,
                result.content,
            )
        else:
            logger.info("{} Twilio send status={}", where, result.status_code)
        return
    logger.warning("{} unexpected Twilio result type {!r}", where, type(result))


def _looks_like_llm_error(reply_text: str) -> bool:
    text = (reply_text or "").strip()
    return text.startswith("Error calling LLM:") or text.startswith("Error:")


async def _whatsapp_reply_pipeline(snapshot: dict[str, str]) -> None:
    """Long work after webhook HTTP response (Twilio ~15s callback timeout)."""
    await _probe_viola_mcp_once()

    sender = _twilio_sender_from_form(snapshot)
    if not sender:
        logger.warning("Background pipeline: no sender in snapshot keys={}", list(snapshot.keys()))
        return

    profile_name = str(snapshot.get("ProfileName") or "")
    body = str(snapshot.get("Body") or "")
    lat_s = snapshot.get("Latitude") or None
    lon_s = snapshot.get("Longitude") or None
    button_payload = snapshot.get("ButtonPayload") or None

    media_urls: list[str] = []
    media_content_types: list[str | None] = []
    i = 0
    while True:
        media_url = snapshot.get(f"MediaUrl{i}")
        if not media_url:
            break
        media_urls.append(media_url)
        media_content_types.append(snapshot.get(f"MediaContentType{i}") or None)
        i += 1

    mg_sid = str(snapshot.get("MessagingServiceSid") or "").strip() or None
    msg_sid = str(snapshot.get("MessageSid") or snapshot.get("SmsMessageSid") or "").strip()

    logger.info(
        "Pipeline start sender={!r} body_preview={!r} media_count={} messaging_service={!r}",
        sender,
        body[:120],
        len(media_urls),
        mg_sid or "(env only)",
    )

    mobile_digits = _whatsapp_sender_to_mobile_digits(sender)
    if not mobile_digits:
        logger.warning("Cannot derive mobile_digits from sender={!r}; ignoring message", sender)
        return

    if msg_sid:
        await send_typing_indicator(msg_sid)

    body_stripped = body.strip()
    if is_new_session_command(body_stripped):
        # New-session commands must not carry metadata headers — the command router matches
        # on the full content string, so any prefix stops the exact match from firing.
        message_text = body_stripped
    else:
        message_text = build_inbound_plaintext(
            body=body,
            profile_name=profile_name,
            sender_mobile_digits=mobile_digits,
            button_payload=button_payload,
            media_urls=media_urls,
            media_content_types=media_content_types,
            lat=lat_s,
            lon=lon_s,
        )

    try:
        reply = await call_viola_chat(sender, message_text, user_id=f"wa:+{mobile_digits}")
        if not reply:
            reply = FALLBACK_REPLY
        elif looks_like_html_response(reply):
            logger.error("Suppressed HTML upstream reply sender={!r} preview={!r}", sender, reply[:120])
            reply = FALLBACK_REPLY
        elif _looks_like_llm_error(reply):
            logger.error("Suppressed LLM error reply sender={!r} preview={!r}", sender, reply[:120])
            reply = FALLBACK_REPLY
    except Exception:
        logger.exception("Viola /v1/chat/completions failed for {}", sender)
        reply = FALLBACK_REPLY

    try:
        out = await send_whatsapp_message_back(reply, sender, webhook_messaging_service_sid=mg_sid)
        _log_twilio_send("final_reply", out)
    except Exception:
        logger.exception("Twilio send (final reply) failed for {}", sender)


@app.post("/api/twilio-message-status")
async def twilio_outbound_status_callback(_request: Request) -> Response:
    """Ack Twilio outbound ``status_callback`` (avoids 404 noise)."""
    return Response(status_code=204)


@app.get("/check-webhook")
async def get_webhook() -> PlainTextResponse:
    """Health probe for Twilio console / ngrok (Twilio inbound uses POST)."""
    return PlainTextResponse("ok", status_code=200)


@app.post("/webhook")
async def post_webhook(request: Request) -> Response:
    """WhatsApp via Twilio: ack HTTP immediately; Viola + outbound sends run in background.

    Twilio webhook HTTP waits only ~15s; ``call_viola_chat`` can exceed that and would
    abort the callback if we blocked here.
    """
    try:
        form_data = await request.form()
        sender = _twilio_sender_from_form(form_data)
        if not sender:
            logger.warning(
                "Webhook missing sender (From/WaId). {}",
                _twilio_webhook_diagnosis(request, form_data),
            )
            return HTMLResponse(content="", status_code=200)

        if not await inbound_allowed(f"from:{sender}"):
            return Response(status_code=429)

        snapshot = _form_to_plain_dict(form_data)
        msg_sid = str(snapshot.get("MessageSid") or snapshot.get("SmsMessageSid") or "").strip()
        logger.info(
            "Webhook accepted MessageSid={!r} sender={!r} — scheduling background pipeline",
            msg_sid or "(none)",
            sender,
        )

        def _log_pipeline_failure(done: asyncio.Task[None]) -> None:
            if done.cancelled():
                return
            if done.exception() is not None:
                logger.exception("Background WhatsApp pipeline failed for sender={!r}", sender)

        task = asyncio.create_task(_whatsapp_reply_pipeline(snapshot))
        task.add_done_callback(_log_pipeline_failure)

        # Twilio recommends a fast 2xx ack; 202 Accepted when replying later via REST API.
        return Response(status_code=202)

    except Exception:
        logger.exception("Webhook handler error")
        error_response = MessagingResponse()
        error_response.message(FALLBACK_REPLY)
        return HTMLResponse(content=str(error_response), media_type="application/xml", status_code=500)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


_DIAG_PROBED = False


async def _probe_viola_mcp_once() -> None:
    """Hit Viola's /v1/diag once per process and log MCP status in the webhook logs."""
    global _DIAG_PROBED
    if _DIAG_PROBED:
        return
    _DIAG_PROBED = True
    url = f"{_settings().viola_api_base.rstrip('/')}/v1/diag"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url)
            response.raise_for_status()
            data = response.json()
    except Exception as exc:
        logger.warning("Viola diag probe failed at {}: {}", url, exc)
        return

    configured = data.get("mcp_servers_configured") or []
    connected = data.get("mcp_servers_connected") or []
    failed = data.get("mcp_servers_failed") or []
    mcp_tools = data.get("mcp_tools") or []
    if not configured:
        logger.info("Viola has no MCP servers configured.")
    elif failed:
        logger.error(
            "Viola MCP servers failed to connect: {}. Connected: {}. "
            "Run viola serve with --verbose to see the cause.",
            failed,
            connected,
        )
    else:
        logger.info(
            "Viola MCP ready: connected={} tools={} (sample: {})",
            connected,
            len(mcp_tools),
            mcp_tools[:5],
        )
