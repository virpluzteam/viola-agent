"""S2S client for the company billing-service (``POST /api/v1/billing/usage``).

One Viola deploy meters into one billing tenant. Each finished chat turn posts its
summed LLM token usage against the identity user that sent it. Posting is fail-open:
transport or HTTP errors are logged and never surface to the chat reply.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx
from loguru import logger

IDEMPOTENCY_KEY_MAX = 128
RESOURCE_ID_MAX = 128
DEFAULT_CONSUMER = "egg-viola"
DEFAULT_AGENT_NAME = "virpluz/viola-agent"

_pending: set[asyncio.Task[None]] = set()


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def billing_enabled() -> bool:
    return bool(_env("BILLING_SERVICE_URL") and _env("SERVICE_TOKEN_BILLING"))


def _tenant_id() -> str:
    return _env("TENANT_INSTANCE_ID")


def _provider() -> str:
    return _env("MODEL_PROVIDER_DEFAULT")


def usage_totals(usage: dict[str, Any] | None) -> tuple[int, int, int, int]:
    """Return ``(input, output, cached, total)`` from a provider usage dict."""
    usage = usage or {}

    def _int(key: str) -> int:
        try:
            return max(0, int(usage.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    prompt = _int("prompt_tokens")
    completion = _int("completion_tokens")
    cached = _int("cached_tokens")
    total = _int("total_tokens") or prompt + completion
    return prompt, completion, cached, total


def build_payload(
    *,
    user_id: str,
    session_id: str,
    turn_id: str,
    model: str,
    usage: dict[str, Any],
    provider: str | None = None,
) -> dict[str, Any] | None:
    """Build the ``POST /usage`` body, or ``None`` when there is nothing to meter.

    *provider* is the backend that served *model*; it defaults to the chat
    provider (``MODEL_PROVIDER_DEFAULT``). Speech-to-text rows pass the
    transcription provider.
    """
    input_tokens, output_tokens, cached_tokens, total = usage_totals(usage)
    tenant_id = _tenant_id()
    key_id = _env("OPENROUTER_API_KEY_ID")
    if total <= 0 or not user_id or not tenant_id or not key_id:
        return None
    return {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "consumer": _env("BILLING_CONSUMER", DEFAULT_CONSUMER),
        "agent_name": _env("BILLING_AGENT_NAME", DEFAULT_AGENT_NAME),
        "idempotency_key": f"{session_id}:{turn_id}"[-IDEMPOTENCY_KEY_MAX:],
        "session_id": session_id[:RESOURCE_ID_MAX],
        "provider": provider or _provider(),
        "model": model,
        "key_id": key_id,
        "external_usage": {
            "input": input_tokens,
            "output": output_tokens,
            "cached": cached_tokens,
            "total": total,
        },
        "resource_type": "chat_session",
        "resource_id": session_id[:RESOURCE_ID_MAX],
    }


async def post_usage(payload: dict[str, Any]) -> dict[str, Any] | None:
    """POST one usage row. Returns the response JSON, or ``None`` on any failure."""
    url = f"{_env('BILLING_SERVICE_URL').rstrip('/')}/api/v1/billing/usage"
    headers = {"X-Service-Token": _env("SERVICE_TOKEN_BILLING")}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(url, headers=headers, json=payload)
    except Exception:
        logger.exception(
            "billing POST /usage transport error key={} user={}",
            payload.get("idempotency_key"),
            payload.get("user_id"),
        )
        return None
    if response.status_code not in (200, 201):
        logger.error(
            "billing POST /usage failed status={} body={} key={} user={}",
            response.status_code,
            response.text[:500],
            payload.get("idempotency_key"),
            payload.get("user_id"),
        )
        return None
    body = response.json()
    logger.info(
        "billing usage recorded user={} tokens={} replayed={}",
        payload.get("user_id"),
        payload["external_usage"]["total"],
        bool(isinstance(body, dict) and body.get("replayed")),
    )
    return body if isinstance(body, dict) else None


def record_turn_usage(
    *,
    user_id: str | None,
    session_id: str,
    turn_id: str,
    model: str,
    usage: dict[str, Any] | None,
    provider: str | None = None,
) -> None:
    """Schedule a background ``POST /usage`` for one turn (no-op if disabled)."""
    if not billing_enabled():
        return
    payload = build_payload(
        user_id=(user_id or "").strip(),
        session_id=session_id,
        turn_id=turn_id,
        model=model,
        usage=usage or {},
        provider=provider,
    )
    if payload is None:
        if usage_totals(usage)[3] > 0:
            logger.warning(
                "billing usage skipped: missing user, OPENROUTER_API_KEY_ID or tenant id (session={})",
                session_id,
            )
        return
    task = asyncio.create_task(post_usage(payload))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
