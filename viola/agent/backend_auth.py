"""Act on a project's backend as the signed-in user, without trusting the model with it.

Opt-in: ``config.json`` → ``tools.backendAuth``. For the MCP servers listed there:

- **Token injection.** The user's backend token is put into each tool call by code. The
  model never sees the token or the token parameter, and a value it makes up is dropped.
- **Refresh.** A call the backend refuses with HTTP 401 is retried once with a new token.
- **Confirmation guard.** A ``confirm_code`` returned by a tool cannot be used in the turn
  that issued it, and a message asking to undo something cannot change data until the
  user answers.

Who the user is never comes from message text, which the user can write. It comes from
the ``X-Backend-Token`` / ``X-Backend-Mobile`` headers of a request made with the server
key, or from the phone number of a ``wa:`` session (verified by Twilio's signature).
"""

from __future__ import annotations

import asyncio
import copy
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable

import httpx
from loguru import logger

from viola.agent.profiles import _mcp_prefix

if TYPE_CHECKING:
    from viola.config.schema import BackendAuthConfig

_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-.~+/=]{8,8000}")
_MOBILE_RE = re.compile(r"\d{6,15}")
_WA_SESSION_RE = re.compile(r"wa:\+(\d{6,15})")

# Older webhooks put the token in the message. It must not reach the model or the history.
_BEARER_LINE_RE = re.compile(r"\[Backend-Bearer:[^\]]*\][ \t]*\n?", re.IGNORECASE)

# MCP servers are expected to report a refused request as "Error: HTTP 401 ...".
_UNAUTHORIZED_RE = re.compile(r"Error:? HTTP 401\b")
_CONFIRM_CODE_RE = re.compile(r'"confirm_code"\s*:\s*"([A-Za-z0-9_\-]+)"')

# A tool is a write when its name starts or ends with one of these words.
_WRITE_VERBS = frozenset({
    "create", "add", "update", "edit", "set", "cancel", "delete", "remove",
    "submit", "approve", "reject", "assign", "restore",
})

_UNDO_REQUEST_RE = re.compile(
    r"\bundo\b|\brevert\b|\broll\s*back\b|\bun-?cancel\b|\brestore\b"
    r"|復原|复原|還原|还原|撤銷|撤销|撤回|恢復|恢复|取消返|改返|返轉頭",
    re.IGNORECASE,
)
_AFFIRMATIVE_RE = re.compile(
    r"\s*(?:(?:yes|yep|y|ok|okay|sure|confirm(?:ed)?|go ahead|do it)\b"
    r"|好|係|系|是|確認|确认|可以|冇問題|没问题|無問題|得)",
    re.IGNORECASE,
)
_METADATA_LINE_RE = re.compile(r"\s*\[[^\]]*\]\s*")

_NOT_SIGNED_IN = (
    "Error: the user is not signed in to the backend, or their account was refused. "
    "Nothing was called. Tell them so; do not retry."
)
_NOT_CONFIRMED = (
    "Error: not confirmed yet. The user has not seen this confirmation. Show them what will "
    "happen, ask them to confirm, and end your reply; call again with confirm_code only after "
    "their next message confirms."
)
_UNDO_BLOCKED = (
    "Error: blocked until the user confirms. They asked to undo or revert, and that needs their "
    "confirmation first. Nothing was changed. Explain exactly what you would do (which records, "
    "what changes, what can't be undone), ask them to confirm, and end your reply."
)


def strip_bearer_lines(text: str) -> str:
    """Remove ``[Backend-Bearer: ...]`` from *text*."""
    return _BEARER_LINE_RE.sub("", text)


def is_undo_request(content: str) -> bool:
    """The user asks to undo or revert, and isn't confirming a plan already put to them."""
    lines = [ln for ln in (content or "").splitlines() if not _METADATA_LINE_RE.fullmatch(ln)]
    text = "\n".join(lines).strip()
    return bool(_UNDO_REQUEST_RE.search(text)) and not _AFFIRMATIVE_RE.match(text)


@dataclass
class BackendCredentials:
    """The signed-in user of one API request, as vouched for by the server-key caller."""

    session_key: str
    token: str | None = field(default=None, repr=False)
    mobile_digits: str | None = None
    # Codes shown to the model during this request. Shared by the turns of the request
    # (an empty reply is retried), because the user has not answered in between.
    issued_codes: set[str] = field(default_factory=set)

    @classmethod
    def from_headers(
        cls, session_key: str, token: str | None, mobile: str | None
    ) -> BackendCredentials:
        """Raises ``ValueError`` (safe to show) when a header is malformed."""
        token = (token or "").strip() or None
        mobile = (mobile or "").strip().lstrip("+") or None
        if token and not _TOKEN_RE.fullmatch(token):
            raise ValueError("X-Backend-Token is not a valid token")
        if mobile and not _MOBILE_RE.fullmatch(mobile):
            raise ValueError("X-Backend-Mobile must be 6 to 15 digits")
        return cls(session_key=session_key, token=token, mobile_digits=mobile)


# Set by the API for the request being handled; used only for its own session.
request_credentials: ContextVar[BackendCredentials | None] = ContextVar(
    "backend_request_credentials", default=None
)
# The turn being processed (set by AgentLoop, like ``active_tool_policy``).
active_backend_turn: ContextVar[BackendTurn | None] = ContextVar(
    "active_backend_turn", default=None
)


class BackendAuth:
    """The ``tools.backendAuth`` settings applied to the configured MCP servers."""

    def __init__(self, config: BackendAuthConfig, mcp_servers: Iterable[str]) -> None:
        self.config = config
        self._protected = frozenset(config.servers)
        # Longest prefix first, so "mcp_a_b_" beats "mcp_a_" for server "a_b".
        names = set(mcp_servers) | self._protected
        self._prefixes = sorted(
            ((_mcp_prefix(name), name) for name in names), key=lambda p: len(p[0]), reverse=True
        )

    @property
    def enabled(self) -> bool:
        return bool(self._protected)

    def protected_tool(self, name: str) -> str | None:
        """The tool's own name when *name* belongs to a protected server, else ``None``."""
        for prefix, server in self._prefixes:
            if name.startswith(prefix):
                return name[len(prefix):] if server in self._protected else None
        return None

    def is_write(self, tool: str) -> bool:
        words = re.split(r"[_\-]+", tool.lower())
        return (
            words[0] in _WRITE_VERBS
            or words[-1] in _WRITE_VERBS
            or any(fnmatchcase(tool, pattern) for pattern in self.config.write_tools)
        )

    def start_turn(self, session_key: str, content: str) -> BackendTurn:
        """The user and the confirmation state for one user message."""
        credentials = request_credentials.get()
        if credentials is None or credentials.session_key != session_key:
            match = _WA_SESSION_RE.fullmatch(session_key)
            credentials = BackendCredentials(
                session_key=session_key, mobile_digits=match.group(1) if match else None
            )
        return BackendTurn(self, credentials, undo_request=is_undo_request(content))

    async def mint_token(self, mobile_digits: str) -> str | None:
        """A new backend token for *mobile_digits* from ``tokenUrl``; never cached.

        A role, password or active change on an account can make every earlier token
        invalid, so a cached one could be refused again.
        """
        headers = {"Accept": "application/json"}
        if self.config.secret:
            headers[self.config.secret_header] = self.config.secret
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    self.config.token_url, json={"mobile_digits": mobile_digits}, headers=headers
                )
            if resp.status_code != 200:
                logger.warning(
                    "Backend token refused for mobile …{}: HTTP {}",
                    mobile_digits[-4:], resp.status_code,
                )
                return None
            token = resp.json().get("access_token")
        except Exception as exc:
            logger.warning(
                "Backend token request failed for mobile …{}: {}",
                mobile_digits[-4:], type(exc).__name__,
            )
            return None
        return token if isinstance(token, str) and _TOKEN_RE.fullmatch(token) else None


class BackendTurn:
    """Runs the protected tool calls of one turn."""

    def __init__(
        self, auth: BackendAuth, credentials: BackendCredentials, *, undo_request: bool
    ) -> None:
        self._auth = auth
        self._credentials = credentials
        self._undo_request = undo_request
        self._refresh_lock = asyncio.Lock()

    def _blocked(self, tool: str, params: dict[str, Any]) -> str | None:
        if not self._auth.config.confirm_writes:
            return None
        code = str(params.get("confirm_code") or "").strip().upper()
        if code and code in self._credentials.issued_codes:
            return _NOT_CONFIRMED
        if self._undo_request and self._auth.is_write(tool):
            return _UNDO_BLOCKED
        return None

    async def _refresh(self, refused: str | None) -> str | None:
        """Replace the *refused* token. Calls refused together share one refresh."""
        async with self._refresh_lock:
            current = self._credentials.token
            if current != refused:
                return current
            mobile = self._credentials.mobile_digits
            if not mobile or not self._auth.config.token_url:
                return None
            fresh = await self._auth.mint_token(mobile)
            if not fresh or fresh == refused:
                return None
            self._credentials.token = fresh
            return fresh

    async def run(
        self,
        tool: str,
        params: dict[str, Any],
        call: Callable[[dict[str, Any]], Awaitable[Any]],
        *,
        needs_token: bool,
    ) -> Any:
        blocked = self._blocked(tool, params)
        if blocked:
            logger.info("Backend call held for user confirmation: {}", tool)
            return blocked
        if needs_token:
            result = await self._call_with_token(params, call)
        else:
            result = await call(params)
        if isinstance(result, str) and '"confirmation_required"' in result:
            self._credentials.issued_codes.update(
                code.upper() for code in _CONFIRM_CODE_RE.findall(result)
            )
        return result

    async def _call_with_token(
        self, params: dict[str, Any], call: Callable[[dict[str, Any]], Awaitable[Any]]
    ) -> Any:
        name = self._auth.config.token_param
        token = self._credentials.token or await self._refresh(None)
        if not token:
            return _NOT_SIGNED_IN
        result = await call({**params, name: token})
        if isinstance(result, str) and _UNAUTHORIZED_RE.match(result):
            fresh = await self._refresh(token)
            if fresh:
                token = fresh
                result = await call({**params, name: token})
        # A backend or MCP error may echo the request.
        return result.replace(token, "[redacted]") if isinstance(result, str) else result


class _GuardedTool:
    """A protected tool whose calls go through :meth:`BackendTurn.run`."""

    def __init__(self, inner: Any, turn: BackendTurn, tool: str, *, needs_token: bool) -> None:
        self._inner = inner
        self._turn = turn
        self._tool = tool
        self._needs_token = needs_token

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def execute(self, **params: Any) -> Any:
        return await self._turn.run(
            self._tool,
            params,
            lambda p: self._inner.execute(**p),
            needs_token=self._needs_token,
        )


class BackendAuthRegistry:
    """The tool registry as seen by one turn."""

    def __init__(self, inner: Any, auth: BackendAuth, turn: BackendTurn) -> None:
        self._inner = inner
        self._auth = auth
        self._turn = turn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_definitions(self, excluded_names: frozenset[str] | None = None) -> list[dict[str, Any]]:
        """Tool definitions without the token parameter."""
        return [self._without_token_param(s) for s in self._inner.get_definitions(excluded_names)]

    def _without_token_param(self, schema: dict[str, Any]) -> dict[str, Any]:
        param = self._auth.config.token_param
        function = schema.get("function")
        target = function if isinstance(function, dict) else schema
        parameters = target.get("parameters")
        if (
            self._auth.protected_tool(str(target.get("name") or "")) is None
            or not isinstance(parameters, dict)
            or param not in (parameters.get("properties") or {})
        ):
            return schema
        schema = copy.deepcopy(schema)  # the registry caches and shares the original
        function = schema.get("function")
        parameters = (function if isinstance(function, dict) else schema)["parameters"]
        del parameters["properties"][param]
        if param in (parameters.get("required") or []):
            parameters["required"] = [r for r in parameters["required"] if r != param]
        return schema

    def prepare_call(self, name: str, params: Any) -> tuple[Any, Any, str | None]:
        tool_name = self._auth.protected_tool(name)
        inner_tool = self._inner.get(name) if tool_name is not None else None
        if tool_name is None or inner_tool is None or not isinstance(params, dict):
            return self._inner.prepare_call(name, params)
        param = self._auth.config.token_param
        # What the model sends as a token is never used.
        params = {k: v for k, v in params.items() if k != param}
        needs_token = param in ((inner_tool.parameters or {}).get("properties") or {})
        if needs_token:
            params[param] = "set-when-called"  # only so a required parameter validates
        tool, prepared, error = self._inner.prepare_call(name, params)
        if needs_token and isinstance(prepared, dict):
            prepared = {k: v for k, v in prepared.items() if k != param}
        if tool is None or error is not None:
            return tool, prepared, error
        return _GuardedTool(tool, self._turn, tool_name, needs_token=needs_token), prepared, None

    async def execute(self, name: str, params: dict[str, Any]) -> Any:
        """Used by the runner when ``prepare_call`` raised; the same guards apply."""
        if self._auth.protected_tool(name) is None:
            return await self._inner.execute(name, params)
        tool, prepared, error = self.prepare_call(name, params)
        if error:
            return error
        return await tool.execute(**prepared)
