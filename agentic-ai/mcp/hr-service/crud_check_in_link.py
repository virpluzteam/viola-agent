from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from mcp_common.api_http import authed

mcp = FastMCP("Attendance Check-In Link")

_HR_PREFIX = "/api/v1/hr"


@mcp.tool()
async def attendance_check_in_link_create(
    bearer_token: str = "",
    ttl_seconds: int = 300,
) -> str:
    """Create a short-lived public check-in link for WhatsApp users.

    Use this tool for WhatsApp/API attendance intents before asking for manual coordinates.
    The returned JSON includes ``url`` and ``expires_in_seconds``.
    """
    body: dict[str, Any] = {}
    if ttl_seconds > 0:
        body["ttl_seconds"] = ttl_seconds
    return await authed(
        bearer_token,
        "POST",
        f"{_HR_PREFIX}/attendance/check-in-links",
        json_body=body,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
