"""Report LLM token usage to the Virpluz token billing service.

Follows the billing integration guide: every successful LLM call is saved to a
local SQLite outbox first, then POSTed to ``/api/v1/billing/usage``. Records
survive billing-service downtime and are retried with the same idempotency key.
Billing never raises into the agent.

Enabled only when all of these are set:
    BILLING_SERVICE_URL, BILLING_SERVICE_TOKEN, BILLING_TENANT_ID,
    BILLING_CONSUMER, OPENROUTER_API_KEY_ID
Optional:
    BILLING_PROVIDER       provider name reported to billing (default: openrouter)
    BILLING_OUTBOX_PATH    SQLite outbox path (default: ~/.viola/billing_outbox.db)
    BILLING_FLUSH_INTERVAL_S  background resend interval (default: 60)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

_USAGE_PATH = "/api/v1/billing/usage"


@dataclass(frozen=True)
class BillingContext:
    user_id: str
    conversation_id: str


billing_context: ContextVar[BillingContext | None] = ContextVar("billing_context", default=None)


def set_billing_context(user_id: str, conversation_id: str) -> None:
    billing_context.set(BillingContext(user_id=user_id, conversation_id=conversation_id))


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def enabled() -> bool:
    return all(
        _env(n)
        for n in (
            "BILLING_SERVICE_URL",
            "BILLING_SERVICE_TOKEN",
            "BILLING_TENANT_ID",
            "BILLING_CONSUMER",
            "OPENROUTER_API_KEY_ID",
        )
    )


def _consumer() -> str:
    """Billing requires a lowercase slug."""
    raw = _env("BILLING_CONSUMER").lower()
    return re.sub(r"[^a-z0-9]+", "-", raw).strip("-")


def outbox_path() -> Path:
    raw = _env("BILLING_OUTBOX_PATH")
    path = Path(raw).expanduser() if raw else Path.home() / ".viola" / "billing_outbox.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(outbox_path(), timeout=10)
    db.execute(
        "CREATE TABLE IF NOT EXISTS outbox ("
        "key TEXT PRIMARY KEY, body TEXT NOT NULL, error TEXT, rejected INTEGER DEFAULT 0)"
    )
    return db


def _insert(key: str, body: dict[str, Any]) -> None:
    with closing(_db()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO outbox (key, body) VALUES (?, ?)", (key, json.dumps(body))
        )


def _pending(limit: int) -> list[tuple[str, str]]:
    with closing(_db()) as db:
        return db.execute(
            "SELECT key, body FROM outbox WHERE rejected = 0 ORDER BY rowid LIMIT ?", (limit,)
        ).fetchall()


def _delete(key: str) -> None:
    with closing(_db()) as db, db:
        db.execute("DELETE FROM outbox WHERE key = ?", (key,))


def _reject(key: str, error: str) -> None:
    with closing(_db()) as db, db:
        db.execute("UPDATE outbox SET rejected = 1, error = ? WHERE key = ?", (error, key))


async def _send(client: httpx.AsyncClient, key: str, body: str) -> bool:
    """Send one saved record. Returns False if the service is unavailable."""
    try:
        r = await client.post(
            _env("BILLING_SERVICE_URL").rstrip("/") + _USAGE_PATH,
            headers={"X-Service-Token": _env("BILLING_SERVICE_TOKEN")},
            content=body,
            timeout=5,
        )
    except httpx.HTTPError as exc:
        logger.warning("billing unreachable, will retry: {}", exc)
        return False
    if r.status_code >= 500 or r.status_code == 429:
        logger.warning("billing busy ({}), will retry", r.status_code)
        return False
    if r.status_code == 200:
        await asyncio.to_thread(_delete, key)
    else:  # 4xx: retrying the same request will not help; keep it for inspection.
        logger.error("billing rejected {}: {} {}", key, r.status_code, r.text[:500])
        await asyncio.to_thread(_reject, key, r.text[:2000])
    return True


_flush_lock: asyncio.Lock | None = None
_flusher_task: asyncio.Task | None = None
_background: set[asyncio.Task] = set()


async def flush(limit: int = 20) -> None:
    """Send records that are still waiting. Safe to call at any time."""
    global _flush_lock
    if not enabled():
        return
    if _flush_lock is None:
        _flush_lock = asyncio.Lock()
    async with _flush_lock:
        try:
            rows = await asyncio.to_thread(_pending, limit)
            if not rows:
                return
            async with httpx.AsyncClient() as client:
                for key, body in rows:
                    if not await _send(client, key, body):
                        break
        except Exception:
            logger.exception("billing flush failed")


async def _periodic_flush() -> None:
    interval = float(_env("BILLING_FLUSH_INTERVAL_S") or 60)
    while True:
        await asyncio.sleep(interval)
        await flush(100)


def _ensure_flusher() -> None:
    global _flusher_task
    if _flusher_task is None or _flusher_task.done():
        _flusher_task = asyncio.get_running_loop().create_task(_periodic_flush())


def _total_tokens(usage: dict[str, int]) -> int:
    total = int(usage.get("total_tokens") or 0)
    if total <= 0:
        total = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    return total


async def record_llm_usage(
    *,
    usage: dict[str, int],
    model: str | None,
    response_id: str | None = None,
) -> None:
    """Save one successful LLM call to the outbox and send it in the background."""
    try:
        if not enabled():
            return
        total = _total_tokens(usage or {})
        if total <= 0 or not model:
            return
        ctx = billing_context.get() or BillingContext("system", "system")
        call_id = response_id or f"viola-{uuid.uuid4()}"
        body = {
            "tenant_id": _env("BILLING_TENANT_ID"),
            "consumer": _consumer(),
            "key_id": _env("OPENROUTER_API_KEY_ID"),
            "idempotency_key": call_id,
            "user_id": ctx.user_id,
            "provider": _env("BILLING_PROVIDER") or "openrouter",
            "model": model,
            "resource_type": "chat",
            "resource_id": ctx.conversation_id,
            "external_usage": {"total": total},
        }
        await asyncio.to_thread(_insert, call_id, body)
        _ensure_flusher()
        task = asyncio.get_running_loop().create_task(flush())
        _background.add(task)
        task.add_done_callback(_background.discard)
    except Exception:  # billing must never break the agent
        logger.exception("could not record billing usage")
