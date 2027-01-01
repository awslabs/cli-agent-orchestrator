"""Unit tests for Claude Code provider."""

import json
import logging
import os
import re
import shlex
import socket
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from test.providers.claude_bypass_dialog import ASKS_FOR_BYPASS, DIALOG, frames
from test.providers.claude_ready_screen import READY_SCREEN
from unittest.mock import MagicMock, call, patch
from uuid import UUID

import pyte
import pytest

from cli_agent_orchestrator.backends.base import InputNotSentError, TerminalBackendError
from cli_agent_orchestrator.clients.tmux import TmuxLookupError
from cli_agent_orchestrator.models.agent_profile import (
    AgentProfile,
    ContainerConfig,
    ContainerPathMap,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers import claude_code
from cli_agent_orchestrator.providers.claude_code import (
    EXTRACTION_RESPONSE_PATTERN,
    NEW_TUI_BOX_SPINNER_PATTERN,
    ClaudeCodeProvider,
    ProviderError,
)
from cli_agent_orchestrator.providers.manager import ProviderManager

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def cleanup_tmp_files():
    """Remove temp prompt/mcp files created by _build_claude_command during tests."""
    yield
    tmp_dir = Path.home() / ".aws" / "cli-agent-orchestrator" / "tmp"
    if tmp_dir.exists():
        for f in tmp_dir.glob("test*.prompt"):
            f.unlink(missing_ok=True)
        for f in tmp_dir.glob("test*.mcp.json"):
            f.unlink(missing_ok=True)
        for f in tmp_dir.glob("term-*.prompt"):
            f.unlink(missing_ok=True)
        for f in tmp_dir.glob("term-*.mcp.json"):
            f.unlink(missing_ok=True)


# All initialization tests need to patch _ensure_skip_bypass_prompt_setting
# to avoid writing to the real ~/.claude/settings.json.
_PATCH_SETTINGS = patch.object(ClaudeCodeProvider, "_ensure_skip_bypass_prompt_setting")


def _extract_mcp_config(command: str) -> dict:
    args = shlex.split(command)
    assert "--strict-mcp-config" in args
    mcp_file = Path(args[args.index("--mcp-config") + 1])
    try:
        return json.loads(mcp_file.read_text())
    finally:
        mcp_file.unlink(missing_ok=True)


@patch.object(claude_code, "_prepare_socket", new=lambda _: None)
class TestClaudeCodeProviderInitialization:
    """Tests for ClaudeCodeProvider initialization."""

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_success(self, mock_tmux, mock_wait_status, mock_wait_shell, _):
        """Test successful initialization."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        # First call is the pre-launch snapshot, subsequent calls return Claude output
        mock_tmux.get_history.side_effect = [
            "",
            READY_SCREEN,
            READY_SCREEN,
        ]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        with patch.object(provider, "get_status", return_value=TerminalStatus.IDLE):
            result = await provider.initialize()

        assert result is True
        assert provider._initialized is True
        mock_wait_shell.assert_called_once()
        mock_tmux.send_keys.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_shell_timeout(self, mock_tmux, mock_wait_shell):
        """Test initialization with shell timeout."""
        mock_wait_shell.return_value = False

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")

        with pytest.raises(TimeoutError, match="Shell initialization timed out"):
            await provider.initialize()

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_timeout(self, mock_tmux, mock_wait_status, mock_wait_shell, _):
        """Test initialization timeout when no Claude markers appear.

        Round-3 review fix (call-me-ram): reverted back to a bare TimeoutError -- the
        keep-worker-alive signal for a *recognized* WAITING_USER_ANSWER prompt no longer needs to
        flow through this raise site as of the round-2 fix (it now comes from send_input's own
        guard), so this genuinely-unrecognized-status fallback goes back to TimeoutError, matching
        main's clean teardown behavior for a broken launch instead of leaking an unreapable
        UNKNOWN-status worker. The message text is unchanged.
        """
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = False
        # Snapshot and loop return the same content → no new Claude markers
        mock_tmux.get_history.return_value = "some shell output"

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")

        with (
            patch.object(provider, "_handle_startup_prompts"),
            patch("cli_agent_orchestrator.providers.claude_code.time.time", side_effect=[0, 31]),
            patch("cli_agent_orchestrator.providers.claude_code.time.sleep"),
        ):
            with pytest.raises(TimeoutError, match="Claude Code initialization timed out"):
                await provider.initialize()

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_with_agent_profile(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load, _
    ):
        """Test initialization with agent profile."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.get_history.side_effect = [
            "",
            READY_SCREEN,
            READY_SCREEN,
        ]
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "Test system prompt"
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_profile.provider_init_timeout = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("test123", "test-session", "window-0", "test-agent")
        with patch.object(provider, "get_status", return_value=TerminalStatus.IDLE):
            result = await provider.initialize()

        assert result is True
        mock_load.assert_called_once_with("test-agent")

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_with_missing_profile_falls_back_to_native_agent(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load, _
    ):
        """Test missing CAO profile falls back to --agent <name> for native agent store."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_load.side_effect = FileNotFoundError("Profile not found")
        mock_tmux.get_history.side_effect = [
            "",
            READY_SCREEN,
            READY_SCREEN,
        ]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0", "my-native-agent")
        with patch.object(provider, "get_status", return_value=TerminalStatus.IDLE):
            result = await provider.initialize()

        assert result is True
        # Verify --agent flag was passed with the profile name
        send_keys_call = mock_tmux.send_keys.call_args
        command = (
            send_keys_call[0][2]
            if len(send_keys_call[0]) > 2
            else send_keys_call[1].get("keys", "")
        )
        assert "--agent my-native-agent" in command

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_with_broken_profile_raises_provider_error(
        self, mock_tmux, mock_load, mock_wait_shell, _
    ):
        """Test that a broken profile (parse error) raises ProviderError, not silent fallback."""
        mock_wait_shell.return_value = True
        mock_load.side_effect = RuntimeError("YAML parse error in profile")

        provider = ClaudeCodeProvider("test123", "test-session", "window-0", "broken-agent")

        with pytest.raises(ProviderError, match="Failed to load agent profile"):
            await provider.initialize()

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_uses_native_agent_from_profile(self, mock_load):
        """Test profile with native_agent field uses --agent passthrough."""
        mock_profile = MagicMock()
        mock_profile.native_agent = "my-claude-agent"
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("test123", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        assert "--agent my-claude-agent" in command
        assert "--append-system-prompt-file" not in command
        assert "--mcp-config" not in command

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_with_mcp_servers(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load, _
    ):
        """Test initialization with MCP servers in profile."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.get_history.side_effect = [
            "",
            READY_SCREEN,
            READY_SCREEN,
        ]
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {"server1": {"command": "test", "args": ["--flag"]}}
        mock_profile.permissionMode = None
        mock_profile.provider_init_timeout = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("test123", "test-session", "window-0", "test-agent")
        with patch.object(provider, "get_status", return_value=TerminalStatus.IDLE):
            result = await provider.initialize()

        assert result is True

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_sends_claude_command(
        self, mock_tmux, mock_wait_status, mock_wait_shell, _
    ):
        """Test that initialize sends the 'claude' command to tmux."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.get_history.side_effect = [
            "",
            READY_SCREEN,
            READY_SCREEN,
        ]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        with patch.object(provider, "get_status", return_value=TerminalStatus.IDLE):
            await provider.initialize()

        call_args = mock_tmux.send_keys.call_args
        assert call_args[0][0] == "test-session"
        assert call_args[0][1] == "window-0"
        assert "claude --dangerously-skip-permissions" in call_args[0][2]


class TestClaudeCodeProviderStatusDetection:
    """Tests for ClaudeCodeProvider status detection."""

    def test_get_status_idle_old_prompt(self):
        """Test IDLE status detection with old '>' prompt."""
        output = "> "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_idle_new_prompt(self):
        """Test IDLE status detection with new '❯' prompt."""
        output = "❯ "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_idle_with_ansi_codes(self):
        """Test IDLE status detection with ANSI codes around prompt."""
        output = (
            "\x1b[2m\x1b[38;2;136;136;136m────────────\n"
            '\x1b[0m❯ \x1b[7mT\x1b[0;2mry\x1b[0m \x1b[2m"hello"\x1b[0m\n'
            "\x1b[2m\x1b[38;2;136;136;136m────────────\x1b[0m"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_completed(self):
        """Test COMPLETED status detection."""
        output = "⏺ Here is the response\n> "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_completed_with_new_prompt(self):
        """Test COMPLETED status detection with new '❯' prompt."""
        output = "⏺ Here is the response\n❯ "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_processing(self):
        """Test PROCESSING status detection."""
        output = "✶ Processing… (esc to interrupt)"

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_processing_minimal_spinner(self):
        """Test PROCESSING detection with minimal spinner format (no parenthesized text)."""
        output = "✻ Orbiting…"

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_processing_beats_stale_completed(self):
        """Test that PROCESSING is detected even when stale ⏺ and ❯ markers are in scrollback."""
        output = (
            "⏺ Previous response from init\n"
            "❯ user task message\n"
            "⏺ Let me read the file\n"
            "✻ Orbiting…"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_completed_despite_stale_spinner_in_scrollback(self):
        """Stale spinner in scrollback must not block COMPLETED detection (#104)."""
        output = (
            "✻ Orbiting…\n"
            "⏺ Previous response\n"
            "❯ user sent new task\n"
            "⏺ Completed response\n"
            "❯ "
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_idle_despite_stale_spinner_in_scrollback(self):
        """Stale spinner in scrollback must not block IDLE detection (#104)."""
        output = "✶ Processing… (esc to interrupt)\n" "Some previous output\n" "❯ "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_get_status_processing_spinner_before_separator(self):
        """Spinner immediately before ──────── separator → PROCESSING (structural check)."""
        output = (
            "❯ do the task\n"
            "⏺ Let me read the file\n"
            "✢ Thinking…\n"
            "\n"
            "────────────────────────\n"
            "❯ "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_completed_no_spinner_before_separator(self):
        """Response text (no spinner) before separator → COMPLETED, not PROCESSING."""
        output = (
            "❯ do the task\n" "⏺ Here is the completed response\n" "────────────────────────\n" "❯ "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_stale_spinner_far_back_not_processing(self):
        """Stale spinner far back in scrollback + current separator with no spinner → COMPLETED."""
        output = (
            "✢ Thinking…\n"
            "⏺ Old response from first task line 1\n"
            "Old response from first task line 2\n"
            "Old response from first task line 3\n"
            "Old response from first task line 4\n"
            "────────────────────────\n"
            "❯ second task\n"
            "⏺ Completed second response\n"
            "────────────────────────\n"
            "❯ "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_processing_no_separator_yet(self):
        """Early execution with spinner but no separator yet → position fallback PROCESSING."""
        output = "✻ Orbiting…"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_processing_ansi_separator(self):
        """Spinner before separator with ANSI colour codes on separator → PROCESSING."""
        output = (
            "❯ do the task\n"
            "⏺ Reading file…\n"
            "✽ Cooking…\n"
            "\n"
            "\x1b[38;5;244m────────────────────────\x1b[0m\n"
            "❯ "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_processing_middle_dot_spinner(self):
        """New · Swirling… spinner variant → PROCESSING via structural check."""
        output = "❯ do the task\n" "· Swirling…\n" "\n" "────────────────────────\n" "❯ "
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_idle_not_false_processing_from_status_bar(self):
        """Status bar '· latest:…' must not false-positive as PROCESSING."""
        output = (
            "Claude Code v2.1.63\n"
            "────────────────────\n"
            "❯ \n"
            "────────────────────\n"
            "  current: 2.1.63 · latest:…"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_get_status_waiting_user_answer(self):
        """Test WAITING_USER_ANSWER status detection."""
        output = (
            "❯ 1. Option one\n"
            "  2. Option two\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_stale_scrollback_not_waiting_user_answer(self):
        """Stale numbered scrollback without the active footer must not block input."""
        output = "❯ 1. Option one\n" "  2. Option two\n" "⏺ Selection handled earlier\n" "❯ "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status != TerminalStatus.WAITING_USER_ANSWER
        assert status == TerminalStatus.COMPLETED

    def test_get_status_empty_buffer_returns_unknown(self):
        """Empty buffer -> UNKNOWN (native=None always falls through to buffer analysis).

        The backend's get_native_status() returns None (tmux always; herdr
        'unknown'); this always falls through to buffer analysis -- no
        dispatch-timing guess. On tmux, BaseProvider._resolve_buffer() is a
        pass-through, so the empty buffer hits Claude Code's own no-output
        default (UNKNOWN) directly.
        """
        output = ""

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.UNKNOWN

    def test_get_status_error_unrecognized(self):
        """Test UNKNOWN status with unrecognized output."""
        output = "Some random output without patterns"

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.UNKNOWN

    def test_get_status_completed_after_compaction_not_false_processing(self):
        """Compaction spinner before its own separator, then more output; last sep has no spinner → COMPLETED."""
        output = (
            "❯ do the task\n"
            "⏺ Starting work…\n"
            "✢ Compacting conversation…\n"
            "────────────────────────\n"
            "⏺ Here is the completed response\n"
            "────────────────────────\n"
            "❯ "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_processing_after_compaction_when_still_running(self):
        """Spinner before the last separator (agent resumes after compaction) → PROCESSING."""
        output = (
            "❯ do the task\n"
            "✢ Compacting conversation…\n"
            "────────────────────────\n"
            "⏺ Resuming work…\n"
            "✻ Orbiting…\n"
            "────────────────────────\n"
            "❯ "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_completed_after_exit_not_false_processing(self):
        """Spinner → sep (task done) → /exit → second sep; spinner NOT before last sep → not PROCESSING."""
        output = (
            "❯ do the task\n"
            "⏺ Working on it…\n"
            "✻ Orbiting…\n"
            "────────────────────────\n"
            "❯ /exit\n"
            "⏺ Goodbye!\n"
            "────────────────────────\n"
            "❯ "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) != TerminalStatus.PROCESSING

    def test_get_status_new_tui_completed_box(self):
        """Newest TUI: '✻ Sautéed for Ns' summary above an empty boxed ❯ → COMPLETED.

        The box arrives with blank lines between separators and the ❯ (the form
        strip_terminal_escapes produces from in-place CUU/CHA redraws).
        """
        output = (
            "●def greet(name):\n" "✻ Sautéed for 1s\n" + "─" * 30 + "\n\n❯ \n\n" + "─" * 30 + "\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_new_tui_live_spinner_box(self):
        """Newest TUI: a live '…ing…' spinner above the boxed ❯ → PROCESSING.

        The spinner renders ABOVE the box top border, where the structural
        spinner-before-separator walk cannot see it; the box-gated branch must.
        """
        output = (
            "●def greet(name):\n" "✢ Cultivating…\n" + "─" * 30 + "\n\n❯ \n\n" + "─" * 30 + "\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_boxless_completion_summary(self):
        """Newest TUI, box rolled out of the buffer: summary + bare ❯ → COMPLETED.

        A fast turn can push the box separators out of the rolling buffer while
        the '✻ Sautéed for Ns' summary and trailing prompt survive; COMPLETED
        must still be detected without the box gate.
        """
        output = "✻ Sautéed for 1s\n❯ \n← for agents\n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_new_tui_real_raw_capture_completed(self):
        """Regression for the real raw FIFO capture of a finished newest-TUI turn.

        Drives the full pipeline get_status -> strip_terminal_escapes -> box gate
        on the actual captured bytes (escape/redraw sequences intact), unlike the
        cleaned inline literals above. See the new-TUI box-adjacency fix.
        """
        from cli_agent_orchestrator.providers.claude_code import NEW_TUI_BOX_PATTERN
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        fixture = Path(__file__).parent / "fixtures" / "claude_code_new_tui_completed_raw.txt"
        raw = fixture.read_text(encoding="utf-8", errors="replace")

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(raw) == TerminalStatus.COMPLETED
        # Lock the gate behaviour the fix depends on: the box is detectable in the
        # cleaned buffer despite the blank lines the redraw escapes introduce.
        assert NEW_TUI_BOX_PATTERN.search(strip_terminal_escapes(raw))

    def test_get_status_asterisk_spinner_frame_is_processing(self):
        """A live spinner on its ASCII '*' animation frame → PROCESSING, not IDLE.

        The newest TUI cycles its spinner glyph through "· ✢ * ✶ ✻ ✽"; the bare
        '*' frame was previously absent from the spinner classes, so a turn whose
        captured frame landed on '*' read as IDLE.
        """
        box = "─" * 30
        output = "●working\n* Cultivating… (2s · ↓ 5 tokens)\n" + box + "\n\n❯\xa0\n\n" + box + "\n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_asterisk_spinner_not_false_completed(self):
        """An in-flight '*' spinner above the box wins over a completion-shaped
        line embedded in the streamed answer → PROCESSING, never a false COMPLETED.
        """
        box = "─" * 30
        output = (
            "●Here is the expected render:\n✻ Sautéed for 1s\n...done.\n"
            "* Cultivating… (2s · ↓ 5 tokens)\n" + box + "\n\n❯\xa0\n\n" + box + "\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_stale_spinner_above_response_in_box_not_processing(self):
        """A stale spinner left ABOVE a response (empty box, no summary) is not the
        line directly above the box → COMPLETED, not a false PROCESSING.
        """
        box = "─" * 24
        output = "✢ Cultivating…\n⏺ Old response\n" + box + "\n❯ \n" + box + "\n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_mid_buffer_blockquote_box_not_processing(self):
        """A separator-framed markdown blockquote in the response is NOT the input
        box (it does not contain the last ❯), so a spinner-shaped bullet near it
        must not trigger PROCESSING on a finished legacy ⏺ turn.
        """
        box = "─" * 24
        output = (
            "⏺ Done. Here is the markdown:\n· Refactoring…\n" + box + "\n\n> \n\n" + box + "\n❯ \n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_completed_survives_version_footer(self):
        """A finished new-TUI turn whose footer shows the "· latest:…" version
        notice must stay COMPLETED (the gerund-anchored spinner guard ignores the
        status bar), not collapse to a timeout-inducing IDLE.
        """
        box = "─" * 30
        output = (
            "●done\n✻ Sautéed for 1s\n"
            + box
            + "\n\n❯\xa0\n\n"
            + box
            + "\n  current: 2.1.63 · latest:…"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_response_bullet_above_box_not_processing(self):
        """A response bullet ending in '…' directly above the box is NOT a spinner.

        The line-above-box check requires the gerund to be the FIRST word after the
        glyph, so a markdown bullet like "* Remember to deploy…" cannot be mistaken
        for a live "* Cultivating…" spinner and flip a finished turn to PROCESSING.
        """
        box = "─" * 30
        output = (
            "⏺ I updated the config and verified the tests pass.\n"
            "* Remember to restart the service after deploying…\n" + box + "\n❯ \n" + box + "\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_version_notice_above_box_not_processing(self):
        """A "· latest: … update…" version notice directly above the box is not a
        spinner (no first-word gerund) → COMPLETED, not a false PROCESSING.
        """
        box = "─" * 30
        output = (
            "⏺ All done. Anything else?\n"
            "· latest: v2.1.50 available, run /upgrade to update…\n" + box + "\n❯ \n" + box + "\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_multiword_compaction_spinner_above_box(self):
        """The MULTI-WORD live spinner "✢ Compacting conversation…" directly above
        the box → PROCESSING. The gerund need only be the FIRST word; the ellipsis
        may follow later, so a real compaction frame is not misread as COMPLETED.
        """
        box = "─" * 75
        output = (
            "⏺ Starting work on the task…\n│ reading files\n\n"
            "❯ refactor the auth module\n\n✢ Compacting conversation…\n\n\n"
            + box
            + "\n\n❯ \n\n"
            + box
            + "\n\n⏵⏵ bypass permissions on · esc to interrupt · high · /effort\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_column_positioned_completion_summary(self):
        """COMPLETED when the completion summary is laid out with column-move
        escapes instead of literal spaces.

        The newest TUI sometimes redraws the summary as
        "✻\\x1b[3GWorked\\x1b[10Gfor\\x1b[14G3s" (each word positioned with CHA),
        which has NO literal spaces. get_status -> strip_terminal_escapes must
        re-insert spaces so "Worked for 3s" matches the completion pattern; a raw
        capture from a real handoff otherwise stuck at IDLE forever.
        """
        box = "─" * 40
        output = (
            '●def greet(name):\n    return f"Hello, {name}!"\n\n\n'
            "\x1b[38;5;246m✻\x1b[3GWorked\x1b[10Gfor\x1b[14G3s\x1b[39m\n\n\n"
            + box
            + "\n\x1b[3G❯\xa0\n"
            + box
            + "\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_boxless_completion_after_stale_spinner(self):
        """COMPLETED when the finished turn is repainted BOXLESS below a stale
        spinner + separator.

        The newest TUI sometimes leaves the prior frame's spinner ("· …ing…") and
        its box separator in the buffer, then paints "✻ <Verb>ed for Ns" + ❯
        afterwards with no fresh separators. The spinner-before-separator walk must
        NOT report PROCESSING off the stale spinner — the completion summary after
        the last separator is the freshest state. (Real handoff capture otherwise
        stuck at PROCESSING until timeout.)
        """
        box = "─" * 30
        output = (
            "· Whatchamacalliting… (1s · ↓ 13 tokens)\n❯ \n"
            + box
            + "\n✻ Cogitated for 1s\n❯ \n← for agents\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_completed_via_response_when_summary_clipped(self):
        """COMPLETED via the ● response marker when the completion summary is
        clipped to "✻ Crunched for " (no duration) by the redraw.

        The newest TUI sometimes writes the summary's duration with a separate
        cursor-positioned write that the raw stream splits off, leaving
        "✻ Crunched for " (no "Ns") which COMPLETION_SUMMARY_PATTERN can't match.
        A start-of-line ● response above the prompt is the robust completion
        signal (real handoff capture otherwise stuck at IDLE until timeout).
        """
        box = "─" * 30
        output = (
            "● def multiply(a, b):\n    return a * b\n"
            "· Multiplying…\n" + box + "\n❯ \n" + box + "\n"
            "  ⏵⏵ bypass permissions on · esc to interrupt ● high · /effort\n"
            "✻ Crunched for \n❯ \n ← for agents\n You've used 94% of your session limit\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_clipped_completion_after_separator_beats_stale_spinner(self):
        """COMPLETED when a CLIPPED completion ("✻ Crunched for ") is repainted
        boxless after the last separator, above a stale spinner.

        The spinner-before-separator walk would otherwise report PROCESSING off the
        stale "✽ Deciphering…"; the clipped completion after the last separator is
        the boxless-redraw signature and must take precedence. This is the
        intermittent real-handoff failure (the settle frame randomly landed here).
        """
        box = "─" * 40
        output = (
            "● def greet(name):\n"
            "✽ Deciphering… (2s · ↓ 57 tokens)\n\n❯ \n\n" + box + "\n"
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt ● high\n"
            "✻ Crunched for \n❯ \n ← for agents\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_get_status_own_line_effort_footer_only_is_idle(self):
        """GH #459: on Claude Code v2.1.212 the effort footer can render on its
        OWN line at column 0 ("● high · /effort"), not just mid-line after
        "esc to interrupt". A fresh terminal whose only "●" content is this
        footer must read IDLE, not COMPLETED — there is no response yet.
        """
        output = "● high · /effort\n❯ \n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_get_status_post_paste_stale_own_line_effort_footer_not_completed(self):
        """GH #459 exact premature-exit trigger: a task was just pasted (echoed
        by the ❯ line), the worker has not produced a spinner or response yet,
        and the only "●" content is a stale own-line effort footer. This must
        NOT read COMPLETED — a false COMPLETED here is what drove `handoff` to
        paste `/exit` into a still-running worker.
        """
        box = "─" * 24
        output = (
            "❯ Delegate to developer: create fizzbuzz.py\n"
            "● high · /effort\n" + box + "\n❯ \n" + box + "\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) != TerminalStatus.COMPLETED

    def test_get_status_live_spinner_above_own_line_effort_footer_is_processing(self):
        """GH #459 box-walk: a live spinner renders above the input box with an
        own-line effort footer sitting BETWEEN the spinner and the box's top
        border. The box-walk must skip the footer line (like it already skips
        blank lines and "⎿" hints) to still see the spinner → PROCESSING.
        """
        box = "─" * 30
        output = "✢ Cultivating…\n● high · /effort\n" + box + "\n\n❯ \n\n" + box + "\n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_get_status_own_line_effort_footer_medium_level_is_idle(self):
        """The effort footer's level varies by setting ("medium", "low", etc.),
        not just "high" — the exclusion must not be hardcoded to one level."""
        output = "● medium · /effort\n❯ \n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.IDLE


class TestClaudeCodeDialogDetection:
    """Tests for dialog detection anchoring and plan-approval (issue #405)."""

    def test_plan_dialog_many_options_detected_as_waiting(self):
        """Plan dialog with ~9 options (scrolled beyond old 10-line window) → WAITING."""
        output = (
            "⏺ I've analyzed the codebase and prepared a plan.\n"
            "Would you like to proceed?\n"
            "❯ 1. Yes, and bypass permissions\n"
            "  2. Yes, manually approve edits\n"
            "  3. No, refine with Ultraplan\n"
            "  4. Tell Claude what to change\n"
            "  5. Save plan and exit\n"
            "  6. Show plan details\n"
            "  7. Edit plan in editor\n"
            "  8. Run with different model\n"
            "  9. Run with constraints\n"
            "     shift+tab to approve with this feedback\n"
            "ctrl+g to edit in  Nvim  · ~/.claude/plans/my-plan.md"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_plan_dialog_dismissed_with_response_marker_not_waiting(self):
        """Dismissed plan dialog + response marker (⏺) after options → COMPLETED."""
        output = (
            "Would you like to proceed?\n"
            "❯ 1. Yes, and bypass permissions\n"
            "  2. Yes, manually approve edits\n"
            "⏺ Done implementing the feature.\n"
            "❯ "
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status != TerminalStatus.WAITING_USER_ANSWER
        assert status == TerminalStatus.COMPLETED

    def test_plan_dialog_dismissed_with_new_tui_marker_not_waiting(self):
        """Dismissed plan dialog + newest-TUI response marker (●) → not WAITING.

        The newest TUI renders responses with ● (U+25CF) instead of ⏺; the
        dismissal guard must accept it as dismissal evidence or the terminal
        stays falsely WAITING and inbox delivery stalls.
        """
        output = (
            "Would you like to proceed?\n"
            "❯ 1. Yes, and bypass permissions\n"
            "  2. Yes, manually approve edits\n"
            "● Done implementing the feature.\n"
            "❯ "
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status != TerminalStatus.WAITING_USER_ANSWER

    def test_plan_dialog_effort_footer_is_not_dismissal_evidence(self):
        """A '● high · /effort' footer below a LIVE plan dialog must not count
        as a response marker — the dialog is still open → WAITING."""
        output = (
            "Would you like to proceed?\n"
            "❯ 1. Yes, and bypass permissions\n"
            "  2. Yes, manually approve edits\n"
            "  3. No, tell Claude what to change\n"
            "● high · /effort"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_plan_dialog_dismissed_with_separator_not_waiting(self):
        """Dismissed plan dialog + separator after options → COMPLETED."""
        output = (
            "Would you like to proceed?\n"
            "❯ 1. Yes, and bypass permissions\n"
            "  2. Yes, manually approve edits\n"
            "⏺ Proceeding with option 1\n"
            "⏺ Done implementing the changes.\n"
            "────────────────────────\n"
            "❯ Ask a question or describe a task"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status != TerminalStatus.WAITING_USER_ANSWER
        assert status == TerminalStatus.COMPLETED

    def test_nav_footer_in_scrollback_with_idle_at_bottom_not_waiting(self):
        """'↑/↓ to navigate' in scrollback but NOT in bottom 6 lines → not WAITING."""
        scrollback_lines = ["line %d of output" % i for i in range(25)]
        scrollback_lines[5] = "Enter to select · ↑/↓ to navigate · Esc to cancel"
        scrollback_lines.append("⏺ Here is the result")
        scrollback_lines.append("────────────────────────")
        scrollback_lines.append("❯ ")
        output = "\n".join(scrollback_lines)

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status != TerminalStatus.WAITING_USER_ANSWER
        assert status == TerminalStatus.COMPLETED

    def test_ask_user_question_with_notes_hint_and_error_banner(self):
        """AskUserQuestion footer pushed down by notes-hint + error → still WAITING."""
        output = (
            "❯ 1. Option one\n"
            "  2. Option two\n"
            "  3. Option three\n"
            "n to add notes\n"
            "⚠ Please select a valid option\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_plan_approval_active_with_option_markers_is_waiting(self):
        """Active plan-approval dialog (option markers present) → WAITING."""
        output = (
            "Claude has a plan. Would you like to proceed?\n"
            "❯ 1. Yes, and bypass permissions\n"
            "  2. Yes, manually approve edits\n"
            "  3. No, refine\n"
            "  4. Tell Claude what to change\n"
            "     shift+tab to approve with feedback"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_plan_text_far_in_scrollback_no_option_markers_in_bottom(self):
        """Plan text far in scrollback, no option markers in bottom → not WAITING."""
        lines = ["line %d" % i for i in range(20)]
        lines[2] = "Would you like to proceed?"
        lines[3] = "❯ 1. Yes"
        lines[4] = "  2. No"
        lines.extend(
            [
                "⏺ Completed the work",
                "────────────────────────",
                "❯ ",
            ]
        )
        output = "\n".join(lines)

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status != TerminalStatus.WAITING_USER_ANSWER
        assert status == TerminalStatus.COMPLETED

    def test_dismissed_plan_response_marker_no_separator(self):
        """Response marker after options WITHOUT separator still dismisses the plan."""
        output = (
            "Would you like to proceed?\n" "  1. Yes\n" "  2. No\n" "⏺ Here is the response\n" "> "
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        assert status == TerminalStatus.COMPLETED

    @pytest.mark.xfail(
        reason="Known limitation: agent prose containing '↑/↓ to navigate' "
        "in the 6-line footer window causes false WAITING. Full fix needs "
        "structural composer detection.",
        strict=True,
    )
    def test_agent_prose_with_nav_text_in_footer_false_waiting(self):
        """KNOWN LIMITATION: agent prose echoing '↑/↓ to navigate' in the
        bottom 6 lines of an idle prompt false-positives as WAITING."""
        output = (
            "⏺ The dialog shows:\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel\n"
            "────────────────────────\n"
            "❯ "
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)
        # This SHOULD be COMPLETED but will be WAITING due to the known limitation
        assert status == TerminalStatus.COMPLETED


class TestClaudeCodeProviderNativeStatus:
    """Tests for get_status() native-first path (herdr backend)."""

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_processing_skips_buffer(self, mock_backend):
        """When native returns PROCESSING, get_history is not called."""
        mock_backend.get_native_status.return_value = TerminalStatus.PROCESSING

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.get_status("")

        assert result == TerminalStatus.PROCESSING
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_processing_resets_flush_wait_timers(self, mock_backend):
        """native=PROCESSING must reset flush-wait timestamps stamped during a pre-work idle gap.

        Scenario: send_input() fires, herdr briefly shows idle before transitioning
        to processing. _idle_first_detected gets stamped at T0. Then native=processing
        arrives. If we don't reset, the timer keeps accumulating. When herdr finishes
        and shows idle again 112s later, waited >= 10s already -> COMPLETED fires before
        the buffer is flushed.
        """
        mock_backend.get_native_status.return_value = TerminalStatus.PROCESSING

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._task_dispatched = True
        # Simulate timestamps stamped during the pre-work idle gap
        provider._done_first_detected = time.time() - 5.0
        provider._idle_first_detected = time.time() - 5.0

        provider.get_status("")

        assert provider._done_first_detected == 0.0
        assert provider._idle_first_detected == 0.0

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_waiting_user_answer_skips_buffer(self, mock_backend):
        """When native returns WAITING_USER_ANSWER, get_history is not called."""
        mock_backend.get_native_status.return_value = TerminalStatus.WAITING_USER_ANSWER

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.get_status("")

        assert result == TerminalStatus.WAITING_USER_ANSWER
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_completed_no_task_dispatched_returns_completed(self, mock_backend):
        """Native COMPLETED with no task dispatched returns COMPLETED directly (no buffer read)."""
        mock_backend.get_native_status.return_value = TerminalStatus.COMPLETED

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        # _task_dispatched is False by default
        result = provider.get_status("")

        assert result == TerminalStatus.COMPLETED
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_done_task_dispatched_within_10s_returns_processing(self, mock_backend):
        """Native 'done' + task dispatched: <10s since first detection -> PROCESSING."""
        mock_backend.get_native_status.return_value = TerminalStatus.COMPLETED

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._task_dispatched = True
        provider._last_dispatch_time = time.time()
        # _done_first_detected=0.0: first detection happens now, elapsed < 10s

        result = provider.get_status("")

        assert result == TerminalStatus.PROCESSING
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_done_task_dispatched_after_10s_returns_completed(self, mock_backend):
        """Native 'done' + task dispatched: >=10s since first detection -> COMPLETED."""
        mock_backend.get_native_status.return_value = TerminalStatus.COMPLETED

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._task_dispatched = True
        provider._last_dispatch_time = time.time()
        provider._done_first_detected = time.time() - 11.0

        result = provider.get_status("")

        assert result == TerminalStatus.COMPLETED
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_error_skips_buffer(self, mock_backend):
        """When native returns ERROR (herdr 'unknown'), get_history is not called."""
        mock_backend.get_native_status.return_value = TerminalStatus.ERROR

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.get_status("")

        assert result == TerminalStatus.ERROR
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_idle_no_task_dispatched_returns_idle(self, mock_backend):
        """Native 'idle' with _task_dispatched=False returns IDLE."""
        mock_backend.get_native_status.return_value = TerminalStatus.IDLE

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.get_status("")

        assert result == TerminalStatus.IDLE
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_idle_task_dispatched_within_10s_returns_processing(self, mock_backend):
        """Native idle + task dispatched: <10s since first detection -> PROCESSING."""
        mock_backend.get_native_status.return_value = TerminalStatus.IDLE

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._task_dispatched = True
        provider._last_dispatch_time = time.time()
        # _idle_first_detected=0.0: first detection happens now, elapsed < 10s

        result = provider.get_status("")

        assert result == TerminalStatus.PROCESSING
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_idle_task_dispatched_after_10s_returns_completed(self, mock_backend):
        """Native idle + task dispatched: >=10s since first detection -> COMPLETED."""
        mock_backend.get_native_status.return_value = TerminalStatus.IDLE

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._task_dispatched = True
        provider._last_dispatch_time = time.time()
        provider._idle_first_detected = time.time() - 11.0

        result = provider.get_status("")

        assert result == TerminalStatus.COMPLETED
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_idle_task_dispatched_5min_timeout_returns_completed(self, mock_backend):
        """Native idle + task dispatched: >5 min since dispatch -> COMPLETED (give up)."""
        mock_backend.get_native_status.return_value = TerminalStatus.IDLE

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._task_dispatched = True
        provider._last_dispatch_time = time.time() - 301.0
        provider._idle_first_detected = time.time() - 301.0

        result = provider.get_status("")

        assert result == TerminalStatus.COMPLETED
        mock_backend.get_history.assert_not_called()

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_mark_input_received_resets_detection_flags(self, mock_backend):
        """mark_input_received() sets _task_dispatched=True and resets detection flags."""
        mock_backend.get_history.return_value = "❯ "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._done_first_detected = 999.0
        provider._idle_first_detected = 999.0

        provider.mark_input_received()

        assert provider._task_dispatched is True
        assert provider._done_first_detected == 0.0
        assert provider._idle_first_detected == 0.0

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_native_none_falls_through_to_buffer(self, mock_backend):
        """When native returns None (tmux backend), buffer analysis runs."""
        mock_backend.get_native_status.return_value = None

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.get_status("❯ ")

        assert result == TerminalStatus.IDLE
        # Buffer path reads the passed-in arg, not get_history (no polling).
        mock_backend.get_history.assert_not_called()


class TestClaudeCodeProviderMessageExtraction:
    """Tests for ClaudeCodeProvider message extraction."""

    def test_extract_message_success(self):
        """Test successful message extraction."""
        output = """Some initial content
⏺ Here is the response message
that spans multiple lines
> """
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "Here is the response message" in result
        assert "that spans multiple lines" in result

    def test_extract_message_no_response(self):
        """Test extraction with no response pattern."""
        output = """Some content without response
> """
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")

        with pytest.raises(ValueError, match="No Claude Code response found"):
            provider.extract_last_message_from_script(output)

    def test_extract_message_empty_response(self):
        """Test extraction with empty response."""
        output = """⏺
> """
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")

        with pytest.raises(ValueError, match="Empty Claude Code response"):
            provider.extract_last_message_from_script(output)

    def test_extract_message_multiple_responses(self):
        """Test extraction with multiple responses (uses last)."""
        output = """⏺ First response
>
⏺ Second response
> """
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "Second response" in result

    def test_extract_message_preserves_mid_line_angle_bracket(self):
        """Test that > in mid-line content (Java generics, git diffs, HTML) is not a stop."""
        output = """⏺ Here is the code:
List<String> items = new ArrayList<>();
Map<String, List<Integer>> nested = getMap();
> """
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "List<String>" in result
        assert "Map<String, List<Integer>>" in result

    def test_extract_message_with_separator(self):
        """Test extraction stops at Claude's full-width UI separator (20+ dashes, no box chars)."""
        # Claude's turn separator spans the full terminal width — always 20+ dashes
        output = "⏺ Response content\n" + "─" * 80 + "\nMore content\n> "
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "Response content" in result
        assert "More content" not in result

    def test_extract_message_new_tui_circle_glyph(self):
        """Newest TUI uses '●' (U+25CF) as the response marker instead of '⏺'.

        Extraction must recognize '●', trim the '✻ Worked for Ns' completion stat,
        and NOT mistake the footer's mid-line effort indicator '● high' for a
        response marker.
        """
        output = (
            "❯ Create a greet function\n\n"
            "● def greet(name):\n"
            '    return f"Hello, {name}!"\n\n'
            "✻ Worked for 3s\n\n"
            "────────────────────────────────\n"
            "❯ \n"
            "────────────────────────────────\n"
            "  ⏵⏵ bypass permissions on · esc to interrupt ● high · /effort\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "def greet(name):" in result
        assert 'return f"Hello, {name}!"' in result
        # completion stat + footer chrome must not leak
        assert "Worked for 3s" not in result
        assert "esc to interrupt" not in result
        assert "high" not in result

    def test_extract_message_circle_mid_line_not_a_marker(self):
        """A '●' that is NOT at the start of a line (e.g. inside footer chrome with
        no real response) yields no response, not a spurious extraction."""
        output = "  ⏵⏵ bypass permissions on · esc to interrupt ● high · /effort\n❯ \n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        with pytest.raises(ValueError, match="No Claude Code response found"):
            provider.extract_last_message_from_script(output)

    def test_extract_message_own_line_effort_footer_not_a_marker(self):
        """GH #459: on v2.1.212 the effort footer can render on its OWN line at
        column 0 ("● high · /effort"), where the start-of-line anchor alone no
        longer excludes it. A buffer whose only "●"-prefixed line is this
        footer must still yield no response, not the footer text itself
        mistaken for a message."""
        output = "● high · /effort\n❯ \n"
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        with pytest.raises(ValueError, match="No Claude Code response found"):
            provider.extract_last_message_from_script(output)

    def test_extract_message_styled_own_line_effort_footer_not_a_marker(self):
        """GH #459 follow-up: real ``tmux capture-pane -e`` output re-renders
        the pane's SGR color state, so the own-line effort footer arrives
        wrapped in ANSI codes with a trailing reset directly after "/effort"
        (e.g. "\\x1b[38;5;246m● high · /effort\\x1b[39m"). That reset must not
        defeat the exclusion lookahead in EXTRACTION_RESPONSE_PATTERN — a real
        answer followed by this styled footer must still extract the answer,
        not the footer's own text."""
        output = (
            "● def greet(name):\n"
            '    return f"Hello, {name}!"\n\n'
            "\x1b[38;5;246m●  high  ·  /effort\x1b[39m\n"
            "❯ \n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "def greet(name):" in result
        assert 'return f"Hello, {name}!"' in result
        assert "effort" not in result
        assert "high" not in result

    def test_extract_message_own_line_effort_footer_not_leaked_into_response(self):
        """GH #459 follow-up: the own-line effort footer can render directly
        below a real response, before the idle prompt or any other stop
        condition. The line-collection loop must treat it as a stop boundary
        like the separator and completion-summary lines — not append its text
        onto the extracted answer as trailing garbage."""
        output = (
            "● def greet(name):\n" '    return f"Hello, {name}!"\n\n' "● high · /effort\n" "❯ \n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "def greet(name):" in result
        assert 'return f"Hello, {name}!"' in result
        assert "effort" not in result
        assert "high" not in result

    def test_extract_message_with_table_not_truncated(self):
        """Extraction must NOT stop at table borders containing ─ runs inside │ box chars."""
        output = (
            "⏺ Here is a table:\n"
            "┌──────────────┬──────────────┐\n"
            "│ Col A        │ Col B        │\n"
            "├──────────────┼──────────────┤\n"
            "│ value 1      │ value 2      │\n"
            "└──────────────┴──────────────┘\n"
            "End of response\n"
            "> "
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)

        assert "Here is a table" in result
        assert "Col A" in result
        assert "value 1" in result
        assert "End of response" in result

    def test_extract_message_bullet_marker(self):
        """● (U+25CF) is accepted as a response marker — newer Claude versions use this."""
        output = "● Here is the bullet response\nthat spans lines\n> "
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)
        assert "Here is the bullet response" in result
        assert "that spans lines" in result

    def test_extract_message_last_of_mixed_markers(self):
        """When both ⏺ and ● appear, the last one wins."""
        output = "⏺ Old response\n> \n● New response\n> "
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = provider.extract_last_message_from_script(output)
        assert "New response" in result
        assert "Old response" not in result


@pytest.fixture
def socket_home(monkeypatch):
    """Keep even the runtime fallback short enough for a macOS socket.

    :param monkeypatch: Redirect the home, runtime and fallback socket roots.
    :yields: The isolated CAO home.
    """
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setattr(claude_code, "CAO_HOME_DIR", Path(home))
        monkeypatch.setenv("XDG_RUNTIME_DIR", home)
        monkeypatch.setattr(claude_code, "_SOCKET_FALLBACK_ROOT", Path(home) / "fallback")
        yield Path(home)


@pytest.mark.parametrize("workplace", [None, "demo"])
def test_socket_settings_and_cleanup(socket_home, workplace):
    """Combine the inbox with the optional Stop hook and remove both stale and live paths."""
    provider = ClaudeCodeProvider("worker", "s", "w", stop_hook_workplace=workplace)
    path = socket_home / "tmp" / "worker.sock"
    path.parent.mkdir(mode=0o755)
    path.touch()
    with patch.object(claude_code, "stop_hook_settings", return_value='{"hooks":{"Stop":[]}}'):
        args = shlex.split(provider._build_claude_command(None))
    assert args[args.index("--messaging-socket-path") + 1] == str(path)
    assert not path.exists() and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert args.count("--settings") == 1
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings.pop("crossSessionInbound") == "accept"
    assert settings == ({"hooks": {"Stop": []}} if workplace else {})
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        assert not provider.can_send_orchestrated_via_socket()
        provider._initialized = True
        assert provider.can_send_orchestrated_via_socket()
        provider.cleanup()
        assert not provider.has_messaging_socket and not path.exists()


def test_socket_path_byte_limit(socket_home, monkeypatch):
    """A multibyte home can exceed sun_path with fewer than 96 characters."""
    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", socket_home / ("é" * 48))
    args = shlex.split(ClaudeCodeProvider("worker", "s", "w")._build_claude_command(None))
    path = Path(args[args.index("--messaging-socket-path") + 1])
    assert path == socket_home / f"cao-sock-{os.getuid()}" / "worker.sock"
    assert len(os.fsencode(path)) <= 96 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("reason", ["missing", "shared", "symlink", "unusable"])
def test_socket_untrusted_runtime_falls_back_to_tmp(socket_home, monkeypatch, reason):
    """Skip stale or untrusted runtime directories without creating or changing them.

    :param socket_home: Private scratch directory.
    :param monkeypatch: Isolate runtime path selection.
    :param reason: Reason the runtime path is unsuitable.
    """
    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", socket_home / ("x" * 96))
    runtime = socket_home / "runtime"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    child = f"cao-sock-{os.getuid()}"
    if reason == "shared":
        runtime.mkdir()
        runtime.chmod(0o755)
    elif reason == "symlink":
        runtime.symlink_to(socket_home)
    elif reason == "unusable":
        runtime.mkdir(mode=0o700)
        (runtime / child).touch()
    assert claude_code._prepare_socket("worker") == socket_home / "fallback" / child / "worker.sock"
    assert not (runtime / child).is_dir()
    if reason == "missing":
        assert not runtime.exists()


def test_socket_without_uid_uses_only_the_private_home(socket_home):
    """Exclude shared roots when ownership cannot be verified.

    :param socket_home: Isolated home with an otherwise suitable runtime directory.
    """
    assert claude_code._socket_directories(None) == [socket_home / "tmp"]


def test_socket_skips_linked_fallback_on_launch_and_restore(socket_home, monkeypatch):
    """A linked fallback cannot redirect cleanup or delivery to another socket.

    :param socket_home: Private home containing a live socket outside the fallback.
    :param monkeypatch: Force the fallback by removing the runtime and using a long home.
    """
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", socket_home / ("x" * 96))
    fallback = socket_home / "fallback" / f"cao-sock-{os.getuid()}"
    fallback.parent.mkdir()
    fallback.symlink_to(socket_home)
    path = socket_home / "worker.sock"
    provider = ClaudeCodeProvider("worker", "s", "w")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        assert claude_code._prepare_socket("worker") is None
        provider.restore_messaging_socket()
        assert path.is_socket() and not provider.has_messaging_socket


@pytest.mark.parametrize("reason", ["symlink", "container"])
def test_socket_disabled(socket_home, reason):
    """Keep unsafe and container launches on the PTY across repeated builds.

    :param socket_home: Private scratch directory.
    :param reason: Why the provider cannot use a local socket.
    """
    provider = ClaudeCodeProvider("worker", "s", "w")
    profile = AgentProfile(name="dev", description="d", system_prompt="")
    if reason == "symlink":
        (socket_home / "tmp").symlink_to(socket_home)
    else:
        profile.container = ContainerConfig()
    for _ in range(2):
        assert "--messaging-socket-path" not in provider._build_claude_command(profile)
        assert not provider.has_messaging_socket


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wrapper", "enabled"),
    [
        ("alias claude='echo 2.1.224'", True),
        ("claude() { echo '2.1.224 (Claude Code)'; }", True),
        ("claude() { echo '2.1.223 (Claude Code)'; }", False),
        ("claude() { :; }", False),
        ("claude() { echo banner; }", False),
        (None, False),
        (TmuxLookupError("listing failed"), False),
        (TerminalBackendError("pane read failed"), False),
    ],
    ids=["alias", "function", "old", "empty", "banner", "timeout", "tmux", "herdr"],
)
async def test_initialize_socket_uses_pane_cli(socket_home, monkeypatch, wrapper, enabled):
    """Only the pane's CLI can authorize both inbox flags on the actual launch.

    :param socket_home: Isolated PATH and CAO home.
    :param monkeypatch: Control the server CLI and the optional probe timeout.
    :param wrapper: Pane alias or function, a read error, or None for a silent pane.
    :param enabled: Whether the pane confirms socket support.
    """
    monkeypatch.setenv("PATH", str(socket_home))
    (socket_home / "sh").symlink_to("/bin/sh")
    if not enabled:
        binary = socket_home / "claude"
        binary.write_text("#!/bin/sh\necho '2.1.358 (Claude Code)'\n")
        binary.chmod(0o755)
    backend = MagicMock()

    def read_probe(*args, **kwargs):
        """Run the probe in the pane shell.

        :param args: Session and window.
        :param kwargs: History options.
        :returns: The output visible in the pane.
        """
        probe = backend.send_keys.call_args.args[2]
        return subprocess.check_output(
            ["/bin/sh", "-c", f"{wrapper}\n{probe}"], text=True, timeout=5
        )

    if wrapper is None:
        monkeypatch.setattr(claude_code, "_SOCKET_TIMEOUT", 0.05)
        backend.get_history.side_effect = ["", AssertionError("socket probe exceeded its budget")]
    elif isinstance(wrapper, Exception):
        backend.get_history.side_effect = wrapper
    else:
        backend.get_history.side_effect = read_probe
    provider = ClaudeCodeProvider("worker", "s", "w")
    with (
        patch.object(claude_code, "get_backend", return_value=backend),
        patch.object(claude_code, "wait_for_shell", return_value=True),
        patch.object(claude_code, "wait_until_status", return_value=True),
        patch.object(provider, "_handle_startup_prompts"),
        patch.object(provider, "wait_until_input_ready"),
        patch.object(provider, "_ensure_skip_bypass_prompt_setting"),
    ):
        assert await provider.initialize()
    probe, launch = [call.args[2] for call in backend.send_keys.call_args_list]
    assert "claude --version" in probe and '"$(:)"' in probe
    args = shlex.split(launch.split("; ", 1)[1])
    assert args[0] == "claude"
    assert provider.has_messaging_socket is enabled
    assert ("--messaging-socket-path" in args) is enabled
    if enabled:
        assert json.loads(args[args.index("--settings") + 1]) == {"crossSessionInbound": "accept"}
    else:
        assert "crossSessionInbound" not in launch


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("history", "level", "message"),
    [
        (
            "CAO_CONTEXT_00000000 2.1.223",
            logging.INFO,
            "Claude Code 2.1.223 for worker is too old for the inbox socket, using paste",
        ),
        (
            "CAO_CONTEXT_00000000 banner",
            logging.WARNING,
            "Unreadable Claude Code version for worker, using paste",
        ),
        (None, logging.WARNING, "Claude Code version probe timed out for worker, using paste"),
        (
            TmuxLookupError("listing failed"),
            logging.WARNING,
            "Could not read the Claude Code version for worker, using paste: TmuxLookupError",
        ),
    ],
    ids=["old", "unreadable", "timeout", "read-error"],
)
async def test_socket_probe_logs_paste_fallback(socket_home, caplog, history, level, message):
    """Report exactly one reason when the version probe falls back to paste.

    :param socket_home: Private directory for the provisional socket.
    :param caplog: Capture the provider's fallback log.
    :param history: Pane output, a read error, or None for an expired probe.
    :param level: Expected log severity.
    :param message: Expected reason and terminal identifier.
    """
    provider = ClaudeCodeProvider("worker", "s", "w")
    command = provider._build_claude_command(None)
    with (
        patch.object(claude_code, "uuid4", return_value=UUID(int=0)),
        patch.object(claude_code, "get_backend") as backend,
        caplog.at_level(logging.INFO, logger=claude_code.__name__),
    ):
        backend.return_value.get_history.side_effect = [history]
        await provider._check_context_launch(command, timeout=0 if history is None else 1)
    assert not provider.has_messaging_socket
    assert caplog.record_tuples == [(claude_code.__name__, level, message)]


@pytest.mark.asyncio
async def test_socket_probe_ignores_a_version_that_arrives_too_late(
    socket_home, monkeypatch, caplog
):
    """A slow history read cannot enable the socket after the probe deadline.

    :param socket_home: Private socket directory.
    :param monkeypatch: Shorten the optional probe budget and fix its nonce.
    :param caplog: Capture the timeout while the pane read is still in progress.
    """
    monkeypatch.setattr(claude_code, "_SOCKET_TIMEOUT", 0.05)
    monkeypatch.setattr(claude_code, "uuid4", lambda: UUID(int=0))
    provider = ClaudeCodeProvider("worker", "s", "w")
    command = provider._build_claude_command(None)
    with (
        patch.object(claude_code, "get_backend") as backend,
        caplog.at_level(logging.INFO, logger=claude_code.__name__),
    ):
        backend.return_value.get_history.side_effect = (
            lambda *args, **kwargs: time.sleep(0.1) or "CAO_CONTEXT_00000000 2.1.358"
        )
        launch = await provider._check_context_launch(command, timeout=1)
    assert "--messaging-socket-path" not in launch
    assert not provider.has_messaging_socket
    assert caplog.record_tuples == [
        (
            claude_code.__name__,
            logging.WARNING,
            "Claude Code version probe timed out for worker, using paste",
        )
    ]


@pytest.mark.asyncio
async def test_socket_cleanup_during_probe_keeps_paste_fallback(socket_home, caplog):
    """Forget an unusable socket even if cleanup overlaps an optional probe.

    :param socket_home: Isolated home for the provisional socket.
    :param caplog: Capture the failure to remove a directory at the socket path.
    """
    provider = ClaudeCodeProvider("worker", "s", "w")
    command = provider._build_claude_command(None)
    path = socket_home / "tmp" / "worker.sock"
    path.mkdir()

    def close_during_read(*args, **kwargs):
        """Simulate the terminal closing before the version arrives.

        :param args: Session and window.
        :param kwargs: Pane read options.
        :raises TerminalBackendError: The pane closed during the read.
        """
        provider.cleanup()
        raise TerminalBackendError("pane closed")

    with patch.object(claude_code, "get_backend") as backend:
        backend.return_value.get_history.side_effect = close_during_read
        launch = await provider._check_context_launch(command, timeout=1)
    assert "Could not remove Claude Code socket" in caplog.text
    assert path.is_dir() and not provider.has_messaging_socket
    assert "--messaging-socket-path" not in launch and "crossSessionInbound" not in launch


@pytest.mark.asyncio
async def test_required_context_probe_cannot_time_out_to_paste(socket_home):
    """An expired version check cannot silently bypass a requested cache lifetime.

    :param socket_home: Private directory for the optional socket.
    """
    profile = AgentProfile(name="dev", description="d", claudeConfig={"prompt_cache_ttl": "5m"})
    provider = ClaudeCodeProvider("worker", "s", "w")
    command = provider._build_claude_command(profile)
    with (
        patch.object(claude_code, "get_backend"),
        pytest.raises(ProviderError, match="prompt_cache_ttl"),
    ):
        await provider._check_context_launch(command, timeout=0, profile=profile)


@pytest.mark.parametrize("runtime", [False, True])
def test_manager_restores_inbox_socket_after_restart(socket_home, runtime):
    """A reconstructed provider can use and clean up its still-bound private socket.

    :param socket_home: Isolated CAO and runtime roots.
    :param runtime: Use the runtime fallback with no CAO temp directory.
    """
    directory = socket_home / (f"cao-sock-{os.getuid()}" if runtime else "tmp")
    directory.mkdir(mode=0o700)
    path = directory / "abc12345.sock"
    metadata = dict(provider="claude_code", tmux_session="s", tmux_window="w", agent_profile="dev")
    manager = ProviderManager()
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        with patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata", return_value=metadata
        ):
            provider = manager.get_provider("abc12345")
        assert provider._messaging_socket_path == path
        assert provider.can_send_orchestrated_via_socket()
        assert (socket_home / "tmp").exists() is not runtime
        assert manager.cleanup_provider("abc12345")
        assert not path.exists()


@pytest.mark.parametrize("reason", ["file", "symlink", "linked_dir", "shared", "writable"])
def test_socket_restore_rejects_unsafe_paths(socket_home, reason):
    """Restoring a provider must neither trust nor repair an unsafe path.

    :param socket_home: Isolated CAO home.
    :param reason: Invalid file type or directory permissions.
    """
    directory = socket_home / "tmp"
    if reason == "linked_dir":
        directory.symlink_to(socket_home)
    else:
        directory.mkdir(mode=0o700)
    path = directory / "abc12345.sock"
    with socket.socket(socket.AF_UNIX) as server:
        if reason == "file":
            path.touch()
        elif reason == "symlink":
            server.bind(str(socket_home / "other.sock"))
            path.symlink_to(socket_home / "other.sock")
        else:
            server.bind(str(path))
            if reason != "linked_dir":
                directory.chmod(0o755 if reason == "shared" else 0o770)
        mode = directory.lstat().st_mode
        provider = ClaudeCodeProvider("abc12345", "s", "w")
        provider.restore_messaging_socket()
        assert not provider.has_messaging_socket
        assert path.exists() and directory.lstat().st_mode == mode
        assert not (socket_home / f"cao-sock-{os.getuid()}").exists()


@pytest.mark.parametrize("failure", [None, "connect", "sendall", "shutdown", "recv"])
def test_socket_write_boundary(socket_home, failure):
    """Only connect failures can retry after the file check, even on timeout."""
    provider = ClaudeCodeProvider("worker", "s", "w")
    provider._build_claude_command(None)
    provider._initialized = True
    with pytest.raises(claude_code.SocketPreWriteError):
        provider.send_orchestrated_via_socket("missing")
    path = provider._messaging_socket_path
    path.touch()
    with pytest.raises(claude_code.SocketPreWriteError):
        provider.send_orchestrated_via_socket("regular file")
    path.unlink()
    with socket.socket(socket.AF_UNIX) as server, patch("socket.socket") as factory:
        server.bind(str(path))
        sock = factory.return_value.__enter__.return_value
        sock.recv.return_value = b""
        if failure:
            getattr(sock, failure).side_effect = TimeoutError()
            error = claude_code.SocketPreWriteError if failure == "connect" else TimeoutError
            with pytest.raises(error):
                provider.send_orchestrated_via_socket("task")
            return
        provider.send_orchestrated_via_socket("λ\nnext", sock.sample)
        data = sock.sendall.call_args.args[0]
        assert sock.method_calls[1:4] == [
            call.connect(str(path)),
            call.sample(),
            call.sendall(data),
        ]
        assert data.endswith(b"\n") and data.count(b"\n") == 1
        frame = json.loads(data)
        assert UUID(frame.pop("msg_id")).version == 4
        assert frame == {
            "msgV": 1,
            "type": "user",
            "message": {"role": "user", "content": "λ\nnext"},
            "priority": "next",
        }


@pytest.mark.parametrize("failure", ["encoding", "hook", "connect"])
def test_socket_programming_errors_do_not_trigger_paste(failure):
    """Only a connection I/O failure can authorize a fallback.

    :param failure: An encoding error, a hook failure, or an invalid connection argument.
    """
    provider = ClaudeCodeProvider("worker", "s", "w")
    with (
        patch.object(provider, "can_send_orchestrated_via_socket", return_value=True),
        patch("socket.socket") as factory,
    ):
        sock = factory.return_value.__enter__.return_value
        hook = MagicMock()
        if failure == "hook":
            hook.side_effect = OSError("sampling failed")
        elif failure == "connect":
            sock.connect.side_effect = ValueError("invalid address")
        expected = {"encoding": InputNotSentError, "hook": OSError, "connect": ValueError}
        with pytest.raises(expected[failure]) as caught:
            provider.send_orchestrated_via_socket(
                "\ud800" if failure == "encoding" else "task", hook
            )
        assert type(caught.value) is expected[failure]
        if failure == "encoding":
            hook.assert_not_called()
        sock.sendall.assert_not_called()


class TestClaudeCodeProviderMisc:
    """Tests for miscellaneous ClaudeCodeProvider methods."""

    def test_exit_cli(self):
        """Test exit command."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.exit_cli() == "/exit"

    def test_cleanup(self):
        """Test cleanup resets initialized state."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider._initialized = True

        provider.cleanup()

        assert provider._initialized is False

    def test_build_claude_command_no_profile(self):
        """Test building Claude command without profile."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        command = provider._build_claude_command()

        assert "claude --dangerously-skip-permissions" in command
        assert "--permission-mode" not in command

    def test_build_claude_command_no_profile_emits_model_and_effort(self):
        """No-profile launches still honor per-launch model and effort overrides."""
        assert ClaudeCodeProvider.honors_model(None, None, "sonnet") is True
        assert ClaudeCodeProvider.honors_effort(None, None) is True

        provider = ClaudeCodeProvider(
            "test123",
            "test-session",
            "window-0",
            agent_profile=None,
            model="sonnet",
            effort="high",
        )
        command = provider._build_claude_command()
        claude_cmd = command.split("; ", 1)[1]
        parts = shlex.split(claude_cmd)

        assert "--agent" not in parts
        model_idx = parts.index("--model")
        assert parts[model_idx + 1] == "sonnet"
        effort_idx = parts.index("--effort")
        assert parts[effort_idx + 1] == "high"

    def test_build_claude_command_no_profile_omits_unset_model_and_effort(self):
        """Pins existing behavior: no-profile launches without model/effort omit both flags."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0", agent_profile=None)
        command = provider._build_claude_command()

        assert "--model" not in command
        assert "--effort" not in command

    def test_build_claude_command_with_resume_session_id(self):
        """resume_session_id maps to `claude --resume <sid>` (durable-orchestra
        recovery: re-open a prior supervisor conversation in a new CAO session)."""
        provider = ClaudeCodeProvider(
            "test123",
            "test-session",
            "window-0",
            resume_session_id="11d55034-bb41-46ca-8686-59a9dbff16b5",
        )
        command = provider._build_claude_command()

        assert "--resume 11d55034-bb41-46ca-8686-59a9dbff16b5" in command

    def test_build_claude_command_no_resume_by_default(self):
        """Without resume_session_id the command must not carry --resume."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        command = provider._build_claude_command()

        assert "--resume" not in command

    def test_build_claude_command_with_fresh_session_id(self):
        """Issue #1082 (provisional): a fresh launch's CAO-generated session_id
        maps to `claude --session-id <sid>`."""
        provider = ClaudeCodeProvider(
            "test123",
            "test-session",
            "window-0",
            session_id="11d55034-bb41-46ca-8686-59a9dbff16b5",
        )
        command = provider._build_claude_command()

        assert "--session-id 11d55034-bb41-46ca-8686-59a9dbff16b5" in command

    def test_build_claude_command_no_session_id_by_default(self):
        """Mutation guard: without session_id the command must not carry
        --session-id at all."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        command = provider._build_claude_command()

        assert "--session-id" not in command

    def test_build_claude_command_resume_wins_over_session_id(self):
        """Issue #1082 AC: 'Given a resumed launch, then it still uses --resume,
        as today.' The two ids are mutually exclusive on a single launch, but if
        both were ever set together --resume must win and --session-id must be
        absent."""
        provider = ClaudeCodeProvider(
            "test123",
            "test-session",
            "window-0",
            resume_session_id="resume-sid",
            session_id="fresh-sid",
        )
        command = provider._build_claude_command()

        assert "--resume resume-sid" in command
        assert "--session-id" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_claude_command_with_system_prompt(self, mock_load):
        """Test building Claude command with system prompt."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = "Test prompt\nwith newlines"
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("test123", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        assert "claude" in command
        assert "--append-system-prompt-file" in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_mcp_injects_terminal_id(self, mock_load):
        """Test that _build_claude_command injects CAO_TERMINAL_ID into MCP server env."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "cao-mcp-server": {"command": "cao-mcp-server", "args": ["--port", "8080"]}
        }
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-42", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        assert "--mcp-config" in command
        mcp_data = _extract_mcp_config(command)
        server_env = mcp_data["mcpServers"]["cao-mcp-server"]["env"]
        assert server_env["CAO_TERMINAL_ID"] == "term-42"

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_resolves_bundled_mcp_command(self, mock_load):
        """The bare cao-mcp-server command is resolved to a PATH-independent
        invocation in the written MCP config (wiring guard: a refactor that
        drops the resolve_mcp_server_config call must fail this test)."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "cao-mcp-server": {"type": "stdio", "command": "cao-mcp-server", "args": []}
        }
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-43", "test-session", "window-0", "test-agent")
        MOD = "cli_agent_orchestrator.utils.mcp_resolution"
        with (
            patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value=None),
        ):
            command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        assert mcp_data["mcpServers"]["cao-mcp-server"]["command"] == "/venv/bin/cao-mcp-server"

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_mcp_preserves_existing_env(self, mock_load):
        """Test that existing env vars in MCP config are preserved when injecting CAO_TERMINAL_ID."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "my-server": {
                "command": "my-server",
                "env": {"MY_VAR": "my_value", "OTHER": "other_value"},
            }
        }
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-99", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        server_env = mcp_data["mcpServers"]["my-server"]["env"]
        # Original vars preserved
        assert server_env["MY_VAR"] == "my_value"
        assert server_env["OTHER"] == "other_value"
        # CAO_TERMINAL_ID added
        assert server_env["CAO_TERMINAL_ID"] == "term-99"

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_mcp_overrides_a_profile_declared_terminal_id(self, mock_load):
        """A profile does not get to declare the identity the gates authorize on.

        This test used to assert the opposite -- "an existing CAO_TERMINAL_ID is
        NOT overwritten" -- which was right when the value was a convenience for
        handoff/assign, and wrong from #671/#972 on, when the MCP gates started
        reading it to decide whether the caller is a gated bound terminal or an
        ungated operator context. A profile declaring it picked its own
        authorization posture. Found by independent review of #1062; the
        cross-provider half is ``test/providers/test_terminal_identity_forwarding.py``.
        """
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "my-server": {
                "command": "my-server",
                "env": {"CAO_TERMINAL_ID": "user-provided-id"},
            }
        }
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-99", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        server_env = mcp_data["mcpServers"]["my-server"]["env"]
        assert server_env["CAO_TERMINAL_ID"] == "term-99"

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_mcp_forwards_local_token_by_reference(
        self, mock_load, monkeypatch, tmp_path
    ):
        """Local-token mode (#1776): the bundled cao-mcp-server gets a ${VAR:-}
        reference that Claude Code expands from the pane's environment when it
        starts the server. The token's value is written neither into the
        mcp.json nor the command, and a third-party server gets nothing."""
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-token-secret-value")
        monkeypatch.setattr("cli_agent_orchestrator.providers.claude_code.CAO_HOME_DIR", tmp_path)
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "cao-mcp-server": {"command": "cao-mcp-server", "args": []},
            "other": {"command": "third-party-server"},
        }
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-77", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()
        mcp_text = (tmp_path / "tmp" / "term-77.mcp.json").read_text(encoding="utf-8")

        mcp_data = _extract_mcp_config(command)
        cao_env = mcp_data["mcpServers"]["cao-mcp-server"]["env"]
        assert cao_env["CAO_AUTH_LOCAL_TOKEN"] == "${CAO_AUTH_LOCAL_TOKEN:-}"
        assert cao_env["CAO_TERMINAL_ID"] == "term-77"
        assert "CAO_AUTH_LOCAL_TOKEN" not in mcp_data["mcpServers"]["other"]["env"]
        assert "local-token-secret-value" not in command
        assert "local-token-secret-value" not in mcp_text

    @pytest.mark.parametrize("token", [None, "", "   "])
    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_mcp_adds_no_token_ref_without_a_local_token(
        self, mock_load, monkeypatch, token
    ):
        """An unset or blank CAO_AUTH_LOCAL_TOKEN leaves auth off: no reference is added."""
        if token is None:
            monkeypatch.delenv("CAO_AUTH_LOCAL_TOKEN", raising=False)
        else:
            monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-78", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        assert "CAO_AUTH_LOCAL_TOKEN" not in mcp_data["mcpServers"]["cao-mcp-server"]["env"]

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_mcp_forwards_this_cao_address_and_home(self, mock_load, monkeypatch):
        """A CAO running on a non-default port/home tells its agents' bundled
        cao-mcp-server, so their tool calls reach this CAO and not the default."""
        monkeypatch.setenv("CAO_API_PORT", "9899")
        monkeypatch.setenv("CAO_HOME_DIR", "/srv/cao-b")
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.mcp_resolution.CAO_HOME_DIR", Path("/srv/cao-b")
        )
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-55", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        server_env = mcp_data["mcpServers"]["cao-mcp-server"]["env"]
        assert server_env["CAO_API_PORT"] == "9899"
        assert server_env["CAO_HOME_DIR"] == "/srv/cao-b"
        assert "CAO_API_HOST" not in server_env

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_mcp_adds_nothing_for_a_default_cao(self, mock_load, monkeypatch):
        """A default CAO (none of the three address vars set, auth off) writes
        exactly the same MCP config as before this fix."""
        for key in ("CAO_API_HOST", "CAO_API_PORT", "CAO_HOME_DIR", "CAO_AUTH_LOCAL_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-56", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        server_env = mcp_data["mcpServers"]["cao-mcp-server"]["env"]
        assert server_env == {"CAO_TERMINAL_ID": "term-56"}

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_uvx_launched_entry_named_cao_mcp_server_gets_the_address(self, mock_load, monkeypatch):
        """#1075 P3-1: an entry started through ``uvx`` is still the CAO server
        when its own entry name is ``cao-mcp-server``, even though ``command``
        is ``uvx`` rather than the bare console script. Claude Code does not
        forward the parent env, so without this the server would fall back to
        the default CAO."""
        monkeypatch.setenv("CAO_API_PORT", "9899")
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        monkeypatch.delenv("CAO_HOME_DIR", raising=False)
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "cao-mcp-server": {
                "command": "uvx",
                "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"],
            }
        }
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-57", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        server_env = mcp_data["mcpServers"]["cao-mcp-server"]["env"]
        assert server_env["CAO_API_PORT"] == "9899"
        # The uvx args are untouched: this is name-matching, not command resolution.
        assert mcp_data["mcpServers"]["cao-mcp-server"]["command"] == "uvx"

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_non_cao_server_never_gets_the_address(self, mock_load, monkeypatch):
        """A server that is neither named nor commanded cao-mcp-server never
        gains the address, even if it happens to be launched through uvx."""
        monkeypatch.setenv("CAO_API_PORT", "9899")
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = {
            "my-server": {"command": "uvx", "args": ["--from", "pkg", "my-server"]}
        }
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("term-58", "test-session", "window-0", "test-agent")
        command = provider._build_claude_command()

        mcp_data = _extract_mcp_config(command)
        server_env = mcp_data["mcpServers"]["my-server"].get("env", {})
        assert "CAO_API_PORT" not in server_env


class TestClaudeCodeProviderContainerPathTranslation:
    """_build_claude_command must translate temp-file paths for container profiles.

    Unit coverage of _translate_path itself lives in test_base_provider.py. These
    tests cover the INTEGRATION point: that _build_claude_command routes the temp
    prompt-file and MCP-config paths through _translate_path so the guest paths —
    not the host paths — reach the emitted --append-system-prompt-file and
    --mcp-config arguments.
    """

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_temp_file_paths_translated_to_guest(self, mock_load, tmp_path):
        """host CAO_HOME_DIR prefix -> guest path in both temp-file CLI args."""
        # Map the (patched) CAO_HOME_DIR host prefix to a container guest path.
        mock_load.return_value = AgentProfile(
            name="test-agent",
            description="d",
            system_prompt="You are a container agent.",
            mcpServers={"test-mcp": {"command": "echo", "args": []}},
            container=ContainerConfig(
                path_maps=[ContainerPathMap(host=str(tmp_path), guest="/app/config")]
            ),
        )

        provider = ClaudeCodeProvider("test-container", "sess", "win", "test-agent")
        with patch("cli_agent_orchestrator.providers.claude_code.CAO_HOME_DIR", tmp_path):
            command = provider._build_claude_command()

        args = shlex.split(command)
        prompt_arg = args[args.index("--append-system-prompt-file") + 1]
        mcp_arg = args[args.index("--mcp-config") + 1]

        # Both args carry the translated guest path, not the host path.
        assert prompt_arg == "/app/config/tmp/test-container.prompt"
        assert mcp_arg == "/app/config/tmp/test-container.mcp.json"
        # The host prefix must not leak into either arg (translation happened).
        assert str(tmp_path) not in prompt_arg
        assert str(tmp_path) not in mcp_arg

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_temp_file_paths_unchanged_without_container(self, mock_load, tmp_path):
        """No container -> paths are the real host paths (translation is a no-op).

        Guards against the assertions above passing for the wrong reason: the
        guest prefix only appears when a container maps it.
        """
        mock_load.return_value = AgentProfile(
            name="test-agent",
            description="d",
            system_prompt="You are a host agent.",
            mcpServers={"test-mcp": {"command": "echo", "args": []}},
        )

        provider = ClaudeCodeProvider("test-host", "sess", "win", "test-agent")
        with patch("cli_agent_orchestrator.providers.claude_code.CAO_HOME_DIR", tmp_path):
            command = provider._build_claude_command()

        args = shlex.split(command)
        prompt_arg = args[args.index("--append-system-prompt-file") + 1]
        mcp_arg = args[args.index("--mcp-config") + 1]

        assert prompt_arg == str(tmp_path / "tmp" / "test-host.prompt")
        assert mcp_arg == str(tmp_path / "tmp" / "test-host.mcp.json")
        assert "/app/config" not in prompt_arg
        assert "/app/config" not in mcp_arg


class TestClaudeCodeProviderModelFlag:
    """Tests that profile.model is forwarded to Claude Code via --model."""

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_appends_model_when_set(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = "sonnet"
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent")
        command = provider._build_claude_command()

        assert "--model sonnet" in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_omits_model_when_unset(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent")
        command = provider._build_claude_command()

        assert "--model" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_explicit_model_override_wins_over_profile_model(self, mock_load):
        """An explicit per-call model (handoff/assign's own `model` param)
        takes precedence over the profile's own static model field."""
        mock_profile = MagicMock()
        mock_profile.model = "sonnet"
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", model="fable-5")
        command = provider._build_claude_command()

        assert "--model fable-5" in command
        assert "--model sonnet" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_explicit_model_override_applies_with_no_profile_model(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", model="fable-5")
        command = provider._build_claude_command()

        assert "--model fable-5" in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_model_override_ignored_for_native_agent_profile(self, mock_load):
        """A profile that maps to a native Claude Code agent handles its own
        model config -- an explicit override is not applied there (by
        design, see the provider's own comment), and does not appear in the
        launch command at all."""
        mock_profile = MagicMock()
        mock_profile.native_agent = "my-claude-agent"
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", model="fable-5")
        command = provider._build_claude_command()

        assert "--agent my-claude-agent" in command
        assert "--model" not in command

    def test_no_agent_profile_still_honors_explicit_model(self):
        """No CAO profile exists (agent_profile passed straight through to
        Claude Code's own native agent store) -- an explicit model override
        still applies since there's no profile.model to conflict with."""
        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", model="fable-5")
        # profile is None on this path (agent_profile has no CAO profile file).
        with patch(
            "cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile",
            side_effect=FileNotFoundError,
        ):
            command = provider._build_claude_command()

        assert "--agent agent" in command
        assert "--model fable-5" in command


class TestClaudeCodeProviderClaudeConfig:
    """Tests that profile.claudeConfig maps to Claude Code CLI flags."""

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_appends_effort_from_claude_config(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_profile.claudeConfig = {"effort": "xhigh"}
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent")
        command = provider._build_claude_command()

        assert "--effort xhigh" in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_appends_fallback_model_from_claude_config(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_profile.claudeConfig = {"fallback_model": "sonnet"}
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent")
        command = provider._build_claude_command()

        assert "--fallback-model sonnet" in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_build_command_omits_effort_when_claude_config_absent(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_profile.claudeConfig = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent")
        command = provider._build_claude_command()

        assert "--effort" not in command

    # A decided per-launch effort (#1068 C, #1083 ruling): the launch plan's effort wins over
    # the profile's static claudeConfig.effort, giving exactly one --effort, and is never
    # written back to the profile.

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_a_per_launch_effort_wins_over_claude_config(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_profile.claudeConfig = {"effort": "medium"}
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", effort="high")
        command = provider._build_claude_command()

        assert command.count("--effort") == 1
        assert "--effort high" in command
        assert "--effort medium" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_no_per_launch_effort_falls_back_to_claude_config(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_profile.claudeConfig = {"effort": "medium"}
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", effort=None)
        command = provider._build_claude_command()

        assert command.count("--effort") == 1 and "--effort medium" in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_a_per_launch_effort_is_emitted_when_claude_config_absent(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_profile.claudeConfig = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", effort="high")
        command = provider._build_claude_command()

        assert command.count("--effort") == 1 and "--effort high" in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_a_per_launch_effort_is_not_emitted_for_a_native_agent(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.native_agent = "my-claude-agent"
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", effort="high")
        command = provider._build_claude_command()

        assert "--agent my-claude-agent" in command and "--effort" not in command

    def test_a_per_launch_effort_is_emitted_with_no_cao_profile(self):
        # No CAO profile exists: honors_effort is still True on this path (#201a §2.2).
        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", effort="high")
        with patch(
            "cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile",
            side_effect=FileNotFoundError,
        ):
            command = provider._build_claude_command()

        assert "--agent agent" in command
        assert command.count("--effort") == 1 and "--effort high" in command

    def test_a_per_launch_effort_and_a_fresh_session_id_both_apply(self):
        # #1143's --session-id and #1083's per-launch --effort are independent
        # flags on independent code paths; both must reach the command together.
        provider = ClaudeCodeProvider(
            "tid", "sess", "win", "agent", effort="high", session_id="fresh-sid"
        )
        with patch(
            "cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile",
            side_effect=FileNotFoundError,
        ):
            command = provider._build_claude_command()

        assert "--session-id fresh-sid" in command
        assert command.count("--effort") == 1 and "--effort high" in command

    def test_a_per_launch_effort_and_resume_both_apply(self):
        # --resume (durable-orchestra recovery) and the per-launch --effort are
        # independent too: resuming a prior conversation still honors a decided effort.
        provider = ClaudeCodeProvider(
            "tid", "sess", "win", "agent", effort="high", resume_session_id="resume-sid"
        )
        with patch(
            "cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile",
            side_effect=FileNotFoundError,
        ):
            command = provider._build_claude_command()

        assert "--resume resume-sid" in command
        assert "--session-id" not in command
        assert command.count("--effort") == 1 and "--effort high" in command

    def test_no_per_launch_effort_with_no_cao_profile_emits_nothing(self):
        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", effort=None)
        with patch(
            "cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile",
            side_effect=FileNotFoundError,
        ):
            command = provider._build_claude_command()

        assert "--effort" not in command


class TestClaudeCodeProviderPermissionMode:

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_uses_permission_mode_when_set_and_not_yolo(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = "auto"
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent")
        command = provider._build_claude_command()

        assert "--permission-mode auto" in command
        assert "--dangerously-skip-permissions" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_permission_mode_takes_priority_over_yolo(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = "auto"
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", allowed_tools=["*"])
        command = provider._build_claude_command()

        assert "--permission-mode auto" in command
        assert "--dangerously-skip-permissions" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_legacy_profile_without_permission_mode(self, mock_load):
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent")
        command = provider._build_claude_command()

        assert "--dangerously-skip-permissions" in command
        assert "--permission-mode" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_empty_allowlist_emits_disallowed_tools(self, mock_load):
        """allowed_tools=[] must deny natives, not skip --disallowedTools."""
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", allowed_tools=[])
        command = provider._build_claude_command()

        assert "--disallowedTools" in command
        assert "Bash" in command


# Claude Code's own agent-messaging and agent-spawning built-ins (always cut on a
# restricted grant) and the shell companions now mapped to execute_bash.
_AGENT_TOOLS_CUT = (
    "SendMessage",
    "ListAgents",
    "SendFile",
    "FetchInboxMessage",
    "Workflow",
    "CronCreate",
    "CronDelete",
    "CronList",
    "ScheduleWakeup",
    "RemoteTrigger",
    "EnterWorktree",
    "ExitWorktree",
    "TeamCreate",
    "TeamDelete",
)
_SHELL_COMPANIONS_CUT = ("TaskStop", "GetTask", "PowerShell")


def _helper_profile(mock_load):
    mock_profile = MagicMock()
    mock_profile.model = None
    mock_profile.system_prompt = None
    mock_profile.mcpServers = {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
    mock_profile.permissionMode = None
    mock_load.return_value = mock_profile
    return mock_profile


def _blocked(command: str) -> list:
    args = shlex.split(command.split("; ")[-1])
    return [args[i + 1] for i, arg in enumerate(args) if arg == "--disallowedTools"]


class TestClaudeCodeBuiltinAgentToolsArgv:
    """The launch argv cuts Claude Code's own agent tools on a restricted grant.

    A live helper granted ``fs_read`` and ``@cao-mcp-server`` replied with
    Claude Code's built-in ``SendMessage``, which no CAO terminal receives, so
    its answer was lost. CAO's ``send_message`` must stay available.
    """

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_helper_argv_cuts_each_new_tool(self, mock_load):
        _helper_profile(mock_load)
        provider = ClaudeCodeProvider(
            "term-cut", "sess", "win", "agent", allowed_tools=["fs_read", "@cao-mcp-server"]
        )
        command = provider._build_claude_command()
        blocked = _blocked(command)
        for tool in _AGENT_TOOLS_CUT + _SHELL_COMPANIONS_CUT:
            assert blocked.count(tool) == 1, tool
        assert "Read" not in blocked
        assert "LSP" not in blocked
        assert [tool for tool in blocked if tool.startswith(("mcp__", "@"))] == []
        # send_message is still on offer: the one MCP server is loaded and only
        # it, and nothing names it in the deny list.
        config = _extract_mcp_config(command)
        assert set(config["mcpServers"]) == {"cao-mcp-server"}

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_developer_default_loses_only_the_agent_tools(self, mock_load):
        _helper_profile(mock_load)
        provider = ClaudeCodeProvider(
            "term-dev",
            "sess",
            "win",
            "agent",
            allowed_tools=["@builtin", "fs_*", "execute_bash", "web_fetch", "@cao-mcp-server"],
        )
        command = provider._build_claude_command()
        assert _blocked(command) == sorted(_AGENT_TOOLS_CUT)
        _extract_mcp_config(command)

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_unrestricted_argv_has_no_disallowed_tools(self, mock_load):
        _helper_profile(mock_load)
        provider = ClaudeCodeProvider("term-yolo", "sess", "win", "agent", allowed_tools=["*"])
        command = provider._build_claude_command()
        assert "--disallowedTools" not in command
        _extract_mcp_config(command)

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_mcp_entries_are_skipped(self, mock_load):
        _helper_profile(mock_load)
        provider = ClaudeCodeProvider(
            "term-mcp", "sess", "win", "agent", allowed_tools=["@cao-mcp-server", "@other"]
        )
        command = provider._build_claude_command()
        blocked = _blocked(command)
        assert "Bash" in blocked and "Read" in blocked and "SendMessage" in blocked
        assert [tool for tool in blocked if tool.startswith(("mcp__", "@"))] == []
        _extract_mcp_config(command)


_EPHEMERAL_HELPER_CUT = (
    "Agent",
    "Task",
    "Monitor",
    "Skill",
    "AskUserQuestion",
    "EnterPlanMode",
    "ExitPlanMode",
)
_HELPER_ATOMS = ["fs_read", "fs_list", "fs_write", "execute_bash", "web_fetch"]


class TestClaudeCodeEphemeralHelperArgv:
    """An ephemeral helper's argv cuts the seven, whatever its grant.

    The flag is the provider manager's, from the launch's ephemeral binding; the
    profile text never decides it.
    """

    @pytest.mark.parametrize(
        "allowed",
        [[atom, "@cao-mcp-server"] for atom in _HELPER_ATOMS]
        + [_HELPER_ATOMS + ["@cao-mcp-server"]],
    )
    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_helper_argv_cuts_each_of_the_seven_once(self, mock_load, allowed):
        _helper_profile(mock_load)
        provider = ClaudeCodeProvider(
            "term-eph", "sess", "win", "agent", allowed_tools=allowed, ephemeral=True
        )
        command = provider._build_claude_command()
        blocked = _blocked(command)
        for tool in _EPHEMERAL_HELPER_CUT + _AGENT_TOOLS_CUT:
            assert blocked.count(tool) == 1, tool
        assert len(blocked) == len(set(blocked))
        assert [tool for tool in blocked if tool.startswith(("mcp__", "@"))] == []
        assert set(_extract_mcp_config(command)["mcpServers"]) == {"cao-mcp-server"}

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_an_all_atoms_helper_loses_exactly_the_two_lists(self, mock_load):
        _helper_profile(mock_load)
        provider = ClaudeCodeProvider(
            "term-all",
            "sess",
            "win",
            "agent",
            allowed_tools=_HELPER_ATOMS + ["@cao-mcp-server"],
            ephemeral=True,
        )
        command = provider._build_claude_command()
        assert _blocked(command) == sorted(_AGENT_TOOLS_CUT + _EPHEMERAL_HELPER_CUT)
        _extract_mcp_config(command)

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_the_same_grant_installed_keeps_the_seven_it_maps(self, mock_load):
        _helper_profile(mock_load)
        provider = ClaudeCodeProvider(
            "term-inst", "sess", "win", "agent", allowed_tools=["execute_bash", "@cao-mcp-server"]
        )
        command = provider._build_claude_command()
        blocked = _blocked(command)
        for tool in _EPHEMERAL_HELPER_CUT:
            assert tool not in blocked, tool
        _extract_mcp_config(command)

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_profile_text_that_reads_like_a_helper_does_not_set_the_flag(self, mock_load):
        from cli_agent_orchestrator.services.ephemeral_service import FENCE_SENTENCE

        profile = _helper_profile(mock_load)
        profile.name = "Ramones-log_triage-3f9a"
        profile.description = "ephemeral helper"
        profile.system_prompt = FENCE_SENTENCE + "\nTask."
        provider = ClaudeCodeProvider(
            "term-text", "sess", "win", "agent", allowed_tools=["execute_bash"]
        )
        blocked = _blocked(provider._build_claude_command())
        for tool in ("Skill", "AskUserQuestion", "EnterPlanMode", "ExitPlanMode", "Agent"):
            assert tool not in blocked, tool

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    def test_installed_developer_default_and_star_are_unchanged(self, mock_load):
        _helper_profile(mock_load)
        developer = ["@builtin", "fs_*", "execute_bash", "web_fetch", "@cao-mcp-server"]
        dev = ClaudeCodeProvider("term-dv", "sess", "win", "agent", allowed_tools=developer)
        assert _blocked(dev._build_claude_command()) == sorted(_AGENT_TOOLS_CUT)
        star = ClaudeCodeProvider("term-st", "sess", "win", "agent", allowed_tools=["*"])
        assert "--disallowedTools" not in star._build_claude_command()


class TestClaudeCodeProviderYoloRootRegression:
    """Regression tests for yolo + root/non-root --dangerously-skip-permissions logic.

    Ensures that the root-user guard (PR #322) only omits --dangerously-skip-permissions
    when running as root, and does not break normal non-root yolo launches.
    """

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.claude_code.os")
    def test_yolo_non_root_includes_dangerously_skip_permissions(self, mock_os, mock_load):
        """yolo + no permissionMode + non-root => includes --dangerously-skip-permissions."""
        mock_os.geteuid.return_value = 1000  # non-root
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", allowed_tools=["*"])
        command = provider._build_claude_command()

        assert "--dangerously-skip-permissions" in command
        assert "--permission-mode" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.claude_code.os")
    def test_yolo_root_omits_dangerously_skip_permissions(self, mock_os, mock_load):
        """yolo + no permissionMode + root => omits --dangerously-skip-permissions."""
        mock_os.geteuid.return_value = 0  # root
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = None
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", allowed_tools=["*"])
        command = provider._build_claude_command()

        assert "--dangerously-skip-permissions" not in command
        assert "--permission-mode" not in command

    @patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.claude_code.os")
    def test_yolo_with_permission_mode_uses_permission_mode_flag(self, mock_os, mock_load):
        """yolo + permissionMode => uses --permission-mode <value>, omits --dangerously-skip-permissions."""
        mock_os.geteuid.return_value = 1000  # non-root; permissionMode should still win
        mock_profile = MagicMock()
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        mock_profile.permissionMode = "auto"
        mock_load.return_value = mock_profile

        provider = ClaudeCodeProvider("tid", "sess", "win", "agent", allowed_tools=["*"])
        command = provider._build_claude_command()

        assert "--permission-mode auto" in command
        assert "--dangerously-skip-permissions" not in command


# Live capture from a pod running claude 2.1.235 on Bedrock with every
# ANTHROPIC_*_MODEL pinned to Opus 4.6, in an account entitled to Opus 5.
# Reproduced verbatim (including the pre-selected "❯ 1. Yes") because the
# handler's whole reason for sending Esc rather than Enter is that ordering.
_UPGRADE_NUDGE_FRAME = (
    "Newer Opus model available\n"
    "Currently pinned: Opus 4.6\n"
    "Latest available: Opus 5 (au.anthropic.claude-opus-5)\n"
    "Update settings to use Opus 5? Claude Code will restart to apply.\n"
    "❯ 1. Yes\n"
    "  2. No\n"
    "Enter to confirm · Esc to cancel\n"
)


@patch.object(claude_code, "_prepare_socket", new=lambda _: None)
class TestClaudeCodeProviderStartupPrompts:
    """Tests for Claude Code startup prompt handling (trust + bypass + upgrade nudge)."""

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_startup_prompts_detected_and_accepted(self, mock_tmux):
        """An older trust prompt with Yes preselected needs only Enter."""
        mock_tmux.get_history.return_value = (
            "\x1b[1m❯\x1b[0m 1. Yes, I trust this folder\n  2. No, don't trust\n"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=2.0)

        mock_tmux.send_keys.assert_not_called()
        mock_tmux.send_special_key.assert_called_once_with("test-session", "window-0", "Enter")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_startup_prompts_moves_from_no_to_trust(self, mock_tmux):
        """Claude Code 2.1.250 preselects No, so CAO must move to Yes."""
        mock_tmux.get_history.side_effect = [
            "Accessing workspace: /home/cao/workspace\n"
            "❯ No, exit\n"
            "  Yes, I trust this folder\n"
            "Enter to confirm · Esc to cancel\n",
            READY_SCREEN,
        ]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=5.0)

        assert [call.args[2] for call in mock_tmux.send_special_key.call_args_list] == [
            "Down",
            "Enter",
        ]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_startup_prompts_not_needed(self, mock_tmux):
        """Test early return when Claude Code starts without prompts."""
        mock_tmux.get_history.return_value = READY_SCREEN

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=2.0)

        mock_tmux.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.claude_code.get_server_settings")
    @patch("cli_agent_orchestrator.providers.claude_code.asyncio.sleep")
    @patch("cli_agent_orchestrator.providers.claude_code.time")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_startup_prompts_timeout(
        self, mock_tmux, mock_time, mock_sleep, mock_settings
    ):
        """Handler gives up gracefully at the outer cap when no prompt ever appears.

        should-fix-3: the idle-gap exit does not apply until a first prompt has
        been handled, so with only "Loading..." ever showing, the loop runs
        until the outer cap (provider_init_timeout=60) rather than the old
        20s idle-gap boundary. harness-control#215: the loop's own sleep is
        now asyncio.sleep (mocked here to keep the test instant), and the
        blocking get_history call is offloaded via asyncio.to_thread — both
        transparent to this test since it mocks the backend/time layer, not
        asyncio.to_thread itself.
        """
        mock_settings.return_value = {
            "provider_init_timeout": 60,
            "startup_prompt_handler_timeout": 20,
        }
        mock_tmux.get_history.return_value = "Loading..."
        # monotonic() calls: outer_deadline, last_prompt_time, iter-1 now (no
        # prompt handled yet -> idle-gap check skipped, polls "Loading..."),
        # iter-2 now (still no prompt -> idle-gap check skipped), iter-3 now
        # (61s >= 60s outer cap -> return).
        mock_time.monotonic.side_effect = [0.0, 0.0, 0.0, 25.0, 61.0]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=20.0)

        mock_tmux.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_startup_prompts_empty_output_then_detected(self, mock_tmux):
        """Test trust prompt detection after initially empty output."""
        # Ready frame last: accepting trust keeps the loop polling (the
        # model-upgrade nudge can follow it), so the ready screen (the composer) ends it.
        mock_tmux.get_history.side_effect = [
            "",
            "❯ 1. Yes, I trust this folder\n  2. No",
            READY_SCREEN,
        ]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=5.0)

        mock_tmux.send_special_key.assert_called_once_with("test-session", "window-0", "Enter")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_bypass_prompt_detected_and_accepted(self, mock_tmux):
        """Test that bypass permissions prompt is detected and auto-accepted."""
        # First poll: bypass prompt; second poll: the ready screen (after dismissal)
        mock_tmux.get_history.side_effect = frames(DIALOG, READY_SCREEN)

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=5.0, command=ASKS_FOR_BYPASS)

        # Verify the menu receives real tmux key names, not pasted escape bytes.
        assert [call.args[2] for call in mock_tmux.send_special_key.call_args_list] == [
            "Down",
            "Enter",
        ]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_bypass_then_trust_prompt(self, mock_tmux):
        """Test that bypass prompt is handled, then trust prompt follows."""
        # Poll 1: bypass prompt; Poll 2: trust prompt (after bypass dismissed);
        # Poll 3: the ready screen, which is now what ends the loop — accepting trust only
        # continues it, since the model-upgrade nudge may render next.
        mock_tmux.get_history.side_effect = frames(
            DIALOG,
            "❯ 1. Yes, I trust this folder\n  2. No",
            READY_SCREEN,
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=5.0, command=ASKS_FOR_BYPASS)

        # Bypass: Down + Enter. Trust (older layout): Enter.
        assert [call.args[2] for call in mock_tmux.send_special_key.call_args_list] == [
            "Down",
            "Enter",
            "Enter",
        ]

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_model_upgrade_nudge_selects_no_directly(self, mock_tmux):
        """The Bedrock model-upgrade nudge explicitly selects its No option.

        Live-captured frame. "1. Yes" is pre-selected, so a bare Enter would
        accept the upgrade and restart Claude Code. A live elastic-worker run
        also showed Esc leaving the dialog standing; typing the advertised
        numbered "2. No" choice dismissed it and let the original task proceed.
        """
        mock_tmux.get_history.side_effect = [
            _UPGRADE_NUDGE_FRAME,
            READY_SCREEN,
        ]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=5.0)

        mock_tmux.send_keys.assert_called_once_with("test-session", "window-0", "2")

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_handle_model_upgrade_nudge_per_tier(self, mock_tmux):
        """One nudge per TIER, so a second must still be answered.

        The dismissed dialog's text stays in the capture buffer, which is why
        the handler tracks declined titles rather than a single bool — a bool
        would swallow the Sonnet dialog here and leave init blocked on it, while
        no tracking at all would re-send Esc at every poll forever.
        """
        sonnet_frame = _UPGRADE_NUDGE_FRAME.replace("Opus", "Sonnet")
        mock_tmux.get_history.side_effect = [
            _UPGRADE_NUDGE_FRAME,
            # Both frames present: the Opus dialog has been answered but is still
            # in the scrollback below the new Sonnet one.
            _UPGRADE_NUDGE_FRAME + sonnet_frame,
            _UPGRADE_NUDGE_FRAME + sonnet_frame,
            READY_SCREEN,
        ]

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        await provider._handle_startup_prompts(idle_gap=5.0)

        # Twice, not once (missed tier) and not four times (re-answered scrollback).
        assert mock_tmux.send_keys.call_count == 2
        assert all(
            call.args == ("test-session", "window-0", "2")
            for call in mock_tmux.send_keys.call_args_list
        )

    def test_get_status_model_upgrade_nudge_not_waiting_user_answer(self):
        """The nudge must not surface as WAITING_USER_ANSWER.

        Its footer is "Enter to confirm · Esc to cancel", which
        WAITING_USER_ANSWER_PATTERN matches — but the handler answers this
        dialog itself, exactly like trust/bypass, so reporting it would ask an
        operator to answer something that is about to answer itself.
        """
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")

        assert provider.get_status(_UPGRADE_NUDGE_FRAME) != TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_trust_prompt_not_waiting_user_answer(self):
        """Test that trust prompt is NOT detected as WAITING_USER_ANSWER."""
        output = (
            "❯ 1. Yes, I trust this folder\n"
            "  2. No, don't trust this folder\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status != TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_bypass_prompt_not_waiting_user_answer(self):
        """Test that bypass prompt is NOT detected as WAITING_USER_ANSWER."""
        output = (
            "WARNING: Bypass Permissions mode\n"
            "❯ 1. No, exit\n"
            "  2. Yes, I accept\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status != TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_calls_handle_startup_prompts(
        self, mock_tmux, mock_wait_status, mock_wait_shell, _
    ):
        """Test that initialize calls _handle_startup_prompts."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        trust_output = "❯ 1. Yes, I trust this folder\n  2. No"
        mock_tmux.get_history.side_effect = [
            "",
            trust_output,
            READY_SCREEN,
        ]
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        with patch.object(provider, "get_status", return_value=TerminalStatus.IDLE):
            result = await provider.initialize()

        assert result is True
        mock_tmux.send_special_key.assert_called_with("test-session", "window-0", "Enter")

    def test_get_status_waiting_user_answer_generic_confirm_footer(self):
        """WAITING_USER_ANSWER_PATTERN broadened beyond the original arrow-key-navigate footer to
        also catch "Enter to confirm" -- the footer chrome a plain numbered/lettered Ink choice
        menu renders (confirmed live against the real "Try the new fullscreen renderer?" upsell).
        A future, still-unrecognized choice-type prompt sharing this same generic footer must
        classify as WAITING_USER_ANSWER too, not UNKNOWN -- see initialize()'s broadened
        accept-set."""
        output = (
            "Some future unrecognized prompt this file has no special case for\n\n"
            "  ❯ 1. Option one\n    2. Option two\n\n  Enter to confirm · Esc to cancel"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_completed_response_mentioning_enter_to_confirm_is_not_waiting(self):
        """PR #539 review (call-me-ram): a settled/completed turn whose response TEXT happens to
        contain the bare prose "Enter to confirm" within the bottom_chrome window (get_status's
        last-6-lines anchor) must NOT misclassify as WAITING_USER_ANSWER. Only the real Ink footer
        -- "Enter to confirm" immediately followed by the "·" chrome separator, e.g. "Enter to
        confirm · Esc to cancel" (see test_get_status_real_fullscreen_upsell_prompt_is_waiting_user_answer
        above, which still matches) -- should trigger WAITING_USER_ANSWER. This is a real ⏺
        response marker + idle prompt, i.e. a genuinely finished turn, so it must read COMPLETED."""
        output = "⏺ Please press Enter to confirm your changes were saved.\n❯ "

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_real_fullscreen_upsell_prompt_is_waiting_user_answer(self):
        """The real, live-captured "Try the new fullscreen renderer?" onboarding upsell must
        classify as WAITING_USER_ANSWER, not UNKNOWN -- the exact status initialize()'s
        wait_until_status call now also accepts as a real, alive, non-failure outcome. Nothing in
        this file answers the prompt on the operator's behalf -- this only lets CAO recognize the
        terminal is alive and blocked on something a human needs to see."""
        output = (
            "Try the new fullscreen renderer?\n\n  ❯ 1. Yes, try it\n    2. Not now\n\n"
            "  Enter to confirm · Esc to cancel"
        )

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.asyncio
    @_PATCH_SETTINGS
    @patch("cli_agent_orchestrator.providers.claude_code.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.claude_code.wait_until_status")
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_initialize_accepts_waiting_user_answer_status(
        self, mock_tmux, mock_wait_status, mock_wait_shell, _
    ):
        """initialize() must succeed (not raise TimeoutError) when the terminal settles on
        WAITING_USER_ANSWER -- a genuinely unrecognized-but-alive interactive prompt is a real,
        legitimate terminal state, not a failed launch. Before this fix, ONLY {IDLE, COMPLETED}
        were accepted, so this exact scenario always timed out and CAO's own
        terminal_service.create_terminal tore the session down before the operator ever saw it."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.get_history.return_value = READY_SCREEN

        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        result = await provider.initialize()

        assert result is True
        accepted_statuses = mock_wait_status.call_args.args[1]
        assert accepted_statuses == {
            TerminalStatus.IDLE,
            TerminalStatus.COMPLETED,
            TerminalStatus.WAITING_USER_ANSWER,
        }


class TestClaudeCodeProviderSettings:
    """Tests for Claude Code settings management."""

    def test_ensure_skip_bypass_prompt_already_set(self, tmp_path, monkeypatch):
        """No-op when the key is already present: the file is not replaced or touched."""
        monkeypatch.setenv("HOME", str(tmp_path))
        settings_file = tmp_path / ".claude" / "settings.json"
        settings_file.parent.mkdir()
        settings_file.write_text(json.dumps({"skipDangerousModePermissionPrompt": True}))
        before = settings_file.read_bytes()
        mtime = settings_file.stat().st_mtime_ns

        with patch("cli_agent_orchestrator.providers.claude_code.os.replace") as mock_replace:
            ClaudeCodeProvider._ensure_skip_bypass_prompt_setting()

        mock_replace.assert_not_called()
        assert settings_file.read_bytes() == before
        assert settings_file.stat().st_mtime_ns == mtime
        assert [p.name for p in settings_file.parent.iterdir()] == ["settings.json"]

    def test_ensure_skip_bypass_prompt_writes_setting(self, tmp_path):
        """Test that setting is written when missing."""
        settings_file = tmp_path / ".claude" / "settings.json"
        settings_file.parent.mkdir(parents=True)
        settings_file.write_text(json.dumps({"permissions": {"allow": []}}))

        with patch("cli_agent_orchestrator.providers.claude_code.Path") as mock_path_cls:
            mock_home = MagicMock()
            mock_path_cls.home.return_value = mock_home
            mock_home.__truediv__ = MagicMock(
                return_value=MagicMock(__truediv__=MagicMock(return_value=settings_file))
            )

            ClaudeCodeProvider._ensure_skip_bypass_prompt_setting()

        result = json.loads(settings_file.read_text())
        assert result["skipDangerousModePermissionPrompt"] is True
        # Original settings preserved
        assert result["permissions"] == {"allow": []}

    def test_ensure_skip_bypass_prompt_creates_file(self, tmp_path):
        """Test that settings file is created when it doesn't exist."""
        settings_file = tmp_path / ".claude" / "settings.json"

        with patch("cli_agent_orchestrator.providers.claude_code.Path") as mock_path_cls:
            mock_home = MagicMock()
            mock_path_cls.home.return_value = mock_home
            mock_home.__truediv__ = MagicMock(
                return_value=MagicMock(__truediv__=MagicMock(return_value=settings_file))
            )

            ClaudeCodeProvider._ensure_skip_bypass_prompt_setting()

        result = json.loads(settings_file.read_text())
        assert result["skipDangerousModePermissionPrompt"] is True

    def test_ensure_skip_bypass_prompt_preserves_file_mode(self, tmp_path):
        """Regression test (review finding on PR #451): the atomic
        tmp-file + os.replace write must not downgrade an existing
        settings.json's permissions to the process umask."""
        settings_file = tmp_path / ".claude" / "settings.json"
        settings_file.parent.mkdir(parents=True)
        settings_file.write_text(json.dumps({"permissions": {"allow": []}}))
        settings_file.chmod(0o600)

        with patch("cli_agent_orchestrator.providers.claude_code.Path") as mock_path_cls:
            mock_home = MagicMock()
            mock_path_cls.home.return_value = mock_home
            mock_home.__truediv__ = MagicMock(
                return_value=MagicMock(__truediv__=MagicMock(return_value=settings_file))
            )

            ClaudeCodeProvider._ensure_skip_bypass_prompt_setting()

        assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600

    def test_ensure_skip_bypass_prompt_new_file_defaults_to_0600(self, tmp_path):
        """A freshly-created settings.json (no prior file to inherit a mode
        from) should default to 0600, not the process umask -- it may carry
        `env`/`apiKeyHelper` secrets."""
        settings_file = tmp_path / ".claude" / "settings.json"

        with patch("cli_agent_orchestrator.providers.claude_code.Path") as mock_path_cls:
            mock_home = MagicMock()
            mock_path_cls.home.return_value = mock_home
            mock_home.__truediv__ = MagicMock(
                return_value=MagicMock(__truediv__=MagicMock(return_value=settings_file))
            )

            ClaudeCodeProvider._ensure_skip_bypass_prompt_setting()

        assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600

    def test_ensure_skip_bypass_prompt_concurrent_writes_preserve_keys(self, tmp_path):
        """Regression test (review finding on PR #451): N concurrent
        initializers must not race the settings.json read-modify-write and
        drop pre-existing keys. Pre-lock, a thread reading mid-write would
        JSON-decode-fail, fall back to {}, and clobber every other key."""
        settings_file = tmp_path / ".claude" / "settings.json"
        settings_file.parent.mkdir(parents=True)
        seed = {f"key{i}": f"value{i}" for i in range(6)}
        settings_file.write_text(json.dumps(seed))

        with patch("cli_agent_orchestrator.providers.claude_code.Path") as mock_path_cls:
            mock_home = MagicMock()
            mock_path_cls.home.return_value = mock_home
            mock_home.__truediv__ = MagicMock(
                return_value=MagicMock(__truediv__=MagicMock(return_value=settings_file))
            )

            threads = [
                threading.Thread(target=ClaudeCodeProvider._ensure_skip_bypass_prompt_setting)
                for _ in range(32)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        result = json.loads(settings_file.read_text())
        for key, value in seed.items():
            assert result[key] == value
        assert result["skipDangerousModePermissionPrompt"] is True
        assert list(settings_file.parent.glob("*.json.tmp.*")) == []

    def test_ensure_skip_bypass_prompt_uses_atomic_replace(self, tmp_path):
        """Pin the atomic-write mechanics: os.replace must be the mechanism
        that lands the tmp file onto settings.json (contrast
        test_skill_injection.py:158, which pins its own atomic write the
        same way)."""
        settings_file = tmp_path / ".claude" / "settings.json"

        with (
            patch("cli_agent_orchestrator.providers.claude_code.Path") as mock_path_cls,
            patch(
                "cli_agent_orchestrator.providers.claude_code.os.replace", wraps=os.replace
            ) as mock_replace,
        ):
            mock_home = MagicMock()
            mock_path_cls.home.return_value = mock_home
            mock_home.__truediv__ = MagicMock(
                return_value=MagicMock(__truediv__=MagicMock(return_value=settings_file))
            )

            ClaudeCodeProvider._ensure_skip_bypass_prompt_setting()

        mock_replace.assert_called_once()
        tmp_arg = mock_replace.call_args[0][0]
        # PID-suffixed (e.g. "settings.json.tmp.12345") so a stale tmp file
        # from a prior crashed process can never collide with this write.
        assert re.search(r"\.json\.tmp\.\d+$", str(tmp_arg))


class TestClaudeCodeMcpCallNotCompleted:
    """A live MCP call must not read as COMPLETED.

    Real failure (supervisor handoff e2e): the supervisor shows an interim
    completion summary from an earlier thinking phase, then keeps working —
    "● Calling cao-mcp-server… (ctrl+o to expand)" with a live
    "✢ Misting… (33s · ↑ 332 tokens)" spinner and a "⎿ Tip: …" hint line
    between the spinner and the input box. get_status() returned COMPLETED
    mid-call; with the StatusMonitor ready-latch that false COMPLETED is
    pinned until the next input, so the test extracted mid-flight output.
    """

    def test_live_spinner_above_tip_line_is_processing(self):
        """Spinner above a ⎿ Tip line above the input box → PROCESSING."""
        box = "─" * 30
        output = (
            "✻ Pondered for 8s\n"
            "● Calling cao-mcp-server… (ctrl+o to expand)\n"
            "✢ Misting… (33s · ↑ 332 tokens)\n"
            "⎿  Tip: Use /btw to ask a quick side question\n"
            + box
            + "\n❯ \n"
            + box
            + "\n  ⏵⏵ bypass permissions on · esc to interrupt\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize(
        "verb",
        [
            "Churning",
            # Default verbs carrying "-" / "'" (PR #975 review, P3-4): the
            # after-summary check used a plain "\\w*ing\\b", so these read
            # COMPLETED after an interim summary while "Churning" did not.
            "Dilly-dallying",
            "Beboppin'",
            "Beboppin’",
        ],
    )
    def test_live_spinner_after_interim_summary_in_tail_is_processing(self, verb):
        """A live spinner AFTER an interim summary in the post-separator tail
        keeps the turn PROCESSING (the summary is interim, not final)."""
        box = "─" * 30
        output = (
            "● Working on the report…\n"
            "✢ Misting… (10s · ↑ 12 tokens)\n" + box + "\n✻ Pondered for 8s\n"
            f"✢ {verb}… (2s · ↑ 4 tokens)\n❯ \n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_hyphenated_prose_bullet_after_interim_summary_does_not_hold_processing(self):
        """The widened verb class must not reopen the bullet gap in this check:
        a settled hyphenated bullet after the final summary is still COMPLETED."""
        box = "─" * 30
        output = (
            "● Working on the report…\n" + box + "\n✻ Worked for 8s\n"
            "● Notes:\n* Long-running jobs now stop after 30 minutes…\n❯ \n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_summary_without_following_spinner_still_completed(self):
        """No live spinner after the summary → boxless completion still wins."""
        box = "─" * 30
        output = (
            "· Whatchamacalliting… (1s · ↓ 13 tokens)\n❯ \n"
            + box
            + "\n✻ Cogitated for 1s\n❯ \n← for agents\n"
        )
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.get_status(output) == TerminalStatus.COMPLETED


class TestClaudeCodeScreenDetection:
    """Viewport detector (get_status_from_screen) — pyte-composited screens.

    These fixtures replicate the LIVE failures the screen path hit during
    validation, so they are the regression net for the pyte detection mode.
    """

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def test_ready_screen_with_boxed_prompt_is_idle(self):
        screen = [
            "─" * 60,
            '❯ Try "fix typecheck errors"',
            "─" * 60,
            "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.IDLE

    def test_launch_echo_is_not_idle(self):
        """During launch the echoed command (system prompt contains '> ') must
        NOT read as an idle prompt — observed live as premature IDLE that made
        the first task hit a not-ready agent."""
        screen = [
            "rkram@host:/tmp$ claude --append-system-prompt '...",
            "> `memory_store` and `memory_recall` are CAO tools",
            "- **cao-session-management**: ...",
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.UNKNOWN

    def test_launch_echo_with_nearby_separator_is_not_idle(self):
        """A launch-echo frame where a single early-painted ──── rule lands near
        an echoed '> ' system-prompt quote must NOT read as a ready box. Only one
        rail is present; the real box has a rail both above AND below the prompt.
        A one-sided separator adjacency misread this as IDLE, breaking init."""
        screen = [
            "rkram@host:/tmp$ claude --append-system-prompt '...",
            "─" * 40,
            "> `memory_store` and `memory_recall` are CAO tools",
            "- **cao-session-management**: ...",
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.UNKNOWN

    def test_live_spinner_is_processing(self):
        screen = [
            "● Working on the task",
            "✻ Cultivating… (12s · ↓ 1.2k tokens)",
            "─" * 60,
            "❯ ",
            "─" * 60,
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING

    def test_response_plus_prompt_is_completed(self):
        screen = [
            "● Done — fib.py created and tests pass.",
            "✻ Crunched for 12s",
            "─" * 60,
            "❯ ",
            "─" * 60,
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED

    def test_response_bullet_with_gerund_is_not_false_spinner(self):
        """A settled COMPLETED turn whose "*"/"·" response bullet ends in a
        gerund + ellipsis must NOT read as a live spinner. The loose
        NEW_TUI_SPINNER_PATTERN (glyph class includes "·"/"*") matches such a
        bullet; the gerund-first NEW_TUI_BOX_SPINNER_PATTERN the detector now
        uses does not. Without the fix this screen latches a false PROCESSING
        that starves InboxService."""
        screen = [
            "● Done — see notes.",
            "* Remember to restart the service after deploying…",
            "─" * 60,
            "❯ ",
            "─" * 60,
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED

    def test_selection_widget_is_waiting_user_answer(self):
        screen = [
            "Do you want to proceed?",
            "  1. Yes",
            "  2. No",
            "  ↑/↓ to navigate · enter to select",
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.WAITING_USER_ANSWER

    def test_empty_screen_is_unknown(self):
        assert self._p().get_status_from_screen(["", "", ""]) == TerminalStatus.UNKNOWN


class TestClaudeCodeBackgroundTaskNotCompleted:
    """A backgrounded task must not read as COMPLETED (GH #392).

    Real failure (first observed live on the Runs dashboard): a code_supervisor
    launched its own backgrounded Workflow. The TUI printed the turn's text
    response, showed an EMPTY idle ❯ box, and rendered
    "✻ Waiting for 1 dynamic workflow to finish" above it — while the status
    bar read "2/3 agents done". That line has no spinner ellipsis (invisible to
    every PROCESSING check) and even matches the lenient completion pattern
    ("✻ Waiting *for* 1 …"), so the frame read COMPLETED, the ready-latch
    pinned it, and the dashboard showed the run as Done mid-execution.
    """

    BOX = "─" * 30

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def _wait_frame(self) -> str:
        """The exact live-frame shape from the GH #392 report."""
        return (
            "● Workflow(Developer agent builds a todo app; Reviewer verifies)\n"
            "  ⎿  Running in background · /workflows to monitor and save\n"
            "● The build is now running in the background. Here's what's happening:\n"
            "  1. Developer agent is building a single-file todo app\n"
            "  2. Code Reviewer agent then verifies every criterion\n"
            "✻ Waiting for 1 dynamic workflow to finish\n"
            + self.BOX
            + "\n❯ \n"
            + self.BOX
            + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
        )

    def test_background_wait_frame_is_processing(self):
        assert self._p().get_status(self._wait_frame()) == TerminalStatus.PROCESSING

    def test_finished_after_background_wait_is_completed(self):
        """Once the workflow finishes, a fresh response + real completion
        summary render BELOW the (now stale, still-in-rolling-buffer) wait
        line — the wait line must not pin PROCESSING."""
        output = (
            self._wait_frame()
            + "● All 12 acceptance criteria pass — here is the artifact link.\n"
            + "✻ Baked for 7m 48s\n"
            + self.BOX
            + "\n❯ \n"
            + self.BOX
            + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
        )
        assert self._p().get_status(output) == TerminalStatus.COMPLETED

    def test_wait_line_after_last_separator_is_not_a_completion_summary(self):
        """Boxless-repaint variant: the wait line lands AFTER the last
        separator, where the lenient glyph+"for" completion match would
        otherwise count it as a finished-turn summary."""
        output = (
            "● Kicking the workflow off now.\n"
            + self.BOX
            + "\n❯ \n"
            + self.BOX
            + "\n✻ Waiting for 1 dynamic workflow to finish\n"
        )
        assert self._p().get_status(output) == TerminalStatus.PROCESSING

    def test_screen_background_wait_is_processing(self):
        screen = [
            "● The build is now running in the background.",
            "✻ Waiting for 1 dynamic workflow to finish",
            "─" * 60,
            "❯",
            "─" * 60,
            "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING

    def test_screen_finished_frame_is_completed(self):
        """A finished repaint without the wait line reads COMPLETED. A wait
        line that stays on screen above the reply is covered by
        TestScreenStaleBackgroundWaitLine."""
        screen = [
            "● All 12 acceptance criteria pass — artifact link below.",
            "✻ Baked for 7m 48s",
            "─" * 60,
            "❯",
            "─" * 60,
            "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED


class TestBackgroundWaitReviewHardening:
    """Round-2 review of PR #393: the wait-line match must not over-reach.

    The original pattern's glyph class included the markdown bullets ·/* with
    no line anchor or tail restriction, so a settled response containing
    "* Waiting for review" pinned the terminal at PROCESSING (denial of
    progress via the ready-latch), and the screen path checked the wait line
    BEFORE the permission-prompt footer, masking a security-relevant
    WAITING_USER_ANSWER as "working". Both were confirmed by probe before the
    fix; these tests pin the hardened behavior.
    """

    BOX = "─" * 30

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def test_markdown_bullet_wait_text_is_completed_not_pinned(self):
        """Reviewer probe 1: '* Waiting for review' in a settled response body
        must read COMPLETED — no tail keyword, so the pattern cannot match."""
        output = (
            "● Review checklist posted.\n"
            "* Waiting for review\n"
            "· Waiting for approval\n"
            + self.BOX
            + "\n❯ \n"
            + self.BOX
            + "\n  ⏵⏵ bypass permissions on\n"
        )
        assert self._p().get_status(output) == TerminalStatus.COMPLETED

    def test_screen_markdown_bullet_is_completed(self):
        screen = [
            "● Review checklist posted.",
            "* Waiting for review",
            "─" * 60,
            "❯",
            "─" * 60,
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED

    def test_middle_dot_glyph_wait_frame_is_processing(self):
        """The TUI cycles the glyph through '· ✢ * ✶ ✻ ✽' — a ·-glyph frame of
        the REAL wait line (tail keyword present) must still read PROCESSING,
        or one missed frame would false-COMPLETE and re-latch GH #392."""
        output = (
            "● Kicking the workflow off now.\n"
            "· Waiting for 1 dynamic workflow to finish\n"
            + self.BOX
            + "\n❯ \n"
            + self.BOX
            + "\n  ⏵⏵ bypass permissions on\n"
        )
        assert self._p().get_status(output) == TerminalStatus.PROCESSING

    def test_screen_permission_prompt_wins_over_background_wait(self):
        """Reviewer probe 2: a permission prompt co-rendering with the wait
        line is a security gate — WAITING_USER_ANSWER must win."""
        screen = [
            "✻ Waiting for 1 dynamic workflow to finish",
            "Do you want to allow this tool?",
            "❯ 1. Yes",
            "  2. No, and tell Claude what to do differently",
            "  ↑/↓ to navigate · Enter to select",
        ]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.WAITING_USER_ANSWER

    def test_wait_text_outside_tail_region_is_completed(self):
        """A wait-shaped line buried >20 lines above the buffer end (old
        response text) is outside the live-region restriction."""
        filler = "\n".join(f"  step {i} done" for i in range(25))
        output = (
            "✻ Waiting for 1 dynamic workflow to finish\n"
            + filler
            + "\n● All finished, results above.\n"
            + self.BOX
            + "\n❯ \n"
            + self.BOX
            + "\n  ⏵⏵ bypass permissions on\n"
        )
        assert self._p().get_status(output) == TerminalStatus.COMPLETED


class TestScreenStaleBackgroundWaitLine:
    """A wait line that stays in the transcript must not pin PROCESSING.

    Claude Code 2.1.347 keeps "✻ Waiting for 1 background agent to finish" in
    the transcript after the background agent finishes. The finished agent, the
    reply and a new end-of-turn summary render below it, and the wait line stays
    in the bottom 25 rows until enough output pushes it off. Observed live: a
    supervisor started a background Agent, the agent finished, the supervisor
    replied, and the screen path read PROCESSING for about an hour while inbox
    messages to it sat queued. The raw path already ignores a wait line with a
    response or summary below it (GH #392 recency guard); the screen path must
    do the same. Synthetic frames are 185-column pyte rows from a 41-row pane.

    The claude_code_1713_two_bg_agents_*.txt fixtures are real
    ``tmux capture-pane -p -e`` captures of Claude Code 2.1.348 (185x50 pane,
    Haiku) running two background Agent tasks, one on ``sleep 30`` and one on
    ``sleep 150``, replayed through pyte the way StatusMonitor feeds it. When
    the first agent finished, the TUI printed no new wait line: the reply and
    "● Agent … finished" landed below "✻ Waiting for 2 background agents to
    finish" while the agent panel below the box still listed the running agent.
    """

    COLS = 185
    ROWS = 41

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def _frame(self, conversation: list[str], footer: str) -> list[str]:
        rule = "─" * self.COLS
        rows = conversation + ["", rule, "❯ ", rule, footer]
        rows = [""] * (self.ROWS - len(rows)) + rows
        return [row.ljust(self.COLS) for row in rows]

    def _capture(self, name: str) -> list[str]:
        raw = (FIXTURES / f"claude_code_1713_two_bg_agents_{name}.txt").read_text(encoding="utf-8")
        screen = pyte.Screen(185, 50)
        # capture-pane ends rows with a bare LF; replay as CRLF like fifo_reader.
        pyte.Stream(screen).feed(raw.replace("\n", "\r\n"))
        return list(screen.display)

    def _launched(self, *names: str) -> list[str]:
        rows = ["  earlier history line"] * 6 + [""]
        for name in names:
            rows += [f'● Agent "{name}" launched', ""]
        return rows

    def test_wait_line_with_reply_and_summary_below_is_completed(self):
        """The stale frame from the report: wait line, then the agent's
        finished line, the reply and a completion summary below it."""
        conversation = self._launched("Review the deploy step") + [
            "● The review is running in the background; I will report back when it finishes.",
            "",
            "✻ Waiting for 1 background agent to finish",
            "",
            '● Agent "Review the deploy step" finished · 1m 33s',
            "",
            "● The review came back clean: the deploy step is idempotent and the rollback path was",
            "  exercised. Nothing else is pending on my side.",
            "",
            "✻ Sautéed for 1m 55s · done 3:52 PM",
            " " * (self.COLS - 40) + "✔ Update installed · /restart to apply",
        ]
        screen = self._frame(
            conversation,
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 4 agents",
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.COMPLETED

    def test_live_wait_line_below_reply_is_processing(self):
        conversation = self._launched("Review the deploy step") + [
            "● The review is running in the background; I will report back when it finishes.",
            "",
            "✻ Waiting for 1 background agent to finish",
        ]
        screen = self._frame(
            conversation,
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 1 agent",
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    def test_newer_wait_line_below_finished_agent_is_processing(self):
        """Only the LAST wait line counts. A finished agent and a reply sit
        below the first wait line, but a later wait line has nothing below it.
        2.1.348 does print a later wait line as a turn's closing row (see the
        both_finished capture), though not in the shape used here."""
        conversation = self._launched("Review A", "Review B") + [
            "● Both reviews are running in the background.",
            "",
            "✻ Waiting for 2 background agents to finish",
            "",
            '● Agent "Review A" finished · 1m 2s',
            "",
            "● Review A came back clean. Still waiting on Review B.",
            "",
            "✻ Waiting for 1 background agent to finish",
        ]
        screen = self._frame(
            conversation,
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 1 agent",
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    def test_summary_only_below_wait_line_is_completed(self):
        """Review F1: an end-of-turn summary alone below the wait line (no ●
        row) clears it. Isolates the NEW_TUI_BOX_SUMMARY_PATTERN arm."""
        conversation = self._launched("Review the deploy step") + [
            "✻ Waiting for 1 background agent to finish",
            "",
            "✻ Worked for 9s",
        ]
        screen = self._frame(
            conversation,
            "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED

    def test_real_two_agents_both_running_is_processing(self):
        """Real 2.1.348 frame: both agents running. The agent panel's
        "● main" row below the box matches EXTRACTION_RESPONSE_PATTERN, so
        the wait line must not be checked against rows below the box."""
        screen = self._capture("both_running")
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING

    def test_real_one_of_two_agents_finished_is_processing(self):
        """Real 2.1.348 frame: agent A finished, agent B still runs. No new
        wait line: the reply and "● Agent … finished" sit below "Waiting for 2
        background agents"; only the agent panel shows B is still running."""
        screen = self._capture("one_finished_one_running")
        assert any("Waiting for 2 background agents" in row for row in screen)
        assert not any("Waiting for 1 background agent" in row for row in screen)
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING

    def test_real_turn_ended_with_agent_still_running_is_processing(self):
        """Real 2.1.348 frame: a turn ended with "✻ Worked for 2m 10s · done"
        while agent B (waiting on its own shell) is still in the agent panel."""
        screen = self._capture("turn_ended_one_running")
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING

    def test_real_two_agents_both_finished_is_completed(self):
        """Real 2.1.348 frame after both agents finished: the panel is gone,
        and the last wait line has "● Agent … finished" below it."""
        screen = self._capture("both_finished")
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED

    def test_effort_footer_below_box_does_not_clear_live_wait_line(self):
        """The own-line effort footer "● high · /effort" renders below the
        box, after the wait line; it is not a response and must not clear it."""
        conversation = self._launched("Review the deploy step") + [
            "● The review is running in the background.",
            "",
            "✻ Waiting for 1 background agent to finish",
        ]
        screen = self._frame(conversation, "● high · /effort")
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING

    def test_response_glyph_row_below_box_does_not_clear_live_wait_line(self):
        """Review F3: a row below the box that EXTRACTION_RESPONSE_PATTERN
        matches (the agent panel's "● main" row) must not clear a live wait
        line. Only rows up to the box top are checked."""
        conversation = self._launched("Review the deploy step") + [
            "● The review is running in the background.",
            "",
            "✻ Waiting for 1 background agent to finish",
        ]
        screen = self._frame(conversation, "  ● main")
        assert EXTRACTION_RESPONSE_PATTERN.match(screen[-1])
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING


class TestWaitUntilInputReady:
    """Settle-check gate: 'box rendered' is not 'box accepting input'.

    The gate requires the rendered pane to be stable across two consecutive
    captures AND still showing the input box before the first paste is sent.
    """

    BOX = "─" * 40 + "\n> \n" + "─" * 40

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_ready_when_pane_stable_with_box(self, mock_tmux):
        mock_tmux.get_history.side_effect = [self.BOX, self.BOX]
        provider = ClaudeCodeProvider("t1", "sess", "win")
        assert await provider.wait_until_input_ready(timeout=3.0) is True
        assert mock_tmux.get_history.call_count == 2

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_waits_out_still_painting_pane(self, mock_tmux):
        # Startup content still changing between captures (banner, tips, MCP
        # status lines) — exactly the window where Ink drops keystrokes. The
        # gate must NOT pass until two identical box-bearing captures.
        mock_tmux.get_history.side_effect = [
            "Welcome to Claude Code",
            "Welcome to Claude Code\ntips...",
            self.BOX,
            self.BOX,
        ]
        provider = ClaudeCodeProvider("t2", "sess", "win")
        assert await provider.wait_until_input_ready(timeout=5.0) is True
        assert mock_tmux.get_history.call_count == 4

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_stable_pane_without_box_does_not_pass(self, mock_tmux):
        # A stable pane that never shows the input box (e.g. stuck on an
        # error screen) must time out with False, not report ready.
        mock_tmux.get_history.return_value = "some stable non-box content"
        provider = ClaudeCodeProvider("t3", "sess", "win")
        assert await provider.wait_until_input_ready(timeout=1.2) is False

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.backends.registry._backend")
    async def test_capture_failure_returns_false_not_raise(self, mock_tmux):
        # Backend hiccups must never fail initialization via the gate.
        mock_tmux.get_history.side_effect = RuntimeError("pane gone")
        provider = ClaudeCodeProvider("t4", "sess", "win")
        assert await provider.wait_until_input_ready(timeout=2.0) is False

    @pytest.mark.asyncio
    async def test_base_provider_default_is_immediate_true(self):
        # Non-TUI providers keep the old behavior: no extra gate.
        from cli_agent_orchestrator.providers.base import BaseProvider

        provider = ClaudeCodeProvider("t5", "sess", "win")
        assert await BaseProvider.wait_until_input_ready(provider) is True


class TestBlocksOrchestratedInputWhileWaitingUserAnswer:
    """PR #539 review (call-me-ram, gutosantos82), BLOCKING: initialize() now
    succeeds (WAITING_USER_ANSWER) on a recognized startup choice-prompt instead
    of timing out. Without opting in here, send_input's orchestrated-input guard
    (services/terminal_service.py) never fires for claude_code, so a deferred-init
    assign/handoff would paste the task straight into the live Ink Select widget
    and auto-confirm whichever option is highlighted -- exactly what issue #538
    says was deliberately rejected. Same opt-in pattern as antigravity_cli/hermes.
    """

    def test_blocks_orchestrated_input_while_waiting_user_answer(self):
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.blocks_orchestrated_input_while_waiting_user_answer is True


class TestClaudeCodeTurnEndGate:
    """GH #865: a dispatched turn is finished only when the end-of-turn summary is
    the newest line above the input box.

    The newest TUI draws no spinner while response text streams. A settled
    mid-answer frame is therefore "boxed ❯ + response text above it", which the
    detectors read as COMPLETED (a ⏺/● still on screen) or IDLE (every marker
    scrolled off). Both verdicts end ``run_step``/``handoff`` and tear the worker
    down mid-answer. The ``claude_code_865_*`` fixtures are real
    ``tmux capture-pane -p`` frames (180x50) from Claude Code 2.1.288, scrubbed.
    """

    FIXTURES = Path(__file__).parent / "fixtures"

    @classmethod
    def _frame(cls, name: str) -> list:
        return (
            (cls.FIXTURES / f"claude_code_865_{name}.txt").read_text(encoding="utf-8").split("\n")
        )

    @staticmethod
    def _dispatched(mock_backend) -> ClaudeCodeProvider:
        """A provider that has had one task sent to it (what every run-step/handoff
        worker looks like after ``send_input``). The snapshot history is empty so the
        paste-echo tail-hash guard cannot be the reason a frame reads PROCESSING."""
        mock_backend.get_native_status.return_value = None
        mock_backend.supports_event_inbox.return_value = False
        mock_backend.get_history.return_value = ""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider.mark_input_received()
        return provider

    @staticmethod
    def _both(provider: ClaudeCodeProvider, lines: list) -> tuple:
        """(rendered-screen verdict, raw-stream verdict) for one frame. While the
        cached status is PROCESSING the run-step wait re-reads the raw window with
        the pyte path off and the composite with it on, so both must agree."""
        return (
            provider.get_status_from_screen(lines),
            provider.get_status("\n".join(lines)),
        )

    # --- real frames -------------------------------------------------------

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_streaming_with_markers_on_screen_is_processing(self, mock_backend):
        """Mid-answer, ⏺ BEGIN and the PREVIOUS turn's summary still on screen,
        no spinner. Read COMPLETED before the fix. The old summary sits above the
        new prompt echo, not directly above the box, so it does not count."""
        provider = self._dispatched(mock_backend)
        frame = self._frame("streaming_markers_visible")
        assert self._both(provider, frame) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_streaming_with_markers_scrolled_off_is_processing(self, mock_backend):
        """Mid-answer, every ⏺ scrolled off the top: only list text above the box.
        Read IDLE before the fix, which ``_wait_for_completion`` accepts as done
        after three polls once it has seen PROCESSING."""
        provider = self._dispatched(mock_backend)
        frame = self._frame("streaming_markers_scrolled_off")
        assert self._both(provider, frame) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_stop_hooks_spinner_is_processing(self, mock_backend):
        """The spinner returns for the Stop hooks at the end of the answer."""
        provider = self._dispatched(mock_backend)
        frame = self._frame("stop_hooks_spinner")
        assert self._both(provider, frame) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_turn_ended_summary_above_box_is_completed(self, mock_backend):
        """'✻ Baked for 12s · done 12:27 PM' painted directly above the box."""
        provider = self._dispatched(mock_backend)
        frame = self._frame("turn_ended")
        assert self._both(provider, frame) == (TerminalStatus.COMPLETED, TerminalStatus.COMPLETED)

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_short_turn_summary_above_blank_rows_is_completed(self, mock_backend):
        """A one-word reply: the TUI pins the box to the bottom and leaves ~30
        empty rows between the summary and the box. The walk must skip them."""
        provider = self._dispatched(mock_backend)
        frame = self._frame("short_turn_ended")
        assert self._both(provider, frame) == (TerminalStatus.COMPLETED, TerminalStatus.COMPLETED)

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_api_retry_notice_above_box_is_processing(self, mock_backend):
        """'✻ Connection refused … · Retrying in 14s · attempt 6/10' above the box,
        no spinner, no summary: the turn is still running. Read IDLE before the fix."""
        provider = self._dispatched(mock_backend)
        frame = self._frame("api_retry")
        assert self._both(provider, frame) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    def test_startup_frame_before_any_dispatch_is_idle(self):
        """Pre-dispatch the gate is inert: the settled startup frame still reads
        IDLE so ``initialize()`` and the readiness wait are unchanged."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        frame = self._frame("startup_idle")
        assert provider.get_status_from_screen(frame) == TerminalStatus.IDLE

    def test_streaming_frame_before_any_dispatch_keeps_legacy_verdict(self):
        """Documents the boundary: with no dispatch recorded, the mid-answer frame
        keeps its pre-fix COMPLETED reading. The gate keys off ``_task_dispatched``."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        frame = self._frame("streaming_markers_visible")
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    # --- shape of the summary line ----------------------------------------

    @staticmethod
    def _boxed(*above: str) -> str:
        rail = "─" * 40
        return "\n".join(above) + "\n" + rail + "\n❯ \n" + rail + "\n"

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_interim_summary_followed_by_new_marker_is_processing(self, mock_backend):
        """Claude prints interim summaries mid-turn ('✻ Pondered for 8s') and keeps
        working; the newer ● line below it means the turn has not ended."""
        provider = self._dispatched(mock_backend)
        output = self._boxed("● Looking into it", "✻ Pondered for 8s", "● Calling cao-mcp-server")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_markdown_bullet_with_for_is_not_a_summary(self, mock_backend):
        """A streamed '* … for …' bullet directly above the box must not count:
        the · and * glyphs only qualify with a full 'for Ns' duration."""
        provider = self._dispatched(mock_backend)
        output = self._boxed("● Options:", "* Use Redis for caching")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_summary_on_dot_glyph_with_duration_is_completed(self, mock_backend):
        """The TUI cycles the glyph; a summary that lands on · still ends the turn."""
        provider = self._dispatched(mock_backend)
        output = self._boxed("● def greet(name):", "· Worked for 3s")
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_summary_above_tip_and_effort_footer_is_completed(self, mock_backend):
        """Chrome between the summary and the box (⎿ tip, own-line effort footer,
        tmux hint) is skipped by the walk."""
        provider = self._dispatched(mock_backend)
        output = self._boxed(
            "● done",
            "✻ Worked for 4s · done 12:26 PM",
            "  ⎿  Tip: Use git worktrees to run multiple Claude sessions in parallel.",
            "● high · /effort",
            "            tmux detected · scroll with PgUp/PgDn · or add 'set -g mouse on' to ~/.tmux.conf",
        )
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    # --- grace valve --------------------------------------------------------

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_unchanged_frame_without_summary_falls_back_after_grace(self, mock_backend):
        """An end state the gate does not know (here an operator's '/compact', which
        paints no summary) is PROCESSING while the frame keeps changing and for
        TURN_END_GRACE_S after it stops, then falls back to the legacy verdict."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        frame = self._boxed(
            "● PONG",
            "✻ Brewed for 4s · done 12:32 PM",
            "❯ /compact",
            "  ⎿  Compacted (ctrl+o to see full summary)",
        ).split("\n")

        assert self._both(provider, frame) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)
        clock["now"] += TURN_END_GRACE_S - 0.1
        assert self._both(provider, frame) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)
        clock["now"] += 0.2
        assert self._both(provider, frame) == (TerminalStatus.COMPLETED, TerminalStatus.COMPLETED)

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_frame_change_restarts_grace(self, mock_backend):
        """A streaming answer repaints sub-second; each repaint is a new frame with
        a fresh clock, so the valve never fires while output is still arriving."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        for i in range(5):
            frame = self._boxed("⏺ BEGIN", *[f"  {n} element" for n in range(1, i + 2)]).split("\n")
            assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING
            clock["now"] += TURN_END_GRACE_S - 1.0

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_new_dispatch_resets_grace(self, mock_backend):
        """A new send starts a new turn: the previous gated frame's clock is dropped."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        frame = self._boxed("⏺ partial answer").split("\n")
        assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING
        clock["now"] += TURN_END_GRACE_S - 1.0
        provider.mark_input_received()
        clock["now"] += 2.0
        assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_alternating_composite_and_capture_views_fall_back_after_grace(self, mock_backend):
        """With pyte on, the "screen" detector is fed by two views of the same pane:
        the 400x200 composite (the per-poll re-check) and the 50-row capture-pane
        read (the #558 stale re-check, every 3 s). A no-summary end state under a
        long answer with paragraph spacing shows fewer non-blank rows above the box
        in the short view than in the tall one. With a single last-frame clock
        keyed on more rows than the short view holds, each alternation restarts
        the clock and the valve never fires."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]

        body = ["⏺ Here is the answer"]
        for i in range(60):
            body += [f"  paragraph {i} of the answer", ""]
        body += ["❯ /compact", "  ⎿  Compacted (ctrl+o to see full summary)"]
        full = self._boxed(*body).split("\n")
        composite, capture = full[-200:], full[-50:]
        assert (
            len([ln for ln in capture if ln.strip()])
            < 40
            < len([ln for ln in composite if ln.strip()])
        )

        fell_back_at = None
        for t in range(1, 61):
            clock["now"] = 1000.0 + t
            verdicts = [provider.get_status_from_screen(composite)]
            if t % 3 == 0:
                verdicts.append(provider.get_status_from_screen(capture))
            if any(v != TerminalStatus.PROCESSING for v in verdicts):
                fell_back_at = t
                break
        assert fell_back_at is not None, "valve never fired: the two views reset each other's clock"
        assert TURN_END_GRACE_S <= fell_back_at <= TURN_END_GRACE_S + 3

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_views_that_disagree_on_a_stale_row_still_fall_back(self, mock_backend):
        """The composite can keep a row the real pane has cleared (recorded live:
        the slash-command hint and the hook spinner of a `/compact` sent through
        run_step), so the two views disagree on the newest rows, not just on how
        many they hold. Each view's frame is stable, so each must age on its own
        clock; a single last-frame clock that the views restart in turn never
        reaches the grace period while a waiter polls every second."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]

        pane = ["❯ /compact", "  ⎿  Not enough messages to compact."]
        capture = self._boxed(*pane).split("\n")
        composite = self._boxed(
            *pane, "  ❯ /compact        Free up context by summarizing the conversation so far"
        ).split("\n")
        assert capture != composite

        fell_back_at = None
        for t in range(1, 61):
            clock["now"] = 1000.0 + t
            verdicts = [provider.get_status_from_screen(composite)]
            if t % 3 == 0:
                verdicts.append(provider.get_status_from_screen(capture))
            if any(v != TerminalStatus.PROCESSING for v in verdicts):
                fell_back_at = t
                break
        assert fell_back_at is not None, "valve never fired: the two views reset each other's clock"
        assert TURN_END_GRACE_S <= fell_back_at <= TURN_END_GRACE_S + 3

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_streaming_frames_never_age(self, mock_backend):
        """A streaming answer produces a new frame on every repaint. Frames are
        remembered per path, so an old one must be evicted before it can come
        back and read as aged; here every frame is new for well over the grace
        period and the valve never fires."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        body = ["⏺ BEGIN"]
        for t in range(1, int(TURN_END_GRACE_S) * 3):
            clock["now"] = 1000.0 + t
            body.append(f"  {t} element")
            frame = self._boxed(*body).split("\n")
            assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING

    def test_claude_opts_into_screen_status_poll(self):
        """The poll re-check must read Claude from the composite: the raw rolling
        window never holds this TUI's input box mid-turn."""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        assert provider.supports_screen_detection is True
        assert provider.status_recheck_uses_screen is True


class TestClaudeCodeReducedMotionSpinner:
    """GH #908: with prefersReducedMotion the spinner glyph is a static "●".

    "●" is also the response marker, so before the fix both status paths read
    the live spinner as a finished response and returned COMPLETED about 2s
    after the task was sent, which made handoff tear the worker down.
    """

    BOX = "─" * 60

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def _screen(self, line):
        return ["❯ review the diff", line, self.BOX, "❯ ", self.BOX, "  ? for shortcuts"]

    @pytest.mark.parametrize(
        "line",
        [
            "● Leavening… (running UserPromptSubmit hook)",
            "● Sublimating… (12s · ↓ 300 tokens · esc to interrupt)",
            # The in-progress task's activeForm replaces the verb.
            "● Running the test suite… (12s · ↓ 300 tokens)",
            # Default verbs with "-" or "'".
            "● Dilly-dallying… (12s · ↓ 300 tokens)",
            "● Beboppin'… (thinking)",
            # A multi-word spinnerVerbs entry, past a minute.
            "● Reticulating splines… (1m 3s · ↑ 1.2k tokens)",
            # Before the elapsed time shows, and a hook suffix with its own "…".
            "● Leavening… (↓ 40 tokens · thought for 2s)",
            "● Leavening… (thought for 2s)",
            "● Leavening… (running stop hooks… 1/3)",
            # The status a teammate's spinner shows.
            "● Leavening… (esc to interrupt reviewer)",
        ],
    )
    def test_reduced_motion_spinner_is_processing(self, line):
        screen = self._screen(line)
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    def test_styled_reduced_motion_spinner_is_processing_on_raw_path(self):
        output = "\n".join(
            self._screen("\x1b[2m●\x1b[0m Leavening… (running UserPromptSubmit hook)")
        )
        assert self._p().get_status(output) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize(
        "line",
        [
            # A response that opens with a gerund and an ellipsis, no "(".
            "● Analyzing… the diff is fine, approved.",
            # The MCP tool-call line: its parentheses hold no spinner status.
            "● Calling cao-mcp-server… (ctrl+o to expand)",
            "● Fixed the flaky test… (see the notes below)",
            "● Done. Approved.",
        ],
    )
    def test_response_marker_lines_stay_completed(self, line):
        screen = self._screen(line)
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.COMPLETED

    def test_reduced_motion_spinner_after_interim_summary_is_processing(self):
        """Mirrors test_live_spinner_after_interim_summary_in_tail_is_processing."""
        box = "─" * 30
        output = (
            "● Working on the report…\n"
            "● Misting… (10s · ↑ 12 tokens)\n" + box + "\n✻ Pondered for 8s\n"
            "● Churning… (2s · ↑ 4 tokens)\n❯ \n"
        )
        assert self._p().get_status(output) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize(
        "line",
        [
            "● Leavening… (running UserPromptSubmit hook)",
            "● Running the test suite… (12s · ↓ 300 tokens)",
            "● Dilly-dallying… (12s · ↓ 300 tokens)",
        ],
    )
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_static_reduced_motion_spinner_outlasts_turn_end_grace(self, mock_backend, line):
        """After a dispatch, the turn-end gate holds a frame with no summary at
        PROCESSING for TURN_END_GRACE_S and then gives the legacy verdict. A hook
        spinner does not repaint, so without its own match the "●" frame read
        COMPLETED once the grace ran out, while the same frame with "✻" stays
        PROCESSING."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        mock_backend.get_native_status.return_value = None
        mock_backend.supports_event_inbox.return_value = False
        mock_backend.get_history.return_value = ""
        provider = self._p()
        provider.mark_input_received()
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        screen = self._screen(line)

        for _ in range(2):
            assert provider.get_status_from_screen(screen) == TerminalStatus.PROCESSING
            assert provider.get_status("\n".join(screen)) == TerminalStatus.PROCESSING
            clock["now"] += TURN_END_GRACE_S + 1


class TestClaudeCodeReducedMotionFinishedResponse:
    """GH #974 (follow-up to #908 / #956): a FINISHED response whose first line
    ends in a duration or token parenthetical is the same text as a live
    reduced-motion spinner row, so REDUCED_MOTION_SPINNER_PATTERN matches it on
    purpose (#956: any message, anchored on the status in the parentheses, so a
    custom ``spinnerVerbs`` entry or a task row in another language stays
    PROCESSING). What tells the two apart is POSITION: the spinner is always the
    newest conversation row above the input box, while a finished response has
    the end-of-turn summary under it. The raw path's input-box walk already
    looked only there; ``get_status_from_screen`` scanned the bottom 25 rows for
    ANY match, so the settled row pinned PROCESSING for good and
    ``_wait_for_completion`` saw neither COMPLETED nor IDLE until its timeout.
    """

    BOX = "─" * 60
    SUMMARY = "✻ Worked for 3m 12s"

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def _screen(self, *lines):
        return [
            "❯ review the diff",
            *lines,
            self.BOX,
            "❯ ",
            self.BOX,
            "  ? for shortcuts",
        ]

    FINISHED_RESPONSE_LINES = [
        # A finished response that happens to report its own elapsed time.
        "● Done. The fix is in place… (3m 12s)",
        "● Approved the plan… (↓ 1.2k tokens)",
        "● Ran the suite… (12s)",
        "● Rebased onto main… (2 files, 1.2k tokens)",
        "● Handed the work back… (thinking it through below)",
        # Past tense with the exact spinner status shape.
        "● Thought about it… (esc to interrupt)",
        # Opens with a gerund, so no word rule could reject it either.
        "● Refactoring complete… (3m 12s)",
    ]

    @pytest.mark.parametrize("line", FINISHED_RESPONSE_LINES)
    def test_finished_response_with_summary_below_is_completed(self, line):
        """The finished turn's end-of-turn summary is the newest row above the
        box, so the response row above it is history on both paths."""
        screen = self._screen(line, "  The patch is in src/app.py.", "", self.SUMMARY)
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("line", FINISHED_RESPONSE_LINES)
    def test_finished_response_does_not_pin_the_screen_path_processing(self, line):
        """The screen path used to scan every bottom row, so the settled response
        row stayed matched for the rest of the session: a permanent PROCESSING,
        not a one-poll blip. Chrome between the summary and the box is skipped."""
        screen = self._screen(line, "", self.SUMMARY, "⎿ Tip: press ctrl+o to expand")
        for _ in range(3):
            assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED

    def test_finished_response_with_only_chrome_below_is_still_a_spinner_row(self):
        """Chrome is not conversation: a "●" row with nothing but "⎿ Tip" under it
        is still the newest conversation row, so it keeps the #908 reading."""
        screen = self._screen(
            "● Sublimating… (12s · ↓ 300 tokens)", "⎿ Tip: press ctrl+o to expand"
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize(
        "line",
        [
            # Every shape the #908 repro table lists must still read PROCESSING.
            "● Leavening… (running UserPromptSubmit hook)",
            "● Sublimating… (12s · ↓ 300 tokens · esc to interrupt)",
            "● Running the test suite… (12s · ↓ 300 tokens)",
            "● Dilly-dallying… (12s · ↓ 300 tokens)",
            "● Beboppin'… (thinking)",
            "● Beboppin’… (thinking)",
            "● Reticulating splines… (1m 3s · ↑ 1.2k tokens)",
            "● Leavening… (↓ 40 tokens · thought for 2s)",
            "● Leavening… (thought for 2s)",
            "● Leavening… (running stop hooks… 1/3)",
            "● Leavening… (esc to interrupt reviewer)",
        ],
    )
    def test_every_908_spinner_shape_stays_processing(self, line):
        screen = self._screen(line)
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    # #956's case, which a first-word rule reopened (PR #975 review, P2-1): the
    # message before the ellipsis is NOT a property of the spinner row. The
    # ``spinnerVerbs`` setting accepts any string, the hook spinner shows the
    # verb the hook was interrupted on, and a task row is in whatever language
    # the task is in. None of these ends in "ing".
    NON_GERUND_SPINNER_LINES = [
        "● Hmm… (running PreToolUse hook)",
        "● Work in progress… (12s · ↓ 300 tokens)",
        "● Fix the login bug… (12s · ↓ 300 tokens)",
        "● Ejecutando las pruebas… (12s · ↓ 300 tokens)",
        "● 2/3 tests fixed… (12s · ↓ 300 tokens)",
    ]

    @pytest.mark.parametrize("line", NON_GERUND_SPINNER_LINES)
    def test_non_gerund_spinner_message_is_processing(self, line):
        screen = self._screen(line)
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize("line", NON_GERUND_SPINNER_LINES)
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_non_gerund_spinner_message_outlasts_turn_end_grace(self, mock_backend, line):
        """Same setup as test_static_reduced_motion_spinner_outlasts_turn_end_grace:
        a static "●" row does not repaint, so once the grace runs out only this
        pattern keeps the frame at PROCESSING. With a first-word rule the custom
        verb fell through and read COMPLETED, and handoff tore the worker down."""
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        mock_backend.get_native_status.return_value = None
        mock_backend.supports_event_inbox.return_value = False
        mock_backend.get_history.return_value = ""
        provider = self._p()
        provider.mark_input_received()
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        screen = self._screen(line)

        for _ in range(2):
            assert provider.get_status_from_screen(screen) == TerminalStatus.PROCESSING
            assert provider.get_status("\n".join(screen)) == TerminalStatus.PROCESSING
            clock["now"] += TURN_END_GRACE_S + 1

    def test_live_spinner_below_a_finished_response_still_wins(self):
        """A new turn started under the old response: PROCESSING, not COMPLETED."""
        screen = self._screen(
            "● Done. The fix is in place… (3m 12s)",
            "● Sublimating… (4s · ↓ 12 tokens)",
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    def test_animated_spinner_above_a_settled_row_is_history_on_the_screen_path(self):
        """The scope applies to the animated glyphs too: a spinner row that the
        composite still holds above newer output is not the live spinner."""
        screen = self._screen(
            "✢ Sublimating… (4s · ↓ 12 tokens)",
            "● Done. The fix is in place.",
            "",
            self.SUMMARY,
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED

    def test_spinner_without_a_box_is_still_processing_on_the_screen_path(self):
        """No box on screen (launch, a full-screen dialog): nothing has settled,
        so the whole bottom region is scanned as before."""
        screen = ["● Sublimating… (4s · ↓ 12 tokens)", "", "  some other row"]
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize(
        "line",
        [
            "● Done. The fix is in place… (3m 12s)",
            "● Approved the plan… (↓ 1.2k tokens)",
            "● Refactoring complete… (3m 12s)",
            "● Nothing left to do… (12s)",
        ],
    )
    @pytest.mark.xfail(
        reason="Known limitation (GH #974 residual): a single settled '●' row with "
        "a status-shaped parenthetical DIRECTLY above the box, with no end-of-turn "
        "summary under it, is byte-for-byte a live reduced-motion spinner with a "
        "non-gerund message (#908). Position cannot separate them and a word rule "
        "must not (PR #975 review, P2-1), so this frame reads PROCESSING, the "
        "direction #908 chose. There is no live capture of a finished turn that "
        "paints no summary; one is needed before a rule is chosen for this case.",
        strict=True,
    )
    def test_settled_status_row_alone_above_the_box_is_indistinguishable(self, line):
        screen = self._screen(line)
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.COMPLETED

    def test_hyphen_and_contraction_verbs_match_on_the_animated_glyph_too(self):
        """The widened verb class fixes NEW_TUI_BOX_SPINNER_PATTERN, which had the
        "\\w*ing" gap for the default verbs carrying "-"/"'". "·" and "*" are
        spinner frames as well as bullets, so they count too."""
        for line in (
            "✢ Dilly-dallying… (12s)",
            "✻ Beboppin'… (12s)",
            "· Dilly-dallying… (12s · ↓ 300 tokens)",
            "* Beboppin’… (thinking)",
            "✢ Compacting conversation…",
        ):
            assert NEW_TUI_BOX_SPINNER_PATTERN.search(line), line
        # Still rejects a response bullet / the version footer above the box.
        for line in ("* Remember to deploy…", "· latest: 2.1.0 — run /update…"):
            assert not NEW_TUI_BOX_SPINNER_PATTERN.search(line), line

    # PR #975 review, P3-1: a hyphenated -ing compound is ordinary prose, and a
    # settled bullet that opens with one and ends in an ellipsis must not read
    # as a spinner. The default verbs run straight into the ellipsis; prose
    # does not.
    HYPHENATED_PROSE_BULLETS = [
        "* Long-running jobs now stop after 30 minutes…",
        "* Self-hosting is supported, see the docs…",
        "· Re-running the failed tests is the next step…",
        "* Rockin' the new layout is optional…",
    ]

    @pytest.mark.parametrize("line", HYPHENATED_PROSE_BULLETS)
    def test_hyphenated_prose_bullet_is_not_a_spinner(self, line):
        assert not NEW_TUI_BOX_SPINNER_PATTERN.search(line), line

    @pytest.mark.parametrize("line", HYPHENATED_PROSE_BULLETS)
    def test_hyphenated_prose_bullet_reads_completed_on_both_paths(self, line):
        """Directly above the box (no summary painted) and in the finished-turn
        frame; the first is where only the pattern can reject it."""
        for screen in (
            self._screen("● Notes:", line),
            self._screen("● Summary:", line, "  and the rest of the answer.", "", self.SUMMARY),
        ):
            for _ in range(3):
                assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED
                assert self._p().get_status("\n".join(screen)) == TerminalStatus.COMPLETED


class TestClaudeCodeStatusAreaRows:
    """PR #975 review (haofeif), P2-1: the TUI draws its STATUS AREA — the task
    list (up to five rows, only the first starting with ⎿) and queued-message
    rows (indented "❯ …") — BETWEEN the live spinner and the input box. The
    #974 position rule tested only the newest conversation row above the box,
    so any status-area row under the spinner hid it: the screen path read
    COMPLETED (or IDLE) mid-turn — the #908 harm — and the raw input-box walk
    had the same newest-row limit. Status-area rows are not conversation; the
    shared walker must skip them on the way up to the spinner.

    Frames from the review: Claude Code 2.1.119 (anthropics/claude-code#52688)
    and the older layout in anthropics/claude-code#10174, confirmed against a
    live 2.1.308 capture (test/providers/fixtures, COMPOSER_FIXTURES.md).
    """

    BOX = "─" * 60
    SPINNER = "✻ Building configmgr with ibm-clang64… ({t} · ↑ 4.0k tokens · thought for 8s)"
    TASKS_5 = [
        "  ⎿  ✔ Fetch + checkout feature branch on z/OS",
        "     ◼ Run build_cmgr_clang.sh zos on z/OS",
        "     ◻ Functional test configmgr on z/OS",
        "     ◻ Fix em-dash chars in source comments",
        "     ◻ Verify binary parity after the refactor",
    ]
    QUEUED_3 = [
        "  ❯ /effort",
        "  ❯ rerun the suite when done",
        "  ❯ post the summary to the channel",
    ]

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def _screen(self, *lines):
        return [
            "❯ review the diff",
            *lines,
            self.BOX,
            "❯ ",
            self.BOX,
            "  esc to interrupt · ctrl+t to hide tasks",
        ]

    @staticmethod
    def _dispatched(mock_backend) -> ClaudeCodeProvider:
        mock_backend.get_native_status.return_value = None
        mock_backend.supports_event_inbox.return_value = False
        mock_backend.get_history.return_value = ""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        provider.mark_input_received()
        return provider

    # (a) Task list under the spinner, no recorded dispatch (a human-typed pane,
    # or a provider re-created from the DB after a server restart).
    def test_spinner_above_task_list_is_processing(self):
        screen = self._screen(self.SPINNER.format(t="1m 22s"), *self.TASKS_5[:4])
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    # (b) The exact rows of the 2.1.119 frame (anthropics/claude-code#52688).
    # The queued-message placeholder renders INSIDE the input box, so this is
    # a screen-path frame as pasted; no separate empty-❯ box follows.
    FRAME_2_1_119 = [
        "✻ Building configmgr with ibm-clang64… (1m 22s · ↑ 4.0k tokens · thought for 8s)",
        "  ⎿  ✔ Fetch + checkout feature branch on z/OS",
        "     ◼ Run build_cmgr_clang.sh zos on z/OS",
        "     ◻ Functional test configmgr on z/OS",
        "     ◻ Fix em-dash chars in source comments",
        "",
        "  ❯ /effort",
        "────────",
        "❯ Press up to edit queued messages",
        "────────",
        "  esc to interrupt · ctrl+t to hide tasks",
    ]

    def test_2_1_119_frame_is_processing_on_the_screen_path(self):
        assert self._p().get_status_from_screen(self.FRAME_2_1_119) == TerminalStatus.PROCESSING

    # (c)/(d) Eight-plus rows under a ticking spinner, with a dispatch: the
    # turn gate's frame is the newest 8 rows above the box, so the tick never
    # changes it, and after TURN_END_GRACE_S the gate fell back to the legacy
    # verdict — COMPLETED mid-turn. Polls are 16 s apart, past the grace.
    def _ticking_frames(self, spinner_fmt):
        for t in ("1m 22s", "1m 38s", "1m 54s"):
            yield self._screen(
                "● Starting the refactor now.",
                spinner_fmt.format(t=t),
                *self.TASKS_5,
                *self.QUEUED_3,
            )

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_ticking_spinner_above_eight_status_rows_outlasts_the_grace(self, mock_backend):
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        for screen in self._ticking_frames(self.SPINNER):
            assert provider.get_status_from_screen(screen) == TerminalStatus.PROCESSING
            assert provider.get_status("\n".join(screen)) == TerminalStatus.PROCESSING
            clock["now"] += TURN_END_GRACE_S + 1

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_ticking_reduced_motion_spinner_above_eight_status_rows_outlasts_the_grace(
        self, mock_backend
    ):
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        provider = self._dispatched(mock_backend)
        clock = {"now": 1000.0}
        provider._turn_gate_clock = lambda: clock["now"]
        for screen in self._ticking_frames("● Dilly-dallying… ({t} · ↓ 300 tokens)"):
            assert provider.get_status_from_screen(screen) == TerminalStatus.PROCESSING
            assert provider.get_status("\n".join(screen)) == TerminalStatus.PROCESSING
            clock["now"] += TURN_END_GRACE_S + 1

    # (e) The older layout (anthropics/claude-code#10174): a todo list of 8
    # checkbox rows under the spinner, no dispatch. No ● row is on screen, so
    # the legacy verdict was IDLE, not even COMPLETED.
    def test_older_todo_layout_with_eight_rows_is_processing(self):
        screen = self._screen(
            "* Forging… (2m 14s · ↑ 1.1k tokens)",
            "  ⎿  ☒ Define the data model",
            *[f"     ☐ Step {n} of the refactor" for n in range(2, 9)],
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    # (f) Two task rows; (g) a single queued row.
    def test_spinner_above_two_task_rows_is_processing(self):
        screen = self._screen(self.SPINNER.format(t="12s"), *self.TASKS_5[:2])
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    def test_spinner_above_one_queued_row_is_processing(self):
        screen = self._screen(self.SPINNER.format(t="12s"), self.QUEUED_3[0])
        assert self._p().get_status_from_screen(screen) == TerminalStatus.PROCESSING
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.PROCESSING

    # Control: the #974 frame. A finished response with the end-of-turn summary
    # under it stays COMPLETED — status-area skipping must not resurrect it,
    # even with stale task rows between the summary and the box.
    def test_finished_turn_with_stale_task_rows_stays_completed(self):
        screen = self._screen(
            "● Done. The fix is in place… (3m 12s)",
            "  The patch is in src/app.py.",
            "",
            "✻ Worked for 3m 12s",
            *self.TASKS_5[:1],
            "     ◻ Run the tests",
        )
        assert self._p().get_status_from_screen(screen) == TerminalStatus.COMPLETED
        assert self._p().get_status("\n".join(screen)) == TerminalStatus.COMPLETED

    # Same control with a dispatch recorded: the turn gate must not hold a
    # finished turn open either (the summary is the newest conversation row, so
    # the gate clears instead of waiting out TURN_END_GRACE_S).
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_finished_turn_with_stale_task_rows_stays_completed_after_dispatch(self, mock_backend):
        provider = self._dispatched(mock_backend)
        screen = self._screen(
            "● Done. The fix is in place… (3m 12s)",
            "  The patch is in src/app.py.",
            "",
            "✻ Worked for 3m 12s",
            *self.TASKS_5[:1],
            "     ◻ Run the tests",
        )
        assert provider.get_status_from_screen(screen) == TerminalStatus.COMPLETED
        assert provider.get_status("\n".join(screen)) == TerminalStatus.COMPLETED


class TestWrappedChromeContinuationRows:
    """PR #975 review (haofeif), P2-2: a chrome row's WRAPPED CONTINUATION is
    not conversation either.

    "  ⎿  Tip: …" puts its text at column 5. When the line is wider than the
    pane, the TUI indents the rest to that column and does NOT repeat ⎿, so
    NEW_TUI_BOX_CHROME_PATTERN does not match the continuation and the walker
    stopped on it — never testing the spinner directly above. Both live
    2.1.308 captures (80 columns) wrap their tip row exactly this way, so the
    screen path read COMPLETED in the middle of a turn whenever no dispatch was
    recorded: the #908 harm, and a regression from main, which scanned the whole
    bottom region for the spinner.

    The one ambiguity: an indented row that follows a ⎿ row is that line's wrap,
    but the same indentation under a ● row is a response's indented code block,
    which IS conversation. The two render identically; only what sits above
    them tells them apart, which is why the walker carries the row as a
    candidate rather than deciding on the row alone. The two
    ``test_indented_*`` cases below pin one side each.
    """

    BOX = "─" * 60
    SPINNER = "✻ Skedaddling… ({t} · ↓ 778 tokens)"
    WRAPPED_TIP = [
        "  ⎿  Tip: /loop runs any prompt on a recurring schedule. Great for",
        "     monitoring deploys, babysitting PRs, or polling status.",
    ]

    def _p(self):
        return ClaudeCodeProvider("test123", "test-session", "window-0")

    def _screen(self, *lines):
        return [
            "❯ review the diff",
            *lines,
            self.BOX,
            "❯ ",
            self.BOX,
            "  esc to interrupt · ctrl+t to hide tasks",
        ]

    def _both(self, lines):
        return (
            self._p().get_status_from_screen(lines),
            self._p().get_status("\n".join(lines)),
        )

    # The captured shape: the live spinner, then a tip that wraps onto one more
    # row. Read COMPLETED on the screen path before the fix.
    def test_spinner_above_wrapped_tip_is_processing(self):
        screen = self._screen(self.SPINNER.format(t="41s"), *self.WRAPPED_TIP)
        assert self._both(screen) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    # A narrower pane wraps the tip onto two more rows: the walk has to clear
    # every continuation, not just the one directly under the ⎿ row.
    def test_spinner_above_tip_wrapped_to_three_rows_is_processing(self):
        screen = self._screen(
            self.SPINNER.format(t="41s"),
            "  ⎿  Tip: /loop runs any prompt on a recurring schedule. Great for",
            "     monitoring deploys, babysitting PRs, or polling the status of",
            "     a long build.",
        )
        assert self._both(screen) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    # The reduced-motion spinner (GH #974's own frame) above a wrapped tip.
    def test_reduced_motion_spinner_above_wrapped_tip_is_processing(self):
        screen = self._screen("● Dilly-dallying… (2m 4s · ↓ 300 tokens)", *self.WRAPPED_TIP)
        assert self._both(screen) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    # A ⎿ tool row wraps the same way ("  ⎿  $ sleep 60 (27s)" + its hint row);
    # both live captures carry it.
    def test_spinner_above_wrapped_tool_row_is_processing(self):
        screen = self._screen(
            self.SPINNER.format(t="41s"),
            "  ⎿  $ sleep 60 (27s)",
            "     (ctrl+b ctrl+b (twice) to run in background)",
        )
        assert self._both(screen) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    # A wrapped tip under the live spinner AND the status area under both: the
    # skip set and the candidate rule have to compose.
    def test_spinner_above_wrapped_tip_and_queued_row_is_processing(self):
        screen = self._screen(self.SPINNER.format(t="41s"), *self.WRAPPED_TIP, "  ❯ /effort")
        assert self._both(screen) == (TerminalStatus.PROCESSING, TerminalStatus.PROCESSING)

    # Ambiguity, side A: indentation under a ⎿ row is that line's wrap, so the
    # summary above stays the newest conversation row and the turn is done.
    def test_indented_row_under_chrome_is_the_chrome_rows_wrap(self):
        screen = self._screen("✻ Worked for 3m 12s", *self.WRAPPED_TIP)
        assert self._both(screen) == (TerminalStatus.COMPLETED, TerminalStatus.COMPLETED)

    # Ambiguity, side B: the same indentation under a ● row is a response's
    # code block, which IS conversation — it stays the newest conversation row,
    # so the summary further up does NOT end the turn. (Unchanged by the fix.)
    def test_indented_row_under_a_response_is_conversation(self):
        from cli_agent_orchestrator.providers.claude_code import TURN_END_GRACE_S

        rows = [
            "✻ Worked for 1m 4s",
            "",
            "● Here is the patch:",
            "",
            "      def retry(fn):",
            "          return fn()",
        ]
        assert ClaudeCodeProvider._newest_conversation_row(rows) == "          return fn()"
        # Not the summary ⇒ a dispatched turn is still in flight until the grace.
        with patch("cli_agent_orchestrator.backends.registry._backend") as mock_backend:
            mock_backend.get_native_status.return_value = None
            mock_backend.supports_event_inbox.return_value = False
            mock_backend.get_history.return_value = ""
            provider = ClaudeCodeProvider("test123", "test-session", "window-0")
            provider.mark_input_received()
            clock = {"now": 1000.0}
            provider._turn_gate_clock = lambda: clock["now"]
            screen = self._screen(*rows)
            assert provider.get_status_from_screen(screen) == TerminalStatus.PROCESSING
            clock["now"] += TURN_END_GRACE_S + 1
            assert provider.get_status_from_screen(screen) == TerminalStatus.COMPLETED

    # A finished turn whose code block sits ABOVE the summary: the summary is
    # still the newest conversation row, so nothing is held open.
    def test_finished_turn_with_a_code_block_above_the_summary_is_completed(self):
        screen = self._screen(
            "● Here is the patch:",
            "",
            "      def retry(fn):",
            "          return fn()",
            "",
            "✻ Worked for 3m 12s",
        )
        assert self._both(screen) == (TerminalStatus.COMPLETED, TerminalStatus.COMPLETED)

    # Body prose renders at column 2, not 5, so a plain wrapped sentence under a
    # ● row is never mistaken for chrome.
    def test_response_body_prose_is_still_conversation(self):
        rows = ["● Done. The fix is in place.", "  The patch is in src/app.py."]
        assert ClaudeCodeProvider._newest_conversation_row(rows) == "  The patch is in src/app.py."


class TestLiveCaptureFixtures:
    """The three live Claude Code 2.1.308 captures from PR #975, driven through
    both detector paths. They were added at 5174d687 as documentation only, so
    CI never saw that their wrapped "⎿ Tip:" row hid the live spinner (P2-2).
    A capture in the tree that no test loads cannot catch a regression.

    Frames are real ``tmux capture-pane -p`` reads at 80x45; see
    ``test/providers/fixtures/COMPOSER_FIXTURES.md``.
    """

    FIXTURES = Path(__file__).parent / "fixtures"

    @classmethod
    def _frame(cls, name: str) -> list:
        return (
            (cls.FIXTURES / f"claude_code_974_{name}.txt").read_text(encoding="utf-8").split("\n")
        )

    @staticmethod
    def _provider(mock_backend, *, dispatched: bool) -> ClaudeCodeProvider:
        mock_backend.get_native_status.return_value = None
        mock_backend.supports_event_inbox.return_value = False
        mock_backend.get_history.return_value = ""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        if dispatched:
            provider.mark_input_received()
        return provider

    # Mid-turn, no recorded dispatch (a pane a person typed into, or a provider
    # re-created from the DB after a server restart): the screen path must read
    # the live spinner through the wrapped tip row under it.
    #
    # The RAW path reads COMPLETED on these two frames on main and at the head
    # alike, and this PR does not change that: NEW_TUI_BOX_PATTERN needs an
    # empty ❯ row, and the "❯ Press up to edit queued messages" placeholder
    # fills it, so the raw walk never finds the box. Asserted as-is rather than
    # skipped so the gap is recorded; accepting the placeholder is a follow-up
    # (PR #975 review, Notes).
    @pytest.mark.parametrize("name", ["queued_rows_mid_turn", "tool_row_queued_spinner"])
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_mid_turn_capture_is_processing_on_the_screen_path(self, mock_backend, name):
        frame = self._frame(name)
        assert (
            self._provider(mock_backend, dispatched=False).get_status_from_screen(frame)
            == TerminalStatus.PROCESSING
        )
        assert (
            self._provider(mock_backend, dispatched=False).get_status("\n".join(frame))
            == TerminalStatus.COMPLETED
        )

    # Same frames with a dispatch recorded: the turn gate already held these
    # PROCESSING (the spinner's elapsed time is inside the gate frame), and it
    # must keep doing so.
    @pytest.mark.parametrize("name", ["queued_rows_mid_turn", "tool_row_queued_spinner"])
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_mid_turn_capture_is_processing_after_a_dispatch(self, mock_backend, name):
        frame = self._frame(name)
        assert (
            self._provider(mock_backend, dispatched=True).get_status_from_screen(frame)
            == TerminalStatus.PROCESSING
        )

    # The finished turn: the end-of-turn summary is the newest conversation row
    # above the now-empty box, so both paths read COMPLETED either way. This is
    # the control that the P2-2 skipping does not resurrect a done turn.
    @pytest.mark.parametrize("dispatched", [False, True])
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_turn_ended_capture_is_completed(self, mock_backend, dispatched):
        frame = self._frame("turn_ended_queued_in_transcript")
        assert (
            self._provider(mock_backend, dispatched=dispatched).get_status_from_screen(frame)
            == TerminalStatus.COMPLETED
        )
        assert (
            self._provider(mock_backend, dispatched=dispatched).get_status("\n".join(frame))
            == TerminalStatus.COMPLETED
        )


class TestClaudeCode310PermissionFooterFixtures:
    """Real ``tmux capture-pane -p -J`` frames from Claude Code 2.1.310 under
    ``--permission-mode default``, where Bash ("Do you want to proceed?") and
    Write ("Do you want to create hello.txt?") permission dialogs render the
    footer ``Esc to cancel · Tab to amend`` instead of ``↑/↓ to navigate`` or
    ``Enter to confirm ·``.
    """

    FIXTURES = Path(__file__).parent / "fixtures"

    @classmethod
    def _frame(cls, name: str) -> list:
        return (
            (cls.FIXTURES / f"claude_code_310_{name}.txt").read_text(encoding="utf-8").split("\n")
        )

    @staticmethod
    def _provider(mock_backend, *, dispatched: bool) -> ClaudeCodeProvider:
        mock_backend.get_native_status.return_value = None
        mock_backend.supports_event_inbox.return_value = False
        mock_backend.get_history.return_value = ""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        if dispatched:
            provider.mark_input_received()
        return provider

    @pytest.mark.parametrize("name", ["bash_permission_prompt", "write_permission_prompt"])
    @pytest.mark.parametrize("dispatched", [False, True])
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_permission_prompt_is_waiting_user_answer_on_raw_path(
        self, mock_backend, name, dispatched
    ):
        frame = self._frame(name)
        assert (
            self._provider(mock_backend, dispatched=dispatched).get_status("\n".join(frame))
            == TerminalStatus.WAITING_USER_ANSWER
        )

    @pytest.mark.parametrize("name", ["bash_permission_prompt", "write_permission_prompt"])
    @pytest.mark.parametrize("dispatched", [False, True])
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_permission_prompt_is_waiting_user_answer_on_screen_path(
        self, mock_backend, name, dispatched
    ):
        frame = self._frame(name)
        assert (
            self._provider(mock_backend, dispatched=dispatched).get_status_from_screen(frame)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_permission_idle_after_is_completed(self, mock_backend):
        frame = self._frame("permission_idle_after")
        provider = self._provider(mock_backend, dispatched=False)
        assert provider.get_status("\n".join(frame)) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_prose_containing_permission_words_does_not_false_match(self, mock_backend):
        """Completed agent prose mentioning the prompt question or individual
        footer phrases without the ``·`` chrome separator must not false-match
        as WAITING_USER_ANSWER even when landing inside the bottom window.
        """
        prose_frame = [
            "❯ Explain the permission prompt options",
            "",
            "⏺ When Claude asks Do you want to proceed? or Do you want to create hello.txt?,",
            "  you can press Esc to cancel the dialog or press Tab to amend the command.",
            "────────────────────────────────────────────────────────",
            "❯ ",
            "────────────────────────────────────────────────────────",
            "  ⏸ manual mode on",
        ]
        provider = self._provider(mock_backend, dispatched=False)
        assert provider.get_status("\n".join(prose_frame)) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen(prose_frame) == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_footer_phrases_split_across_lines_do_not_false_match(self, mock_backend):
        """Prose that wraps between ``Esc to cancel`` and ``· Tab to amend`` must
        not match: the real footer is one line, so the arm allows only ``[ \\t]``
        around the ``·``, never a newline.
        """
        prose_frame = [
            "⏺ The 2.1.310 permission footer reads Esc to cancel",
            "· Tab to amend, all on one line.",
            "────────────────────────────────────────────────────────",
            "❯ ",
            "────────────────────────────────────────────────────────",
            "  ⏸ manual mode on",
        ]
        provider = self._provider(mock_backend, dispatched=False)
        assert provider.get_status("\n".join(prose_frame)) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen(prose_frame) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("name", ["bash_permission_prompt", "write_permission_prompt"])
    def test_handoff_approval_classifies_310_permission_prompts(self, name):
        from cli_agent_orchestrator.services.agui.handoff_approval import classify_reason

        raw_prompt = "\n".join(self._frame(name))
        assert classify_reason("claude_code", raw_prompt) == "claude-code:permission_request"


class TestClaudeCode896HerdrDialogFixtures:
    """Real ``herdr pane read --source recent --lines 50 --format text`` frames
    from Claude Code 2.1.330 (#896), run through the two tmux status paths.

    They are escape-free rendered screens, which is what both paths are written
    for. Two pages were not recognised by either path before #896's follow-up:
    the multi-question AskUserQuestion footer ``Enter to select · Tab/Arrow keys
    to navigate · Esc to cancel`` and the footerless "Review your answers" page.
    Both now are, on both paths, because the footer arm lives in the shared
    ``WAITING_USER_ANSWER_PATTERN`` and the review page is one helper both call.

    Plan approval is still recognised by the raw path only: the screen path has
    no plan-approval branch (#405). That gap is older than these fixtures and is
    pinned here, not changed.
    """

    FIXTURES = Path(__file__).parent / "fixtures"
    DIALOGS = [
        "single_question",
        "preview",
        "two_question_page1",
        "two_question_page2",
        "review_page",
        "named_session_single",
        "named_session_focus_type_something",
        "named_session_focus_chat",
        "named_session_typed_in_other",
        "named_session_preview",
        "named_session_two_question_preview_page1",
        "named_session_two_question_preview_page2",
        "review_page_named_session",
    ]
    READY = {
        "idle": TerminalStatus.IDLE,
        "finished_turn": TerminalStatus.COMPLETED,
        "named_session_idle": TerminalStatus.COMPLETED,
    }

    @classmethod
    def _frame(cls, name: str) -> list:
        return (
            (cls.FIXTURES / f"claude_code_896_herdr_{name}.txt")
            .read_text(encoding="utf-8")
            .split("\n")
        )

    @staticmethod
    def _provider(mock_backend, *, dispatched: bool = False) -> ClaudeCodeProvider:
        mock_backend.get_native_status.return_value = None
        mock_backend.supports_event_inbox.return_value = False
        mock_backend.get_history.return_value = ""
        provider = ClaudeCodeProvider("test123", "test-session", "window-0")
        if dispatched:
            provider.mark_input_received()
        return provider

    @pytest.mark.parametrize("name", DIALOGS + ["plan_approval"])
    @pytest.mark.parametrize("dispatched", [False, True])
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_dialog_is_waiting_user_answer_on_raw_path(self, mock_backend, name, dispatched):
        frame = self._frame(name)
        assert (
            self._provider(mock_backend, dispatched=dispatched).get_status("\n".join(frame))
            == TerminalStatus.WAITING_USER_ANSWER
        )

    @pytest.mark.parametrize("name", DIALOGS)
    @pytest.mark.parametrize("dispatched", [False, True])
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_dialog_is_waiting_user_answer_on_screen_path(self, mock_backend, name, dispatched):
        frame = self._frame(name)
        assert (
            self._provider(mock_backend, dispatched=dispatched).get_status_from_screen(frame)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_plan_approval_is_unknown_on_screen_path(self, mock_backend):
        """Pre-existing gap (#405), pinned so a change to it is a decision."""
        frame = self._frame("plan_approval")
        assert self._provider(mock_backend).get_status_from_screen(frame) == TerminalStatus.UNKNOWN

    @pytest.mark.parametrize("name", sorted(READY))
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_ready_pane_is_unchanged_on_both_paths(self, mock_backend, name):
        frame = self._frame(name)
        provider = self._provider(mock_backend)
        assert provider.get_status("\n".join(frame)) == self.READY[name]
        assert provider.get_status_from_screen(frame) == self.READY[name]

    @pytest.mark.parametrize(
        "footer",
        [
            "Enter to select · Tab/Arrow keys to navigate · Esc to cancel",
            # Not captured here: the other navigate hints herdr's Claude Code
            # manifest (2026.10.11.1, live_blocked_form) pairs with "enter to select".
            "Enter to select · Arrow keys to navigate · Esc to cancel",
            "Enter to select · arrows to navigate · Esc to cancel",
            "Enter to select · ↑↓ to navigate · Esc to cancel",
        ],
    )
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_select_and_navigate_hints_paired_on_one_line_are_a_footer(self, mock_backend, footer):
        frame = self._frame("two_question_page1")
        captured = "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"
        assert frame.count(captured) == 1
        frame = [footer if row == captured else row for row in frame]
        provider = self._provider(mock_backend)
        assert provider.get_status("\n".join(frame)) == TerminalStatus.WAITING_USER_ANSWER
        assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.parametrize(
        "reply",
        [
            ["● Use Tab/Arrow keys to navigate between the questions."],
            ["● Press Enter to select, then use the arrow keys to navigate."],
            # The pairing split over two rows: a real footer is one row.
            [
                "● The footer reads Enter to select ·",
                "  Tab/Arrow keys to navigate · Esc to cancel",
            ],
            ["● Review your answers", "  1. Submit answers", "  2. Cancel"],
            [
                "● The last page reads:",
                "  Review your answers",
                "  ❯ 1. Submit answers",
                "    2. Cancel",
            ],
        ],
        ids=["keys-only", "no-separator", "split-rows", "no-cursor", "quoted-page"],
    )
    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_new_wording_in_a_reply_above_the_input_box_is_completed(self, mock_backend, reply):
        frame = self._frame("finished_turn")
        top_rail = max(i for i, row in enumerate(frame) if row.startswith("────")) - 2
        assert frame[top_rail + 1].startswith("❯")
        frame = frame[:top_rail] + reply + frame[top_rail:]
        provider = self._provider(mock_backend)
        assert provider.get_status("\n".join(frame)) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.backends.registry._backend")
    def test_answered_review_page_left_in_the_transcript_is_completed(self, mock_backend):
        """The page, then the reply that followed it: the screen has moved on."""
        frame = self._frame("review_page")
        while frame and not frame[-1].strip():
            frame.pop()
        frame += [
            "",
            "● Color: Red, Size: Small.",
            "",
            "✻ Sautéed for 3s · done 10:38 PM",
            "",
            "─" * 119,
            "❯ ",
            "─" * 119,
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
        ]
        provider = self._provider(mock_backend)
        assert provider.get_status("\n".join(frame)) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
