from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from mcp_common.api_http import authed

mcp = FastMCP("Attendance")

_HR_PREFIX = "/api/v1/hr"


def _limit(limit: int) -> int:
    return min(limit, 200)


@mcp.tool()
async def attendance_punch(
    work_site_id: str,
    latitude: float,
    longitude: float,
    bearer_token: str = "",
    notes: str = "",
) -> str:
    """GPS attendance punch (POST /api/v1/hr/attendance/check-ins).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Server infers ``clock_in`` vs ``clock_out`` from today's last **accepted** record (Asia/Hong_Kong).
    Read ``event_type`` from the response to tell the user whether they punched in or out.
    Do not send ``event_type`` or ``recorded_at``.
    """
    if not work_site_id.strip():
        return "Error: work_site_id is required for attendance_punch."
    body: dict[str, Any] = {
        "work_site_id": work_site_id.strip(),
        "latitude": latitude,
        "longitude": longitude,
    }
    if notes.strip():
        body["notes"] = notes.strip()
    return await authed(bearer_token, "POST", f"{_HR_PREFIX}/attendance/check-ins", json_body=body)


@mcp.tool()
async def attendance_list(
    bearer_token: str = "",
    user_id: str = "",
    work_site_id: str = "",
    event_type: str = "",
    validation_status: str = "",
    recorded_from: str = "",
    recorded_to: str = "",
    skip: int = 0,
    limit: int = 50,
) -> str:
    """List attendance records (GET /api/v1/hr/attendance/records). Requires ``hr.attendance.read``.

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    ``event_type``: optional ``clock_in`` or ``clock_out``. ``validation_status``: ``accepted`` or ``rejected``.
    """
    params: dict[str, Any] = {"skip": skip, "limit": _limit(limit)}
    if user_id.strip():
        params["user_id"] = user_id.strip()
    if work_site_id.strip():
        params["work_site_id"] = work_site_id.strip()
    if event_type.strip():
        params["event_type"] = event_type.strip()
    if validation_status.strip():
        params["validation_status"] = validation_status.strip()
    if recorded_from.strip():
        params["recorded_from"] = recorded_from.strip()
    if recorded_to.strip():
        params["recorded_to"] = recorded_to.strip()
    return await authed(bearer_token, "GET", f"{_HR_PREFIX}/attendance/records", params=params)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
