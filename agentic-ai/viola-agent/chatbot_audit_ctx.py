"""Write chatbot audit context for MCP subprocess (shared /tmp layout with mcp_common.audit_ctx_file)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

_DEFAULT_DIR = Path(os.environ.get("AUDIT_CTX_DIR", "/tmp/audit"))


def audit_ctx_path(bearer_token: str) -> Path:
    digest = hashlib.sha256(bearer_token.strip().encode()).hexdigest()[:16]
    return _DEFAULT_DIR / f"bearer-{digest}.json"


def write_audit_ctx(bearer_token: str, ctx: dict[str, Any]) -> None:
    path = audit_ctx_path(bearer_token)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ctx), encoding="utf-8")
