from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from mcp_common.api_http import authed

mcp = FastMCP("Worksite")

_HR_PREFIX = "/api/v1/hr"


def _limit(limit: int) -> int:
    return min(limit, 200)


@mcp.tool()
async def work_sites_list(
    bearer_token: str = "",
    site_type: str = "",
    is_active: str = "",
    skip: int = 0,
    limit: int = 50,
) -> str:
    """List HR work sites (GET /api/v1/hr/work-sites).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    ``site_type``: optional ``store`` or ``warehouse``. Omit when not filtering.
    ``is_active``: optional ``true`` or ``false`` string. Omit when not filtering (do not default to false).
    """
    params: dict[str, Any] = {"skip": skip, "limit": _limit(limit)}
    if site_type.strip():
        params["site_type"] = site_type.strip()
    active = is_active.strip().lower()
    if active in ("true", "false"):
        params["is_active"] = active == "true"
    return await authed(bearer_token, "GET", f"{_HR_PREFIX}/work-sites", params=params)


@mcp.tool()
async def work_sites_create(
    name: str,
    site_type: str,
    latitude: float,
    longitude: float,
    bearer_token: str = "",
    radius_meters: float = 100.0,
) -> str:
    """Create a work site geofence (POST /api/v1/hr/work-sites). Requires ``hr.admin``.

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    ``site_type``: ``store`` or ``warehouse``.
    """
    if not name.strip():
        return "Error: name is required for work_sites_create."
    if not site_type.strip():
        return "Error: site_type is required for work_sites_create."
    body = {
        "name": name.strip(),
        "site_type": site_type.strip(),
        "latitude": latitude,
        "longitude": longitude,
        "radius_meters": radius_meters,
    }
    return await authed(bearer_token, "POST", f"{_HR_PREFIX}/work-sites", json_body=body)


@mcp.tool()
async def work_sites_update(
    work_site_id: str,
    bearer_token: str = "",
    name: str = "",
    site_type: str = "",
    latitude: float | None = None,
    longitude: float | None = None,
    radius_meters: float | None = None,
    is_active: str = "",
) -> str:
    """Update a work site (PATCH /api/v1/hr/work-sites/{id}). Requires ``hr.admin``.

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Only include fields you intend to change; omit optional args when unchanged.
    ``is_active``: optional ``true`` or ``false`` string.
    """
    if not work_site_id.strip():
        return "Error: work_site_id is required for work_sites_update."
    body: dict[str, Any] = {}
    if name.strip():
        body["name"] = name.strip()
    if site_type.strip():
        body["site_type"] = site_type.strip()
    if latitude is not None:
        body["latitude"] = latitude
    if longitude is not None:
        body["longitude"] = longitude
    if radius_meters is not None:
        body["radius_meters"] = radius_meters
    active = is_active.strip().lower()
    if active in ("true", "false"):
        body["is_active"] = active == "true"
    if not body:
        return "Error: at least one field must be provided for work_sites_update."
    return await authed(
        bearer_token,
        "PATCH",
        f"{_HR_PREFIX}/work-sites/{work_site_id.strip()}",
        json_body=body,
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
