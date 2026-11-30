from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from mcp_common.api_http import authed

mcp = FastMCP("Leave")

_LEAVE_PREFIX = "/api/v1/leave"


def _limit(limit: int) -> int:
    return min(limit, 200)


@mcp.tool()
async def leave_requests_mine(
    bearer_token: str = "",
    skip: int = 0,
    limit: int = 50,
) -> str:
    """List the caller's leave requests (GET /api/v1/leave/requests/mine).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Use this to resolve ``request_id`` before cancel when the user has not provided one.
    """
    params: dict[str, Any] = {"skip": skip, "limit": _limit(limit)}
    return await authed(bearer_token, "GET", f"{_LEAVE_PREFIX}/requests/mine", params=params)


@mcp.tool()
async def leave_requests_queue(
    bearer_token: str = "",
    skip: int = 0,
    limit: int = 50,
) -> str:
    """List approval queue for the current actor (GET /api/v1/leave/requests/queue).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Returns pending items the caller can act on plus requests they already approved.
    Requires leave approve / executive / hr.approve / hr.verify permissions.
    """
    params: dict[str, Any] = {"skip": skip, "limit": _limit(limit)}
    return await authed(bearer_token, "GET", f"{_LEAVE_PREFIX}/requests/queue", params=params)


@mcp.tool()
async def leave_requests_get(
    request_id: str,
    bearer_token: str = "",
) -> str:
    """Get one leave request (GET /api/v1/leave/requests/{request_id}).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Includes approval log and ``can_act`` for the caller.
    """
    if not request_id.strip():
        return "Error: request_id is required for leave_requests_get."
    return await authed(
        bearer_token,
        "GET",
        f"{_LEAVE_PREFIX}/requests/{request_id.strip()}",
    )


@mcp.tool()
async def leave_requests_create(
    leave_type: str,
    start_date: str,
    end_date: str,
    bearer_token: str = "",
    leave_context: str = "office",
    project_id: str = "",
    day_part: str = "full_day",
    reason: str = "",
    media_id: str = "",
    qualifying_event_date: str = "",
    expected_delivery_date: str = "",
    actual_birth_date: str = "",
) -> str:
    """Create and submit a leave request (POST /api/v1/leave/requests with submit=true).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Defaults to ``leave_context=office`` (no project_id). For project leave, set
    ``leave_context=project`` and supply ``project_id``. Enters approval in the same call.
    ``leave_type``: API enum strings e.g. ``Annual Leave``, ``Sick Leave``.
    ``start_date`` / ``end_date``: ISO ``YYYY-MM-DD``. ``day_part``: ``full_day``, ``morning_half``, or ``afternoon_half``.
    If the response includes ``balance_warning``, include it in the user reply.
    Acts as JWT caller only (no worker_id).
    """
    if not leave_type.strip():
        return "Error: leave_type is required for leave_requests_create."
    if not start_date.strip() or not end_date.strip():
        return "Error: start_date and end_date are required for leave_requests_create."
    ctx = (leave_context.strip() or "office").lower()
    if ctx not in {"office", "project"}:
        return "Error: leave_context must be 'office' or 'project'."
    if ctx == "project" and not project_id.strip():
        return "Error: project_id is required when leave_context is 'project'."
    if ctx == "office" and project_id.strip():
        return "Error: office leave must not include project_id."

    body: dict[str, Any] = {
        "leave_type": leave_type.strip(),
        "start_date": start_date.strip(),
        "end_date": end_date.strip(),
        "leave_context": ctx,
        "day_part": (day_part.strip() or "full_day"),
        "submit": True,
    }
    if ctx == "project":
        body["project_id"] = project_id.strip()
    if reason.strip():
        body["reason"] = reason.strip()
    if media_id.strip():
        body["media_id"] = media_id.strip()
    if qualifying_event_date.strip():
        body["qualifying_event_date"] = qualifying_event_date.strip()
    if expected_delivery_date.strip():
        body["expected_delivery_date"] = expected_delivery_date.strip()
    if actual_birth_date.strip():
        body["actual_birth_date"] = actual_birth_date.strip()
    return await authed(bearer_token, "POST", f"{_LEAVE_PREFIX}/requests", json_body=body)


@mcp.tool()
async def leave_requests_submit(
    request_id: str,
    bearer_token: str = "",
) -> str:
    """Submit an existing DRAFT leave request (POST /api/v1/leave/requests/{id}/submit).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Prefer ``leave_requests_create`` (create+submit). Use this only for an existing draft.
    If the response includes ``balance_warning``, include it in the user reply.
    """
    if not request_id.strip():
        return "Error: request_id is required for leave_requests_submit."
    return await authed(
        bearer_token,
        "POST",
        f"{_LEAVE_PREFIX}/requests/{request_id.strip()}/submit",
    )


@mcp.tool()
async def leave_requests_approve(
    request_id: str,
    bearer_token: str = "",
) -> str:
    """Approve the current leave step (POST /api/v1/leave/requests/{id}/approve).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Prefer ``leave_requests_queue`` or ``leave_requests_get`` first and respect ``can_act``.
    WhatsApp quick-reply button taps are handled outside the LLM — do not re-approve the same tap.
    """
    if not request_id.strip():
        return "Error: request_id is required for leave_requests_approve."
    return await authed(
        bearer_token,
        "POST",
        f"{_LEAVE_PREFIX}/requests/{request_id.strip()}/approve",
    )


@mcp.tool()
async def leave_requests_reject(
    request_id: str,
    bearer_token: str = "",
    reason: str = "",
) -> str:
    """Reject the current leave step (POST /api/v1/leave/requests/{id}/reject).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Body field is ``reason`` (not rejection_reason). Prefer queue/get first and respect ``can_act``.
    """
    if not request_id.strip():
        return "Error: request_id is required for leave_requests_reject."
    body: dict[str, Any] = {"reason": reason.strip()}
    return await authed(
        bearer_token,
        "POST",
        f"{_LEAVE_PREFIX}/requests/{request_id.strip()}/reject",
        json_body=body,
    )


@mcp.tool()
async def leave_requests_cancel(
    request_id: str,
    bearer_token: str = "",
) -> str:
    """Cancel own draft or in-flight leave request (POST /api/v1/leave/requests/{id}/cancel).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    If the user did not provide ``request_id``, call ``leave_requests_mine`` first to resolve it.
    """
    if not request_id.strip():
        return "Error: request_id is required for leave_requests_cancel."
    return await authed(
        bearer_token,
        "POST",
        f"{_LEAVE_PREFIX}/requests/{request_id.strip()}/cancel",
    )


@mcp.tool()
async def leave_balances_me(
    bearer_token: str = "",
    year: int = 0,
) -> str:
    """List the caller's leave balances (GET /api/v1/leave/balances/me).

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    Optional ``year`` (omit or 0 for API default).
    """
    params: dict[str, Any] = {}
    if year > 0:
        params["year"] = year
    return await authed(
        bearer_token,
        "GET",
        f"{_LEAVE_PREFIX}/balances/me",
        params=params or None,
    )


@mcp.tool()
async def leave_balances_set(
    user_id: str,
    leave_type: str,
    year: int,
    entitled: float,
    bearer_token: str = "",
) -> str:
    """Set leave entitlement for a user (POST /api/v1/leave/balances). Requires ``leave.admin``.

    ``bearer_token``: Extract from the ``[Backend-Bearer: ...]`` line in the conversation context.
    """
    if not user_id.strip():
        return "Error: user_id is required for leave_balances_set."
    if not leave_type.strip():
        return "Error: leave_type is required for leave_balances_set."
    if year <= 0:
        return "Error: year is required for leave_balances_set."
    body: dict[str, Any] = {
        "user_id": user_id.strip(),
        "leave_type": leave_type.strip(),
        "year": year,
        "entitled": entitled,
    }
    return await authed(bearer_token, "POST", f"{_LEAVE_PREFIX}/balances", json_body=body)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
