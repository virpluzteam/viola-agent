"""Phase 5: channel profiles and the per-turn tool policy."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from viola.agent.loop import AgentLoop
from viola.agent.profiles import (
    HIGH_RISK_TOOLS,
    ToolPolicy,
    active_tool_policy,
    build_policies,
    high_risk_warnings,
    profile_for_session_key,
)
from viola.agent.tools.base import Tool
from viola.agent.tools.registry import ToolRegistry
from viola.config.schema import MCPServerConfig, ProfilesConfig


class _Tool(Tool):
    def __init__(self, name: str) -> None:
        self._name = name
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> str:
        self.calls += 1
        return f"ran {self._name}"


ALL_TOOLS = [
    "web_search",
    "web_fetch",
    "glob",
    "grep",
    "message",
    *sorted(HIGH_RISK_TOOLS),
    "mcp_crm_lookup",
    "mcp_crm_update",
    "mcp_fs_read_file",
]
MCP = {
    "crm": MCPServerConfig(url="https://crm.example.com/mcp"),
    "fs": MCPServerConfig(command="npx", args=["fs-server"]),
}


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for name in ALL_TOOLS:
        registry.register(_Tool(name))
    return registry


def _policy(*tools: str, profile: str = "whatsapp") -> ToolPolicy:
    profiles = ProfilesConfig.model_validate({profile: {"tools": list(tools)}})
    return build_policies(profiles, MCP)[profile]


def _visible(registry: ToolRegistry, policy: ToolPolicy | None) -> list[str]:
    token = active_tool_policy.set(policy)
    try:
        return [ToolRegistry._schema_name(d) for d in registry.get_definitions()]
    finally:
        active_tool_policy.reset(token)


# --- session key → profile ---------------------------------------------------


@pytest.mark.parametrize(
    ("key", "profile"),
    [
        ("wa:+85212345678", "whatsapp"),
        ("api:85212345678", "whatsapp"),
        ("portal:alice:s1", "portal"),
        ("cli:direct", None),
        ("heartbeat", None),
        ("cron:job1", None),
        (None, None),
    ],
)
def test_profile_for_session_key(key: str | None, profile: str | None) -> None:
    assert profile_for_session_key(key) == profile


# --- default off -------------------------------------------------------------


def test_unconfigured_profiles_see_no_tools() -> None:
    registry = _registry()
    for policy in build_policies(ProfilesConfig(), MCP).values():
        assert _visible(registry, policy) == []


def test_no_profile_means_no_filtering() -> None:
    registry = _registry()
    assert sorted(_visible(registry, None)) == sorted(ALL_TOOLS)


def test_new_tool_is_not_in_any_profile() -> None:
    registry = _registry()
    registry.register(_Tool("brand_new_tool"))
    policy = _policy("web_search")
    assert "brand_new_tool" not in _visible(registry, policy)


def test_listed_tools_are_visible() -> None:
    assert _visible(_registry(), _policy("web_search", "grep")) == ["grep", "web_search"]


# --- high-risk tools ---------------------------------------------------------


def test_star_does_not_enable_high_risk_or_stdio_mcp() -> None:
    visible = set(_visible(_registry(), _policy("*")))
    assert visible.isdisjoint(HIGH_RISK_TOOLS)
    assert "mcp_fs_read_file" not in visible
    assert {"web_search", "mcp_crm_lookup"} <= visible


def test_glob_does_not_enable_high_risk() -> None:
    assert "my" not in _visible(_registry(), _policy("m*"))
    assert "exec" not in _visible(_registry(), _policy("e*", "ex?c"))


@pytest.mark.parametrize("name", sorted(HIGH_RISK_TOOLS))
def test_high_risk_tool_needs_its_exact_name(name: str) -> None:
    assert name in _visible(_registry(), _policy(name))


def test_mcp_entries() -> None:
    assert _visible(_registry(), _policy("mcp:crm:*")) == ["mcp_crm_lookup", "mcp_crm_update"]
    assert _visible(_registry(), _policy("mcp:crm:lookup")) == ["mcp_crm_lookup"]
    assert _visible(_registry(), _policy("mcp:crm")) == ["mcp_crm_lookup", "mcp_crm_update"]


def test_stdio_mcp_needs_an_entry_naming_its_server() -> None:
    assert "mcp_fs_read_file" not in _visible(_registry(), _policy("mcp_fs_*"))
    assert "mcp_fs_read_file" not in _visible(_registry(), _policy("mcp:crm:*"))
    assert _visible(_registry(), _policy("mcp:fs:*")) == ["mcp_fs_read_file"]
    assert _visible(_registry(), _policy("mcp_fs_read_file")) == ["mcp_fs_read_file"]


def test_high_risk_warnings() -> None:
    profiles = ProfilesConfig.model_validate({
        "whatsapp": {"tools": ["web_search", "exec", "mcp:fs:*"]},
        "portal": {"tools": ["*", "mcp:crm:*"]},
    })
    warnings = high_risk_warnings(build_policies(profiles, MCP))
    assert warnings == ["profile 'whatsapp' enables high-risk tools: exec, mcp:fs:*"]


# --- execution is checked again ---------------------------------------------


async def test_calling_a_hidden_tool_is_refused() -> None:
    registry = _registry()
    token = active_tool_policy.set(_policy("web_search"))
    try:
        result = await registry.execute("exec", {})
        allowed = await registry.execute("web_search", {})
    finally:
        active_tool_policy.reset(token)
    assert "not found" in result
    assert "exec" not in result.split("Available:", 1)[1]
    assert registry.get("exec").calls == 0
    assert allowed == "ran web_search"


def test_prepare_call_refuses_hidden_tool() -> None:
    registry = _registry()
    token = active_tool_policy.set(_policy())
    try:
        tool, _params, error = registry.prepare_call("web_search", {})
    finally:
        active_tool_policy.reset(token)
    assert tool is None
    assert error is not None and "not found" in error


# --- config ------------------------------------------------------------------


def test_profiles_config_loads_from_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from viola.config.loader import load_config

    monkeypatch.setenv("LLM_MODEL_DEFAULT", "test/model")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "agents": {"defaults": {"model": "test/model"}},
        "profiles": {"whatsapp": {"tools": ["web_search"]}},
    }), encoding="utf-8")
    config = load_config(path)
    assert config.profiles.whatsapp.tools == ["web_search"]
    assert config.profiles.portal.tools == []


def test_unknown_profile_name_is_rejected() -> None:
    with pytest.raises(ValueError):
        ProfilesConfig.model_validate({"whatsap": {"tools": ["web_search"]}})


# --- the agent loop sets the policy for each turn ----------------------------


@pytest.mark.parametrize(
    ("session_key", "expected"),
    [("wa:+85212345678", "whatsapp"), ("portal:alice:s1", "portal"), ("cli:direct", None)],
)
async def test_loop_applies_the_profile_of_the_session(session_key: str, expected) -> None:
    seen: list[ToolPolicy | None] = []

    async def _inner(msg, **kwargs):
        seen.append(active_tool_policy.get())

    fake = SimpleNamespace(
        tool_policies=build_policies(ProfilesConfig()),
        backend_auth=SimpleNamespace(enabled=False),
        _process_message_in_profile=_inner,
    )
    msg = SimpleNamespace(session_key="ignored")
    await AgentLoop._process_message(fake, msg, session_key=session_key)

    assert (seen[0].profile if seen[0] else None) == expected
    assert active_tool_policy.get() is None  # reset after the turn
