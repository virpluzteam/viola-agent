"""WhatsApp 24-hour customer-service window.

Every inbound WhatsApp message stores ``last_inbound:<E.164>`` (the arrival time) with a
24-hour TTL. Inside the window the business may send any text; outside it only an
approved template. Storage follows the guard policy in :mod:`viola.infra.redis.guards`:
Redis in production (errors raise :class:`GuardUnavailableError`), memory in development
without ``REDIS_URL``.
"""

from __future__ import annotations

import time

from viola.infra.redis.guards import recall, remember

WINDOW_S = 24 * 3600
# Treat the last minute as closed: a text sent at 23:59:59 may reach Meta after 24:00.
SAFETY_MARGIN_S = 60


def normalize_number(raw: str | None) -> str | None:
    """``whatsapp:+852...``, ``wa:+852...``, ``+852...`` or ``852...`` → ``+852...``."""
    value = (raw or "").strip()
    for prefix in ("whatsapp:", "wa:"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):].strip()
    digits = "".join(c for c in value if c.isdigit())
    if len(digits) < 8 or len(digits) > 15:
        return None
    return f"+{digits}"


_PURPOSE = "last_inbound"


async def record_inbound(raw_number: str, *, now: float | None = None) -> None:
    number = normalize_number(raw_number)
    if number:
        await remember(_PURPOSE, number, str(now if now is not None else time.time()), ttl_s=WINDOW_S)


async def last_inbound_at(raw_number: str) -> float | None:
    number = normalize_number(raw_number)
    if not number:
        return None
    value = await recall(_PURPOSE, number)
    try:
        return float(value) if value else None
    except ValueError:
        return None


async def window_open(raw_number: str, *, now: float | None = None) -> bool:
    last = await last_inbound_at(raw_number)
    if last is None:
        return False
    now = now if now is not None else time.time()
    return now - last < WINDOW_S - SAFETY_MARGIN_S
