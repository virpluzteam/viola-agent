"""Shared asyncio Redis client for viola-agent."""

from __future__ import annotations

import os

from viola.infra.redis.runtime import create_client_holder

SERVICE_CODE = "viola"

_runtime = create_client_holder(
    svc=SERVICE_CODE,
    url_factory=lambda: os.environ.get("REDIS_URL", ""),
    prefix_factory=lambda: os.environ.get("REDIS_KEY_PREFIX", ""),
)

get_redis = _runtime.get
set_redis = _runtime.set
reset_redis = _runtime.reset
key_prefix = _runtime.key_prefix
close_redis = _runtime.close
