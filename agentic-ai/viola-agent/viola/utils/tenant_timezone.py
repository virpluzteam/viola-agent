"""Apply tenant timezone from identity-service after config load."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger

from viola.config.schema import Config

_DEFAULT_IDENTITY_BASE = "http://127.0.0.1:8001"
_DEFAULT_TIMEOUT_S = 2.0


def _identity_base_url() -> str:
    raw = os.environ.get("IDENTITY_SERVICE_INTERNAL_URL", _DEFAULT_IDENTITY_BASE).strip().rstrip("/")
    return raw or _DEFAULT_IDENTITY_BASE


def _validate_timezone(name: str) -> str | None:
    candidate = name.strip()
    if not candidate:
        return None
    try:
        ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return None
    return candidate


def apply_tenant_timezone_from_identity(config: Config) -> Config:
    """Fetch company profile timezone; keep current config value on failure."""
    url = f"{_identity_base_url()}/api/internal/company"
    headers = {"Accept": "application/json"}
    secret = os.environ.get("INTERNAL_SECRET", "").strip()
    if secret:
        headers["X-Backend-Secret"] = secret

    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=_DEFAULT_TIMEOUT_S) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        logger.warning(
            "Could not fetch tenant timezone from identity ({}); using configured default {}",
            exc,
            config.agents.defaults.timezone,
        )
        return config

    timezone_name = payload.get("tenant_timezone") if isinstance(payload, dict) else None
    validated = _validate_timezone(str(timezone_name or ""))
    if not validated:
        logger.warning(
            "Identity company profile returned invalid tenant_timezone {!r}; using configured default {}",
            timezone_name,
            config.agents.defaults.timezone,
        )
        return config

    config.agents.defaults.timezone = validated
    logger.info("Agent timezone set from identity company profile: {}", validated)
    return config
