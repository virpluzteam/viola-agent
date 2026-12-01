"""Redis key builder. Prefix + service + purpose — Cluster-safe (no numbered DBs)."""

from __future__ import annotations


def redis_key(prefix: str, svc: str, purpose: str, *parts: str) -> str:
    safe = [str(part).replace(":", "_") for part in parts]
    return ":".join([prefix, svc, purpose, *safe])
