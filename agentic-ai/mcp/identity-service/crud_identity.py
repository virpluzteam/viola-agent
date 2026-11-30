from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from mcp_common.identity_http import identity_authed

mcp = FastMCP("Identity")

_USERS_PATH = "/api/v1/identity/users"


@mcp.tool()
async def users_list(
    bearer_token: str = "",
    role_code: str = "worker",
    status: str = "active",
    skip: int = 0,
    limit: int = 50,
) -> str:
    """List identity users (GET /api/v1/identity/users).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Defaults to active workers. Non-admin callers must pass ``role_code`` (enforced server-side).
    Listing workers requires ``pm.worker.read`` on the JWT.
    """
    params: dict[str, Any] = {"skip": skip, "limit": min(limit, 200)}
    if role_code.strip():
        params["role_code"] = role_code.strip()
    if status.strip():
        params["status"] = status.strip()
    return await identity_authed(bearer_token, "GET", _USERS_PATH, params=params)


@mcp.tool()
async def users_search(
    name: str,
    bearer_token: str = "",
    role_code: str = "worker",
    status: str = "active",
    skip: int = 0,
    limit: int = 50,
) -> str:
    """Search identity users by name (GET /api/v1/identity/users?name=...).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Matches ``english_name``, ``chinese_name``, or ``username`` (case-insensitive). Use before ``allocation_create`` to
    resolve a worker name to ``user_id``.
    """
    if not name.strip():
        return "Error: name is required for users_search."
    params: dict[str, Any] = {
        "name": name.strip(),
        "skip": skip,
        "limit": min(limit, 200),
    }
    if role_code.strip():
        params["role_code"] = role_code.strip()
    if status.strip():
        params["status"] = status.strip()
    return await identity_authed(bearer_token, "GET", _USERS_PATH, params=params)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
