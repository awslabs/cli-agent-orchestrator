"""Unit tests for Kiro CLI provider."""

import re
import textwrap
from pathlib import Path
from typing import Optional
from unittest.mock import Mock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.kiro_cli import (
    TUI_CREDITS_PATTERN,
    TUI_CREDITS_ROW_PATTERN,
    KiroCliProvider,
)
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError

# Test fixtures directory
FIXTURES_DIR = Path(__file__).parent / "fixtures"


def load_fixture(filename: str) -> str:
    """Load a fixture file and return its contents."""
    with open(FIXTURES_DIR / filename, "r") as f:
        return f.read()


# Real active trust-all-tools consent dialog (body + '❯ No, exit' + footer),
# used to satisfy the provider's verify-before-answer check.
_TRUST_DIALOG_PANE = load_fixture("kiro_trust_all_tools_dialog_active.txt")

# Real kiro-cli 2.25 idle capture whose TUI header names the launched agent
# ("developer · auto · ◔ 11% · auth ok"): the screen a correct launch shows when
# initialize() checks the agent identity (#1074).
_DEVELOPER_SCREEN = load_fixture("kiro_cli_tui_2_25_idle_output.txt")


def _screens(pane: str, screen: str = _DEVELOPER_SCREEN):
    """get_history side effect: ``screen`` for the identity check's viewport read
    (visible_only=True), ``pane`` for every other read (the consent-dialog check)."""
    return lambda *args, **kwargs: screen if kwargs.get("visible_only") else pane


class TestKiroCliProviderInitialization:
    """Test Kiro CLI provider initialization."""

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_success(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """Test successful initialization."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = _DEVELOPER_SCREEN
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        result = await provider.initialize()

        assert result is True
        mock_wait_shell.assert_called_once()
        mock_tmux.return_value.send_keys.assert_called_once_with(
            "test-session",
            "window-0",
            "kiro-cli chat --agent-engine v2 --trust-all-tools --agent developer",
        )
        mock_wait_status.assert_called_once()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_shell_timeout(self, mock_tmux, mock_wait_shell):
        """Test initialization with shell timeout."""
        mock_wait_shell.return_value = False

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(TimeoutError, match="Shell initialization timed out"):
            await provider.initialize()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_kiro_cli_timeout(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """Initialization fails outright when the agent prompt never appears.

        There is no --legacy-ui retry to attempt: that flag conflicts with
        --agent-engine=v2 and its bare form selects the v1 engine, which serves
        no MCP tools, so a "successful" retry would yield an agent that cannot
        orchestrate. One launch, one verdict.
        """
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = False
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(TimeoutError, match="timed out waiting for the agent prompt"):
            await provider.initialize()

        # Exactly one launch — no /exit, no second attempt.
        assert mock_tmux.return_value.send_keys.call_count == 1

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_never_retries_with_legacy_ui(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """A startup timeout must NOT be retried with --legacy-ui.

        This replaces the old legacy-UI fallback. Retrying with --legacy-ui is
        actively harmful now: kiro-cli rejects it alongside --agent-engine=v2,
        and bare --legacy-ui drops to the v1 engine where the model is served no
        MCP tools — converting a loud timeout into an agent that looks healthy
        and silently cannot assign/handoff/report_outcome.
        """
        mock_wait_shell.return_value = True
        # Even if a second attempt WOULD have succeeded, none may be made.
        mock_wait_status.side_effect = [False, True]
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(TimeoutError, match="timed out waiting for the agent prompt"):
            await provider.initialize()

        calls = mock_tmux.return_value.send_keys.call_args_list
        assert len(calls) == 1
        assert calls[0].args == (
            "test-session",
            "window-0",
            "kiro-cli chat --agent-engine v2 --trust-all-tools --agent developer",
        )
        assert not any("--legacy-ui" in str(c.args) for c in calls)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_yolo_launches_without_legacy_ui(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """--yolo must launch with --trust-all-tools and NO --legacy-ui.

        The startup consent dialog that --legacy-ui used to suppress is
        auto-answered after launch instead (see
        _wait_ready_accepting_trust_dialog), so the flag is no longer needed —
        and must not be used, because it would select the MCP-less v1 engine.
        """
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = _DEVELOPER_SCREEN
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider(
            "test1234", "test-session", "window-0", "developer", allowed_tools=["*"]
        )
        await provider.initialize()

        mock_tmux.return_value.send_keys.assert_called_once_with(
            "test-session",
            "window-0",
            "kiro-cli chat --agent-engine v2 --trust-all-tools --agent developer",
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_passes_profile_model(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """profile.model must be forwarded to kiro-cli via --model."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = _DEVELOPER_SCREEN
        profile = Mock()
        profile.model = "claude-opus-4-6"
        mock_load_profile.return_value = profile

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        await provider.initialize()

        mock_tmux.return_value.send_keys.assert_called_once_with(
            "test-session",
            "window-0",
            "kiro-cli chat --agent-engine v2 --trust-all-tools "
            "--model claude-opus-4-6 --agent developer",
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    def test_get_profile_model_explicit_override_wins_over_profile_model(self, mock_load_profile):
        profile = Mock()
        profile.model = "claude-opus-4-6"
        mock_load_profile.return_value = profile

        provider = KiroCliProvider(
            "test1234", "test-session", "window-0", "developer", model="fable-5"
        )

        assert provider._get_profile_model() == "fable-5"

    def test_get_profile_model_explicit_override_applies_without_loading_profile(self):
        """An explicit override short-circuits before even attempting to
        load the CAO agent profile from disk."""
        provider = KiroCliProvider(
            "test1234", "test-session", "window-0", "developer", model="fable-5"
        )

        with patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile") as mock_load:
            result = provider._get_profile_model()

        assert result == "fable-5"
        mock_load.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_yolo_and_model_combine(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """--yolo + profile.model: --trust-all-tools + --model, all in one launch."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = _DEVELOPER_SCREEN
        profile = Mock()
        profile.model = "claude-opus-4.6"
        mock_load_profile.return_value = profile

        provider = KiroCliProvider(
            "test1234", "test-session", "window-0", "developer", allowed_tools=["*"]
        )
        await provider.initialize()

        mock_tmux.return_value.send_keys.assert_called_once_with(
            "test-session",
            "window-0",
            "kiro-cli chat --agent-engine v2 --trust-all-tools "
            "--model claude-opus-4.6 --agent developer",
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_yolo_no_fallback_on_timeout(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """Yolo timeout raises immediately — no second attempt.

        Prevents the old double-timeout behavior (TUI timeout → legacy fallback →
        legacy timeout) which added ~30 seconds before returning the 500 to the
        caller, and avoids a legacy retry that would land on the MCP-less v1
        engine.
        """
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = False
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider(
            "test1234", "test-session", "window-0", "developer", allowed_tools=["*"]
        )

        with pytest.raises(TimeoutError, match="timed out waiting for the agent prompt"):
            await provider.initialize()

        # Only one launch attempt — no /exit, no second launch.
        assert mock_tmux.return_value.send_keys.call_count == 1

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_non_yolo_timeout_does_not_retry_and_keeps_model(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile
    ):
        """Non-yolo TUI timeout raises; the single launch still carries --model."""
        mock_wait_shell.return_value = True
        mock_wait_status.side_effect = [False, True]
        profile = Mock()
        profile.model = "claude-opus-4.6"
        mock_load_profile.return_value = profile

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(TimeoutError, match="timed out waiting for the agent prompt"):
            await provider.initialize()

        calls = mock_tmux.return_value.send_keys.call_args_list
        assert len(calls) == 1
        assert calls[0].args == (
            "test-session",
            "window-0",
            "kiro-cli chat --agent-engine v2 --trust-all-tools "
            "--model claude-opus-4.6 --agent developer",
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor")
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_answers_trust_all_tools_dialog(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile, mock_status_monitor
    ):
        """--trust-all-tools startup dialog is auto-answered with 'Yes, I accept'.

        kiro-cli >= 2.1 shows a consent dialog before the chat prompt. The
        provider must detect WAITING_USER_ANSWER, send Down+Enter (select the
        one-line-down 'Yes, I accept' option, NOT 'Yes, and don't ask again'),
        then wait again for the prompt — without falling back to --legacy-ui.
        """
        mock_wait_shell.return_value = True
        # First wait resolves to WAITING_USER_ANSWER (dialog up); second wait
        # (after we answer) resolves to the prompt.
        mock_wait_status.side_effect = [True, True]
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        # The dialog must be VERIFIED from pane content before answering.
        mock_tmux.return_value.get_history.side_effect = _screens(_TRUST_DIALOG_PANE)
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        result = await provider.initialize()

        assert result is True
        # Exactly one launch — the dialog is answered in place, no /exit + relaunch.
        assert mock_tmux.return_value.send_keys.call_count == 1
        # "Yes, I accept" = one Down then Enter (two special keys total).
        special_keys = [c.args[2] for c in mock_tmux.return_value.send_special_key.call_args_list]
        assert special_keys == ["Down", "Enter"]
        # The PROCESSING latch must be armed before answering the dialog.
        mock_status_monitor.notify_input_sent.assert_called_with("test1234")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("width", [130, 80])
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_wrapped_trust_dialog_is_verified(
        self, mock_tmux, mock_wait_status, mock_status_monitor, width
    ):
        pane = load_fixture("kiro_trust_all_tools_dialog_wrapped.txt")
        if width == 80:
            pane = "\n".join(
                (
                    textwrap.fill(line, width=80, subsequent_indent=" ", break_long_words=False)
                    if line.lstrip().startswith(("In this mode,", "This mode is", "By proceeding,"))
                    else line
                )
                for line in pane.splitlines()
            )
        mock_wait_status.side_effect = [True, True]
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        mock_tmux.return_value.get_history.side_effect = _screens(pane)
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        assert await provider._wait_ready_accepting_trust_dialog() is True
        assert [
            call.args[2] for call in mock_tmux.return_value.send_special_key.call_args_list
        ] == ["Down", "Enter"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "variation",
        [
            "another_selector",
            "footer_between_body_and_cursor",
            "missing_cursor",
            "distant_body",
            "stale_consent_no_footer_10",
            "stale_consent_no_footer_20",
            "stale_consent_no_footer_30",
            "quoted_cursor",
            "cursor_above_body",
        ],
    )
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_old_consent_above_current_selector_is_not_answered(
        self, mock_tmux, mock_wait_status, mock_status_monitor, variation
    ):
        pane = load_fixture("kiro_trust_all_tools_dialog_active.txt")
        if variation == "another_selector":
            pane += (
                "\nUpdate available!\n❯ Update now\n  Later\n"
                "esc to cancel · ↑↓ to navigate · ↵ to select\n"
            )
        elif variation == "footer_between_body_and_cursor":
            pane += (
                "\nUpdate available!\n❯ No, exit\n  Later\n"
                "esc to cancel · ↑↓ to navigate · ↵ to select\n"
            )
        elif variation == "missing_cursor":
            pane = pane.replace("❯ No, exit", "  No, exit")
        elif variation.startswith("stale_consent_no_footer_"):
            filler_count = int(variation.rsplit("_", 1)[-1])
            pane = (
                "Warning: Kiro is running in trust all tools mode\n"
                "❯ No, exit\n"
                + "filler\n" * filler_count
                + "Update available!\n❯ Update now\n  Later\n"
                "esc to cancel · ↑↓ to navigate · ↵ to select\n"
            )
        elif variation == "quoted_cursor":
            pane = (
                "Warning: Kiro is running in trust all tools mode\n"
                "Update available!\n❯ Update now\n  Later\n"
                "agent said: Kiro is running in trust all tools mode, pick '❯ No, exit'\n"
                "esc to cancel · ↑↓ to navigate · ↵ to select\n"
            )
        elif variation == "cursor_above_body":
            pane = (
                "❯ No, exit\nWarning: Kiro is running in trust all tools mode\n"
                "  No, exit\n  Yes, I accept\n"
                "esc to cancel · ↑↓ to navigate · ↵ to select\n"
            )
        else:
            pane = pane.replace(
                "esc to cancel · ↑↓ to navigate · ↵ to select",
                "\n" * 45 + "esc to cancel · ↑↓ to navigate · ↵ to select",
            )
        mock_wait_status.return_value = True
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        mock_tmux.return_value.get_history.return_value = pane
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        assert await provider._wait_ready_accepting_trust_dialog() is False
        mock_tmux.return_value.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor")
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_waiting_but_not_consent_dialog_fails_closed(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile, mock_status_monitor
    ):
        """A non-consent selector reported as WAITING_USER_ANSWER is NOT answered.

        WAITING_USER_ANSWER is classified from kiro's generic list-selector
        chrome, so any other startup selector (update/login/onboarding) would
        share it. The pane content lacks the consent body + '❯ No, exit', so the
        provider must send no keys and fall into the timeout/fallback path.
        """
        mock_wait_shell.return_value = True
        # WAITING on first wait; the --legacy-ui fallback then times out too.
        mock_wait_status.side_effect = [True, False]
        mock_status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        mock_tmux.return_value.get_history.return_value = (
            "Update available! 2.16 -> 2.17\n❯ 1. Update now\n  2. Later\n"
            "esc to cancel · ↑↓ to navigate · ↵ to select\n"
        )
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        with pytest.raises(TimeoutError):
            await provider.initialize()

        # The unverified selector must never receive dialog keystrokes.
        mock_tmux.return_value.send_special_key.assert_not_called()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor")
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_dialog_answered_but_prompt_times_out_raises(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile, mock_status_monitor
    ):
        """Answering the dialog but never reaching the prompt is a hard failure.

        First wait → WAITING (verified, answered); the post-accept wait times
        out. There is no --legacy-ui relaunch to try, so this raises rather than
        silently landing on the MCP-less v1 engine.
        """
        mock_wait_shell.return_value = True
        # main: WAITING (answered) → post-accept times out. No third attempt.
        mock_wait_status.side_effect = [True, False, True]
        mock_status_monitor.get_status.side_effect = [
            TerminalStatus.WAITING_USER_ANSWER,
            TerminalStatus.IDLE,
        ]
        mock_tmux.return_value.get_history.return_value = _TRUST_DIALOG_PANE
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(TimeoutError, match="timed out waiting for the agent prompt"):
            await provider.initialize()

        # Dialog was still answered (Down+Enter) before the timeout.
        special_keys = [c.args[2] for c in mock_tmux.return_value.send_special_key.call_args_list]
        assert special_keys[:2] == ["Down", "Enter"]
        commands = [c.args[2] for c in mock_tmux.return_value.send_keys.call_args_list]
        assert len(commands) == 1
        assert not any("--legacy-ui" in c for c in commands)

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.services.status_monitor.status_monitor")
    @patch("cli_agent_orchestrator.providers.kiro_cli.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    async def test_initialize_no_dialog_sends_no_special_keys(
        self, mock_tmux, mock_wait_status, mock_wait_shell, mock_load_profile, mock_status_monitor
    ):
        """When the terminal reaches IDLE directly, no dialog keys are sent."""
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_tmux.return_value.get_history.return_value = _DEVELOPER_SCREEN
        mock_status_monitor.get_status.return_value = TerminalStatus.IDLE
        mock_load_profile.side_effect = FileNotFoundError("no profile")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        result = await provider.initialize()

        assert result is True
        mock_tmux.return_value.send_special_key.assert_not_called()

    def test_initialization_with_different_agent_profiles(self):
        """Test initialization with various agent profile names."""
        test_profiles = ["developer", "code-reviewer", "test_agent", "agent123"]

        for profile in test_profiles:
            provider = KiroCliProvider("test1234", "test-session", "window-0", profile)
            assert provider._agent_profile == profile
            # Verify dynamic prompt pattern includes the profile
            assert re.escape(profile) in provider._idle_prompt_pattern


_LAUNCH_COMMAND = "kiro-cli chat --agent-engine v2 --trust-all-tools --agent developer"


# kiro-cli 2.32.0's fallback notice for this launch: the requested agent was not loaded.
_FALLBACK_NOTICE_ROW = '● agent "developer" not found, using "kiro_default"'


def _launch_screen(header: str, notice: Optional[str] = None) -> str:
    """A screen in the layout measured on kiro-cli 2.32.0 after a ``--agent developer``
    launch. The echoed command names the requested agent; ``notice`` adds a fallback
    notice row under it, as kiro-cli prints when an agent did not load."""
    rule = "─" * 60
    rows = [f"bash-3.2$ {_LAUNCH_COMMAND}"]
    if notice is not None:
        rows.append(notice)
    rows += [
        rule,
        " Trust All Tools active, confirmations are off · /quit to exit",
        rule,
    ]
    if header:
        rows.append(f"{header}                                  /private/tmp/repo")
    rows += ["", "›  ask a question or describe a task ↵"]
    return "\n".join(rows) + "\n"


class TestKiroCliAgentIdentityGuard:
    """#1074: initialize() refuses a pane running another agent, before any task.

    kiro-cli starts its built-in ``kiro_default`` (every built-in tool) when the
    requested agent cannot be loaded, and that agent reaches the same ready prompt.
    """

    @pytest.fixture
    def launch(self, monkeypatch):
        monkeypatch.setattr(
            "cli_agent_orchestrator.providers.kiro_cli.IDENTITY_HEADER_READ_INTERVAL_S", 0
        )
        with (
            patch("cli_agent_orchestrator.providers.kiro_cli.get_backend") as backend,
            patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell", return_value=True),
            patch("cli_agent_orchestrator.providers.kiro_cli.wait_until_status", return_value=True),
            patch(
                "cli_agent_orchestrator.providers.kiro_cli.load_agent_profile",
                side_effect=FileNotFoundError("no profile"),
            ),
            patch("cli_agent_orchestrator.services.status_monitor.status_monitor") as monitor,
        ):
            monitor.get_status.return_value = TerminalStatus.IDLE
            yield backend.return_value

    @staticmethod
    def _identity_reads(backend):
        return [
            c for c in backend.get_history.call_args_list if c.kwargs.get("visible_only") is True
        ]

    @pytest.mark.asyncio
    async def test_the_requested_agent_launches_exactly_as_before(self, launch):
        """Back-compat: a correctly installed agent gets the same one command and no keys."""
        launch.get_history.return_value = _launch_screen("developer · auto · ◔ 3% · auth ok")
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        assert await provider.initialize() is True

        launch.send_keys.assert_called_once_with("test-session", "window-0", _LAUNCH_COMMAND)
        launch.send_special_key.assert_not_called()
        reads = self._identity_reads(launch)
        assert len(reads) == 1
        assert reads[0].kwargs["strip_escapes"] is True
        assert provider._initialized is True
        # The evidence terminal_service records on the row (#1074).
        assert provider.identity_verified is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("running", ["kiro_default", "cao-null", "reviewer"])
    async def test_another_agent_is_refused_and_nothing_is_typed(self, launch, running):
        launch.get_history.return_value = _launch_screen(f"{running} · auto · ◔ 4% · Midway: 1h")
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(KiroAgentIdentityError) as excinfo:
            await provider.initialize()

        assert excinfo.value.kind == "identity_mismatch"
        assert excinfo.value.observed == running
        # The launch command is the only text the pane ever received.
        launch.send_keys.assert_called_once_with("test-session", "window-0", _LAUNCH_COMMAND)
        launch.send_special_key.assert_not_called()
        # A wrong header is final: it is not read again.
        assert len(self._identity_reads(launch)) == 1
        assert provider._initialized is False
        assert provider.identity_verified is False

    @pytest.mark.asyncio
    async def test_a_notice_for_the_requested_agent_refuses_under_its_header(self, launch):
        """Fail closed (#1167): kiro-cli said it did not load ``developer``, so a
        ``developer`` header beside that notice is not evidence that it runs."""
        launch.get_history.return_value = _launch_screen(
            "developer · auto · ◔ 3% · auth ok", notice=_FALLBACK_NOTICE_ROW
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(KiroAgentIdentityError) as excinfo:
            await provider.initialize()

        assert (excinfo.value.kind, excinfo.value.observed) == ("identity_mismatch", "kiro_default")
        launch.send_keys.assert_called_once_with("test-session", "window-0", _LAUNCH_COMMAND)
        launch.send_special_key.assert_not_called()
        assert provider._initialized is False
        assert provider.identity_verified is False

    @pytest.mark.asyncio
    async def test_a_notice_for_another_agent_leaves_the_header_to_decide(self, launch):
        """A notice naming a different agent does not refuse on its own (#1167)."""
        launch.get_history.return_value = _launch_screen(
            "developer · auto · ◔ 3% · auth ok",
            notice='● agent "reviewer" not found, using "kiro_default"',
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        assert await provider.initialize() is True
        assert provider.identity_verified is True

    @pytest.mark.asyncio
    async def test_a_screen_without_a_header_is_reread_then_refused(self, launch):
        from cli_agent_orchestrator.providers.kiro_cli import IDENTITY_HEADER_READS

        launch.get_history.return_value = _launch_screen("")
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(KiroAgentIdentityError) as excinfo:
            await provider.initialize()

        assert excinfo.value.kind == "header_not_found"
        assert len(self._identity_reads(launch)) == IDENTITY_HEADER_READS > 1
        launch.send_keys.assert_called_once()
        launch.send_special_key.assert_not_called()
        assert provider.identity_verified is False

    @pytest.mark.asyncio
    async def test_a_timeout_before_the_header_check_reports_no_evidence(self, launch):
        """Only the passed header check sets the evidence, not reaching any step."""
        launch.get_history.return_value = _launch_screen("developer · auto · ◔ 3% · auth ok")
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.identity_verified is False

        with (
            patch(
                "cli_agent_orchestrator.providers.kiro_cli.wait_until_status", return_value=False
            ),
            pytest.raises(TimeoutError),
        ):
            await provider.initialize()

        assert provider.identity_verified is False
        assert self._identity_reads(launch) == []

    @pytest.mark.asyncio
    async def test_a_header_drawn_after_the_prompt_is_accepted(self, launch):
        launch.get_history.side_effect = [
            _launch_screen(""),
            _launch_screen("developer · auto · ◔ 3% · auth ok"),
        ]
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        assert await provider.initialize() is True
        assert len(self._identity_reads(launch)) == 2
        assert provider.identity_verified is True

    @pytest.mark.asyncio
    async def test_unreadable_screens_fail_closed(self, launch):
        launch.get_history.side_effect = RuntimeError("capture failed")
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(KiroAgentIdentityError, match="identity not confirmed"):
            await provider.initialize()
        launch.send_keys.assert_called_once()

    @pytest.mark.asyncio
    async def test_the_consent_dialog_answer_is_the_only_input_before_a_refusal(self, launch):
        """The trust dialog's Down+Enter still happens; nothing follows a wrong header."""
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        status_monitor.get_status.return_value = TerminalStatus.WAITING_USER_ANSWER
        launch.get_history.side_effect = _screens(
            _TRUST_DIALOG_PANE, _launch_screen("kiro_default · auto · ◔ 4% · auth ok")
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(KiroAgentIdentityError):
            await provider.initialize()

        launch.send_keys.assert_called_once_with("test-session", "window-0", _LAUNCH_COMMAND)
        keys = [c.args[2] for c in launch.send_special_key.call_args_list]
        assert keys == ["Down", "Enter"]


class TestKiroCliProviderStatusDetection:
    """Test status detection logic."""

    def test_get_status_idle(self):
        """Test IDLE status detection."""
        output = load_fixture("kiro_cli_idle_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_completed(self):
        """Test COMPLETED status detection."""
        output = load_fixture("kiro_cli_completed_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_processing(self):
        """Test PROCESSING status detection."""
        output = load_fixture("kiro_cli_processing_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_get_status_waiting_user_answer(self):
        """Test WAITING_USER_ANSWER status detection."""
        output = load_fixture("kiro_cli_permission_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_trust_all_tools_dialog_active(self):
        """Trust-all-tools dialog at startup classifies WAITING_USER_ANSWER."""
        output = load_fixture("kiro_trust_all_tools_dialog_active.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_get_status_trust_all_tools_dialog_stale(self):
        """Stale trust-all-tools dialog with idle prompt does NOT classify WAITING."""
        output = load_fixture("kiro_trust_all_tools_dialog_stale.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_get_status_trust_all_tools_dialog_in_scrollback(self):
        """Trust-all-tools dialog far in scrollback does NOT classify WAITING."""
        output = load_fixture("kiro_trust_all_tools_dialog_in_scrollback.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_get_status_error(self):
        """Test ERROR status detection."""
        output = load_fixture("kiro_cli_error_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    def test_get_status_with_empty_output(self):
        """Test status detection with empty output -> UNKNOWN (no dispatch-timing guess)."""
        output = ""

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.UNKNOWN

    def test_status_processing_response_started_no_final_prompt(self):
        """Test status returns PROCESSING when response started but no final prompt."""
        # Response started (green arrow) but no idle prompt after it
        output = (
            "\x1b[36m[developer]\x1b[35m>\x1b[39m user question\n"
            "\x1b[38;5;10m> \x1b[39mPartial response being generated..."
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_status_completed_prompt_after_response(self):
        """Test status returns COMPLETED when prompt appears after response."""
        # Complete response with idle prompt after green arrow
        output = (
            "\x1b[36m[developer]\x1b[35m>\x1b[39m user question\n"
            "\x1b[38;5;10m> \x1b[39mComplete response here\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_extraction_succeeds_when_status_completed(self):
        """Test extraction succeeds when status is COMPLETED."""
        output = (
            "\x1b[36m[developer]\x1b[35m>\x1b[39m user question\n"
            "\x1b[38;5;10m> \x1b[39mComplete response here\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        # Verify status is COMPLETED
        status = provider.get_status(output)
        assert status == TerminalStatus.COMPLETED

        # Verify extraction succeeds
        message = provider.extract_last_message_from_script(output)
        assert "Complete response here" in message

    def test_multiple_prompts_in_buffer_edge_case(self):
        """Test with multiple prompts in buffer (edge case)."""
        # Multiple interactions in buffer - should use last response
        output = (
            "\x1b[36m[developer]\x1b[35m>\x1b[39m first question\n"
            "\x1b[38;5;10m> \x1b[39mFirst response\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m second question\n"
            "\x1b[38;5;10m> \x1b[39mSecond response\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

        # Verify extraction gets the last response
        message = provider.extract_last_message_from_script(output)
        assert "Second response" in message
        assert "First response" not in message

    def test_status_processing_multiple_green_arrows_no_final_prompt(self):
        """Test PROCESSING status with multiple green arrows but no final prompt."""
        # Multiple responses but still processing (no final prompt after last arrow)
        output = (
            "\x1b[36m[developer]\x1b[35m>\x1b[39m question\n"
            "\x1b[38;5;10m> \x1b[39mFirst part of response\n"
            "\x1b[38;5;10m> \x1b[39mSecond part still generating..."
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_status_idle_only_prompt_no_response(self):
        """Test IDLE status when only prompt present, no response."""
        # Just the idle prompt, no green arrow response
        output = "\x1b[36m[developer]\x1b[35m>\x1b[39m"

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_status_synchronization_guarantee(self):
        """Test that COMPLETED status guarantees extraction will succeed."""
        test_cases = [
            # Case 1: Simple complete response
            (
                "\x1b[36m[developer]\x1b[35m>\x1b[39m test\n"
                "\x1b[38;5;10m> \x1b[39mResponse\n"
                "\x1b[36m[developer]\x1b[35m>\x1b[39m",
                "Response",
            ),
            # Case 2: Multi-line response (newlines get stripped during cleaning)
            (
                "\x1b[36m[developer]\x1b[35m>\x1b[39m test\n"
                "\x1b[38;5;10m> \x1b[39mLine 1\nLine 2\nLine 3\n"
                "\x1b[36m[developer]\x1b[35m>\x1b[39m",
                "Line 1",  # Check for first line since newlines are processed
            ),
            # Case 3: Response with trailing text in prompt
            (
                "\x1b[36m[developer]\x1b[35m>\x1b[39m test\n"
                "\x1b[38;5;10m> \x1b[39mResponse content\n"
                "\x1b[36m[developer]\x1b[35m>\x1b[39m How can I help?",
                "Response content",
            ),
        ]

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        for output, expected_content in test_cases:
            # Status must be COMPLETED
            status = provider.get_status(output)
            assert status == TerminalStatus.COMPLETED, f"Status not COMPLETED for: {output}"

            # Extraction must succeed
            message = provider.extract_last_message_from_script(output)
            assert expected_content in message, f"Expected content not found in: {message}"


class TestKiroCliProviderMessageExtraction:
    """Test message extraction from terminal output."""

    def test_extract_last_message_success(self):
        """Test successful message extraction."""
        output = load_fixture("kiro_cli_completed_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        # Verify ANSI codes are cleaned
        assert "\x1b[" not in message
        # Verify message content is present
        assert "comprehensive response" in message
        assert "multiple paragraphs" in message

    def test_extract_complex_message(self):
        """Test extraction of complex message with code blocks."""
        output = load_fixture("kiro_cli_complex_response.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        # Verify content
        assert "Python Example" in message
        assert "JavaScript Example" in message
        assert "def hello_world():" in message
        assert "function helloWorld()" in message
        # Verify ANSI codes are cleaned
        assert "\x1b[" not in message

    def test_extract_message_no_green_arrow(self):
        """Test extraction fails when no green arrow is present."""
        output = "\x1b[36m[developer]\x1b[35m>\x1b[39m "

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(ValueError, match="No Kiro CLI response found"):
            provider.extract_last_message_from_script(output)

    def test_extract_message_no_final_prompt(self):
        """Test extraction fails when no final prompt is present."""
        output = "\x1b[38;5;10m> \x1b[39mSome response text"

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(ValueError, match="Incomplete Kiro CLI response"):
            provider.extract_last_message_from_script(output)

    def test_extract_message_empty_response(self):
        """Test extraction fails when response is empty."""
        output = "\x1b[38;5;10m> \x1b[39m\x1b[36m[developer]\x1b[35m>\x1b[39m"

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(
            ValueError,
            match="Incomplete Kiro CLI response - no final prompt detected after response",
        ):
            provider.extract_last_message_from_script(output)

    def test_extract_message_multiple_responses(self):
        """Test extraction uses the last response when multiple are present."""
        output = (
            "\x1b[38;5;10m> \x1b[39mFirst response\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m\n"
            "\x1b[38;5;10m> \x1b[39mSecond response\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Second response" in message
        assert "First response" not in message

    def test_extract_message_with_trailing_text(self):
        """Test extraction works when prompt has trailing text."""
        output = (
            "[developer] 4% λ > User message here\n"
            "\n"
            "> Response text here\n"
            "More response content\n"
            "\n"
            "[developer] 5% λ > How can I help?"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Response text here" in message
        assert "More response content" in message
        assert "How can I help?" not in message
        assert "User message" not in message

    def test_paste_enter_count_returns_two(self):
        """Kiro CLI 2.11+ needs two Enters after bracketed paste to submit.

        The first Enter finalizes the paste in the TUI input area; the second
        submits the message. Older kiro versions (pre-2.11) only needed one.
        """
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.paste_enter_count == 2

    def test_paste_submit_delay_returns_one_second(self):
        """Kiro CLI 2.11+ TUI needs a 1s delay after paste before Enter registers.

        The default 0.3s from BaseProvider is too short — Enter is swallowed by
        the TUI's paste-end processing.
        """
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.paste_submit_delay == 1.0

    def test_extract_slash_command_output(self):
        """Test extraction of slash command output (no green arrow)."""
        output = (
            "[developer] 5% λ > /context add foo.py\n"
            "Added foo.py to context\n"
            "[developer] 5% λ > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Added foo.py to context" in message
        assert "/context" not in message

    def test_extract_slash_command_after_prior_response(self):
        """Test slash command extraction when prior LLM response exists in buffer."""
        output = (
            "[developer] 4% λ > explain this\n"
            "> Here is the explanation\n"
            "The code does X, Y, Z\n"
            "[developer] 5% λ > /compact\n"
            "Compacting conversation...\n"
            "Reduced from 50k to 10k tokens\n"
            "[developer] 5% λ > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Compacting conversation" in message
        assert "Reduced from 50k to 10k tokens" in message
        assert "explanation" not in message
        assert "/compact" not in message

    def test_extract_slash_command_multiline_output(self):
        """Test extraction of slash command with multi-line output."""
        output = (
            "[developer] 5% λ > /compact\n"
            "Compacting conversation...\n"
            "Reduced from 50k to 10k tokens\n"
            "[developer] 5% λ > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Compacting conversation" in message
        assert "Reduced from 50k to 10k tokens" in message
        assert "/compact" not in message

    def test_extract_slash_command_no_output(self):
        """Test slash command with no output still raises ValueError."""
        output = "[developer] 5% λ > /some-command\n" "[developer] 5% λ > "

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(ValueError, match="No Kiro CLI response found"):
            provider.extract_last_message_from_script(output)

    def test_extract_no_arrow_no_slash_raises(self):
        """No green arrow + no slash command = ValueError, not silent garbage."""
        output = (
            "[developer] 5% λ > some regular text\n"
            "some output between prompts\n"
            "[developer] 5% λ > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(ValueError):
            provider.extract_last_message_from_script(output)

    def test_extract_slash_command_output(self):
        """Test extraction of slash command output (no green arrow)."""
        output = (
            "[developer] 5% λ > /context add foo.py\n"
            "Added foo.py to context\n"
            "[developer] 5% λ > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Added foo.py to context" in message
        assert "/context" not in message

    def test_extract_slash_command_after_prior_response(self):
        """Test slash command extraction when prior LLM response exists in buffer."""
        output = (
            "[developer] 4% λ > explain this\n"
            "> Here is the explanation\n"
            "The code does X, Y, Z\n"
            "[developer] 5% λ > /compact\n"
            "Compacting conversation...\n"
            "Reduced from 50k to 10k tokens\n"
            "[developer] 5% λ > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Compacting conversation" in message
        assert "Reduced from 50k to 10k tokens" in message
        assert "explanation" not in message
        assert "/compact" not in message

    def test_extract_slash_command_multiline_output(self):
        """Test extraction of slash command with multi-line output."""
        output = (
            "[developer] 5% λ > /compact\n"
            "Compacting conversation...\n"
            "Reduced from 50k to 10k tokens\n"
            "[developer] 5% λ > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        assert "Compacting conversation" in message
        assert "Reduced from 50k to 10k tokens" in message
        assert "/compact" not in message

    def test_extract_slash_command_no_output(self):
        """Test slash command with no output still raises ValueError."""
        output = "[developer] 5% λ > /some-command\n" "[developer] 5% λ > "

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(ValueError, match="No Kiro CLI response found"):
            provider.extract_last_message_from_script(output)


class TestKiroCliProviderRegexPatterns:
    """Test regex pattern matching."""

    def test_green_arrow_pattern(self):
        """Test green arrow pattern detection."""
        from cli_agent_orchestrator.providers.kiro_cli import GREEN_ARROW_PATTERN

        # Should match (test with ANSI-cleaned input)
        assert re.search(GREEN_ARROW_PATTERN, "> ")
        assert re.search(GREEN_ARROW_PATTERN, ">")

        # Should not match (not at start of line)
        assert not re.search(GREEN_ARROW_PATTERN, "text > ", re.MULTILINE)
        assert not re.search(GREEN_ARROW_PATTERN, "some>", re.MULTILINE)

    def test_idle_prompt_pattern_with_profile(self):
        """Test idle prompt pattern with different profiles."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        # Should match (test with ANSI-cleaned input)
        assert re.search(provider._idle_prompt_pattern, "[developer]>")
        assert re.search(provider._idle_prompt_pattern, "[developer]> ")
        assert re.search(provider._idle_prompt_pattern, "[developer]>\n")

        # Should not match different profile
        assert not re.search(provider._idle_prompt_pattern, "\x1b[36m[reviewer]\x1b[35m>\x1b[39m")

    def test_idle_prompt_pattern_with_customization(self):
        """Test idle prompt pattern with usage percentage."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        # Should match with percentage (test with ANSI-cleaned input)
        assert re.search(
            provider._idle_prompt_pattern,
            "[developer] 45%>",
        )
        assert re.search(
            provider._idle_prompt_pattern,
            "[developer] 100%>",
        )
        # Should match when an optional U+03BB lambda character appears before >
        assert re.search(provider._idle_prompt_pattern, "[developer] 45%\u03bb>")
        assert re.search(provider._idle_prompt_pattern, "[developer] 45%\u03bb >")
        assert re.search(provider._idle_prompt_pattern, "[developer] 100%\u03bb>")

    def test_idle_prompt_pattern_with_trailing_text(self):
        """Test idle prompt pattern matches with trailing text."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        # Should match with various trailing text
        assert re.search(provider._idle_prompt_pattern, "[developer]> How can I help?")
        assert re.search(provider._idle_prompt_pattern, "[developer] 16% λ > How can I help?")
        assert re.search(
            provider._idle_prompt_pattern, "[developer]> What would you like to do next?"
        )
        assert re.search(provider._idle_prompt_pattern, "[developer] 5% > Ready for next task")

    def test_permission_prompt_pattern(self):
        """Test permission prompt detection (a linear scan since the ReDoS fix)."""
        from cli_agent_orchestrator.providers.kiro_cli import _legacy_permission_prompt_spans

        permission_text = "Allow this action? [y/n/t]: [developer]>"
        assert _legacy_permission_prompt_spans(permission_text) == [
            (0, permission_text.index("]:") + 2)
        ]

    def test_permission_prompt_no_match_stale_history(self):
        """Test that stale permission prompts are not detected as active.

        The regex matches all [y/n/t]: occurrences; get_status() uses
        line-based counting to distinguish active from stale prompts.
        """
        output = (
            "Allow this action? [y/n/t]:\n\n[developer] 29% > y\nsome output\n[developer] 29% > "
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)
        assert status != TerminalStatus.WAITING_USER_ANSWER

    def test_ansi_code_cleaning(self):
        """Test ANSI code pattern cleaning."""
        from cli_agent_orchestrator.utils.text import strip_terminal_escapes

        text = "\x1b[36mColored text\x1b[39m normal text"
        cleaned = strip_terminal_escapes(text)

        assert cleaned == "Colored text normal text"
        assert "\x1b[" not in cleaned


class TestKiroCliProviderPromptPatterns:
    """Test various prompt pattern combinations."""

    def test_basic_prompt(self):
        """Test basic prompt without extras."""
        output = "\x1b[36m[developer]\x1b[35m>\x1b[39m "

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_prompt_with_percentage(self):
        """Test prompt with usage percentage."""
        output = "\x1b[36m[developer] \x1b[32m75%\x1b[35m>\x1b[39m "

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_prompt_with_special_profile_characters(self):
        """Test prompt with special characters in profile name."""
        output = "\x1b[36m[code-reviewer_v2]\x1b[35m>\x1b[39m "

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code-reviewer_v2")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE


class TestKiroCliProviderHandoffScenarios:
    """Test handoff scenarios between agents."""

    def test_handoff_successful_status(self):
        """Test COMPLETED status detection with successful handoff."""
        output = load_fixture("kiro_cli_handoff_successful.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "supervisor")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    def test_handoff_successful_message_extraction(self):
        """Test message extraction from successful handoff output."""
        output = load_fixture("kiro_cli_handoff_successful.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "supervisor")
        message = provider.extract_last_message_from_script(output)

        # Verify message extraction works (extracts LAST response only)
        assert len(message) > 0
        assert "\x1b[" not in message  # ANSI codes cleaned
        assert "handoff" in message.lower()
        assert "completed successfully" in message.lower()
        assert "developer agent" in message.lower()

    def test_handoff_error_status(self):
        """Test ERROR status detection with failed handoff."""
        output = load_fixture("kiro_cli_handoff_error.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "supervisor")
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    def test_handoff_error_message_extraction(self):
        """Test message extraction from failed handoff output."""
        output = load_fixture("kiro_cli_handoff_error.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "supervisor")

        # Even with error, should be able to extract the message
        message = provider.extract_last_message_from_script(output)

        assert len(message) > 0
        assert "\x1b[" not in message
        assert "error" in message.lower() or "unable" in message.lower()

    def test_handoff_with_permission_prompt(self):
        """Test WAITING_USER_ANSWER status during handoff requiring permission."""
        output = load_fixture("kiro_cli_handoff_with_permission.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "supervisor")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_handoff_message_preserves_content(self):
        """Test that handoff message extraction preserves all content without truncation."""
        output = load_fixture("kiro_cli_handoff_successful.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "supervisor")
        message = provider.extract_last_message_from_script(output)

        # Verify the last message is complete (method extracts LAST response only)
        assert "developer agent" in message.lower()
        assert "handoff completed successfully" in message.lower()
        assert "will handle the implementation" in message.lower()
        # Verify it's not truncated or corrupted
        assert len(message.split()) >= 8  # Should have multiple words

    def test_handoff_indices_not_corrupted(self):
        """Test that ANSI code cleaning doesn't corrupt index-based extraction."""
        output = load_fixture("kiro_cli_handoff_successful.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "supervisor")

        # This test validates the core concern: indices work correctly
        # even with ANSI codes present in the original string
        message = provider.extract_last_message_from_script(output)

        # Message should be complete and well-formed
        assert len(message) > 0
        assert "\x1b[" not in message  # All ANSI codes removed
        assert not message.startswith("[")  # No partial ANSI codes
        assert not message.endswith("\x1b")  # No trailing escape chars


class TestKiroCliProviderEdgeCases:
    """Test edge cases and error handling."""

    def test_exit_cli_command(self):
        """Test exit CLI command."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        exit_cmd = provider.exit_cli()

        assert exit_cmd == "/exit"

    def test_get_idle_pattern_for_log(self):
        """Test idle pattern for log files matches both old and new TUI."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        pattern = provider.get_idle_pattern_for_log()

        from cli_agent_orchestrator.providers.kiro_cli import (
            IDLE_PROMPT_PATTERN_LOG,
            NEW_TUI_IDLE_PATTERN_LOG,
        )

        # Pattern should match both old and new TUI formats
        assert IDLE_PROMPT_PATTERN_LOG in pattern
        assert NEW_TUI_IDLE_PATTERN_LOG in pattern

    def test_cleanup(self):
        """Test cleanup method."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._initialized = True

        provider.cleanup()

        assert provider._initialized is False

    def test_long_agent_profile_name(self):
        """Test with very long agent profile name."""
        long_profile = "very_long_agent_profile_name_that_exceeds_normal_length"
        output = f"\x1b[36m[{long_profile}]\x1b[35m>\x1b[39m "

        provider = KiroCliProvider("test1234", "test-session", "window-0", long_profile)
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_output_with_unicode_characters(self):
        """Test handling of unicode characters in output."""
        output = (
            "\x1b[38;5;10m> \x1b[39mResponse with unicode: 日本語 café naïve 🚀\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

        # Test message extraction
        message = provider.extract_last_message_from_script(output)
        assert "日本語" in message
        assert "café" in message
        assert "🚀" in message

    def test_output_with_control_characters(self):
        """Test handling of control characters."""
        output = (
            "\x1b[38;5;10m> \x1b[39mResponse\x07with\x1bcontrol\x00chars\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        # Control characters should be cleaned
        assert "\x07" not in message  # Bell
        assert "\x00" not in message  # Null

    def test_multiple_error_indicators(self):
        """Test detection with multiple error indicators."""
        output = (
            "Kiro is having trouble responding right now\n"
            "Kiro is having trouble responding right now\n"
            "\x1b[36m[developer]\x1b[35m>\x1b[39m"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.ERROR

    def test_terminal_attributes(self):
        """Test terminal provider attributes."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        assert provider.terminal_id == "test1234"
        assert provider.session_name == "test-session"
        assert provider.window_name == "window-0"
        assert provider._agent_profile == "developer"

    def test_whitespace_variations_in_prompt(self):
        """Test various whitespace scenarios in prompts."""
        test_cases = [
            "\x1b[36m[developer]\x1b[35m>\x1b[39m",
            "\x1b[36m[developer]\x1b[35m>\x1b[39m ",
            "\x1b[36m[developer]\x1b[35m>\x1b[39m\n",
            "\x1b[36m[developer]\x1b[35m>\x1b[39m  \n",
        ]

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        for test_output in test_cases:
            status = provider.get_status(test_output)
            assert status == TerminalStatus.IDLE


class TestKiroCliNewTuiSupport:
    """Test new Kiro CLI TUI format detection (without --legacy-ui)."""

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_new_tui_idle_detection(self, mock_tmux):
        """Test IDLE detection with new TUI prompt format."""
        output = (
            "code_supervisor · claude-opus-4.6-1m · ◔ 1%\n" " ask a question, or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_new_tui_completed_detection(self, mock_tmux):
        """Test COMPLETED detection with new TUI: green arrow + new idle prompt."""
        output = (
            "> Here is the response to your question.\n"
            "Some more response text.\n"
            "code_supervisor · claude-opus-4.6-1m · ◔ 2%\n"
            " ask a question, or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_new_tui_processing_detection(self, mock_tmux):
        """Test PROCESSING when new TUI idle prompt is absent."""
        output = "code_supervisor · claude-opus-4.6-1m · ◔ 1%\n" "Generating response..."

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    # The error texts of Kiro CLI 3.5.0, as they are in its binary.
    @pytest.mark.parametrize(
        "error_text",
        [
            "Too many requests have been sent recently, please wait and try again later",
            "Request quota exceeded. Please wait a moment and try again.",
            "Kiro rate limit reached:",
            "The monthly usage limit has been reached",
            "Monthly request limit reached",
            "The model you've selected is temporarily unavailable. Please use '/model' to "
            "select a different model and try again.",
            "Authentication expired - please log in again",
            "Your login session has expired. Please log in again using:",
            "An unexpected error occurred during the response stream:",
            "A network failure occurred during the response stream:",
        ],
    )
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_new_tui_kiro_error_text_is_error(self, mock_tmux, error_text):
        """A Kiro error text above the idle prompt is ERROR, not a completed answer."""
        output = (
            f"{error_text}\n"
            "code_supervisor · claude-opus-4.6-1m · ◔ 2%\n"
            " ask a question, or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")

        assert provider.get_status(output) == TerminalStatus.ERROR

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_new_tui_answer_about_rate_limits_is_completed(self, mock_tmux):
        """An answer that only talks about rate limits is not an error text."""
        output = (
            "> The API returns HTTP 429 when the rate limit is reached. Retry later.\n"
            "code_supervisor · claude-opus-4.6-1m · ◔ 2%\n"
            " ask a question, or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")

        assert provider.get_status(output) == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_new_tui_extraction(self, mock_tmux):
        """Test message extraction with new TUI idle prompt as boundary."""
        output = (
            "> Complete response here\n"
            "With multiple lines of content.\n"
            "code_supervisor · claude-opus-4.6-1m · ◔ 2%\n"
            " ask a question, or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")
        message = provider.extract_last_message_from_script(output)

        assert "Complete response here" in message
        assert "multiple lines" in message

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_new_tui_permission_prompt(self, mock_tmux):
        """Test WAITING_USER_ANSWER with new TUI and permission prompt."""
        output = (
            "Allow this action? [y/n/t]:\n"
            "code_supervisor · claude-opus-4.6-1m · ◔ 1%\n"
            " ask a question, or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_new_tui_header_pattern(self):
        """Test new TUI header pattern matches expected format."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "code_supervisor")

        assert re.search(
            provider._new_tui_header_pattern,
            "code_supervisor · claude-opus-4.6-1m · ◔ 1%",
        )
        assert re.search(
            provider._new_tui_header_pattern,
            "code_supervisor · some-model · ◔ 50%",
        )
        # Should not match different agent
        assert not re.search(
            provider._new_tui_header_pattern,
            "other_agent · claude-opus-4.6-1m · ◔ 1%",
        )


class TestKiroCliTuiMode:
    """Test pure TUI mode (no --legacy-ui, no green arrows).

    These tests validate the Credits-based completion detection and
    separator-based message extraction used in Kiro CLI's new TUI.
    """

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_idle_detection(self, mock_tmux):
        """Test IDLE detection with pure TUI output."""
        output = load_fixture("kiro_cli_tui_idle_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_completed_detection(self, mock_tmux):
        """Test COMPLETED detection with Credits marker + idle prompt."""
        output = load_fixture("kiro_cli_tui_completed_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_processing_detection(self, mock_tmux):
        """Test PROCESSING when TUI idle prompt is absent."""
        output = load_fixture("kiro_cli_tui_processing_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    def test_tui_message_extraction(self):
        """Test message extraction from TUI completed output."""
        output = load_fixture("kiro_cli_tui_completed_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        # Should contain agent response
        assert "comprehensive response" in message
        assert "multiple paragraphs" in message
        assert "README.md" in message
        # Should NOT contain user message
        assert "What files are in this directory?" not in message
        # Should NOT contain Credits line
        assert "Credits:" not in message

    def test_tui_complex_extraction(self):
        """Test extraction of complex TUI response with code blocks."""
        output = load_fixture("kiro_cli_tui_complex_response.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        # Should contain code examples
        assert "Python Example" in message
        assert "JavaScript Example" in message
        assert "def hello_world():" in message
        assert "function helloWorld()" in message
        # Should NOT contain user message
        assert "Show me Python and JavaScript examples" not in message

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_extraction_no_credits(self, mock_tmux):
        """Test extraction fails when no Credits marker or green arrow present."""
        output = (
            "────────────────────────────────────────────────────\n"
            "  Some content without Credits marker\n"
            "────────────────────────────────────────────────────\n"
            "developer · auto · ◔ 3%\n"
            " Ask a question or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(ValueError, match="no Credits marker"):
            provider.extract_last_message_from_script(output)

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_extraction_no_separator(self, mock_tmux):
        """Test extraction fails when Credits present but no separator."""
        output = (
            "Some content\n"
            "▸ Credits: 0.24 • Time: 3s\n"
            "developer · auto · ◔ 3%\n"
            " Ask a question or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        with pytest.raises(ValueError, match="no separator found near Credits"):
            provider.extract_last_message_from_script(output)

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_extraction_kiro2_forward_scan(self, mock_tmux):
        """Test extraction exercises the Kiro 2.0 forward scan path.

        Layout: two Credits lines (prev turn + current turn), separator ONLY after
        the second Credits line. The forward scan from prev_credits_idx+1 to
        credits_idx finds no separator (separator_idx stays None), then the
        forward scan from credits_idx+1 finds the separator, triggering the
        separator_idx > credits_idx branch which extracts prev_credits_idx+1:credits_idx.
        """
        output = (
            "▸ Credits: 0.10 • Time: 1s\n"  # prev turn Credits (prev_credits_idx=0)
            "  Content between turns\n"  # content for current turn
            "\n"
            "  Agent response here.\n"
            "\n"
            "▸ Credits: 0.24 • Time: 3s\n"  # current turn Credits (credits_idx=5)
            "────────────────────────────────────────────────────\n"  # separator AFTER credits
            "developer · auto · 3%\n"
            " Ask a question or describe a task ↵"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)
        assert "Agent response here." in message
        assert "Content between turns" not in message

    def test_tui_credits_pattern(self):
        """Test TUI Credits pattern matches expected formats."""
        from cli_agent_orchestrator.providers.kiro_cli import TUI_CREDITS_PATTERN

        assert re.search(TUI_CREDITS_PATTERN, "▸ Credits: 0.24 • Time: 3s")
        assert re.search(TUI_CREDITS_PATTERN, "▸ Credits: 12.5 • Time: 45s")
        assert re.search(TUI_CREDITS_PATTERN, "▸  Credits:  0.01")
        assert not re.search(TUI_CREDITS_PATTERN, "Credits: 0.24")  # Missing ▸

    def test_tui_separator_pattern(self):
        """Test TUI separator pattern matches expected formats."""
        from cli_agent_orchestrator.providers.kiro_cli import TUI_SEPARATOR_PATTERN

        assert re.search(
            TUI_SEPARATOR_PATTERN, "────────────────────────────────────────────────────"
        )
        assert re.search(TUI_SEPARATOR_PATTERN, "──────────────────────")  # 21 chars
        assert not re.search(TUI_SEPARATOR_PATTERN, "──────")  # Too short (< 20)
        assert not re.search(TUI_SEPARATOR_PATTERN, "───")  # Way too short
        assert not re.search(TUI_SEPARATOR_PATTERN, "---")  # Wrong character
        assert not re.search(TUI_SEPARATOR_PATTERN, "────────")  # 8 chars — could be markdown, skip

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_status_extraction_synchronization(self, mock_tmux):
        """Test that COMPLETED status guarantees extraction succeeds for TUI output."""
        output = load_fixture("kiro_cli_tui_completed_output.txt")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        # Status must be COMPLETED
        status = provider.get_status(output)
        assert status == TerminalStatus.COMPLETED

        # Extraction must succeed
        message = provider.extract_last_message_from_script(output)
        assert len(message) > 0
        assert "comprehensive response" in message

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_credits_without_idle_is_processing(self, mock_tmux):
        """Test that Credits marker without idle prompt after it = PROCESSING."""
        output = (
            "────────────────────────────────────────────────────\n"
            "  User question\n"
            "\n"
            "  Agent response here.\n"
            "\n"
            "▸ Credits: 0.24 • Time: 3s\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        # Credits present but no idle prompt after → still processing (TUI redrawing)
        assert status == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_kiro_is_working_processing(self, mock_tmux):
        """Test PROCESSING detected via 'Kiro is working' ghost text."""
        output = (
            "────────────────────────────────────────────────────\n"
            "developer · claude-opus-4.6-1m · ◔ 3%\n"
            "\n"
            " Kiro is working\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_kiro_is_working_takes_priority(self, mock_tmux):
        """Test 'Kiro is working' after idle prompt still returns PROCESSING.

        Idle prompt appears BEFORE 'Kiro is working' in the buffer — the agent
        started a new task after the previous idle.  The last 'Kiro is working'
        has no idle prompt after it, so the result must be PROCESSING.
        """
        output = (
            "developer · auto · ◔ 3%\n"
            " Ask a question or describe a task ↵\n"
            " Kiro is working\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        # idle prompt is BEFORE "Kiro is working" → no idle after last working → PROCESSING
        assert status == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_stale_kiro_is_working_before_idle_yields_idle(self, mock_tmux):
        """Test that a stale 'Kiro is working' line does not block IDLE detection.

        Kiro TUI redraws in-place.  After the agent finishes the buffer retains
        the old 'Kiro is working' ghost text above the newly rendered idle prompt.
        The fix: only return PROCESSING when no idle prompt appears *after* the
        last 'Kiro is working' occurrence.
        """
        output = (
            "────────────────────────────────────────────────────\n"
            " Kiro is working\n"
            "────────────────────────────────────────────────────\n"
            "developer · auto · ◔ 0%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_stale_kiro_is_working_with_credits_yields_completed(self, mock_tmux):
        """Test COMPLETED when stale 'Kiro is working' precedes credits + idle prompt.

        After a successful response the buffer may contain:
          1. stale 'Kiro is working' from the in-progress render
          2. '▸ Credits:' completion marker
          3. idle prompt

        The stale ghost text must not block the COMPLETED detection.
        """
        output = (
            " Kiro is working\n"
            "────────────────────────────────────────────────────\n"
            "> Here is the result you asked for.\n"
            "▸ Credits: 0.05 • Time: 3s\n"
            "developer · auto · ◔ 0%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_multiple_stale_kiro_is_working_lines_yield_idle(self, mock_tmux):
        """Test that multiple stale 'Kiro is working' lines all before the idle
        prompt still resolve to IDLE (uses the *last* working-line position)."""
        output = (
            " Kiro is working\n"
            " Kiro is working\n"
            "developer · auto · ◔ 0%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_permission_prompt_detection(self, mock_tmux):
        """Test WAITING_USER_ANSWER with TUI permission prompt (Yes/No/Always Allow)."""
        output = (
            "────────────────────────────────────────────────────\n"
            "I need to write to /tmp/test.txt\n"
            "Yes  No  Always Allow for this session\n"
            "developer · auto · ◔ 3%\n"
            " Ask a question or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        status = provider.get_status(output)

        assert status == TerminalStatus.WAITING_USER_ANSWER

    def test_tui_processing_pattern(self):
        """Test TUI processing pattern matches expected format."""
        from cli_agent_orchestrator.providers.kiro_cli import TUI_PROCESSING_PATTERN

        assert re.search(TUI_PROCESSING_PATTERN, "Kiro is working")
        assert re.search(TUI_PROCESSING_PATTERN, " Kiro is working ")
        assert not re.search(TUI_PROCESSING_PATTERN, "Kiro is idle")

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_initializing_without_idle_yields_processing(self, mock_backend):
        """Spinner visible without idle prompt means still initializing."""
        output = (
            "● Initializing...\n"
            "────────────────────────────────────────────────────\n"
            "agent-ops · auto · ◔ 0%\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "agent-ops")
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_initializing_with_idle_after_yields_idle(self, mock_backend):
        """Idle prompt appearing after init text means TUI finished booting.

        In the raw FIFO stream, the idle prompt only enters the buffer after
        the TUI redraws (spinner stops). The presence of the idle prompt after
        the last init marker reliably indicates readiness.
        """
        output = (
            "● Initializing...\n"
            "────────────────────────────────────────────────────\n"
            "agent-ops · auto · ◔ 0%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "agent-ops")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_initializing_cleared_allows_idle(self, mock_tmux):
        """After init completes, Kiro clears 'Initializing...' and IDLE resolves."""
        output = (
            "────────────────────────────────────────────────────\n"
            "agent-ops · auto · ◔ 0%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "agent-ops")
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    def test_tui_initializing_pattern(self):
        """Test TUI initializing pattern matches expected format."""
        from cli_agent_orchestrator.providers.kiro_cli import TUI_INITIALIZING_PATTERN

        assert re.search(TUI_INITIALIZING_PATTERN, "● Initializing...")
        assert re.search(TUI_INITIALIZING_PATTERN, "Initializing...")
        assert re.search(TUI_INITIALIZING_PATTERN, " Initializing... ")
        # Must require three dots to avoid matching the word alone
        assert not re.search(TUI_INITIALIZING_PATTERN, "Initializing")
        assert not re.search(TUI_INITIALIZING_PATTERN, "Initialized")
        # MCP-server init line — Kiro shows this before the prompt is
        # interactive, and pastes during this window get dropped.
        assert re.search(
            TUI_INITIALIZING_PATTERN,
            "0 of 1 mcp servers initialized. ctrl-c to start chatting now",
        )
        assert re.search(
            TUI_INITIALIZING_PATTERN,
            "2 of 5 mcp servers initialized. ctrl-c to start chatting now",
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_kiro_28x_initializing_without_idle_yields_processing(self, mock_backend):
        """kiro 2.8.x boot text without idle prompt means still loading."""
        output = (
            " Initializing · type to queue a message\n"
            "────────────────────────────────────────────────────\n"
            "developer · auto · ◔ 0%\n"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_mcp_server_init_without_idle_yields_processing(self, mock_backend):
        """MCP boot line visible without idle prompt means still loading."""
        output = (
            "0 of 1 mcp servers initialized. ctrl-c to start chatting now\n"
            "────────────────────────────────────────────────────\n"
            "developer · auto · ◔ 0%\n"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_mcp_server_init_with_idle_after_yields_idle(self, mock_backend):
        """MCP boot line in buffer history with idle prompt after = ready.

        In the raw FIFO stream the "ctrl-c to start chatting now" line
        persists in the 8KB rolling buffer after MCP finishes. The idle
        prompt arriving after it confirms the TUI has finished booting.
        """
        output = (
            "0 of 1 mcp servers initialized. ctrl-c to start chatting now\n"
            "────────────────────────────────────────────────────\n"
            "developer · auto · ◔ 0%\n"
            " Ask a question or describe a task ↵\n"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(output) == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_mcp_server_init_with_post_init_prompt_yields_idle(self, mock_backend):
        """Stale ``M of N mcp servers initialized`` line + real interactive
        prompt below means init has finished and we're idle.

        Surfaced by event-driven FIFO pipeline (PR #273): the rolling byte
        stream retains the boot-line bytes even after the TUI redraws over
        them, so the init pattern keeps matching forever. Without the
        position-aware check, ``--legacy-ui`` (and yolo, which forces
        legacy) would report PROCESSING for the entire session and
        ``wait_until_status: idle`` would time out (kiro yolo e2e: 0/11).
        Treat the init line as PROCESSING only when no real ``[agent] >``
        prompt appears AFTER it.
        """
        output = (
            "0 of 1 mcp servers initialized. ctrl-c to start chatting now\n"
            "1 of 1 mcp servers initialized.\n"
            "[developer] 1% !> Need help with features or setup? Use /help\n"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._initialized = True
        provider.shell_baseline = None
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_tui_permission_pattern(self):
        """Test TUI permission pattern matches expected formats."""
        from cli_agent_orchestrator.providers.kiro_cli import TUI_PERMISSION_PATTERN

        assert re.search(TUI_PERMISSION_PATTERN, "Yes  No  Always Allow for this session")
        assert re.search(TUI_PERMISSION_PATTERN, "Yes No Always allow")
        # Should NOT match bare "Yes" or "No" — too broad
        assert not re.search(TUI_PERMISSION_PATTERN, "Yes, I can help")
        assert not re.search(TUI_PERMISSION_PATTERN, "No problem")

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_extraction_with_separator_in_agent_output(self, mock_tmux):
        """Test extraction works when agent output itself contains separator chars."""
        output = (
            "────────────────────────────────────────────────────\n"
            "  What is a box drawing character?\n"
            "\n"
            "  A box drawing character looks like this:\n"
            "  ────────────────────────────────────────────────────\n"
            "  That line above is an example.\n"
            "\n"
            "▸ Credits: 0.24 • Time: 3s\n"
            "────────────────────────────────────────────────────\n"
            "developer · auto · ◔ 3%\n"
            " Ask a question or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        # Must include content from BOTH sides of the inner separator
        assert "box drawing character" in message
        assert "That line above" in message

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_tui_extraction_multi_turn(self, mock_tmux):
        """Test extraction picks latest turn when multiple Credits lines exist."""
        output = (
            "────────────────────────────────────────────────────\n"
            "  First question\n"
            "\n"
            "  First answer.\n"
            "\n"
            "▸ Credits: 0.10 • Time: 1s\n"
            "────────────────────────────────────────────────────\n"
            "  Second question\n"
            "\n"
            "  Second answer.\n"
            "\n"
            "▸ Credits: 0.24 • Time: 3s\n"
            "────────────────────────────────────────────────────\n"
            "developer · auto · ◔ 3%\n"
            " Ask a question or describe a task ↵"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(output)

        # Should extract second turn only
        assert "Second answer" in message
        assert "First answer" not in message


class TestKiroCliCheck3ShellBaseline:
    """Tests for Check 3: shell-baseline IDLE detection."""

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_check3_shell_match_returns_idle(self, mock_tmux):
        """No idle prompt + current command matches shell_baseline → IDLE.

        Requires `_initialized=True`: the shell-baseline IDLE rule is only
        trustworthy after kiro-cli has launched. Pre-launch the pane's
        current command is still the shell, so honoring it would let
        pastes leak into Kiro's boot screen.
        """
        output = "Some processing output without idle prompt"
        mock_tmux.return_value.get_pane_current_command.return_value = "bash"

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider.shell_baseline = "bash"
        provider._initialized = True
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE
        mock_tmux.return_value.get_pane_current_command.assert_called_once_with(
            "test-session", "window-0"
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_check3_pre_init_shell_match_returns_processing(self, mock_backend):
        """Pre-init (`_initialized=False`) + current command matches shell_baseline → PROCESSING.

        Between send_keys('kiro-cli chat ...') and the moment kiro exec's,
        the pane's current command still matches the shell_baseline. We
        must report PROCESSING in this window so callers don't paste into
        Kiro's pre-interactive boot screen.
        """
        output = "Some processing output without idle prompt"

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider.shell_baseline = "bash"
        # _initialized defaults to False
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING
        mock_backend.return_value.get_pane_current_command.assert_not_called()

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_check3_shell_mismatch_returns_processing(self, mock_tmux):
        """No idle prompt + current command differs from shell_baseline → PROCESSING."""
        output = "Some processing output without idle prompt"
        mock_tmux.return_value.get_pane_current_command.return_value = "kiro"

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider.shell_baseline = "bash"
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_check3_no_baseline_returns_processing_without_pane_query(self, mock_tmux):
        """No idle prompt + shell_baseline is None → PROCESSING, no pane command query."""
        output = "Some processing output without idle prompt"

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        # shell_baseline defaults to None
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING
        mock_tmux.return_value.get_pane_current_command.assert_not_called()


class TestKiroCliCheck6NoCredits:
    """Tests for Check 6: no-Credits completion detection and extraction.

    Covers the case where Kiro CLI is used with a Q Developer Pro subscription,
    which does not emit the '▸ Credits:' marker after responses. Check 6 detects
    completion via the idle prompt after input is received, and extraction falls
    back to finding content between two TUI separator lines.
    """

    SEP = "─" * 52

    def _tui_output(self, user_msg: str, agent_response: str) -> str:
        """Build a synthetic no-credits TUI capture."""
        return (
            f"{self.SEP}\n"
            f"  {user_msg}\n"
            "\n"
            f"  {agent_response}\n"
            "\n"
            f"{self.SEP}\n"
            "developer · claude-sonnet-4.6 · ◔ 3%\n"
            " Ask a question or describe a task ↵\n"
        )

    # -------------------------------------------------------------------------
    # Check 6 — get_status()
    # -------------------------------------------------------------------------

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_check6_completed_after_input_received(self, mock_tmux):
        """Check 6 returns COMPLETED when idle prompt present and input was sent."""
        output = self._tui_output("validate this", "All checks pass.")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._input_received = True
        status = provider.get_status(output)

        assert status == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_check6_idle_before_input_received(self, mock_tmux):
        """Check 6 must NOT fire during startup before any input is sent.

        The TUI renders the idle prompt during initialization. Without the
        _input_received guard, get_status() would return COMPLETED immediately
        after launch before the agent has done any work.
        """
        output = (
            f"{self.SEP}\n"
            "developer · claude-sonnet-4.6 · ◔ 0%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        # _input_received is False by default
        status = provider.get_status(output)

        assert status == TerminalStatus.IDLE

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_check6_not_triggered_while_processing(self, mock_tmux):
        """Check 6 must not fire when 'Kiro is working' appears after idle prompt."""
        output = (
            "developer · auto · ◔ 3%\n"
            " Ask a question or describe a task ↵\n"
            " Kiro is working\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._input_received = True
        status = provider.get_status(output)

        assert status == TerminalStatus.PROCESSING

    # -------------------------------------------------------------------------
    # No-credits extraction — _extract_tui_message()
    # -------------------------------------------------------------------------

    def test_no_credits_extraction_returns_agent_response(self):
        """Two-separator extraction returns agent response, not user echo or chrome."""
        output = self._tui_output("What is 2+2?", "The answer is 4.")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._input_received = True
        message = provider.extract_last_message_from_script(output)

        assert "The answer is 4." in message
        assert "What is 2+2?" not in message
        assert "Ask a question" not in message

    def test_no_credits_extraction_multiline_response(self):
        """Two-separator extraction handles multi-line agent responses."""
        output = (
            f"{self.SEP}\n"
            "  user question\n"
            "\n"
            "  Line one of response.\n"
            "  Line two of response.\n"
            "  Line three of response.\n"
            "\n"
            f"{self.SEP}\n"
            "developer · claude-sonnet-4.6 · ◔ 3%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._input_received = True
        message = provider.extract_last_message_from_script(output)

        assert "Line one of response." in message
        assert "Line two of response." in message
        assert "Line three of response." in message
        assert "user question" not in message

    def test_no_credits_extraction_only_one_separator_raises(self):
        """When only one separator is found (truncated capture), raise ValueError.

        The last-resort raw-scrollback fallback was removed to prevent corrupted
        data masquerading as a valid agent response. A clear ValueError is
        preferable so the orchestrator can surface a recoverable error.
        """
        output = (
            f"{self.SEP}\n"
            "developer · claude-sonnet-4.6 · ◔ 3%\n"
            " Ask a question or describe a task ↵\n"
        )

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._input_received = True

        with pytest.raises(ValueError, match="No Kiro CLI response found"):
            provider.extract_last_message_from_script(output)

    def test_no_credits_extraction_without_input_received_raises(self):
        """Without _input_received, no-credits path is skipped and ValueError raised.

        Preserves the original error contract for callers that have not sent input.
        """
        output = self._tui_output("question", "response")

        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        # _input_received is False by default

        with pytest.raises(ValueError, match="No Kiro CLI response found"):
            provider.extract_last_message_from_script(output)

    # -------------------------------------------------------------------------
    # extraction_tail_lines regression guard
    # -------------------------------------------------------------------------

    def test_extraction_tail_lines_value(self):
        """extraction_tail_lines must be 2000 to cover long no-credits responses."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.extraction_tail_lines == 2000


class TestKiroCli211Regressions:
    """Regression tests for kiro-cli 2.11+ TUI compatibility.

    kiro-cli 2.11 changed three things that broke CAO's handoff flow:
    1. Bracketed paste needs 2 Enters (not 1) to submit
    2. Processing indicator renamed from "Kiro is working" to "Thinking..."
    3. "ask a question or describe a task" placeholder stays visible in the
       raw buffer at all times, causing premature COMPLETED detection

    These tests lock in the fixes so a future refactor doesn't regress them.
    """

    SEP = "─" * 60

    def test_thinking_pattern_treated_as_processing(self):
        """kiro 2.11's 'Thinking...' indicator must match TUI_PROCESSING_PATTERN."""
        from cli_agent_orchestrator.providers.kiro_cli import TUI_PROCESSING_PATTERN

        assert re.search(TUI_PROCESSING_PATTERN, "⠹ Thinking... (esc to cancel)")
        # Old form still matches for pre-2.11 kiro
        assert re.search(TUI_PROCESSING_PATTERN, "Kiro is working · Type to steer")
        # chat.defaultInterruptBehavior=queue swaps the hint words
        assert re.search(
            TUI_PROCESSING_PATTERN, "Kiro is working · 12s · Type to queue · Ctrl+S to steer"
        )
        assert re.search(
            TUI_PROCESSING_PATTERN, "Kiro is working · 12s · Type to steer · Ctrl+S to queue"
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_stale_idle_placeholder_does_not_trigger_completed(self, mock_backend):
        """kiro 2.11 renders the idle placeholder even during processing.

        Right after send_input, the buffer has: pre-task idle placeholder text
        (kept as chrome) + task echo that hasn't been submitted to the model yet.
        Old Check 6 returned COMPLETED here (input_received + any idle match),
        causing the worker to be torn down before it did any work. The new
        Check 6 requires two separators + real content between them.
        """
        # Buffer state at ~2s post-send-input: idle placeholder still visible,
        # no response content yet, no bordered response box.
        output = (
            f"{self.SEP}\n"
            "developer · claude-opus-4.8 · ◔ 12%\n"
            " ask a question or describe a task ↵\n"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider.mark_input_received()  # simulate send_input having occurred
        status = provider.get_status(output)

        assert status != TerminalStatus.COMPLETED, (
            "Bare idle placeholder + input_received must NOT return COMPLETED "
            "(would tear down worker before it processes the task)"
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_response_box_with_two_separators_yields_completed(self, mock_backend):
        """A real completion frame has two separators bracketing the response."""
        output = (
            f"{self.SEP}\n"
            "  What is 1+1?\n"
            "\n"
            "  The answer is 2.\n"
            "\n"
            f"{self.SEP}\n"
            "developer · claude-opus-4.8 · ◔ 3%\n"
            " Ask a question or describe a task ↵\n"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider.mark_input_received()
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_single_separator_alone_does_not_yield_completed(self, mock_backend):
        """A single separator (no bordered response box) is not enough for COMPLETED.

        Guards against a lone TUI separator (e.g. from the header divider)
        combined with the idle placeholder being mistaken for a completion.
        """
        output = (
            f"{self.SEP}\n"
            "developer · claude-opus-4.8 · ◔ 12%\n"
            "some transient chrome line\n"
            " ask a question or describe a task ↵\n"
        )
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider.mark_input_received()
        assert provider.get_status(output) != TerminalStatus.COMPLETED


class TestKiroCli225Tui:
    """kiro-cli 2.25.0 frames, captured live on 2026-09-29 (fixtures
    ``kiro_cli_tui_2_25_*``).

    2.25 changed the completion marker from ``▸ Credits: 0.20 • Time: 29s`` to
    ``▸ Credits: turn 0.20 • session 0.20 | Time: 29s``. The old pattern wanted a
    number straight after ``Credits:``, so every finished turn fell through to
    the separator fallback, which fails too on 2.25 because the new "Trust All
    Tools active, confirmations are off" band sits between the last two
    separators with a single content line. The observable result was a
    terminal that reported PROCESSING for the whole task and then IDLE forever,
    never COMPLETED, while the pane showed the finished response. The e2e
    allowed-tools cases timed out on exactly that.
    """

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_idle_after_init_is_idle(self, mock_tmux):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(load_fixture("kiro_cli_tui_2_25_idle_output.txt")) == (
            TerminalStatus.IDLE
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_working_frame_is_processing(self, mock_tmux):
        """``›  Kiro is working · 10s · Type to steer · Ctrl+S to queue`` replaces
        the idle placeholder while a tool runs."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(load_fixture("kiro_cli_tui_2_25_processing_output.txt")) == (
            TerminalStatus.PROCESSING
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_finished_frame_is_completed(self, mock_tmux):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(load_fixture("kiro_cli_tui_2_25_completed_output.txt")) == (
            TerminalStatus.COMPLETED
        )

    def test_finished_frame_extracts_the_response(self):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_2_25_completed_output.txt")
        )
        assert message == "done"
        assert "SLEEP-MARK" not in message
        assert "What's new" not in message
        assert "Run this exact shell command" not in message
        assert "Trust All Tools active" not in message

    def test_first_turn_extracts_only_the_one_word_reply(self):
        """A one-word reply must not absorb the startup banner or echoed prompt."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_2_25_first_turn_zebra42.txt")
        )
        assert message == "ZEBRA42"

    def test_multiturn_extracts_only_the_latest_reply(self):
        """The previous turn, footer band, and current prompt echo are not reply text."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_2_25_multiturn_output.txt")
        )
        assert message == "SECOND42"

    def test_225_extractor_uses_the_final_bullet_block_for_the_reply(self):
        """A bulleted prompt echo must not be prepended to the assistant reply."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        lines = [
            "▸ Credits: turn 0.08 • session 0.08 | Time: 1s",
            "  • Map the public endpoints.",
            "",
            "• There are two public endpoints.",
            "▸ Credits: turn 0.12 • session 0.20 | Time: 2s",
        ]
        assert provider._extract_tui_225_message(lines, 4) == "There are two public endpoints."

    def test_225_extractor_returns_none_without_a_bullet_reply(self):
        """A 2.25 turn with no assistant bullet must not reuse chrome as the answer."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        lines = [
            "▸ Credits: turn 0.08 • session 0.08 | Time: 1s",
            "› ask a question or describe a task ↵",
            "▸ Credits: turn 0.12 • session 0.20 | Time: 2s",
        ]
        assert provider._extract_tui_225_message(lines, 2) is None

    def test_225_ignores_indented_single_line_prompt_echo(self):
        """An indented echoed bullet must not be prepended when no blank line follows."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        output = "\n".join(
            [
                "▸ Credits: turn 0.08 • session 0.08 | Time: 1s",
                "  • Map the public endpoints.",
                "• There are two public endpoints.",
                "▸ Credits: turn 0.12 • session 0.20 | Time: 2s",
            ]
        )

        assert (
            provider.extract_last_message_from_script(output) == "There are two public endpoints."
        )

    def test_225_ignores_multiline_prompt_echo_bullets(self):
        """Every indented bullet in a multiline prompt echo is prompt, not reply."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        output = "\n".join(
            [
                "▸ Credits: turn 0.08 • session 0.08 | Time: 1s",
                "  • Map the public endpoints.",
                "  • Include their HTTP methods.",
                "• There are two public endpoints.",
                "▸ Credits: turn 0.12 • session 0.20 | Time: 2s",
            ]
        )

        assert (
            provider.extract_last_message_from_script(output) == "There are two public endpoints."
        )

    def test_225_colored_tool_bullet_is_not_part_of_final_reply(self):
        """The blue assistant bullet is the boundary even if a green tool row touches it."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        output = (
            "▸ Credits: turn 0.08 • session 0.08 | Time: 1s\n"
            "\x1b[38;2;0;215;135m•\x1b[39m Shell echo SLEEP-MARK\n"
            "\x1b[38;2;95;135;215m•\x1b[39m done\n"
            "▸ Credits: turn 0.12 • session 0.20 | Time: 2s\n"
        )

        message = provider.extract_last_message_from_script(output)

        assert message == "done"
        assert "SLEEP-MARK" not in message

    def test_225_colored_tool_block_without_assistant_reply_is_not_reply(self):
        """A green tool row must not be recycled as the assistant reply."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        output = (
            "▸ Credits: turn 0.08 • session 0.08 | Time: 1s\n"
            "────────────────────────────────────────────────────────────────────\n"
            "\x1b[38;2;0;215;135m•\x1b[39m Shell echo SLEEP-MARK\n"
            "    ╰ output:\n"
            "        SLEEP-MARK\n"
            "▸ Credits: turn 0.12 • session 0.20 | Time: 2s\n"
        )

        with pytest.raises(ValueError):
            provider.extract_last_message_from_script(output)

    # kiro-cli 2.29.0 rows, captured live on 2026-10-11: the reply bullet is
    # orange, not the blue of 2.25. A color-anchored extractor found no reply and
    # every handoff to a 2.29 worker failed with "No Kiro CLI assistant reply
    # found in colored 2.25 TUI output".
    KIRO_229_TURN = (
        "▸ Credits: turn 0.39 • session 1.97 | Time: 4s\n"
        "\x1b[38;2;128;128;128m•\x1b[39m \x1b[38;2;128;128;128mThought for 2s...\x1b[39m\n"
        "    \x1b[38;2;128;128;128m╰ All three results are in, so I can clean up.\x1b[39m\n"
        "\x1b[38;2;175;95;0m•\x1b[39m All three analyst results are in. Cleaning up.\n"
        "\x1b[38;2;0;135;95m•\x1b[39m delete_terminal\n"
        "    \x1b[38;2;98;98;98m╰ terminal_id=05c4d1fb\x1b[39m\n"
        "    \x1b[38;2;98;98;98m╰ output:\x1b[39m\n"
        '        {"success":true}\n'
        "\x1b[38;2;128;128;128m•\x1b[39m \x1b[38;2;128;128;128mThought for 1s...\x1b[39m\n"
        "    \x1b[38;2;128;128;128m╰ Now I can present the report.\x1b[39m\n"
        "\x1b[38;2;175;95;0m•\x1b[39m Here is the assembled report.\n"
        "\n"
        "  Statistical Analysis Report\n"
        "\n"
        "  - Mean: 3.0\n"
        "  - Median: 3.0\n"
        "\x1b[38;2;128;128;128m▸\x1b[39m \x1b[38;2;128;128;128m"
        "Credits: turn 1.01 • session 2.99 | Time: 22s\x1b[39m\n"
    )

    def test_229_reply_is_the_last_bullet_that_is_not_a_tool_or_thought_row(self):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        message = provider.extract_last_message_from_script(self.KIRO_229_TURN)

        assert message.startswith("Here is the assembled report.")
        assert "delete_terminal" not in message
        assert "Thought for" not in message

    def test_229_reply_keeps_its_lines(self):
        """The reply of a handoff (a report template) must keep its layout."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")

        message = provider.extract_last_message_from_script(self.KIRO_229_TURN)

        assert message.splitlines() == [
            "Here is the assembled report.",
            "",
            "  Statistical Analysis Report",
            "",
            "  - Mean: 3.0",
            "  - Median: 3.0",
        ]

    def test_229_collapsed_thought_row_is_not_the_reply(self):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        lines = [
            "▸ Credits: turn 0.08 • session 0.08 | Time: 1s",
            "• done",
            "• Thought for 1s...",
            "▸ Credits: turn 0.12 • session 0.20 | Time: 2s",
        ]

        assert provider._extract_tui_225_message(lines, 3) == "done"

    @pytest.mark.parametrize(
        "line",
        [
            "▸ Credits: 0.20 • Time: 29s",
            "▸ Credits: 0.24 - Time: 3s",
            "▸ Credits: turn 0.20 • session 0.20 | Time: 29s",
        ],
    )
    def test_credits_marker_accepts_both_shapes(self, line):
        assert re.search(TUI_CREDITS_PATTERN, line), line

    def test_credits_marker_still_needs_the_arrow_and_a_number(self):
        assert not re.search(TUI_CREDITS_PATTERN, "Credits: turn 0.20")
        assert not re.search(TUI_CREDITS_PATTERN, "▸ Credits: turn")


class TestKiroCli310Footer:
    """kiro-cli 3.10.3 (still current in 3.12.1, v2 engine) ends a turn with
    ``turn 0.49 credits · session 0.49 credits · 2s``: no "▸ Credits:" prefix,
    and the unit after each number. Before the 3.10 shape was accepted, a
    finished tool turn read IDLE forever and the reply came back as the
    "Trust All Tools active" band, so a handoff never returned the worker's
    answer.

    The fixtures are live kiro-cli 3.12.1 sessions (``chat --agent-engine v2
    --trust-all-tools``), one on a 160x50 pane and ``*_narrow_*`` on a 40x40
    pane: ``*_stream`` is the pipe-pane byte stream get_status reads,
    ``*_capture`` is ``capture-pane -e -p -S -2000``, the history the extractor
    reads. Host, user, path and auth text were replaced.
    """

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_finished_first_turn_is_completed(self, mock_tmux):
        """Pins existing behavior: on the base this frame already reads COMPLETED
        through the Check 6 separator fallback, not through the credits line."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(load_fixture("kiro_cli_tui_3_12_1_first_turn_stream.txt")) == (
            TerminalStatus.COMPLETED
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_finished_tool_turn_is_completed(self, mock_tmux):
        """The case that read IDLE before: the separator fallback cannot see
        a response box once a tool row and the footer band are on screen."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(load_fixture("kiro_cli_tui_3_12_1_tool_turn_stream.txt")) == (
            TerminalStatus.COMPLETED
        )

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_running_tool_after_a_finished_turn_is_processing(self, mock_tmux):
        """Pins existing behavior: Check 2 ("Kiro is working" with no idle prompt
        after it) returns PROCESSING before the credits check runs, on the base too.
        Kept so that the new footer, still in the buffer from the first turn,
        never ends the second."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(load_fixture("kiro_cli_tui_3_12_1_tool_working_stream.txt")) == (
            TerminalStatus.PROCESSING
        )

    def test_first_turn_extracts_the_one_word_reply(self):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_3_12_1_first_turn_capture.txt")
        )
        assert message == "zebra42"

    def test_tool_turn_extracts_only_the_latest_reply(self):
        """Not the earlier turn, the "▸ ran 1 command" row or the footer band."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_3_12_1_tool_turn_capture.txt")
        )
        assert message == "ALPHA7 BETA8"

    def test_multiline_reply_keeps_every_row(self):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_3_12_1_multiline_capture.txt")
        )
        assert [line.strip() for line in message.splitlines() if line.strip()] == [
            "Plan",
            "- one",
            "- two",
            "- three",
            "DONE99",
        ]

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_narrow_pane_tool_turn_is_completed(self, mock_tmux):
        """A 40-column pane wraps the footer after "session 0.53"."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        assert provider.get_status(
            load_fixture("kiro_cli_tui_3_12_1_narrow_tool_turn_stream.txt")
        ) == (TerminalStatus.COMPLETED)

    def test_narrow_pane_extracts_the_reply_above_the_wrapped_footer(self):
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_3_12_1_narrow_tool_turn_capture.txt")
        )
        assert message == "NARROW42"

    @pytest.mark.parametrize(
        "line",
        [
            "  turn 0.49 credits · session 0.49 credits · 2s",
            "\x1b[2K  turn 0.53 credits · session 1.02 credits · 8s",
            "  turn 0.53 credits · session 0.53",
        ],
    )
    def test_credits_marker_accepts_the_310_shape(self, line):
        assert re.search(TUI_CREDITS_PATTERN, line), line

    @pytest.mark.parametrize(
        "line",
        [
            "Each turn 3 credits are charged.",
            "turn 0.49 credits",
            "turn 0.49 credits · sessions are free",
            "session 0.49 credits · 2s",
        ],
    )
    def test_310_marker_needs_the_whole_turn_and_session_shape(self, line):
        """Prose that mentions credits is not a turn boundary."""
        assert not re.search(TUI_CREDITS_PATTERN, line), line

    def test_reply_that_quotes_the_footer_extracts_the_reply(self):
        """Live kiro-cli 3.14.0 capture (V3 default): the reply row quotes the
        footer mid-row. Unanchored, the extractor took that row as the previous
        turn's footer and raised instead of returning the reply."""
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        message = provider.extract_last_message_from_script(
            load_fixture("kiro_cli_tui_3_14_0_quoted_footer_capture.txt")
        )
        assert message == "The footer reads: turn 0.49 credits · session 0.49 credits · 2s END42"

    @pytest.mark.parametrize(
        "line",
        [
            "  turn 0.49 credits · session 0.49 credits · 2s",
            "  turn 0.53 credits · session 0.53",
        ],
    )
    def test_extractor_row_marker_accepts_a_footer_row(self, line):
        assert re.search(TUI_CREDITS_ROW_PATTERN, line), line

    @pytest.mark.parametrize(
        "line",
        [
            "• The footer reads: turn 0.49 credits · session 0.49 credits · 2s",
            "  ›Reply with this: turn 0.49 credits · session 0.49 credits · 2s",
        ],
    )
    def test_extractor_row_marker_ignores_a_quoted_footer(self, line):
        """A reply or echoed prompt that quotes the footer mid-row is not a turn boundary."""
        assert not re.search(TUI_CREDITS_ROW_PATTERN, line), line


class TestKiroExitCheckInterval:
    """The exit check reads the pane command, about 0.1 s of tmux calls (more
    inside a PTY proxy). A busy frame reads it at most every
    EXIT_CHECK_INTERVAL_S."""

    @staticmethod
    def _provider(mock_backend, pane_command):
        mock_backend.return_value.get_native_status.return_value = None
        mock_backend.return_value.get_pane_current_command.return_value = pane_command
        provider = KiroCliProvider("test1234", "test-session", "window-0", "developer")
        provider._initialized = True
        provider.shell_baseline = "zsh"
        return provider

    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_busy_reads_look_up_the_pane_once_per_interval(self, mock_backend):
        provider = self._provider(mock_backend, "kiro-cli")

        for _ in range(4):
            assert provider.get_status("● Reading files\n") == TerminalStatus.PROCESSING

        assert mock_backend.return_value.get_pane_current_command.call_count == 1

    @patch("cli_agent_orchestrator.providers.kiro_cli.time")
    @patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
    def test_exit_is_seen_after_the_interval(self, mock_backend, mock_time):
        from cli_agent_orchestrator.providers.kiro_cli import EXIT_CHECK_INTERVAL_S

        provider = self._provider(mock_backend, "kiro-cli")
        mock_time.monotonic.side_effect = [100.0, 100.0 + EXIT_CHECK_INTERVAL_S]

        assert provider.get_status("● Reading files\n") == TerminalStatus.PROCESSING
        mock_backend.return_value.get_pane_current_command.return_value = "zsh"
        assert provider.get_status("% \n") == TerminalStatus.IDLE
