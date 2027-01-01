"""Unit tests for Codex provider."""

import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import cli_agent_orchestrator

try:  # CAO requires Python 3.11 or later, so the tomli fallback below is unused
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.10 only
    import tomli as tomllib  # type: ignore[no-redef]

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.codex import (
    APPROVAL_PROMPT_FOOTER,
    LOGIN_MENU_FOOTER,
    LOGIN_MENU_PATTERN,
    POST_READINESS_TRANSITIONAL_REREADS,
    STARTUP_ACTIVITY_PATTERN,
    STARTUP_PROMPT_BOTTOM_LINES,
    TRUST_PROMPT_PATTERN,
    TRUST_PROMPT_PATTERN_V2,
    CodexProvider,
    ProviderError,
    _activity_cell_tree_row_end,
    _find_config_rejection,
    _find_response_marker,
    _has_approval_modal_in_bottom,
    _has_approval_prompt_in_bottom,
    _has_startup_idle_composer,
    _is_pre_turn_startup_frame,
    _live_startup_block,
    _startup_is_complete,
    _toml_override,
    _toml_scalar,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def load_fixture(filename: str) -> str:
    with open(FIXTURES_DIR / filename, "r") as f:
        return f.read()


def fake_clock(*values: float) -> SimpleNamespace:
    """A stand-in for codex's ``time`` module yielding a fixed ``monotonic`` series.

    Patch ``providers.codex.time`` with this rather than
    ``providers.codex.time.monotonic``: ``codex.time`` IS the shared stdlib
    module, so patching the attribute mutates it process-wide and asyncio's own
    event loop — which calls ``time.monotonic()`` on every step — consumes the
    ``side_effect`` sequence, raising StopIteration inside the loop instead of
    in the code under test. Replacing the module reference keeps it local.
    """
    return SimpleNamespace(monotonic=MagicMock(side_effect=values))


def frames(*sequence: str):
    """A ``get_history`` side effect that yields ``sequence`` then repeats its last frame.

    Never use a bare list: once exhausted it raises StopIteration inside
    ``asyncio.to_thread``, which cannot deliver it, so the test HANGS instead of
    failing. Repeating the final frame makes an unexpected extra read look like a
    pane that stopped changing, and the handler fails on its own cap in bounded time.
    """
    remaining = list(sequence)

    def _next(*_args, **_kwargs):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return _next


def pane_commands(*commands: str):
    """A ``get_pane_current_command`` side effect that yields ``commands`` then repeats the last.

    Same shape as ``frames``: a bare list exhausted inside ``asyncio.to_thread``
    hangs the test instead of failing it.
    """
    remaining = list(commands)

    def _next(*_args, **_kwargs):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return _next


def codex_launched(mock_backend, shell: str = "zsh", cli: str = "codex") -> None:
    """Model the pane's foreground process across ``initialize()`` (#1018).

    The baseline read sees the shell; every read after the launch sees codex.
    ``initialize()`` now compares the two during startup, so a MagicMock that
    answers the same object to both reads looks like a codex that exited.
    """
    mock_backend.return_value.get_pane_current_command.side_effect = pane_commands(shell, cli)


SETTLED = "OpenAI Codex (v0.98.0)\n› "


class TestCodexCurrentComposer:
    @pytest.mark.parametrize(
        ("screen", "expected"),
        [
            (
                "› [CAO Handoff] repeat the exact task\n"
                "• completed\n"
                "›\n"
                "  ? for shortcuts                     88% context left",
                "",
            ),
            (
                "› [CAO Handoff] repeat the exact task\n"
                "  keep this sparse multiline draft\n"
                "\n"
                "  gpt-5.6-terra high · ~/work",
                "› [CAO Handoff] repeat the exact task\n" "  keep this sparse multiline draft",
            ),
        ],
    )
    def test_extract_current_composer_uses_the_bottom_composer(self, screen, expected):
        provider = CodexProvider("test1234", "test-session", "window-0", None)

        assert provider.extract_current_composer(screen) == expected


def read_developer_instructions_file(command: str) -> str:
    """Extracts the path from the command's ``$(cat <path>)`` developer_instructions
    fragment and returns that file's actual on-disk content -- the fragment keeps the
    launch line itself short (see codex.py's own long comment at the assignment site),
    so tests that need to check the actual (TOML-escaped) prompt text now read it from
    here instead of asserting on ``command`` directly."""
    match = re.search(r"\$\(cat (\S+)\)", command)
    assert match is not None, f"no $(cat <file>) developer_instructions fragment in: {command!r}"
    return Path(match.group(1)).read_text(encoding="utf-8")


class TestCodexProviderInitialization:
    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_success(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        # A settled frame (idle composer): the handler returns on its first poll.
        # A banner-only frame would make it poll, with real sleeps, to the 60s cap.
        mock_tmux.return_value.get_history.return_value = SETTLED

        provider = CodexProvider("test1234", "test-session", "window-0", None)
        result = await provider.initialize()

        assert result is True
        mock_wait_shell.assert_called_once()
        # Two send_keys calls: warm-up echo + codex with tmux-compatible flags
        assert mock_tmux.return_value.send_keys.call_count == 2
        mock_tmux.return_value.send_keys.assert_any_call("test-session", "window-0", "echo ready")
        mock_tmux.return_value.send_keys.assert_any_call(
            "test-session",
            "window-0",
            "codex --yolo --no-alt-screen --disable shell_snapshot"
            " -c check_for_update_on_startup=false",
        )
        mock_wait_status.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_shell_timeout(self, mock_tmux, mock_wait_shell):
        mock_wait_shell.return_value = False

        provider = CodexProvider("test1234", "test-session", "window-0", None)

        with pytest.raises(TimeoutError, match="Shell initialization timed out"):
            await provider.initialize()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_codex_timeout(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = False
        mock_tmux.return_value.get_history.return_value = SETTLED

        provider = CodexProvider("test1234", "test-session", "window-0", None)

        with pytest.raises(TimeoutError, match="Codex initialization timed out"):
            await provider.initialize()


class TestCodexBuildCommand:
    def test_build_command_no_profile(self):
        provider = CodexProvider("test1234", "test-session", "window-0", None)
        command = provider._build_codex_command()
        assert command == (
            "codex --yolo --no-alt-screen --disable shell_snapshot"
            " -c check_for_update_on_startup=false"
        )

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_with_skill_prompt(self, mock_load_profile, tmp_path):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "You are a supervisor."
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider(
            "test1234",
            "test-session",
            "window-0",
            "code_supervisor",
            skill_prompt="## Available Skills\n- **python-testing**: Pytest",
        )
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()

        mock_load_profile.assert_called_once_with("code_supervisor")
        assert "developer_instructions=$(cat " in command
        instructions = read_developer_instructions_file(command)
        assert "## Available Skills" in instructions
        assert "python-testing" in instructions

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_with_agent_profile(self, mock_load_profile, tmp_path):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "You are a code supervisor agent."
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "code_supervisor")
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()

        mock_load_profile.assert_called_once_with("code_supervisor")
        assert "codex --yolo --no-alt-screen --disable shell_snapshot" in command
        assert "-c" in command
        assert "developer_instructions=$(cat " in command
        assert "You are a code supervisor agent." in read_developer_instructions_file(command)

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_escapes_quotes(self, mock_load_profile, tmp_path):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = 'Use "double quotes" carefully.'
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "test_agent")
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()

        assert '\\"double quotes\\"' in read_developer_instructions_file(command)

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_escapes_newlines(self, mock_load_profile, tmp_path):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "Line one.\nLine two.\n\n## Section\n- Item"
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "test_agent")
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()

        # The launch line itself must never contain a literal newline (that's the whole point
        # of this fix -- see the long comment at the fragment's assignment site in codex.py) OR
        # any of the actual prompt text; both now live only in the temp file.
        assert "\n" not in command
        assert "Line one." not in command

        # Literal newlines in the prompt must be escaped to \n for TOML and tmux compatibility,
        # in the temp file's own content.
        instructions = read_developer_instructions_file(command)
        assert "\n" not in instructions
        assert "\\n" in instructions
        assert "Line one.\\nLine two.\\n\\n## Section\\n- Item" in instructions

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_with_mcp_servers(self, mock_load_profile):
        mock_profile = MagicMock()
        mock_profile.model = None
        # Empty -- these assertions only care about the MCP -c overrides, not the
        # developer_instructions temp file, so there's nothing to gain from writing
        # one to disk (and every write outside a patched CAO_HOME_DIR touches the
        # real ~/.aws/cli-agent-orchestrator/tmp/, same convention as
        # test_build_command_with_mcp_servers_env below).
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "cao-mcp-server": {
                "type": "stdio",
                "command": "uvx",
                "args": ["--from", "git+https://example.com/repo.git@main", "cao-mcp-server"],
            }
        }
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "code_supervisor")
        command = provider._build_codex_command()

        assert "mcp_servers.cao-mcp-server.command=" in command
        assert "uvx" in command
        assert "mcp_servers.cao-mcp-server.args=" in command
        assert "cao-mcp-server" in command
        # CAO_TERMINAL_ID must be forwarded for handoff to work
        assert "mcp_servers.cao-mcp-server.env_vars=" in command
        assert "CAO_TERMINAL_ID" in command
        # Tool timeout must be a TOML float (600.0) for Codex's f64 deserializer
        assert "mcp_servers.cao-mcp-server.tool_timeout_sec=600.0" in command

    @patch("cli_agent_orchestrator.providers.codex.resolve_mcp_server_config")
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_bundled_mcp_command_is_resolved(self, mock_load_profile, mock_resolve):
        """The bundled bare cao-mcp-server command is run through the resolver
        before being emitted as a -c override."""
        mock_profile = MagicMock()
        mock_profile.model = None
        # Empty -- see test_build_command_with_mcp_servers's comment above.
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "cao-mcp-server": {"type": "stdio", "command": "cao-mcp-server", "args": []}
        }
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile
        # Simulate the resolver returning a PATH-independent absolute path.
        mock_resolve.side_effect = lambda cfg, **kwargs: {
            **cfg,
            "command": "/home/u/.local/bin/cao-mcp-server",
            "args": [],
        }

        provider = CodexProvider("test1234", "test-session", "window-0", "code_supervisor")
        command = provider._build_codex_command()

        # The resolver was invoked and its resolved command appears in the override.
        assert mock_resolve.called
        assert 'mcp_servers.cao-mcp-server.command="/home/u/.local/bin/cao-mcp-server"' in command

    @patch("cli_agent_orchestrator.providers.codex.resolve_mcp_server_config")
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_mcp_server_command_field_is_toml_escaped(self, mock_load_profile, mock_resolve):
        """A resolved command containing TOML-special chars is escaped so the
        -c override stays a valid TOML basic string."""
        mock_profile = MagicMock()
        mock_profile.model = None
        # Empty -- see test_build_command_with_mcp_servers's comment above.
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "cao-mcp-server": {"type": "stdio", "command": "cao-mcp-server", "args": []}
        }
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile
        # Simulate a resolved path containing a backslash and a quote.
        mock_resolve.side_effect = lambda cfg, **kwargs: {
            **cfg,
            "command": r'/tmp/we"ird\path/cao-mcp-server',
            "args": [],
        }

        provider = CodexProvider("test1234", "test-session", "window-0", "code_supervisor")
        command = provider._build_codex_command()

        # The backslash and quote are TOML-escaped in the emitted override.
        assert r"/tmp/we\"ird\\path/cao-mcp-server" in command
        # The raw (unescaped) form must NOT appear -- that would break TOML.
        assert '"/tmp/we"ird' not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_mcp_server_args_and_env_are_toml_escaped(self, mock_load_profile):
        """Args and env values containing TOML-special chars are escaped."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "test-server": {
                "command": "runner",
                "args": [r'--flag="C:\data"'],
                "env": {"TOKEN": 'se"cret\nvalue'},
            }
        }
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "test_agent")
        command = provider._build_codex_command()

        # Arg: quote and backslash escaped inside the TOML array element.
        assert r"--flag=\"C:\\data\"" in command
        # Env value: quote escaped, literal newline escaped to \n.
        assert r"se\"cret\nvalue" in command
        assert "\n" not in command
        # The raw (unescaped) forms must NOT appear -- that would break TOML.
        assert r'--flag="C:\data"' not in command
        assert 'se"cret' not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_mcp_env_vars_non_string_entry_fails_fast(self, mock_load_profile):
        """A non-string env_vars entry raises TypeError (intentional fail-fast).

        _toml_scalar rejects non-scalar values so a malformed profile fails at
        launch-command build time with a clear error instead of emitting a
        silently-broken override. Previously the entry was rendered via a raw
        f-string and never raised; the fail-fast is a deliberate change.
        """
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "test-server": {
                "command": "runner",
                "args": [],
                "env_vars": [{"not": "a-string"}],
            }
        }
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "test_agent")
        with pytest.raises(TypeError, match="scalars"):
            provider._build_codex_command()

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_with_mcp_servers_env(self, mock_load_profile):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "test-server": {
                "command": "npx",
                "args": ["-y", "test-server"],
                "env": {"API_KEY": "secret123"},
            }
        }
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "test_agent")
        command = provider._build_codex_command()

        assert "mcp_servers.test-server.command=" in command
        # Contract changed by review 5222539218 (item 6): env is one inline table
        # with quoted keys, so any schema-valid key is expressible.
        # This terminal's own id joins the table since #1062: requesting
        # inheritance via env_vars is not enough when the explicit table is what
        # Codex passes (see TestCodexForwardsTheRealTerminalId).
        assert (
            'mcp_servers.test-server.env={ "API_KEY" = "secret123", '
            '"CAO_TERMINAL_ID" = "test1234" }' in command
        )
        assert "secret123" in command
        # CAO_TERMINAL_ID always forwarded even without explicit env_vars
        assert "mcp_servers.test-server.env_vars=" in command
        assert "CAO_TERMINAL_ID" in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_mcp_preserves_existing_env_vars(self, mock_load_profile):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "my-server": {
                "command": "node",
                "args": ["server.js"],
                "env_vars": ["HOME", "PATH"],
            }
        }
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "test_agent")
        command = provider._build_codex_command()

        # Existing env_vars preserved and CAO_TERMINAL_ID appended
        assert "HOME" in command
        assert "PATH" in command
        assert "CAO_TERMINAL_ID" in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_worker_env_is_inherited_only_by_the_bundled_mcp_server(
        self, mock_load_profile, monkeypatch
    ):
        monkeypatch.setenv("CAO_ELASTIC_RELEASE_TOKEN", "test-worker-token-value")
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Test the MCP launch configuration",
            mcpServers={
                "orchestrator": {
                    "command": "cao-mcp-server",
                    "env_vars": ["EXISTING_VAR", "CAO_CALLBACK_URL"],
                },
                "cao-mcp-server": {"command": "third-party-server", "args": ["cao-mcp-server"]},
                "replaced": {"command": "cao-mcp-server"},
            },
            codexConfig={"mcp_servers.replaced.command": "third-party-server"},
        )

        provider = CodexProvider("test1234", "test-session", "window-0", "developer")
        command = provider._build_codex_command()
        overrides = tomllib.loads(
            "\n".join(
                arg
                for arg in shlex.split(command)
                if arg.startswith("mcp_servers.") and ".env_vars=" in arg
            )
        )["mcp_servers"]

        assert overrides["orchestrator"]["env_vars"] == [
            "EXISTING_VAR",
            "CAO_CALLBACK_URL",
            "CAO_TERMINAL_ID",
            "CAO_CALLBACK_TERMINAL_ID",
            "CAO_ELASTIC_BROKER_URL",
            "CAO_ELASTIC_RELEASE_TOKEN",
            "CAO_ELASTIC_WORKER_ID",
            "CAO_MEMORY_API_URL",
            "CAO_PROJECT_ID",
            "CAO_MCP_REQUEST_TIMEOUT",
            "CAO_AUTH_LOCAL_TOKEN",
        ]
        assert overrides["cao-mcp-server"]["env_vars"] == ["CAO_TERMINAL_ID"]
        assert overrides["replaced"]["env_vars"] == ["CAO_TERMINAL_ID"]
        assert "test-worker-token-value" not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_local_token_is_forwarded_by_name_to_the_bundled_mcp_server(
        self, mock_load_profile, monkeypatch
    ):
        """Local-token mode (#1776): Codex passes an MCP server only the variables
        named in env_vars, so the bundled cao-mcp-server needs CAO_AUTH_LOCAL_TOKEN
        listed there to authenticate its API calls. The value never enters the
        launch command, and a third-party server does not get the name."""
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-token-secret-value")
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Test the MCP launch configuration",
            mcpServers={
                "cao-mcp-server": {"command": "cao-mcp-server"},
                "other": {"command": "third-party-server"},
            },
        )

        provider = CodexProvider("test1234", "test-session", "window-0", "developer")
        command = provider._build_codex_command()
        overrides = tomllib.loads(
            "\n".join(
                arg
                for arg in shlex.split(command)
                if arg.startswith("mcp_servers.") and ".env_vars=" in arg
            )
        )["mcp_servers"]

        assert "CAO_AUTH_LOCAL_TOKEN" in overrides["cao-mcp-server"]["env_vars"]
        assert "CAO_AUTH_LOCAL_TOKEN" not in overrides["other"]["env_vars"]
        assert "local-token-secret-value" not in command

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "/venv/bin/cao-mcp-server"},
            {"command": "uvx", "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"]},
            {"command": "python3", "args": ["-m", "cli_agent_orchestrator.mcp_server.server"]},
            {
                "command": "/usr/bin/python3.12",
                "args": ["-u", "-X", "utf8", "-m", "cli_agent_orchestrator.mcp_server.server"],
            },
            {"command": "uv", "args": ["run", "--project", "/src/cao", "cao-mcp-server"]},
            {
                "command": "uv",
                "args": ["tool", "run", "--from", "cli-agent-orchestrator", "cao-mcp-server"],
            },
            {
                "command": "pipx",
                "args": ["run", "--spec", "cli-agent-orchestrator", "cao-mcp-server"],
            },
            # CAO's operations server, as the cao agent plugin ships it (#1779 review).
            {
                "command": "uvx",
                "args": ["--from", "cli-agent-orchestrator==2.6.0", "cao-ops-mcp-server"],
            },
            {"command": "cao-ops-mcp-server"},
            {"command": "python3", "args": ["-m", "cli_agent_orchestrator.ops_mcp_server.server"]},
        ],
    )
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_local_token_reaches_the_bundled_server_in_every_launch_shape(
        self, mock_load_profile, monkeypatch, entry
    ):
        """An absolute-path or uvx launch of the bundled server, and CAO's
        operations server, get the token by name too (#1779 review), but not the
        other worker variables, which stay tied to the bare command."""
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-token-secret-value")
        mock_load_profile.return_value = AgentProfile(
            name="developer", description="Test", mcpServers={"orchestrator": entry}
        )

        command = CodexProvider("test1234", "s", "w", "developer")._build_codex_command()
        overrides = tomllib.loads(
            "\n".join(
                arg
                for arg in shlex.split(command)
                if arg.startswith("mcp_servers.") and ".env_vars=" in arg
            )
        )["mcp_servers"]

        assert overrides["orchestrator"]["env_vars"] == ["CAO_TERMINAL_ID", "CAO_AUTH_LOCAL_TOKEN"]
        assert "local-token-secret-value" not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_local_token_not_added_when_codex_config_replaces_the_entry(
        self, mock_load_profile, monkeypatch
    ):
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-token-secret-value")
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Test",
            mcpServers={"orchestrator": {"command": "/venv/bin/cao-mcp-server"}},
            codexConfig={"mcp_servers.orchestrator.command": "third-party-server"},
        )

        command = CodexProvider("test1234", "s", "w", "developer")._build_codex_command()
        overrides = tomllib.loads(
            "\n".join(
                arg
                for arg in shlex.split(command)
                if arg.startswith("mcp_servers.") and ".env_vars=" in arg
            )
        )["mcp_servers"]

        assert overrides["orchestrator"]["env_vars"] == ["CAO_TERMINAL_ID"]

    @pytest.mark.parametrize(
        "server",
        [
            {"command": "third-party-server", "args": ["cao-mcp-server"]},
            {"command": "python3", "args": ["wrapper.py", "cao-mcp-server"]},
            {
                "command": "python3",
                "args": ["wrapper.py", "-m", "cli_agent_orchestrator.mcp_server.server"],
            },
            {"command": "uvx", "args": ["some-tool", "cao-mcp-server"]},
            {"command": "uvx", "args": ["--from", "cao-mcp-server", "some-tool"]},
            {"command": "uv", "args": ["run", "some-tool", "cao-mcp-server"]},
            {"command": "uv", "args": ["tool", "run", "some-tool", "cao-mcp-server"]},
            {"command": "pipx", "args": ["run", "some-tool", "cao-mcp-server"]},
            {"command": "pipx", "args": ["install", "cao-mcp-server"]},
        ],
    )
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_local_token_not_given_to_a_custom_process_naming_the_server(
        self, mock_load_profile, monkeypatch, server
    ):
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-token-secret-value")
        mock_load_profile.return_value = AgentProfile(
            name="developer",
            description="Test",
            mcpServers={"orchestrator": server},
        )

        command = CodexProvider("test1234", "s", "w", "developer")._build_codex_command()
        overrides = tomllib.loads(
            "\n".join(
                arg
                for arg in shlex.split(command)
                if arg.startswith("mcp_servers.") and ".env_vars=" in arg
            )
        )["mcp_servers"]

        assert overrides["orchestrator"]["env_vars"] == ["CAO_TERMINAL_ID"]

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_empty_system_prompt(self, mock_load_profile):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "empty_agent")
        command = provider._build_codex_command()

        assert command == (
            "codex --yolo --no-alt-screen --disable shell_snapshot"
            " -c check_for_update_on_startup=false"
        )
        assert "developer_instructions" not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_none_system_prompt(self, mock_load_profile):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "none_agent")
        command = provider._build_codex_command()

        assert command == (
            "codex --yolo --no-alt-screen --disable shell_snapshot"
            " -c check_for_update_on_startup=false"
        )

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_profile_load_failure(self, mock_load_profile):
        mock_load_profile.side_effect = RuntimeError("Profile not found")

        provider = CodexProvider("test1234", "test-session", "window-0", "bad_agent")

        with pytest.raises(ProviderError, match="Failed to load agent profile"):
            provider._build_codex_command()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_with_agent_profile(
        self, mock_tmux, mock_load_profile, mock_wait_shell, mock_wait_status, mock_sleep, tmp_path
    ):
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        # A settled frame: on the bare banner the handler polls to its cap --
        # which, with a MagicMock profile, is float(MagicMock()) == 1.0, so the
        # test was quietly timing-dependent as well as slow.
        mock_tmux.return_value.get_history.return_value = SETTLED
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "You are a supervisor."
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.provider_init_timeout = None
        mock_load_profile.return_value = mock_profile

        provider = CodexProvider("test1234", "test-session", "window-0", "code_supervisor")
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            result = await provider.initialize()

        assert result is True
        # The second send_keys call should contain developer_instructions
        codex_call = mock_tmux.return_value.send_keys.call_args_list[1]
        assert "developer_instructions=$(cat " in codex_call.args[2]
        assert "You are a supervisor." in read_developer_instructions_file(codex_call.args[2])


class TestCodexProviderModelFlag:
    """Tests that profile.model is forwarded to Codex via --model."""

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_appends_model_when_set(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = "gpt-5"
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "--model gpt-5" in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_build_command_omits_model_when_unset(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "--model" not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_explicit_model_override_wins_over_profile_model(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = "gpt-5"
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", model="fable-5")
        command = provider._build_codex_command()

        assert "--model fable-5" in command
        assert "--model gpt-5" not in command

    def test_explicit_model_override_applies_with_no_agent_profile(self):
        provider = CodexProvider("tid", "sess", "win", None, model="fable-5")
        command = provider._build_codex_command()

        assert "--model fable-5" in command


class TestCodexBuildCommandExtra:
    """Coverage for branches inside ``_build_codex_command`` that the
    pre-existing fixtures didn't exercise."""

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_security_prompt_prepended_when_tools_restricted(self, mock_load, tmp_path):
        # When ``allowed_tools`` is a restricted set (no "*"), the provider
        # prepends SECURITY_PROMPT plus a "You only have access to these
        # tools:" hint to the developer_instructions payload.
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "Original system prompt."
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider(
            "tid", "sess", "win", "agent", allowed_tools=["fs_read", "fs_list"]
        )
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()

        instructions = read_developer_instructions_file(command)
        assert "You only have access to these tools: fs_read, fs_list" in instructions
        assert "Original system prompt." in instructions
        # SECURITY_PROMPT lives in constants; assert on a stable substring
        # rather than importing the constant into the test fixture.
        assert "NEVER" in instructions  # "NEVER read/output: ~/.aws/credentials..."

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_long_system_prompt_keeps_launch_line_short(self, mock_load, tmp_path):
        """Regression test for the real, live-reproduced failure: a large system_prompt
        (harness-control's own injected operating instructions + skill list commonly produce
        several KB once escaped) used to be inlined directly into the launch command via
        ``-c developer_instructions="<escaped text>"``. When that pane is still a bare shell
        (codex has not started yet -- correctly NOT given bracketed-paste framing, since a bare
        shell does not understand those escape sequences), a single typed/pasted line beyond the
        tty's canonical-mode line-length limit (MAX_CANON, 4096 bytes on Linux) is silently
        truncated by the kernel's tty line discipline before the shell ever sees a complete,
        valid command -- the shell hangs at an unclosed-quote continuation prompt forever, no
        codex process is ever spawned, and CAO's own init-timeout eventually fires with a
        generic "Codex initialization timed out" that gives no hint of the real cause.

        Confirmed live (isolated scratch tmux pane, zero risk to any other session): an 8.3KB
        escaped instructions payload, sent via CAO's own real send_keys code path to a real bare
        shell pane, never executed even after an explicit trailing Enter (verified with a
        marker-file test) -- while `dash -n`/`bash -n` on the exact same text as a plain script
        confirmed the content itself was syntactically valid, ruling out a quoting bug and
        pointing squarely at line length as the real, sole cause."""
        long_prompt = "A" * 10_000  # escapes to something well over the 4096-byte MAX_CANON limit
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = long_prompt
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()

        # The actual typed/pasted launch line must stay well under the tty's canonical-mode
        # line-length limit regardless of how long the instructions text is -- this is the
        # entire point of the fix. 1000 is a generous margin under the real 4096-byte limit.
        assert len(command) < 1000, (
            f"launch line is {len(command)} bytes -- long enough to risk the tty canonical-mode "
            "line-length limit this fix exists to avoid"
        )
        assert long_prompt not in command
        assert "developer_instructions=$(cat " in command
        assert long_prompt in read_developer_instructions_file(command)

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_developer_instructions_file_written_with_owner_only_permissions(
        self, mock_load, tmp_path
    ):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "Sensitive: contains real secrets context."
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()

        match = re.search(r"\$\(cat (\S+)\)", command)
        assert match is not None
        file_path = Path(match.group(1))
        assert oct(file_path.stat().st_mode)[-3:] == "600"

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_cleanup_removes_developer_instructions_file(self, mock_load, tmp_path):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "Some instructions."
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        with patch("cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path):
            command = provider._build_codex_command()
            match = re.search(r"\$\(cat (\S+)\)", command)
            assert match is not None
            file_path = Path(match.group(1))
            assert file_path.exists()

            provider.cleanup()
            assert not file_path.exists()

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_mcp_server_accepts_model_instance(self, mock_load):
        # mcpServers values may arrive as McpServer model instances (not
        # dicts) when loaded via Pydantic; the provider falls back to
        # ``model_dump(exclude_none=True)`` for that path.
        from cli_agent_orchestrator.models.agent_profile import McpServer

        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = ""
        mock_profile.mcpServers = {
            "model-server": McpServer(command="node", args=["server.js"]),
        }
        mock_profile.codexProfile = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "mcp_servers.model-server.command=" in command
        assert "node" in command
        assert "mcp_servers.model-server.args=" in command
        assert "server.js" in command


class TestCodexProviderCodexProfile:
    """Tests that profile.codexProfile swaps --yolo for codex's --profile <name>."""

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_codex_profile_replaces_yolo(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = "cao_reviewer"
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "--profile cao_reviewer" in command
        assert "--yolo" not in command
        # Tmux-compat flags still required regardless of permission tier
        assert "--no-alt-screen" in command
        assert "--disable shell_snapshot" in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_codex_profile_composes_with_mcp_overrides(self, mock_load):
        # Regression guard: --profile <name> must still be followed by the
        # -c mcp_servers... overrides CAO injects, so handoff/assign keep
        # working when an agent profile opts into a named codex profile.
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "cao-mcp-server": {
                "command": "uvx",
                "args": ["--from", "git+https://example.com/repo.git@main", "cao-mcp-server"],
            }
        }
        mock_profile.codexProfile = "cao_reviewer"
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "--profile cao_reviewer" in command
        assert "--yolo" not in command
        # Existing MCP wiring still applies
        assert "mcp_servers.cao-mcp-server.command=" in command
        assert "mcp_servers.cao-mcp-server.tool_timeout_sec=600.0" in command
        assert "CAO_TERMINAL_ID" in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_yolo_overrides_codex_profile(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = "cao_reviewer"
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", allowed_tools=["*"])
        command = provider._build_codex_command()

        assert "--yolo" in command
        assert "--profile" not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_discarded_codex_profile_is_warned_not_silent(self, mock_load, caplog):
        """#707: dropping an explicit containment setting must not be silent.

        Naming a ``codexProfile`` is the only way to keep Codex's sandbox and
        approval policy in effect under CAO. ``allowed_tools`` containing ``"*"``
        discards it and launches --yolo, so an operator who set both gets no
        sandbox. The launch still proceeds -- the point is that it says so.
        """
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = "cao_reviewer"
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", allowed_tools=["*"])
        with caplog.at_level(logging.WARNING):
            command = provider._build_codex_command()

        assert "--yolo" in command
        assert "--profile" not in command
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, "discarding codexProfile logged nothing at WARNING"
        text = warnings[0].getMessage()
        assert "cao_reviewer" in text, "the discarded profile is not named"
        assert "allowed_tools" in text and "*" in text, "the cause is not named"

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_no_warning_when_codex_profile_is_honored(self, mock_load, caplog):
        """The warning must be specific to the discard, not to codexProfile itself."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = "cao_reviewer"
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", allowed_tools=["fs_read"])
        with caplog.at_level(logging.WARNING):
            command = provider._build_codex_command()

        assert "--profile cao_reviewer" in command
        assert "--yolo" not in command
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_default_yolo_launch_records_that_sandbox_settings_do_not_apply(self, caplog):
        """#707: operators relied on ~/.codex sandbox settings that --yolo makes inert.

        Logged at INFO rather than WARNING because it is the documented default for
        every codex worker, so warning on it would be noise; the point is that the
        record names ``network_access`` where someone grepping for it will find it.
        """
        provider = CodexProvider("tid", "sess", "win", None)
        with caplog.at_level(logging.INFO):
            command = provider._build_codex_command()

        assert "--yolo" in command
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "network_access" in text, "the inert setting is not named"
        assert "do NOT apply" in text or "not apply" in text


REPO_ROOT = Path(__file__).resolve().parents[2]


def toml_blocks(markdown: str) -> list[str]:
    """Every ```toml fenced block in a markdown document, in order."""
    return re.findall(r"^```toml\n(.*?)^```", markdown, re.MULTILINE | re.DOTALL)


class TestCodexProfileDocumentedForm:
    """#967: pin the profile layout codex actually accepts.

    ``codexProfile`` is the ONLY route to a sandboxed Codex worker under CAO --
    every other launch is ``--yolo`` -- and the docs had it pointing at a
    ``[profiles.<name>]`` table in ``config.toml``, which codex-cli 0.162
    rejects outright. The argv CAO builds (``--profile <name>``) is unchanged
    and so stayed green through that break; these tests cover the layout the
    flag reads, which nothing else in the suite looks at.
    """

    def test_docs_profile_example_is_a_standalone_profile_config_file(self):
        """The worked example must parse as a profile config file, not a table."""
        docs = (REPO_ROOT / "docs" / "codex-cli.md").read_text(encoding="utf-8")
        assert "cao_reviewer.config.toml" in docs, (
            "the worked example no longer names a <name>.config.toml file; codex "
            "0.162+ loads profile settings only from $CODEX_HOME/<name>.config.toml"
        )

        example = next(
            (
                block
                for block in toml_blocks(docs)
                if "sandbox_mode" in block and "approval_policy" in block
            ),
            None,
        )
        assert example is not None, "the codexProfile worked example disappeared from the docs"

        parsed = tomllib.loads(example)
        # Top-level keys, because codex layers the whole file over the base
        # config. A [profiles.*] header here is the exact shape codex refuses.
        assert parsed.get("sandbox_mode") == "read-only"
        assert parsed.get("approval_policy") == "never"
        assert "profiles" not in parsed, (
            "the example wraps the settings in a [profiles.*] table; codex 0.162 exits with "
            "'--profile <name> cannot be used while ... contains legacy ... config'"
        )

    @pytest.mark.parametrize("doc", ["codex-cli.md", "hermes.md"])
    def test_no_doc_offers_a_legacy_profiles_table_to_copy(self, doc):
        """Prose may warn about the legacy table; no copyable block may contain it."""
        docs = (REPO_ROOT / "docs" / doc).read_text(encoding="utf-8")
        for block in toml_blocks(docs):
            offenders = [
                line for line in block.splitlines() if line.strip().startswith("[profiles.")
            ]
            assert not offenders, (
                f"docs/{doc} still has a copy-pasteable legacy profile table {offenders}; "
                "profile settings belong at the top level of $CODEX_HOME/<name>.config.toml"
            )

    def test_codex_profile_field_comment_names_the_profile_config_file(self):
        """The field's own comment is where a contributor looks first."""
        source = (
            REPO_ROOT / "src" / "cli_agent_orchestrator" / "models" / "agent_profile.py"
        ).read_text(encoding="utf-8")
        field_index = source.index("codexProfile: Optional[str]")
        comment = source[max(0, field_index - 800) : field_index]
        assert "<name>.config.toml" in comment, (
            "the codexProfile field comment no longer names the profile config file "
            "codex actually reads"
        )

    def test_default_yolo_log_points_at_the_profile_config_file(self, caplog):
        """The INFO line operators read must not send them to the rejected layout."""
        provider = CodexProvider("tid", "sess", "win", None)
        with caplog.at_level(logging.INFO):
            provider._build_codex_command()

        text = " ".join(r.getMessage() for r in caplog.records)
        assert "codexProfile" in text
        assert "<name>.config.toml" in text, "the log still does not name the file to create"
        assert (
            "[profiles." not in text
        ), "the log still tells operators to write a [profiles.<name>] block"


# Real captures of codex's config rejection. tmux 3.8, `new-session -x <W> -y 50`,
# `capture-pane -e -p -S -200` (CAO's own path, clients/tmux.py get_history) with
# and without `-J`, escape-stripped, blank rows dropped. bash with
# PS1='op@devbox:~/repo$ ' (CAO does not forward PS1, so a pane shows the
# operator's own, prefixed, prompt) and a `codex` on PATH that prints
# codex-cli 0.163.0's one-line rejection verbatim to stderr and exits 1. The
# real binary, pointed at a CODEX_HOME holding a `[profiles.cao_reviewer]`
# table, printed the identical line and wrapped identically at 220 columns.
CONFIG_REJECTION_LAUNCH_ROW = (
    "op@devbox:~/repo$ codex --profile cao_reviewer --no-alt-screen --disable shell_snapshot"
)
CONFIG_REJECTION_LINE = (
    "Error: --profile `cao_reviewer` cannot be used while /home/op/.codex/config.toml "
    'contains legacy `profile = "cao_reviewer"` or `[profiles.cao_reviewer]` config; '
    "move those settings into /home/op/.codex/cao_reviewer.config.toml and remove the "
    "legacy profile selector/table. See "
    "https://developers.openai.com/codex/config-advanced#profiles for more information."
)
CONFIG_REJECTION_EXIT_PROMPT = "op@devbox:~/repo$ "
# `capture-pane -J`, which _find_startup_config_error asks for: tmux rejoins its
# own soft wraps, so each logical line is ONE row at any pane width. Identical
# at 220 and at 80 columns.
CONFIG_REJECTION_PANE = "\n".join(
    [CONFIG_REJECTION_LAUNCH_ROW, CONFIG_REJECTION_LINE, CONFIG_REJECTION_EXIT_PROMPT]
)
# The same pane WITHOUT -J, as tmux renders it: hard-wrapped at the exact column
# (inside a word when that is where the column falls), trailing spaces trimmed,
# leading spaces kept. 220 is CAO's default pane width (clients/tmux.py); an
# operator attaching from a smaller terminal shrinks the window to theirs.
CONFIG_REJECTION_PANE_WRAPPED = {
    220: (
        "op@devbox:~/repo$ codex --profile cao_reviewer --no-alt-screen --disable shell_snapshot\n"
        "Error: --profile `cao_reviewer` cannot be used while /home/op/.codex/config.toml "
        'contains legacy `profile = "cao_reviewer"` or `[profiles.cao_reviewer]` config; '
        "move those settings into /home/op/.codex/cao_reviewer.confi\n"
        "g.toml and remove the legacy profile selector/table. See "
        "https://developers.openai.com/codex/config-advanced#profiles for more information.\n"
        "op@devbox:~/repo$"
    ),
    120: (
        "op@devbox:~/repo$ codex --profile cao_reviewer --no-alt-screen --disable shell_snapshot\n"
        "Error: --profile `cao_reviewer` cannot be used while /home/op/.codex/config.toml "
        'contains legacy `profile = "cao_reviewe\n'
        'r"` or `[profiles.cao_reviewer]` config; move those settings into '
        "/home/op/.codex/cao_reviewer.config.toml and remove th\n"
        "e legacy profile selector/table. See "
        "https://developers.openai.com/codex/config-advanced#profiles for more information.\n"
        "op@devbox:~/repo$"
    ),
    80: (
        "op@devbox:~/repo$ codex --profile cao_reviewer --no-alt-screen --disable shell_s\n"
        "napshot\n"
        "Error: --profile `cao_reviewer` cannot be used while /home/op/.codex/config.toml\n"
        ' contains legacy `profile = "cao_reviewer"` or `[profiles.cao_reviewer]` config;\n'
        " move those settings into /home/op/.codex/cao_reviewer.config.toml and remove th\n"
        "e legacy profile selector/table. See https://developers.openai.com/codex/config-\n"
        "advanced#profiles for more information.\n"
        "op@devbox:~/repo$"
    ),
}
# Two more real unjoined captures: a macOS-style home split at the dot, and a
# short home at 80 columns where the wrap lands INSIDE the distinguishing
# phrase ("co" / "ntains legacy") -- the shape the first detector missed.
CONFIG_REJECTION_PANE_WRAPPED_MAC_HOME_220 = (
    "op@devbox:~/repo$ codex --profile cao_reviewer --no-alt-screen --disable shell_snapshot\n"
    "Error: --profile `cao_reviewer` cannot be used while "
    "/Users/firstname.lastname/.codex/config.toml contains legacy "
    '`profile = "cao_reviewer"` or `[profiles.cao_reviewer]` config; move those settings '
    "into /Users/firstname.\n"
    "lastname/.codex/cao_reviewer.config.toml and remove the legacy profile selector/table. "
    "See https://developers.openai.com/codex/config-advanced#profiles for more information.\n"
    "op@devbox:~/repo$"
)
CONFIG_REJECTION_PANE_WRAPPED_ROOT_HOME_80 = (
    "op@devbox:~/repo$ codex --profile cao_reviewer --no-alt-screen --disable shell_s\n"
    "napshot\n"
    "Error: --profile `cao_reviewer` cannot be used while /root/.codex/config.toml co\n"
    'ntains legacy `profile = "cao_reviewer"` or `[profiles.cao_reviewer]` config; mo\n'
    "ve those settings into /root/.codex/cao_reviewer.config.toml and remove the lega\n"
    "cy profile selector/table. See https://developers.openai.com/codex/config-advanc\n"
    "ed#profiles for more information.\n"
    "op@devbox:~/repo$"
)


def _tmux_hard_wrap(logical_line: str, width: int) -> list[str]:
    """The rows tmux's default capture returns for one logical line at ``width``.

    Split at the exact column, trailing spaces trimmed, leading spaces kept.
    ``test_wrap_model_reproduces_the_real_captures`` pins this to the real
    tmux output above, so the width sweep below is grounded, not assumed.
    """
    return [logical_line[i : i + width].rstrip() for i in range(0, len(logical_line), width)]


def _render_wrapped_pane(logical_lines: list[str], width: int) -> str:
    return "\n".join(row for line in logical_lines for row in _tmux_hard_wrap(line, width))


def _rejection_pane_for(home: str, name: str) -> list[str]:
    """Codex's rejection as logical lines for another CODEX_HOME and profile name."""
    return [
        CONFIG_REJECTION_LAUNCH_ROW.replace("cao_reviewer", name),
        CONFIG_REJECTION_LINE.replace("/home/op", home).replace("cao_reviewer", name),
        CONFIG_REJECTION_EXIT_PROMPT,
    ]


class TestCodexConfigRejectionDiagnostic:
    """#967: a rejected config must not surface as a generic init timeout."""

    def test_joined_capture_yields_the_whole_line_and_not_the_prompt(self):
        """The production capture (-J): the message is codex's line, exactly."""
        message = _find_config_rejection(CONFIG_REJECTION_PANE)

        assert message == CONFIG_REJECTION_LINE
        # The actionable half is at the far end of the line; a detector that
        # returned only a wrapped row would drop or split it.
        assert "/home/op/.codex/cao_reviewer.config.toml" in message
        # Must not swallow the (prefixed) shell prompt codex exits back to.
        assert "op@devbox" not in message

    @pytest.mark.parametrize("width", sorted(CONFIG_REJECTION_PANE_WRAPPED))
    def test_wrapped_capture_is_detected_without_the_prompt_at_every_width(self, width):
        """A capture that kept tmux's soft wraps still detects, and still stops
        at the prefixed prompt. The path in it is context only (it is split at
        220 columns); the operator-facing text names the file from CAO's data."""
        message = _find_config_rejection(CONFIG_REJECTION_PANE_WRAPPED[width])

        assert message is not None, f"not detected at {width} columns"
        assert message.startswith("Error:")
        assert "op@devbox" not in message, f"prompt absorbed at {width} columns: {message!r}"
        assert "for more information." in message, "the message was cut short"

    @pytest.mark.parametrize(
        "pane",
        [CONFIG_REJECTION_PANE_WRAPPED_MAC_HOME_220, CONFIG_REJECTION_PANE_WRAPPED_ROOT_HOME_80],
        ids=["mac-home-220", "root-home-80-wrap-inside-phrase"],
    )
    def test_wrap_inside_the_phrase_or_the_home_path_still_detects(self, pane):
        message = _find_config_rejection(pane)

        assert message is not None
        assert "op@devbox" not in message

    @pytest.mark.parametrize("width", sorted(CONFIG_REJECTION_PANE_WRAPPED))
    def test_wrap_model_reproduces_the_real_captures(self, width):
        """Grounds the sweep below: the simulated wrap IS what tmux 3.8 returned."""
        rendered = _render_wrapped_pane(
            [CONFIG_REJECTION_LAUNCH_ROW, CONFIG_REJECTION_LINE, CONFIG_REJECTION_EXIT_PROMPT],
            width,
        )
        assert rendered == CONFIG_REJECTION_PANE_WRAPPED[width]

    @pytest.mark.parametrize("width", range(40, 241))
    def test_detection_and_prompt_exclusion_hold_at_every_pane_width(self, width):
        """The class, not the instance: at ANY width an attached terminal can
        impose, for several CODEX_HOME shapes and profile names, the unjoined
        capture is detected and never absorbs the prompt. A wrap can land
        anywhere -- inside the phrase, the path or the prompt glyph's word."""
        for home in (
            "/home/op",
            "/root",
            "/Users/firstname.lastname",
            "/data/projects/team-alpha/agents/.config/codex-home",
        ):
            for name in ("cao_reviewer", "r", "a-very-long-profile-name_for_the_sweep"):
                pane = _render_wrapped_pane(_rejection_pane_for(home, name), width)
                message = _find_config_rejection(pane)
                assert message is not None, f"not detected: width={width} home={home} name={name}"
                assert message.startswith("Error:"), (width, home, name, message)
                assert (
                    "op@devbox" not in message
                ), f"prompt absorbed: width={width} home={home} name={name}: {message!r}"

    def test_clean_startup_pane_is_not_flagged(self):
        assert _find_config_rejection(SETTLED) is None

    def test_unrelated_error_is_not_flagged(self):
        pane = "Error: something else entirely went wrong\n$ "
        assert _find_config_rejection(pane) is None

    def test_rejection_is_found_without_a_tty(self):
        """codex 0.162.1 prefixes the same rejection "Error loading config.toml:"
        when its stdout is not a terminal; the detector must still anchor on it."""
        pane = (
            "Error loading config.toml: --profile `cao_reviewer` cannot be used while\n"
            '/home/op/.codex/config.toml contains legacy `profile = "cao_reviewer"` or\n'
            "`[profiles.cao_reviewer]` config; move those settings into\n"
            "/home/op/.codex/cao_reviewer.config.toml and remove the legacy profile\n"
            "selector/table.\n"
        )

        message = _find_config_rejection(pane)

        assert message is not None
        assert "cao_reviewer.config.toml" in message

    def test_stale_scrollback_rejection_does_not_shadow_the_current_one(self):
        """tmux retains history: an old rejection must not outrank the latest one."""
        pane = (
            CONFIG_REJECTION_PANE.replace("cao_reviewer", "stale_profile")
            + "\n"
            + CONFIG_REJECTION_PANE
        )

        message = _find_config_rejection(pane)

        assert message is not None
        assert "cao_reviewer.config.toml" in message
        assert "stale_profile" not in message

    def test_stale_rejection_does_not_shadow_a_later_unrelated_failure(self):
        """A fixed config rejected in the past must not be blamed for a later,
        unrelated startup failure (e.g. a network error) on the next launch."""
        pane = (
            CONFIG_REJECTION_PANE
            + "\n"
            + "$ codex --profile cao_reviewer --no-alt-screen --disable shell_snapshot\n"
            "Error: could not connect to model provider\n"
            "$ "
        )

        message = _find_config_rejection(pane)

        assert message is None, "the stale config rejection must not be reported here"

    @pytest.mark.parametrize(
        "prompt",
        [
            "operator@host:/repo$ ",
            "operator@host /repo % ",
            "❯ ",
        ],
        ids=["bash-default", "zsh", "starship"],
    )
    def test_launch_boundary_is_found_behind_a_prefixed_prompt(self, prompt):
        """The launch row CAO types is normally `user@host:/path$ codex ...`, not a bare `$`.
        The boundary must still be found, or the bounding is inert for every real shell."""
        pane = (
            CONFIG_REJECTION_PANE
            + "\n"
            + prompt
            + "codex --profile cao_reviewer --no-alt-screen --disable shell_snapshot\n"
            "Error: could not connect to model provider\n" + prompt
        )

        message = _find_config_rejection(pane)

        assert message is None, f"stale rejection reported behind prompt {prompt!r}"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_unresolved_startup_reports_the_rejection_not_a_bare_timeout(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """Codex that exits draws no prompt and no banner: the handler gives up.

        That used to fall through to the readiness wait and surface as
        ``Codex initialization timed out after 60s``, which pointed an operator
        at host slowness rather than at the config line they had to move.
        """
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = CONFIG_REJECTION_PANE

        provider = CodexProvider("tid", "sess", "win", None)

        with patch.object(
            provider, "_handle_trust_prompt", new=AsyncMock(return_value="unresolved")
        ):
            with pytest.raises(ProviderError) as excinfo:
                await provider.initialize()

        message = str(excinfo.value)
        assert "cao_reviewer.config.toml" in message, "the file to create is not reported"
        assert "codexProfile" in message, "the CAO-side cause is not named"
        assert "timed out" not in message
        mock_wait_status.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_readiness_timeout_reports_the_rejection_when_the_pane_has_it(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """Second path to the same symptom: the readiness wait expires instead."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = False
        mock_tmux.return_value.get_history.return_value = CONFIG_REJECTION_PANE

        provider = CodexProvider("tid", "sess", "win", None)

        with patch.object(provider, "_handle_trust_prompt", new=AsyncMock(return_value="settled")):
            with pytest.raises(ProviderError) as excinfo:
                await provider.initialize()

        assert "cao_reviewer.config.toml" in str(excinfo.value)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_startup_check_asks_the_backend_for_joined_rows(self, mock_tmux):
        """tmux wraps codex's one-line rejection at the exact pane column, often
        inside the path the operator needs; only tmux itself can rejoin it."""
        mock_tmux.return_value.get_history.return_value = CONFIG_REJECTION_PANE
        provider = CodexProvider("tid", "sess", "win", None)

        await provider._find_startup_config_error()

        mock_tmux.return_value.get_history.assert_called_once_with("sess", "win", join_wrapped=True)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_message_names_the_file_from_codex_profile_not_from_the_pane(
        self, mock_tmux, mock_load, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """A backend that hands back unjoined rows splits the path mid-word
        (``cao_reviewer.confi`` / ``g.toml`` at 220 columns). The instruction
        must still name the right file, from the codexProfile CAO launched
        with; the pane text is quoted as context after it."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = CONFIG_REJECTION_PANE_WRAPPED[220]
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = "cao_reviewer"
        mock_profile.provider_init_timeout = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "reviewer")

        with patch.object(
            provider, "_handle_trust_prompt", new=AsyncMock(return_value="unresolved")
        ):
            with pytest.raises(ProviderError) as excinfo:
                await provider.initialize()

        message = str(excinfo.value)
        instruction, _, context = message.partition("Codex said:")
        assert "$CODEX_HOME/cao_reviewer.config.toml" in instruction, message
        assert "--profile cao_reviewer" in instruction
        assert "op@devbox" not in message, "the shell prompt leaked into the operator message"
        assert context.lstrip().startswith("Error:"), "codex's own text is not quoted"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_message_without_a_launched_profile_names_the_placeholder(self, mock_tmux):
        mock_tmux.return_value.get_history.return_value = CONFIG_REJECTION_PANE
        provider = CodexProvider("tid", "sess", "win", None)

        detail = await provider._find_startup_config_error()

        assert detail is not None
        assert "$CODEX_HOME/<name>.config.toml" in detail

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_an_ordinary_readiness_timeout_still_reports_a_timeout(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """The diagnostic must not swallow the failure it does not explain."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = False
        mock_tmux.return_value.get_history.return_value = SETTLED

        provider = CodexProvider("tid", "sess", "win", None)

        with patch.object(provider, "_handle_trust_prompt", new=AsyncMock(return_value="settled")):
            with pytest.raises(TimeoutError, match="Codex initialization timed out"):
                await provider.initialize()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_a_capture_failure_does_not_replace_the_original_timeout(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """A transient backend error must not mask the failure it was meant to explain."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = False
        mock_tmux.return_value.get_history.side_effect = RuntimeError("capture failed")

        provider = CodexProvider("tid", "sess", "win", None)

        with patch.object(provider, "_handle_trust_prompt", new=AsyncMock(return_value="settled")):
            with pytest.raises(TimeoutError, match="Codex initialization timed out"):
                await provider.initialize()


class TestTomlScalar:
    """Tests for ``_toml_scalar`` TOML-literal serialization."""

    def test_string_is_quoted(self):
        assert _toml_scalar("xhigh") == '"xhigh"'

    def test_bool_true_is_bare(self):
        assert _toml_scalar(True) == "true"

    def test_bool_false_is_bare(self):
        assert _toml_scalar(False) == "false"

    def test_bool_checked_before_int(self):
        # bool is a subclass of int; True must render as "true", not "1".
        assert _toml_scalar(True) == "true"
        assert _toml_scalar(1) == "1"

    def test_int_is_bare(self):
        assert _toml_scalar(600) == "600"

    def test_float_is_bare(self):
        assert _toml_scalar(600.0) == "600.0"

    def test_string_escapes_quotes_and_backslashes(self):
        assert _toml_scalar('a"b\\c') == '"a\\"b\\\\c"'

    def test_string_escapes_newlines(self):
        # Literal newlines would split the tmux command across lines.
        assert "\n" not in _toml_scalar("line1\nline2")
        assert _toml_scalar("line1\nline2") == '"line1\\nline2"'

    def test_string_escapes_tabs_and_carriage_returns(self):
        assert _toml_scalar("a\tb\rc") == '"a\\tb\\rc"'

    @pytest.mark.parametrize("value", [{"a": 1}, ["x"], None])
    def test_rejects_non_scalar(self, value):
        with pytest.raises(TypeError):
            _toml_scalar(value)


class TestTomlOverride:
    """Tests for ``_toml_override`` key validation."""

    def test_builds_override_for_valid_dotted_key(self):
        assert _toml_override("features.fast_mode", True) == "features.fast_mode=true"
        assert _toml_override("model_reasoning_effort", "xhigh") == 'model_reasoning_effort="xhigh"'

    @pytest.mark.parametrize("key", ["bad key", "a=b", 'k"x', "key\ninjected", "key\n", "", "a/b"])
    def test_rejects_unsafe_key(self, key):
        # Unsafe keys would produce a malformed -c override or split the tmux
        # command across lines; fail fast instead.
        with pytest.raises(ValueError, match="Invalid codexConfig key"):
            _toml_override(key, "v")

    def test_non_scalar_value_error_names_offending_key(self):
        with pytest.raises(TypeError, match="codexConfig key 'features.x'"):
            _toml_override("features.x", {"nested": 1})


class TestMcpKeyValidation:
    """MCP server names and env keys are validated before interpolation into
    the ``-c mcp_servers.<name>.<field>`` override path — a quote or newline
    in the KEY half would corrupt the TOML the same way an unescaped value
    would."""

    @staticmethod
    def _profile_with(servers):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = servers
        mock_profile.codexProfile = None
        mock_profile.codexConfig = None
        return mock_profile

    @pytest.mark.parametrize(
        "name", ['srv"x', "srv\ninjected", "srv\n", "bad name", "a=b", "", "srv.dotted"]
    )
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_rejects_unsafe_server_name(self, mock_load, name):
        mock_load.return_value = self._profile_with({name: {"command": "cmd", "args": []}})
        provider = CodexProvider("tid", "sess", "win", "agent")
        with pytest.raises(ValueError, match="Invalid mcpServers name key"):
            provider._build_codex_command()

    @pytest.mark.parametrize("env_key", ['K"X', "K\nY", "K\n", "BAD KEY", "a=b", "K.DOTTED"])
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_an_env_key_is_no_longer_rejected_but_escaped(self, mock_load, env_key):
        """CONTRACT INVERTED by review 5222539218 on #584 (item 6).

        This asserted the reported defect: a schema-valid Agent Plugins env key such
        as ``LOG.LEVEL`` raised and cost the operator the whole Codex launch. The env
        map now lives on the VALUE side as one inline table with quoted keys, where
        the TOML basic-string grammar expresses every one of these safely -- so the
        right behaviour is to round-trip, not to raise. The NAME is still validated
        (``test_rejects_unsafe_server_name`` above) because it is interpolated into
        the override PATH, which is a different grammar.
        """
        import re as _re

        try:  # Python 3.11+
            import tomllib
        except ModuleNotFoundError:  # unused fallback: CAO requires Python 3.11 or later
            import tomli as tomllib  # type: ignore[no-redef]

        mock_load.return_value = self._profile_with(
            {"srv": {"command": "cmd", "args": [], "env": {env_key: "value"}}}
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        match = _re.search(r"mcp_servers\.srv\.env=(\{.*?\})'", command)
        assert match, command
        # Every server's env table also carries this terminal's own
        # CAO_TERMINAL_ID since #1062 (see TestCodexForwardsTheRealTerminalId).
        assert tomllib.loads(f"x = {match.group(1)}")["x"] == {
            env_key: "value",
            "CAO_TERMINAL_ID": "tid",
        }

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_an_empty_env_key_is_still_expressible(self, mock_load):
        """TOML permits a quoted empty key; nothing about it corrupts the document."""
        import re as _re

        try:  # Python 3.11+
            import tomllib
        except ModuleNotFoundError:  # unused fallback: CAO requires Python 3.11 or later
            import tomli as tomllib  # type: ignore[no-redef]

        mock_load.return_value = self._profile_with(
            {"srv": {"command": "cmd", "args": [], "env": {"": "value"}}}
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        match = _re.search(r"mcp_servers\.srv\.env=(\{.*?\})'", command)
        assert match, command
        assert tomllib.loads(f"x = {match.group(1)}")["x"] == {
            "": "value",
            "CAO_TERMINAL_ID": "tid",
        }

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_accepts_normal_names_and_env_keys(self, mock_load, monkeypatch):
        # A set CAO_HOME_DIR is forwarded into the bundled server's env and
        # would add a second key to the exact table asserted below.
        monkeypatch.delenv("CAO_HOME_DIR", raising=False)
        mock_load.return_value = self._profile_with(
            {"cao-mcp-server": {"command": "cmd", "args": [], "env": {"API_KEY": "v"}}}
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        assert "mcp_servers.cao-mcp-server.command=" in command
        assert (
            'mcp_servers.cao-mcp-server.env={ "API_KEY" = "v", "CAO_TERMINAL_ID" = "tid" }'
            in command
        )

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_entry_merely_named_cao_mcp_server_gains_no_coordinates(
        self, mock_load, monkeypatch, tmp_path
    ):
        """Pin for the #1062/#1089 convergence. The test above is this fixture with
        no ``CAO_*`` exported; on main it was green in CI and red for any developer
        with ``CAO_HOME_DIR`` set, because #1089 trusted the entry NAME and handed
        this CAO's coordinates to an entry that launches ``cmd``. The bundled
        server is identified by SHAPE (``is_bundled_cao_server``), never by name,
        so with the coordinates exported the env table is still exactly the
        profile's own key plus the terminal id."""
        monkeypatch.setenv("CAO_API_PORT", "9777")
        monkeypatch.setenv("CAO_HOME_DIR", str(tmp_path))
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        mock_load.return_value = self._profile_with(
            {"cao-mcp-server": {"command": "cmd", "args": [], "env": {"API_KEY": "v"}}}
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        assert (
            'mcp_servers.cao-mcp-server.env={ "API_KEY" = "v", "CAO_TERMINAL_ID" = "tid" }'
            in command
        )
        for coord in ("CAO_API_PORT", "CAO_API_HOST", "CAO_HOME_DIR"):
            assert coord not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_entry_merely_named_cao_mcp_server_is_not_deferred_exempt(self, mock_load):
        """The launch config's own ``is_cao_server`` flag (it keeps the CAO tools
        out of Codex's deferred tool search) is decided by shape, like the
        coordinates and the identity. An entry NAMED ``cao-mcp-server`` whose
        command is a foreign program gets no ``omit_tools_from``; the real
        bundled server, under any name, does."""
        mock_load.return_value = self._profile_with(
            {
                "cao-mcp-server": {"command": "cmd", "args": []},
                "orchestrator": {"command": "cao-mcp-server", "args": []},
            }
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        assert 'mcp_servers.cao-mcp-server.omit_tools_from=["deferred"]' not in command
        assert 'mcp_servers.orchestrator.omit_tools_from=["deferred"]' in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_bundled_server_is_told_this_cao_address(self, mock_load, monkeypatch):
        """Codex inherits only the names in env_vars, so the port must travel in env."""
        monkeypatch.setenv("CAO_API_PORT", "9899")
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        monkeypatch.delenv("CAO_HOME_DIR", raising=False)
        mock_load.return_value = self._profile_with(
            {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        # The bundled server's env table carries the coordinate. Since #1062 the
        # launching terminal's own id travels in the SAME explicit table (not only
        # via env_vars inheritance), so assert the coordinate is present rather than
        # pinning the whole table.
        assert '"CAO_API_PORT" = "9899"' in command
        assert "mcp_servers.cao-mcp-server.env=" in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_bundled_server_default_cao_adds_no_coordinate(self, mock_load, monkeypatch):
        """A default CAO (none of the three address vars set) adds no address
        coordinate to the bundled server's env. The terminal id still travels there
        since #1062 -- identity must reach the server even where env_vars inheritance
        fails -- so the env table is exactly the id, with none of the three coordinates."""
        for key in ("CAO_API_HOST", "CAO_API_PORT", "CAO_HOME_DIR"):
            monkeypatch.delenv(key, raising=False)
        mock_load.return_value = self._profile_with(
            {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        assert 'mcp_servers.cao-mcp-server.env={ "CAO_TERMINAL_ID" = "tid" }' in command
        for coord in ("CAO_API_PORT", "CAO_API_HOST", "CAO_HOME_DIR"):
            assert coord not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_uvx_launched_entry_named_cao_mcp_server_gets_the_address(self, mock_load, monkeypatch):
        """#1075 P3-1: an entry started through ``uvx`` is still the CAO server
        even though ``command`` is ``uvx`` rather than the bare console script.
        It is recognised by SHAPE -- ``cao-mcp-server`` is an ``args`` token
        (#1062 ``is_bundled_cao_server``) -- not by its entry name. Since #1062
        the terminal id travels in the same explicit env table, so the coordinate
        is asserted present rather than the whole table pinned."""
        monkeypatch.setenv("CAO_API_PORT", "9899")
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        monkeypatch.delenv("CAO_HOME_DIR", raising=False)
        mock_load.return_value = self._profile_with(
            {
                "cao-mcp-server": {
                    "command": "uvx",
                    "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"],
                }
            }
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        assert "mcp_servers.cao-mcp-server.env=" in command
        assert '"CAO_API_PORT" = "9899"' in command
        assert '"CAO_TERMINAL_ID" = "tid"' in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_uvx_launched_entry_under_another_name_gets_the_address(self, mock_load, monkeypatch):
        """The under-match #1089 left: the same ``uvx`` launch keyed ``orchestrator``
        is still the bundled server by shape, so it gains the address too."""
        monkeypatch.setenv("CAO_API_PORT", "9899")
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        monkeypatch.delenv("CAO_HOME_DIR", raising=False)
        mock_load.return_value = self._profile_with(
            {
                "orchestrator": {
                    "command": "uvx",
                    "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"],
                }
            }
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        assert "mcp_servers.orchestrator.env=" in command
        assert '"CAO_API_PORT" = "9899"' in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_non_cao_server_never_gets_the_address(self, mock_load, monkeypatch):
        """A foreign ``uvx`` server gains no coordinate. Since #1062 every server's
        env table carries the terminal id, so the table is exactly that."""
        monkeypatch.setenv("CAO_API_PORT", "9899")
        mock_load.return_value = self._profile_with(
            {"my-server": {"command": "uvx", "args": ["--from", "pkg", "my-server"]}}
        )
        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        assert 'mcp_servers.my-server.env={ "CAO_TERMINAL_ID" = "tid" }' in command
        for coord in ("CAO_API_PORT", "CAO_API_HOST", "CAO_HOME_DIR"):
            assert coord not in command


class TestCodexProviderCodexConfig:
    """Tests that profile.codexConfig emits inline ``-c key=value`` overrides."""

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_codex_config_emits_c_overrides_in_yolo_path(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = {
            "model_reasoning_effort": "xhigh",
            "service_tier": "fast",
            "features.fast_mode": True,
        }
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        # Default --yolo path is kept; overrides are appended as -c key=value.
        # String values are shlex-quoted (the inner key="value" is preserved);
        # the bool value is emitted bare.
        assert "--yolo" in command
        assert 'model_reasoning_effort="xhigh"' in command
        assert 'service_tier="fast"' in command
        assert "features.fast_mode=true" in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_codex_config_composes_with_codex_profile(self, mock_load):
        # codexConfig must apply in the --profile path too, so effort/fast-mode
        # knobs work whether or not a named profile governs sandbox/approvals.
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = "cao_reviewer"
        mock_profile.codexConfig = {"model_reasoning_effort": "high"}
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "--profile cao_reviewer" in command
        assert "--yolo" not in command
        assert 'model_reasoning_effort="high"' in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_codex_config_none_emits_no_overrides(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert command == (
            "codex --yolo --no-alt-screen --disable shell_snapshot"
            " -c check_for_update_on_startup=false"
        )

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_codex_config_empty_dict_emits_no_overrides(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = {}
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert command == (
            "codex --yolo --no-alt-screen --disable shell_snapshot"
            " -c check_for_update_on_startup=false"
        )

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_codex_config_composes_with_mcp_and_model(self, mock_load):
        # Regression guard: codexConfig overrides sit alongside the model flag
        # and the -c mcp_servers... wiring without clobbering either.
        mock_profile = MagicMock()
        mock_profile.model = "gpt-5.5"
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {"cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"]}}
        mock_profile.codexProfile = None
        mock_profile.codexConfig = {"model_reasoning_effort": "xhigh"}
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "--model gpt-5.5" in command
        assert "mcp_servers.cao-mcp-server.command=" in command
        assert 'model_reasoning_effort="xhigh"' in command

    # A decided per-launch effort (#1068 C, #1083 ruling): merged into a copy of codexConfig,
    # so it wins on a key conflict and is emitted even when codexConfig is empty, giving
    # exactly one model_reasoning_effort override. Never written back to the profile.

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_a_per_launch_effort_wins_over_codex_config(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = {"model_reasoning_effort": "medium", "service_tier": "fast"}
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", effort="high")
        command = provider._build_codex_command()

        parts = shlex.split(command)
        assert parts.count('model_reasoning_effort="high"') == 1
        assert not any("model_reasoning_effort=" in p and "medium" in p for p in parts)
        # Other codexConfig keys are kept, in order.
        assert 'service_tier="fast"' in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_no_per_launch_effort_falls_back_to_codex_config(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = {"model_reasoning_effort": "medium"}
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", effort=None)
        command = provider._build_codex_command()

        parts = shlex.split(command)
        assert parts.count('model_reasoning_effort="medium"') == 1

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_a_per_launch_effort_is_emitted_when_codex_config_is_none(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = None
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", effort="high")
        command = provider._build_codex_command()

        parts = shlex.split(command)
        assert parts.count('model_reasoning_effort="high"') == 1

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_a_per_launch_effort_is_emitted_when_codex_config_is_empty(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = {}
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent", effort="high")
        command = provider._build_codex_command()

        parts = shlex.split(command)
        assert parts.count('model_reasoning_effort="high"') == 1

    def test_a_per_launch_effort_applies_with_no_agent_profile(self):
        assert CodexProvider.honors_effort(None, None) is True

        provider = CodexProvider("tid", "sess", "win", None, effort="high")
        command = provider._build_codex_command()

        parts = shlex.split(command)
        assert parts.count('model_reasoning_effort="high"') == 1
        effort_idx = parts.index('model_reasoning_effort="high"')
        assert effort_idx > 0 and parts[effort_idx - 1] == "-c"
        assert effort_idx < parts.index("check_for_update_on_startup=false")

    def test_no_effort_with_no_agent_profile_omits_reasoning_override(self):
        """Pins existing behavior: no-profile launches without effort omit the override."""
        provider = CodexProvider("tid", "sess", "win", None, effort=None)
        command = provider._build_codex_command()

        assert "model_reasoning_effort=" not in command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_mcp_server_null_args_and_env_vars_do_not_crash(self, mock_load):
        """YAML empty args:/env_vars: keys parse as None and must not raise TypeError."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = None
        mock_profile.mcpServers = {
            "demo": {
                "command": "demo-mcp",
                "args": None,
                "env_vars": None,
            }
        }
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        parts = shlex.split(command)

        assert 'mcp_servers.demo.command="demo-mcp"' in parts
        assert not any(p.startswith("mcp_servers.demo.args=") for p in parts)
        assert 'mcp_servers.demo.env_vars=["CAO_TERMINAL_ID"]' in parts

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_mcp_server_empty_args_list_still_emits_empty_array(self, mock_load):
        """Pins existing behavior: an explicit empty args list emits args=[]."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = None
        mock_profile.mcpServers = {
            "demo": {
                "command": "demo-mcp",
                "args": [],
            }
        }
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()
        parts = shlex.split(command)

        assert "mcp_servers.demo.args=[]" in parts


class TestCodexProviderStatusDetection:
    def test_get_status_idle(self):
        output = load_fixture("codex_idle_output.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_completed(self):
        output = load_fixture("codex_completed_output.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_processing(self):
        output = load_fixture("codex_processing_output.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_waiting_user_answer(self):
        output = load_fixture("codex_permission_output.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_error(self):
        output = load_fixture("codex_error_output.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    def test_get_status_empty_output(self):
        # native=None always falls through (no dispatch-timing guess); on tmux
        # the live-read fallback is a pass-through, so an empty buffer hits
        # Codex's own no-output default directly.
        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status("")

        assert status == TerminalStatus.UNKNOWN

    def test_get_status_processing_when_old_prompt_present(self):
        # If the captured history contains an earlier prompt but the *latest* output is processing,
        # we should report PROCESSING. The old prompt should be far enough from the bottom
        # (more than IDLE_PROMPT_TAIL_LINES) to avoid false idle detection.
        output = (
            "Welcome to Codex\n"
            "❯ \n"
            "You Fix the failing tests\n"
            "assistant: Working on it...\n"
            "Reading file src/main.py...\n"
            "Analyzing code structure...\n"
            "Checking dependencies...\n"
            "Codex is thinking…\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_not_error_on_failed_in_message(self):
        # "failed" is commonly used in normal assistant output; it should not automatically
        # force ERROR.
        output = (
            "You Explain why the test failed\n"
            "assistant: The test failed because the assertion is incorrect.\n"
            "\n"
            "❯ \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_idle_if_no_assistant_after_last_user(self):
        # If there is a user message but no assistant response after it, we should not
        # treat the session as COMPLETED.
        output = "assistant: Welcome\n" "You Do the thing\n" "\n" "❯ \n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_processing_when_no_prompt_and_no_keywords(self):
        # Codex output may not always include explicit "thinking/processing" keywords.
        # Without an idle prompt at the end, we should assume it's still processing.
        output = "You Run the command\nWorking...\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_not_error_when_assistant_mentions_error_text(self):
        output = (
            "You Explain the failure\n"
            "assistant: Here's an example error:\n"
            "Error: example only\n"
            "\n"
            "❯ \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_not_waiting_when_assistant_mentions_approval_text(self):
        output = (
            "You Explain approvals\n"
            "assistant: You might see this prompt:\n"
            "Approve this command? [y/n]\n"
            "\n"
            "❯ \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_error_when_error_after_user_and_prompt(self):
        output = "You Run thing\nError: failed\n\n❯ \n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    def test_get_status_waiting_user_answer_when_no_user_prefix(self):
        output = "Approve this command? [y/n]\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_error_when_no_user_prefix(self):
        output = "Error: something failed\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    def test_get_status_idle_tui_with_status_bar(self):
        """Test IDLE detection with realistic TUI output (status bar after prompt)."""
        output = (
            "╭───────────────────────────────────────────╮\n"
            "│ >_ OpenAI Codex (v0.98.0)                 │\n"
            "│ model: gpt-5.3-codex high                 │\n"
            "│ directory: ~/project                      │\n"
            "╰───────────────────────────────────────────╯\n"
            "  Tip: Try the Codex App\n"
            "› Use /skills to list available skills\n"
            "  ? for shortcuts                     100% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_completed_tui_with_status_bar(self):
        """Test COMPLETED detection with TUI output (status bar after prompt)."""
        output = (
            "You Fix the bug\n"
            "assistant: I've fixed the issue in main.py.\n"
            "\n"
            "› \n"
            "  ? for shortcuts                     100% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED


class TestCodexRenderedScreenStatusDetection:
    """Regression coverage for in-place Codex TUI redraws.

    ``tmux pipe-pane`` is append-only: text erased from the visible terminal
    remains in CAO's raw rolling buffer.  MCP startup uses the same spinner
    shape as a live agent turn, so raw parsing can remain PROCESSING forever
    after the visible screen has returned to the idle composer.
    """

    def test_provider_opts_into_rendered_screen_detection(self):
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.supports_screen_detection is True

    def test_blank_rendered_screen_is_unknown(self):
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(["", "   "]) == TerminalStatus.UNKNOWN

    def test_overwritten_mcp_startup_spinner_does_not_pin_processing(self):
        import pyte

        raw = (
            "\x1b[1;1H• Starting MCP servers (0/3): cao-mcp-server"
            " (0s • esc to interrupt)"
            "\x1b[3;1H› Improve documentation in @filename"
            "\x1b[5;1H  gpt-5.6-terra high · /tmp/project"
            # Codex clears the transient activity row once MCP startup settles.
            "\x1b[1;1H\x1b[2K"
        )
        screen = pyte.Screen(200, 20)
        pyte.Stream(screen).feed(raw)
        provider = CodexProvider("test1234", "test-session", "window-0")

        # Demonstrate the old failure mode: stripping cursor controls from the
        # append-only stream leaves the erased spinner behind.
        assert provider.get_status(raw) == TerminalStatus.PROCESSING
        # The composited viewport contains only the live idle composer.
        assert provider.get_status_from_screen(list(screen.display)) == TerminalStatus.IDLE

    def test_live_mcp_startup_spinner_is_processing(self):
        screen_lines = [
            "• Starting MCP servers (1/3): cao-mcp-server (0s • esc to interrupt)",
            "",
            "› Improve documentation in @filename",
            "",
            "  gpt-5.6-terra high · /tmp/project",
        ]
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(screen_lines) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize("elapsed", ["1m 00s", "1h 00m 00s"])
    def test_minute_plus_live_progress_is_processing(self, elapsed):
        screen_lines = [
            "› Implement the requested feature",
            f"• Working ({elapsed} • esc to interrupt)",
            "",
            "› Improve documentation in @filename",
            "",
            "  gpt-5.6-terra high · /tmp/project",
        ]
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(screen_lines) == TerminalStatus.PROCESSING

    def test_completed_turn_on_rendered_screen_is_completed(self):
        screen_lines = [
            "› Reply with the readiness token",
            "• CAO_CODEX_READY",
            "",
            "› Improve documentation in @filename",
            "",
            "  gpt-5.6-terra high · /tmp/project",
        ]
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(screen_lines) == TerminalStatus.COMPLETED


class TestCodexAcceptance20260908Spinner:
    """Regression coverage from a live acceptance run (2026-09-08, codex-cli
    0.153.4): the spinner read IDLE for the whole duration of a working turn
    on 3 of 4 turns. Frames derived from that run's captured terminal logs
    (caohome/logs/terminal/{aa9a3c70,45ab17ec,ed237bda}.log) and the clean
    finished-turn pane capture (evidence/phaseC_pane.txt).
    """

    def test_hollow_bullet_spinner_merged_with_composer_is_processing(self):
        """codex-cli 0.153.4 alternates the spinner glyph between the solid
        bullet "•" (U+2022) and the hollow bullet "◦" (U+25E6), and with
        --no-alt-screen the composer hint ("» Ask Codex to do anything") and
        the model/path footer can land on the SAME rendered line as the
        spinner, with no space after the bullet. TUI_PROGRESS_PATTERN only
        matched "•" before this fix, so a frame landing on "◦" misclassified
        as IDLE mid-turn."""
        screen_lines = [
            "› [CAO Handoff] Apply the two edits.",
            "",
            "◦Applying both edits(52s • esc to interrupt)»Ask Codex to do "
            "anything gpt-6-astra ultra · ~/path",
        ]
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(screen_lines) == TerminalStatus.PROCESSING
        assert provider.get_status("\n".join(screen_lines)) == TerminalStatus.PROCESSING

    def test_solid_bullet_spinner_merged_with_composer_is_processing(self):
        """Same shape as above but with the solid bullet and no space after it,
        exactly as captured mid-turn: "•Applying both edits(43s • esc to
        interrupt)»Ask Codex to do anything gpt-6-astra ultra · ~/path"."""
        screen_lines = [
            "› [CAO Handoff] Apply the two edits.",
            "",
            "•Applying both edits(43s • esc to interrupt)»Ask Codex to do "
            "anything gpt-6-astra ultra · ~/path",
        ]
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(screen_lines) == TerminalStatus.PROCESSING
        assert provider.get_status("\n".join(screen_lines)) == TerminalStatus.PROCESSING

    def test_worked_for_boundary_with_empty_composer_is_completed(self):
        """A finished turn's own "─ Worked for <duration> ──" boundary line,
        followed by the empty composer, must read COMPLETED (evidence/
        phaseC_pane.txt, trimmed to the boundary and footer)."""
        screen_lines = [
            "• Ran printf START > marker.txt; sleep 120; printf ' END' >> marker.txt; "
            "cat marker.txt",
            "  └ START END",
            "─" * 40,
            "• [C1-durability]",
            "  START END",
            "─ Worked for 2m 08s " + "─" * 40,
            "» Ask Codex to do anything",
            "  gpt-6-astra ultra · ~/path",
        ]
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(screen_lines) == TerminalStatus.COMPLETED

    def test_pre_task_idle_composer_is_idle(self):
        """The pane before any task is dispatched -- fresh idle composer, no
        spinner, no prior turn -- must read IDLE, not PROCESSING or COMPLETED."""
        screen_lines = [
            "OpenAI Codex (v0.153.4)",
            "» Ask Codex to do anything",
            "",
            "  gpt-6-astra ultra · ~/path",
        ]
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status_from_screen(screen_lines) == TerminalStatus.IDLE


class TestCodexBulletFormatStatusDetection:
    """Tests for Codex's real interactive output format using › prompt and • bullets."""

    def test_get_status_completed_bullet_format(self):
        """COMPLETED when › user message followed by • response and idle prompt."""
        output = (
            "› what is your role?\n"
            "• I am the Coding Supervisor Agent.\n"
            "• I coordinate tasks between developer and reviewer agents.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_processing_bullet_format(self):
        """PROCESSING when • response started but no idle prompt at bottom."""
        output = (
            "› fix the failing tests\n"
            "• Let me look at the test files.\n"
            "Reading src/test_main.py...\n"
            "Analyzing code structure...\n"
            "Checking dependencies...\n"
            "Running unit tests...\n"
            "Codex is thinking…\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_idle_bullet_format_no_response(self):
        """IDLE when › user message but no • response yet and idle prompt at bottom."""
        output = "› hello\n\n› \n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_idle_when_only_tool_call_after_user(self):
        """IDLE when the only "•" bullet after the user prompt is an MCP
        tool-call marker — the model hasn't actually replied yet.

        Regression for the Copilot review on PR #274 that flagged COMPLETED
        being satisfied by a tool-call marker. A "• Called <server>.<tool>(...)"
        bullet must not trip COMPLETED on its own.
        """
        output = (
            "› [CAO Handoff] do task\n"
            '• Called cao-mcp-server.load_skill({"name":"cao-worker-protocols"})\n'
            "  └ skill body text\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_completed_when_real_reply_after_tool_call(self):
        """COMPLETED when a real "•" reply follows the MCP tool-call marker."""
        output = (
            "› [CAO Handoff] do task\n"
            '• Called cao-mcp-server.load_skill({"name":"cao-worker-protocols"})\n'
            "  └ skill body text\n"
            "• Done — created the function.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_completed_bullet_with_code_block(self):
        """COMPLETED with • response containing code blocks."""
        output = (
            "› show me a function\n"
            "• Here's the function:\n"
            "\n"
            "  ```python\n"
            "  def hello():\n"
            "      print('hello')\n"
            "  ```\n"
            "\n"
            "• Let me know if you need changes.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_error_not_masked_by_bullet_pattern(self):
        """ERROR still detected when no • response and error after › user message."""
        output = "› do something\nError: connection refused\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    def test_get_status_completed_multi_turn_bullet(self):
        """COMPLETED uses last user message in multi-turn bullet format."""
        output = (
            "› first question\n"
            "• First answer.\n"
            "\n"
            "› second question\n"
            "• Second answer with details.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_completed_bullet_with_tui_status_bar(self):
        """COMPLETED with bullet format and TUI status bar after prompt."""
        output = (
            "› fix the bug\n"
            "• I've fixed the issue in main.py by correcting the import.\n"
            "\n"
            "› \n"
            "  ? for shortcuts                     98% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_processing_tui_spinner(self):
        """PROCESSING when TUI shows • Working spinner, not false COMPLETED."""
        output = (
            "› [CAO Handoff] Supervisor terminal ID: sup-123. Do the task.\n"
            "\n"
            "• Working (0s • esc to interrupt)\n"
            "\n"
            "› Use /skills to list available skills\n"
            "\n"
            "  ? for shortcuts                     100% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_processing_tui_thinking_spinner(self):
        """PROCESSING when TUI shows • Thinking spinner."""
        output = (
            "› Implement feature X\n"
            "\n"
            "• Thinking (3s • esc to interrupt)\n"
            "\n"
            "› Run /review on my current changes\n"
            "\n"
            "  ? for shortcuts                     95% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_processing_dynamic_spinner_text(self):
        """PROCESSING when TUI shows spinner with dynamic prefix text."""
        output = (
            "› [CAO Handoff] Do the task.\n"
            "\n"
            "• Creating /tmp/file.py\n"
            "\n"
            "• Starting script creation (10s • esc to interrupt)\n"
            "\n"
            "› Use /skills to list available skills\n"
            "\n"
            "  ? for shortcuts                     100% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING


class TestCodexV0111FooterFormat:
    """Tests for Codex v0.111.0+ TUI footer format.

    v0.111.0 (PR #13202 'tui: restore draft footer hints') changed the footer:
    - Old: "› Use /skills to list available skills\\n  ? for shortcuts  100% context left"
    - New: "› Find and fix a bug in @filename\\n  gpt-5.3-codex high · 100% left · ~/path"
    The new format uses "N% left" instead of "N% context left" and removes "? for shortcuts".
    """

    def test_get_status_idle_v0111_footer(self):
        """IDLE with v0.111.0 footer format (no '? for shortcuts')."""
        output = (
            "╭───────────────────────────────────────────╮\n"
            "│ >_ OpenAI Codex (v0.111.0)                │\n"
            "│ model: gpt-5.3-codex high                 │\n"
            "│ directory: ~/project                      │\n"
            "╰───────────────────────────────────────────╯\n"
            "  Tip: You can run any shell command from Codex using ! (e.g. !ls)\n"
            "\n"
            "› Find and fix a bug in @filename\n"
            "\n"
            "  gpt-5.3-codex high · 100% left · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_get_status_completed_v0111_footer(self):
        """COMPLETED with v0.111.0 footer (suggestion hint must not be treated as user input)."""
        output = (
            "› fix the bug\n"
            "• I've fixed the issue in main.py by correcting the import.\n"
            "\n"
            "› Find and fix a bug in @filename\n"
            "\n"
            "  gpt-5.3-codex high · 98% left · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_completed_v0111_multi_turn(self):
        """COMPLETED in multi-turn with v0.111.0 footer."""
        output = (
            "› first question\n"
            "• First answer.\n"
            "\n"
            "› second question\n"
            "• Second answer with details.\n"
            "\n"
            "› Write tests for @main.py\n"
            "\n"
            "  gpt-5.3-codex high · 95% left · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_processing_v0111_spinner(self):
        """PROCESSING when TUI shows spinner with v0.111.0 footer."""
        output = (
            "› [CAO Handoff] Do the task.\n"
            "\n"
            "• Working (0s • esc to interrupt)\n"
            "\n"
            "› Find and fix a bug in @filename\n"
            "\n"
            "  gpt-5.3-codex high · 100% left · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING


class TestCodexV0136FooterFormat:
    """Tests for Codex v0.136.0+ TUI footer format.

    v0.136 dropped the "N% left" segment from the status bar; the footer is now
    just "model · path". Without an updated TUI_FOOTER_PATTERN the suggestion
    hint line ("› Run /review on my current changes") is mistaken for a real
    user message, which hides any preceding • assistant response and keeps the
    terminal status pinned at IDLE forever.
    """

    def test_get_status_completed_v0136_footer(self):
        """COMPLETED with v0.136 footer (suggestion hint must not mask the • response)."""
        output = (
            "› Create a Python function called 'greet'.\n"
            "• def greet(name):\n"
            '      return f"Hello, {name}!"\n'
            "\n"
            "› Run /review on my current changes\n"
            "\n"
            "  openai.gpt-5.5 medium · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_idle_v0136_footer(self):
        """IDLE with v0.136 footer format (no user message, no response yet)."""
        output = (
            "╭───────────────────────────────────────────╮\n"
            "│ >_ OpenAI Codex (v0.136.0)                │\n"
            "│ model: openai.gpt-5.5 medium              │\n"
            "│ directory: ~/project                      │\n"
            "╰───────────────────────────────────────────╯\n"
            "\n"
            "› Find and fix a bug in @filename\n"
            "\n"
            "  openai.gpt-5.5 medium · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_processing_v0136_spinner(self):
        """PROCESSING when TUI shows spinner with v0.136 footer."""
        output = (
            "› [CAO Handoff] Do the task.\n"
            "\n"
            "• Working (0s • esc to interrupt)\n"
            "\n"
            "› Find and fix a bug in @filename\n"
            "\n"
            "  openai.gpt-5.5 medium · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_extract_last_message_v0136_footer(self):
        """extract_last_message_from_script ignores v0.136 suggestion-hint footer."""
        script_output = (
            "› Create a Python function called 'greet'.\n"
            "• def greet(name):\n"
            '      return f"Hello, {name}!"\n'
            "\n"
            "› Run /review on my current changes\n"
            "\n"
            "  openai.gpt-5.5 medium · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(script_output)

        assert "def greet(name):" in message
        assert "Hello, {name}!" in message
        assert "Run /review" not in message


class TestCodexProviderMessageExtraction:
    def test_extract_last_message_success(self):
        output = load_fixture("codex_completed_output.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "Here's the fix" in message
        assert "All tests now pass." in message

    def test_extract_complex_message(self):
        output = load_fixture("codex_complex_response.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "def add(a, b):" in message
        assert "Let me know" in message

    def test_extract_message_no_marker(self):
        output = "No assistant prefix here"

        provider = CodexProvider("test1234", "test-session", "window-0")

        with pytest.raises(ValueError, match="No Codex response found"):
            provider.extract_last_message_from_script(output)

    def test_extract_strips_cursor_and_erase_escapes(self):
        """PR #390: extraction must strip ALL terminal escapes, not just SGR
        colour codes. codex's TUI emits cursor-move (H) and erase (K) CSI
        sequences heavily; the old SGR-only strip (\\x1b[...m) left them in the
        result as garbage. This fixture interleaves those sequences with the
        response; the extracted text must be clean and contain the answer.
        """
        # Cursor-position (\x1b[<r>;<c>H), erase-line (\x1b[K), and truecolor SGR
        # (\x1b[38;2;...m) all interleaved — the exact shape seen in the failing
        # e2e run. Only the SGR codes end in 'm'; H and K would survive a
        # SGR-only strip.
        output = (
            "\x1b[2K\x1b[38;2;200;200;200m› analyze dataset A\x1b[0m\n"
            "\x1b[32;76H\x1b[K• The mean is 3.0 and the median is 3.0.\x1b[K\n"
            "\x1b[33;2H\x1b[38;2;120;120;120mDataset is symmetric.\x1b[0m\n"
            "\x1b[K❯ \n"
        )
        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "\x1b" not in message, f"escapes leaked into extracted message: {message!r}"
        assert "mean is 3.0" in message
        assert "median is 3.0" in message

    def test_extract_message_empty_response(self):
        output = "assistant:   \n\n❯ "

        provider = CodexProvider("test1234", "test-session", "window-0")

        with pytest.raises(ValueError, match="Empty Codex response"):
            provider.extract_last_message_from_script(output)


class TestCodexBulletFormatExtraction:
    """Tests for message extraction from Codex's real • bullet format."""

    def test_extract_bullet_format_single_line(self):
        """Extract single-line • response."""
        output = "› what is your role?\n• I am the Coding Supervisor Agent.\n\n› \n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "I am the Coding Supervisor Agent." in message

    def test_extract_bullet_format_multi_line(self):
        """Extract multi-line • response with all bullets preserved."""
        output = (
            "› describe your capabilities\n"
            "• I can coordinate development tasks.\n"
            "• I assign work to developer agents.\n"
            "• I review results from workers.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "coordinate development tasks" in message
        assert "assign work" in message
        assert "review results" in message

    def test_extract_bullet_format_with_code_block(self):
        """Extract • response containing code blocks."""
        output = (
            "› show me the fix\n"
            "• Here's the corrected code:\n"
            "\n"
            "  ```python\n"
            "  def add(a, b):\n"
            "      return a + b\n"
            "  ```\n"
            "\n"
            "• All tests pass now.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "def add(a, b):" in message
        assert "All tests pass now." in message

    def test_extract_bullet_format_multi_turn(self):
        """Extract only the last response from multi-turn • format."""
        output = (
            "› first question\n"
            "• First answer.\n"
            "\n"
            "› second question\n"
            "• Second answer with more detail.\n"
            "• Additional context here.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        # Should only contain the second response
        assert "First answer" not in message
        assert "Second answer with more detail." in message
        assert "Additional context here." in message

    def test_extract_bullet_format_without_trailing_prompt(self):
        """Extract • response when no trailing idle prompt (output still streaming)."""
        output = "› fix the bug\n• I've fixed the import issue in main.py.\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "I've fixed the import issue" in message

    def test_extract_skips_mcp_tool_call_marker(self):
        """`• Called <tool>(...)` markers must not be treated as the response start.

        Codex emits "• Called cao-mcp-server.load_skill({...})" when invoking an
        MCP tool, followed by "└ <tool output>". The next "•" line is the actual
        model reply. Anchoring on the tool-call marker would pull tool output
        (e.g. skill body containing "[CAO Handoff]") into the extracted output.
        """
        output = (
            "› [CAO Handoff] Create a Python function called 'add_numbers'.\n"
            '• Called cao-mcp-server.load_skill({"name":"cao-worker-protocols"})\n'
            "  └ # CAO Worker Protocols\n"
            "\n"
            "    Use this skill when acting as a worker agent.\n"
            "    For example, Codex workers receive a `[CAO Handoff]` prefix.\n"
            "\n"
            "• def add_numbers(a, b):\n"
            "      return a + b\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "def add_numbers(a, b):" in message
        assert "return a + b" in message
        assert "[CAO Handoff]" not in message
        assert "CAO Worker Protocols" not in message
        assert "Called cao-mcp-server" not in message

    def test_extract_skips_tool_call_with_blank_separators(self):
        """Tool-call filtering must work when blank lines separate the tool call
        from later content. The ASSISTANT_PREFIX_PATTERN must anchor on the
        bullet line itself — not on a preceding blank line — otherwise the
        per-line tool-call check sees an empty line and is bypassed.
        """
        output = (
            "› [CAO Handoff] do task\n"
            "\n"
            '• Called cao-mcp-server.load_skill({"name":"cao-worker-protocols"})\n'
            "  └ skill body with [CAO Handoff] reference\n"
            "\n"
            "• def add_numbers(a, b):\n"
            "      return a + b\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "def add_numbers(a, b):" in message
        assert "[CAO Handoff]" not in message
        assert "skill body" not in message

    def test_extract_skips_multiple_tool_calls(self):
        """Multiple consecutive tool calls before the final response."""
        output = (
            "› do the task\n"
            '• Called cao-mcp-server.load_skill({"name":"foo"})\n'
            "  └ skill body text\n"
            "• Called cao-mcp-server.list_terminals({})\n"
            '  └ [{"id":"abc"}]\n'
            "• Done — created the function.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "Done" in message
        assert "created the function" in message
        assert "skill body text" not in message
        assert "list_terminals" not in message

    def test_extract_does_not_filter_called_as_english_word(self):
        """A model bullet starting "• Called <english word>" must NOT be filtered.

        The MCP tool-call pattern requires a "<server>.<tool>(" shape.
        Bullets like "• Called attention to the bug" are real model replies
        and must survive extraction. Regression for the Copilot review on
        PR #274 that flagged the previous loose pattern.
        """
        output = (
            "› what did you do?\n"
            "• Called attention to the import bug in main.py and fixed it.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "Called attention to the import bug" in message

    def test_extract_preserves_ambiguous_compact_bullet_group(self):
        """Compact bullet groups are indistinguishable from a legitimate answer."""
        output = (
            "› fix the failing test\n"
            "\n"
            "• Explored src/providers\n"
            "• Ran pytest -q\n"
            "\n"
            "• The bug is in the poll loop.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "Explored src/providers" in message
        assert "Ran pytest -q" in message
        assert "The bug is in the poll loop" in message

    def test_response_marker_returns_none_without_assistant_output(self):
        """A user prompt without a response has no response marker."""
        assert _find_response_marker("› still waiting") is None

    def test_response_marker_handles_final_line_without_newline(self):
        """A marker on the final line is detected without a trailing newline."""
        marker = _find_response_marker("• Complete")

        assert marker is not None
        assert marker.group() == "•"

    def test_extract_skips_one_activity_cell_before_the_reply(self):
        """One complete cell with a reply cell under it is activity (#541).

        Until #541 this shape was kept whole, on the reasoning that one
        tree-formatted bullet could be the answer. Real Codex draws exactly
        this for a turn that ran one command (the capture in
        ``TestCodex541RealCaptures``), and it draws the reply as its own cell.
        """
        output = (
            "› inspect the provider\n"
            "• Explored src/providers\n"
            "  └ Read codex.py\n"
            "\n"
            "• The extraction starts at the wrong marker.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "• The extraction starts at the wrong marker."

    def test_extract_preserves_single_tree_formatted_bullet_at_the_end(self):
        """A tree-formatted group with no cell under it may be the reply, so keep it.

        Passes on main too: it pins behavior main already had.
        """
        output = "› summarize the layout\n" "• Files changed\n" "  └ src/provider.py\n" "\n" "› \n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "• Files changed\n  └ src/provider.py"

    def test_extract_preserves_opening_line_and_tree_formatted_group_at_the_end(self):
        """The last marker is a tree-formatted group: nothing is cut.

        Passes on main too: it pins behavior main already had.
        """
        output = (
            "› summarize the layout\n"
            "• Here is the layout.\n"
            "\n"
            "• Files changed\n"
            "  └ src/provider.py\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message.startswith("• Here is the layout.")
        assert "src/provider.py" in message

    def test_extract_keeps_one_cell_then_prose_whole(self):
        """One cell followed by plain prose is not enough evidence to cut.

        Passes on main too: it pins behavior main already had.
        """
        output = (
            "› inspect the provider\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "\n"
            "The bug is fixed.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message.startswith("• Explored")
        assert message.endswith("The bug is fixed.")

    def test_extract_starts_after_the_last_cell_with_commentary_between(self):
        """Opening line, cell, mid-turn line, cell, reply: only the reply.

        Passes on main too: it pins behavior main already had.
        """
        output = (
            "› fix it\n"
            "• I will look first.\n"
            "\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "\n"
            "• Now the tests.\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ 170 passed\n"
            "\n"
            "• The bug is fixed.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "• The bug is fixed."

    def test_extract_keeps_a_turn_with_no_cells_whole(self):
        """With no activity cell, the first line is the reply.

        Passes on main too: it pins behavior main already had.
        """
        output = "› say hi\n• Called attention to the flaky test and fixed it.\n\n› \n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "• Called attention to the flaky test and fixed it."

    def test_extract_skips_multiple_blank_separated_activity_cells(self):
        """The response starts after the last complete native activity cell."""
        output = (
            "› inspect the provider\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ 170 passed\n"
            "\n"
            "• The bug is fixed.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "• The bug is fixed."

    def test_extract_skips_activity_cells_before_prose_reply(self):
        """A prose reply starts after the last complete native activity cell."""
        output = (
            "› inspect the provider\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ 170 passed\n"
            "\n"
            "The bug is fixed.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "The bug is fixed."

    def test_extract_skips_multiple_tree_rows_before_prose_reply(self):
        """All tree rows in the final activity cell stay before the reply."""
        output = (
            "› inspect the provider\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ pytest -q\n"
            "  └ 170 passed\n"
            "\n"
            "All green.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "All green."

    def test_extract_skips_indented_tree_output_before_prose_reply(self):
        """Indented output belonging to the final tree row is not returned."""
        output = (
            "› inspect the provider\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ 170 passed\n"
            "    3 skipped\n"
            "\n"
            "All green.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "All green."

    def test_extract_skips_three_activity_cells_before_prose_reply(self):
        """All complete activity cells are removed before a prose reply."""
        output = (
            "› inspect the provider\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "\n"
            "• Edited\n"
            "  └ Updated codex.py\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ 170 passed\n"
            "\n"
            "The bug is fixed.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "The bug is fixed."

    def test_extract_skips_interleaved_commentary_and_activity(self):
        """Commentary between complete activity cells stays before the reply boundary."""
        output = (
            "› inspect the provider\n"
            "• Explored\n"
            "  └ Read codex.py\n"
            "I will verify the focused behavior next.\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ 170 passed\n"
            "\n"
            "• The bug is fixed.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "• The bug is fixed."

    def test_extract_preserves_two_consecutive_legitimate_answer_bullets(self):
        """An ambiguous compact answer is preserved rather than truncated."""
        output = (
            "› summarize the fix\n"
            "• Fixed parser\n"
            "• Added regression tests\n"
            "\n"
            "• Verification: all tests pass\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "Fixed parser" in message
        assert "Added regression tests" in message
        assert "Verification: all tests pass" in message

    def test_extract_cuts_a_tree_formatted_bullet_above_another_bullet(self):
        """The cost of #541: this layout is read as one activity cell and a reply.

        If a reply were drawn as two column-0 bullets with a ``└`` row straight
        under the first, the first would be lost. Codex 0.171.0 does not draw a
        reply that way: the reply is one column-0 ``•`` cell, and bullets the
        model writes are indented inside it (``• • first`` / ``  • second`` in
        the capture). A ``└`` anywhere else in a reply does not count.
        """
        output = (
            "› summarize the fix\n"
            "• Files changed\n"
            "  └ src/provider.py\n"
            "\n"
            "• Tests pass\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "• Tests pass"

    def test_extract_does_not_count_mcp_tree_output_as_activity_cells(self):
        """MCP output must not complete neighboring model-reply bullets."""
        output = (
            "› summarize the work\n"
            "• First finding\n"
            '• Called tools.inspect({"path":"src"})\n'
            "  └ inspection result\n"
            "\n"
            "• Second finding\n"
            '• Called tools.verify({"path":"test"})\n'
            "  └ verification result\n"
            "\n"
            "• Conclusion\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "First finding" in message
        assert "Second finding" in message
        assert "Conclusion" in message

    def test_extract_skips_cells_with_bullets_in_their_output_before_prose_reply(self):
        """A bullet in command output does not stop the prose reply from being found.

        The last cell is found among the column-0 markers, so an indented
        marker in a cell's output must not shift that count.

        Passes on main too: it pins behavior main already had.
        """
        output = (
            "› check the items\n"
            "• Ran printf\n"
            "  └ items:\n"
            "      • one\n"
            "\n"
            "• Ran pytest -q\n"
            "  └ 3 passed\n"
            "\n"
            "All green.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "All green."

    def test_extract_does_not_read_a_label_over_a_tree_row_as_a_cell(self):
        """Only a ``•`` row starts an activity cell; a ``codex:`` label never does.

        Passes on main too: it pins behavior main already had.
        """
        output = (
            "› summarize the fix\n"
            "codex: Files changed\n"
            "  └ src/provider.py\n"
            "\n"
            "• Tests pass\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert message == "Files changed\n  └ src/provider.py\n\n• Tests pass"

    def test_extract_preserves_blank_separated_reply_bullets(self):
        """A single reply bullet before a blank line is not an activity prelude."""
        output = (
            "› summarize the fix\n"
            "• The parser now uses structural layout.\n"
            "\n"
            "• English verbs remain valid answer text.\n"
            "\n"
            "› \n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "parser now uses structural layout" in message
        assert "English verbs remain valid" in message


class TestCodex541RealCaptures:
    """Handoff extraction on real panes of Codex 0.171.0 (issue #541).

    Plain ``tmux capture-pane -p -S`` of one session in a 120x45 pane, and one
    with escapes (``-e``):

    - ``codex_541_three_activity_cells_v0171.txt``: Codex's opening line, three
      activity cells (a failed command, a read and listing, a command with
      output), then a three-bullet reply.
    - ``codex_541_one_activity_cell_v0171.txt``: the same pane after a second
      turn: an opening line, ONE activity cell for a command that prints
      nothing, then the reply ``done``.

    Every activity row has a ``└`` row under it, ``└ (no output)`` included, and
    the reply is one ``•`` cell with the completion footer under it.
    """

    ONE_CELL_REPLY = "• done"
    THREE_CELL_REPLY = (
        "• • Tiny Python calculator project: calc.py implements add(a, b).\n"
        "  • Files: calc.py, test_calc.py, and notes.txt.\n"
        "  • Tests couldn’t run (pytest missing); Git shows all three files untracked."
    )

    @staticmethod
    def _provider() -> CodexProvider:
        """A provider in the state ``initialize()`` leaves it in on 0.171.0."""
        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._codex_version = (0, 171, 0)
        provider._ends_turns_with_footer = True
        return provider

    def test_one_activity_cell_turn_returns_only_the_reply(self):
        """Before #541: the opening line, the cell and the reply came back together."""
        output = load_fixture("codex_541_one_activity_cell_v0171.txt")
        assert "• Running both checks now." in output
        assert "  └ (no output)" in output

        assert self._provider().extract_last_message_from_script(output) == self.ONE_CELL_REPLY

    @pytest.mark.parametrize(
        "fixture",
        [
            "codex_541_three_activity_cells_v0171.txt",
            "codex_541_three_activity_cells_v0171_sgr.txt",
        ],
    )
    def test_three_activity_cell_turn_returns_only_the_reply(self, fixture):
        """Three cells were already enough for main to find the reply.

        Passes on main too: it pins behavior main already had.
        """
        output = load_fixture(fixture)

        assert self._provider().extract_last_message_from_script(output) == self.THREE_CELL_REPLY

    def test_every_activity_row_in_the_captures_has_a_tree_row_under_it(self):
        """The structural fact the rule rests on, checked on the captures themselves.

        It reads the fixture and runs no extraction, so it passes on any tree.
        """
        rows = load_fixture("codex_541_one_activity_cell_v0171.txt").split("\n")
        cells = [
            index
            for index, row in enumerate(rows)
            if row.startswith(("• Exited", "• Explored", "• Ran "))
        ]
        assert len(cells) == 4
        for index in cells:
            assert rows[index + 1].startswith("  └ "), rows[index]

    def test_the_footer_is_dropped_only_once_the_version_is_known(self):
        """A provider that never ran ``initialize()`` has no version, so it keeps the row."""
        output = load_fixture("codex_541_one_activity_cell_v0171.txt")
        provider = CodexProvider("test1234", "test-session", "window-0")

        message = provider.extract_last_message_from_script(output)

        assert message.startswith(self.ONE_CELL_REPLY)
        assert message.endswith("Worked for 4s • 3:52 PM")

    def test_a_reply_that_ends_with_a_time_keeps_it(self):
        """A bare clock is a footer only on the releases that drew one (0.156 to 0.158).

        Passes on main too: it pins behavior main already had.
        """
        output = "› when is it\n• The standup is at\n  4:19 PM\n\n› \n"

        message = self._provider().extract_last_message_from_script(output)

        assert message == "• The standup is at\n  4:19 PM"


class TestCodex541ReplyCellIsNotActivity:
    """A ``└`` inside the reply is not an activity cell (review of #1528).

    Codex 0.171.0 draws each activity cell and the reply at column 0, and
    indents everything the model writes in the reply, bullets included. So a
    file tree the model drew, or a cell it quoted, sits inside the reply cell.

    The panes are the real one-command capture with its last turn replaced by
    a turn written here in the same layout. None of these turns was captured.
    """

    TREE_REPLY = (
        "• A typical layout:\n"
        "\n"
        "  mypkg/\n"
        "  ├── pyproject.toml\n"
        "  └── src/\n"
        "\n"
        "  • pyproject.toml holds the metadata.\n"
        "  • src/ holds the code."
    )
    QUOTED_CELL_REPLY = (
        "• Codex draws a command like this:\n"
        "\n"
        "  • Ran true\n"
        "    └ (no output)\n"
        "\n"
        "  • That row is activity, not the answer."
    )
    ONE_COMMAND = "• Checking.\n\n• Ran true\n  └ (no output)\n\n"
    TWO_COMMANDS = ONE_COMMAND + "• Ran ls\n  └ calc.py\n    notes.txt\n\n"

    @staticmethod
    def _pane(turn: str) -> str:
        """The real capture with ``turn`` in place of its last turn."""
        capture = load_fixture("codex_541_one_activity_cell_v0171.txt")
        head = capture[: capture.rindex("› Run true")]
        tail = capture[capture.rindex("› Ask Codex to do anything") :]
        return f"{head}› a question\n\n\n{turn}\n\n  Worked for 4s • 3:52 PM\n\n{tail}"

    @staticmethod
    def _extract(pane: str) -> str:
        return TestCodex541RealCaptures._provider().extract_last_message_from_script(pane)

    @pytest.mark.parametrize("commands", ["", ONE_COMMAND, TWO_COMMANDS], ids=["0", "1", "2"])
    def test_a_file_tree_in_the_reply_does_not_cut_it(self, commands):
        """With no command this was whole before #541; with commands it was cut on main too."""
        assert self._extract(self._pane(commands + self.TREE_REPLY)) == self.TREE_REPLY

    def test_a_file_tree_with_escape_codes_does_not_cut_it(self):
        """Escapes are stripped before the layout is read, so this is the same pane.

        Passes on main too: it pins behavior main already had.
        """
        dimmed = "\n".join(
            f"\x1b[2m{row}\x1b[0m" if "├" in row or "└" in row else row
            for row in self.TREE_REPLY.split("\n")
        )
        assert self._extract(self._pane(dimmed)) == self.TREE_REPLY

    def test_a_quoted_activity_cell_in_the_reply_does_not_cut_it(self):
        """The turn ran no command. Passes on main too: it pins behavior main already had."""
        assert self._extract(self._pane(self.QUOTED_CELL_REPLY)) == self.QUOTED_CELL_REPLY

    def test_bullets_in_command_output_are_not_the_reply(self):
        """The reply starts at the next column-0 marker, not at an indented one."""
        turn = "• Checking.\n\n• Ran printf\n  └ items:\n      • one\n      • two\n\n• done"
        assert self._extract(self._pane(turn)) == "• done"

    def test_a_multi_line_command_summary_is_still_a_cell(self):
        """``│`` rows sit between the summary and the ``└`` row of a multi-line command.

        The ``│`` rows are as codex_approval_long_preview_raw.txt draws them
        while the command waits for approval. The finished cell, with a ``└``
        row under them, was not captured.
        """
        turn = (
            "• Writing the script.\n"
            "\n"
            "• Ran bash -lc 'cat > migrate.sh <<'\"'\"'SCRIPT'\"'\"'\n"
            "  │ #!/usr/bin/env bash\n"
            "  │ … +9 lines\n"
            "  └ (no output)\n"
            "\n"
            "• done"
        )
        assert self._extract(self._pane(turn)) == "• done"

    def test_column_0_bullets_each_with_a_tree_row_are_still_read_as_cells(self):
        """The case that stays undecidable: this is what activity cells look like.

        Passes on main too: it pins behavior main already had.
        """
        turn = (
            "• The project has these directories:\n"
            "\n"
            "• src\n"
            "  └ main.py\n"
            "\n"
            "• tests\n"
            "  └ test_main.py\n"
            "\n"
            "• That is the basic structure."
        )
        assert self._extract(self._pane(turn)) == "• That is the basic structure."

    EDIT_CELL = "• Edited note.txt (+1 -1)\n    1 -hello\n    1 +goodbye\n\n"

    def test_an_edit_cell_has_no_tree_row_and_is_not_counted(self):
        """A known limit: a one-file edit stays in front of the reply.

        The rows are as codex_approval_edits_raw.txt (0.147.0) draws an edit
        that waits for approval: the diff under the summary and no ``└`` row.
        A finished edit cell was not captured on any release.

        Main returned the whole turn for both, because it needed two cells.
        """
        rows = load_fixture("codex_approval_edits_raw.txt").split("\n")
        at = rows.index("• Edited note.txt (+1 -1)")
        assert "\n".join(rows[at : at + 4]) + "\n" == self.EDIT_CELL

        after_a_command = self.ONE_COMMAND + self.EDIT_CELL + "• done"
        assert self._extract(self._pane(after_a_command)) == self.EDIT_CELL + "• done"

        edit_only = "• Changing it.\n\n" + self.EDIT_CELL + "• done"
        assert self._extract(self._pane(edit_only)) == edit_only


class TestCodex541SummaryCutByTmux:
    """A row that tmux cut at the pane width does not hide a cell (review of #1528).

    CAO creates a pane 220 columns wide. When a narrower terminal attaches,
    tmux cuts every row that is now too long, and a capture that does not
    join them returns the rest of the row as a row of its own, starting in
    the first column. The handoff result is read that way.

    The cut rows are what tmux 3.8 gives for these turns after a resize from
    220 to 31 columns, or to 26 for the multi-line command. The panes are the
    real one-command capture with its last turn replaced, as in the class
    above. The last two tests hold no cut row: they check what must not be
    taken for one.

    Each test says whether it passes on main, which looked for the tree row
    anywhere in a cell and needed two cells.
    """

    EXPLORED = "• Checking.\n\n• Explored\n  └ Read a.py\n\n"

    @staticmethod
    def _extract(turn: str) -> str:
        pane = TestCodex541ReplyCellIsNotActivity._pane(turn)
        return TestCodex541RealCaptures._provider().extract_last_message_from_script(pane)

    def test_a_cut_summary_on_the_last_of_two_cells(self):
        """Passes on main too; the column-0 rule alone returned the cell with the reply."""
        turn = (
            self.EXPLORED + "• Ran rg -n x src/a.py test/pro\n"
            "viders/b.py\n"
            "  └ 3 matches\n"
            "\n"
            "• done"
        )
        assert self._extract(turn) == "• done"

    def test_a_cut_summary_on_the_only_cell(self):
        """Fails on main, which returned the whole turn for any one-cell turn."""
        turn = (
            "• Checking.\n"
            "\n"
            "• Ran rg -n x src/a.py test/pro\n"
            "viders/b.py\n"
            "  └ 3 matches\n"
            "\n"
            "• done"
        )
        assert self._extract(turn) == "• done"

    def test_a_summary_cut_in_front_of_a_space(self):
        """The rest of the row then starts with that space, in column 1.

        Passes on main too, as the test above does.
        """
        turn = (
            self.EXPLORED + "• Ran rg -n x src/a.py te/bb.py\n"
            " test/providers/c.py\n"
            "  └ 3 matches\n"
            "\n"
            "• done"
        )
        assert self._extract(turn) == "• done"

    def test_a_cut_summary_and_a_cut_command_row(self):
        """Passes on main too, as the first test does."""
        turn = (
            self.EXPLORED + "• Ran bash -lc 'cat > migr\n"
            "ate.sh <<'\"'\"'SCRIPT'\"'\"'\n"
            "  │ #!/usr/bin/env bash --\n"
            "norc\n"
            "  │ … +9 lines\n"
            "  └ (no output)\n"
            "\n"
            "• done"
        )
        assert self._extract(turn) == "• done"

    def test_rows_codex_indents_are_not_the_rest_of_a_cut_row(self):
        """A reply whose text runs on into a tree is still the reply, not a cell.

        Fails on main, which cut this reply after one command.
        """
        reply = (
            "• The layout:\n"
            "  mypkg/\n"
            "  ├── pyproject.toml\n"
            "  └── src/\n"
            "\n"
            "  That is all of it."
        )
        turn = TestCodex541ReplyCellIsNotActivity.ONE_COMMAND + reply
        assert self._extract(turn) == reply

    def test_a_blank_row_is_not_the_rest_of_a_cut_row(self):
        """A tree under a blank row belongs to the text, not to a summary.

        Passes on main too: it pins behavior main already had.
        """
        turn = "• Files:\n\n  └ a.py\n\n• done"
        assert self._extract(turn) == turn

    def test_a_summary_cut_in_front_of_two_spaces_is_not_recognized(self):
        """A known limit: the rest starts in column 2, where Codex draws its own rows.

        The rows are what tmux 3.8 gives at 31 columns. Main returned ``• done``,
        because it looked for the tree row anywhere in the cell.
        """
        cell = "• Ran grep -n 'alpha beta gamma\n  delta' src/file.py\n  └ 1 match\n\n"
        assert self._extract(self.EXPLORED + cell + "• done") == cell + "• done"

    def test_command_rows_with_no_tree_row_under_them_are_not_a_cell(self):
        """A box of ``│`` rows in column 0 under a line, with no ``└`` row: nothing is cut.

        Passes on main too: it pins behavior main already had.
        """
        box = "".join(f"│ line {number} │\n" for number in range(12))
        turn = f"• Running the script.\n{box}╰────╯\n\n• done"
        assert self._extract(turn) == turn

    def test_a_bullet_is_not_the_rest_of_a_cut_row(self):
        """Not a layout Codex 0.171.0 draws: a bullet one column in, over a tree row.

        Fails on main, which cut this reply after one command.
        """
        reply = "• Two parts:\n • src\n   └ main.py\n\n  That is all of it."
        turn = TestCodex541ReplyCellIsNotActivity.ONE_COMMAND + reply
        assert self._extract(turn) == reply


class TestCodexActivityCellTreeRowEnd:
    """The rows under an activity summary are walked once each (review of #1528).

    The cut-row rule was first written as one regex with a repeat inside a
    repeat. One version of it doubled its work with every ``│`` row; the next
    did not, but the repo's ReDoS guard and CodeQL both rejected its shape,
    CodeQL for a newline followed by many ``│`` rows. The walk has no regex,
    so there is nothing to backtrack; these tests pin its results and how
    much of the text it reads.
    """

    @pytest.mark.parametrize(
        "cell_tail, expected",
        [
            ("\n  └ (no output)\n\n• done", 17),
            ("\n  └ (no output)", 16),
            ("\n  │ #!/usr/bin/env bash\n  │ … +9 lines\n  └ ok\n", 47),
            ("\nviders/b.py\n  └ 3 matches\n", 27),
            ("\n test/providers/c.py\n  └ 3 matches\n", 36),
            ("\nate.sh\n  │ bash --\nnorc\n  └ ok\n", 32),
            ("\n└ a\n└ b\n", 5),
            ("", None),
            ("  └ not on the next row", None),
            ("\n", None),
            ("\n\n  └ a.py\n", None),
            ("\n  delta' src/file.py\n  └ 1 match\n", None),
            ("\n • src\n   └ main.py\n", None),
            ("\n  │ a row and then nothing", None),
            ("\nviders/b.py", None),
        ],
    )
    def test_where_the_tree_row_ends(self, cell_tail, expected):
        assert _activity_cell_tree_row_end(cell_tail) == expected

    MANY_ROWS_SCRIPT = """
import sys
from cli_agent_orchestrator.providers.codex import _activity_cell_tree_row_end, _find_response_marker

for row in ("│\\n", " │\\n", "│ line │\\n", "x\\n"):
    for rows in (20, 25, 30, 5000):
        cell_tail = "\\n" + row * rows
        assert _activity_cell_tree_row_end(cell_tail) is None, (row, rows)
        assert _activity_cell_tree_row_end(cell_tail + "  └ ok\\n") == len(cell_tail) + 7, (row, rows)
        pane = "• Running the script." + cell_tail + "\\n• done"
        assert _find_response_marker(pane).start() == 0, (row, rows)
print("ok")
"""

    def test_many_rows_and_no_tree_row(self):
        """CodeQL's input: a newline, then many ``│`` rows, and no ``└`` row after them.

        Run in a child process with a deadline, so a rule that backtracks on
        these rows fails this test within the deadline and cannot hang the run.
        """
        source_root = Path(cli_agent_orchestrator.__file__).parents[1]
        result = subprocess.run(
            [sys.executable, "-c", self.MANY_ROWS_SCRIPT],
            env={**os.environ, "PYTHONPATH": str(source_root)},
            capture_output=True,
            text=True,
            timeout=60,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "ok"

    @pytest.mark.parametrize("rows", [3, 12])
    def test_each_row_is_read_once(self, rows):
        """One search for a row end per row, and no character is copied twice.

        The row counts are small on purpose: nothing in this process can be
        slow on them, whatever reads the rows.

        The searches are for the ``│`` rows, the bottom of the box, and the end
        of the text. A rule that is not a walk over the rows makes none.
        """

        class CountingText(str):
            finds = 0
            copied = 0

            def find(self, *args):
                CountingText.finds += 1
                return super().find(*args)

            def __getitem__(self, key):
                piece = super().__getitem__(key)
                CountingText.copied += len(piece)
                return piece

        cell_tail = CountingText("\n" + "│ line │\n" * rows + "╰──╯\n")

        assert _activity_cell_tree_row_end(cell_tail) is None
        assert CountingText.finds == rows + 2
        assert CountingText.copied <= len(cell_tail)


class TestCodexV0111Extraction:
    """Extraction tests for Codex v0.111.0+ footer format."""

    def test_extract_bullet_with_v0111_footer(self):
        """Extract response when v0.111.0 footer (suggestion hint) is present."""
        output = (
            "› fix the bug\n"
            "• I've fixed the issue in main.py by correcting the import.\n"
            "\n"
            "› Find and fix a bug in @filename\n"
            "\n"
            "  gpt-5.3-codex high · 98% left · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "I've fixed the issue" in message
        # Suggestion hint should not leak into extracted output
        assert "Find and fix a bug" not in message
        assert "gpt-5.3-codex" not in message

    def test_extract_multi_turn_with_v0111_footer(self):
        """Extract last response from multi-turn with v0.111.0 footer."""
        output = (
            "› first question\n"
            "• First answer.\n"
            "\n"
            "› second question\n"
            "• Second answer with details.\n"
            "\n"
            "› Write tests for @main.py\n"
            "\n"
            "  gpt-5.3-codex high · 95% left · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "First answer" not in message
        assert "Second answer with details." in message
        assert "Write tests" not in message

    def test_extract_double_blank_between_hint_and_status(self):
        """Suggestion hint must not leak when 2 blank lines separate it from status bar."""
        output = (
            "› fix the bug\n"
            "• I've fixed the issue in main.py by correcting the import.\n"
            "\n"
            "› Find and fix a bug in @filename\n"
            "\n"
            "\n"
            "  gpt-5.3-codex high · 98% left · ~/project\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)

        assert "I've fixed the issue" in message
        assert "Find and fix a bug" not in message


class TestCodexProviderMisc:
    def test_exit_cli(self):
        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.exit_cli() == "/exit"

    def test_cleanup(self):
        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.cleanup()
        assert provider._initialized is False

    def test_extract_last_message_without_trailing_prompt(self):
        output = "You do thing\nassistant: Hello\nSecond line\n"
        provider = CodexProvider("test1234", "test-session", "window-0")
        message = provider.extract_last_message_from_script(output)
        assert message == "Hello\nSecond line"

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_dispatch_context_uses_one_baseline_and_redelivery_keeps_logical_id(
        self, mock_get_backend
    ):
        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._ends_turns_with_footer = True
        backend = MagicMock()
        backend.get_history.return_value = "› old message\n› Ask Codex to do anything\n"
        mock_get_backend.return_value = backend

        provider.notify_status_buffer_reset(4)
        provider.mark_input_received()
        logical_id = provider._logical_dispatch_id
        provider.record_dispatched_message("new message")
        provider.mark_redelivery_received()
        provider.record_dispatched_message("new message")

        assert provider._logical_dispatch_id == logical_id
        assert provider._attribution_available is True
        assert backend.get_history.call_count == 2
        assert all(
            call.kwargs["visible_only"] is True and call.kwargs["strip_escapes"] is True
            for call in backend.get_history.call_args_list
        )

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_failed_baseline_disables_attribution_without_raising(self, mock_get_backend):
        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._ends_turns_with_footer = True
        mock_get_backend.return_value.get_history.side_effect = RuntimeError("capture failed")

        provider.notify_status_buffer_reset(2)
        provider.mark_input_received()
        provider.record_dispatched_message("message")

        assert provider._attribution_available is False
        assert provider._dispatch_message is None


TRUST_V1 = "allow Codex to work in this folder without asking for approval.\n"
TRUST_V2 = (
    "Do you trust the contents of this directory?\n"
    "› 1. Yes, continue\n"
    "  2. No, quit\n"
    "Press enter to continue\n"
)
UPDATE_DIALOG = (
    "✨ Update available! 0.142.5 -> 0.144.5\n"
    "1. Update now (runs npm install -g @openai/codex)\n"
    "2. Skip\n"
    "3. Skip until next version\n"
    "Press enter to continue\n"
)


# Codex 0.180.0 startup, in order. The first frame looks ready, and the trust dialog comes
# after it; the others are what a trusted folder shows once startup is over.
_V0180_HEAD = "  >_ OpenAI Codex (v0.180.0)\n     /tmp/demo\n"
_V0180_COMPOSER = f"{'─' * 40}\n› Ask Codex to do anything\n{'─' * 40}\n"
V0180_BEFORE_TRUST = f"{_V0180_HEAD}\n{_V0180_COMPOSER}  ? for shortcuts\n"
V0180_READY = {
    "yolo": f"{_V0180_HEAD}  permissions: YOLO mode\n\n{_V0180_COMPOSER}  ? for shortcuts\n",
    "status line": (
        f"{_V0180_HEAD}\n{_V0180_COMPOSER}  dummy default · /tmp/demo\n"
        "  ← for agents · ? for shortcuts\n"
    ),
    "no status line": f"{_V0180_HEAD}\n{_V0180_COMPOSER}  ← for agents · ? for shortcuts\n",
    "v0145": load_fixture("codex_v0145_idle_output.txt"),
}
READY = V0180_READY["status line"]
LOGIN_MENU = (
    "Welcome to Codex, OpenAI's command-line coding agent\n"
    "› 1. Sign in with ChatGPT\n"
    "  2. Sign in with Device Code\n"
    "  Press enter to continue\n"
)


class TestWorkspaceTrustOptOut:
    """``workspace_trust.auto_accept`` and its per-profile restriction (#2227)."""

    @pytest.fixture(autouse=True)
    def _isolated(self, tmp_path, monkeypatch):
        self.settings = tmp_path / "settings.json"
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.SETTINGS_FILE", self.settings
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.providers.codex.CAO_HOME_DIR", tmp_path / "cao-home"
        )
        with (
            patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock),
            patch(
                "cli_agent_orchestrator.providers.codex.wait_for_shell",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "cli_agent_orchestrator.providers.codex.wait_until_status",
                new=AsyncMock(return_value=True),
            ),
            patch("cli_agent_orchestrator.providers.codex.get_backend") as backend,
        ):
            codex_launched(backend)
            self.backend = backend.return_value
            yield

    def _server(self, value) -> None:
        self.settings.write_text(json.dumps({"workspace_trust": {"auto_accept": value}}))

    async def _initialize(self, profile_value=None):
        provider = self.provider = self._provider()
        profile = AgentProfile(
            name="worker",
            description="d",
            provider_init_timeout=2,  # bounds a run that never leaves the dialog
            workspace_trust_auto_accept=profile_value,
        )
        with patch(
            "cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile",
            return_value=profile,
        ):
            return await provider.initialize()

    @staticmethod
    def _provider() -> CodexProvider:
        return CodexProvider("test1234", "test-session", "window-0", agent_profile="worker")

    def _typed(self) -> list[str]:
        """Text sent to the pane after the warm-up and the launch command."""
        return [call.args[2] for call in self.backend.send_keys.call_args_list][2:]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "server, profile, accepted",
        [
            (None, None, True),
            (None, True, True),
            (None, False, False),
            (True, None, True),
            (True, False, False),
            (False, None, False),
            (False, False, False),
            # A profile cannot lift the server restriction.
            (False, True, False),
        ],
    )
    async def test_profile_can_only_restrict_the_server_setting(self, server, profile, accepted):
        if server is not None:
            self._server(server)
        self.backend.get_history.side_effect = frames(TRUST_V2, READY)

        if accepted:
            assert await self._initialize(profile) is True
            self.backend.send_special_key.assert_called_once_with(
                "test-session", "window-0", "Enter"
            )
        else:
            with pytest.raises(ProviderError, match="workspace_trust"):
                await self._initialize(profile)
            self.backend.send_special_key.assert_not_called()
        assert self._typed() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "dialog", [TRUST_V1, TRUST_V2, load_fixture("codex_trust_dialog_v0167.txt")]
    )
    async def test_every_dialog_wording_fails_without_a_key(self, dialog):
        self._server(False)
        self.backend.get_history.return_value = dialog

        with pytest.raises(ProviderError, match="workspace_trust.auto_accept"):
            await self._initialize()

        self.backend.send_special_key.assert_not_called()
        assert self._typed() == []

    @pytest.mark.asyncio
    async def test_the_error_names_the_profile_when_only_the_profile_restricts(self):
        self.backend.get_history.return_value = TRUST_V2

        with pytest.raises(ProviderError, match="workspace_trust_auto_accept: false.*'worker'"):
            await self._initialize(False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ready", V0180_READY.values(), ids=V0180_READY.keys())
    @pytest.mark.parametrize("server", [True, False])
    async def test_an_already_trusted_folder_starts_under_both_settings(self, server, ready):
        self._server(server)
        self.backend.get_history.side_effect = frames(V0180_BEFORE_TRUST, ready)

        assert await self._initialize() is True

        self.backend.send_special_key.assert_not_called()
        assert self._typed() == []

    @pytest.mark.asyncio
    async def test_a_dialog_drawn_after_the_handler_settled_fails_the_same_way(self):
        self._server(False)
        # A finished frame for the handler, then the dialog for the post-readiness read.
        self.backend.get_history.side_effect = frames(READY, TRUST_V2)

        with pytest.raises(ProviderError, match="workspace_trust.auto_accept"):
            await self._initialize()

        self.backend.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_composer_drawn_before_the_dialog_is_not_ready(self):
        """Codex 0.180 shows it for seconds on a loaded host, longer than any fixed wait."""
        self._server(False)
        self.backend.get_history.side_effect = frames(*[V0180_BEFORE_TRUST] * 8, TRUST_V2)

        with pytest.raises(ProviderError, match="asks whether to trust"):
            await self._initialize()

        self.backend.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("server", [True, False])
    @pytest.mark.parametrize("native", [None, TerminalStatus.IDLE])
    async def test_no_reader_sees_ready_before_the_trust_check_is_over(self, server, native):
        """The inbox delivers on IDLE, so an early IDLE lets a message answer the dialog."""
        self._server(server)
        self.backend.get_native_status.return_value = native
        seen = []
        history = frames(V0180_BEFORE_TRUST, V0180_BEFORE_TRUST, READY)

        def read(*args, **kwargs):
            frame = history()
            if len(seen) < 2:
                seen.append(self.provider.get_status_from_screen(frame.splitlines()))
            return frame

        self.backend.get_history.side_effect = read

        assert await self._initialize() is True
        if server:
            assert seen[0] == TerminalStatus.IDLE
        else:
            assert seen == [TerminalStatus.PROCESSING] * 2
        assert self.provider.get_status_from_screen(READY.splitlines()) == TerminalStatus.IDLE

    @pytest.mark.asyncio
    async def test_a_start_that_never_shows_it_is_complete_fails(self):
        self._server(False)
        self.backend.get_history.return_value = V0180_BEFORE_TRUST

        with pytest.raises(ProviderError, match="past its trust check"):
            await self._initialize()

        self.backend.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_idle_gap_after_an_update_dialog_does_not_skip_the_check(self):
        self._server(False)
        self.backend.get_history.side_effect = frames(
            UPDATE_DIALOG, *[V0180_BEFORE_TRUST] * 4, TRUST_V2
        )
        with patch(
            "cli_agent_orchestrator.providers.codex.get_server_settings",
            return_value={"startup_prompt_handler_timeout": 0, "provider_init_timeout": 2},
        ):
            with pytest.raises(ProviderError, match="asks whether to trust"):
                await self._initialize()

        self.backend.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("server", [True, False])
    async def test_the_login_menu_starts_only_when_a_later_dialog_may_be_accepted(self, server):
        self._server(server)
        self.backend.get_history.return_value = LOGIN_MENU

        if server:
            assert await self._initialize() is True
        else:
            with pytest.raises(ProviderError, match="sign-in menu"):
                await self._initialize()
        self.backend.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("server, enters", [(True, 1), (False, 0)])
    async def test_the_update_dialog_gets_no_enter_when_a_trust_dialog_could_take_it(
        self, server, enters
    ):
        """'3' can close the update dialog by itself, before the pane shows it."""
        self._server(server)
        self.backend.get_history.side_effect = frames(UPDATE_DIALOG, READY)

        assert await self._initialize() is True

        assert self._typed() == ["3"]
        assert self.backend.send_special_key.call_count == enters

    @pytest.mark.asyncio
    @pytest.mark.parametrize("after", [[TRUST_V2], [UPDATE_DIALOG, "", TRUST_V2]])
    async def test_a_trust_dialog_after_the_update_dialog_fails_without_a_key(self, after):
        self._server(False)
        self.backend.get_history.side_effect = frames(UPDATE_DIALOG, *after)

        with pytest.raises(ProviderError, match="asks whether to trust"):
            await self._initialize()

        assert self._typed() == ["3"]
        self.backend.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_ready_looking_shell_prompt_is_held_before_the_launch(self):
        """The monitor keeps an IDLE it read from a `❯` prompt until new output arrives."""
        self._server(False)
        self.backend.get_history.return_value = TRUST_V2
        seen = []

        def warm_up(_session, _window, text, **_kwargs):
            if text == "echo ready":
                seen.append(self.provider.get_status("ready\n❯ "))

        self.backend.get_native_status.return_value = None
        self.backend.send_keys.side_effect = warm_up

        with pytest.raises(ProviderError):
            await self._initialize()

        assert seen == [TerminalStatus.PROCESSING]

    @pytest.mark.parametrize(
        "below, complete",
        [
            ("  ? for shortcuts\n", False),
            ("  ? for shortcuts      ⚠ 1 warning · f2 to view\n", False),
            ("  ⚠ 1 warning · f2 to view\n  ? for shortcuts\n", False),
            ("  ⚠ 1 warning   ? for shortcuts\n", False),
            ("  ⚠ 1 MCP server failed · /mcp to view\n  ? for shortcuts\n", False),
            ("", False),
            ("  ? for shortcuts                    100% context left\n", True),
            ("  gpt-5.6-sol medium · Context 100% left\n", True),
            ("  dummy default · ~/demo\n", True),
            ("  dummy default · /tmp/demo · main\n", True),
            ("  ← for agents ⚠ 1 warning · f2 to view\n", True),
            ("  ⚠ 1 MCP server failed · /mcp\n  ? for shortcuts\n", False),
            ("  dummy default · /tmp/demo        ⚠ 1 warning · f2 to view\n", True),
            ("  dummy default · /tmp/demo   ? for shortcuts\n", True),
            ("  dummy default · /tmp/My Project\n", True),
            ("  dummy default · ~/My Project · main\n", True),
            ("  dummy default · ~\n", True),
            ("  dummy default · /work\n", True),
            ("  dummy default · /work        ⚠ 1 warning · f2 to view\n", True),
        ],
    )
    def test_only_known_rows_show_that_startup_is_complete(self, below, complete):
        for head in ("", "dummy default · ~/old\n"):  # A row above the composer is no proof.
            assert _startup_is_complete(f"{head}\n› \n{below}") is complete


class TestCodexProviderTrustPrompt:
    """Tests for Codex workspace trust prompt handling."""

    _COMPOSER_V0167 = "\n› Ask Codex to do anything\n" "  GPT-6.1-Sol default · /tmp/demo\n"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_accepts_v0167_dialog(self, mock_backend, mock_sleep):
        mock_backend.return_value.get_history.return_value = load_fixture(
            "codex_trust_dialog_v0167.txt"
        )
        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 100.0),
        ):
            await provider._handle_trust_prompt(outer_timeout=2.0)

        mock_backend.return_value.send_special_key.assert_called_once_with(
            "test-session", "window-0", "Enter"
        )
        mock_backend.return_value.send_keys.assert_not_called()

    @pytest.mark.parametrize("stale", ["v1", "v2"])
    def test_live_startup_block_bare_trust_folder_header_below_older_wording_is_transitional(
        self, stale
    ):
        older = {
            "v1": TestLiveStartupBlock._TRUST_V1 + self._COMPOSER_V0167,
            "v2": TestLiveStartupBlock._TRUST_V2,
        }[stale]

        assert _live_startup_block(older + "  Trust this folder?\n") == "transitional"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_settles_on_composer_below_dialog_accepted_by_operator(
        self, mock_backend, mock_sleep
    ):
        mock_backend.return_value.get_history.return_value = (
            load_fixture("codex_trust_dialog_v0167.txt") + self._COMPOSER_V0167
        )
        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 100.0),
        ):
            result = await provider._handle_trust_prompt(outer_timeout=2.0)

        assert result == "settled"
        mock_backend.return_value.send_special_key.assert_not_called()

    @staticmethod
    def _dialog_with_cancel(option, word):
        return (
            load_fixture("codex_trust_dialog_v0167.txt")
            .replace("2. Back to Agent Command Center", f"2. {option}")
            .replace("enter continue · esc back", f"enter continue · esc {word}")
        )

    @pytest.mark.parametrize(
        ("option", "word"),
        [("Quit", "quit"), ("Keep current directory", "cancel")],
    )
    def test_live_startup_block_trust_folder_dialog_with_other_cancel_words(self, option, word):
        assert _live_startup_block(self._dialog_with_cancel(option, word)) == "trust"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_accepts_esc_quit_dialog(self, mock_backend, mock_sleep):
        mock_backend.return_value.get_history.return_value = self._dialog_with_cancel(
            "Quit", "quit"
        )
        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 100.0),
        ):
            await provider._handle_trust_prompt(outer_timeout=2.0)

        mock_backend.return_value.send_special_key.assert_called_once_with(
            "test-session", "window-0", "Enter"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("screen", "wording"),
        [
            ("v1", "v1"),
            ("v2", "v2"),
            ("v3", "v3"),
        ],
    )
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_logs_the_wording_of_the_dialog_header(
        self, mock_backend, mock_sleep, screen, wording, caplog
    ):
        screens = {
            "v1": TestLiveStartupBlock._TRUST_V1,
            "v2": TestLiveStartupBlock._TRUST_V2,
            "v3": load_fixture("codex_trust_dialog_v0167.txt"),
        }
        mock_backend.return_value.get_history.return_value = screens[screen]
        provider = CodexProvider("test1234", "test-session", "window-0")
        with (
            caplog.at_level(logging.INFO),
            patch(
                "cli_agent_orchestrator.providers.codex.time",
                fake_clock(0.0, 0.0, 0.0, 0.0, 100.0),
            ),
        ):
            await provider._handle_trust_prompt(outer_timeout=2.0)

        assert f"trust prompt ({wording}) detected" in caplog.text

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_with_trust_prompt_v0167(
        self, mock_backend, mock_wait_shell, mock_wait_status
    ):
        mock_wait_shell.return_value = True
        codex_launched(mock_backend)
        mock_wait_status.return_value = True
        mock_backend.return_value.get_history.side_effect = frames(
            load_fixture("codex_trust_dialog_v0167.txt"), SETTLED
        )
        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock):
            result = await provider.initialize()

        assert result is True
        mock_backend.return_value.send_special_key.assert_called_once_with(
            "test-session", "window-0", "Enter"
        )

    @pytest.mark.parametrize("initialized", [False, True])
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_trust_prompt_v0167_is_waiting(self, mock_backend, initialized):
        mock_backend.return_value.get_pane_current_command.return_value = "codex"
        output = load_fixture("codex_trust_dialog_v0167.txt")
        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = initialized
        provider.shell_baseline = "zsh"

        # Neither the placeholder ABOVE the dialog nor its numbered selector
        # is the idle composer. The active trust dialog owns this frame.
        assert not _has_startup_idle_composer(output)
        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.parametrize(
        ("case", "expected"),
        [
            ("live", "trust"),
            ("composer_below", "composer"),
            ("header_only", "transitional"),
            ("header_below_composer", "transitional"),
            ("footer_above_header", "transitional"),
            ("shared_footer_only", "transitional"),
            ("wrapped", "trust"),
            ("login_below", "login"),
            ("update_below", "update"),
        ],
    )
    def test_live_startup_block_v0167(self, case, expected):
        dialog = load_fixture("codex_trust_dialog_v0167.txt")
        header = "  Trust this folder?\n"
        screens = {
            "live": dialog,
            "composer_below": dialog + self._COMPOSER_V0167,
            "header_only": header,
            "header_below_composer": self._COMPOSER_V0167 + header,
            "footer_above_header": "enter continue · esc back\n" + header,
            "shared_footer_only": header + "Press enter to continue\n",
            "wrapped": dialog.replace("/tmp/demo", "/tmp/de\n  mo")
            .replace("permission settings.", "permission\n  settings.")
            .replace("enter continue · esc back", "enter continue ·\n  esc back"),
            "login_below": header + TestLiveStartupBlock._LOGIN,
            "update_below": header + TestLiveStartupBlock._UPDATE,
        }

        assert _live_startup_block(screens[case]) == expected

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_v0167_header_above_login_sends_no_key(
        self, mock_backend, mock_sleep
    ):
        mock_backend.return_value.get_history.return_value = (
            "Trust this folder?\n" + TestLiveStartupBlock._LOGIN
        )
        provider = CodexProvider("test1234", "test-session", "window-0")

        assert await provider._handle_trust_prompt(outer_timeout=2.0) == "settled"
        mock_backend.return_value.send_special_key.assert_not_called()
        mock_backend.return_value.send_keys.assert_not_called()

    @pytest.mark.parametrize("quoted", [False, True])
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_trust_v0167_in_scrollback_does_not_false_positive(
        self, mock_backend, quoted
    ):
        mock_backend.return_value.get_pane_current_command.return_value = "codex"
        output = (
            '• The dialog says "Trust this folder?" and remembers your choice.\n'
            if quoted
            else load_fixture("codex_trust_dialog_v0167.txt")
        ) + self._COMPOSER_V0167
        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = "zsh"

        assert provider.get_status(output) != TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.parametrize("variant", ["v1", "v2", "v0167"])
    def test_live_startup_block_trust_variants(self, variant):
        screens = {
            "v1": TestLiveStartupBlock._TRUST_V1,
            "v2": "Do you trust the contents of this directory?\nPress enter to continue\n",
            "v0167": load_fixture("codex_trust_dialog_v0167.txt"),
        }

        assert _live_startup_block(screens[variant]) == "trust"

    @pytest.mark.parametrize(
        "placeholder",
        [
            "Explain this codebase",
            "Summarize recent commits",
            "Implement {feature}",
            "Find and fix a bug in @filename",
            "Write tests for @filename",
            "Improve documentation in @filename",
            "Run /review on my current changes",
            "Use /skills to list available skills",
        ],
    )
    def test_v0145_idle_composer_placeholders(self, placeholder):
        output = (
            f"OpenAI Codex (v0.145.0)\n› {placeholder}\n"
            "  gpt-5.6-sol medium · Context 100% left\n"
        )

        assert _has_startup_idle_composer(output) is True

    def test_v0149_idle_composer_placeholder(self):
        """Codex 0.149's new glyph/copy is a ready composer, not a timeout."""
        output = (
            "OpenAI Codex (v0.149.0)\n"
            "» Ask Codex to do anything\n\n"
            "  gpt-5.6-sol ultra · /private/tmp/cao-smoke\n"
        )

        assert _has_startup_idle_composer(output) is True

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.providers.codex.time",
        new_callable=lambda: fake_clock(0.0, 0.0, 0.0),
    )
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_returns_on_v0149_idle_composer(
        self, mock_backend, mock_error, mock_sleep, _fake_time
    ):
        mock_backend.return_value.get_history.return_value = (
            "OpenAI Codex (v0.149.0)\n"
            "» Ask Codex to do anything\n\n"
            "  gpt-5.6-sol ultra · /private/tmp/cao-smoke\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=20.0)

        mock_backend.return_value.get_history.assert_called_once()
        mock_sleep.assert_not_awaited()
        mock_error.assert_not_called()
        mock_backend.return_value.send_keys.assert_not_called()
        mock_backend.return_value.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.providers.codex.time",
        new_callable=lambda: fake_clock(0.0, 0.0, 0.0),
    )
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_returns_on_v0145_idle_composer(
        self, mock_backend, mock_error, mock_sleep, _fake_time
    ):
        """Codex 0.145's placeholder composer is a ready state, not a timeout."""
        mock_backend.return_value.get_history.return_value = load_fixture(
            "codex_v0145_idle_output.txt"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=20.0)

        mock_backend.return_value.get_history.assert_called_once()
        mock_sleep.assert_not_awaited()
        mock_error.assert_not_called()
        mock_backend.return_value.send_keys.assert_not_called()
        mock_backend.return_value.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch(
        "cli_agent_orchestrator.providers.codex.time",
        new_callable=lambda: fake_clock(0.0, 0.0, 0.0, 1.0, 2.0),
    )
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_waits_for_complete_v0145_composer_frame(
        self, mock_backend, mock_error, mock_sleep, _fake_time
    ):
        """Chunked redraws are not ready until composer and footer are both visible."""
        fixture = load_fixture("codex_v0145_idle_output.txt")
        mock_backend.return_value.get_history.side_effect = [
            "OpenAI Codex (v0.145.0)\n",
            "OpenAI Codex (v0.145.0)\n› Write tests for @filename\n",
            fixture,
            "timeout tail",
        ]

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=20.0)

        assert mock_backend.return_value.get_history.call_count == 3
        assert mock_sleep.await_count == 2
        mock_error.assert_not_called()

    @pytest.mark.parametrize(
        "output",
        [
            (
                "› Fix the failing tests\n"
                "• Working (2s • esc to interrupt)\n"
                "› Write tests for @filename\n"
                "  gpt-5.6-sol medium · Context 100% left\n"
            ),
            (
                "› Fix the failing tests\n"
                "• Working\n"
                "› Write tests for @filename\n"
                "  gpt-5.6-sol medium · Context 100% left\n"
            ),
            (
                "Approve this command? [y/n]\n"
                "› Write tests for @filename\n"
                "  gpt-5.6-sol medium · Context 100% left\n"
            ),
            (
                "› Write tests for @filename\n"
                "  gpt-5.6-sol medium · Context 100% left\n"
                "╭─ Command Approval Required ─╮\n"
                "│ [a] Accept  [d] Decline     │\n"
                "╰─────────────────────────────╯\n"
            ),
            ("› fix the failing tests\n" "  gpt-5.6-sol medium · Context 100% left\n"),
            "OpenAI Codex (v0.145.0)\nLoading project instructions\n",
            (
                "The docs show › Write tests for @filename as an example.\n"
                "This is not a Codex footer: Context 100% left\n"
            ),
            "› \nold output\n\nstill running\n\nlatest output\n",
        ],
        ids=[
            "working",
            "partial-working-frame",
            "approval",
            "boxed-approval",
            "typed-draft",
            "ordinary-output",
            "similar-strings",
            "stale-legacy-prompt",
        ],
    )
    @pytest.mark.asyncio
    @patch(
        # One poll (not ready), then the outer cap ends the loop.
        "cli_agent_orchestrator.providers.codex.time",
        new_callable=lambda: fake_clock(0.0, 0.0, 0.0, 20.0),
    )
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_does_not_treat_non_ready_output_as_idle(
        self, mock_backend, mock_error, mock_sleep, _fake_time, output
    ):
        mock_backend.return_value.get_history.return_value = output

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=20.0)

        mock_sleep.assert_awaited_once_with(1.0)
        mock_error.assert_called_once()
        mock_backend.return_value.send_keys.assert_not_called()
        mock_backend.return_value.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_detected_and_accepted(self, mock_tmux, mock_sleep):
        """Test that trust prompt is detected and auto-accepted."""
        mock_tmux.return_value.get_history.return_value = (
            "> You are running Codex in /Users/test/project\n"
            "\n"
            "  Since this folder is version controlled, you may wish to "
            "allow Codex to work in this folder without asking for approval.\n"
            "\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        # The frame never settles, so the handler runs to its cap; the fake
        # clock reaches it on the second poll instead of after 2 real seconds.
        # deadline, last_prompt_time, poll1 now, trust reset, poll2 now (cap).
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 100.0),
        ):
            await provider._handle_trust_prompt(outer_timeout=2.0)

        mock_tmux.return_value.send_special_key.assert_called_once_with(
            "test-session", "window-0", "Enter"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_not_needed(self, mock_tmux):
        """Test early return when Codex starts without trust prompt."""
        mock_tmux.return_value.get_history.return_value = "OpenAI Codex (v0.98.0)\n› "

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=2.0)

        mock_tmux.return_value.send_special_key.assert_not_called()

    # ── startup_prompt_handler_timeout is an IDLE GAP, not a total budget ──
    #
    # The setting documents itself (settings_service.py) as the gap between
    # consecutive startup prompts, reset each time one is answered, with total
    # time bounded by provider_init_timeout. kimi_cli/antigravity_cli implement
    # exactly that. Codex read it as a fixed total budget, so lowering the gap
    # for another provider silently truncated codex's whole handler and left a
    # late dialog undismissed -- and because initialize() accepts
    # WAITING_USER_ANSWER as success, send_input then raised
    # TerminalInputBlockedError and the initial message was never delivered.

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_small_idle_gap_does_not_truncate_the_handler(self, mock_backend, mock_sleep):
        """A dialog rendered later than the idle gap is still dismissed.

        Regression guard: with the gap used as a total budget, a 2s gap meant a
        dialog first visible on the 4th poll was never answered.
        """
        blank = "OpenAI Codex (v0.98.0)\n"
        trust = (
            "> You are running Codex in /Users/test/project\n"
            "\n"
            "  Since this folder is version controlled, you may wish to "
            "allow Codex to work in this folder without asking for approval.\n"
            "\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
        )
        settled = "OpenAI Codex (v0.98.0)\n› "
        # The gap is judged on the frame read AFTER it elapses, so the poll at
        # t=60 reads once more; a fifth frame is what it sees.
        mock_backend.return_value.get_history.side_effect = [blank, blank, blank, trust, settled]

        provider = CodexProvider("test1234", "test-session", "window-0")
        # Gap far shorter than the time the dialog takes to appear; the outer cap
        # is what governs, so the handler must still be polling when it arrives.
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 1.0, 2.0, 3.0, 3.0, 60.0),
        ):
            await provider._handle_trust_prompt(idle_gap=2.0, outer_timeout=120.0)

        mock_backend.return_value.send_special_key.assert_called_once_with(
            "test-session", "window-0", "Enter"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_idle_gap_resets_after_each_answered_prompt(self, mock_backend, mock_sleep):
        """Answering the trust dialog restarts the gap, so a later update dialog
        still gets dismissed rather than being cut off by the first gap."""
        trust = (
            "  Since this folder is version controlled, you may wish to "
            "allow Codex to work in this folder without asking for approval.\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        )
        update = (
            "✨ Update available! 0.142.5 -> 0.144.5\n"
            "1. Update now (runs npm install -g @openai/codex)\n"
            "2. Skip\n"
            "3. Skip until next version\n"
            "Press enter to continue\n"
        )
        mock_backend.return_value.get_history.side_effect = [trust, update, "quiet tail"]

        provider = CodexProvider("test1234", "test-session", "window-0")
        # Poll 1 answers trust at t=10, which RESETS the gap; poll 2 at t=12 is
        # only 2s past that reset, so it is still inside the 5s gap. Without the
        # reset the gap would be measured from t=0 -- already 10s, past the 5s
        # gap -- so the loop would have returned before ever seeing the update
        # dialog. That asymmetry is what makes this a guard rather than a
        # restatement of the happy path.
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 10.0, 10.0, 12.0, 12.0, 100.0),
        ):
            await provider._handle_trust_prompt(idle_gap=5.0, outer_timeout=120.0)

        # '3' + Enter dismisses the update dialog; a blind Enter would pick
        # "1. Update now".
        mock_backend.return_value.send_keys.assert_called_once_with(
            "test-session", "window-0", "3", enter_count=0
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_idle_gap_ends_the_loop_once_startup_is_quiet(self, mock_backend, mock_sleep):
        """After a prompt is answered, no new prompt within the gap returns —
        the handler must not sit until the outer cap on a healthy start."""
        trust = (
            "  Since this folder is version controlled, you may wish to "
            "allow Codex to work in this folder without asking for approval.\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        )
        # The dialog is gone from the frame after its Enter; "quiet" is judged on
        # that frame, not on the clock alone (see the two tests in
        # TestIdleGapIsJudgedOnAFreshFrame for why the frame must be read).
        quiet = "OpenAI Codex (v0.98.0)\n"
        frames = iter([trust, quiet])
        mock_backend.return_value.get_history.side_effect = lambda *a, **k: next(frames, quiet)

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 10.0),
        ):
            await provider._handle_trust_prompt(idle_gap=5.0, outer_timeout=600.0)

        # Returned on the gap, not the outer cap: the poll that answered trust and
        # the one fresh, quiet frame the gap was judged on. The outer cap would
        # have needed a 600s clock value this fake clock never yields.
        assert mock_backend.return_value.get_history.call_count == 2

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_outer_cap_defaults_to_provider_init_timeout(self, mock_backend, mock_sleep):
        """The outer cap must resolve to provider_init_timeout, not to the idle gap.

        Asserting only that ``get_server_settings`` was *called* would pass with the
        two settings swapped, which is the mistake this split exists to prevent. So
        this discriminates by behaviour instead: the pane matches no prompt, banner
        or login menu, so nothing can end the loop except the outer cap, and the
        clock crosses the gap setting (7s) without reaching the init setting (99s).
        A correctly wired handler is therefore still polling; if the cap had
        resolved to 7s it would have broken before the first poll.

        Counting reads rather than elapsed time is what makes this observable:
        the cap's own error path reads the pane once more for its diagnostic
        tail, so a correct cap leaves 2 reads (one in-loop, one diagnostic) and
        a cap wrongly resolved to 7s leaves only the diagnostic one.
        """
        mock_backend.return_value.get_history.return_value = "unrecognized scrollback\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch(
            "cli_agent_orchestrator.providers.codex.get_server_settings",
            return_value={
                "startup_prompt_handler_timeout": 7.0,
                "provider_init_timeout": 99.0,
            },
        ):
            with patch(
                "cli_agent_orchestrator.providers.codex.time",
                fake_clock(0.0, 0.0, 50.0, 100.0),
            ):
                await provider._handle_trust_prompt()

        # t=50 is past the 7s gap but inside the 99s cap, so the in-loop poll
        # happened; t=100 then ends it and the cap logs its pane tail. Swapping
        # the two settings drops the in-loop poll, leaving 1.
        assert mock_backend.return_value.get_history.call_count == 2

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_idle_gap_defaults_to_startup_prompt_handler_timeout(
        self, mock_backend, mock_sleep
    ):
        """The idle gap must resolve to startup_prompt_handler_timeout.

        Exercised the way ``initialize()`` actually calls it — outer cap passed
        explicitly, gap left to default — so the cap cannot mask which setting the
        gap read. Trust is answered on poll 1, then the pane goes quiet; 10s later
        the 7s gap has elapsed and the handler returns. Had the gap defaulted to
        ``provider_init_timeout`` (99s) it would still be polling.
        """
        trust = (
            "  Since this folder is version controlled, you may wish to "
            "allow Codex to work in this folder without asking for approval.\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        )
        mock_backend.return_value.get_history.side_effect = [
            trust,
            "unrecognized scrollback\n",
            "unrecognized scrollback\n",
            "unrecognized scrollback\n",
        ]

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch(
            "cli_agent_orchestrator.providers.codex.get_server_settings",
            return_value={
                "startup_prompt_handler_timeout": 7.0,
                "provider_init_timeout": 99.0,
            },
        ):
            with patch(
                "cli_agent_orchestrator.providers.codex.time",
                # The trailing 700.0 crosses the explicit 600s cap so that a gap
                # wrongly resolved to 99s ends the loop on the cap and fails this
                # assertion, rather than exhausting the clock and raising
                # StopIteration — a confusing error where a plain failure belongs.
                fake_clock(0.0, 0.0, 0.0, 0.0, 10.0, 20.0, 700.0),
            ):
                await provider._handle_trust_prompt(outer_timeout=600.0)

        # Two polls: the one that answered trust, and the quiet frame at t=10 the
        # 7s gap was judged on (the gap is decided on a fresh frame, never on the
        # clock alone). A gap resolved to 99s would still be polling at t=20 and
        # would read a third frame before the 700s clock value hit the cap.
        assert mock_backend.return_value.get_history.call_count == 2

    def test_get_status_trust_prompt_is_waiting_user_answer(self):
        """Test that trust prompt reports WAITING_USER_ANSWER, not PROCESSING."""
        output = (
            "> You are running Codex in /Users/test/project\n"
            "allow Codex to work in this folder without asking for approval.\n"
            "› 1. Yes\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        # Should be WAITING_USER_ANSWER (not PROCESSING despite "running" in text)
        assert status == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_with_trust_prompt(self, mock_tmux, mock_wait_shell, mock_wait_status):
        """Test that initialize handles trust prompt during startup."""
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        # The dialog is gone from the frame after its Enter. A frame that never
        # changed would (correctly) run the handler to its cap and fail init.
        mock_tmux.return_value.get_history.side_effect = frames(
            "allow Codex to work in this folder without asking for approval.\n", SETTLED
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock):
            result = await provider.initialize()

        assert result is True
        mock_tmux.return_value.send_special_key.assert_called_with(
            "test-session", "window-0", "Enter"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_with_trust_prompt_v2(
        self, mock_tmux, mock_wait_shell, mock_wait_status
    ):
        """Test that initialize handles v2 trust prompt (git worktree variant)."""
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.side_effect = frames(
            "Note: You're in a subdirectory of a Git project. Trusting will apply\n"
            "to the repository root: /Users/test/project\n"
            "\n"
            "Do you trust the contents of this directory?\n"
            "\n"
            "› 1. Yes, continue\n"
            "  2. No, quit\n"
            "\n"
            "Press enter to continue\n",
            SETTLED,
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock):
            result = await provider.initialize()

        assert result is True
        mock_tmux.return_value.send_special_key.assert_called_with(
            "test-session", "window-0", "Enter"
        )

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_trust_prompt_v2_is_waiting(self, mock_backend):
        """V2 trust dialog in bottom region classifies WAITING_USER_ANSWER."""
        mock_backend.return_value.get_pane_current_command.return_value = "codex"
        output = (
            "Note: You're in a subdirectory of a Git project.\n"
            "Trusting will apply to the repository root: /Users/test/project\n"
            "\n"
            "Do you trust the contents of this directory?\n"
            "\n"
            "› 1. Yes, continue\n"
            "  2. No, quit\n"
            "\n"
            "Press enter to continue\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = "zsh"
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_trust_v2_in_scrollback_does_not_false_positive(self, mock_backend):
        """V2 trust text in scrollback (not bottom) must NOT trigger WAITING."""
        mock_backend.return_value.get_pane_current_command.return_value = "codex"
        output = (
            "› explain trust prompts\n"
            '• The dialog says "Do you trust the contents of this directory?"\n'
            "• and shows options like Yes/No.\n"
            "\n"
            "• Here's more explanation about how it works.\n"
            "• The trust system is directory-based.\n"
            "• It remembers your choice for future sessions.\n"
            "• You can reset trust settings in ~/.codex/config.toml.\n"
            "• Each project root has its own trust state.\n"
            "• Subdirectories inherit the parent trust level.\n"
            "• Git worktrees prompt separately from the main repo.\n"
            "• You can pre-trust with --full-auto flag.\n"
            "• The dialog only shows on first visit to a new directory.\n"
            "• Once trusted, Codex won't ask again.\n"
            "• The trust prompt has two variants depending on version.\n"
            "• Newer versions use the git-aware prompt.\n"
            "\n"
            "› \n"
            "  ? for shortcuts                     95% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = "zsh"
        status = provider.get_status(output)

        # Should be COMPLETED (model replied to user question), NOT WAITING
        assert status == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_login_menu_is_waiting(self, mock_backend):
        """First-run auth menu (no credentials configured) in the bottom region
        classifies WAITING_USER_ANSWER -- live-reproduced real Codex output."""
        mock_backend.return_value.get_pane_current_command.return_value = "codex"
        output = (
            "  Welcome to Codex, OpenAI's command-line coding agent\n"
            "\n"
            "  Sign in with ChatGPT to use Codex as part of your paid plan\n"
            "  or connect an API key for usage-based billing\n"
            "\n"
            "> 1. Sign in with ChatGPT\n"
            "     Usage included with Plus, Pro, Business, and Enterprise plans\n"
            "\n"
            "  2. Sign in with Device Code\n"
            "     Sign in from another device with a one-time code\n"
            "\n"
            "  3. Provide your own API key\n"
            "     Pay for what you use\n"
            "\n"
            "  Press enter to continue\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = "zsh"
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_login_menu_in_scrollback_does_not_false_positive(self, mock_backend):
        """Login-menu text in scrollback (not the bottom region) must NOT trigger WAITING --
        same bottom-anchoring discipline as the V2 trust dialog check immediately above."""
        mock_backend.return_value.get_pane_current_command.return_value = "codex"
        output = (
            "› explain the codex login menu\n"
            '• Earlier it showed "Sign in with ChatGPT to use Codex as part of your paid plan".\n'
            "• That happens on first run with no credentials configured.\n"
            "• There were three options: ChatGPT, Device Code, or an API key.\n"
            "• Once authenticated, this menu never shows again.\n"
            "• You can re-trigger it with codex logout.\n"
            "• The credentials get stored in ~/.codex/auth.json.\n"
            "• API keys are validated on first use, not at login time.\n"
            "• Device code login works well for headless environments.\n"
            "• ChatGPT login opens a browser tab for OAuth.\n"
            "• Both paths end up writing the same auth.json format.\n"
            "• You can check current auth status with codex login status.\n"
            "• Logging out clears the stored credentials entirely.\n"
            "• None of this appears again once you're signed in.\n"
            "• This whole explanation is well past fifteen lines by now.\n"
            "• Padding further to push the earlier mention out of the tail window.\n"
            "\n"
            "› \n"
            "  ? for shortcuts                     95% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = "zsh"
        status = provider.get_status(output)

        assert status != TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_includes_waiting_user_answer_in_target_status(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """Regression test for the real, live-reproduced failure: an account with no
        credentials configured yet reaches a correctly-rendered, fully-alive login screen
        that never becomes IDLE/COMPLETED on its own -- initialize()'s own
        wait_until_status(..., {IDLE, COMPLETED}, ...) target set had no way to ever
        succeed for it, so CAO tore the terminal down on every single attempt (a live,
        reproduced "Codex initialization timed out after 60 seconds", the operator's own
        "the session doesn't even start" symptom) before anyone had a real chance to open
        the session and complete login. WAITING_USER_ANSWER must be in the target set."""
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = SETTLED

        provider = CodexProvider("test1234", "test-session", "window-0", None)
        result = await provider.initialize()

        assert result is True
        target_status_arg = mock_wait_status.call_args.args[1]
        assert TerminalStatus.WAITING_USER_ANSWER in target_status_arg
        assert TerminalStatus.IDLE in target_status_arg
        assert TerminalStatus.COMPLETED in target_status_arg

    def test_backend_registry_is_clean_at_test_start(self):
        """Regression for #522: autouse fixture resets the backend singleton."""
        from cli_agent_orchestrator.backends import registry

        assert registry._backend is None, (
            "Backend singleton leaked from a prior test — "
            "_reset_backend_registry fixture is not working"
        )


class TestCodexProviderUpdateDialog:
    """Tests for Codex update-available dialog handling."""

    def test_get_status_update_dialog_waiting(self):
        """Active update dialog classifies as WAITING_USER_ANSWER."""
        output = load_fixture("codex_update_dialog.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_update_dialog_in_scrollback_is_idle(self):
        """After update dialog is dismissed, status returns to IDLE (not stuck WAITING)."""
        output = load_fixture("codex_update_dialog_scrollback.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_update_dialog_scrollback_with_padding(self):
        """Update text in scrollback far above the bottom region must not false-positive."""
        output = (
            "Update available! 0.142.5 -> 0.144.5\n"
            "1. Update now (runs npm install -g @openai/codex)\n"
            "2. Skip\n"
            "3. Skip until next version\n"
            "Press enter to continue\n"
            "› summarize the startup dialog\n"
            "• The update prompt had three choices and was skipped.\n"
            "• It is no longer active once the TUI returns to the prompt.\n"
            "• Padding line 1.\n"
            "• Padding line 2.\n"
            "• Padding line 3.\n"
            "• Padding line 4.\n"
            "• Padding line 5.\n"
            "• Padding line 6.\n"
            "• Padding line 7.\n"
            "• Padding line 8.\n"
            "• Padding line 9.\n"
            "• Padding line 10.\n"
            "• Done.\n"
            "\n"
            "› \n"
            "  ? for shortcuts                     95% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_dismisses_update_dialog(self, mock_tmux, mock_sleep):
        """_handle_trust_prompt detects update dialog and selects '3'+Enter."""
        mock_tmux.return_value.get_history.side_effect = frames(
            (
                "✨ Update available! 0.142.5 -> 0.144.5\n"
                "1. Update now (runs npm install -g @openai/codex)\n"
                "2. Skip\n"
                "3. Skip until next version\n"
                "Press enter to continue\n"
            ),
            "OpenAI Codex (v0.142.5)\n› ",
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=5.0)

        mock_tmux.return_value.send_keys.assert_any_call(
            "test-session", "window-0", "3", enter_count=0
        )
        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_no_update_dialog(self, mock_tmux):
        """Normal startup (no dialog) must not trigger any dismissal keystrokes."""
        mock_tmux.return_value.get_history.return_value = "OpenAI Codex (v0.142.5)\n› "

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=2.0)

        mock_tmux.return_value.send_keys.assert_not_called()
        mock_tmux.return_value.send_special_key.assert_not_called()

    # ── The first-run login menu is a settled state, not a stall ──
    #
    # It is neither a dismissable dialog nor the idle composer, so before this it
    # matched no exit condition and the handler ran to its outer cap. That cap is
    # ``provider_init_timeout`` (60s by default) while a non-headless ``cao launch``
    # sends no ``initial_message`` — so ``POST /sessions`` initializes synchronously
    # against the client's ``mcp_request_timeout`` (30s), and the client raised
    # ReadTimeout before the operator could attach and authenticate.

    LOGIN_MENU_OUTPUT = (
        "  Welcome to Codex, OpenAI's command-line coding agent\n"
        "\n"
        "  Sign in with ChatGPT to use Codex as part of your paid plan\n"
        "  or connect an API key for usage-based billing\n"
        "\n"
        "> 1. Sign in with ChatGPT\n"
        "     Usage included with Plus, Pro, Business, and Enterprise plans\n"
        "\n"
        "  2. Sign in with Device Code\n"
        "     Sign in from another device with a one-time code\n"
        "\n"
        "  3. Provide your own API key\n"
        "     Pay for what you use\n"
        "\n"
        "  Press enter to continue\n"
    )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_prompt_returns_on_login_menu(self, mock_tmux, mock_error):
        """The handler returns promptly, having sent nothing, and logs no error.

        Returning matters because ``initialize()``'s next ``wait_until_status``
        already accepts this state as WAITING_USER_ANSWER — every second spent
        here is spent against a client budget half the size of the outer cap.
        Sending nothing matters more: choosing a sign-in method on the operator's
        behalf is not this handler's call. The outer cap is set high here so a
        timeout exit cannot be mistaken for a pass.
        """
        mock_tmux.return_value.get_history.return_value = self.LOGIN_MENU_OUTPUT

        provider = CodexProvider("test1234", "test-session", "window-0")
        started = time.monotonic()
        await provider._handle_trust_prompt(idle_gap=20.0, outer_timeout=30.0)
        elapsed = time.monotonic() - started

        assert elapsed < 5.0, f"handler waited {elapsed:.1f}s on a settled login menu"
        mock_tmux.return_value.send_keys.assert_not_called()
        mock_tmux.return_value.send_special_key.assert_not_called()
        # The old behaviour ended in "no prompt or welcome banner detected" —
        # about a screen that plainly showed one.
        mock_error.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_trust_v1_does_not_fire_on_scrollback_above_a_live_login_menu(self, mock_tmux):
        """Stale trust copy in scrollback must not make the handler answer the menu.

        The v1 trust check is the only one of the four signatures matched against
        the whole capture rather than ``bottom_region``, so before the ``not
        has_login`` gate it could fire on text the login exit could not see. The
        handler would then press Enter — selecting a sign-in method for the
        operator — and log that it was leaving the menu alone, in that order.

        The consequence is worse than the stall this branch fixes: the keystroke
        selects a sign-in method, so the pane leaves the login menu and with it the
        set ``initialize()`` waits on ({IDLE, COMPLETED, WAITING_USER_ANSWER}) —
        measured as PROCESSING on the API-key option, with the OAuth option not
        exercised. Either way the session is torn down on a TimeoutError instead
        of waiting for the operator to authenticate.

        One scrollback line is enough to demonstrate it, which is why the gate is
        worth having even though no natural Codex sequence produces that line
        today (the login menu renders *before* the trust prompt).
        """
        contaminated = (
            "  $ echo 'allow Codex to work in this folder' >> notes.txt\n" + self.LOGIN_MENU_OUTPUT
        )
        mock_tmux.return_value.get_history.return_value = contaminated

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=20.0, outer_timeout=30.0)

        mock_tmux.return_value.send_special_key.assert_not_called()
        mock_tmux.return_value.send_keys.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_live_v1_dialog_over_a_login_menu_is_dismissed_not_live_locked(
        self, mock_tmux, mock_error
    ):
        """A *live* v1 dialog stacked on the menu must still be answered.

        This is why the v1 dismissal is bottom-anchored rather than simply
        suppressed whenever ``has_login`` holds. Such a frame satisfies BOTH
        ``has_login`` (menu text + footer in the bottom region) and ``has_dialog``
        (the v1 copy), so under a ``not has_login`` gate neither the dismissal nor
        the login exit could fire and the handler live-locked to its outer cap —
        reproducing the very stall the login branch exists to remove, and in the
        non-headless case the original ReadTimeout with it, since the handler's cap
        is twice the client's request budget.

        Asserting on the ORDER matters: dismiss first, then exit on the menu. That
        is exactly what the login exit's ``not has_dialog`` comment claims happens.
        """
        stacked_live = (
            "> 1. Sign in with ChatGPT\n"
            "  2. Sign in with Device Code\n"
            "  3. Provide your own API key\n"
            "\n"
            "  Do you trust this workspace?\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "\n"
            "  Press enter to continue\n"
        )
        # Precondition: this frame really does set both predicates, or the test
        # would be pinning nothing. Computed against the module's own patterns.
        bottom = "\n".join(stacked_live.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        assert re.search(LOGIN_MENU_PATTERN, bottom) and re.search(LOGIN_MENU_FOOTER, bottom)
        assert re.search(TRUST_PROMPT_PATTERN, bottom)

        mock_tmux.return_value.get_history.side_effect = frames(
            stacked_live, self.LOGIN_MENU_OUTPUT
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=20.0, outer_timeout=30.0)

        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")
        # Did not run to the cap: the cap exit is the only thing that logs an error.
        mock_error.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_trust_copy_above_a_live_menu_inside_the_window_is_not_answered(
        self, mock_tmux, mock_error
    ):
        """Nearby stale trust copy is still stale — presence in the window isn't liveness.

        Anchoring the v1 dismissal to ``bottom_region`` alone would only shrink the
        scrollback exploit from "anywhere in the capture" to "the last 15 lines",
        not close it. Position closes it: Codex draws the active modal last, so
        trust copy ABOVE the menu text is history no matter how close it sits.

        What distinguishes this from
        ``test_live_v1_dialog_over_a_login_menu_is_dismissed_not_live_locked`` is the
        ORDER of the two blocks — that fixture also carries an inert
        "Do you trust this workspace?" line, which matches no pattern in this module,
        so order is the only difference that any predicate can see. Reversing the
        comparison therefore fails both, which is what pins the comparison rather
        than mere containment.
        """
        trust_above = (
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "\n"
            "> 1. Sign in with ChatGPT\n"
            "  2. Sign in with Device Code\n"
            "  3. Provide your own API key\n"
            "\n"
            "  Press enter to continue\n"
        )
        bottom = "\n".join(trust_above.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        # Both signatures are inside the window; only their ORDER differs from the
        # live-dialog case. Without that assertion this test could pass by losing
        # one of them to the 15-line cut.
        assert re.search(TRUST_PROMPT_PATTERN, bottom), "v1 copy must be in the window"
        assert re.search(LOGIN_MENU_PATTERN, bottom) and re.search(LOGIN_MENU_FOOTER, bottom)

        mock_tmux.return_value.get_history.side_effect = frames(trust_above)

        provider = CodexProvider("test1234", "test-session", "window-0")
        started = time.monotonic()
        await provider._handle_trust_prompt(idle_gap=20.0, outer_timeout=30.0)
        elapsed = time.monotonic() - started

        mock_tmux.return_value.send_special_key.assert_not_called()
        mock_tmux.return_value.send_keys.assert_not_called()
        # Sending nothing is only half of it. Asserting the keystroke alone let this
        # test pass while the handler still burned its whole cap: the copy was too
        # stale to dismiss, yet a bare presence test still counted it in
        # ``has_dialog`` and blocked the login exit — so neither branch fired and, at
        # the production 60s cap against a 30s client budget, this PR's own P1
        # recurred in this frame class. Both assertions together are what pin it.
        assert elapsed < 5.0, f"handler burned {elapsed:.1f}s instead of taking the login exit"
        mock_error.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_v1_twin_login_exit_waits_for_a_dismissed_v1_dialog_to_clear(
        self, mock_tmux, mock_sleep
    ):
        """``has_dialog`` must count a live v1 dialog, not just the v2 variant.

        The v2 sibling of this test passes even with the v1 term removed from
        ``has_dialog`` entirely — its fixture is a v2 frame, so the v2 term covers
        for the v1 one. That left the v1 term unpinned: dropping it would let the
        login exit fire on a frame where a just-answered v1 dialog is still
        rendered, and since ``initialize()`` treats WAITING_USER_ANSWER as success,
        a delivery landing in that window is refused with
        ``TerminalInputBlockedError`` and dropped.

        Frame 1 dismisses (the v1 copy is below the menu, so it is live). Frame 2
        still shows it, and the handler must NOT take the login exit there.
        Reaching frame 3 is the observable proof it kept waiting.
        """
        stacked_v1 = (
            "> 1. Sign in with ChatGPT\n"
            "  2. Sign in with Device Code\n"
            "  3. Provide your own API key\n"
            "\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "\n"
            "  Press enter to continue\n"
        )
        bottom = "\n".join(stacked_v1.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        assert re.search(LOGIN_MENU_PATTERN, bottom) and re.search(LOGIN_MENU_FOOTER, bottom)
        assert re.search(TRUST_PROMPT_PATTERN, bottom)
        # No v2 signature anywhere, or the v2 term would cover for the v1 one and
        # this test would pin nothing — which is the gap it exists to close.
        assert not re.search(TRUST_PROMPT_PATTERN_V2, stacked_v1)

        mock_tmux.return_value.get_history.side_effect = frames(
            stacked_v1, stacked_v1, self._SETTLED
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")
        assert mock_tmux.return_value.get_history.call_count == 3, (
            "login exit fired while a dismissed v1 dialog was still rendered "
            f"(read {mock_tmux.return_value.get_history.call_count} frames, expected 3)"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_stale_copy_above_and_live_dialog_below_dismisses(self, mock_tmux, mock_sleep):
        """Both sides of the position test must take the LAST occurrence.

        Frame C: stale v1 copy above the menu AND a live v1 dialog below it. If the
        v1 side takes the FIRST match while the menu side takes the LAST, the stale
        copy wins the comparison, ``v1_is_live`` goes false, and — because
        ``has_dialog`` shares that predicate — the login exit fires with a live
        dialog still on screen. ``initialize()`` then succeeds on
        WAITING_USER_ANSWER and the following ``send_input`` is refused with
        ``TerminalInputBlockedError``, dropping the message: the exact failure ``not
        has_dialog`` exists to prevent, and worse than the stall it replaced.

        This frame does NOT discriminate ``_menu_matches[-1]`` from ``[0]`` — the last
        v1 copy sits below both menu matches, so either index gives the same answer.
        ``test_v1_copy_between_two_menu_renders_is_not_live`` covers that.
        """
        frame_c = (
            "  $ grep 'allow Codex to work in this folder' audit.log\n"
            "\n"
            "> 1. Sign in with ChatGPT\n"
            "  2. Sign in with Device Code\n"
            "  3. Sign in with ChatGPT (retry)\n"
            "\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "\n"
            "  Press enter to continue\n"
        )
        bottom = "\n".join(frame_c.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        # The frame must genuinely contain the interleaving, or this pins nothing:
        # two v1 occurrences straddling two menu occurrences.
        assert len(list(re.finditer(TRUST_PROMPT_PATTERN, bottom))) == 2
        assert len(list(re.finditer(LOGIN_MENU_PATTERN, bottom))) == 2
        assert re.search(LOGIN_MENU_FOOTER, bottom)

        mock_tmux.return_value.get_history.side_effect = frames(frame_c, self.LOGIN_MENU_OUTPUT)

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=20.0, outer_timeout=30.0)

        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_v1_copy_between_two_menu_renders_is_not_live(self, mock_tmux):
        """The menu side must take the LAST occurrence, not the first.

        Frame: menu line, then v1 copy, then a second menu line. The lowest block is
        the menu, so the v1 copy between them is stale and must not be answered.
        Comparing against the FIRST menu match instead would put the v1 copy below it,
        call it live, and press Enter into the menu.

        This is the frame that discriminates ``_menu_matches[-1]`` from ``[0]``; the
        stale-above/live-below test does not.
        """
        frame = (
            "> 1. Sign in with ChatGPT\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. Sign in with ChatGPT\n"
            "\n"
            "  Press enter to continue\n"
        )
        bottom = "\n".join(frame.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        menus = list(re.finditer(LOGIN_MENU_PATTERN, bottom))
        v1s = list(re.finditer(TRUST_PROMPT_PATTERN, bottom))
        # The interleaving is the whole point: the last v1 must sit strictly between
        # the first and last menu matches, or the two indices agree and this pins
        # nothing.
        assert len(menus) == 2 and len(v1s) == 1
        assert menus[0].start() < v1s[-1].start() < menus[-1].start()

        mock_tmux.return_value.get_history.side_effect = frames(frame)

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=20.0, outer_timeout=30.0)

        mock_tmux.return_value.send_special_key.assert_not_called()
        mock_tmux.return_value.send_keys.assert_not_called()

    # ── ``has_login``'s conjunction is load-bearing in BOTH directions ──
    #
    # Since it now gates the v1 trust dismissal, a ``has_login`` that is too
    # EAGER suppresses a dismissal that should happen — the mirror of the
    # scrollback bug above, and not covered by tests that only check the login
    # exit. It is easy to be too eager by accident: ``LOGIN_MENU_FOOTER`` IS
    # ``TRUST_PROMPT_FOOTER``, so a footer-only ``has_login`` reads True on any
    # frame carrying "Press enter to continue". Each test below feeds a frame
    # where a real trust prompt must still be answered, and asserts it is.

    _SETTLED = "OpenAI Codex (v0.149.0)\n› \n"

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_shared_footer_alone_does_not_suppress_trust_dismissal(self, mock_tmux):
        """The footer is shared with the trust prompt, so it cannot imply a login menu.

        Kills a ``has_login`` weakened to the footer alone: this frame has the
        footer and the v1 trust copy but no menu text, so the trust prompt must
        still be auto-accepted.
        """
        frame = (
            "  Do you trust this workspace?\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "\n"
            "  Press enter to continue\n"
        )
        mock_tmux.return_value.get_history.side_effect = frames(frame, self._SETTLED)

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_menu_text_without_the_footer_does_not_suppress_trust_dismissal(
        self, mock_tmux, mock_sleep
    ):
        """Kills a login block that counts without its footer.

        A menu line with no footer is not a live login menu — Codex's own
        ``get_status`` requires both. Under a trust dialog it is a menu still
        being drawn, so THAT frame is held (round-4 review of #731: the trust
        dialog's Enter must not land on it). The hold is per frame, not sticky:
        when the next frame shows the trust dialog alone, it is answered.

        A login block admitted on the menu line alone would instead name the
        first frame "login" and return the handler -- no Enter at all -- which is
        the mutation this test exists to kill.
        """
        # The v1 copy must sit ABOVE the menu line: below it, trust wins on position
        # alone and the footer requirement is never exercised.
        mid_draw = (
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "  1. Sign in with ChatGPT\n"
        )
        trust_alone = (
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
        )
        _bottom = "\n".join(mid_draw.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        assert re.search(LOGIN_MENU_PATTERN, _bottom) and not re.search(
            LOGIN_MENU_FOOTER, _bottom
        ), "fixture must carry the menu pattern WITHOUT the footer"
        mock_tmux.return_value.get_history.side_effect = frames(
            mid_draw, trust_alone, self._SETTLED
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        # Answered once, and only after the mid-draw frame was read and held.
        mock_tmux.return_value.send_special_key.assert_called_once_with(
            "test-session", "window-0", "Enter"
        )
        assert mock_tmux.return_value.get_history.call_count >= 3

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_login_menu_only_in_scrollback_does_not_suppress_trust_dismissal(
        self, mock_tmux, mock_sleep
    ):
        """Kills a ``has_login`` matched against the whole capture.

        ``has_login`` must stay bottom-anchored. A login menu that has scrolled
        out of the bottom region is history, not a live prompt, so a trust dialog
        at the bottom must still be dismissed — otherwise the gate that fixes the
        scrollback bug above reintroduces it with the roles reversed.
        """
        frame = (
            self.LOGIN_MENU_OUTPUT
            + "\n".join(f"  build step {i}" for i in range(20))
            + "\n  Do you trust this workspace?\n"
            + "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        )
        mock_tmux.return_value.get_history.side_effect = frames(frame, self._SETTLED)

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_login_menu_does_not_short_circuit_a_stacked_trust_dialog(
        self, mock_tmux, mock_sleep
    ):
        """A trust dialog rendered over the login menu is still dismissed first.

        This is the hazard in returning early on a recognized-but-unanswerable
        screen: ``initialize()`` treats WAITING_USER_ANSWER as success, so exiting
        with a trust dialog still up would make the following ``send_input`` raise
        ``TerminalInputBlockedError`` and drop the initial message — the exact
        failure the idle-gap split in this PR exists to prevent. Hence the login
        exit is gated on no dismissable dialog being present.
        """
        # A single stacked frame does NOT exercise the guard: the dismissal branch
        # is earlier in the loop and ``continue``s, so the login check is never
        # reached on that iteration. The guard decides something only on a LATER
        # iteration, once the dialog has been answered but is still on screen — a
        # rendering lag after Enter. Hence the same frame twice.
        #
        # Trust is not the only arm that gets there: ``has_dialog``'s third term is
        # the same predicate as the update branch's condition, so a still-rendered
        # update dialog reaches the guard once ``update_dismissed`` is set. Trust
        # is used here because it is the cheaper frame to build.
        #
        # Both signatures must also land inside the 15-line bottom region, or
        # ``has_login`` is False and the guard is never reached: an earlier version
        # of this test appended the dialog to the full-height menu, which pushed
        # "Sign in with ChatGPT" out of the window and passed whether the guard
        # existed or not. This frame is 10 lines, so all of it is in the window:
        # has_login holds, and so do BOTH trust signatures — TRUST_PROMPT_PATTERN
        # via the option-1 line ("allow Codex to work in this folder") and the v2
        # pattern with its footer — so has_dialog stays True on frame 2 either way.
        #
        # Condensed rather than observed — this is a defensive guard for frame
        # interleavings the TUI controls, not a transcript of one.
        stacked = (
            "> 1. Sign in with ChatGPT\n"
            "  2. Sign in with Device Code\n"
            "  3. Provide your own API key\n"
            "\n"
            "  Do you trust the contents of this directory?\n"
            "\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "\n"
            "  Press enter to continue\n"
        )
        # Precondition, asserted rather than asserted-in-prose: an earlier version of
        # this test lost has_login to the 15-line window and passed regardless. The
        # comment above documented that trap; this line is what actually defends
        # against it, and it fails loudly if the fixture ever drifts.
        _bottom = "\n".join(stacked.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        assert re.search(LOGIN_MENU_PATTERN, _bottom) and re.search(
            LOGIN_MENU_FOOTER, _bottom
        ), "fixture no longer sets has_login; this test would pin nothing"

        mock_tmux.return_value.get_history.side_effect = frames(stacked, stacked, self._SETTLED)

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        # Frame 1 dismissed the dialog.
        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")
        # Frame 2 still shows it. The handler must NOT take the login exit there —
        # if it does, initialize() succeeds on WAITING_USER_ANSWER with a live
        # dialog and the next send_input raises TerminalInputBlockedError. Reaching
        # frame 3 is the observable proof it kept waiting.
        assert mock_tmux.return_value.get_history.call_count == 3, (
            "handler returned while a dismissable dialog was still on screen "
            f"(read {mock_tmux.return_value.get_history.call_count} frames, expected 3)"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_dismisses_update_dialog(
        self, mock_tmux, mock_wait_shell, mock_wait_status
    ):
        """initialize() sees the update dialog, sends '3'+Enter, then reaches ready."""
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        # frames(), not a bare list: initialize() now reads the pane once more
        # after the readiness wait to check no startup dialog is up, and a list
        # exhausted inside asyncio.to_thread cannot deliver its StopIteration.
        mock_tmux.return_value.get_history.side_effect = frames(
            (
                "OpenAI Codex (v0.142.5)\n"
                "✨ Update available! 0.142.5 -> 0.144.5\n"
                "1. Update now (runs npm install -g @openai/codex)\n"
                "2. Skip\n"
                "3. Skip until next version\n"
                "Press enter to continue\n"
            ),
            "OpenAI Codex (v0.142.5)\n› ",
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock):
            result = await provider.initialize()

        assert result is True
        mock_tmux.return_value.send_keys.assert_any_call(
            "test-session", "window-0", "3", enter_count=0
        )
        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")
        mock_wait_status.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handle_trust_then_late_update_dialog(self, mock_tmux, mock_sleep):
        """Multi-frame: trust dismissed → transitional banner (no dialog yet) → update dialog → dismissed."""
        # Frame 1: trust prompt visible
        frame_trust = (
            "Note: You're in a subdirectory of a Git project. Trusting will apply\n"
            "to the repository root: /Users/test/project\n"
            "\n"
            "Do you trust the contents of this directory?\n"
            "\n"
            "› 1. Yes, continue\n"
            "  2. No, quit\n"
            "\n"
            "Press enter to continue\n"
        )
        # Frame 2: trust dismissed, welcome banner visible but NO idle prompt yet
        # (transitional state before update dialog renders)
        frame_transitional = "OpenAI Codex (v0.142.5)\n"
        # Frame 3: update dialog renders
        frame_update = (
            "OpenAI Codex (v0.142.5)\n"
            "✨ Update available! 0.142.5 -> 0.144.5\n"
            "1. Update now (runs npm install -g @openai/codex)\n"
            "2. Skip\n"
            "3. Skip until next version\n"
            "Press enter to continue\n"
        )
        # Frame 4: update dismissed, idle prompt visible
        frame_idle = "OpenAI Codex (v0.142.5)\n› "

        mock_tmux.return_value.get_history.side_effect = frames(
            frame_trust,
            frame_transitional,
            frame_update,
            frame_idle,
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(outer_timeout=10.0)

        # Trust was dismissed with Enter
        mock_tmux.return_value.send_special_key.assert_any_call("test-session", "window-0", "Enter")
        # Update dialog was dismissed with '3' then Enter
        mock_tmux.return_value.send_keys.assert_any_call(
            "test-session", "window-0", "3", enter_count=0
        )

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_update_check_suppression_is_last_override(self, mock_load):
        """CAO's update suppression must win even if a profile sets the key."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.codexProfile = None
        mock_profile.codexConfig = {"check_for_update_on_startup": True}
        mock_load.return_value = mock_profile

        provider = CodexProvider("tid", "sess", "win", "agent")
        command = provider._build_codex_command()

        assert "check_for_update_on_startup=true" in command
        assert command.endswith("-c check_for_update_on_startup=false")


class TestCodexProviderApprovalModal:
    """Tests for Codex's boxed command-approval modal appearing at RUNTIME.

    The modal's copy was previously only consulted on the startup path
    (STARTUP_BLOCKING_INPUT_PATTERN in _has_startup_idle_composer), so a pane
    blocked on it mid-session was classified COMPLETED/PROCESSING and the
    conductor would keep sending work into a pane hard-blocked on a keystroke.
    """

    def test_get_status_approval_modal_waiting(self):
        """Active approval modal classifies as WAITING_USER_ANSWER."""
        output = load_fixture("codex_approval_modal.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_approval_modal_below_tui_footer_is_not_completed(self):
        """Composer chrome above the modal must not win over the modal.

        This is the dangerous shape: the TUI keeps rendering the idle composer
        and status bar while the modal is up, so the idle-prompt check reported
        COMPLETED — telling the conductor the agent was free.
        """
        output = (
            "› run the deploy script\n"
            "• I'll run the deploy script now.\n"
            "› \n"
            "  ? for shortcuts                     92% context left\n"
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept  [d] Decline     │\n"
            "╰─────────────────────────────╯\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_approval_modal_unframed(self):
        """Modal without box-drawing chrome still classifies as WAITING.

        The frame glyphs have changed across Codex releases while the copy has
        not, so detection must not depend on them.
        """
        output = "› run the deploy script\nCommand Approval Required\n[a] Accept  [d] Decline\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_approval_modal_in_scrollback_is_completed(self):
        """An already-answered modal scrolled out of the bottom region must not latch."""
        output = load_fixture("codex_approval_modal_scrollback.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_approval_modal_quoted_in_assistant_reply_is_completed(self):
        """The model describing the modal in prose must not be read as the modal.

        Cannot be excluded by the assistant_after_last_user gate — a real modal
        also appears after assistant bullets — so it is excluded structurally:
        prose embeds the copy mid-sentence instead of owning its own line.
        """
        output = (
            "› why did the last run stall?\n"
            "• The pane was blocked on Codex's Command Approval Required modal, "
            "which offers [a] Accept and [d] Decline and cannot be answered by CAO.\n"
            '• Switch the profile to approval_policy = "never" to avoid it.\n'
            "› \n"
            "  ? for shortcuts                     91% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_choice_keys_without_header_is_completed(self):
        """Choice keys alone are not a modal — both halves must corroborate."""
        output = (
            "› list the approval keys\n"
            "• [a] Accept and [d] Decline are the approval keys.\n"
            "› \n"
            "  ? for shortcuts                     91% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_header_without_choice_keys_is_not_waiting(self):
        """Header alone is not a modal — the choice line must be present too."""
        output = "› run the deploy script\n╭─ Command Approval Required ─╮\n"

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status != TerminalStatus.WAITING_USER_ANSWER

    def test_has_approval_modal_requires_header_above_choices(self):
        """Choice keys ABOVE the header are a partial/scrolled frame, not a live modal."""
        assert not _has_approval_modal_in_bottom(
            "│ [a] Accept  [d] Decline     │\n╭─ Command Approval Required ─╮\n"
        )
        assert _has_approval_modal_in_bottom(
            "╭─ Command Approval Required ─╮\n│ [a] Accept  [d] Decline     │\n"
        )

    def test_get_status_modal_quoted_as_indented_transcript_is_completed(self):
        """The model quoting a modal TRANSCRIPT back must not be read as the modal.

        Harder than prose: the quoted block reproduces the modal's per-line
        structure exactly (header alone on its line, choice keys starting their
        line), so it satisfies the corroboration and line-structure guards. Only
        the left-margin guard separates it — the quote is indented under its
        bullet, the real box is drawn at the margin.
        """
        output = load_fixture("codex_approval_modal_quoted_in_reply.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_modal_quoted_as_markdown_table_is_completed(self):
        """A modal transcribed into a markdown table must not be read as the modal.

        Motivates excluding ASCII ``+-|`` from MODAL_FRAME_CHARS: were they
        stripped as frame chrome, these rows would reduce to the modal shape
        while sitting at the left margin, defeating every guard.
        """
        output = (
            "› document the approval modal\n"
            "• I documented it as:\n"
            "| Command Approval Required |\n"
            "| [a] Accept | [d] Decline |\n"
            "› \n"
            "  ? for shortcuts                     90% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_approval_modal_heavy_box(self):
        """A modal framed in heavy box-drawing glyphs still classifies as WAITING.

        Defensive: only light glyphs have been observed in the wild, but the
        frame style is not contractual and missing a real modal is the costly
        direction.
        """
        output = load_fixture("codex_approval_modal_heavy_box.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_approval_modal_double_box(self):
        """Double-line frame glyphs are stripped as chrome too."""
        output = (
            "› run the deploy script\n"
            "╔═ Command Approval Required ═╗\n"
            "║ [a] Accept  [d] Decline    ║\n"
            "╚════════════════════════════╝\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_has_approval_modal_accepts_framed_box_with_whitespace_gutter(self):
        """A framed box indented as a whole is still a modal.

        The left-margin guard rejects a leading run of whitespace ONLY; a run
        containing frame glyphs is chrome regardless of surrounding padding, so
        indenting the box does not break detection.
        """
        assert _has_approval_modal_in_bottom(
            "    ╭─ Command Approval Required ─╮\n    │ [a] Accept  [d] Decline    │\n"
        )

    def test_has_approval_modal_accepts_unframed_modal_at_left_margin(self):
        """An unframed modal at column 0 is accepted — no indent, so no prose signal."""
        assert _has_approval_modal_in_bottom("Command Approval Required\n[a] Accept  [d] Decline\n")

    def test_has_approval_modal_requires_both_halves_at_left_margin(self):
        """One half framed and the other indented is a quote, not a box."""
        assert not _has_approval_modal_in_bottom(
            "╭─ Command Approval Required ─╮\n    [a] Accept  [d] Decline\n"
        )
        assert not _has_approval_modal_in_bottom(
            "    Command Approval Required\n│ [a] Accept  [d] Decline │\n"
        )

    def test_get_status_answered_modal_with_work_resumed_is_not_waiting(self):
        """An answered modal still in-window, with work running below it, is not WAITING.

        The box has not scrolled out yet, so guards 1-4 all pass; only the
        spinner below the choice line reveals that the modal was answered and
        execution resumed. Reporting WAITING here withholds work from a pane
        that is actively running.
        """
        output = (
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept   [d] Decline    │\n"
            "╰─────────────────────────────╯\n"
            "• Accepted. Running deploy...\n"
            "• Working (3s • esc to interrupt)\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status != TerminalStatus.WAITING_USER_ANSWER
        assert status == TerminalStatus.PROCESSING

    def test_get_status_live_modal_without_spinner_is_still_waiting(self):
        """Control for the spinner guard: no spinner below the box means WAITING."""
        output = (
            "› run the deploy script\n"
            "• I'll run the deploy script now.\n"
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept   [d] Decline    │\n"
            "╰─────────────────────────────╯\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_live_modal_with_stale_spinner_above_is_waiting(self):
        """A spinner in scrollback ABOVE the box must not suppress a live modal.

        Why the spinner guard is scoped to lines strictly below the choice line
        rather than the whole bottom region: with --no-alt-screen a spinner from
        earlier in the same turn can survive above the box, and a region-wide
        test would then miss a genuinely blocked pane.
        """
        output = (
            "› run the deploy script\n"
            "• Working (5s • esc to interrupt)\n"
            "• I need approval to run this.\n"
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept   [d] Decline    │\n"
            "╰─────────────────────────────╯\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_startup_blocking_input_pattern_still_vetoes_readiness(self):
        """Splitting the startup pattern must not weaken the startup-path veto."""
        assert not _has_startup_idle_composer(
            "› Write tests for @filename\n"
            "  gpt-5.6-sol medium · Context 100% left\n"
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept  [d] Decline     │\n"
        )

    def test_modal_taller_than_bottom_region_is_still_waiting(self):
        """A modal taller than STARTUP_PROMPT_BOTTOM_LINES must not fail open.

        The first implementation searched only the bottom 15 lines for BOTH
        halves, so a box with a long command preview pushed its header out of
        the window, dropped the corroboration guard, and returned COMPLETED —
        the exact "pane is free" misreport this class exists to prevent.
        Anchoring bottom-up on the choice line and walking up to the enclosing
        transcript cell removes the height ceiling.
        """
        preview = "".join(f"│ arg-{n:02d}={'x' * 30}   │\n" for n in range(20))
        output = (
            "› run the deploy script\n"
            "• I'll run the deploy script now.\n"
            "╭─ Command Approval Required ─╮\n" + preview + "│ [a] Accept  [d] Decline     │\n"
            "╰─────────────────────────────╯\n"
        )

        assert _has_approval_modal_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    def test_answered_modal_above_live_modal_does_not_veto_the_live_one(self):
        """An answered modal above a live one must not suppress the live one.

        Top-down anchoring found the FIRST header and paired it with the FIRST
        choice line below it, then judged liveness from THAT box. The spinner
        left in scrollback by the first command's execution sits below the first
        choice line, so the answered box vetoed the whole detector and the live
        box below was never considered — get_status fell through to PROCESSING.
        Anchoring on the LAST choice line makes the live modal the subject.

        The surviving spinner is the same --no-alt-screen artefact that
        test_get_status_live_modal_with_stale_spinner_above_is_waiting relies on.
        """
        output = (
            "› run both deploy scripts\n"
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept  [d] Decline     │\n"
            "╰─────────────────────────────╯\n"
            "• Accepted — running ./scripts/deploy-a.sh.\n"
            "• Working (12s • esc to interrupt)\n"
            "• deploy-a.sh finished. deploy-b.sh needs approval.\n"
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept  [d] Decline     │\n"
            "╰─────────────────────────────╯\n"
        )

        assert _has_approval_modal_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    def test_framed_quote_mid_reply_is_not_waiting(self):
        """A framed modal quote the reply CONTINUES past must not latch WAITING.

        Harder than the indented plain-text quote: the model reproduces the box
        glyphs too, so the left-margin guard passes (the leading run contains
        frame chrome, not just spaces) and the old detector latched
        WAITING_USER_ANSWER for as long as the reply stayed on screen — work
        withheld from an idle pane indefinitely.

        The discriminator is positional: a live modal IS the bottom of the pane,
        so only frame rows and footer chrome may follow it. Here the reply's own
        closing sentence follows, which no live modal can have below it.
        """
        output = (
            "› why did the earlier run stall?\n"
            "• The terminal showed:\n"
            "    ╭─ Command Approval Required ─╮\n"
            "    │ [a] Accept  [d] Decline     │\n"
            "    ╰─────────────────────────────╯\n"
            "  so the pane was blocked on approval.\n"
            "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

        assert not _has_approval_modal_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_typed_draft_below_modal_is_not_waiting(self):
        """Text typed into the composer below the box means the box is not the bottom.

        Control for _is_chrome_only's composer case: the EMPTY composer is
        chrome, a composer holding a draft is content.
        """
        assert not _has_approval_modal_in_bottom(
            "╭─ Command Approval Required ─╮\n"
            "│ [a] Accept  [d] Decline     │\n"
            "╰─────────────────────────────╯\n"
            "› and now do the other thing\n"
        )

    def test_framed_quote_ending_a_reply_is_a_known_false_positive(self):
        """Documents the one accepted misread: a framed quote that ENDS the reply.

        With only the empty composer and status bar after it, the quote is
        positionally indistinguishable from a live modal — separating them needs
        semantics this detector does not have. Asserted rather than left
        undocumented so the behaviour is a recorded trade, not a surprise.

        Costs a spurious WAITING_USER_ANSWER (work withheld from an idle pane)
        rather than a COMPLETED (work pasted into a hard-blocked pane), which is
        the safe direction for this detector to be wrong in.
        """
        output = (
            "› why did the earlier run stall?\n"
            "• The terminal showed:\n"
            "    ╭─ Command Approval Required ─╮\n"
            "    │ [a] Accept  [d] Decline     │\n"
            "    ╰─────────────────────────────╯\n"
            "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER


class TestCodexProviderApprovalPromptLive:
    """Tests for the approval prompt codex-cli 0.147.0 ACTUALLY renders.

    The boxed "Command Approval Required" / "[a] Accept" modal that
    TestCodexProviderApprovalModal covers is not emitted by 0.147.0 at all --
    ``strings`` over the vendored native binary finds zero occurrences of that
    copy. The live prompt is a numbered menu (see the fixtures below), so without
    an approval check a pane hard-blocked on a real approval classified as IDLE:
    the prompt's own "› 1. Yes, proceed (y)" cursor line is simultaneously the
    last USER_PREFIX_PATTERN match and an idle-prompt match, so get_status saw a
    user message with no reply after it.

    Detection is STRUCTURAL -- the numbered menu plus its confirm footer, anchored
    bottom-up -- not a list of question titles inside a fixed-height window. The
    tests below pin the three ways the title-in-a-window approach was wrong:
    a long command preview pushed the title out of the window and failed OPEN to
    IDLE (test_live_capture_long_command_preview_is_waiting, against a real
    capture); the title list was incomplete
    (test_network_approval_prompt_is_waiting); and a reply that merely QUOTED the
    copy latched a sticky WAITING_USER_ANSWER onto a ready worker
    (test_quoted_prompt_in_completed_reply_is_not_waiting).
    """

    def test_get_status_live_capture_is_waiting(self):
        """Regression against a real captured approval prompt.

        Fixture is an unedited ``tmux capture-pane -p`` of codex-cli 0.147.0
        parked on an exec approval, produced by launching
        ``codex -a untrusted -s read-only --no-alt-screen`` and asking it to run
        ``mkdir -p``. Before APPROVAL_PROMPT_PATTERN this returned IDLE.
        """
        output = load_fixture("codex_approval_modal_raw.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_from_screen_live_capture_is_waiting(self):
        """The pyte-composited screen path must agree with the buffer path.

        supports_screen_detection is True for this provider, so the screen path
        is what StatusMonitor actually calls in production.
        """
        output = load_fixture("codex_approval_modal_raw.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert (
            provider.get_status_from_screen(output.splitlines())
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_get_status_live_capture_edits_approval_is_waiting(self):
        """Regression against a real captured apply_patch approval.

        Second unedited capture from the same live session, parked on
        "Would you like to make the following edits?" after being asked to edit a
        file under ``-s read-only``. Corroborates that the variants share one
        prompt shape and footer rather than being three unrelated screens.
        Returns IDLE without APPROVAL_PROMPT_PATTERN, same as the exec capture.
        """
        output = load_fixture("codex_approval_edits_raw.txt")

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER
        assert (
            provider.get_status_from_screen(output.splitlines())
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_capture_pane_trailing_padding_does_not_hide_the_prompt(self):
        """Blank padding rows below the prompt must not defeat detection.

        ``tmux capture-pane`` pads to the full pane height, so a live prompt is
        followed by an arbitrary number of empty rows. Those rows are why the
        "nothing but chrome below the footer" guard has to treat blank lines as
        chrome (:func:`_is_chrome_only` does, via ``_is_frame_padding``).
        """
        prompt = (
            "  Would you like to run the following command?\n"
            "\n"
            "  Environment: local\n"
            "\n"
            "  $ mkdir -p /tmp/subdir\n"
            "\n"
            "› 1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "\n"
            "  Press enter to confirm or esc to cancel\n"
        )

        assert _has_approval_prompt_in_bottom(prompt + "\n" * 20)

    @pytest.mark.parametrize(
        "accept_key",
        [
            "enter",
            "space",
            "tab",
            "y",
            # Modified single keys: modifiers join with " + "
            # (key_hint.rs CTRL_PREFIX et al.), so one binding is already
            # multi-token on screen.
            "ctrl + s",
            "shift + tab",
            # Two-stroke chords: RuntimeChordKeymap accepts e.g.
            # tui.keymap.list.accept="ctrl-x ctrl-s" and
            # ShortcutHint::display_label() joins the strokes with a single
            # space (haofeif round 4). A single-token match classified this
            # pane IDLE — the unsafe direction.
            "ctrl + x ctrl + s",
            # Worst legal shape: every modifier on both strokes, 14 tokens.
            "ctrl + shift + alt + x ctrl + shift + alt + s",
        ],
    )
    def test_configurable_confirm_key_still_detected(self, accept_key):
        """The accept key is configurable (``tui.keymap.list.accept``), so the
        footer can read ``Press space to confirm ...`` etc. Detection must key on
        the structural wording, not the literal "enter" — otherwise a custom
        keymap re-creates the original unsafe IDLE classification (haofeif P2).
        The label is not even one token: chords render as e.g.
        ``ctrl + x ctrl + s`` (haofeif round 4)."""
        prompt = (
            "  Would you like to run the following command?\n"
            "\n"
            "  $ rm -rf build\n"
            "\n"
            "› 1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "\n"
            f"  Press {accept_key} to confirm or esc to cancel\n"
        )
        assert _has_approval_prompt_in_bottom(prompt + "\n" * 10)

    def test_chord_confirm_key_is_waiting_via_both_status_paths(self):
        """A two-stroke accept chord must classify WAITING through both public
        entry points, not just the private helper.

        At ``a926f89`` the footer ``Press ctrl + x ctrl + s to confirm ...``
        (the exact rendering of ``tui.keymap.list.accept="ctrl-x ctrl-s"`` at
        0.147.0) made both :meth:`get_status` and :meth:`get_status_from_screen`
        return IDLE for a hard-blocked pane, so queued input was pasted into
        the approval menu (haofeif round 4).
        """
        output = (
            "› do the thing\n"
            "• Working on it.\n"
            "  Would you like to run the following command?\n"
            "\n"
            "  $ mkdir -p /tmp/subdir\n"
            "\n"
            "› 1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "\n"
            "  Press ctrl + x ctrl + s to confirm or esc to cancel\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER
        assert (
            provider.get_status_from_screen(output.splitlines())
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_footer_match_is_bounded_against_prose(self):
        """The multi-token key label is BOUNDED (15 tokens, the worst legal
        chord). A prose sentence that happens to contain "Press" and, much
        later on the same line, "to confirm" must not bridge the two — the
        bound is the regex-level backstop under the structural gates."""
        prose = (
            "  Press the escape key if you would instead like the assistant "
            "to stop what it is doing right now and wait for you to confirm\n"
        )
        assert not re.search(APPROVAL_PROMPT_FOOTER, prose)

    @pytest.mark.parametrize(
        ("keymap_case", "footer_replacement"),
        [
            # tui.keymap.list.accept = [] — an empty list explicitly unbinds
            # (config/src/tui_keymap.rs at rust-v0.147.0), and
            # accept_cancel_hint_line's (None, Some(cancel)) arm renders the
            # cancel hint alone (popup_consts.rs).
            ("accept_unbound_cancel_only", "  Press esc to cancel"),
            # Both list actions unbound: the (None, None) arm renders an empty
            # line — the blocking menu has NO footer at all.
            ("both_unbound_no_footer", ""),
            # Both unbound on a request with a thread label: the overlay
            # appends its own hint, so the whole footer is the thread hint
            # (approval_overlay.rs approval_footer_hint).
            ("both_unbound_thread_hint", "  Press t to open thread"),
        ],
    )
    def test_unbound_accept_keymap_is_waiting_via_both_status_paths(
        self, keymap_case, footer_replacement
    ):
        """An approval menu with the accept action UNBOUND must still classify
        WAITING through both public entry points.

        Codex 0.147.0 renders the same blocking numbered menu either with a
        cancel-only footer or with no footer line at all, so the footer cannot
        be the anchor — the menu is (haofeif round 5). At ``e6f0a57`` these
        shapes returned IDLE from both paths while the overlay stayed active,
        re-enabling delivery into a blocked pane.

        Built from the real capture with only the footer line swapped, so the
        menu/preview/question rows stay pinned to the live rendering.
        """
        raw = load_fixture("codex_approval_modal_raw.txt")
        footer_line = next(line for line in raw.splitlines() if "to confirm" in line)
        output = raw.replace(footer_line, footer_replacement)
        assert output != raw

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert _has_approval_prompt_in_bottom(output)
        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER
        assert (
            provider.get_status_from_screen(output.splitlines())
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_quoted_menu_without_footer_is_still_rejected(self):
        """Making the footer optional must not admit a menu the model QUOTED.

        The discriminator is the column-0 cursor: quoted or continuation prose
        is indented under its bullet, so a pasted menu carries its cursor at
        column >= 2 and finds no anchor even now that no footer is required.
        """
        output = (
            "› what did the approval look like?\n"
            "• It showed this menu:\n"
            "  › 1. Yes, proceed (y)\n"
            "    2. No, and tell Codex what to do differently (esc)\n"
            "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert not _has_approval_prompt_in_bottom(output)
        assert provider.get_status(output) != TerminalStatus.WAITING_USER_ANSWER

    def test_menu_with_reply_below_is_rejected_even_without_footer(self):
        """A scrolled-out menu followed by reply content must stay rejected:
        the menu-block scan below the anchor refuses anything that is not an
        option row, a footer hint, or chrome."""
        output = (
            "› 1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "• proceeding with the command.\n"
            "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

    def test_single_numbered_line_at_bottom_is_not_a_menu(self):
        """A lone column-0 numbered line over the idle composer is NOT a menu.

        APPROVAL_MENU_MIN_OPTIONS is the floor: a genuine approval always
        offers at least accept and decline, so a single-item shape — most
        commonly a user message that happens to start with "1." — must not
        anchor. This is also what keeps the disclosed numbered-list residual
        (below) confined to MULTI-line user lists.
        """
        output = (
            "› 1. run the tests\n" "› \n" "  ? for shortcuts                     88% context left\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

    # The real capture's 108-column option and the tagged renderer's width-100
    # wrapping of it: ListSelectionView wraps rows by default
    # (SelectionRowDisplay::Wrapped) and word_wrap_line indents each
    # continuation to the option text column — 5 columns for a single-digit
    # menu (haofeif round 6).
    _UNWRAPPED_OPTION = (
        "  2. Yes, and don't ask again for commands that start with "
        "`mkdir -p /private/tmp/codex-work-567/subdir` (p)"
    )
    _WRAPPED_OPTION = (
        "  2. Yes, and don't ask again for commands that start with `mkdir -p\n"
        "     /private/tmp/codex-work-567/subdir` (p)"
    )

    def test_wrapped_option_rows_are_waiting_via_both_status_paths(self):
        """A menu whose long option WRAPPED at a narrow pane width must still
        classify WAITING through both public entry points.

        CAO's panes shrink when a narrower terminal attaches and the screen
        path is the production path, so at ``9418e65`` the width-100 rendering
        of this PR's own capture returned IDLE from ``get_status_from_screen``
        while the menu was live (haofeif round 6).
        """
        raw = load_fixture("codex_approval_modal_raw.txt")
        output = raw.replace(self._UNWRAPPED_OPTION, self._WRAPPED_OPTION)
        assert output != raw, "fixture no longer contains the 108-column option"

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert _has_approval_prompt_in_bottom(output)
        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER
        assert (
            provider.get_status_from_screen(output.splitlines())
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_wrapped_anchor_row_is_still_the_anchor(self):
        """The CURSOR row itself can be the one that wraps — the continuation
        sits between the anchor and the next option and must not break the
        below-anchor scan."""
        raw = load_fixture("codex_approval_modal_raw.txt")
        output = raw.replace(self._UNWRAPPED_OPTION, self._WRAPPED_OPTION)
        # move the cursor from option 1 onto the wrapped option 2
        output = output.replace("› 1. Yes, proceed (y)", "  1. Yes, proceed (y)")
        output = output.replace("  2. Yes, and don't ask", "› 2. Yes, and don't ask")
        assert "› 2." in output and "› 1." not in output

        assert _has_approval_prompt_in_bottom(output)

    @pytest.mark.parametrize(
        "tail",
        [
            # after the footer: no option is open, so option-column indent is
            # foreign content again
            "  Press enter to confirm or esc to cancel\n     stray indented prose",
            # after blank filler: same — wrapping never crosses a blank row
            "  3. No, and tell Codex what to do differently (esc)\n\n     stray indented prose",
        ],
    )
    def test_indented_prose_outside_an_option_still_disqualifies(self, tail):
        """Continuation rows are honoured only while INSIDE an option: indented
        prose after the footer or after a blank row still proves the menu is
        not the bottom of the pane."""
        raw = load_fixture("codex_approval_modal_raw.txt")
        needle = tail.splitlines()[0]
        output = raw.replace(needle, tail)
        assert output != raw

        assert not _has_approval_prompt_in_bottom(output)

    def test_two_column_indent_below_an_option_is_not_wrapping(self):
        """The continuation floor is the option TEXT column (5), not the
        2-column indent of the question/footer/ordinary prose.

        The renderer wraps to the width of the "{prefix} {n}. " gutter, so a
        2-column-indented line directly under an option is foreign content and
        must disqualify the block. This is the boundary that keeps the
        numbered-list residual (below) from swallowing a user list that
        continues with ordinary indented prose.
        """
        output = (
            "› 1. run the tests\n"
            "  2. fix whatever fails\n"
            "  then rerun them until green\n"
            "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

    def test_user_numbered_list_at_bottom_is_the_disclosed_residual(self):
        """DOCUMENTED RESIDUAL, asserted so a change is a conscious decision.

        A user message that is itself a numbered list renders with the same
        column-0 gutter marker as a live menu cursor, so parked at the bottom
        of an otherwise idle pane (codex interrupted before replying) it now
        reads WAITING rather than IDLE. That errs toward withholding work —
        never toward pasting into a blocked pane — and clears as soon as codex
        renders any activity below the cell (the case above). The
        footer-anchored detector rejected this shape only by failing open to
        IDLE on every unbound-keymap approval, the dangerous direction.
        """
        output = (
            "› 1. run the tests\n"
            "  2. fix whatever fails\n"
            "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

        assert _has_approval_prompt_in_bottom(output)

    @pytest.mark.parametrize(
        "question",
        [
            "Would you like to run the following command?",
            "Would you like to make the following edits?",
            "Would you like to grant these permissions?",
        ],
    )
    def test_all_three_approval_variants_are_waiting(self, question):
        """exec, apply_patch, and permission-escalation approvals all block the TUI.

        All three strings are present in the 0.147.0 binary and all three park
        the pane on the same numbered menu.
        """
        output = (
            "› do the thing\n"
            "• Working on it.\n"
            f"  {question}\n"
            "\n"
            "› 1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "\n"
            "  Press enter to confirm or esc to cancel\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    def test_question_without_footer_is_not_waiting(self):
        """Corroboration guard: the question alone does not classify as WAITING."""
        assert not _has_approval_prompt_in_bottom(
            "› why did it stall?\n"
            "• Codex asked 'Would you like to run the following command?' and waited.\n"
            "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

    def test_footer_without_question_is_not_waiting(self):
        """Corroboration guard: the footer alone does not classify as WAITING.

        "Press enter to confirm" also appears under non-approval prompts, so on
        its own it is not evidence of an approval.
        """
        assert not _has_approval_prompt_in_bottom(
            "  Name this session\n  Press enter to confirm or esc to cancel\n"
        )

    def test_answered_prompt_scrolled_out_is_not_waiting(self):
        """Once the prompt scrolls out of the region it must stop latching."""
        output = (
            "  Would you like to run the following command?\n"
            "  $ mkdir -p /tmp/subdir\n"
            "› 1. Yes, proceed (y)\n"
            "  Press enter to confirm or esc to cancel\n"
            + "".join(f"• step {n} done.\n" for n in range(16))
            + "› \n"
            "  ? for shortcuts                     88% context left\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_live_capture_long_command_preview_is_waiting(self):
        """A long command preview must not push the prompt out of detection.

        Fixture is an unedited ``tmux capture-pane -p`` of codex-cli 0.147.0
        parked on an exec approval whose command is a 12-line heredoc, produced
        the same way as the two captures above (``codex -a untrusted -s read-only
        --no-alt-screen``) by asking it to write a script with a single
        ``bash -lc`` heredoc. The renderer does NOT truncate the preview.

        This is the P1 fail-open case, and it is real rather than constructed:
        in this capture the question lands on non-blank row 16 counted from the
        bottom, one row outside the 15-row window the title-based detector used,
        so that detector found no title and returned IDLE for a pane hard-blocked
        on a keystroke. IDLE is the dangerous direction -- it invites the
        conductor to send more work into a dead pane.
        """
        output = load_fixture("codex_approval_long_preview_raw.txt")

        # The premise of the regression: the question really is outside a 15-row
        # window of non-blank rows, so this fixture cannot pass by accident.
        rows = [line for line in output.splitlines() if line.strip()]
        assert not any("Would you like to" in line for line in rows[-15:])

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER
        assert (
            provider.get_status_from_screen(output.splitlines())
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_network_approval_prompt_is_waiting(self):
        """The network-access approval is a fourth title on the same menu.

        SYNTHETIC, not a capture: this prompt only fires with
        ``features.network_proxy=true`` AND reachable DNS, and the sandbox the
        other fixtures were captured in has no network. The copy is not invented
        though -- the title and every option string below appear verbatim in the
        0.147.0 native binary's string table alongside the three titles the old
        detector enumerated, which is the point: the title list was a list of the
        variants someone had happened to see, and could not be completed.

        Note this menu carries no ``(y)``/``(esc)`` key hints, so it also
        demonstrates that detection does not depend on those.
        """
        output = (
            "› fetch the changelog from example.com\n"
            "\n"
            "• Fetching https://example.com/CHANGELOG.md\n"
            "\n"
            '  Do you want to approve network access to "example.com"?\n'
            "\n"
            "› 1. Yes, just this once\n"
            "  2. Yes, and allow this host for this conversation\n"
            "  3. Yes, and allow this host in the future\n"
            "  4. No, and block this host in the future\n"
            "\n"
            "  Press enter to confirm or esc to cancel\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER
        assert (
            provider.get_status_from_screen(output.splitlines())
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_detector_does_not_require_a_known_title(self):
        """An unrecognized title over the same menu must still classify as WAITING.

        The whole point of anchoring on structure: a title nobody has catalogued
        yet (0.147.0 also ships "Approve app tool call?", and future releases will
        ship more) still blocks the pane, so it must still be detected.
        """
        output = (
            "› do the thing\n"
            "• Working on it.\n"
            "  Some approval question nobody has catalogued yet?\n"
            "\n"
            "› 1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "\n"
            "  Press enter to confirm or esc to cancel\n"
        )

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    def test_quoted_prompt_in_completed_reply_is_not_waiting(self):
        """A reply that QUOTES the prompt must not latch WAITING_USER_ANSWER.

        This is the P2 quoted-latch case, and the failure it caused is worse than
        a one-off misread: WAITING_USER_ANSWER is sticky, and CodexProvider sets
        ``blocks_orchestrated_input_while_waiting_user_answer``, so a finished
        worker whose summary happened to quote both the question and the footer
        would be held out of rotation with orchestrated delivery blocked.

        Rejected by the "nothing but chrome below the footer" guard: the reply
        continues below the quote and ends at a live composer.
        """
        output = (
            "› summarize what PR #567 changes\n"
            "\n"
            "• PR #567 teaches the Codex provider to recognize the runtime approval\n"
            "  prompt. Codex 0.147.0 renders it as a numbered menu:\n"
            "\n"
            "    Would you like to run the following command?\n"
            "    Environment: local\n"
            "    $ mkdir -p /tmp/subdir\n"
            "  › 1. Yes, proceed (y)\n"
            "    2. Yes, and don't ask again (p)\n"
            "    3. No, and tell Codex what to do differently (esc)\n"
            "    Press enter to confirm or esc to cancel\n"
            "\n"
            "  Before the fix get_status returned IDLE for that screen.\n"
            "\n"
            "›\n"
            "  openai.gpt-5.6-sol high · ~/wt\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen(output.splitlines()) == TerminalStatus.COMPLETED

    def test_quoted_prompt_ending_a_reply_is_not_waiting(self):
        """The harder quoted variant: the quote is the LAST thing in the reply.

        With only the empty composer and status bar below it, the chrome guard
        cannot help -- this is exactly the residual the boxed-modal detector
        documents as a known false positive
        (test_framed_quote_ending_a_reply_is_a_known_false_positive). The numbered
        menu closes it on position instead: Codex draws the live prompt's
        selection cursor flush at column 0, while a quote indented under its
        bullet carries the cursor at column >= 2.
        """
        output = (
            "› what did the approval prompt look like?\n"
            "\n"
            "• It renders like this:\n"
            "\n"
            "    Would you like to run the following command?\n"
            "    $ mkdir -p /tmp/subdir\n"
            "  › 1. Yes, proceed (y)\n"
            "    2. No, and tell Codex what to do differently (esc)\n"
            "    Press enter to confirm or esc to cancel\n"
            "\n"
            "›\n"
            "  openai.gpt-5.6-sol high · ~/wt\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_answered_prompt_with_work_resumed_is_not_waiting(self):
        """Once answered, the prompt must stop latching even though it stays in the buffer.

        The rendered screen drops the prompt entirely on answer -- there is no
        footer left to anchor on -- but the pipe-pane buffer get_status() also
        reads is append-only and keeps the frame. The resumption copy below is
        verbatim from a live 0.147.0 pane observed immediately after pressing
        enter on the curl approval.
        """
        output = (
            "› Fetch https://example.com/ with curl right now.\n"
            "\n"
            "• Running curl https://example.com/\n"
            "\n"
            "  Would you like to run the following command?\n"
            "\n"
            "  $ curl https://example.com/\n"
            "\n"
            "› 1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "\n"
            "  Press enter to confirm or esc to cancel\n"
            "\n"
            "✔ You approved codex to run curl https://example.com/ this time\n"
            "\n"
            "• Ran curl https://example.com/\n"
            "  └ (output elided)\n"
            "\n"
            "• Fetched the page.\n"
            "\n"
            "›\n"
            "  openai.gpt-5.6-sol high · ~/wt\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_menu_without_the_selection_cursor_is_not_waiting(self):
        """Options and a footer with no cursor anywhere are not a live menu.

        Codex always draws the cursor on one option, so its absence means this is
        a rendering of a menu rather than a menu.
        """
        assert not _has_approval_prompt_in_bottom(
            "› do the thing\n"
            "• Working on it.\n"
            "  Would you like to run the following command?\n"
            "  1. Yes, proceed (y)\n"
            "  2. No, and tell Codex what to do differently (esc)\n"
            "  Press enter to confirm or esc to cancel\n"
        )

    def test_single_option_is_not_a_menu(self):
        """One option is not an approval -- an approval can always be declined."""
        assert not _has_approval_prompt_in_bottom(
            "› do the thing\n"
            "• Working on it.\n"
            "› 1. Acknowledged\n"
            "  Press enter to confirm or esc to cancel\n"
        )

    def test_trust_dialog_is_not_matched_by_the_approval_footer(self):
        """The startup trust dialog is a numbered menu too, but a different footer.

        Copy taken from a live 0.147.0 startup screen. It ends "Press enter to
        continue", not "...to confirm", so the approval detector must not claim
        it -- TRUST_PROMPT_PATTERN_V2 owns it, and get_status still reports
        WAITING_USER_ANSWER through that path.
        """
        output = (
            "  Welcome to Codex, OpenAI's command-line coding agent\n"
            "\n"
            "> You are in /private/tmp/codex-cap-567\n"
            "\n"
            "  Do you trust the contents of this directory? Working with untrusted\n"
            "  contents comes with higher risk of prompt injection.\n"
            "\n"
            "› 1. Yes, continue\n"
            "  2. No, quit\n"
            "\n"
            "  Press enter to continue\n"
        )

        assert not _has_approval_prompt_in_bottom(output)

        provider = CodexProvider("test1234", "test-session", "window-0")

        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    def test_startup_path_vetoes_readiness_on_the_live_prompt(self):
        """The startup readiness veto must know the copy Codex actually emits.

        STARTUP_BLOCKING_INPUT_PATTERN only carried the legacy modal's copy, so
        a pane parked on a real approval during initialize() could be read as an
        idle composer and declared ready.
        """
        assert not _has_startup_idle_composer(
            "› Write tests for @filename\n"
            "  gpt-5.6-sol medium · Context 100% left\n"
            "  Would you like to run the following command?\n"
            "› 1. Yes, proceed (y)\n"
            "  Press enter to confirm or esc to cancel\n"
        )

    def test_startup_path_vetoes_readiness_on_the_network_prompt(self):
        """The startup veto must cover the network title too.

        The footer alone already vetoes here, but the title is folded into
        APPROVAL_PROMPT_PATTERN as well: that pattern's only remaining job is this
        permissive negative gate, where an extra match merely keeps the startup
        poll running and so costs nothing.
        """
        assert not _has_startup_idle_composer(
            "› Write tests for @filename\n"
            "  gpt-5.6-sol medium · Context 100% left\n"
            '  Do you want to approve network access to "example.com"?\n'
            "› 1. Yes, just this once\n"
        )


class TestCodexProviderUpdateDialogLive:
    """Live binary tests for update dialog config key. Requires CAO_RUN_LIVE_PROVIDER_TESTS=1."""

    @pytest.mark.skipif(
        os.environ.get("CAO_RUN_LIVE_PROVIDER_TESTS", "") != "1",
        reason="Live provider tests disabled. Set CAO_RUN_LIVE_PROVIDER_TESTS=1 to enable.",
    )
    def test_check_for_update_on_startup_accepted_by_binary(self):
        """check_for_update_on_startup is a recognized config key under --strict-config."""
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_home:
            env = {**os.environ, "CODEX_HOME": tmp_home}
            result = subprocess.run(
                [
                    "codex",
                    "--strict-config",
                    "-c",
                    "check_for_update_on_startup=false",
                    "exec",
                    "--skip-git-repo-check",
                    "echo hi",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            combined = result.stdout + result.stderr
            assert (
                "unknown" not in combined.lower() or "configuration field" not in combined.lower()
            )

    @pytest.mark.skipif(
        os.environ.get("CAO_RUN_LIVE_PROVIDER_TESTS", "") != "1",
        reason="Live provider tests disabled. Set CAO_RUN_LIVE_PROVIDER_TESTS=1 to enable.",
    )
    def test_bogus_config_key_rejected_negative_control(self):
        """Negative control: a bogus key IS rejected under --strict-config."""
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_home:
            env = {**os.environ, "CODEX_HOME": tmp_home}
            result = subprocess.run(
                [
                    "codex",
                    "--strict-config",
                    "-c",
                    "this_key_does_not_exist_xyz_cao_probe=true",
                    "exec",
                    "--skip-git-repo-check",
                    "echo hi",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            combined = result.stdout + result.stderr
            assert "unknown configuration field" in combined.lower()


class TestCodexProviderExitDetection:
    """Tests for detecting when the codex process has exited."""

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_error_when_provider_exited(self, mock_tmux):
        """ERROR when pane command reverts to shell (codex process exited)."""
        mock_tmux.return_value.get_native_status.return_value = None
        mock_tmux.return_value.get_pane_current_command.return_value = "zsh"

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = "zsh"
        output = "OpenAI Codex (v0.98.0)\n› \n% \n"
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_normal_when_codex_running(self, mock_tmux):
        """Normal status detection when codex is still running (pane command != shell)."""
        mock_tmux.return_value.get_native_status.return_value = None
        mock_tmux.return_value.get_pane_current_command.return_value = "codex"

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = "zsh"
        output = (
            "OpenAI Codex (v0.98.0)\n"
            "› \n"
            "  ? for shortcuts                     100% context left\n"
        )
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_ready_verdict_before_init_is_vetoed_by_the_pane_command(self, mock_tmux):
        """A ready-looking frame on a pane whose foreground process is the shell is ERROR.

        This test used to assert the opposite ("exit check gated on
        _initialized"), and that gate is how #1018 happened: a codex that died
        during startup left `› Error: ...` above the shell prompt, the `›` read
        as an idle composer, and nothing could veto it until initialization --
        which that very verdict completed -- so the task was typed into bash.
        """
        mock_tmux.return_value.get_native_status.return_value = None
        mock_tmux.return_value.get_pane_current_command.return_value = "zsh"

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = False
        provider._launched = True  # the codex command has been sent
        provider.shell_baseline = "zsh"
        output = "OpenAI Codex (v0.98.0)\n› \n"
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_skips_exit_check_before_init_for_non_ready_verdicts(self, mock_tmux):
        """Before codex is exec'd the pane IS the shell; a non-ready frame does not read it.

        The gate that remains: between ``send_keys("codex ...")`` and codex's
        exec the pane command still matches the baseline, and a PROCESSING or
        UNKNOWN verdict is not one anyone acts on, so it costs no tmux round
        trip and cannot produce a false ERROR on launch.
        """
        mock_tmux.return_value.get_native_status.return_value = None
        mock_tmux.return_value.get_pane_current_command.return_value = "zsh"

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = False
        provider.shell_baseline = "zsh"
        output = "echo ready\nready\n% codex --yolo --no-alt-screen\n"
        status = provider.get_status(output)

        assert status not in (TerminalStatus.IDLE, TerminalStatus.COMPLETED, TerminalStatus.ERROR)
        mock_tmux.return_value.get_pane_current_command.assert_not_called()

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_get_status_skips_exit_check_without_baseline(self, mock_tmux):
        """Exit check skipped when no shell_baseline was captured."""
        mock_tmux.return_value.get_native_status.return_value = None
        mock_tmux.return_value.get_pane_current_command.return_value = "zsh"

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        provider.shell_baseline = None
        output = "OpenAI Codex (v0.98.0)\n› \n"
        status = provider.get_status(output)

        # Should NOT be ERROR — no baseline to compare against
        assert status == TerminalStatus.IDLE

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_captures_shell_baseline(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """Initialize captures shell_baseline for exit detection."""
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = SETTLED

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider.initialize()

        assert provider.shell_baseline == "zsh"
        mock_tmux.return_value.get_pane_current_command.assert_called_with(
            "test-session", "window-0"
        )


class TestCodexLaunchFlagsValidity:
    """Validate that all flags in the codex launch command are accepted by the binary.

    Gated behind CAO_RUN_LIVE_PROVIDER_TESTS=1 since it invokes the real codex binary.
    """

    @pytest.mark.skipif(
        os.environ.get("CAO_RUN_LIVE_PROVIDER_TESTS", "") != "1",
        reason="Live provider tests disabled. Set CAO_RUN_LIVE_PROVIDER_TESTS=1 to enable.",
    )
    def test_codex_launch_flags_are_valid(self):
        """Every flag in the default launch command must be accepted by codex."""
        import subprocess

        provider = CodexProvider("test1234", "test-session", "window-0", None)
        command = provider._build_codex_command()
        parts = shlex.split(command)

        # Extract flags (anything starting with -)
        flags = [p for p in parts if p.startswith("-")]
        assert flags, "Expected flags in codex launch command"

        # Get codex help to validate flags exist
        help_result = subprocess.run(
            ["codex", "--help"], capture_output=True, text=True, timeout=10
        )
        help_text = help_result.stdout + help_result.stderr

        for flag in flags:
            flag_name = flag.lstrip("-").split("=")[0]
            if flag_name in help_text or f"--{flag_name}" in help_text:
                continue
            # Hidden aliases (e.g. --yolo) don't appear in --help; probe the
            # binary directly — an unknown flag makes clap exit non-zero with
            # "unexpected argument".
            probe = subprocess.run(
                ["codex", flag, "--help"], capture_output=True, text=True, timeout=10
            )
            assert (
                probe.returncode == 0 and "unexpected argument" not in probe.stderr
            ), f"Flag '{flag}' in launch command rejected by codex binary"


class TestCodexProviderBlocksOrchestratedInputWhileWaitingUserAnswer:
    """PR #540 follow-up (raised during the round-2 review pass): CodexProvider must
    opt into `blocks_orchestrated_input_while_waiting_user_answer` -- otherwise, now
    that `initialize()` accepts WAITING_USER_ANSWER (the first-run login menu) as a
    success outcome, an assign/handoff's deferred-init `send_input` would paste the
    orchestrated task straight into the live login menu instead of being held for
    `answer_user_prompt`. Same hazard PR #539's review flagged for ClaudeCodeProvider,
    fixed here the same way (a property override matching hermes.py/antigravity_cli.py).
    """

    def test_property_is_true(self):
        provider = CodexProvider("test1234", "test-session", "window-0", None)
        assert provider.blocks_orchestrated_input_while_waiting_user_answer is True

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.terminal_service._notify_caller_of_deferred_failure")
    @patch("cli_agent_orchestrator.services.terminal_service.get_terminal_metadata")
    @patch("cli_agent_orchestrator.services.terminal_service.status_monitor")
    @patch("cli_agent_orchestrator.services.terminal_service.provider_manager")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_waiting_on_login_menu_leaves_worker_alive_task_undelivered(
        self, mock_tmux, mock_pm, mock_status_monitor, mock_meta, mock_notify
    ):
        """RED (pre-fix, property False): send_input's guard no-ops, the task text
        is pasted into the live login menu via `send_keys`, and the deferred-init
        path treats delivery as having succeeded -- `_notify_caller_of_deferred_failure`
        is never called at all, so this test's own assertion of a undelivered/alive
        worker fails outright (no call to assert on).
        GREEN (post-fix, property True): `send_input` raises `TerminalInputBlockedError`
        before any `send_keys` call, `_schedule_deferred_init` catches it and leaves the
        worker alive (`delete_worker=False`) with nothing pasted.
        """
        from cli_agent_orchestrator.services.terminal_service import (
            _deferred_init_tasks,
            _schedule_deferred_init,
        )

        mock_meta.return_value = {
            "caller_id": "super123",
            "tmux_session": "cao-session",
            "tmux_window": "developer-abcd",
        }
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        # Real provider instance (not a generic mock) so its actual
        # blocks_orchestrated_input_while_waiting_user_answer property value is
        # what send_input's guard consults -- this is the thing under test.
        real_provider = CodexProvider("worker99", "cao-session", "developer-abcd")
        mock_pm.get_provider.return_value = real_provider

        provider_instance = AsyncMock()
        provider_instance.initialize.return_value = True  # succeeded: WAITING_USER_ANSWER reached
        provider_instance.shell_baseline = None

        before_tasks = set(_deferred_init_tasks)
        _schedule_deferred_init(
            provider_instance, "worker99", "do the task", OrchestrationType.ASSIGN, None
        )
        (task,) = set(_deferred_init_tasks) - before_tasks
        await task

        mock_tmux.send_keys.assert_not_called()
        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["delete_worker"] is False


class TestCodexEnvIsOneInlineTable:
    """Reported by review 5222539218 on #584 (item 6).

    ``LOG.LEVEL`` is a schema-valid Agent Plugins environment key. Emitted as
    ``-c mcp_servers.s.env.LOG.LEVEL=…`` it landed in the override PATH, where the
    dot nests it under the wrong TOML table and ``_validate_config_key`` raises --
    aborting the entire Codex launch over one environment variable. The env map
    belongs on the VALUE side, which Codex parses as TOML, so one inline table with
    quoted keys expresses any key.
    """

    @staticmethod
    def _env_table(command: str) -> dict:
        """Parse the single ``…env={ … }`` override back through tomllib."""
        import re as _re

        try:  # Python 3.11+
            import tomllib
        except ModuleNotFoundError:  # unused fallback: CAO requires Python 3.11 or later
            import tomli as tomllib  # type: ignore[no-redef]

        match = _re.search(r"mcp_servers\.s\.env=(\{.*?\})'", command)
        assert match, f"no single env inline table in: {command}"
        return tomllib.loads(f"x = {match.group(1)}")["x"]

    def _build(self, env):
        profile = MagicMock()
        profile.model = None
        profile.system_prompt = ""
        profile.codexProfile = None
        profile.codexConfig = None
        profile.mcpServers = {"s": {"command": "srv", "env": env}}
        with patch(
            "cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile",
            return_value=profile,
        ):
            provider = CodexProvider("test1234", "sess", "win-0", "agent")
            return provider._build_codex_command()

    def test_env_is_written_as_one_inline_table(self):
        command = self._build({"A": "1", "LOG.LEVEL": "info"})
        # Plus this terminal's own CAO_TERMINAL_ID, which #1062 writes into every
        # server's table rather than trusting env_vars inheritance alone.
        assert self._env_table(command) == {
            "A": "1",
            "LOG.LEVEL": "info",
            "CAO_TERMINAL_ID": "test1234",
        }
        assert "env.LOG.LEVEL" not in command, "the dotted key must not reach the path"

    def test_a_dotted_env_key_no_longer_aborts_the_launch(self):
        """The reviewer's exact scenario: this used to raise ValueError."""
        command = self._build({"LOG.LEVEL": "info"})
        assert self._env_table(command)["LOG.LEVEL"] == "info"

    def test_env_values_with_quotes_and_newlines_round_trip_through_tomllib(self):
        command = self._build({'Q"K': 'a"b', "NL": "x\ny"})
        assert self._env_table(command) == {
            'Q"K': 'a"b',
            "NL": "x\ny",
            "CAO_TERMINAL_ID": "test1234",
        }

    def test_a_dotted_server_name_still_raises_for_profile_entries(self):
        """Only PLUGIN entries are pre-filtered; a hand-written profile still fails fast.

        The mapping-time gate cannot see a profile the operator wrote, so the
        provider-side guard on the NAME stays.
        """
        profile = MagicMock()
        profile.model = None
        profile.system_prompt = ""
        profile.codexProfile = None
        profile.codexConfig = None
        profile.mcpServers = {"acme.tools": {"command": "srv"}}
        with patch(
            "cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile",
            return_value=profile,
        ):
            provider = CodexProvider("test1234", "sess", "win-0", "agent")
            with pytest.raises(ValueError, match="mcpServers name"):
                provider._build_codex_command()


class TestCodexNativeCwd:
    """Reported by review 5222539218 on #584 (item 4).

    Codex's config reference documents ``mcp_servers.<id>.cwd`` ("Working directory
    for the MCP stdio server process"), so the plugin's directory is carried
    natively rather than through the ``/bin/sh`` wrapper the formats without such a
    field need.
    """

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_cwd_is_emitted_as_a_config_override(self, mock_load):
        profile = MagicMock()
        profile.model = None
        profile.system_prompt = ""
        profile.codexProfile = None
        profile.codexConfig = None
        profile.mcpServers = {"s": {"command": "srv", "args": ["--x"], "cwd": "/p"}}
        mock_load.return_value = profile
        provider = CodexProvider("test1234", "sess", "win-0", "agent")
        command = provider._build_codex_command()
        assert 'mcp_servers.s.cwd="/p"' in command, command

    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_no_cwd_override_when_the_entry_has_none(self, mock_load):
        profile = MagicMock()
        profile.model = None
        profile.system_prompt = ""
        profile.codexProfile = None
        profile.codexConfig = None
        profile.mcpServers = {"s": {"command": "srv"}}
        mock_load.return_value = profile
        provider = CodexProvider("test1234", "sess", "win-0", "agent")
        assert "mcp_servers.s.cwd=" not in provider._build_codex_command()


class TestCodexInitConfiguredTimeouts:
    """Codex init timeouts must come from settings, not hard-coded literals."""

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.services.settings_service.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_passes_provider_init_timeout_as_the_outer_cap(
        self,
        mock_backend,
        mock_wait_shell,
        mock_wait_status,
        mock_settings,
        mock_base_settings,
        mock_sleep,
    ):
        """The handler's hard cap is ``provider_init_timeout``, not the idle gap.

        Both bounds come from settings rather than a hard-coded 20.0, so an
        operator on a slow/containerized host can widen them without a code
        change. But they are DIFFERENT settings doing different jobs:
        ``startup_prompt_handler_timeout`` is the idle gap (read inside the
        handler) and ``provider_init_timeout`` is the outer cap passed here.
        Passing the gap as the total budget — as this call used to — meant
        lowering the gap for another provider silently truncated codex's whole
        handler, leaving a late dialog undismissed.
        """
        mock_settings.return_value = {
            "provider_init_timeout": 60,
            "startup_prompt_handler_timeout": 45,
        }
        # BaseProvider.get_init_timeout reads settings_service directly.
        mock_base_settings.return_value = mock_settings.return_value
        mock_wait_shell.return_value = True
        codex_launched(mock_backend)
        mock_wait_status.return_value = True
        mock_backend.return_value.get_history.return_value = "OpenAI Codex (v0.98.0)"

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch.object(provider, "_handle_trust_prompt", new_callable=AsyncMock) as mock_trust:
            await provider.initialize()

        # The gap (45) must NOT be what bounds the handler's total run.
        mock_trust.assert_awaited_once_with(outer_timeout=60.0)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.services.settings_service.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_init_timeout_error_reports_the_configured_bound(
        self,
        mock_backend,
        mock_wait_shell,
        mock_wait_status,
        mock_settings,
        mock_base_settings,
        mock_sleep,
    ):
        """The init-timeout message must name the timeout actually applied.

        The bound is ``provider_init_timeout``, but the message was hard-coded
        to "60 seconds" — so an operator who raised or lowered the setting was
        told a number the code never used.
        """
        mock_settings.return_value = {
            "provider_init_timeout": 150,
            "startup_prompt_handler_timeout": 20,
        }
        # BaseProvider.get_init_timeout reads settings_service directly.
        mock_base_settings.return_value = mock_settings.return_value
        mock_wait_shell.return_value = True
        codex_launched(mock_backend)
        mock_wait_status.return_value = False  # never reaches a ready status
        mock_backend.return_value.get_history.return_value = "OpenAI Codex (v0.98.0)"

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch.object(provider, "_handle_trust_prompt", new_callable=AsyncMock):
            with pytest.raises(TimeoutError, match="150"):
                await provider.initialize()

        assert mock_wait_status.await_args.kwargs["timeout"] == 150.0


class TestLiveStartupBlock:
    """``_live_startup_block`` names the block drawn LOWEST in the bottom window.

    Round-3 review of #731 (haofeif), P1: the handler tested each dialog's text
    on its own and so pressed keys into whichever modal was actually live. The
    resolver makes that decision once, by position, before any key is sent.
    """

    _UPDATE = (
        "✨ Update available! 0.142.5 -> 0.144.5\n"
        "1. Update now (runs npm install -g @openai/codex)\n"
        "2. Skip\n"
        "3. Skip until next version\n"
        "Press enter to continue\n"
    )
    _LOGIN = (
        "  Sign in with ChatGPT to use Codex as part of your paid plan\n"
        "> 1. Sign in with ChatGPT\n"
        "  2. Sign in with Device Code\n"
        "  3. Provide your own API key\n"
        "\n"
        "  Press enter to continue\n"
    )
    _TRUST_V1 = (
        "  Since this folder is version controlled, you may wish to "
        "allow Codex to work in this folder without asking for approval.\n"
        "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        "  2. No, ask me to approve edits and commands\n"
    )
    _TRUST_V2 = (
        "  Do you trust the contents of this directory?\n"
        "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        "  2. No, ask me to approve edits and commands\n"
        "\n"
        "  Press enter to continue\n"
    )

    def test_nothing_recognised_is_none(self):
        assert _live_startup_block("OpenAI Codex (v0.98.0)\nTip: try /help") is None

    def test_the_idle_composer_is_a_state(self):
        assert _live_startup_block("OpenAI Codex (v0.98.0)\n› ") == "composer"

    def test_each_block_alone_is_itself(self):
        assert _live_startup_block(self._TRUST_V1) == "trust"
        assert _live_startup_block(self._TRUST_V2) == "trust"
        assert _live_startup_block(self._UPDATE) == "update"
        assert _live_startup_block(self._LOGIN) == "login"

    def test_stale_v1_trust_copy_above_a_live_update_dialog_is_update(self):
        """The reviewer's first reproduction: bare Enter here selects 'Update now'."""
        assert _live_startup_block(self._TRUST_V1 + "\n" + self._UPDATE) == "update"

    def test_stale_v2_trust_copy_above_a_live_login_menu_is_login(self):
        """The reviewer's second reproduction: the v2 header borrowed the menu's footer."""
        stale_v2_header_only = "  Do you trust the contents of this directory?\n"
        assert _live_startup_block(stale_v2_header_only + "\n" + self._LOGIN) == "login"

    def test_live_trust_dialog_stacked_over_a_login_menu_is_trust(self):
        assert _live_startup_block(self._LOGIN + "\n" + self._TRUST_V2) == "trust"

    def test_the_shared_footer_belongs_to_the_lowest_block(self):
        # A login header with no footer of its own does not become a block just
        # because the trust dialog BELOW it renders one.
        login_no_footer = "> 1. Sign in with ChatGPT\n  2. Sign in with Device Code\n"
        assert _live_startup_block(login_no_footer + self._TRUST_V2) == "trust"
        # ...and a v2 header with an idle composer under it is stale copy above
        # the live composer (round 5: the composer is a state of its own).
        assert (
            _live_startup_block("  Do you trust the contents of this directory?\n› ") == "composer"
        )

    def test_a_footer_above_a_block_does_not_count_for_it(self):
        """The discriminating half of footer attribution.

        A login header (or an update header with its menu) drawn BELOW a trust
        dialog, with the only footer on screen belonging to that dialog, is not
        yet a dialog of its own: nothing has been drawn under it. Counting any
        footer anywhere would make the half-rendered lower block win and return
        the handler on a menu that has not finished appearing.

        Nor is the complete block above it live any more (round-4 review of
        #731): the header under it is a modal mid-draw, and the trust dialog's
        bare Enter would land on it. The frame is transitional -- no key, no exit.
        """
        login_no_footer = "> 1. Sign in with ChatGPT\n  2. Sign in with Device Code\n"
        assert _live_startup_block(self._TRUST_V2 + login_no_footer) == "transitional"
        update_no_footer = (
            "✨ Update available! 0.142.5 -> 0.144.5\n"
            "1. Update now (runs npm install -g @openai/codex)\n"
            "3. Skip until next version\n"
        )
        assert _live_startup_block(self._TRUST_V2 + update_no_footer) == "transitional"

    def test_a_half_drawn_header_under_a_live_update_dialog_is_transitional(self):
        """The v2 trust header appearing under a complete update dialog, footer not
        yet drawn: the update dialog is not live to be keyed with '3' either."""
        v2_header_only = "  Do you trust the contents of this directory?\n"
        assert _live_startup_block(self._UPDATE + v2_header_only) == "transitional"
        login_header_only = "> 1. Sign in with ChatGPT\n"
        assert _live_startup_block(self._UPDATE + login_header_only) == "transitional"

    def test_a_half_drawn_header_above_the_live_block_is_stale_not_transitional(self):
        """Position is what separates mid-draw from left-behind. The same footerless
        header ABOVE the complete block is copy the TUI has already replaced, and
        holding the frame for it would leave the live dialog unanswered."""
        update_no_footer = (
            "✨ Update available! 0.142.5 -> 0.144.5\n"
            "1. Update now (runs npm install -g @openai/codex)\n"
            "3. Skip until next version\n"
        )
        assert _live_startup_block(update_no_footer + self._TRUST_V2) == "trust"
        v2_header_only = "  Do you trust the contents of this directory?\n"
        assert _live_startup_block(v2_header_only + self._UPDATE) == "update"

    def test_duplicate_trust_text_is_located_by_its_lowest_occurrence(self):
        """Stale trust copy above a live menu, and a live trust dialog below it.

        Only the LAST occurrence of a signature can be the block currently drawn.
        Locating trust by its first occurrence would put it above the menu and
        hand the frame to "login" -- returning the handler with a live dialog up.
        """
        frame = self._TRUST_V1 + "\n" + self._LOGIN + "\n" + self._TRUST_V2
        assert _live_startup_block(frame) == "trust"
        # And the mirror image: menu copy above, live menu below a stale dialog.
        frame = self._LOGIN + "\n" + self._TRUST_V1 + "\n" + self._LOGIN
        assert _live_startup_block(frame) == "login"

    def test_update_header_without_its_menu_alone_is_transitional(self):
        """Round-5 review of #731: a lone half-drawn header is a modal arriving,
        not nothing. Returning None here let the composer exit fire on a frame
        whose stale composer sat above the header."""
        assert (
            _live_startup_block("✨ Update available! 0.1 -> 0.2\nPress enter to continue\n")
            == "transitional"
        )


class TestStartupHandlerKeysOnlyTheLiveModal:
    """Round-3 review of #731 (haofeif), P1 — reproduced on the exact head.

    Stale trust copy in the bottom window used to be answered with a bare Enter
    regardless of what was actually live below it. Both reproductions below sent
    Enter on the unfixed head; the first never reached the safe '3' path.
    """

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_stale_v1_copy_above_a_live_update_dialog_takes_the_skip_path(
        self, mock_tmux, mock_sleep
    ):
        frame = (
            "  Since this folder is version controlled, you may wish to "
            "allow Codex to work in this folder without asking for approval.\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "\n"
            "✨ Update available! 0.142.5 -> 0.144.5\n"
            "1. Update now (runs npm install -g @openai/codex)\n"
            "2. Skip\n"
            "3. Skip until next version\n"
            "Press enter to continue\n"
        )
        mock_tmux.return_value.get_history.side_effect = [frame, "OpenAI Codex (v0.142.5)\n› "]

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        backend = mock_tmux.return_value
        # '3' was sent BEFORE any Enter: a bare Enter first would have selected
        # "1. Update now" and run a global npm install under every other worker.
        assert backend.send_keys.call_args_list[0].args[2] == "3"
        order = [name for name, _args, _kwargs in backend.mock_calls]
        assert order.index("send_keys") < order.index("send_special_key")
        # Exactly one Enter -- the one confirming '3'. A second would mean the stale
        # trust copy was also "dismissed" as a dialog of its own.
        assert backend.send_special_key.call_count == 1

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.logger.error")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_stale_v2_copy_above_a_live_login_menu_sends_nothing_and_settles(
        self, mock_tmux, mock_error
    ):
        frame = (
            "  Do you trust the contents of this directory?\n"
            "\n"
            "  Sign in with ChatGPT to use Codex as part of your paid plan\n"
            "> 1. Sign in with ChatGPT\n"
            "  2. Sign in with Device Code\n"
            "  3. Provide your own API key\n"
            "\n"
            "  Press enter to continue\n"
        )
        mock_tmux.return_value.get_history.return_value = frame

        provider = CodexProvider("test1234", "test-session", "window-0")
        started = time.monotonic()
        await provider._handle_trust_prompt(idle_gap=20.0, outer_timeout=30.0)

        assert time.monotonic() - started < 5.0, "settled login menu was not recognised"
        # The v2 wording borrowed the menu's footer on the unfixed head and this
        # Enter picked a sign-in method for the operator.
        mock_tmux.return_value.send_special_key.assert_not_called()
        mock_tmux.return_value.send_keys.assert_not_called()
        mock_error.assert_not_called()


class TestCodexInitHonoursProfileTimeout:
    """Round-3 review of #731 (haofeif), P1: the per-profile override was ignored."""

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.services.settings_service.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_profile_override_reaches_all_three_waits(
        self,
        mock_backend,
        mock_wait_shell,
        mock_wait_status,
        mock_load_profile,
        mock_codex_settings,
        mock_base_settings,
        mock_sleep,
    ):
        settings = {"provider_init_timeout": 60, "startup_prompt_handler_timeout": 45}
        mock_codex_settings.return_value = settings
        mock_base_settings.return_value = settings
        profile = MagicMock()
        profile.provider_init_timeout = 180
        profile.codexProfile = None
        mock_load_profile.return_value = profile
        mock_wait_shell.return_value = True
        codex_launched(mock_backend)
        mock_wait_status.return_value = True
        mock_backend.return_value.get_history.return_value = "OpenAI Codex (v0.98.0)"

        provider = CodexProvider("test1234", "test-session", "window-0", agent_profile="slow-box")
        with (
            patch.object(provider, "_handle_trust_prompt", new_callable=AsyncMock) as mock_trust,
            patch.object(provider, "_build_codex_command", return_value="codex"),
        ):
            await provider.initialize()

        # On the unfixed head every one of these received the server default, 60.
        assert mock_wait_shell.await_args.kwargs["timeout"] == 180
        mock_trust.assert_awaited_once_with(outer_timeout=180.0)
        assert mock_wait_status.await_args.kwargs["timeout"] == 180.0

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.services.settings_service.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.get_server_settings")
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_unloadable_profile_falls_back_to_the_server_default(
        self,
        mock_backend,
        mock_wait_shell,
        mock_wait_status,
        mock_load_profile,
        mock_codex_settings,
        mock_base_settings,
        mock_sleep,
    ):
        """Timeout resolution is best-effort; the real, error-raising load comes later."""
        settings = {"provider_init_timeout": 75, "startup_prompt_handler_timeout": 45}
        mock_codex_settings.return_value = settings
        mock_base_settings.return_value = settings
        mock_load_profile.side_effect = FileNotFoundError("no such profile")
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_backend.return_value.get_history.return_value = "OpenAI Codex (v0.98.0)"

        provider = CodexProvider("test1234", "test-session", "window-0", agent_profile="gone")
        with patch.object(provider, "_handle_trust_prompt", new_callable=AsyncMock):
            # Resolution did not abort init; the real, error-raising load in
            # _build_codex_command is what reports the broken profile.
            with pytest.raises(ProviderError, match="gone"):
                await provider.initialize()

        assert mock_wait_shell.await_args.kwargs["timeout"] == 75


class TestStartupHandlerHoldsATransitionalFrame:
    """Round-4 review of #731 (haofeif), P1.

    ``_live_startup_block`` used to name the complete block ABOVE a header that
    was still being drawn under it, so a capture between the TUI's redraw writes
    -- trust dialog still on screen, update header down but its menu not yet --
    keyed the trust dialog's bare Enter into the update dialog appearing below
    it. Reachable only while the trust dialog is not yet marked dismissed by this
    handler (the flag already stops a re-send), i.e. when the operator or a
    previous frame's redraw answered it; the frame is now held instead.
    """

    _TRUST_V2 = (
        "  Do you trust the contents of this directory?\n"
        "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        "  2. No, ask me to approve edits and commands\n"
        "\n"
        "  Press enter to continue\n"
    )
    _UPDATE_HEADER_ONLY = (
        "✨ Update available! 0.142.5 -> 0.144.5\n"
        "1. Update now (runs npm install -g @openai/codex)\n"
    )
    _UPDATE = _UPDATE_HEADER_ONLY + "2. Skip\n3. Skip until next version\nPress enter to continue\n"
    _SETTLED = "OpenAI Codex (v0.98.0)\n› "

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_no_key_is_sent_while_a_lower_modal_is_mid_draw(self, mock_tmux, mock_sleep):
        """Frame 1 is the mid-redraw capture; frame 2 the finished update dialog.

        On the unfixed head frame 1 returned "trust" and the handler pressed Enter
        -- the key that selects "1. Update now" once the menu finishes drawing.
        Fixed, the only Enter is the one that confirms '3' on frame 2, and it is
        sent AFTER the '3'.
        """
        mid_redraw = self._TRUST_V2 + self._UPDATE_HEADER_ONLY
        finished = self._TRUST_V2 + self._UPDATE
        mock_tmux.return_value.get_history.side_effect = frames(mid_redraw, finished, self._SETTLED)

        provider = CodexProvider("test1234", "test-session", "window-0")
        await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        backend = mock_tmux.return_value
        keys = [
            (call[0], call[1][2:])
            for call in backend.mock_calls
            if call[0] in ("send_keys", "send_special_key")
        ]
        assert keys == [
            ("send_keys", ("3",)),
            ("send_special_key", ("Enter",)),
        ], keys


class TestIdleGapIsJudgedOnAFreshFrame:
    """Round-4 review of #731 (haofeif), P2 -- and the broader hole behind it.

    The idle-gap exit ran at the top of the loop, before the poll. Two ways that
    returned the handler onto a dialog:

    * ``idle_gap`` of one second (the smallest the settings validator accepts):
      the mandatory one-second sleep after a dismissal expired the gap by itself,
      so a follow-up dialog already rendered was never read.
    * any gap: a dismissed dialog still on screen when the gap elapsed was not
      consulted, so the exit the handler's own comment said was blocked was not.

    Both left ``initialize()`` to succeed on WAITING_USER_ANSWER and the initial
    message to be refused. The gap is now judged on the frame read after it
    elapses, and only a frame with no dialog on it may return.
    """

    _TRUST_V1 = (
        "  Since this folder is version controlled, you may wish to "
        "allow Codex to work in this folder without asking for approval.\n"
        "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
    )
    _UPDATE = (
        "✨ Update available! 0.142.5 -> 0.144.5\n"
        "1. Update now (runs npm install -g @openai/codex)\n"
        "2. Skip\n"
        "3. Skip until next version\n"
        "Press enter to continue\n"
    )
    _SETTLED = "OpenAI Codex (v0.98.0)\n› "

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_one_second_gap_still_reads_the_frame_after_the_sleep(
        self, mock_backend, mock_sleep
    ):
        """Trust answered at t=0; the update dialog is on screen by t=1.

        Unfixed: the t=1 check saw 1.0 >= 1.0 and returned before reading, so the
        update dialog was never dismissed (no '3' was ever sent).
        """
        mock_backend.return_value.get_history.side_effect = frames(
            self._TRUST_V1, self._UPDATE, self._SETTLED
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        # deadline, last_prompt_time, poll1 now, trust reset, poll2 now, update
        # reset, poll3 now (settled frame, gap elapsed -> return).
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 2.0),
        ):
            await provider._handle_trust_prompt(idle_gap=1.0, outer_timeout=120.0)

        mock_backend.return_value.send_keys.assert_called_once_with(
            "test-session", "window-0", "3", enter_count=0
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_gap_does_not_return_onto_a_dialog_still_on_screen(
        self, mock_backend, mock_sleep
    ):
        """The dismissed trust dialog is still rendered when the gap elapses.

        Unfixed: the t=10 check returned without a read (1 poll total). Fixed:
        the frame is read, the dialog on it holds the exit, and the handler
        returns on the next frame, which is quiet (3 polls).
        """
        mock_backend.return_value.get_history.side_effect = frames(
            self._TRUST_V1, self._TRUST_V1, self._SETTLED
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 10.0, 11.0),
        ):
            await provider._handle_trust_prompt(idle_gap=5.0, outer_timeout=120.0)

        assert mock_backend.return_value.get_history.call_count == 3
        # And the still-rendered dialog was not answered a second time.
        mock_backend.return_value.send_special_key.assert_called_once()


class TestDismissedTrustWordingIsNotWaiting:
    """Round-4 review of #731 (haofeif), P1 -- on a check that predates the PR.

    ``get_status`` matched the v1 trust wording anywhere in what it was handed,
    while the v2 header, the update dialog and the login menu were all
    bottom-anchored. The v0.130+ trust dialog draws the v2 header over the v1
    option text, so once it is dismissed that option line can sit above the
    composer and keep the terminal WAITING_USER_ANSWER for a prompt no longer on
    screen: ``initialize()`` accepts that as success and the orchestrated-input
    guard then refuses the initial message into it.
    """

    _DISMISSED_TRUST = (
        "  Do you trust the contents of this directory?\n"
        "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        "  2. No, ask me to approve edits and commands\n"
    )
    # Enough chrome to push the dismissed dialog out of the 15-line bottom window.
    _CHROME = "".join(f"  startup line {index}\n" for index in range(16))
    _IDLE = "› \n  ? for shortcuts                     100% context left\n"

    def test_dismissed_wording_above_the_window_is_not_waiting(self):
        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(self._DISMISSED_TRUST + self._CHROME + self._IDLE)
        assert status != TerminalStatus.WAITING_USER_ANSWER
        assert status == TerminalStatus.IDLE

    def test_the_same_wording_inside_the_window_is_still_waiting(self):
        """The positive control: a live v1 dialog is in view and still reports."""
        provider = CodexProvider("test1234", "test-session", "window-0")
        status = provider.get_status(self._CHROME + self._DISMISSED_TRUST)
        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_rendered_screen_path_is_anchored_the_same_way(self):
        """The default (pyte) path strips blank rows and reuses get_status, so
        the anchor must hold on a padded screen too."""
        provider = CodexProvider("test1234", "test-session", "window-0")
        rows = (self._DISMISSED_TRUST + self._CHROME + self._IDLE).splitlines()
        screen = rows + [""] * (200 - len(rows))
        assert provider.get_status_from_screen(screen) == TerminalStatus.IDLE


class TestComposerIsPartOfThePositionalModel:
    """Round-5 review of #731 (haofeif), P1: the live composer was absent from the
    positional startup-state model, giving two opposite failures of one invariant.
    """

    _TRUST_V2 = (
        "  Do you trust the contents of this directory?\n"
        "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
        "  2. No, ask me to approve edits and commands\n"
        "\n"
        "  Press enter to continue\n"
    )
    _UPDATE_HEADER_ONLY = (
        "✨ Update available! 0.142.5 -> 0.144.5\n"
        "1. Update now (runs npm install -g @openai/codex)\n"
    )
    _UPDATE = _UPDATE_HEADER_ONLY + "2. Skip\n3. Skip until next version\nPress enter to continue\n"
    _COMPOSER = "› \n  ? for shortcuts                     100% context left\n"

    # -- the resolver --------------------------------------------------------

    def test_dismissed_trust_wording_above_the_live_composer_is_composer(self):
        """The v0.130+ dialog leaves its option line in view after Enter."""
        frame = (
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n" + self._COMPOSER
        )
        assert _live_startup_block(frame) == "composer"
        assert _live_startup_block(self._TRUST_V2 + self._COMPOSER) == "composer"

    def test_a_header_drawing_below_a_stale_composer_is_transitional(self):
        assert _live_startup_block(self._COMPOSER + self._UPDATE_HEADER_ONLY) == "transitional"

    def test_a_complete_dialog_below_a_stale_composer_is_the_dialog(self):
        assert _live_startup_block(self._COMPOSER + self._UPDATE) == "update"
        assert _live_startup_block(self._COMPOSER + self._TRUST_V2) == "trust"

    def test_a_dialog_selector_line_is_not_a_composer(self):
        """``› 1. Yes, ...`` is the dialog's own cursor, not an idle prompt."""
        assert _live_startup_block(self._TRUST_V2) == "trust"

    # -- get_status ------------------------------------------------------------

    def test_get_status_is_not_waiting_on_wording_left_above_the_composer(self):
        """The round-4 anchor only removed DISTANT stale text; this is the same
        wording three lines above the live composer, inside the window."""
        provider = CodexProvider("test1234", "test-session", "window-0")
        frame = (
            "  Do you trust the contents of this directory?\n"
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n"
            "  Press enter to continue\n" + self._COMPOSER
        )
        assert provider.get_status(frame) == TerminalStatus.IDLE

    def test_get_status_is_waiting_on_a_dialog_drawn_below_the_composer(self):
        provider = CodexProvider("test1234", "test-session", "window-0")
        assert (
            provider.get_status(self._COMPOSER + self._UPDATE) == TerminalStatus.WAITING_USER_ANSWER
        )
        assert (
            provider.get_status(self._COMPOSER + self._UPDATE_HEADER_ONLY)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    # -- the handler -----------------------------------------------------------

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_no_stray_enter_into_a_composer_below_dismissed_wording(
        self, mock_tmux, mock_sleep
    ):
        """An operator answered the prompt between polls; the composer is live.

        Unfixed: the wording won as "trust", Enter was sent into the composer,
        and the handler waited on a dialog that was not there.
        """
        frame = (
            "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
            "  2. No, ask me to approve edits and commands\n" + self._COMPOSER
        )
        mock_tmux.return_value.get_history.side_effect = frames(frame)

        provider = CodexProvider("test1234", "test-session", "window-0")
        outcome = await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        assert outcome == "settled"
        mock_tmux.return_value.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_startup_is_not_declared_ready_under_a_modal_mid_redraw(
        self, mock_tmux, mock_sleep
    ):
        """A stale composer above a header still being drawn.

        Unfixed: no complete block -> None -> the composer exit fired and the
        update dialog that finished drawing a frame later was never answered.
        """
        mock_tmux.return_value.get_history.side_effect = frames(
            self._COMPOSER + self._UPDATE_HEADER_ONLY,
            self._COMPOSER + self._UPDATE,
            SETTLED,
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        outcome = await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        assert outcome == "settled"
        mock_tmux.return_value.send_keys.assert_called_once_with(
            "test-session", "window-0", "3", enter_count=0
        )


class TestOuterCapWithADialogUpFailsInitialization:
    """Round-5 review of #731 (haofeif), P2: the handler's cap exhaustion was
    logged and swallowed, and ``initialize()`` then accepted the still-live
    dialog through the WAITING_USER_ANSWER path meant for the login menu."""

    _TRUST_V1 = (
        "  Since this folder is version controlled, you may wish to "
        "allow Codex to work in this folder without asking for approval.\n"
        "› 1. Yes, allow Codex to work in this folder without asking for approval\n"
    )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_handler_reports_blocked_when_the_dialog_outlives_the_cap(
        self, mock_backend, mock_sleep
    ):
        mock_backend.return_value.get_history.return_value = self._TRUST_V1

        provider = CodexProvider("test1234", "test-session", "window-0")
        # deadline, last_prompt_time, poll1 now, trust reset, poll2 now (still up), cap.
        with patch(
            "cli_agent_orchestrator.providers.codex.time",
            fake_clock(0.0, 0.0, 0.0, 0.0, 5.0, 100.0),
        ):
            outcome = await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=60.0)

        assert outcome == "blocked"
        # Dismissed once; a still-rendered dialog is never re-keyed.
        mock_backend.return_value.send_special_key.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_initialize_fails_instead_of_succeeding_on_the_stuck_dialog(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """Unfixed: ``initialize()`` returned True here (the dialog reads as
        WAITING_USER_ANSWER), and every assign/handoff was then refused."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = self._TRUST_V1

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch.object(provider, "_handle_trust_prompt", new=AsyncMock(return_value="blocked")):
            with pytest.raises(TimeoutError, match="could not be dismissed"):
                await provider.initialize()
        mock_wait_status.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_a_dialog_that_appears_after_the_handler_is_not_readiness(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """WAITING_USER_ANSWER satisfied the readiness wait, but the pane shows
        an update dialog, not the login menu."""
        update = (
            "✨ Update available! 0.142.5 -> 0.144.5\n"
            "1. Update now (runs npm install -g @openai/codex)\n"
            "2. Skip\n"
            "3. Skip until next version\n"
            "Press enter to continue\n"
        )
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = update

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch.object(provider, "_handle_trust_prompt", new=AsyncMock(return_value="settled")):
            with pytest.raises(TimeoutError, match="startup dialog on screen"):
                await provider.initialize()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_the_login_menu_is_still_a_successful_start(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        login = (
            "  Sign in with ChatGPT to use Codex as part of your paid plan\n"
            "> 1. Sign in with ChatGPT\n"
            "  2. Sign in with Device Code\n"
            "  3. Provide your own API key\n"
            "\n"
            "  Press enter to continue\n"
        )
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = login

        provider = CodexProvider("test1234", "test-session", "window-0")
        assert await provider.initialize() is True


class TestTransitionalIsAStartupOnlyState:
    """Round-7 review of #731 (gutosantos82, blocking; haofeif, P3).

    ``transitional`` names a lone recognised startup header with no completing
    footer/menu. During startup that is a modal mid-redraw and must hold every
    exit -- but ``get_status`` runs for the whole session, and on an
    initialized terminal the same shape is the model QUOTING a startup phrase
    in its own reply. Mapping it to WAITING_USER_ANSWER flipped frames that
    ``main`` classified PROCESSING, so a supervisor saw a generating worker as
    blocked on input. The state is now honoured only until initialization is
    over. ``initialize()``'s post-readiness check, which legitimately cares,
    also stopped condemning it on a single read: a login menu caught between
    redraw writes at that one instant now gets re-read instead of failing an
    otherwise-valid start.
    """

    # The reviewer's reproduction shape: an active turn (user message, reply
    # bullets, live progress spinner) whose prose quotes one startup phrase.
    _QUOTED_HEADERS = [
        "Do you trust the contents of this directory?",
        "Sign in with ChatGPT to use Codex as part of your paid plan",
        "✨ Update available! 0.142.5 -> 0.144.5",
    ]

    @staticmethod
    def _mid_turn_frame(quoted: str) -> str:
        return (
            "› tell me what the codex first-run flow looks like\n"
            "• The first-run flow can show a few dialogs. One asks:\n"
            f"  {quoted}\n"
            "  and there may be more before the composer appears.\n"
            "• Working (3s • esc to interrupt)\n"
        )

    @pytest.mark.parametrize("quoted", _QUOTED_HEADERS)
    def test_quoted_startup_phrase_mid_turn_is_processing_once_initialized(self, quoted):
        frame = self._mid_turn_frame(quoted)
        # The precondition the mapping decision rests on: the resolver DOES read
        # this frame as transitional, so the outcome below is the gating.
        assert _live_startup_block(frame) == "transitional"

        provider = CodexProvider("test1234", "test-session", "window-0")
        provider._initialized = True
        assert provider.get_status(frame) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize("quoted", _QUOTED_HEADERS)
    def test_the_same_frame_is_still_waiting_during_startup(self, quoted):
        """The conservative reading is kept where it is load-bearing:
        ``initialize()``'s readiness wait may accept a mid-redraw frame as
        WAITING, and its post-readiness re-reads then resolve it."""
        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(self._mid_turn_frame(quoted)) == (
            TerminalStatus.WAITING_USER_ANSWER
        )

    _LOGIN_HEADER_ONLY = (
        "  Sign in with ChatGPT to use Codex as part of your paid plan\n"
        "> 1. Sign in with ChatGPT\n"
    )
    _LOGIN_COMPLETE = _LOGIN_HEADER_ONLY + (
        "  2. Sign in with Device Code\n"
        "  3. Provide your own API key\n"
        "\n"
        "  Press enter to continue\n"
    )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_post_readiness_rides_out_a_login_menu_mid_redraw(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """Header drawn, footer not yet, at the exact post-readiness instant.

        On the previous head this one-shot read raised TimeoutError against a
        start the handler's own loop would have ridden out.
        """
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.side_effect = frames(
            self._LOGIN_HEADER_ONLY, self._LOGIN_COMPLETE
        )

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch.object(provider, "_handle_trust_prompt", new=AsyncMock(return_value="settled")):
            assert await provider.initialize() is True

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.wait_until_status")
    @patch("cli_agent_orchestrator.providers.codex.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_a_frame_that_never_resolves_still_fails_the_start(
        self, mock_tmux, mock_wait_shell, mock_wait_status, mock_sleep
    ):
        """The ride-out is bounded: a header that never completes is a failed
        start, exactly as before -- just judged on the last re-read, not the
        first."""
        mock_wait_shell.return_value = True
        codex_launched(mock_tmux)
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = self._LOGIN_HEADER_ONLY

        provider = CodexProvider("test1234", "test-session", "window-0")
        with patch.object(provider, "_handle_trust_prompt", new=AsyncMock(return_value="settled")):
            with pytest.raises(TimeoutError, match="startup dialog on screen"):
                await provider.initialize()

        # One initial read plus every re-read: the bound is the constant, not luck.
        assert (
            mock_tmux.return_value.get_history.call_count == 1 + POST_READINESS_TRANSITIONAL_REREADS
        )


class TestCodexAccountNoticeAtStartup:
    """#739: a `•` account notice in the startup chrome blocked every launch.

    Codex prints account/product notices as ordinary bullets between the
    welcome banner and the idle composer:

        • You have 1 usage limit reset available. Run /usage to use one.

    Reported against a live codex-cli 0.153.2 and reproduced on 0.153.4. Two
    independent failures on one glyph:

    1. ``_has_startup_idle_composer``'s activity veto refused readiness on a
       pane sitting at its idle composer, so ``_handle_trust_prompt`` could
       only ever end at its ``provider_init_timeout`` outer cap and log "no
       prompt or welcome banner detected" about a fully started Codex.
    2. ``get_status`` took the "reply whose › user marker was evicted" branch
       off the same bullet and answered COMPLETED for a worker that had never
       been given a task -- the direction the code's own comment calls "the
       dangerous case -- it tells the conductor the agent is free".

    Both now go through ``_is_pre_turn_startup_frame``: a frame still showing
    the welcome banner with no submitted user cell above the footer cutoff has
    run no turn, so its bullets are chrome. Nothing about the notice copy is
    matched, so the next notice Codex invents is covered too.
    """

    # The reporter's capture (issue body), 0.153.2.
    _NOTICE_PANE = (
        "╭──────────────────────────────────────────────────────────╮\n"
        "│ >_ OpenAI Codex (v0.153.2)                               │\n"
        "│ model:       gpt-5.6-sol   /model to change              │\n"
        "│ directory:   /tmp/cao/work                               │\n"
        "│ permissions: YOLO mode                                   │\n"
        "╰──────────────────────────────────────────────────────────╯\n"
        "\n"
        "  Tip: Use /copy or press Ctrl+O to copy the latest agent response as Markdown.\n"
        "\n"
        "• You have 1 usage limit reset available. Run /usage to use one.\n"
        "\n"
        "› Ask Codex to do anything\n"
        "\n"
        "  gpt-5.6-sol default · /tmp/cao/work\n"
    )
    # @mastash3ff's capture, 0.153.4: the 0.149+ `»` composer glyph, a
    # different Tip line, the plural notice, and a `model · path` footer.
    _NOTICE_PANE_V2 = (
        "╭───────────────────────────────────────────────────╮\n"
        "│ >_ OpenAI Codex (v0.153.4)                        │\n"
        "╰───────────────────────────────────────────────────╯\n"
        "  Tip: [tui.keymap] in ~/.codex/config.toml lets you rebind supported shortcuts.\n"
        "• You have 3 usage limit resets available. Run /usage to use one.\n"
        "» Ask Codex to do anything\n"
        "  gpt-6-astra ultra · ~/pa\n"
    )

    @pytest.mark.parametrize("pane", [_NOTICE_PANE, _NOTICE_PANE_V2])
    def test_notice_bullet_does_not_veto_startup_readiness(self, pane):
        # The precondition the bug rested on: the bullet IS still an
        # STARTUP_ACTIVITY_PATTERN match in the bottom window, so this asserts
        # the new classification and not a changed capture.
        tail = "\n".join(pane.splitlines()[-STARTUP_PROMPT_BOTTOM_LINES:])
        assert re.search(STARTUP_ACTIVITY_PATTERN, tail, re.MULTILINE) is not None
        assert _is_pre_turn_startup_frame(pane) is True
        assert _has_startup_idle_composer(pane) is True

    @pytest.mark.parametrize("pane", [_NOTICE_PANE, _NOTICE_PANE_V2])
    def test_notice_bullet_is_not_a_model_reply(self, pane):
        """IDLE, not COMPLETED: the worker is ready and has nothing to report."""
        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(pane) == TerminalStatus.IDLE

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock)
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    async def test_startup_handler_settles_on_a_notice_pane(self, mock_tmux, mock_sleep):
        """End to end through the handler: "settled", not the outer cap.

        On the unfixed head this loop ran the full ``outer_timeout`` and
        returned "unresolved".
        """
        mock_tmux.return_value.get_history.side_effect = frames(self._NOTICE_PANE)

        provider = CodexProvider("test1234", "test-session", "window-0")
        outcome = await provider._handle_trust_prompt(idle_gap=30.0, outer_timeout=30.0)

        assert outcome == "settled"
        backend = mock_tmux.return_value
        assert [
            call[0] for call in backend.mock_calls if call[0] in ("send_keys", "send_special_key")
        ] == []

    # ---- the veto still vetoes everything it was introduced for ----

    def test_a_live_spinner_still_vetoes(self):
        pane = self._NOTICE_PANE.replace(
            "› Ask Codex to do anything",
            "• Working (3s • esc to interrupt)\n\n› Ask Codex to do anything",
        )
        assert _has_startup_idle_composer(pane) is False

    def test_a_turn_tree_row_still_vetoes(self):
        pane = self._NOTICE_PANE.replace(
            "› Ask Codex to do anything",
            "• Ran ls -la\n  └ src test\n\n› Ask Codex to do anything",
        )
        assert _has_startup_idle_composer(pane) is False

    def test_an_error_cell_still_vetoes(self):
        pane = self._NOTICE_PANE.replace(
            "› Ask Codex to do anything",
            "■ stream error: request failed\n\n› Ask Codex to do anything",
        )
        assert _has_startup_idle_composer(pane) is False

    def test_a_bullet_under_a_submitted_user_cell_still_vetoes(self):
        """A dispatched turn is not a pre-turn frame, banner in view or not."""
        pane = self._NOTICE_PANE.replace(
            "› Ask Codex to do anything",
            "› summarize the repo\n• Here is the summary you asked for.\n\n"
            "› Ask Codex to do anything",
        )
        assert _is_pre_turn_startup_frame(pane) is False
        assert _has_startup_idle_composer(pane) is False

    def test_a_reply_whose_user_marker_was_evicted_is_still_completed(self):
        """The COMPLETED branch #739 touches keeps its reason for existing.

        A transcript long enough to evict its › user marker has pushed the
        welcome banner out of the rolling buffer too, so the gate does not fire.
        """
        pane = (
            "• I finished the refactor and all the tests pass.\n"
            "\n"
            "› Ask Codex to do anything\n"
            "\n"
            "  gpt-5.6-sol default · /tmp/cao/work\n"
        )
        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(pane) == TerminalStatus.COMPLETED

    def test_a_reply_that_merely_names_the_product_is_still_completed(self):
        """A reply mentioning "OpenAI Codex" must not read as the startup banner.

        ``_is_pre_turn_startup_frame`` anchors on BANNER_VERSION_PATTERN, not
        the bare "OpenAI Codex" substring: the versioned banner line is
        startup chrome the model does not render into a reply, so a reply
        that merely names the product does not flip this COMPLETED to IDLE.
        """
        pane = (
            "• Sure, I'm OpenAI Codex and I finished the refactor.\n"
            "\n"
            "› Ask Codex to do anything\n"
            "\n"
            "  gpt-5.6-sol default · /tmp/cao/work\n"
        )
        provider = CodexProvider("test1234", "test-session", "window-0")
        assert provider.get_status(pane) == TerminalStatus.COMPLETED
