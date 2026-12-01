"""Tests for leave-aware WhatsApp mutation guard helpers."""

from __future__ import annotations

from main import (
    _MUTATION_TOOL_RE,
    _has_confirmed_backend_mutation,
    _looks_like_mutation_request,
)


def test_mutation_tool_re_matches_leave_write_suffixes():
    assert _MUTATION_TOOL_RE.match("mcp_backend-hr-leave_leave_requests_create")
    assert _MUTATION_TOOL_RE.match("mcp_backend-hr-leave_leave_requests_submit")
    assert _MUTATION_TOOL_RE.match("mcp_backend-hr-leave_leave_requests_approve")
    assert _MUTATION_TOOL_RE.match("mcp_backend-hr-leave_leave_requests_reject")
    assert _MUTATION_TOOL_RE.match("mcp_backend-hr-leave_leave_requests_cancel")
    assert _MUTATION_TOOL_RE.match("mcp_backend-hr-leave_leave_balances_set") is None
    assert _MUTATION_TOOL_RE.match("mcp_backend-hr-leave_leave_requests_mine") is None


def test_has_confirmed_backend_mutation_for_submit():
    assert _has_confirmed_backend_mutation(
        [{"name": "mcp_backend-hr-leave_leave_requests_submit", "status": "ok"}]
    )
    assert not _has_confirmed_backend_mutation(
        [{"name": "mcp_backend-hr-leave_leave_requests_submit", "status": "error"}]
    )
    assert not _has_confirmed_backend_mutation(
        [{"name": "mcp_backend-hr-leave_leave_requests_mine", "status": "ok"}]
    )


def test_looks_like_mutation_request_leave_keywords():
    assert _looks_like_mutation_request("I want to apply leave tomorrow")
    assert _looks_like_mutation_request("請幫我請假")
    assert _looks_like_mutation_request("cancel leave for Friday")
    assert _looks_like_mutation_request("取消請假")
    assert _looks_like_mutation_request("approve leave request")
    assert _looks_like_mutation_request("批准請假")
    assert not _looks_like_mutation_request("what is my leave balance?")
    assert not _looks_like_mutation_request("hello")
