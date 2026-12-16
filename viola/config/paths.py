"""Runtime path helpers derived from the active config context."""

from __future__ import annotations

import os
from pathlib import Path

from viola.utils.helpers import ensure_dir


def default_data_dir() -> Path:
    """``$VIOLA_DATA_DIR`` (``/data`` in Docker), else ``~/.viola``.

    Holds ``config.json`` and, by default, the workspace, media, cron, logs and SQLite.
    """
    raw = os.environ.get("VIOLA_DATA_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".viola"


def default_workspace_path() -> Path:
    """Default agent workspace: ``<data dir>/workspace``."""
    return default_data_dir() / "workspace"


def get_config_path() -> Path:
    """Get the configuration file path (lazy import to break circular dependency).

    Delegates to ``viola.config.loader.get_config_path`` at call time so
    that importing this module never triggers a circular import during startup.
    """
    from viola.config.loader import get_config_path as _loader_get_config_path
    return _loader_get_config_path()


def get_data_dir() -> Path:
    """Return the instance-level runtime data directory."""
    return ensure_dir(get_config_path().parent)


def get_runtime_subdir(name: str) -> Path:
    """Return a named runtime subdirectory under the instance data dir."""
    return ensure_dir(get_data_dir() / name)


def get_media_dir(channel: str | None = None) -> Path:
    """Return the media directory, optionally namespaced per channel."""
    base = get_runtime_subdir("media")
    return ensure_dir(base / channel) if channel else base


def get_shared_skills_dir() -> Path:
    """Return the folder of skills shared by every workspace: ``<data dir>/skills``.

    Never created here: it is optional and may be a read-only mount.
    """
    return get_config_path().parent / "skills"


def get_cron_dir() -> Path:
    """Return the cron storage directory."""
    return get_runtime_subdir("cron")


def get_logs_dir() -> Path:
    """Return the logs directory."""
    return get_runtime_subdir("logs")


def get_workspace_path(workspace: str | None = None) -> Path:
    """Resolve and ensure the agent workspace path."""
    path = Path(workspace).expanduser() if workspace else default_workspace_path()
    return ensure_dir(path)


def is_default_workspace(workspace: str | Path | None) -> bool:
    """Return whether a workspace resolves to viola's default workspace path."""
    current = Path(workspace).expanduser() if workspace is not None else default_workspace_path()
    default = default_workspace_path()
    return current.resolve(strict=False) == default.resolve(strict=False)


def get_cli_history_path() -> Path:
    """Return the shared CLI history file path."""
    return Path.home() / ".viola" / "history" / "cli_history"


def get_legacy_sessions_dir() -> Path:
    """Return the legacy global session directory used for migration fallback."""
    return Path.home() / ".viola" / "sessions"
