"""
Twilio WhatsApp webhook → Viola OpenAI-compatible HTTP API (decoupled from BACKEND backend).

Prereqs:
  - ``viola serve`` reachable at ``VIOLA_API_BASE`` (default http://127.0.0.1:8900).
  - Twilio env: ``TWILIO_ACCOUNT_SID``, ``TWILIO_AUTH_TOKEN``, and ``TWILIO_WHATSAPP_NUMBER`` or ``MESSAGING_SERVICE_SID``.

Install::
    pip install ".[api,twilio,whatsapp_webhook]"
Run::
    uvicorn main:app --host 0.0.0.0 --port 8800

Probe in browser: GET ``http://127.0.0.1:8800/webhook`` (plain text). Twilio uses POST.

The handler returns **202 Accepted** immediately (Twilio-friendly) and runs Viola + outbound WhatsApp in a
background task: Twilio only waits ~15s on the callback while the LLM may take longer.

Backend business data (e.g. new projects) should be created by the Viola chatbot using configured
tools (e.g. MCP calling ``POST /api/projects``), not by regex parsing in this webhook.
Sender verification may still use ``BUSINESS_SERVICE_INTERNAL_URL``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from loguru import logger
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from twilio.twiml.messaging_response import MessagingResponse

from viola.api.whatsapp_response_template import (
    TwilioHttpResult,
    send_typing_indicator,
    send_whatsapp_message_back,
    send_whatsapp_template_message_back,
)
from viola.command.builtin import is_new_session_command
from viola.infra.redis.guards import inbound_allowed
from viola.utils.helpers import looks_like_html_response


VIOLA_AGENT_DIR = Path(__file__).resolve().parent
DEPLOYMENT_ENV_PATH = VIOLA_AGENT_DIR.parent / "deployment" / ".env"


class Settings(BaseSettings):
    """Viola HTTP client configuration (Twilio keys stay env-only via ``whatsapp_response_template``)."""

    model_config = SettingsConfigDict(
        env_file=(str(DEPLOYMENT_ENV_PATH), str(VIOLA_AGENT_DIR / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # os.getenv(...) is None when unset; str-typed fields reject None. Optional vars must be str | None.
    viola_api_base: str = Field(default="http://127.0.0.1:8900")
    backend_api_base_url: str | None = Field(
        default="http://127.0.0.1:8080",
        validation_alias=AliasChoices("BUSINESS_SERVICE_INTERNAL_URL", "BACKEND_API_BASE_URL"),
    )
    internal_secret: str | None = Field(default=None)
    # Leave unset by default so Viola ``serve`` can use its own configured model_name.
    # Sending a mismatched model triggers 400:
    # "Only configured model '<model_name>' is available".
    viola_model: str | None = Field(default=None)
    viola_timeout_s: float = Field(default=120.0)
    twilio_whatsapp_otp_content_sid: str | None = Field(default=None)
    twilio_whatsapp_quotation_reminder_content_sid: str | None = Field(default=None)
    twilio_whatsapp_email_alert_content_sid: str | None = Field(default=None)
    public_url: str | None = Field(default=None, validation_alias=AliasChoices("PUBLIC_URL"))
    frontend_public_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("FRONTEND_PUBLIC_URL"),
    )


@lru_cache
def _settings() -> Settings:
    return Settings()


def _backend_api_root() -> str:
    base = (_settings().backend_api_base_url or "").strip().rstrip("/")
    if base.lower().endswith("/api"):
        base = base[:-4]
    return base


app = FastAPI(title="Viola Twilio WhatsApp webhook", version="0.1.0")


class ViolaChatReply(NamedTuple):
    content: str
    tool_events: list[dict[str, Any]]


def _format_template_amount(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        value = float(text.replace(",", ""))
    except ValueError:
        return text
    return f"${value:,.2f}"


def _format_template_date(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        normalized = text.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).date().isoformat()
    except ValueError:
        return text


def _sanitize_template_variable(raw: str | None) -> str:
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    return text


def _quotation_template_variables(payload: Mapping[str, Any]) -> dict[str, str]:
    quotation_id = _sanitize_template_variable(
        str(payload.get("quotation_id") or payload.get("resource_label") or "")
    )
    # Twilio Content API expects positional variable keys for WhatsApp templates.
    # Keep values actual and ordered to match the approved template variable sequence.
    # Omit blank values so Twilio can use template defaults instead of rejecting empty substitutions.
    variables = {
        "1": quotation_id,
        "2": _sanitize_template_variable(str(payload.get("quotation_title") or "")),
        "3": _sanitize_template_variable(str(payload.get("client_name") or "")),
        "4": _sanitize_template_variable(str(payload.get("project_name") or "")),
        "5": _sanitize_template_variable(_format_template_amount(str(payload.get("quotation_amount") or ""))),
        "6": _sanitize_template_variable(_format_template_date(str(payload.get("updated_at") or ""))),
    }
    return {key: value for key, value in variables.items() if value}


def _email_alert_template_variables(payload: Mapping[str, Any]) -> dict[str, str]:
    """Variables for a dedicated email-alert Content Template ({{1}}..{{4}})."""
    message = _sanitize_template_variable(str(payload.get("message") or ""))
    sender = _sanitize_template_variable(str(payload.get("email_from") or ""))
    subject = _sanitize_template_variable(
        str(payload.get("email_subject") or payload.get("resource_label") or "")
    )
    purpose = _sanitize_template_variable(str(payload.get("email_purpose") or ""))
    detail = _sanitize_template_variable(str(payload.get("email_detail") or ""))
    if sender or subject or purpose or detail:
        variables = {
            "1": sender or "-",
            "2": subject or "-",
            "3": purpose or "-",
            "4": (detail or message or "-")[:800],
        }
        return variables
    # Single-body templates: only {{1}} = full alert text.
    return {"1": message[:1024] or "-"}


def _email_via_quotation_template_variables(payload: Mapping[str, Any]) -> dict[str, str]:
    """
    Interim mapping onto the existing quotation reminder template so email alerts
    can reuse the already-approved Twilio Content SID / send path.
    """
    subject = _sanitize_template_variable(
        str(payload.get("email_subject") or payload.get("resource_label") or "新邮件")
    )
    sender = _sanitize_template_variable(str(payload.get("email_from") or ""))
    purpose = _sanitize_template_variable(str(payload.get("email_purpose") or ""))
    detail = _sanitize_template_variable(str(payload.get("email_detail") or payload.get("message") or ""))
    # Pack intent + original excerpt into the largest text slot the template allows.
    project_slot = detail[:200] if detail else (purpose or "公司邮箱新邮件")
    return {
        "1": _sanitize_template_variable(str(payload.get("resource_id") or "email"))[:40],
        "2": f"[邮箱] {subject}"[:200],
        "3": sender or "-",
        "4": (purpose or "有人想询价/购买")[:200],
        "5": project_slot,
        "6": datetime.now(timezone.utc).date().isoformat(),
    }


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


async def _ingest_chatbot_message(
    *,
    session_key: str,
    body: str,
    is_new_session: bool,
    actor_id: str | None,
) -> dict[str, Any] | None:
    """Best-effort persist user utterance; never blocks the WhatsApp pipeline."""
    cfg = _settings()
    base = (cfg.backend_api_base_url or "").strip().rstrip("/")
    if base.lower().endswith("/api"):
        base = base[:-4]
    if not base:
        return None
    url = f"{base}/api/internal/chatbot-messages"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    secret = cfg.internal_secret
    if secret:
        headers["X-Backend-Secret"] = secret
    payload = {
        "session_key": session_key,
        "body": body,
        "is_new_session": is_new_session,
    }
    if actor_id:
        payload["actor_id"] = actor_id
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(url, json=payload, headers=headers)
            if response.status_code == 201:
                return response.json()
            logger.warning(
                "chatbot-messages ingest HTTP {} body={!r}",
                response.status_code,
                (response.text or "")[:300],
            )
    except Exception:
        logger.exception("chatbot-messages ingest failed for session_key={!r}", session_key)
    return None


def _jwt_subject(token: str) -> str | None:
    import base64
    import json

    try:
        segment = token.split(".")[1]
        padded = segment + "=" * (-len(segment) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded))
        sub = data.get("sub")
        return str(sub) if sub else None
    except Exception:
        return None


async def call_viola_chat(
    sender: str, message_text: str, user_id: str | None = None
) -> ViolaChatReply:
    """POST user text to Viola ``/v1/chat/completions`` (same contract as OpenAI).

    ``user_id`` (identity user, or a WhatsApp fallback for unregistered clients) is sent
    as the OpenAI ``user`` field so Viola can meter the turn's tokens against that user.
    """
    cfg = _settings()
    base = cfg.viola_api_base.rstrip("/")
    url = f"{base}/v1/chat/completions"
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
    tool_events: list[dict[str, Any]] = []
    if isinstance(raw_tool_events, list):
        for event in raw_tool_events:
            if not isinstance(event, dict):
                continue
            name = str(event.get("name") or "").strip()
            status = str(event.get("status") or "").strip()
            call_id = str(event.get("call_id") or "").strip()
            if not name:
                continue
            normalized: dict[str, Any] = {
                "name": name,
                "status": status or "ok",
                "call_id": call_id,
            }
            output = event.get("output")
            if isinstance(output, dict):
                normalized["output"] = output
            tool_events.append(normalized)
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
        # clients / sites
        "create client",
        "new client",
        "add client",
        "create client",
        "create site",
        "new site",
        "add site",
        "建立客戶",
        "新增客戶",
        "创建客户",
        "新增客户",
        "建立地盤",
        "新增地盤",
        "新建地盘",
        "新增地盘",
        # projects / pm
        "create project",
        "new project",
        "add project",
        "建立項目",
        "新增項目",
        "创建项目",
        "新增项目",
        "update project",
        "edit project",
        "修改項目",
        "更新項目",
        "修改项目",
        "更新项目",
        "delete project",
        "刪除項目",
        "删除项目",
        # allocation / scheduling
        "create allocation",
        "new allocation",
        "allocate worker",
        "create booking",
        "new booking",
        "book worker",
        "schedule worker",
        "排期",
        "預約",
        "预约",
        "安排工人",
        # material / phase
        "confirm material",
        "advance phase",
        "確認物料",
        "确认物料",
        "推進階段",
        "推进阶段",
        # leave
        "apply leave",
        "submit leave",
        "cancel leave",
        "approve leave",
        "reject leave",
        "請假",
        "取消請假",
        "批准請假",
        "拒絕請假",
        "拒绝请假",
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


_LEAVE_QR_RE = re.compile(
    r"^leave\.(agree|disagree|approve|reject|verify|refute)\.(.+)$"
)

_LEAVE_VERB_ACTION: dict[str, str] = {
    "agree": "approve",
    "approve": "approve",
    "verify": "approve",
    "disagree": "reject",
    "reject": "reject",
    "refute": "reject",
}

_LEAVE_QR_CONFIRM: dict[str, str] = {
    "approve": "已處理：你已同意呢單請假。",
    "reject": "已處理：你已拒絕呢單請假。",
}


async def _try_leave_quick_reply(
    *,
    button_payload: str | None,
    original_replied_sid: str | None,
    token: str | None,
    sender: str,
    mg_sid: str | None,
) -> bool:
    """Intercept leave approval quick-reply taps.

    Returns True if the tap was handled (caller should return immediately),
    False if this is not a leave QR tap.
    """
    if not button_payload and not original_replied_sid:
        return False

    request_id: str | None = None
    action: str | None = None

    if button_payload:
        m = _LEAVE_QR_RE.match(button_payload)
        if m:
            verb = m.group(1)
            request_id = m.group(2)
            action = _LEAVE_VERB_ACTION.get(verb)

    if not request_id and original_replied_sid:
        try:
            from viola.infra.redis.client import get_redis as _viola_redis
            redis_client = _viola_redis()
            if redis_client is not None:
                raw = await redis_client.get(f"leave:qr:{original_replied_sid}")
                if raw:
                    value = raw if isinstance(raw, str) else raw.decode()
                    parts = value.split(":", 1)
                    if len(parts) == 2:
                        request_id = parts[1]
                        if button_payload:
                            m2 = re.match(r"^leave\.(agree|disagree|approve|reject|verify|refute)", button_payload)
                            if m2:
                                action = _LEAVE_VERB_ACTION.get(m2.group(1))
        except Exception:
            logger.debug("Redis leave:qr lookup failed", exc_info=True)

    if not request_id or not action:
        return False

    if not token:
        reply = "你需要先驗證身份先可以處理請假申請。"
        out = await send_whatsapp_message_back(reply, sender, webhook_messaging_service_sid=mg_sid)
        _log_twilio_send("leave_qr_no_token", out)
        return True

    base = _backend_api_root()
    if action == "approve":
        url = f"{base}/api/v1/leave/requests/{request_id}/approve"
    else:
        url = f"{base}/api/v1/leave/requests/{request_id}/reject"

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if action == "reject":
                response = await client.post(url, headers=headers, json={"reason": ""})
            else:
                response = await client.post(url, headers=headers, json={})

        if response.status_code == 200:
            reply = _LEAVE_QR_CONFIRM.get(action, "已處理。")
        elif response.status_code == 403:
            reply = "你冇權限處理呢單請假，或者呢單已經處理咗。"
        elif response.status_code == 404:
            reply = "搵唔到對應嘅請假申請，請喺系統入面處理。"
        elif response.status_code == 409:
            reply = "呢單已經處理咗。"
        else:
            detail = (response.text or "")[:200]
            logger.error(
                "Leave QR API call failed status=%s request_id=%s detail=%s",
                response.status_code, request_id, detail,
            )
            reply = "處理請假申請時出現問題，請喺系統入面處理。"
    except Exception:
        logger.exception("Leave QR API call exception request_id=%s", request_id)
        reply = "處理請假申請時出現問題，請喺系統入面處理。"

    out = await send_whatsapp_message_back(reply, sender, webhook_messaging_service_sid=mg_sid)
    _log_twilio_send("leave_qr_reply", out)
    return True


def _looks_like_llm_error(reply_text: str) -> bool:
    text = (reply_text or "").strip()
    return text.startswith("Error calling LLM:") or text.startswith("Error:")


_MUTATION_TOOL_RE = re.compile(
    r"^mcp_.+_(create|update|delete|submit|approve|reject|cancel)$"
)
_CHECK_IN_LINK_TOOL_SUFFIX = "attendance_check_in_link_create"


def _has_confirmed_backend_mutation(tool_events: list[dict[str, Any]]) -> bool:
    """Return True when any MCP write tool completed successfully.

    Matches ``mcp_*_(create|update|delete|submit|approve|reject|cancel)`` so
    leave draft submit / approve / reject / cancel count as confirmed writes
    alongside classic create/update/delete tools (server names may contain hyphens).
    """
    for event in tool_events:
        name = str(event.get("name") or "")
        status = str(event.get("status") or "ok").lower()
        if _MUTATION_TOOL_RE.match(name) and status == "ok":
            return True
    return False


def _check_in_link_output(tool_events: list[dict[str, Any]]) -> tuple[str, int] | None:
    for event in tool_events:
        name = str(event.get("name") or "").strip()
        status = str(event.get("status") or "ok").strip().lower()
        if not name.endswith(_CHECK_IN_LINK_TOOL_SUFFIX) or status != "ok":
            continue
        output = event.get("output")
        if not isinstance(output, Mapping):
            continue
        url = str(output.get("url") or "").strip()
        if not url:
            continue
        expires_in_raw = output.get("expires_in_seconds")
        expires_in = 300
        if isinstance(expires_in_raw, (int, float)):
            expires_in = max(0, int(expires_in_raw))
        return url, expires_in
    return None


def _public_web_origin() -> str:
    settings = _settings()
    for candidate in (settings.public_url, settings.frontend_public_url):
        origin = (candidate or "").strip().rstrip("/")
        if origin:
            return origin
    return ""


def _absolute_public_url(url: str) -> str:
    """Turn a root-relative check-in path into a clickable public URL."""
    text = (url or "").strip()
    if not text or "://" in text.split("?", 1)[0]:
        return text
    origin = _public_web_origin()
    if not origin:
        return text
    path = text if text.startswith("/") else f"/{text}"
    return f"{origin}{path}"


def _format_check_in_link_reply(url: str, expires_in_seconds: int) -> str:
    minutes = max(1, round(expires_in_seconds / 60))
    link = _absolute_public_url(url)
    return (
        "✅ Please click the following link to clock in:\n\n"
        f"{link}\n\n"
        "📍 The system will capture your location and record the clock-in time.\n"
        f"⏰ Link expires in: {minutes} minutes"
    )


async def _fetch_jwt_token_via_internal(mobile_digits: str) -> tuple[str | None, str]:
    """Obtain an identity-service JWT for a staff/user WhatsApp sender.

    Uses ``POST /api/whatsapp-auth/token`` (proxied to identity-service).
    Returns ``(token, reason)`` where *reason* is ``"ok"``, ``"not_registered"``, or
    ``"api_error"``.  Caches valid tokens per sender until ``_TOKEN_REFRESH_BUFFER_S``
    seconds before expiry so we don't issue a new token on every message.
    """
    cached = _token_cache.get(mobile_digits)
    if cached is not None and time.monotonic() < cached.expires_at:
        return cached.token, "ok"

    base = _backend_api_root()
    url = f"{base}/api/whatsapp-auth/token"
    try:
        headers: dict[str, str] = {"Accept": "application/json"}
        secret = _settings().internal_secret
        if secret:
            headers["X-Backend-Secret"] = secret
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(url, json={"mobile_digits": mobile_digits}, headers=headers)
            if response.status_code == 401:
                logger.info(
                    "Identity WhatsApp token denied (not a staff user) mobile_digits={!r}",
                    mobile_digits,
                )
                return None, "not_registered"
            if response.status_code != 200:
                logger.warning(
                    "Identity WhatsApp token HTTP {} for mobile_digits={!r} body={!r}",
                    response.status_code,
                    mobile_digits,
                    (response.text or "")[:500],
                )
                return None, "api_error"
            data = response.json()
            token = data.get("access_token")
            if not token:
                logger.warning("Identity token response missing access_token for mobile_digits={!r}", mobile_digits)
                return None, "api_error"
            expires_in = int(data.get("expires_in_seconds") or 3600)
            _token_cache[mobile_digits] = _CachedToken(
                token=token,
                expires_at=time.monotonic() + expires_in - _TOKEN_REFRESH_BUFFER_S,
            )
            return token, "ok"
    except Exception:
        logger.exception("Identity token request failed for mobile_digits={!r}", mobile_digits)
        return None, "api_error"


async def _verify_client_via_internal(mobile_digits: str) -> tuple[bool, str]:
    """Check whether *mobile_digits* matches a WhatsApp-enabled CRM client.

    Uses ``POST /api/whatsapp-auth/client/verify`` on business-service.
    Returns ``(allowed, reason)`` where *reason* is ``"ok"``, ``"not_registered"``,
    or ``"api_error"``. Does not mint a JWT — Viola fetches that later via
    ``mobile_digits``.
    """
    base = _backend_api_root()
    url = f"{base}/api/whatsapp-auth/client/verify"
    try:
        headers: dict[str, str] = {"Accept": "application/json"}
        secret = _settings().internal_secret
        if secret:
            headers["X-Backend-Secret"] = secret
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(url, json={"mobile_digits": mobile_digits}, headers=headers)
            if response.status_code != 200:
                logger.warning(
                    "Client WhatsApp verify HTTP {} for mobile_digits={!r} body={!r}",
                    response.status_code,
                    mobile_digits,
                    (response.text or "")[:500],
                )
                return False, "api_error"
            data = response.json()
            if data.get("allowed"):
                logger.info(
                    "WhatsApp sender allowed as client mobile_digits={!r} client_id={!r}",
                    mobile_digits,
                    data.get("client_id"),
                )
                return True, "ok"
            logger.info("Client WhatsApp verify denied mobile_digits={!r}", mobile_digits)
            return False, "not_registered"
    except Exception:
        logger.exception("Client WhatsApp verify failed for mobile_digits={!r}", mobile_digits)
        return False, "api_error"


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
            "BUSINESS_SERVICE_INTERNAL_URL is empty; blocking pipeline.",
        )
        out = await send_whatsapp_message_back(
            NOT_REGISTERED_WHATSAPP_MSG,
            sender,
            webhook_messaging_service_sid=mg_sid,
        )
        _log_twilio_send("BUSINESS_SERVICE_INTERNAL_URL is empty", out)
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
            logger.error("Identity token fetch failed (API unavailable) mobile_digits={!r}", mobile_digits)
            out = await send_whatsapp_message_back(
                VERIFY_FAILED_WHATSAPP_MSG,
                sender,
                webhook_messaging_service_sid=mg_sid,
            )
            _log_twilio_send("token_api_error", out)
            return
        client_ok, client_reason = await _verify_client_via_internal(mobile_digits)
        if not client_ok:
            if client_reason == "api_error":
                logger.error("Client verify failed (API unavailable) mobile_digits={!r}", mobile_digits)
                out = await send_whatsapp_message_back(
                    VERIFY_FAILED_WHATSAPP_MSG,
                    sender,
                    webhook_messaging_service_sid=mg_sid,
                )
                _log_twilio_send("client_verify_api_error", out)
                return
            logger.info("WhatsApp sender rejected by identity and client auth mobile_digits={!r}", mobile_digits)
            out = await send_whatsapp_message_back(
                NOT_REGISTERED_WHATSAPP_MSG,
                sender,
                webhook_messaging_service_sid=mg_sid,
            )
            _log_twilio_send("token_denied", out)
            return
    else:
        logger.info("WhatsApp sender authenticated as identity user mobile_digits={!r}", mobile_digits)

    original_replied_sid = str(snapshot.get("OriginalRepliedMessageSid") or "").strip() or None

    if button_payload or original_replied_sid:
        handled = await _try_leave_quick_reply(
            button_payload=button_payload,
            original_replied_sid=original_replied_sid,
            token=token,
            sender=sender,
            mg_sid=mg_sid,
        )
        if handled:
            logger.info(
                "Leave QR intercepted sender={!r} payload={!r}",
                sender, button_payload,
            )
            return

    if msg_sid:
        await send_typing_indicator(msg_sid)

    body_stripped = body.strip()
    session_key = f"api:{mobile_digits}"
    is_new = is_new_session_command(body_stripped)
    ingest = await _ingest_chatbot_message(
        session_key=session_key,
        body=body_stripped,
        is_new_session=is_new,
        actor_id=_jwt_subject(token) if token else None,
    )
    if ingest and token:
        try:
            from chatbot_audit_ctx import write_audit_ctx

            write_audit_ctx(
                token,
                {
                    "session_key": ingest.get("session_key") or session_key,
                    "session_epoch": ingest.get("session_epoch"),
                    "message_id": ingest.get("id"),
                },
            )
        except Exception:
            logger.debug("Failed to write audit ctx before Viola chat", exc_info=True)

    if is_new:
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
        billing_user = (_jwt_subject(token) if token else None) or f"whatsapp:{mobile_digits}"
        chat_reply = await call_viola_chat(sender, message_text, user_id=billing_user)
        reply = chat_reply.content
        check_in_link_output = _check_in_link_output(chat_reply.tool_events)
        if chat_reply.tool_events:
            logger.info(
                "Pipeline tool_events sender={!r} events={}",
                sender,
                chat_reply.tool_events,
            )
        if check_in_link_output is not None:
            link_url, expires_in_seconds = check_in_link_output
            reply = _format_check_in_link_reply(link_url, expires_in_seconds)
        if not reply:
            reply = fallback
        elif looks_like_html_response(reply):
            logger.error(
                "Suppressed HTML upstream reply sender={!r} preview={!r}",
                sender,
                reply[:120],
            )
            reply = fallback
        elif _looks_like_llm_error(reply):
            logger.error(
                "Suppressed LLM error reply sender={!r} preview={!r}",
                sender,
                reply[:120],
            )
            reply = fallback
        elif (
            _looks_like_mutation_request(body)
            and _reply_claims_success(reply)
            and not _has_confirmed_backend_mutation(chat_reply.tool_events)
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
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/json" in content_type:
            cfg = _settings()
            secret = (cfg.internal_secret or "").strip()
            inbound_secret = (request.headers.get("X-Internal-Secret") or "").strip()
            if secret and inbound_secret != secret:
                logger.warning("Backend webhook rejected: invalid internal secret")
                return JSONResponse({"ok": False, "message": "Forbidden"}, status_code=403)

            try:
                payload = await request.json()
            except Exception:
                logger.warning("Backend webhook invalid JSON body")
                return JSONResponse({"ok": False, "message": "Invalid JSON body"}, status_code=400)

            if not isinstance(payload, dict):
                return JSONResponse({"ok": False, "message": "Invalid payload"}, status_code=400)

            delivery_id = str(payload.get("delivery_id") or "").strip() or "(none)"
            to_mobile_digits = "".join(ch for ch in str(payload.get("to_mobile_digits") or "") if ch.isdigit())
            message = str(payload.get("message") or "").strip()
            behavior = str(payload.get("behavior") or "").strip()
            resource_type = str(payload.get("resource_type") or "").strip()
            verification_code = str(payload.get("verification_code") or "").strip()
            if len(to_mobile_digits) < 8 or not message:
                return JSONResponse(
                    {"ok": False, "message": "to_mobile_digits and message are required"},
                    status_code=422,
                )
            if not await inbound_allowed(f"backend:{to_mobile_digits}"):
                return JSONResponse({"ok": False, "message": "Too many requests"}, status_code=429)

            recipient = f"+{to_mobile_digits}"
            logger.info(
                "Backend webhook accepted delivery_id={!r} to_mobile_digits={!r}",
                delivery_id,
                to_mobile_digits,
            )
            if resource_type == "auth_verification" and (cfg.twilio_whatsapp_otp_content_sid or "").strip():
                otp_code = "".join(ch for ch in verification_code if ch.isdigit())
                if not otp_code:
                    match = re.search(r"\b(\d{6})\b", message)
                    otp_code = match.group(1) if match else ""
                content_variables = {"1": otp_code} if otp_code else None
                result = await send_whatsapp_template_message_back(
                    content_sid=(cfg.twilio_whatsapp_otp_content_sid or "").strip(),
                    content_variables=content_variables,
                    recipient=recipient,
                )
            elif (
                behavior == "quotation_send_to_client"
                and resource_type == "quotation"
                and (cfg.twilio_whatsapp_quotation_reminder_content_sid or "").strip()
            ):
                result = await send_whatsapp_template_message_back(
                    content_sid=(cfg.twilio_whatsapp_quotation_reminder_content_sid or "").strip(),
                    content_variables=_quotation_template_variables(payload),
                    recipient=recipient,
                )
            elif behavior == "email_received" or resource_type == "mailbox_message":
                # Business-initiated WhatsApp must use Content Templates (same path as OTP/quotation).
                # Freeform body is rejected outside the 24h client-care window.
                email_sid = (cfg.twilio_whatsapp_email_alert_content_sid or "").strip()
                quotation_sid = (cfg.twilio_whatsapp_quotation_reminder_content_sid or "").strip()
                if email_sid:
                    logger.info("email_alert using dedicated Content SID")
                    result = await send_whatsapp_template_message_back(
                        content_sid=email_sid,
                        content_variables=_email_alert_template_variables(payload),
                        recipient=recipient,
                    )
                elif quotation_sid:
                    logger.warning(
                        "email_alert falling back to quotation Content SID "
                        "(set TWILIO_WHATSAPP_EMAIL_ALERT_CONTENT_SID for a dedicated template)"
                    )
                    result = await send_whatsapp_template_message_back(
                        content_sid=quotation_sid,
                        content_variables=_email_via_quotation_template_variables(payload),
                        recipient=recipient,
                    )
                else:
                    logger.warning(
                        "email_alert no Content SID configured; freeform send often fails outside 24h window"
                    )
                    result = await send_whatsapp_message_back(message, recipient)
            else:
                result = await send_whatsapp_message_back(message, recipient)
            _log_twilio_send("backend_webhook", result)
            if result.status_code >= 400:
                return JSONResponse(
                    {
                        "ok": False,
                        "delivery_id": delivery_id,
                        "message": "Twilio delivery failed",
                        "detail": result.content,
                    },
                    status_code=502,
                )
            return JSONResponse({"ok": True, "delivery_id": delivery_id}, status_code=200)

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
            exc = done.exception()
            if exc is not None:
                logger.exception(
                    "Background WhatsApp pipeline failed for sender={!r}",
                    sender,
                )

        task = asyncio.create_task(_whatsapp_reply_pipeline(snapshot))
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
            "Set BUSINESS_SERVICE_INTERNAL_URL in the viola-agent container env."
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
