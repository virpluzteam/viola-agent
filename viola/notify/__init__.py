"""Proactive WhatsApp notifications (replaces the old notification-service).

- :func:`send`: text inside the 24-hour window, an approved template outside it,
  otherwise nothing (``template_required``). Idempotent per ``idempotency_key``.
- :mod:`viola.notify.window`: records the last inbound message per number.
- :mod:`viola.notify.catalog`: ``templates.yaml`` and the ContentSid map.
- :mod:`viola.notify.twilio_content`: ``viola templates sync`` / ``status``.
"""

from viola.notify.service import (
    CONFLICT,
    IN_PROGRESS,
    INVALID,
    SENT,
    TEMPLATE_REQUIRED,
    TWILIO_ERROR,
    NotifyRequestError,
    NotifyResult,
    send,
)
from viola.notify.window import normalize_number, record_inbound, window_open

__all__ = [
    "CONFLICT",
    "IN_PROGRESS",
    "INVALID",
    "SENT",
    "TEMPLATE_REQUIRED",
    "TWILIO_ERROR",
    "NotifyRequestError",
    "NotifyResult",
    "normalize_number",
    "record_inbound",
    "send",
    "window_open",
]
