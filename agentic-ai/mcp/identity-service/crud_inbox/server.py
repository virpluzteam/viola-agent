from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from mcp_common.api_http import authed

mcp = FastMCP("Inbox")


@mcp.tool()
async def inbox_list(
    bearer_token: str = "",
    unread_only: bool = False,
    skip: int = 0,
    limit: int = 50,
) -> str:
    """List inbox notifications (GET /api/v1/inbox).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Returns WhatsApp delivery records scoped to the authenticated user.
    """
    params = {
        "unread_only": unread_only,
        "skip": skip,
        "limit": min(limit, 200),
    }
    return await authed(bearer_token, "GET", "/api/v1/inbox", params=params)


@mcp.tool()
async def inbox_unread_count(bearer_token: str = "") -> str:
    """Get unread inbox count (GET /api/v1/inbox/unread-count).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    """
    return await authed(bearer_token, "GET", "/api/v1/inbox/unread-count")


@mcp.tool()
async def inbox_mark_read(delivery_id: str, bearer_token: str = "") -> str:
    """Mark one inbox item as read (POST /api/v1/inbox/{delivery_id}/read).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    """
    return await authed(bearer_token, "POST", f"/api/v1/inbox/{delivery_id}/read")


@mcp.tool()
async def inbox_mark_all_read(bearer_token: str = "") -> str:
    """Mark all inbox items as read (POST /api/v1/inbox/read-all).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    """
    return await authed(bearer_token, "POST", "/api/v1/inbox/read-all")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
