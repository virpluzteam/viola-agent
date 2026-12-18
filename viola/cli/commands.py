"""CLI commands for viola."""

import asyncio
import os
import select
import signal
import sys
from collections.abc import Callable
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any

# Force UTF-8 encoding for Windows console
if sys.platform == "win32":
    if sys.stdout.encoding != "utf-8":
        os.environ["PYTHONIOENCODING"] = "utf-8"
        # Re-open stdout/stderr with UTF-8 encoding
        with suppress(Exception):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import typer
from loguru import logger

# Remove default handler and re-add with unified viola format
logger.remove()
_log_handler_id = logger.add(
    sys.stderr,
    format=(
        "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
        "<level>{level: <5}</level> | "
        "<cyan>{extra[channel]}</cyan> | "
        "<level>{message}</level>"
    ),
    level="INFO",
    colorize=None,
    filter=lambda record: record["extra"].setdefault("channel", "-") or True,
)



def _set_log_level(level: str) -> None:
    """Swap the stderr handler for one at *level* (same format)."""
    global _log_handler_id
    logger.remove(_log_handler_id)
    _log_handler_id = logger.add(
        sys.stderr,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level: <5}</level> | "
            "<cyan>{extra[channel]}</cyan> | "
            "<level>{message}</level>"
        ),
        level=level,
        colorize=None,
        filter=lambda record: record["extra"].setdefault("channel", "-") or True,
    )


from prompt_toolkit import PromptSession, print_formatted_text
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.formatted_text import ANSI, HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from viola import __logo__, __version__
from viola.agent.loop import AgentLoop
from viola.agent.tools.mcp import _sanitize_name
from viola.cli.stream import StreamRenderer, ThinkingSpinner
from viola.config.paths import get_workspace_path, is_default_workspace
from viola.config.schema import Config
from viola.utils.helpers import sync_workspace_templates
from viola.utils.restart import (
    consume_restart_notice_from_env,
    format_restart_completed_message,
    should_show_cli_restart_notice,
)


def _sanitize_surrogates(text: str) -> str:
    """Reconstruct surrogate pairs into real characters; replace lone surrogates.

    On Windows, console input may produce lone surrogate code points (e.g.
    ``\\ud83d\\udc08`` for U+1F408).  Round-tripping through UTF-16 reconstructs
    paired surrogates into their actual characters and replaces unpaired ones
    with U+FFFD.
    """
    return text.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="replace")


class SafeFileHistory(FileHistory):
    """FileHistory subclass that sanitizes surrogate characters on write.

    On Windows, special Unicode input (emoji, mixed-script) can produce
    surrogate characters that crash prompt_toolkit's file write.
    See issue #2846.
    """

    def store_string(self, string: str) -> None:
        super().store_string(_sanitize_surrogates(string))


app = typer.Typer(
    name="viola",
    context_settings={"help_option_names": ["-h", "--help"]},
    help=f"{__logo__} viola - Personal AI Assistant",
    no_args_is_help=True,
)

console = Console()
EXIT_COMMANDS = {"exit", "quit", "/exit", "/quit", ":q"}

# ---------------------------------------------------------------------------
# CLI input: prompt_toolkit for editing, paste, history, and display
# ---------------------------------------------------------------------------

_PROMPT_SESSION: PromptSession | None = None
_SAVED_TERM_ATTRS = None  # original termios settings, restored on exit


def _flush_pending_tty_input() -> None:
    """Drop unread keypresses typed while the model was generating output."""
    try:
        fd = sys.stdin.fileno()
        if not os.isatty(fd):
            return
    except Exception:
        return

    with suppress(Exception):
        import termios

        termios.tcflush(fd, termios.TCIFLUSH)
        return

    with suppress(Exception):
        while True:
            ready, _, _ = select.select([fd], [], [], 0)
            if not ready:
                break
            if not os.read(fd, 4096):
                break


def _restore_terminal() -> None:
    """Restore terminal to its original state (echo, line buffering, etc.)."""
    if _SAVED_TERM_ATTRS is None:
        return
    with suppress(Exception):
        import termios

        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _SAVED_TERM_ATTRS)


def _init_prompt_session() -> None:
    """Create the prompt_toolkit session with persistent file history."""
    global _PROMPT_SESSION, _SAVED_TERM_ATTRS

    # Save terminal state so we can restore it on exit
    with suppress(Exception):
        import termios

        _SAVED_TERM_ATTRS = termios.tcgetattr(sys.stdin.fileno())

    from viola.config.paths import get_cli_history_path

    history_file = get_cli_history_path()
    history_file.parent.mkdir(parents=True, exist_ok=True)

    _PROMPT_SESSION = PromptSession(
        history=SafeFileHistory(str(history_file)),
        enable_open_in_editor=False,
        multiline=False,  # Enter submits (single line mode)
    )


def _make_console() -> Console:
    return Console(file=sys.stdout)


def _render_interactive_ansi(render_fn) -> str:
    """Render Rich output to ANSI so prompt_toolkit can print it safely."""
    ansi_console = Console(
        force_terminal=sys.stdout.isatty(),
        color_system=console.color_system or "standard",
        width=console.width,
    )
    with ansi_console.capture() as capture:
        render_fn(ansi_console)
    return capture.get()


def _print_agent_response(
    response: str,
    render_markdown: bool,
    metadata: dict | None = None,
    show_header: bool = True,
) -> None:
    """Render assistant response with consistent terminal styling."""
    console = _make_console()
    content = response or ""
    body = _response_renderable(content, render_markdown, metadata)
    if show_header:
        console.print()
        console.print(f"[cyan]{__logo__} viola[/cyan]")
    console.print(body)
    console.print()


def _response_renderable(content: str, render_markdown: bool, metadata: dict | None = None):
    """Render plain-text command output without markdown collapsing newlines."""
    if not render_markdown:
        return Text(content)
    if (metadata or {}).get("render_as") == "text":
        return Text(content)
    return Markdown(content)


async def _print_interactive_line(text: str) -> None:
    """Print async interactive updates with prompt_toolkit-safe Rich styling."""
    def _write() -> None:
        ansi = _render_interactive_ansi(
            lambda c: c.print(f"  [dim]↳ {text}[/dim]")
        )
        print_formatted_text(ANSI(ansi), end="")

    await run_in_terminal(_write)


async def _print_interactive_response(
    response: str,
    render_markdown: bool,
    metadata: dict | None = None,
) -> None:
    """Print async interactive replies with prompt_toolkit-safe Rich styling."""
    def _write() -> None:
        content = response or ""
        ansi = _render_interactive_ansi(
            lambda c: (
                c.print(),
                c.print(f"[cyan]{__logo__} viola[/cyan]"),
                c.print(_response_renderable(content, render_markdown, metadata)),
                c.print(),
            )
        )
        print_formatted_text(ANSI(ansi), end="")

    await run_in_terminal(_write)


def _print_cli_progress_line(text: str, thinking: ThinkingSpinner | None, renderer: StreamRenderer | None = None) -> None:
    """Print a CLI progress line, pausing the spinner if needed."""
    if not text.strip():
        return
    target = renderer.console if renderer else console
    pause = renderer.pause_spinner() if renderer else (thinking.pause() if thinking else nullcontext())
    with pause:
        if renderer:
            renderer.ensure_header()
        target.print(f"  [dim]↳ {text}[/dim]")


def _print_cli_reasoning(text: str, thinking: ThinkingSpinner | None, renderer: StreamRenderer | None = None) -> None:
    """Print reasoning/thinking content in a distinct style."""
    if not text.strip():
        return
    target = renderer.console if renderer else console
    pause = renderer.pause_spinner() if renderer else (thinking.pause() if thinking else nullcontext())
    with pause:
        if renderer:
            renderer.ensure_header()
        target.print(f"[dim italic]✻ {text}[/dim italic]")


async def _print_interactive_progress_line(text: str, thinking: ThinkingSpinner | None, renderer: StreamRenderer | None = None) -> None:
    """Print an interactive progress line, pausing the spinner if needed."""
    if not text.strip():
        return
    if renderer:
        with renderer.pause_spinner():
            renderer.ensure_header()
            renderer.console.print(f"  [dim]↳ {text}[/dim]")
    else:
        with thinking.pause() if thinking else nullcontext():
            await _print_interactive_line(text)


async def _maybe_print_interactive_progress(
    msg: Any,
    thinking: ThinkingSpinner | None,
    channels_config: Any,
    renderer: StreamRenderer | None = None,
) -> bool:
    metadata = msg.metadata or {}
    if metadata.get("_retry_wait"):
        await _print_interactive_progress_line(msg.content, thinking, renderer)
        return True

    if not metadata.get("_progress"):
        return False

    is_tool_hint = metadata.get("_tool_hint", False)
    is_reasoning = metadata.get("_reasoning", False) or metadata.get("_reasoning_delta", False)
    if is_reasoning:
        if channels_config and not channels_config.show_reasoning:
            return True
        _print_cli_reasoning(msg.content, thinking, renderer)
        return True
    if channels_config and is_tool_hint and not channels_config.send_tool_hints:
        return True
    if channels_config and not is_tool_hint and not channels_config.send_progress:
        return True

    await _print_interactive_progress_line(msg.content, thinking, renderer)
    return True


def _is_exit_command(command: str) -> bool:
    """Return True when input should end interactive chat."""
    return command.lower() in EXIT_COMMANDS


async def _read_interactive_input_async() -> str:
    """Read user input using prompt_toolkit (handles paste, history, display).

    prompt_toolkit natively handles:
    - Multiline paste (bracketed paste mode)
    - History navigation (up/down arrows)
    - Clean display (no ghost characters or artifacts)
    """
    if _PROMPT_SESSION is None:
        raise RuntimeError("Call _init_prompt_session() first")
    try:
        with patch_stdout():
            return await _PROMPT_SESSION.prompt_async(
                HTML("<b fg='ansiblue'>You:</b> "),
            )
    except EOFError as exc:
        raise KeyboardInterrupt from exc


def version_callback(value: bool):
    if value:
        console.print(f"{__logo__} viola v{__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        None, "--version", "-v", callback=version_callback, is_eager=True
    ),
):
    """viola - self-hosted WhatsApp AI agent."""
    from viola.settings import load_env_file, scrub_comment_values

    load_env_file()
    blanked = scrub_comment_values()
    if blanked:
        logger.warning(
            "Treated as empty because the value is a comment: {}. In .env, put comments "
            "on their own line: Docker Compose and systemd read 'KEY=   # note' as the "
            "value '# note'.",
            ", ".join(blanked),
        )


# ============================================================================
# Onboard / Setup
# ============================================================================


@app.command()
def onboard(
    workspace: str | None = typer.Option(None, "--workspace", "-w", help="Workspace directory"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
    wizard: bool = typer.Option(False, "--wizard", help="Use interactive wizard"),
):
    """Initialize viola configuration and workspace."""
    from viola.config.loader import (
        default_config,
        get_config_path,
        load_config,
        save_config,
        set_config_path,
    )
    from viola.config.schema import Config

    if config:
        config_path = Path(config).expanduser().resolve()
        set_config_path(config_path)
        console.print(f"[dim]Using config: {config_path}[/dim]")
    else:
        config_path = get_config_path()

    def _apply_workspace_override(loaded: Config) -> Config:
        if workspace:
            loaded.agents.defaults.workspace = workspace
        return loaded

    # Create or update config
    if config_path.exists():
        if wizard:
            config = _apply_workspace_override(load_config(config_path))
        else:
            console.print(f"[yellow]Config already exists at {config_path}[/yellow]")
            console.print(
                "  [bold]y[/bold] = overwrite with defaults (existing values will be lost)"
            )
            console.print(
                "  [bold]N[/bold] = refresh config, keeping existing values and adding new fields"
            )
            if typer.confirm("Overwrite?"):
                config = _apply_workspace_override(default_config(config_path))
                save_config(config, config_path)
                console.print(f"[green]✓[/green] Config reset to defaults at {config_path}")
            else:
                config = _apply_workspace_override(load_config(config_path))
                save_config(config, config_path)
                console.print(
                    f"[green]✓[/green] Config refreshed at {config_path} (existing values preserved)"
                )
    else:
        config = _apply_workspace_override(default_config(config_path))
        # In wizard mode, don't save yet - the wizard will handle saving if should_save=True
        if not wizard:
            save_config(config, config_path)
            console.print(f"[green]✓[/green] Created config at {config_path}")

    # Run interactive wizard if enabled
    if wizard:
        from viola.cli.onboard import run_onboard

        try:
            result = run_onboard(initial_config=config)
            if not result.should_save:
                console.print("[yellow]Configuration discarded. No changes were saved.[/yellow]")
                return

            config = result.config
            save_config(config, config_path)
            console.print(f"[green]✓[/green] Config saved at {config_path}")
        except Exception as e:
            console.print(f"[red]✗[/red] Error during configuration: {e}")
            console.print("[yellow]Please run 'viola onboard' again to complete setup.[/yellow]")
            raise typer.Exit(1)
    _onboard_plugins(config_path)

    # Create workspace, preferring the configured workspace path.
    workspace_path = get_workspace_path(config.workspace_path)
    if not workspace_path.exists():
        workspace_path.mkdir(parents=True, exist_ok=True)
        console.print(f"[green]✓[/green] Created workspace at {workspace_path}")

    sync_workspace_templates(workspace_path)

    agent_cmd = 'viola agent -m "Hello!"'
    gateway_cmd = "viola gateway"
    if config:
        agent_cmd += f" --config {config_path}"
        gateway_cmd += f" --config {config_path}"

    console.print(f"\n{__logo__} viola is ready!")
    console.print("\nNext steps:")
    if wizard:
        console.print(f"  1. Chat: [cyan]{agent_cmd}[/cyan]")
        console.print(f"  2. Start gateway: [cyan]{gateway_cmd}[/cyan]")
    else:
        console.print(f"  1. Add your API key to [cyan]{config_path}[/cyan]")
        console.print("     Get one at: https://openrouter.ai/keys")
        console.print(f"  2. Chat: [cyan]{agent_cmd}[/cyan]")


def _merge_missing_defaults(existing: Any, defaults: Any) -> Any:
    """Recursively fill in missing values from defaults without overwriting user config."""
    if not isinstance(existing, dict) or not isinstance(defaults, dict):
        return existing

    merged = dict(existing)
    for key, value in defaults.items():
        if key not in merged:
            merged[key] = value
        else:
            merged[key] = _merge_missing_defaults(merged[key], value)
    return merged


def _onboard_plugins(config_path: Path) -> None:
    """Inject default config for all discovered channels (built-in + plugins)."""
    import json

    from viola.channels.registry import discover_all

    all_channels = discover_all()
    if not all_channels:
        return

    with open(config_path, encoding="utf-8") as f:
        data = json.load(f)

    channels = data.setdefault("channels", {})
    for name, cls in all_channels.items():
        if name not in channels:
            channels[name] = cls.default_config()
        else:
            channels[name] = _merge_missing_defaults(channels[name], cls.default_config())

    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _model_display(config: Config) -> tuple[str, str]:
    """Return (resolved_model_name, preset_tag) for display strings."""
    resolved = config.resolve_preset()
    name = config.agents.defaults.model_preset
    tag = f" (preset: {name})" if name else ""
    return resolved.model, tag


def _load_runtime_config(config: str | None = None, workspace: str | None = None) -> Config:
    """Load config and optionally override the active workspace."""
    from viola.config.loader import load_config, resolve_config_env_vars, set_config_path

    config_path = None
    if config:
        config_path = Path(config).expanduser().resolve()
        if not config_path.exists():
            console.print(f"[red]Error: Config file not found: {config_path}[/red]")
            raise typer.Exit(1)
        set_config_path(config_path)
        console.print(f"[dim]Using config: {config_path}[/dim]")

    try:
        loaded = resolve_config_env_vars(load_config(config_path))
    except ValueError as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(1)
    _warn_deprecated_config_keys(config_path)
    if workspace:
        loaded.agents.defaults.workspace = workspace
    return loaded


def _warn_deprecated_config_keys(config_path: Path | None) -> None:
    """Hint users to remove obsolete keys from their config file."""
    import json

    from viola.config.loader import get_config_path

    path = config_path or get_config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    if "memoryWindow" in raw.get("agents", {}).get("defaults", {}):
        console.print(
            "[dim]Hint: `memoryWindow` in your config is no longer used "
            "and can be safely removed.[/dim]"
        )


def _is_global_session_key(key: str) -> bool:
    return (
        key == "heartbeat"
        or key == "unified:default"
        or key.startswith("cron:")
        or key.startswith("system:")
    )


def _legacy_session_to_user_key(session_key: str) -> str | None:
    if _is_global_session_key(session_key):
        return None
    if ":" not in session_key:
        return None
    channel, chat_id = session_key.split(":", 1)
    if channel in {"cli", "system"}:
        return None
    if channel == "api":
        return session_key
    return f"{channel}:{chat_id}"


def _workspace_for_user_key(root: Path, user_key: str) -> Path:
    from viola.utils.helpers import safe_filename

    return root / safe_filename(user_key.replace(":", "_"))


def _copy_if_exists(src: Path, dst: Path, *, overwrite: bool) -> bool:
    if not src.exists():
        return False
    if dst.exists() and not overwrite:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return True


def _migrate_user_workspaces(
    config: Config,
    *,
    dry_run: bool,
    overwrite_baseline: bool,
) -> None:
    from viola.session.manager import SessionManager
    from viola.utils.helpers import ensure_dir, sync_workspace_templates

    source_workspace = config.workspace_path.expanduser().resolve()
    root = (
        Path(config.agents.defaults.per_user_workspace_root).expanduser()
        if config.agents.defaults.per_user_workspace_root
        else source_workspace / "users"
    ).resolve()

    source_sessions = SessionManager(source_workspace)
    all_sessions = source_sessions.list_sessions()
    keyed_sessions = []
    for item in all_sessions:
        legacy_key = item.get("key") or ""
        user_key = _legacy_session_to_user_key(legacy_key)
        updated_at = str(item.get("updated_at") or "")
        if legacy_key and user_key:
            keyed_sessions.append((legacy_key, user_key, updated_at))
    keyed_sessions.sort(key=lambda row: row[2])
    user_keys = sorted({uk for _, uk, _ in keyed_sessions})

    console.print(f"Source workspace: [cyan]{source_workspace}[/cyan]")
    console.print(f"Per-user workspace root: [cyan]{root}[/cyan]")
    console.print(f"Detected user workspaces: [green]{len(user_keys)}[/green]")
    console.print(f"Detected sessions to migrate: [green]{len(keyed_sessions)}[/green]")

    if dry_run:
        preview = ", ".join(f"`{k}`" for k in user_keys[:10])
        if preview:
            console.print(f"User key preview: {preview}")
        if len(user_keys) > 10:
            console.print(f"... and {len(user_keys) - 10} more")
        console.print("[yellow]Dry run only — no files were changed.[/yellow]")
        return

    ensure_dir(root)
    baseline_files = [
        "AGENTS.md",
        "SOUL.md",
        "TOOLS.md",
        "USER.md",
        "memory/MEMORY.md",
        "memory/history.jsonl",
    ]
    source_file_map = {
        rel: (source_workspace / rel)
        for rel in baseline_files
    }

    created_workspaces = 0
    copied_baseline_files = 0
    migrated_sessions = 0
    skipped_sessions = 0

    target_managers: dict[str, SessionManager] = {}

    for user_key in user_keys:
        ws = _workspace_for_user_key(root, user_key)
        if not ws.exists():
            created_workspaces += 1
        ensure_dir(ws)
        sync_workspace_templates(ws, silent=True)
        for rel, src in source_file_map.items():
            if _copy_if_exists(src, ws / rel, overwrite=overwrite_baseline):
                copied_baseline_files += 1
        target_managers[user_key] = SessionManager(ws)

    for legacy_key, user_key, _updated_at in keyed_sessions:
        payload = source_sessions.read_session_file(legacy_key)
        if not payload:
            skipped_sessions += 1
            continue
        target = target_managers[user_key]
        target_session = target.get_or_create(user_key)
        target_session.messages.extend(list(payload.get("messages") or []))
        target_session.metadata.update(dict(payload.get("metadata") or {}))
        target.save(target_session)
        migrated_sessions += 1

    config.agents.defaults.per_user_workspaces = True
    if not config.agents.defaults.per_user_workspace_root:
        config.agents.defaults.per_user_workspace_root = str(root)

    console.print(f"[green]✓[/green] Created workspaces: {created_workspaces}")
    console.print(f"[green]✓[/green] Baseline files copied: {copied_baseline_files}")
    console.print(f"[green]✓[/green] Sessions migrated: {migrated_sessions}")
    if skipped_sessions:
        console.print(f"[yellow]![/yellow] Sessions skipped: {skipped_sessions}")
    console.print(
        "[green]✓[/green] Migration finished. Enable/use `agents.defaults.perUserWorkspaces=true` "
        "and restart the gateway/API process."
    )


def _migrate_cron_store(config: "Config") -> None:
    """One-time migration: move legacy global cron store into the workspace."""
    from viola.config.paths import get_cron_dir

    legacy_path = get_cron_dir() / "jobs.json"
    new_path = config.workspace_path / "cron" / "jobs.json"
    if legacy_path.is_file() and not new_path.exists():
        new_path.parent.mkdir(parents=True, exist_ok=True)
        import shutil

        shutil.move(str(legacy_path), str(new_path))


@app.command("migrate-user-workspaces")
def migrate_user_workspaces(
    workspace: str | None = typer.Option(None, "--workspace", "-w", help="Workspace directory"),
    config_path: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
    dry_run: bool = typer.Option(True, "--dry-run/--apply", help="Preview only or apply changes"),
    overwrite_baseline: bool = typer.Option(
        False,
        "--overwrite-baseline/--keep-baseline",
        help="Overwrite baseline files (USER.md/MEMORY.md/etc.) in existing user workspaces",
    ),
):
    """Split shared workspace memory/sessions into per-user workspaces."""
    from viola.config.loader import save_config

    cfg = _load_runtime_config(config_path, workspace)
    _migrate_user_workspaces(
        cfg,
        dry_run=dry_run,
        overwrite_baseline=overwrite_baseline,
    )
    if not dry_run:
        save_config(cfg)
        console.print("[green]✓[/green] Config updated with per-user workspace settings.")


# ============================================================================
# OpenAI-Compatible API Server
# ============================================================================


def _serve_switch_lines(config: Config) -> list[tuple[str, str]]:
    """Feature switch rows for the ``viola serve`` startup summary (label, state)."""
    background = config.api.background_tasks
    dream = config.agents.defaults.dream
    hb = config.gateway.heartbeat

    def _needs_background(on_text: str) -> str:
        if background:
            return on_text
        return "[yellow]on, but not running (background tasks off)[/yellow]"

    return [
        ("Bg tasks", "on (cron, proactive delivery)" if background else "off"),
        ("Dream", _needs_background(f"on ({dream.describe_schedule()})") if dream.enabled else "off"),
        ("Heartbeat", _needs_background(f"on (every {hb.interval_s}s)") if hb.enabled else "off"),
    ]


def _serve_profile_lines(policies: dict) -> list[tuple[str, str]]:
    """One startup summary row per channel profile: the tool entries it enables."""
    labels = {"whatsapp": "WhatsApp", "portal": "Portal"}
    rows: list[tuple[str, str]] = []
    for name, policy in policies.items():
        tools = ", ".join(policy.entries) if policy.entries else "none (chat only)"
        rows.append((labels.get(name, name), f"tools: {tools}"))
    return rows


def _serve_skills_line(config: Config) -> tuple[str, str]:
    """Startup summary row with the skills found in the shared folder."""
    from viola.agent.skills import SkillsLoader

    loader = SkillsLoader(
        config.workspace_path,
        disabled_skills=set(config.agents.defaults.disabled_skills or []),
    )
    try:
        names = sorted(
            s["name"] for s in loader.list_skills(filter_unavailable=False)
            if s["source"] == "shared"
        )
    except (OSError, UnicodeDecodeError) as exc:
        return "Skills", f"[red]cannot read {loader.shared_skills}: {exc}[/red]"
    return "Skills", f"shared: {', '.join(names)}" if names else "shared: none"


@app.command()
def serve(
    port: int | None = typer.Option(None, "--port", "-p", help="API server port"),
    host: str | None = typer.Option(None, "--host", "-H", help="Bind address"),
    timeout: float | None = typer.Option(None, "--timeout", "-t", help="Per-request timeout (seconds)"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show viola runtime logs"),
    workspace: str | None = typer.Option(None, "--workspace", "-w", help="Workspace directory"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
):
    """Start the agent server: Twilio webhook, OpenAI-compatible API and /health."""
    from aiohttp import web

    from viola.api.server import create_app
    from viola.bus.queue import MessageBus
    from viola.config.paths import get_data_dir
    from viola.session.manager import SessionManager
    from viola.settings import get_settings

    if not verbose:
        # Keep warnings and errors visible; --verbose adds the INFO / DEBUG detail.
        _set_log_level("WARNING")

    settings = get_settings()
    problems = settings.serve_problems()
    if settings.twilio_enabled:
        try:
            import twilio  # noqa: F401
        except ImportError:
            problems.append("Twilio is configured but the SDK is missing: pip install 'viola-agent[twilio]'")
    if problems:
        console.print("[red]Cannot start viola serve — fix these settings (.env):[/red]")
        for problem in problems:
            console.print(f"  [red]-[/red] {problem}")
        raise typer.Exit(1)

    runtime_config = _load_runtime_config(config, workspace)
    # Every serve turn belongs to a channel profile: tools never leave the workspace.
    runtime_config.tools.restrict_to_workspace = True
    api_cfg = runtime_config.api
    host = host if host is not None else api_cfg.host
    port = port if port is not None else api_cfg.port
    timeout = timeout if timeout is not None else api_cfg.timeout
    sync_workspace_templates(runtime_config.workspace_path)
    bus = MessageBus()
    session_manager = SessionManager(runtime_config.workspace_path)

    cron_service = None
    if runtime_config.api.background_tasks:
        from viola.cron.registry import create_cron_backend

        if is_default_workspace(runtime_config.workspace_path):
            _migrate_cron_store(runtime_config)
        cron_service = create_cron_backend(
            runtime_config.workspace_path,
            per_user_workspaces=runtime_config.agents.defaults.per_user_workspaces,
        )

    try:
        agent_loop = AgentLoop.from_config(
            runtime_config, bus,
            session_manager=session_manager,
            cron_service=cron_service,
        )
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from exc

    if cron_service is not None:
        from viola.cron.registry import CronRegistry

        if isinstance(cron_service, CronRegistry):
            cron_service.bind(agent_loop)

    from viola.runtime.background_tasks import (
        install_api_background_tasks,
        start_api_background_tasks,
        stop_api_background_tasks,
    )

    api_background = install_api_background_tasks(runtime_config, agent_loop, session_manager)

    model_name, preset_tag = _model_display(runtime_config)
    console.print(f"{__logo__} Starting viola serve ({settings.app_env})")
    console.print(f"  [cyan]Listen[/cyan]   : http://{host}:{port}")
    if settings.twilio_enabled:
        public = settings.public_base_url.rstrip("/") or f"http://{host}:{port}"
        console.print(f"  [cyan]Twilio[/cyan]   : {public}/twilio/webhook")
    else:
        console.print("  [cyan]Twilio[/cyan]   : [yellow]off (TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN not set)[/yellow]")
    console.print(f"  [cyan]API[/cyan]      : http://{host}:{port}/v1/chat/completions")
    console.print(f"  [cyan]Model[/cyan]    : {model_name}{preset_tag} via {settings.provider}")
    console.print(f"  [cyan]Data[/cyan]     : {get_data_dir()}")
    console.print(f"  [cyan]Billing[/cyan]  : {'on' if settings.billing_enabled else 'off'}")
    console.print(
        f"  [cyan]Redis[/cyan]    : {'configured' if settings.redis_url else '[yellow]off (in-memory, single process)[/yellow]'}"
    )
    console.print(f"  [cyan]Timeout[/cyan]  : {timeout}s")
    for label, state in _serve_switch_lines(runtime_config):
        console.print(f"  [cyan]{label:<9}[/cyan]: {state}")
    for label, state in _serve_profile_lines(agent_loop.tool_policies):
        console.print(f"  [cyan]{label:<9}[/cyan]: {state}")
    if protected := runtime_config.tools.backend_auth.servers:
        console.print(f"  [cyan]Backend[/cyan]  : signed-in user on {', '.join(protected)}")
    label, state = _serve_skills_line(runtime_config)
    console.print(f"  [cyan]{label:<9}[/cyan]: {state}")
    from viola.agent.profiles import high_risk_warnings

    for warning in high_risk_warnings(agent_loop.tool_policies):
        logger.warning("High-risk tools enabled: {}", warning)
        console.print(f"[yellow]Warning:[/yellow] {warning}")
    mcp_servers = sorted(runtime_config.tools.mcp_servers.keys())
    if mcp_servers:
        console.print(f"  [cyan]MCP[/cyan]      : {', '.join(mcp_servers)}")
    else:
        console.print(
            "  [cyan]MCP[/cyan]      : [yellow](none registered — agent will reply without "
            "calling backend APIs)[/yellow]"
        )
    if host in {"0.0.0.0", "::"}:
        console.print(
            "[yellow]Warning:[/yellow] API is bound to all interfaces. "
            "Only do this behind a trusted network boundary, firewall, or reverse proxy."
        )
    console.print()

    api_app = create_app(agent_loop, model_name=model_name, request_timeout=timeout)

    async def on_startup(_app):
        await agent_loop._connect_mcp()
        if api_background is not None:
            await start_api_background_tasks(api_background)
        # Always-visible MCP connection summary (bypasses --verbose gate).
        connected = sorted(agent_loop._mcp_stacks.keys()) if agent_loop._mcp_stacks else []
        configured = sorted(agent_loop._mcp_servers.keys()) if agent_loop._mcp_servers else []
        failed = [s for s in configured if s not in connected]
        if connected:
            raw_tool_names = agent_loop.tools.tool_names
            tool_names = raw_tool_names() if callable(raw_tool_names) else list(raw_tool_names)
            server_prefixes = {_sanitize_name(f"mcp_{s}_") for s in connected}
            tool_count = sum(
                1 for t in tool_names
                if any(t.startswith(prefix) for prefix in server_prefixes)
            )
            console.print(
                f"[green]✓[/green] MCP connected: {', '.join(connected)} "
                f"({tool_count} tools registered)"
            )
        if failed:
            console.print(
                f"[red]✗[/red] MCP failed to connect: {', '.join(failed)} — "
                f"rerun with --verbose to see the error."
            )
        if not configured:
            console.print(
                "[dim]No MCP servers configured (add them under tools.mcpServers "
                "in config.json).[/dim]"
            )

    async def on_cleanup(_app):
        if api_background is not None:
            stop_api_background_tasks(api_background)
        await agent_loop.close_mcp()

    api_app.on_startup.append(on_startup)
    api_app.on_cleanup.append(on_cleanup)

    web.run_app(api_app, host=host, port=port, print=lambda msg: logger.info(msg))


@app.command()
def doctor(
    public: bool = typer.Option(
        False, "--public", help="Also call PUBLIC_BASE_URL/twilio/webhook over the internet"
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the results as JSON"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
):
    """Check that .env, config.json and every external service actually work."""
    import json as _json

    from viola.cli.doctor import FAIL, OK, SKIP, WARN, has_failures, run_doctor
    from viola.settings import get_settings

    if config:
        from viola.config.loader import set_config_path

        set_config_path(Path(config).expanduser().resolve())
    _set_log_level("ERROR")

    results = run_doctor(get_settings(), check_public=public)
    if as_json:
        print(_json.dumps([r.to_dict() for r in results], indent=2, ensure_ascii=False))
        raise typer.Exit(1 if has_failures(results) else 0)

    marks = {
        OK: "[green]✓[/green]",
        WARN: "[yellow]![/yellow]",
        FAIL: "[red]✗[/red]",
        SKIP: "[dim]-[/dim]",
    }
    sections: dict[str, list] = {}
    for r in results:
        sections.setdefault(r.section, []).append(r)
    for section, rows in sections.items():
        console.print(f"\n[bold]{section}[/bold]")
        table = Table(box=None, show_header=False, padding=(0, 1, 0, 2))
        table.add_column(width=1, no_wrap=True)
        table.add_column(width=20, no_wrap=True)
        table.add_column(overflow="fold")
        for r in rows:
            detail = escape(r.detail)
            table.add_row(marks[r.status], r.name, f"[dim]{detail}[/dim]" if r.status == SKIP else detail)
        console.print(table)

    counts = {s: sum(1 for r in results if r.status == s) for s in (OK, WARN, FAIL)}
    console.print(
        f"\n{counts[OK]} ok, {counts[WARN]} warning(s), {counts[FAIL]} failure(s)"
    )
    raise typer.Exit(1 if counts[FAIL] else 0)


@app.command()
def openapi(
    output: str | None = typer.Option(
        None, "--output", "-o", help="Write to this file instead of stdout"
    ),
):
    """Print the OpenAPI 3.1 description of the `viola serve` HTTP API."""
    from viola.api.openapi import render_openapi

    text = render_openapi()
    if output is None:
        print(text, end="")
        return
    path = Path(output).expanduser()
    path.write_text(text, encoding="utf-8")
    console.print(f"Wrote {path}")


# ============================================================================
# Gateway / Server
# ============================================================================


@app.command()
def gateway(
    port: int | None = typer.Option(None, "--port", "-p", help="Gateway port"),
    workspace: str | None = typer.Option(None, "--workspace", "-w", help="Workspace directory"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose output"),
    config: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
):
    """Start the viola gateway."""
    if verbose:
        logger.remove(_log_handler_id)
        logger.add(
            sys.stderr,
            format=(
                "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
                "<level>{level: <5}</level> | "
                "<cyan>{extra[channel]}</cyan> | "
                "<level>{message}</level>"
            ),
            level="DEBUG",
            colorize=None,
            filter=lambda record: record["extra"].setdefault("channel", "-") or True,
        )
    cfg = _load_runtime_config(config, workspace)
    _run_gateway(cfg, port=port)


def _run_gateway(
    config: Config,
    *,
    port: int | None = None,
    open_browser_url: str | None = None,
) -> None:
    """Shared gateway runtime; ``open_browser_url`` opens a tab once channels are up."""
    from viola.agent.tools.cron import CronTool
    from viola.agent.tools.message import MessageTool
    from viola.bus.queue import MessageBus
    from viola.channels.manager import ChannelManager
    from viola.cron.registry import CronRegistry, create_cron_backend
    from viola.cron.types import CronJob
    from viola.heartbeat.service import HeartbeatService
    from viola.providers.factory import build_provider_snapshot, load_provider_snapshot
    from viola.session.manager import SessionManager

    port = port if port is not None else config.gateway.port

    console.print(f"{__logo__} Starting viola gateway version {__version__} on port {port}...")
    sync_workspace_templates(config.workspace_path)
    bus = MessageBus()
    try:
        provider_snapshot = build_provider_snapshot(config)
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from exc
    session_manager = SessionManager(config.workspace_path)

    # Preserve existing single-workspace installs, but keep custom workspaces clean.
    if is_default_workspace(config.workspace_path):
        _migrate_cron_store(config)

    # Create cron backend with workspace-scoped store(s)
    cron = create_cron_backend(
        config.workspace_path,
        per_user_workspaces=config.agents.defaults.per_user_workspaces,
    )

    # Create agent with cron service
    agent = AgentLoop.from_config(
        config, bus,
        provider=provider_snapshot.provider,
        model=provider_snapshot.model,
        context_window_tokens=provider_snapshot.context_window_tokens,
        cron_service=cron,
        session_manager=session_manager,
        provider_snapshot_loader=load_provider_snapshot,
        provider_signature=provider_snapshot.signature,
    )
    if isinstance(cron, CronRegistry):
        cron.bind(agent)

    from viola.agent.loop import UNIFIED_SESSION_KEY
    from viola.bus.events import OutboundMessage

    def _channel_session_key(channel: str, chat_id: str) -> str:
        return (
            UNIFIED_SESSION_KEY
            if config.agents.defaults.unified_session
            else f"{channel}:{chat_id}"
        )

    async def _deliver_to_channel(
        msg: OutboundMessage, *, record: bool = False, session_key: str | None = None,
    ) -> None:
        """Publish a user-visible message and mirror it into that channel's session."""
        metadata = dict(msg.metadata or {})
        record = record or bool(metadata.pop("_record_channel_delivery", False))
        if metadata != (msg.metadata or {}):
            msg = OutboundMessage(
                channel=msg.channel,
                chat_id=msg.chat_id,
                content=msg.content,
                reply_to=msg.reply_to,
                media=msg.media,
                metadata=metadata,
                buttons=msg.buttons,
            )
        if (
            record
            and msg.channel != "cli"
            and msg.content.strip()
        ):
            key = session_key or _channel_session_key(msg.channel, msg.chat_id)
            runtime = agent.runtime_for_session_key(key)
            session = runtime.sessions.get_or_create(key)
            extra: dict[str, Any] = {"_channel_delivery": True}
            if msg.media:
                extra["media"] = list(msg.media)
            session.add_message("assistant", msg.content, **extra)
            runtime.sessions.save(session)
        await bus.publish_outbound(msg)

    message_tool = getattr(agent, "tools", {}).get("message")
    if isinstance(message_tool, MessageTool):
        message_tool.set_send_callback(_deliver_to_channel)

    # Set cron callback (needs agent)
    async def on_cron_job(job: CronJob) -> str | None:
        """Execute a cron job through the agent."""
        # Dream is an internal job — run directly, not through the agent loop.
        if job.name == "dream":
            if not config.agents.defaults.dream.enabled:
                logger.info("Dream: disabled, skipping scheduled run")
                return None
            try:
                seen: set[int] = set()
                for runtime in agent._workspace_runtimes.values():
                    token = id(runtime.dream)
                    if token in seen:
                        continue
                    seen.add(token)
                    await runtime.dream.run()
                logger.info("Dream cron job completed")
            except Exception:
                logger.exception("Dream cron job failed")
            return None

        from viola.utils.evaluator import evaluate_response

        reminder_note = (
            "The scheduled time has arrived. Deliver this reminder to the user now, "
            "as a brief and natural message in their language. Speak directly to them — "
            "do not narrate progress, summarize, include user IDs, or add status reports "
            "like 'Done' or 'Reminded'.\n\n"
            f"Reminder: {job.payload.message}"
        )

        cron_tool = agent.tools.get("cron")
        cron_token = None
        if isinstance(cron_tool, CronTool):
            cron_token = cron_tool.set_cron_context(True)

        async def _silent(*_args, **_kwargs):
            pass

        message_record_token = None
        if isinstance(message_tool, MessageTool):
            message_record_token = message_tool.set_record_channel_delivery(True)

        try:
            resp = await agent.process_direct(
                reminder_note,
                session_key=f"cron:{job.id}",
                channel=job.payload.channel or "cli",
                chat_id=job.payload.to or "direct",
                on_progress=_silent,
            )
        finally:
            if isinstance(cron_tool, CronTool) and cron_token is not None:
                cron_tool.reset_cron_context(cron_token)
            if isinstance(message_tool, MessageTool) and message_record_token is not None:
                message_tool.reset_record_channel_delivery(message_record_token)

        response = resp.content if resp else ""

        if job.payload.deliver and isinstance(message_tool, MessageTool) and message_tool._sent_in_turn:
            return response

        if job.payload.deliver and job.payload.to and response:
            should_notify = await evaluate_response(
                response, reminder_note, agent.provider, agent.model,
            )
            if should_notify:
                await _deliver_to_channel(
                    OutboundMessage(
                        channel=job.payload.channel or "cli",
                        chat_id=job.payload.to,
                        content=response,
                        metadata=dict(job.payload.channel_meta),
                    ),
                    record=True,
                    session_key=job.payload.session_key,
                )
        return response

    cron.on_job = on_cron_job

    channels = ChannelManager(config, bus)

    def _pick_heartbeat_target() -> tuple[str, str]:
        """Pick a routable channel/chat target for heartbeat-triggered messages."""
        enabled = set(channels.enabled_channels)
        # Prefer the most recently updated non-internal session on an enabled channel.
        for item in session_manager.list_sessions():
            key = item.get("key") or ""
            if ":" not in key:
                continue
            channel, chat_id = key.split(":", 1)
            if channel in {"cli", "system"}:
                continue
            if channel in enabled and chat_id:
                return channel, chat_id
        # Fallback keeps prior behavior but remains explicit.
        return "cli", "direct"

    # Create heartbeat service
    heartbeat_preamble = (
        "[Your response will be delivered directly to the user's messaging app. "
        "Output ONLY the final user-facing message. Never reference internal "
        "files (HEARTBEAT.md, AWARENESS.md, etc.), your instructions, or your "
        "decision process. If nothing needs reporting, respond with just "
        "'All clear.' and nothing else.]\n\n"
    )

    async def on_heartbeat_execute(tasks: str) -> str:
        """Phase 2: execute heartbeat tasks through the full agent loop."""
        channel, chat_id = _pick_heartbeat_target()

        async def _silent(*_args, **_kwargs):
            pass

        resp = await agent.process_direct(
            heartbeat_preamble + tasks,
            session_key="heartbeat",
            channel=channel,
            chat_id=chat_id,
            on_progress=_silent,
        )

        # Keep a small tail of heartbeat history so the loop stays bounded
        # without losing all short-term context between runs.
        session = agent.sessions.get_or_create("heartbeat")
        session.retain_recent_legal_suffix(hb_cfg.keep_recent_messages)
        agent.sessions.save(session)

        return resp.content if resp else ""

    async def on_heartbeat_notify(response: str) -> None:
        """Deliver a heartbeat response to the user's channel.

        In addition to publishing the outbound message, this injects the
        delivered text as an assistant turn into the *target channel's*
        session.  Without this, a user reply on the channel (e.g. "Sure")
        lands in a session that has no context about the heartbeat message
        and the agent cannot follow through.
        """
        channel, chat_id = _pick_heartbeat_target()
        if channel == "cli":
            return  # No external channel available to deliver to

        await _deliver_to_channel(
            OutboundMessage(channel=channel, chat_id=chat_id, content=response),
            record=True,
        )

    hb_cfg = config.gateway.heartbeat
    heartbeat = HeartbeatService(
        workspace=config.workspace_path,
        llm_runtime=agent.llm_runtime,
        on_execute=on_heartbeat_execute,
        on_notify=on_heartbeat_notify,
        interval_s=hb_cfg.interval_s,
        enabled=hb_cfg.enabled,
        timezone=config.agents.defaults.timezone,
    )

    if channels.enabled_channels:
        console.print(f"[green]✓[/green] Channels enabled: {', '.join(channels.enabled_channels)}")
    else:
        console.print("[yellow]Warning: No channels enabled[/yellow]")

    cron_status = cron.status()
    if cron_status["jobs"] > 0:
        console.print(f"[green]✓[/green] Cron: {cron_status['jobs']} scheduled jobs")

    if hb_cfg.enabled:
        console.print(f"[green]✓[/green] Heartbeat: every {hb_cfg.interval_s}s")
    else:
        console.print("[dim]-[/dim] Heartbeat: disabled")

    async def _health_server(host: str, health_port: int):
        """Lightweight HTTP health endpoint on the gateway port."""
        import json as _json

        async def handle(reader, writer):
            try:
                data = await asyncio.wait_for(reader.read(4096), timeout=5)
            except (asyncio.TimeoutError, ConnectionError):
                writer.close()
                return

            request_line = data.split(b"\r\n", 1)[0].decode("utf-8", errors="replace")
            method, path = "", ""
            parts = request_line.split(" ")
            if len(parts) >= 2:
                method, path = parts[0], parts[1]

            if method == "GET" and path == "/health":
                body = _json.dumps({"status": "ok"})
                resp = (
                    f"HTTP/1.0 200 OK\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"\r\n{body}"
                )
            else:
                body = "Not Found"
                resp = (
                    f"HTTP/1.0 404 Not Found\r\n"
                    f"Content-Type: text/plain\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"\r\n{body}"
                )

            writer.write(resp.encode())
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, host, health_port)
        console.print(f"[green]✓[/green] Health endpoint: http://{host}:{health_port}/health")
        async with server:
            await server.serve_forever()
    # Register the Dream system job only when switched on (idempotent on restart).
    from viola.runtime.background_tasks import configure_dream

    dream_cfg = config.agents.defaults.dream
    if configure_dream(config, agent, cron):
        console.print(f"[green]✓[/green] Dream: {dream_cfg.describe_schedule()}")
    else:
        console.print("[dim]-[/dim] Dream: disabled")

    async def _open_browser_when_ready() -> None:
        """Wait for the gateway to bind, then point the user's browser at the webui."""
        if not open_browser_url:
            return
        import webbrowser
        # Channels start asynchronously; a short poll lets us avoid racing the bind.
        for _ in range(40):  # ~4s max
            try:
                reader, writer = await asyncio.open_connection(
                    config.gateway.host or "127.0.0.1", port
                )
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()
                break
            except OSError:
                await asyncio.sleep(0.1)
        try:
            webbrowser.open(open_browser_url)
            console.print(f"[green]✓[/green] Opened browser at {open_browser_url}")
        except Exception as e:
            console.print(f"[yellow]Could not open browser ({e}); visit {open_browser_url}[/yellow]")

    async def run():
        try:
            await cron.start()
            await heartbeat.start()
            tasks = [
                agent.run(),
                channels.start_all(),
                _health_server(config.gateway.host, port),
            ]
            if open_browser_url:
                tasks.append(_open_browser_when_ready())
            await asyncio.gather(*tasks)
        except KeyboardInterrupt:
            console.print("\nShutting down...")
        except Exception:
            import traceback

            console.print("\n[red]Error: Gateway crashed unexpectedly[/red]")
            console.print(traceback.format_exc())
        finally:
            await agent.close_mcp()
            heartbeat.stop()
            cron.stop()
            agent.stop()
            await channels.stop_all()
            # Flush all cached sessions to durable storage before exit.
            # This prevents data loss on filesystems with write-back
            # caching (rclone VFS, NFS, FUSE mounts, etc.).
            flushed = agent.flush_all_sessions()
            if flushed:
                logger.info("Shutdown: flushed {} session(s) to disk", flushed)

    asyncio.run(run())


# ============================================================================
# Agent Commands
# ============================================================================


@app.command()
def agent(
    message: str = typer.Option(None, "--message", "-m", help="Message to send to the agent"),
    session_id: str = typer.Option("cli:direct", "--session", "-s", help="Session ID"),
    workspace: str | None = typer.Option(None, "--workspace", "-w", help="Workspace directory"),
    config: str | None = typer.Option(None, "--config", "-c", help="Config file path"),
    markdown: bool = typer.Option(True, "--markdown/--no-markdown", help="Render assistant output as Markdown"),
    logs: bool = typer.Option(False, "--logs/--no-logs", help="Show viola runtime logs during chat"),
):
    """Interact with the agent directly."""
    from loguru import logger

    from viola.bus.queue import MessageBus
    from viola.cron.registry import CronRegistry, create_cron_backend

    config = _load_runtime_config(config, workspace)
    sync_workspace_templates(config.workspace_path)

    bus = MessageBus()

    # Preserve existing single-workspace installs, but keep custom workspaces clean.
    if is_default_workspace(config.workspace_path):
        _migrate_cron_store(config)

    cron = create_cron_backend(
        config.workspace_path,
        per_user_workspaces=config.agents.defaults.per_user_workspaces,
    )

    if logs:
        logger.enable("viola")
    else:
        logger.disable("viola")

    try:
        agent_loop = AgentLoop.from_config(
            config, bus,
            cron_service=cron,
        )
        if isinstance(cron, CronRegistry):
            cron.bind(agent_loop)
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(1) from exc
    restart_notice = consume_restart_notice_from_env()
    if restart_notice and should_show_cli_restart_notice(restart_notice, session_id):
        _print_agent_response(
            format_restart_completed_message(restart_notice.started_at_raw),
            render_markdown=False,
        )

    # Shared reference for progress callbacks
    _thinking: ThinkingSpinner | None = None

    def _make_progress(renderer: StreamRenderer | None = None):
        async def _cli_progress(content: str, *, tool_hint: bool = False, reasoning: bool = False, **_kwargs: Any) -> None:
            ch = agent_loop.channels_config
            if reasoning:
                if ch and not ch.show_reasoning:
                    return
                _print_cli_reasoning(content, _thinking, renderer)
                return
            if ch and tool_hint and not ch.send_tool_hints:
                return
            if ch and not tool_hint and not ch.send_progress:
                return
            _print_cli_progress_line(content, _thinking, renderer)
        return _cli_progress

    if message:
        # Single message mode — direct call, no bus needed
        async def run_once():
            renderer = StreamRenderer(
                render_markdown=markdown,
                bot_name=config.agents.defaults.bot_name,
                bot_icon=config.agents.defaults.bot_icon,
            )
            response = await agent_loop.process_direct(
                message, session_id,
                on_progress=_make_progress(renderer),
                on_stream=renderer.on_delta,
                on_stream_end=renderer.on_end,
            )
            if not renderer.streamed:
                await renderer.close()
                print_kwargs: dict[str, Any] = {}
                if renderer.header_printed:
                    print_kwargs["show_header"] = False
                _print_agent_response(
                    response.content if response else "",
                    render_markdown=markdown,
                    metadata=response.metadata if response else None,
                    **print_kwargs,
                )
            await agent_loop.close_mcp()

        asyncio.run(run_once())
    else:
        # Interactive mode — route through bus like other channels
        from viola.bus.events import InboundMessage
        _init_prompt_session()
        _model, _preset_tag = _model_display(config)
        console.print(f"{__logo__} Interactive mode [bold blue]({_model})[/bold blue]{_preset_tag} — type [bold]exit[/bold] or [bold]Ctrl+C[/bold] to quit\n")

        if ":" in session_id:
            cli_channel, cli_chat_id = session_id.split(":", 1)
        else:
            cli_channel, cli_chat_id = "cli", session_id

        def _handle_signal(signum, frame):
            sig_name = signal.Signals(signum).name
            _restore_terminal()
            console.print(f"\nReceived {sig_name}, goodbye!")
            sys.exit(0)

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
        # SIGHUP is not available on Windows
        if hasattr(signal, 'SIGHUP'):
            signal.signal(signal.SIGHUP, _handle_signal)
        # Ignore SIGPIPE to prevent silent process termination when writing to closed pipes
        # SIGPIPE is not available on Windows
        if hasattr(signal, 'SIGPIPE'):
            signal.signal(signal.SIGPIPE, signal.SIG_IGN)

        async def run_interactive():
            bus_task = asyncio.create_task(agent_loop.run())
            turn_done = asyncio.Event()
            turn_done.set()
            turn_response: list[tuple[str, dict]] = []
            renderer: StreamRenderer | None = None

            async def _consume_outbound():
                while True:
                    try:
                        msg = await asyncio.wait_for(bus.consume_outbound(), timeout=1.0)

                        if msg.metadata.get("_stream_delta"):
                            if renderer:
                                await renderer.on_delta(msg.content)
                            continue
                        if msg.metadata.get("_stream_end"):
                            if renderer:
                                await renderer.on_end(
                                    resuming=msg.metadata.get("_resuming", False),
                                )
                            continue
                        if msg.metadata.get("_streamed"):
                            turn_done.set()
                            continue

                        if await _maybe_print_interactive_progress(
                            msg,
                            renderer,
                            agent_loop.channels_config,
                            renderer,
                        ):
                            continue

                        if not turn_done.is_set():
                            if msg.content:
                                turn_response.append((msg.content, dict(msg.metadata or {})))
                            turn_done.set()
                        elif msg.content:
                            await _print_interactive_response(
                                msg.content,
                                render_markdown=markdown,
                                metadata=msg.metadata,
                            )

                    except asyncio.TimeoutError:
                        continue
                    except asyncio.CancelledError:
                        break

            outbound_task = asyncio.create_task(_consume_outbound())

            try:
                while True:
                    try:
                        _flush_pending_tty_input()
                        # Stop spinner before user input to avoid prompt_toolkit conflicts
                        if renderer:
                            renderer.stop_for_input()
                        user_input = _sanitize_surrogates(await _read_interactive_input_async())
                        command = user_input.strip()
                        if not command:
                            continue

                        if _is_exit_command(command):
                            _restore_terminal()
                            console.print("\nGoodbye!")
                            break

                        turn_done.clear()
                        turn_response.clear()
                        renderer = StreamRenderer(
                            render_markdown=markdown,
                            bot_name=config.agents.defaults.bot_name,
                            bot_icon=config.agents.defaults.bot_icon,
                        )

                        await bus.publish_inbound(InboundMessage(
                            channel=cli_channel,
                            sender_id="user",
                            chat_id=cli_chat_id,
                            content=user_input,
                            metadata={"_wants_stream": True},
                        ))

                        await turn_done.wait()

                        if turn_response:
                            content, meta = turn_response[0]
                            if content and not meta.get("_streamed"):
                                if renderer:
                                    await renderer.close()
                                print_kwargs: dict[str, Any] = {}
                                if renderer and renderer.header_printed:
                                    print_kwargs["show_header"] = False
                                _print_agent_response(
                                    content,
                                    render_markdown=markdown,
                                    metadata=meta,
                                    **print_kwargs,
                                )
                        elif renderer and not renderer.streamed:
                            await renderer.close()
                    except KeyboardInterrupt:
                        _restore_terminal()
                        console.print("\nGoodbye!")
                        break
                    except EOFError:
                        _restore_terminal()
                        console.print("\nGoodbye!")
                        break
            finally:
                agent_loop.stop()
                outbound_task.cancel()
                await asyncio.gather(bus_task, outbound_task, return_exceptions=True)
                await agent_loop.close_mcp()

        asyncio.run(run_interactive())


# ============================================================================
# Channel Commands
# ============================================================================


channels_app = typer.Typer(help="Manage channels")
app.add_typer(channels_app, name="channels")


@channels_app.command("status")
def channels_status(
    config_path: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
):
    """Show channel status."""
    from viola.channels.registry import discover_all
    from viola.config.loader import load_config, set_config_path

    resolved_config_path = Path(config_path).expanduser().resolve() if config_path else None
    if resolved_config_path is not None:
        set_config_path(resolved_config_path)

    config = load_config(resolved_config_path)

    table = Table(title="Channel Status")
    table.add_column("Channel", style="cyan")
    table.add_column("Enabled")

    for name, cls in sorted(discover_all().items()):
        section = getattr(config.channels, name, None)
        if section is None:
            enabled = False
        elif isinstance(section, dict):
            enabled = section.get("enabled", False)
        else:
            enabled = getattr(section, "enabled", False)
        table.add_row(
            cls.display_name,
            "[green]\u2713[/green]" if enabled else "[dim]\u2717[/dim]",
        )

    console.print(table)


@channels_app.command("login")
def channels_login(
    channel_name: str = typer.Argument(..., help="Channel name"),
    force: bool = typer.Option(False, "--force", "-f", help="Force re-authentication even if already logged in"),
    config_path: str | None = typer.Option(None, "--config", "-c", help="Path to config file"),
):
    """Authenticate with a channel via QR code or other interactive login."""
    from viola.channels.registry import discover_all
    from viola.config.loader import load_config, set_config_path

    resolved_config_path = Path(config_path).expanduser().resolve() if config_path else None
    if resolved_config_path is not None:
        set_config_path(resolved_config_path)

    config = load_config(resolved_config_path)
    channel_cfg = getattr(config.channels, channel_name, None) or {}

    # Validate channel exists
    all_channels = discover_all()
    if channel_name not in all_channels:
        available = ", ".join(all_channels.keys())
        console.print(f"[red]Unknown channel: {channel_name}[/red]  Available: {available}")
        raise typer.Exit(1)

    console.print(f"{__logo__} {all_channels[channel_name].display_name} Login\n")

    channel_cls = all_channels[channel_name]
    channel = channel_cls(channel_cfg, bus=None)

    success = asyncio.run(channel.login(force=force))

    if not success:
        raise typer.Exit(1)


# ============================================================================
# Plugin Commands
# ============================================================================

plugins_app = typer.Typer(help="Manage channel plugins")
app.add_typer(plugins_app, name="plugins")


@plugins_app.command("list")
def plugins_list():
    """List all discovered channels (built-in and plugins)."""
    from viola.channels.registry import discover_all, discover_channel_names
    from viola.config.loader import load_config

    config = load_config()
    builtin_names = set(discover_channel_names())
    all_channels = discover_all()

    table = Table(title="Channel Plugins")
    table.add_column("Name", style="cyan")
    table.add_column("Source", style="magenta")
    table.add_column("Enabled")

    for name in sorted(all_channels):
        cls = all_channels[name]
        source = "builtin" if name in builtin_names else "plugin"
        section = getattr(config.channels, name, None)
        if section is None:
            enabled = False
        elif isinstance(section, dict):
            enabled = section.get("enabled", False)
        else:
            enabled = getattr(section, "enabled", False)
        table.add_row(
            cls.display_name,
            source,
            "[green]yes[/green]" if enabled else "[dim]no[/dim]",
        )

    console.print(table)


# ============================================================================
# Status Commands
# ============================================================================


@app.command()
def status():
    """Show viola status."""
    from viola.config.loader import get_config_path, load_config

    config_path = get_config_path()
    config = load_config()
    workspace = config.workspace_path

    console.print(f"{__logo__} viola Status\n")

    console.print(f"Config: {config_path} {'[green]✓[/green]' if config_path.exists() else '[red]✗[/red]'}")
    console.print(f"Workspace: {workspace} {'[green]✓[/green]' if workspace.exists() else '[red]✗[/red]'}")

    if config_path.exists():
        from viola.providers.registry import PROVIDERS

        _model, _preset_tag = _model_display(config)
        console.print(f"Model: {_model}{_preset_tag}")

        # Check API keys from registry
        for spec in PROVIDERS:
            p = getattr(config.providers, spec.name, None)
            if p is None:
                continue
            if spec.is_oauth:
                console.print(f"{spec.label}: [green]✓ (OAuth)[/green]")
            elif spec.is_local:
                # Local deployments show api_base instead of api_key
                if p.api_base:
                    console.print(f"{spec.label}: [green]✓ {p.api_base}[/green]")
                else:
                    console.print(f"{spec.label}: [dim]not set[/dim]")
            else:
                has_key = bool(p.api_key)
                console.print(f"{spec.label}: {'[green]✓[/green]' if has_key else '[dim]not set[/dim]'}")


# ============================================================================
# WhatsApp templates (Twilio Content API)
# ============================================================================

templates_app = typer.Typer(help="WhatsApp message templates (Twilio Content API)")
app.add_typer(templates_app, name="templates")


def _content_client(http):
    from viola.notify.twilio_content import ContentClient
    from viola.settings import get_settings

    settings = get_settings()
    if not settings.twilio_enabled:
        console.print("[red]Set TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN in .env first.[/red]")
        raise typer.Exit(1)
    return ContentClient(http, settings.twilio_account_sid, settings.twilio_auth_token)


def _print_template_reports(reports, title: str) -> None:
    from viola.notify.catalog import sid_map_path
    from viola.notify.twilio_content import summary_status

    table = Table(title=title)
    table.add_column("Template")
    table.add_column("ContentSid")
    table.add_column("Status")
    table.add_column("Action / note")
    colours = {"approved": "green", "pending": "yellow", "rejected": "red"}
    for r in reports:
        status = summary_status(r.status)
        colour = colours.get(status, "dim")
        note = r.action + (f" — {r.rejection_reason}" if r.rejection_reason else "")
        table.add_row(r.key, r.sid or "-", f"[{colour}]{status}[/{colour}]", note)
    console.print(table)
    console.print(f"ContentSid map: {sid_map_path()}")


@templates_app.command("sync")
def templates_sync(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change; call nothing"),
    no_submit: bool = typer.Option(
        False, "--no-submit", help="Create templates but do not submit them to Meta"
    ),
    only: str | None = typer.Option(
        None, "--only", metavar="PREFIX", help="Only templates whose id starts with PREFIX"
    ),
):
    """Create the catalogue's templates in your Twilio account and submit them for approval."""
    import httpx

    from viola.notify.catalog import catalogue_path
    from viola.notify.twilio_content import ContentApiError, sync_templates

    console.print(f"Catalogue: {catalogue_path()}")
    with httpx.Client(timeout=60.0) as http:
        client = _content_client(http) if not dry_run else None
        try:
            reports = sync_templates(
                client,
                submit=not no_submit,
                dry_run=dry_run,
                only=only,
                echo=console.print,
            )
        except ContentApiError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from exc
    _print_template_reports(reports, "WhatsApp templates")
    if not dry_run:
        console.print(
            "Meta usually reviews templates within minutes to a day; "
            "run [cyan]viola templates status[/cyan] to refresh."
        )


@templates_app.command("status")
def templates_status(
    only: str | None = typer.Option(
        None, "--only", metavar="PREFIX", help="Only templates whose id starts with PREFIX"
    ),
):
    """Ask Twilio for each template's WhatsApp approval status and refresh the map."""
    import httpx

    from viola.notify.twilio_content import ContentApiError, refresh_status

    with httpx.Client(timeout=30.0) as http:
        try:
            reports = refresh_status(_content_client(http), only=only)
        except ContentApiError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from exc
    _print_template_reports(reports, "WhatsApp template approval")


# ============================================================================
# OAuth Login
# ============================================================================

provider_app = typer.Typer(help="Manage providers")
app.add_typer(provider_app, name="provider")


_LOGIN_HANDLERS: dict[str, Callable[[], None]] = {}
_LOGOUT_HANDLERS: dict[str, Callable[[], None]] = {}

_PROVIDER_DISPLAY: dict[str, str] = {
    "openai_codex": "OpenAI Codex",
    "github_copilot": "GitHub Copilot",
}


def _register_login(name: str):
    """Register an OAuth login handler."""
    def decorator(fn):
        _LOGIN_HANDLERS[name] = fn
        return fn

    return decorator


def _register_logout(name: str):
    """Register an OAuth logout handler."""
    def decorator(fn):
        _LOGOUT_HANDLERS[name] = fn
        return fn
    return decorator


def _resolve_oauth_provider(provider: str):
    """Resolve and validate an OAuth provider configuration."""
    from viola.providers.registry import PROVIDERS

    key = provider.replace("-", "_")
    spec = next((s for s in PROVIDERS if s.name == key and s.is_oauth), None)
    if not spec:
        names = ", ".join(s.name.replace("_", "-") for s in PROVIDERS if s.is_oauth)
        console.print(f"[red]Unknown OAuth provider: {provider}[/red]  Supported: {names}")
        raise typer.Exit(1)
    return spec


@provider_app.command("login")
def provider_login(
    provider: str = typer.Argument(..., help="OAuth provider (e.g. 'openai-codex', 'github-copilot')"),
):
    """Authenticate with an OAuth provider."""
    spec = _resolve_oauth_provider(provider)

    handler = _LOGIN_HANDLERS.get(spec.name)
    if not handler:
        console.print(f"[red]Login not implemented for {spec.label}[/red]")
        raise typer.Exit(1)

    console.print(f"{__logo__} OAuth Login - {spec.label}\n")
    handler()


@provider_app.command("logout")
def provider_logout(
    provider: str = typer.Argument(..., help="OAuth provider (e.g. 'openai-codex', 'github-copilot')"),
):
    """Log out from an OAuth provider."""
    spec = _resolve_oauth_provider(provider)

    handler = _LOGOUT_HANDLERS.get(spec.name)
    if not handler:
        console.print(f"[red]Logout not implemented for {spec.label}[/red]")
        raise typer.Exit(1)

    console.print(f"{__logo__} OAuth Logout - {spec.label}\n")
    handler()


@_register_login("openai_codex")
def _login_openai_codex() -> None:
    try:
        from oauth_cli_kit import get_token, login_oauth_interactive

        token = None
        with suppress(Exception):
            token = get_token()
        if not (token and token.access):
            console.print("[cyan]Starting interactive OAuth login...[/cyan]\n")
            token = login_oauth_interactive(
                print_fn=lambda s: console.print(s),
                prompt_fn=lambda s: typer.prompt(s),
            )
        if not (token and token.access):
            console.print("[red]✗ Authentication failed[/red]")
            raise typer.Exit(1)
        console.print(f"[green]✓ Authenticated with OpenAI Codex[/green]  [dim]{token.account_id}[/dim]")
    except ImportError:
        console.print("[red]oauth_cli_kit not installed. Run: pip install oauth-cli-kit[/red]")
        raise typer.Exit(1)


@_register_logout("openai_codex")
def _logout_openai_codex() -> None:
    """Clear local OAuth credentials for OpenAI Codex."""
    try:
        from oauth_cli_kit.providers import OPENAI_CODEX_PROVIDER
        from oauth_cli_kit.storage import FileTokenStorage
    except ImportError:
        console.print("[red]oauth_cli_kit not installed. Run: pip install oauth-cli-kit[/red]")
        raise typer.Exit(1)

    storage = FileTokenStorage(token_filename=OPENAI_CODEX_PROVIDER.token_filename)
    _delete_oauth_files(storage.get_token_path(), _PROVIDER_DISPLAY["openai_codex"])


@_register_logout("github_copilot")
def _logout_github_copilot() -> None:
    """Clear local OAuth credentials for GitHub Copilot."""
    try:
        from viola.providers.github_copilot_provider import get_storage
    except ImportError:
        console.print("[red]GitHub Copilot provider unavailable. Ensure oauth-cli-kit is installed.[/red]")
        raise typer.Exit(1)

    storage = get_storage()
    _delete_oauth_files(storage.get_token_path(), _PROVIDER_DISPLAY["github_copilot"])


def _delete_oauth_files(token_path: Path, provider_label: str) -> None:
    """Delete OAuth token and lock files, reporting the result."""
    removed_paths: list[Path] = []
    skipped: list[tuple[Path, OSError]] = []
    for path in (token_path, token_path.with_suffix(".lock")):
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            skipped.append((path, exc))
            continue
        removed_paths.append(path)

    if not removed_paths and not skipped:
        console.print(f"[yellow]! No local OAuth credentials found for {provider_label}[/yellow]")
        return

    if removed_paths:
        console.print(f"[green]✓ Logged out from {provider_label}[/green]")
        for path in removed_paths:
            console.print(f"[dim]Removed: {path}[/dim]")
    for path, exc in skipped:
        console.print(f"[yellow]! Could not remove {path}: {exc}[/yellow]")


@_register_login("github_copilot")
def _login_github_copilot() -> None:
    try:
        from viola.providers.github_copilot_provider import login_github_copilot

        console.print("[cyan]Starting GitHub Copilot device flow...[/cyan]\n")
        token = login_github_copilot(
            print_fn=lambda s: console.print(s),
            prompt_fn=lambda s: typer.prompt(s),
        )
        account = token.account_id or "GitHub"
        console.print(f"[green]✓ Authenticated with GitHub Copilot[/green]  [dim]{account}[/dim]")
    except Exception as e:
        console.print(f"[red]Authentication error: {e}[/red]")
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
