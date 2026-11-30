"""Regression: UniAPI + Gemini rejects OpenAI ``tool`` roles as Gemini ``function``."""

from __future__ import annotations

from viola.providers.openai_compat_provider import OpenAICompatProvider
from viola.providers.registry import find_by_name


def _uniapi_provider() -> OpenAICompatProvider:
    return OpenAICompatProvider(
        api_key="test-key",
        api_base="https://openrouter.ai/api/v1",
        default_model="gemini-3.1-flash-lite",
        spec=find_by_name("uniapi"),
    )


def test_rewrite_gemini_tool_roles_converts_tool_to_user() -> None:
    messages = [
        {"role": "user", "content": "show all projects"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_abc123",
                "type": "function",
                "function": {"name": "list_projects", "arguments": "{}"},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "call_abc123",
            "name": "list_projects",
            "content": '[{"id": 1, "name": "Alpha"}]',
        },
    ]
    rewritten = OpenAICompatProvider._rewrite_gemini_tool_roles(messages)
    assert [m["role"] for m in rewritten] == ["user", "assistant", "user"]
    assert rewritten[2]["content"].startswith("[Tool result: list_projects]")
    assert "Alpha" in rewritten[2]["content"]
    assert "tool_call_id" not in rewritten[2]


def test_uniapi_gemini_build_kwargs_drops_tool_roles() -> None:
    provider = _uniapi_provider()
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "show all projects"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "callABCDEF1",
                "type": "function",
                "function": {"name": "list_projects", "arguments": "{}"},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "callABCDEF1",
            "name": "list_projects",
            "content": "[]",
        },
        {"role": "user", "content": "thanks"},
    ]
    kwargs = provider._build_kwargs(
        messages=messages,
        tools=[{"type": "function", "function": {"name": "list_projects", "parameters": {}}}],
        model="gemini-3.1-flash-lite",
        max_tokens=1024,
        temperature=0.2,
        reasoning_effort=None,
        tool_choice="auto",
    )
    roles = [m["role"] for m in kwargs["messages"]]
    assert "tool" not in roles
    assert roles[-1] == "user"
    assert all(role in ("system", "user", "assistant") for role in roles)


def test_non_gemini_uniapi_keeps_tool_roles() -> None:
    provider = _uniapi_provider()
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "callABCDEF1",
                "type": "function",
                "function": {"name": "list_projects", "arguments": "{}"},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "callABCDEF1",
            "name": "list_projects",
            "content": "[]",
        },
    ]
    kwargs = provider._build_kwargs(
        messages=messages,
        tools=None,
        model="gpt-4o-mini",
        max_tokens=1024,
        temperature=0.2,
        reasoning_effort=None,
        tool_choice=None,
    )
    assert any(m.get("role") == "tool" for m in kwargs["messages"])


def test_official_gemini_provider_keeps_tool_roles() -> None:
    provider = OpenAICompatProvider(
        api_key="test-key",
        api_base="https://generativelanguage.googleapis.com/v1beta/openai/",
        default_model="gemini-3.1-flash-lite",
        spec=find_by_name("gemini"),
    )
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "callABCDEF1",
                "type": "function",
                "function": {"name": "list_projects", "arguments": "{}"},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "callABCDEF1",
            "name": "list_projects",
            "content": "[]",
        },
    ]
    kwargs = provider._build_kwargs(
        messages=messages,
        tools=None,
        model="gemini-3.1-flash-lite",
        max_tokens=1024,
        temperature=0.2,
        reasoning_effort=None,
        tool_choice=None,
    )
    assert any(m.get("role") == "tool" for m in kwargs["messages"])
