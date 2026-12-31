"""Unit tests for the OpenCode CLI provider."""

import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.opencode_cli import (
    ANSI_CODE_PATTERN,
    COMPLETION_MARKER_PATTERN,
    IDLE_FOOTER_PATTERN,
    PERMISSION_PROMPT_PATTERN,
    PROCESSING_FOOTER_PATTERN,
    TOOL_CALL_IN_FLIGHT_PATTERN,
    USER_MESSAGE_PATTERN,
    OpenCodeCliProvider,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def mock_cli_probe():
    """Legacy provider tests must not depend on a locally installed binary."""
    with patch(
        "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major", return_value=1
    ):
        yield


def load_fixture(name: str) -> str:
    """Load a plain-text fixture file."""
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def load_ansi_fixture(name: str) -> str:
    """Load an ANSI-encoded fixture file."""
    return (FIXTURES_DIR / name).read_bytes().decode("utf-8", errors="replace")


def make_provider(
    agent_profile: str = "developer", model: str | None = None
) -> OpenCodeCliProvider:
    return OpenCodeCliProvider(
        terminal_id="test-tid",
        session_name="test-session",
        window_name="window-0",
        agent_profile=agent_profile,
        model=model,
    )


# ---------------------------------------------------------------------------
# (g) Regex patterns individually match expected substrings
# ---------------------------------------------------------------------------


class TestRegexPatterns:
    def test_user_message_pattern_matches_bar_indent(self):
        assert re.search(USER_MESSAGE_PATTERN, "┃  some user message", re.MULTILINE)

    def test_user_message_pattern_rejects_plain_text(self):
        assert not re.search(USER_MESSAGE_PATTERN, "  some agent message", re.MULTILINE)

    def test_completion_marker_pattern_matches_full_marker(self):
        assert re.search(COMPLETION_MARKER_PATTERN, "▣  Build · Big Pickle · 7.2s")

    def test_completion_marker_pattern_matches_minute_second_duration(self):
        # Responses > 60 s are formatted as "Nm Ns" by OpenCode.
        assert re.search(COMPLETION_MARKER_PATTERN, "▣  Data_analyst · Big Pickle · 1m 8s")
        assert re.search(COMPLETION_MARKER_PATTERN, "▣  Data_analyst · Big Pickle · 2m 30.5s")

    def test_completion_marker_pattern_rejects_incomplete(self):
        # No duration suffix → not a full completion marker
        assert not re.search(COMPLETION_MARKER_PATTERN, "▣  Build · Big Pickle")

    def test_completion_marker_pattern_matches_agent_name_with_spaces(self):
        # #806: OpenCode prints the agent's display name, which may contain spaces.
        assert re.search(
            COMPLETION_MARKER_PATTERN,
            "▣  Sisyphus - Ultraworker · GLM-4-Plus (OpenAI-compatible) · 45.0s",
        )
        assert re.search(COMPLETION_MARKER_PATTERN, "▣  Code Reviewer · Big Pickle · 1m 8s")

    def test_completion_marker_pattern_stays_on_one_line(self):
        # A stray ▣ on an earlier line must not start a match that runs on to the
        # next line's separator, or the marker's start moves up into the response.
        text = "     ▣ first item\n     ▣  Build · Big Pickle · 3.1s"
        matches = list(re.finditer(COMPLETION_MARKER_PATTERN, text))
        assert len(matches) == 1
        assert "\n" not in matches[0].group(0)

    def test_processing_footer_pattern_matches_esc_interrupt(self):
        assert re.search(PROCESSING_FOOTER_PATTERN, "⬝⬝⬝⬝  esc interrupt   ctrl+p commands")

    def test_idle_footer_pattern_matches_ctrl_p(self):
        assert re.search(IDLE_FOOTER_PATTERN, "tab agents  ctrl+p commands  • OpenCode")

    def test_permission_prompt_matches_permission_required(self):
        assert re.search(PERMISSION_PROMPT_PATTERN, "△  Permission required")

    def test_permission_prompt_matches_always_allow(self):
        assert re.search(PERMISSION_PROMPT_PATTERN, "△  Always allow")

    def test_tool_call_in_flight_matches_braille_spinner(self):
        assert re.search(TOOL_CALL_IN_FLIGHT_PATTERN, "  ⠋ Read /etc/hostname", re.MULTILINE)

    def test_ansi_code_pattern_strips_truecolor(self):
        # 24-bit truecolor sequence — must be stripped
        seq = "\x1b[38;2;255;100;50mHello\x1b[0m"
        clean = re.sub(ANSI_CODE_PATTERN, "", seq)
        assert clean == "Hello"


# ---------------------------------------------------------------------------
# (a) + (b)  get_status() per fixture
# ---------------------------------------------------------------------------


class TestGetStatusFromFixtures:
    """Verify get_status() returns the correct enum for each Phase 1 fixture.

    Merged event-driven contract: get_status(output) receives the StatusMonitor
    buffer STRING directly (providers no longer read tmux internally), so each
    test passes the fixture contents to get_status(...).
    """

    def test_idle_splash_returns_idle(self):
        output = load_fixture("opencode_cli_idle_splash.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_idle_splash_ansi_returns_idle(self):
        output = load_ansi_fixture("opencode_cli_idle_splash.ansi.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_processing_returns_processing(self):
        output = load_fixture("opencode_cli_processing.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_processing_ansi_returns_processing(self):
        output = load_ansi_fixture("opencode_cli_processing.ansi.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.PROCESSING

    def test_completed_returns_completed(self):
        output = load_fixture("opencode_cli_completed.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_completed_ansi_returns_completed(self):
        output = load_ansi_fixture("opencode_cli_completed.ansi.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.COMPLETED

    def test_permission_ansi_returns_waiting_user_answer(self):
        # ANSI fixture required: plain text loses the △ Permission required overlay.
        output = load_ansi_fixture("opencode_cli_permission.ansi.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.WAITING_USER_ANSWER

    def test_idle_post_completion_returns_idle(self):
        # Use plain fixture — ANSI variant reuses the completed frame (see OPENCODE_FIXTURES.md).
        output = load_fixture("opencode_cli_idle_post_completion.txt")
        provider = make_provider()
        assert provider.get_status(output) == TerminalStatus.IDLE

    def test_empty_output_returns_unknown(self):
        # native=None always falls through (no dispatch-timing guess); on tmux
        # the live-read fallback is a pass-through, so an empty buffer hits
        # OpenCode's own no-output default directly.
        provider = make_provider()
        assert provider.get_status("") == TerminalStatus.UNKNOWN

    def test_none_output_returns_unknown(self):
        provider = make_provider()
        assert provider.get_status(None) == TerminalStatus.UNKNOWN

    def test_unknown_output_returns_unknown_fallback(self):
        """Non-empty output with no recognizable pattern → UNKNOWN fallback.

        Exercises the final ``return TerminalStatus.UNKNOWN`` at the end of
        get_status(), distinct from the early return on empty/None output.
        """
        provider = make_provider()
        assert provider.get_status("random text without any tui markers") == TerminalStatus.UNKNOWN


class TestGetStatusFromScreen:
    """Pin OpenCode's pyte-rendered screen detector.

    The screen path receives escape-free viewport rows, so it should classify the
    same user-visible TUI markers without relying on the rolling raw buffer.
    """

    def test_idle_footer_returns_idle(self):
        provider = make_provider()

        assert provider.get_status_from_screen(["", "tab agents  ctrl+p commands  • OpenCode"]) == (
            TerminalStatus.IDLE
        )

    def test_processing_footer_returns_processing(self):
        provider = make_provider()

        assert provider.get_status_from_screen(["⬝⬝⬝⬝  esc interrupt   ctrl+p commands"]) == (
            TerminalStatus.PROCESSING
        )

    def test_stale_processing_footer_followed_by_idle_returns_idle(self):
        provider = make_provider()

        assert (
            provider.get_status_from_screen(
                [
                    "⬝⬝⬝⬝  esc interrupt",
                    "",
                    "tab agents  ctrl+p commands  • OpenCode",
                ]
            )
            == TerminalStatus.IDLE
        )

    def test_stale_processing_footer_followed_by_completion_returns_completed(self):
        provider = make_provider()

        assert (
            provider.get_status_from_screen(
                [
                    "⬝⬝⬝⬝  esc interrupt",
                    "Hello from OpenCode",
                    "▣  Build · Big Pickle · 7.2s",
                    "tab agents  ctrl+p commands  • OpenCode",
                ]
            )
            == TerminalStatus.COMPLETED
        )

    def test_completion_marker_followed_by_idle_returns_completed(self):
        provider = make_provider()

        assert (
            provider.get_status_from_screen(
                [
                    "Hello from OpenCode",
                    "▣  Build · Big Pickle · 7.2s",
                    "tab agents  ctrl+p commands  • OpenCode",
                ]
            )
            == TerminalStatus.COMPLETED
        )

    def test_completion_marker_with_spaced_agent_name_returns_completed(self):
        provider = make_provider()

        assert (
            provider.get_status_from_screen(
                [
                    "Hello from OpenCode",
                    "▣  Sisyphus - Ultraworker · GLM-4-Plus (OpenAI-compatible) · 45.0s",
                    "tab agents  ctrl+p commands  • OpenCode",
                ]
            )
            == TerminalStatus.COMPLETED
        )

    def test_permission_prompt_without_idle_returns_waiting_user_answer(self):
        provider = make_provider()

        assert provider.get_status_from_screen(["△  Permission required", "Allow command?"]) == (
            TerminalStatus.WAITING_USER_ANSWER
        )

    def test_blank_screen_returns_unknown(self):
        provider = make_provider()

        assert provider.get_status_from_screen(["", "   "]) == TerminalStatus.UNKNOWN

    def test_unrecognized_nonblank_screen_returns_unknown(self):
        provider = make_provider()

        assert provider.get_status_from_screen(["OpenCode is repainting"]) == TerminalStatus.UNKNOWN


# ---------------------------------------------------------------------------
# (c)  Stale ``esc interrupt`` + idle footer on later line → IDLE
# ---------------------------------------------------------------------------


class TestStaleEscInterruptGuard:
    """Verify position-aware guard: esc interrupt on earlier line + idle footer on later line → IDLE.

    Merged contract: get_status receives the buffer string directly.
    """

    def test_stale_esc_interrupt_returns_idle(self):
        # Synthetic: esc interrupt on line 0 (old frame), ctrl+p commands on line 2 (new frame).
        stale_output = (
            "   ⬝⬝⬝⬝  esc interrupt\n"
            "\n"
            "                  ctrl+p commands    • OpenCode 1.14.19"
        )
        provider = make_provider()
        assert provider.get_status(stale_output) == TerminalStatus.IDLE

    def test_same_line_esc_and_idle_returns_processing(self):
        # esc interrupt and ctrl+p commands on the same footer line → PROCESSING (normal case).
        same_line_output = (
            "   some content here\n"
            "   ⬝⬝⬝⬝  esc interrupt                     tab agents  ctrl+p commands    • OpenCode"
        )
        provider = make_provider()
        assert provider.get_status(same_line_output) == TerminalStatus.PROCESSING

    def test_stale_esc_followed_by_full_completion_returns_completed(self):
        # Stale esc interrupt line, then full completion marker + idle footer → COMPLETED.
        stale_to_completed = (
            "   ⬝⬝⬝⬝  esc interrupt\n"
            "\n"
            "   Hello there, friend!\n"
            "\n"
            "   ▣  Build · Big Pickle · 7.2s\n"
            "\n"
            "                  ctrl+p commands    • OpenCode 1.14.19"
        )
        provider = make_provider()
        assert provider.get_status(stale_to_completed) == TerminalStatus.COMPLETED


# ---------------------------------------------------------------------------
# (d)  extract_last_message_from_script()
# ---------------------------------------------------------------------------


class TestExtractLastMessage:
    """Verify message extraction from the completed fixture and synthetic output."""

    def test_extracts_response_from_completed_fixture(self):
        provider = make_provider()
        output = load_fixture("opencode_cli_completed.txt")
        result = provider.extract_last_message_from_script(output)
        assert "Hello" in result

    def test_strips_thinking_preamble(self):
        provider = make_provider()
        # Synthetic: Thinking: block before the actual response
        output = (
            "┃  say hello\n"
            "┃\n"
            "\n"
            "┃  Thinking: The user wants a greeting. Simple.\n"
            "\n"
            "     Hi there!\n"
            "\n"
            "     ▣  Build · Big Pickle · 3.1s\n"
        )
        result = provider.extract_last_message_from_script(output)
        assert "Thinking:" not in result
        assert "Hi there!" in result

    def test_raises_if_no_completion_marker(self):
        provider = make_provider()
        # No completion marker at all → first thing checked after ANSI strip.
        with pytest.raises(ValueError, match="No completion marker"):
            provider.extract_last_message_from_script("some random output without any markers")

    def test_raises_if_no_user_message_before_completion(self):
        provider = make_provider()
        # Completion marker present but no ┃  before it.
        output = "     ▣  Build · Big Pickle · 3.1s\n"
        with pytest.raises(ValueError, match="No user message"):
            provider.extract_last_message_from_script(output)

    def test_fallback_extracts_when_user_message_scrolled_off(self):
        provider = make_provider()
        # Simulate the 41-line TUI viewport where the user message has scrolled off the top.
        # Only the tail of the agent's response is visible, plus the completion marker and
        # the input box (┃ lines) below it. No ┃  appears before the completion marker.
        output = (
            "\n"
            "➜  cli-agent-orchestrator\n"  # shell prompt from 2-line tmux scrollback
            "     Response line 1.\n"
            "     Response line 2.\n"
            "\n"
            "     ▣  Developer · Big Pickle · 8s\n"
            "\n"
            "  ┃\n"
            "  ┃  Developer · Big Pickle OpenCode Zen\n"
        )
        result = provider.extract_last_message_from_script(output)
        # The whole answer: nothing leaks in from the shell prompt, and the two
        # lines stay two lines.
        assert result == "Response line 1.\nResponse line 2."

    @pytest.mark.parametrize(
        "load, name",
        [
            (load_fixture, "opencode_cli_completed.txt"),
            (load_ansi_fixture, "opencode_cli_completed.ansi.txt"),
        ],
    )
    def test_captured_answer_has_no_sidebar_text(self, load, name):
        # Real capture. The sidebar puts "13% used" on the row above the answer
        # and "$0.00 spent" on the answer's own row.
        result = make_provider().extract_last_message_from_script(load(name))
        assert result == "Hello there, friend!"

    @pytest.mark.parametrize("sidebar", [True, False])
    @pytest.mark.parametrize(
        "row, columns",
        [
            ("size  12  spent", 15),
            ("x" * 133, 133),  # up to the last column an answer can use
            ("x" * 130 + "  y", 133),  # a gap just before that column
            ("日本語" * 22, 132),  # each character takes two columns
            ("👨‍👩‍👧" * 60, 120),  # each emoji is five characters in two columns
            ("👨‍👩‍👧" * 25 + "  done", 56),
            ("⚠️" * 10 + "  done", 26),  # two characters that count one column alone
        ],
        ids=[
            "gaps",
            "full-width",
            "edge-gap",
            "cjk",
            "emoji",
            "gap-after-emoji",
            "emoji-variation",
        ],
    )
    def test_answer_beside_the_sidebar_is_kept_whole(self, row, columns, sidebar):
        # The real capture with another answer put in. Its answer column ends at
        # 138, where the bar under the input box ends; sidebar text starts at 142.
        screen = load_fixture("opencode_cli_completed.txt").split("\n")
        used, spent = " " * 142 + "13% used", " " * (142 - 5 - columns) + "$0.00 spent"
        if not sidebar:
            screen = [line[:138].rstrip() for line in screen]
            used = spent = ""
        screen[8:9] = ["     Result:", used, "     " + row + spent]
        result = make_provider().extract_last_message_from_script("\n".join(screen))
        assert result == f"Result:\n\n{row}"

    @pytest.mark.parametrize(
        "row, answer",
        [
            ("size\x07  12", "size  12"),  # a control character has no width
            ("  ╹▀▀▀  a small bar  of its own", "╹▀▀▀  a small bar  of its own"),
        ],
        ids=["control-character", "bar-in-the-answer"],
    )
    def test_sidebar_is_cut_beside_unusual_rows(self, row, answer):
        # Only the bar under the input box says where the answer column ends.
        screen = load_fixture("opencode_cli_completed.txt").split("\n")
        screen[8] = ("     " + row).ljust(142 + row.count("\x07")) + "$0.00 spent"
        result = make_provider().extract_last_message_from_script("\n".join(screen))
        assert result == answer

    def test_keeps_the_layout_of_a_code_answer(self):
        # Synthetic pane. Line breaks, blank lines, indentation and tabs are part
        # of the answer; other control characters and trailing spaces are not.
        output = (
            "  ┃\n"
            "  ┃  write it\n"
            "  ┃\n"
            "\n"
            "     Here it is:   \n"
            "\n"
            "     def f():\n"
            "         return\x07 1\r\n"
            "\n"
            "     - one\n"
            "     -\ttwo\x9b\n"
            "\n"
            "     ▣  Developer · Big Pickle · 8s\n"
        )
        result = make_provider().extract_last_message_from_script(output)
        assert result == "Here it is:\n\ndef f():\n    return 1\n\n- one\n-\ttwo"

    def test_strips_ansi_before_extraction(self):
        provider = make_provider()
        ansi_output = load_ansi_fixture("opencode_cli_completed.ansi.txt")
        result = provider.extract_last_message_from_script(ansi_output)
        # Should not contain raw ANSI sequences
        assert "\x1b[" not in result
        assert result.strip()

    def test_extract_skips_residual_bar_lines(self):
        """Residual ┃ lines inside raw_response are stripped by the agent-block loop.

        Constructs a raw_response slice whose first ``┃\\s{2}`` match anchors at the
        top but contains a bare ┃ line (followed by non-whitespace so the regex
        doesn't consume it) and a trailing blank line before the agent response.
        Exercises both the ``^\\s*┃`` branch and the ``not past_user_block and not
        line.strip()`` branch of the extraction loop.
        """
        provider = make_provider()
        output = (
            "┃  user msg\n"
            "  ┃Xstray-residual\n"  # residual ┃ line; does not match ┃\\s{2}
            "\n"  # blank after ┃-strip → past_user_block=False branch
            "     agent reply here\n"
            "\n"
            "     ▣  Build · Big Pickle · 3.1s\n"
        )
        result = provider.extract_last_message_from_script(output)
        assert "agent reply here" in result
        assert "stray-residual" not in result

    def test_extracts_reply_for_agent_name_with_spaces(self):
        # #806: an agent whose display name contains spaces.
        provider = make_provider()
        output = (
            "┃  say hello\n"
            "┃\n"
            "\n"
            "     Hi there!\n"
            "\n"
            "     ▣  Sisyphus - Ultraworker · Big Pickle · 3.1s\n"
        )
        result = provider.extract_last_message_from_script(output)
        assert "Hi there!" in result
        assert "Sisyphus" not in result

    def test_stray_marker_glyph_in_reply_does_not_truncate_it(self):
        # A reply line starting with ▣ must not be taken for the start of the
        # completion marker, or the lines before the real marker are lost.
        provider = make_provider()
        output = (
            "┃  list the steps\n"
            "┃\n"
            "\n"
            "     Steps:\n"
            "     ▣ first item\n"
            "     second item\n"
            "\n"
            "     ▣  Sisyphus - Ultraworker · Big Pickle · 3.1s\n"
        )
        result = provider.extract_last_message_from_script(output)
        assert "Steps:" in result
        assert "▣ first item" in result
        assert "second item" in result

    def test_extract_raises_when_response_is_empty(self):
        """Empty content between user bar and ▣ → ValueError.

        Exercises the ``if not result:`` guard after dedent/strip.
        """
        provider = make_provider()
        # User bar with nothing after it before the ▣ marker.
        output = "┃  \n     ▣  Build · Big Pickle · 3.1s\n"
        with pytest.raises(ValueError, match="Empty OpenCode response"):
            provider.extract_last_message_from_script(output)


# ---------------------------------------------------------------------------
# (e)  initialize() calls wait_until_status with timeout=120.0
# ---------------------------------------------------------------------------


class TestInitialize:
    @pytest.fixture(autouse=True)
    def startup_pane(self):
        with patch.object(OpenCodeCliProvider, "_check_startup", new=AsyncMock()):
            yield

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_success_returns_true(self, mock_tmux, mock_shell, mock_wait):
        mock_tmux.return_value.get_history.return_value = ""
        mock_shell.return_value = True
        mock_wait.return_value = True
        provider = make_provider()
        assert await provider.initialize() is True

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_uses_120s_timeout(self, mock_tmux, mock_shell, mock_wait):
        mock_tmux.return_value.get_history.return_value = ""
        mock_shell.return_value = True
        mock_wait.return_value = True
        provider = make_provider()
        await provider.initialize()
        _args, kwargs = mock_wait.call_args
        assert kwargs.get("timeout") == 120.0 or _args[2] == 120.0

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_sends_agent_flag(self, mock_tmux, mock_shell, mock_wait):
        mock_tmux.return_value.get_history.return_value = ""
        mock_shell.return_value = True
        mock_wait.return_value = True
        provider = make_provider(agent_profile="developer")
        await provider.initialize()
        sent_cmd = mock_tmux.return_value.send_keys.call_args[0][2]
        assert "--agent developer" in sent_cmd

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_includes_model_when_set(self, mock_tmux, mock_shell, mock_wait):
        mock_tmux.return_value.get_history.return_value = ""
        mock_shell.return_value = True
        mock_wait.return_value = True
        provider = make_provider(model="anthropic/claude-sonnet-4-6")
        await provider.initialize()
        sent_cmd = mock_tmux.return_value.send_keys.call_args[0][2]
        assert "--model anthropic/claude-sonnet-4-6" in sent_cmd

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_no_model_flag_when_unset(self, mock_tmux, mock_shell, mock_wait):
        mock_tmux.return_value.get_history.return_value = ""
        mock_shell.return_value = True
        mock_wait.return_value = True
        provider = make_provider(model=None)
        await provider.initialize()
        sent_cmd = mock_tmux.return_value.send_keys.call_args[0][2]
        assert "--model" not in sent_cmd

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_raises_on_shell_timeout(self, mock_tmux, mock_shell):
        mock_shell.return_value = False
        provider = make_provider()
        with pytest.raises(TimeoutError, match="Shell initialization timed out"):
            await provider.initialize()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_raises_on_opencode_timeout(self, mock_tmux, mock_shell, mock_wait):
        mock_tmux.return_value.get_history.return_value = ""
        mock_shell.return_value = True
        mock_wait.return_value = False
        provider = make_provider()
        with pytest.raises(TimeoutError, match="OpenCode CLI initialization timed out"):
            await provider.initialize()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_until_status")
    @patch("cli_agent_orchestrator.providers.opencode_cli.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.opencode_cli.get_backend")
    async def test_initialize_sets_env_vars_in_command(self, mock_tmux, mock_shell, mock_wait):
        mock_tmux.return_value.get_history.return_value = ""
        mock_shell.return_value = True
        mock_wait.return_value = True
        provider = make_provider()
        await provider.initialize()
        sent_cmd = mock_tmux.return_value.send_keys.call_args[0][2]
        assert "OPENCODE_DISABLE_AUTOUPDATE=1" in sent_cmd
        assert "OPENCODE_DISABLE_MOUSE=1" in sent_cmd
        assert "OPENCODE_CLIENT=cao" in sent_cmd
        assert "TERM=xterm-256color" in sent_cmd
        assert "OPENCODE_CONFIG=" in sent_cmd
        assert "OPENCODE_CONFIG_DIR=" in sent_cmd


# ---------------------------------------------------------------------------
# (f)  exit_cli() returns "/exit"
# ---------------------------------------------------------------------------


class TestExitCli:
    def test_exit_cli_returns_slash_exit(self):
        assert make_provider().exit_cli() == "/exit"


# ---------------------------------------------------------------------------
# Miscellaneous interface methods
# ---------------------------------------------------------------------------


class TestMiscInterface:
    def test_cleanup_sets_initialized_false(self):
        provider = make_provider()
        provider._initialized = True
        provider.cleanup()
        assert provider._initialized is False

    def test_get_idle_pattern_for_log_returns_ctrl_p_pattern(self):
        pattern = make_provider().get_idle_pattern_for_log()
        assert re.search(pattern, "tab agents  ctrl+p commands  • OpenCode")

    def test_paste_enter_count_is_one(self):
        assert make_provider().paste_enter_count == 1

    def test_extraction_tail_lines_is_2000(self):
        """extraction_tail_lines must be large enough for long-response agents."""
        assert make_provider().extraction_tail_lines == 2000

    def test_paste_submit_delay_is_1_0(self):
        """paste_submit_delay must exceed BaseProvider's 0.3s default to reduce
        Enter-swallowing after bracketed paste (see #479 and #496)."""
        assert make_provider().paste_submit_delay == 1.0

    def test_supports_direct_status_probe_is_true(self):
        """The deferred-init retry loop uses this opt-in flag to gate the
        capture-pane direct status probe; only OpenCode currently sets it."""
        assert make_provider().supports_direct_status_probe is True


# ---------------------------------------------------------------------------
# Provider manager registration
# ---------------------------------------------------------------------------


class TestProviderManagerRegistration:
    """ProviderManager.create_provider('opencode_cli', …) returns an OpenCodeCliProvider."""

    def test_create_provider_returns_opencode_instance(self):
        from cli_agent_orchestrator.providers.manager import ProviderManager

        pm = ProviderManager()
        provider = pm.create_provider(
            provider_type="opencode_cli",
            terminal_id="oc-test-tid",
            tmux_session="test-session",
            tmux_window="window-0",
            agent_profile="developer",
        )
        assert isinstance(provider, OpenCodeCliProvider)

    def test_unknown_provider_type_raises(self):
        from cli_agent_orchestrator.providers.manager import ProviderManager

        pm = ProviderManager()
        with pytest.raises(ValueError, match="Unknown provider type"):
            pm.create_provider(
                provider_type="nonexistent_provider",
                terminal_id="tid",
                tmux_session="s",
                tmux_window="w",
            )


# ---------------------------------------------------------------------------
# launch.py PROVIDERS_REQUIRING_WORKSPACE_ACCESS
# ---------------------------------------------------------------------------


class TestWorkspaceAccess:
    def test_opencode_cli_in_workspace_access_set(self):
        from cli_agent_orchestrator.cli.commands.launch import (
            PROVIDERS_REQUIRING_WORKSPACE_ACCESS,
        )

        assert "opencode_cli" in PROVIDERS_REQUIRING_WORKSPACE_ACCESS
