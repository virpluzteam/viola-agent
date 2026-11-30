"""Identity / inbox MCP fragment for Viola auto-registration."""

from __future__ import annotations

import json
from importlib.resources import files
from typing import Any


def load_fragment() -> dict[str, Any]:
    text = files("identity_mcp").joinpath("fragment.json").read_text(encoding="utf-8")
    return json.loads(text)
