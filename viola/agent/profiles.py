"""Channel profiles and the per-turn tool policy (phase 5).

Every turn that belongs to a channel user runs under a profile, derived from its
session key:

- ``wa:<E.164>`` (and the legacy ``api:<digits>`` WhatsApp key) → ``whatsapp``
- ``portal:<user>:<session_id>`` → ``portal``

The profile's :class:`ToolPolicy` is put in :data:`active_tool_policy` for the turn
(like ``billing_context``); :class:`~viola.agent.tools.registry.ToolRegistry` reads it
both when it lists tools for the LLM and again when a tool is called, so a tool name the
LLM makes up is refused too.

Default off: a profile allows only the tools listed in ``config.json`` → ``profiles``.
High-risk tools are never matched by a glob, only by their exact name, and tools of a
stdio MCP server (it runs local commands, like ``exec``) only by an entry that names
that server. Turns with no profile (CLI, gateway, Dream, heartbeat) are not filtered.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from viola.config.schema import MCPServerConfig, ProfilesConfig

PROFILE_NAMES: tuple[str, ...] = ("whatsapp", "portal")

# Tools that run commands on the host or change the agent itself.
HIGH_RISK_TOOLS: frozenset[str] = frozenset({
    "exec",
    "write_stdin",
    "list_exec_sessions",
    "my",
    "cron",
    "spawn",
    "notebook_edit",
})

_MCP_ENTRY_PREFIX = "mcp:"


def profile_for_session_key(session_key: str | None) -> str | None:
    """The channel profile a session belongs to, or ``None`` for internal sessions."""
    key = session_key or ""
    if key.startswith("wa:"):
        return "whatsapp"
    if key.startswith("portal:"):
        return "portal"
    if key.startswith("api:"):
        # Legacy WhatsApp key (``api:<digits>``), still used by older cron jobs.
        return "whatsapp"
    return None


def stdio_mcp_servers(mcp_servers: dict[str, MCPServerConfig] | None) -> frozenset[str]:
    """Names of MCP servers started as a local command (stdio transport)."""
    names: set[str] = set()
    for name, cfg in (mcp_servers or {}).items():
        transport = getattr(cfg, "type", None) or ("stdio" if getattr(cfg, "command", "") else None)
        if transport == "stdio":
            names.add(name)
    return frozenset(names)


def _mcp_prefix(server: str) -> str:
    from viola.agent.tools.mcp import _sanitize_name

    return _sanitize_name(f"mcp_{server}_")


def _split_mcp_entry(entry: str) -> tuple[str, str] | None:
    """``mcp:<server>:<tool glob>`` → ``(server, tool glob)``."""
    if not entry.startswith(_MCP_ENTRY_PREFIX):
        return None
    server, sep, tool = entry[len(_MCP_ENTRY_PREFIX):].partition(":")
    if not server:
        return None
    return server, (tool if sep and tool else "*")


@dataclass(frozen=True)
class ToolPolicy:
    """Which tools one profile may see and call."""

    profile: str
    entries: tuple[str, ...]
    stdio_servers: frozenset[str] = frozenset()

    def _stdio_server_of(self, name: str) -> str | None:
        # Longest prefix wins, so "mcp_a_b_" beats "mcp_a_" for server "a_b".
        best: str | None = None
        for server in self.stdio_servers:
            prefix = _mcp_prefix(server)
            if name.startswith(prefix) and (best is None or len(prefix) > len(_mcp_prefix(best))):
                best = server
        return best

    def allows(self, name: str) -> bool:
        if name in HIGH_RISK_TOOLS:
            return name in self.entries
        stdio_server = self._stdio_server_of(name)
        for entry in self.entries:
            if entry == name:
                return True
            mcp = _split_mcp_entry(entry)
            if mcp is not None:
                server, tool_glob = mcp
                if stdio_server is not None and server != stdio_server:
                    continue
                prefix = _mcp_prefix(server)
                if name.startswith(prefix) and fnmatchcase(name[len(prefix):], tool_glob):
                    return True
                continue
            if stdio_server is None and fnmatchcase(name, entry):
                return True
        return False

    def high_risk_entries(self) -> list[str]:
        """Entries that turn on a high-risk tool or a stdio MCP server (for warnings)."""
        risky: list[str] = []
        for entry in self.entries:
            mcp = _split_mcp_entry(entry)
            if entry in HIGH_RISK_TOOLS or (mcp is not None and mcp[0] in self.stdio_servers):
                risky.append(entry)
            elif mcp is None and any(entry.startswith(_mcp_prefix(s)) for s in self.stdio_servers):
                risky.append(entry)
        return risky


def build_policies(
    profiles: ProfilesConfig | None,
    mcp_servers: dict[str, MCPServerConfig] | None = None,
) -> dict[str, ToolPolicy]:
    """One :class:`ToolPolicy` per profile name, from ``config.json`` → ``profiles``."""
    stdio = stdio_mcp_servers(mcp_servers)
    policies: dict[str, ToolPolicy] = {}
    for name in PROFILE_NAMES:
        section = getattr(profiles, name, None) if profiles is not None else None
        entries = tuple(
            str(entry).strip() for entry in (getattr(section, "tools", None) or []) if str(entry).strip()
        )
        policies[name] = ToolPolicy(profile=name, entries=entries, stdio_servers=stdio)
    return policies


def high_risk_warnings(policies: dict[str, ToolPolicy]) -> list[str]:
    """Human-readable warnings for every profile that enables a high-risk tool."""
    lines: list[str] = []
    for name, policy in policies.items():
        risky = policy.high_risk_entries()
        if risky:
            lines.append(f"profile '{name}' enables high-risk tools: {', '.join(risky)}")
    return lines


active_tool_policy: ContextVar[ToolPolicy | None] = ContextVar("active_tool_policy", default=None)
