"""
Twilio WhatsApp webhook → Viola OpenAI-compatible HTTP API (decoupled from BACKEND backend).

Prereqs:
  - ``viola serve`` reachable at ``VIOLA_API_BASE`` (default http://127.0.0.1:8900).
  - Twilio env: ``ACCOUNT_SID``, ``AUTH_TOKEN``, and ``WHATSAPP_NUMBER`` or ``MESSAGING_SERVICE_SID``.

Install::
    pip install ".[api,twilio,whatsapp_webhook]"
Run::
    uvicorn main:app --host 0.0.0.0 --port 8800
    # Production-style (requires REDIS_URL):
    WEBHOOK_WORKERS=4 REDIS_URL=redis://localhost:6379/0 \\
        uvicorn main:app --host 0.0.0.0 --port 8800 --workers 4

Probe in browser: GET ``http://127.0.0.1:8800/webhook`` (plain text). Twilio uses POST.

The handler returns **202 Accepted** immediately (Twilio-friendly). Inbound messages are
**debounced per sender** (default 3s quiet period) so rapid consecutive texts produce one
agent reply. Buffer state lives in **Redis** when ``REDIS_URL`` is set (Compose default);
otherwise a single-process in-memory buffer is used for local dev.

Viola + outbound WhatsApp run in a background task after debounce: Twilio only waits ~15s
on the callback while the LLM may take longer.

Backend business data (e.g. new projects) should be created by the Viola chatbot using configured
tools (e.g. MCP calling ``POST /api/projects``), not by regex parsing in this webhook.
Sender verification may still use ``BACKEND_API_BASE_URL``.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, NamedTuple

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
from viola.runtime.whatsapp_debounce import (
    get_whatsapp_debounce_store,
    schedule_debounced_flush,
)


class Settings(BaseSettings):
    """Viola HTTP client configuration (Twilio keys stay env-only via ``whatsapp_response_template``)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # os.getenv(...) is None when unset; str-typed fields reject None. Optional vars must be str | None.
    viola_api_base: str = Field(default="http://127.0.0.1:8900")
    backend_api_base_url: str | None = Field(default="http://127.0.0.1:8000")
    internal_secret: str | None = Field(default=None)
    # Leave unset by default so Viola ``serve`` can use its own configured model_name.
    # Sending a mismatched model triggers 400:
    # "Only configured model '<model_name>' is available".
    viola_model: str | None = Field(default=None)
    viola_timeout_s: float = Field(default=120.0)
    redis_url: str | None = Field(default=None)
    whatsapp_debounce_seconds: float = Field(default=5.0, ge=0.0, le=30.0)
    webhook_workers: int = Field(default=1, ge=1, le=32)


@lru_cache
def _settings() -> Settings:
    return Settings()


def _effective_webhook_workers(cfg: Settings) -> int:
    """Uvicorn sets WEB_CONCURRENCY; WEBHOOK_WORKERS is the explicit app setting."""
    raw = os.environ.get("WEB_CONCURRENCY") or os.environ.get("WEBHOOK_WORKERS")
    if raw is not None and str(raw).strip().isdigit():
        return max(1, int(raw))
    return cfg.webhook_workers


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    cfg = _settings()
    workers = _effective_webhook_workers(cfg)
    if workers > 1 and not (cfg.redis_url or "").strip():
        raise RuntimeError(
            f"REDIS_URL is required when running {workers} webhook workers "
            "(debounce buffer must be shared across uvicorn processes)"
        )
    if (cfg.redis_url or "").strip():
        store = get_whatsapp_debounce_store(redis_url=cfg.redis_url)
        ping = getattr(store, "ping", None)
        if ping is not None:
            await ping()
        logger.info(
            "Webhook startup workers={} debounce_s={} redis={}",
            workers,
            cfg.whatsapp_debounce_seconds,
            bool(cfg.redis_url),
        )
    yield


app = FastAPI(
    title="Viola Twilio WhatsApp webhook",
    version="0.1.0",
    lifespan=_lifespan,
)


class ViolaChatReply(NamedTuple):
    content: str
    tool_events: list[dict[str, str]]


def build_inbound_plaintext(
    *,
    body: str,
    profile_name: str,
    sender_mobile_digits: str | None,
    backend_bearer: str | None,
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
    if backend_bearer:
        parts.append(f"[Backend-Bearer: {backend_bearer}]")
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


async def call_viola_chat(sender: str, message_text: str) -> ViolaChatReply:
    """POST user text to Viola ``/v1/chat/completions`` (same contract as OpenAI)."""
    cfg = _settings()
    base = cfg.viola_api_base.rstrip("/")
    url = f"{base}/v1/chat/completions"
    session_id = sender.replace("whatsapp:", "").strip() or "unknown"
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": message_text}],
        "session_id": session_id,
    }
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
                    "Viola model mismatch for sender={!r}; sent_model={!r}. Retrying without explicit model.",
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
        return ViolaChatReply(content="", tool_events=[])
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    raw_metadata = msg.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    raw_tool_events = metadata.get("_tool_events")
    tool_events: list[dict[str, str]] = []
    if isinstance(raw_tool_events, list):
        for event in raw_tool_events:
            if not isinstance(event, dict):
                continue
            name = str(event.get("name") or "").strip()
            status = str(event.get("status") or "").strip()
            call_id = str(event.get("call_id") or "").strip()
            if not name:
                continue
            tool_events.append({"name": name, "status": status or "ok", "call_id": call_id})
    return ViolaChatReply(content=str(content).strip() if content else "", tool_events=tool_events)


def _whatsapp_sender_to_mobile_digits(sender: str) -> str | None:
    """Twilio ``From`` like ``whatsapp:+85264760285`` → digits ``85264760285`` (country + national)."""
    s = sender.strip()
    if s.lower().startswith("whatsapp:"):
        s = s[9:].strip()
    s = s.lstrip("+").strip()
    digits = "".join(c for c in s if c.isdigit())
    if len(digits) < 8:
        return None
    return digits


@dataclass
class _CachedToken:
    token: str
    expires_at: float  # time.monotonic()


_token_cache: dict[str, _CachedToken] = {}
_TOKEN_REFRESH_BUFFER_S: float = 60.0


NOT_REGISTERED_WHATSAPP_MSG = (
    "此 WhatsApp 號碼尚未在系統後台註冊，或帳戶已停用。請聯絡管理員。\n"
    "This WhatsApp number is not registered in backend or the account is inactive. "
    "Please contact your administrator."
)
VERIFY_FAILED_WHATSAPP_MSG = (
    "系統暫時無法驗證你的帳戶，請稍後再試。\n"
    "Account verification is temporarily unavailable. Please try again later."
)
MUTATION_NOT_CONFIRMED_WHATSAPP_MSG = (
    "我未能確認這次操作已成功寫入系統後台。"
    "目前不會標記為「已成功建立/更新」。\n"
    "I could not confirm this operation was persisted via backend endpoints, "
    "so I won't mark it as successful."
)


def _looks_like_mutation_request(user_body: str) -> bool:
    text = (user_body or "").strip().lower()
    if not text:
        return False
    keywords = (
        "add new project",
        "create project",
        "new project",
        "create vo",
        "create quotation",
        "create quote",
        "new vo",
        "new quotation",
        "建立項目",
        "新增項目",
        "创建项目",
        "新增项目",
        "建立vo",
        "新建vo",
        "新建变更单",
        "建立变更单",
        "创建vo",
        "创建变更单",
        "新建报价",
        "建立報價",
        "update project",
        "edit project",
        "修改項目",
        "更新項目",
        "修改项目",
        "更新项目",
        "delete project",
        "刪除項目",
        "删除项目",
    )
    return any(k in text for k in keywords)


def _reply_claims_success(reply_text: str) -> bool:
    text = (reply_text or "").strip().lower()
    if not text:
        return False
    keywords = (
        "successfully created",
        "has been successfully",
        "已成功",
        "成功建立",
        "成功创建",
        "created with the following details",
    )
    return any(k in text for k in keywords)


_MUTATION_TOOL_RE = re.compile(r"^mcp_[^_]+-[^_]+_.+_(create|update|delete)$")


def _has_confirmed_project_mutation(tool_events: list[dict[str, str]]) -> bool:
    """Return True when any MCP write tool (create/update/delete) completed successfully.

    Matches any ``mcp_<server>_<tool>_(create|update|delete)`` tool name so this
    works with any backend's MCP package, not just the ARTELAND one.
    """
    for event in tool_events:
        name = str(event.get("name") or "")
        status = str(event.get("status") or "ok").lower()
        if _MUTATION_TOOL_RE.match(name) and status == "ok":
            return True
    return False


async def _fetch_jwt_token_via_internal(mobile_digits: str) -> tuple[str | None, str]:
    """Obtain a JWT for the WhatsApp sender via POST /api/whatsapp-auth/token.

    Returns ``(token, reason)`` where *reason* is ``"ok"``, ``"not_registered"``, or
    ``"api_error"``.  Caches valid tokens per sender until ``_TOKEN_REFRESH_BUFFER_S``
    seconds before expiry so we don't issue a new token on every message.
    """
    cached = _token_cache.get(mobile_digits)
    if cached is not None and time.monotonic() < cached.expires_at:
        return cached.token, "ok"

    cfg = _settings()
    base = (cfg.backend_api_base_url or "").strip().rstrip("/")
    if base.lower().endswith("/api"):
        base = base[:-4]
    url = f"{base}/api/whatsapp-auth/token"
    try:
        headers: dict[str, str] = {"Accept": "application/json"}
        secret = cfg.internal_secret
        if secret:
            headers["X-Backend-Secret"] = secret
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(url, json={"mobile_digits": mobile_digits}, headers=headers)
            if response.status_code == 401:
                logger.info(
                    "BACKEND token denied (not registered/inactive) mobile_digits={!r}",
                    mobile_digits,
                )
                return None, "not_registered"
            if response.status_code != 200:
                logger.warning(
                    "BACKEND token HTTP {} for mobile_digits={!r} body={!r}",
                    response.status_code,
                    mobile_digits,
                    (response.text or "")[:500],
                )
                return None, "api_error"
            data = response.json()
            token = data.get("access_token")
            if not token:
                logger.warning("BACKEND token response missing access_token for mobile_digits={!r}", mobile_digits)
                return None, "api_error"
            expires_in = int(data.get("expires_in_seconds") or 3600)
            _token_cache[mobile_digits] = _CachedToken(
                token=token,
                expires_at=time.monotonic() + expires_in - _TOKEN_REFRESH_BUFFER_S,
            )
            return token, "ok"
    except Exception:
        logger.exception("BACKEND token request failed for mobile_digits={!r}", mobile_digits)
        return None, "api_error"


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


async def _whatsapp_reply_pipeline(snapshot: dict[str, str]) -> None:
    """Long work after webhook HTTP response (Twilio ~15s callback timeout)."""
    await _probe_viola_mcp_once()

    sender = _twilio_sender_from_form(snapshot)
    if not sender:
        logger.warning("Background pipeline: no sender in snapshot keys={}", list(snapshot.keys()))
        return

    profile_name = str(snapshot.get("ProfileName") or "")
    body = str(snapshot.get("Body") or "")
    lat_raw = snapshot.get("Latitude")
    lon_raw = snapshot.get("Longitude")
    lat_s = lat_raw if lat_raw else None
    lon_s = lon_raw if lon_raw else None
    bp_raw = snapshot.get("ButtonPayload")
    button_payload = bp_raw if bp_raw else None

    media_urls: list[str] = []
    media_content_types: list[str | None] = []
    i = 0
    while True:
        media_url = snapshot.get(f"MediaUrl{i}")
        if not media_url:
            break
        media_urls.append(media_url)
        ct_raw = snapshot.get(f"MediaContentType{i}")
        media_content_types.append(ct_raw if ct_raw else None)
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

    cfg = _settings()
    if not (cfg.backend_api_base_url or "").strip():
        logger.error(
            "BACKEND_API_BASE_URL is empty; blocking pipeline.",
        )
        out = await send_whatsapp_message_back(
            NOT_REGISTERED_WHATSAPP_MSG,
            sender,
            webhook_messaging_service_sid=mg_sid,
        )
        _log_twilio_send("BACKEND_API_BASE_URL is empty", out)
        return

    if not mobile_digits:
        logger.warning("Cannot derive mobile_digits from sender={!r}", sender)
        out = await send_whatsapp_message_back(
            NOT_REGISTERED_WHATSAPP_MSG,
            sender,
            webhook_messaging_service_sid=mg_sid,
        )
        _log_twilio_send("verify_bad_sender", out)
        return

    token, token_reason = await _fetch_jwt_token_via_internal(mobile_digits)
    if token is None:
        if token_reason == "api_error":
            logger.error("BACKEND token fetch failed (API unavailable) mobile_digits={!r}", mobile_digits)
            out = await send_whatsapp_message_back(
                VERIFY_FAILED_WHATSAPP_MSG,
                sender,
                webhook_messaging_service_sid=mg_sid,
            )
            _log_twilio_send("token_api_error", out)
            return
        logger.info("WhatsApp sender rejected by BACKEND mobile_digits={!r}", mobile_digits)
        out = await send_whatsapp_message_back(
            NOT_REGISTERED_WHATSAPP_MSG,
            sender,
            webhook_messaging_service_sid=mg_sid,
        )
        _log_twilio_send("token_denied", out)
        return

    if msg_sid:
        await send_typing_indicator(msg_sid)

    body_stripped = body.strip()
    if is_new_session_command(body_stripped):
        # New-session commands must not carry metadata headers — the command
        # router matches on the full content string, so any prefix prevents
        # the exact-match from firing and the LLM receives "/new" instead.
        message_text = body_stripped
    else:
        message_text = build_inbound_plaintext(
            body=body,
            profile_name=profile_name or "",
            sender_mobile_digits=mobile_digits,
            backend_bearer=token,
            button_payload=button_payload,
            media_urls=media_urls,
            media_content_types=media_content_types,
            lat=lat_s,
            lon=lon_s,
        )

    fallback = (
        "AI而家仲喺開發緊，撞到啲小問題😅麻煩你搵下管理員幫手啦～"
        "我哋會慢慢學多啲嘢，希望之後可以幫到你更多～😉"
    )
    try:
        chat_reply = await call_viola_chat(sender, message_text)
        reply = chat_reply.content
        if chat_reply.tool_events:
            logger.info(
                "Pipeline tool_events sender={!r} events={}",
                sender,
                chat_reply.tool_events,
            )
        if not reply:
            reply = fallback
        elif (
            _looks_like_mutation_request(body)
            and _reply_claims_success(reply)
            and not _has_confirmed_project_mutation(chat_reply.tool_events)
        ):
            logger.warning(
                "Suppressed unverified success claim sender={!r} body_preview={!r} tool_events={}",
                sender,
                body[:120],
                chat_reply.tool_events,
            )
            reply = MUTATION_NOT_CONFIRMED_WHATSAPP_MSG
    except Exception:
        logger.exception("Viola /v1/chat/completions failed for {}", sender)
        reply = fallback

    try:
        out = await send_whatsapp_message_back(
            reply,
            sender,
            webhook_messaging_service_sid=mg_sid,
        )
        _log_twilio_send("final_reply", out)
    except Exception:
        logger.exception("Twilio send (final reply) failed for {}", sender)



@app.post("/api/twilio-message-status")
async def twilio_outbound_status_callback(_request: Request) -> Response:
    """Ack Twilio outbound ``status_callback`` when ``VIOLA_API_BASE`` hits this webhook (avoids 404 noise)."""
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

        snapshot = _form_to_plain_dict(form_data)
        msg_sid = str(snapshot.get("MessageSid") or snapshot.get("SmsMessageSid") or "").strip()
        cfg = _settings()
        store = get_whatsapp_debounce_store(redis_url=cfg.redis_url)
        enqueued, flush_token = await store.enqueue(
            sender,
            message_sid=msg_sid,
            snapshot=snapshot,
        )
        if not enqueued:
            logger.info(
                "Webhook duplicate MessageSid={!r} sender={!r} — ack only",
                msg_sid or "(none)",
                sender,
            )
            return Response(status_code=202)

        logger.info(
            "Webhook buffered MessageSid={!r} sender={!r} flush_token={} debounce_s={}",
            msg_sid or "(none)",
            sender,
            flush_token,
            cfg.whatsapp_debounce_seconds,
        )

        def _log_pipeline_failure(done: asyncio.Task[None]) -> None:
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.exception(
                    "Background WhatsApp pipeline failed for sender={!r}",
                    sender,
                )

        task = asyncio.create_task(
            schedule_debounced_flush(
                sender=sender,
                flush_token=flush_token,
                debounce_seconds=cfg.whatsapp_debounce_seconds,
                store=store,
                flush_callback=_whatsapp_reply_pipeline,
            )
        )
        task.add_done_callback(_log_pipeline_failure)

        # Twilio recommends a fast 2xx ack; 202 Accepted when replying later via REST API.
        return Response(status_code=202)

    except Exception:
        logger.exception("Webhook handler error")
        error_response = MessagingResponse()
        error_response.message(
            "抱歉，處理您的訊息時發生錯誤。請稍後再試。\n"
            "Sorry, an error occurred while processing your message. Please try again later."
        )
        return HTMLResponse(content=str(error_response), media_type="application/xml", status_code=500)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


_DIAG_PROBED = False


async def _probe_viola_mcp_once() -> None:
    """Hit Viola's /v1/diag once and log MCP status — visible in webhook logs.

    This is a one-shot probe per webhook process so the operator sees, without
    needing to read viola serve logs separately, whether Viola has the expected
    MCP tools registered. Repeated probes are cheap (the diag endpoint is fast)
    but we only need to log once unless the count changes.
    """
    global _DIAG_PROBED
    if _DIAG_PROBED:
        return
    _DIAG_PROBED = True
    cfg = _settings()
    base = cfg.viola_api_base.rstrip("/")
    url = f"{base}/v1/diag"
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
        logger.warning(
            "Viola has NO MCP servers configured. Backend tool calls (e.g. projects_create) will not happen. "
            "Set BACKEND_API_BASE_URL in the viola-agent container env."
        )
    elif failed:
        logger.error(
            "Viola MCP servers failed to connect: {}. Connected: {}. Run viola serve with --verbose to see the cause.",
            failed, connected,
        )
    else:
        logger.info(
            "Viola MCP ready: connected={} tools={} (sample: {})",
            connected, len(mcp_tools), mcp_tools[:5],
        )
