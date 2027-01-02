"""Main CLI entry point for CLI Agent Orchestrator.

Commands load lazily: ``cao --help`` reads the static ``_COMMANDS`` table and
``settings.json`` to decide whether to show ``task``, but imports no command
modules. A command's module is imported the first time it is resolved.
"""

import importlib
import json
import os
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import click

from cli_agent_orchestrator.cli.agent_guide import AGENT_GUIDE, FOOTER
from cli_agent_orchestrator.utils.backlog_mode import (
    attempts_active,
    attempts_mode,
    configured_mode,
    mcp_enabled,
    wake_numbers,
    wakes_active,
    wakes_mode,
)

try:
    __version__ = version("cli-agent-orchestrator")
except PackageNotFoundError:
    __version__ = "unknown"

_PKG = "cli_agent_orchestrator.cli.commands."

# (name, module, attribute, short help, hidden). The short help must equal the
# command's own get_short_help_str(); test/cli/test_agent_help.py enforces it.
_COMMANDS: tuple[tuple[str, str, str, str, bool], ...] = (
    (
        "act",
        _PKG + "act",
        "act",
        "Check an outward action, and keep proposals for a person.",
        False,
    ),
    ("agent", _PKG + "agent", "agent", "Orchestrate other agents from the shell.", False),
    ("backlog", _PKG + "backlog", "backlog", "Inspect and manage the checked backlog.", False),
    (
        "conductor",
        _PKG + "conductor",
        "conductor",
        "Manage how CAO features find your conductor.",
        False,
    ),
    (
        "config",
        _PKG + "config",
        "config",
        "Inspect and edit unified CAO configuration (settings.json).",
        False,
    ),
    ("decisions", _PKG + "decisions", "decisions", "Manage local launch decisions.", False),
    ("env", _PKG + "env", "env", "Manage CAO environment variables.", False),
    ("fleet", _PKG + "fleet", "fleet", "Inspect and tear down a CAO fleet's workers.", False),
    ("flow", _PKG + "schedule", "flow", "[Deprecated] Alias for 'cao schedule'.", True),
    ("info", _PKG + "info", "info", "Display information about the current session.", False),
    ("init", _PKG + "init", "init", "Initialize CLI Agent Orchestrator database.", False),
    (
        "install",
        _PKG + "install",
        "install",
        "Install an agent by name, file path, or URL.",
        False,
    ),
    (
        "launch",
        _PKG + "launch",
        "launch",
        "Launch cao session with specified agent profile.",
        False,
    ),
    ("mcp-server", _PKG + "mcp_server", "mcp_server", "Start the CAO MCP server.", False),
    ("memory", _PKG + "memory", "memory", "Manage CAO memories.", False),
    (
        "plugin",
        _PKG + "agent_plugin",
        "agent_plugin",
        "Manage agent plugins (Agent Plugins 1.0.0 and 1.1.0).",
        True,
    ),
    ("profile", _PKG + "profile", "profile", "Manage agent profiles.", False),
    (
        "remote",
        _PKG + "remote",
        "remote",
        "Register, check and connect to experimental Remote CAO boxes.",
        False,
    ),
    ("schedule", _PKG + "schedule", "schedule", "Manage scheduled agent flows.", False),
    ("session", _PKG + "session", "session", "Manage CAO sessions.", False),
    ("setup", _PKG + "setup", "setup", "Browse agent-led setup guides.", False),
    (
        "shutdown",
        _PKG + "shutdown",
        "shutdown",
        "Shutdown tmux sessions and cleanup terminal records.",
        False,
    ),
    ("skills", _PKG + "skills", "skills", "Manage installed skills.", False),
    ("terminal", _PKG + "terminal", "terminal", "Manage CAO terminals.", False),
    (
        "task",
        _PKG + "task",
        "task",
        "Inspect tasks and perform advisory CLI actions (same-user agents can invoke them).",
        False,
    ),
    ("tui", _PKG + "tui", "tui", "Launch the terminal UI (bundled Rust binary).", False),
    ("update", _PKG + "update", "update", "Update CAO to the latest version.", False),
    ("worker", _PKG + "worker", "worker", "Inspect and talk to workers in a CAO cluster.", False),
    ("workflow", _PKG + "workflow", "workflow", "Author and inspect CAO workflow specs.", False),
    ("workplace", _PKG + "workplace", "workplace", "Set CAO up to work through a list.", False),
    (
        "worktrees",
        _PKG + "worktrees",
        "worktrees",
        "List and remove leftover CAO-managed git worktrees.",
        False,
    ),
)
_BY_NAME = {entry[0]: entry for entry in _COMMANDS}


def _cli_home() -> Path:
    raw_home = os.environ.get("CAO_HOME_DIR", "").strip()
    return (
        Path(raw_home).expanduser() if raw_home else Path.home() / ".aws" / "cli-agent-orchestrator"
    )


def _cli_settings() -> dict:
    try:
        settings = json.loads((_cli_home() / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def _enabled(settings: dict, section: str) -> bool:
    block = settings.get(section)
    return isinstance(block, dict) and block.get("enabled") is True


def _backlog_mode() -> str:
    return configured_mode(_cli_settings())


def _attempts_visible() -> bool:
    # The server's answer is authoritative. The CLI assumes a local installation.
    return attempts_active(attempts_mode(_cli_settings(), True))


def _wakes_mode(settings: dict) -> str:
    # Slice 3: the same rule as the server's, on one settings read, assuming a local installation.
    attempts = attempts_mode(settings, True)
    numbers = {"mcp_enabled": int(mcp_enabled(settings, True))}
    return wakes_mode(settings, attempts, numbers)


def _wakes_visible() -> bool:
    return wakes_active(_wakes_mode(_cli_settings()))


def _messages_visible() -> bool:
    settings = _cli_settings()
    return _wakes_mode(settings) == "on" and bool((wake_numbers(settings) or {}).get("message"))


def _visible(name: str) -> bool:
    if name == "task":
        return _enabled(_cli_settings(), "tasks")
    if name == "backlog":
        return _backlog_mode() != "off"
    if name == "conductor":
        return _attempts_visible()
    return True


def _add_footer(cmd: click.Command) -> None:
    """Append the agent footer to a group's help and to every nested group's help."""
    if not isinstance(cmd, click.Group):
        return
    if cmd.epilog is None:
        cmd.epilog = FOOTER
    elif FOOTER not in cmd.epilog:
        cmd.epilog = f"{cmd.epilog}\n\n{FOOTER}"
    for sub in cmd.commands.values():
        _add_footer(sub)


class _LazyGroup(click.Group):
    """Root group that imports a command's module only when the command is resolved."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted(name for name in _BY_NAME if _visible(name))

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        entry = _BY_NAME.get(cmd_name)
        if entry is None or not _visible(cmd_name):
            return None
        _, module, attr, _, _ = entry
        cmd: click.Command = getattr(importlib.import_module(module), attr)
        _add_footer(cmd)
        return cmd

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        # Click's default resolves every command to read its short help, which
        # would import the whole application. Read the table instead.
        rows = [
            (name, short)
            for name, _, _, short, hidden in _COMMANDS
            if not hidden and (_visible(name))
        ]
        limit = formatter.width - 6 - max(len(name) for name, _ in rows)
        with formatter.section("Commands"):
            formatter.write_dl(
                [(name, click.utils.make_default_short_help(short, limit)) for name, short in rows]
            )


def _print_agent_guide(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if not value or ctx.resilient_parsing:
        return
    click.echo(AGENT_GUIDE, nl=False)
    ctx.exit()


@click.group(cls=_LazyGroup, epilog=FOOTER)
@click.version_option(__version__, "-V", "--version", prog_name="cao")
@click.option(
    "--skill",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_print_agent_guide,
    help="Print the guide for AI agents (a SKILL.md) and exit.",
)
def cli() -> None:
    """CLI Agent Orchestrator."""


if __name__ == "__main__":
    cli()
