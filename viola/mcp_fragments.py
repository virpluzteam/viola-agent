"""Discover and merge MCP fragment.json from installed packages.

Each MCP service package registers via:

    [project.entry-points."viola.mcp_fragments"]
    identity = "identity_mcp:load_fragment"

``load_fragment`` must return a ``dict[str, Any]`` of server-name → config.

Falls back to legacy ``mcp_common/fragment.json`` when no entry points exist
(older single-package installs).
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

_ENTRY_POINT_GROUP = "viola.mcp_fragments"


def load_mcp_fragments() -> dict[str, Any]:
    """Merge all registered MCP fragments. Later entry points win on key clash."""
    merged: dict[str, Any] = {}

    try:
        from importlib.metadata import entry_points
    except ImportError:
        entry_points = None  # type: ignore[assignment]

    if entry_points is not None:
        try:
            selected = entry_points(group=_ENTRY_POINT_GROUP)
        except TypeError:
            # Python < 3.10 style
            selected = entry_points().get(_ENTRY_POINT_GROUP, [])  # type: ignore[union-attr]
        for ep in selected:
            try:
                loader = ep.load()
                data = loader() if callable(loader) else loader
                if isinstance(data, dict):
                    merged.update(data)
                else:
                    logger.warning(
                        "MCP fragment entry point %r did not return a dict", ep.name
                    )
            except Exception as exc:
                logger.warning("Failed to load MCP fragment %r: %s", ep.name, exc)

    if merged:
        return merged

    # Legacy single-package layout
    try:
        from importlib.resources import files as _res_files

        text = (_res_files("mcp_common") / "fragment.json").read_text(encoding="utf-8")
        return json.loads(text)  # type: ignore[return-value]
    except Exception as exc:
        logger.debug("No MCP fragments available: {}", exc)
        return {}
