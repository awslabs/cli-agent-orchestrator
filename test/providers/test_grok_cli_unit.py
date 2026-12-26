"""Unit tests for the official xAI Grok Build CLI provider."""

import asyncio
import json
import os
import re
import shlex
import signal
import stat
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest
from wcwidth import wcswidth

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.grok_cli import (
    _STATUS_TAIL_CHARS,
    DIRECTORY_TRUST_PATTERN,
    GrokCliProvider,
    ProviderError,
)
from cli_agent_orchestrator.services.status_monitor import StatusMonitor, status_monitor
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def make_provider(
    *,
    terminal_id: str = "test-terminal",
    agent_profile: str | None = None,
    allowed_tools: list[str] | None = None,
    model: str | None = None,
    skill_prompt: str | None = None,
) -> GrokCliProvider:
    return GrokCliProvider(
        terminal_id,
        "test-session",
        "test-window",
        agent_profile,
        allowed_tools,
        model,
        skill_prompt,
    )


def _completed_turn(query: str, response: str, *, raw: bool = False) -> str:
    """Build a minimal Grok completion screen for status regressions."""

    if raw:
        return (
            f"     ❯ {query}\n\n{response}\n\n"
            "\x1b[38;6H\x1b[2mWorked for 2.0s\x1b[38;220H\x1b[22m"
            "█                               █\x1b[49;22H"
            "\x1b[1mCtrl+x\x1b[22m:shortcuts"
        )
    return (
        f"     ❯ {query}\n\n{response}\n\n"
        "     Worked for 2.0s\n\n"
        "  Shift+Tab:mode  │  Ctrl+x:shortcuts"
    )


def _scrollable_completed_turn(query: str, response: str) -> str:
    """Grok 1.0.41 fills the rightmost viewport column while scrolled."""

    return "\n".join(
        [
            f"     ❯ {query}",
            "",
            f"     {response}     9:34 PM"
            + " " * (219 - wcswidth(f"     {response}     9:34 PM"))
            + "█",
            " ".ljust(219) + "█",
            "     Worked for 2.5s".ljust(219) + "█",
            *[" ".ljust(219) + "█"] * 28,
            "  ╭" + "─" * 214 + "╮",
            "  │ ❯" + " " * 212 + "│",
            "  Shift+Tab:mode  │  Ctrl+x:shortcuts",
        ]
    )


@pytest.mark.parametrize("current_query", ["second query", "first query"])
def test_scrollbar_capture_recovers_distinct_turn_and_rejects_predecessor(current_query):
    provider = make_provider()
    provider.mark_input_received()
    first = _completed_turn("first query", "first answer")
    assert provider.get_status(first) == TerminalStatus.COMPLETED
    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    assert (
        provider.get_status(f"     ❯ {current_query}\nWaiting for response…\nEsc:cancel")
        == TerminalStatus.PROCESSING
    )
    completed = _scrollable_completed_turn(current_query, "second answer")
    expected = (
        TerminalStatus.COMPLETED if current_query == "second query" else TerminalStatus.PROCESSING
    )
    assert provider.probe_stale_processing_capture(completed) == expected
    assert provider.probe_stale_processing_capture(completed) == expected
    assert provider.commit_stale_processing_capture(completed, expected) is True


@pytest.mark.parametrize("response", ["grok-followup-42", "😀 中文 e\u0301"])
def test_extract_scrollable_completion_removes_padding_scrollbar_and_timestamp(response):
    completed = _scrollable_completed_turn("second query", response)
    assert make_provider().extract_last_message_from_script(completed) == response


def test_extract_preserves_response_block_without_scrollbar_evidence():
    completed = _completed_turn("query", "     literal block █")
    assert make_provider().extract_last_message_from_script(completed) == "literal block █"


def test_extract_preserves_repeated_literal_blocks_away_from_right_edge():
    completed = _completed_turn("query", "     █\n     █\n     █")
    completed += "\n  ╭" + "─" * 214 + "╮"
    assert make_provider().extract_last_message_from_script(completed) == "█\n█\n█"


@pytest.mark.parametrize("pane_query", ["Calculate 9 times 7", "first query"])
def test_cell_redrawn_dispatch_echo_binds_only_matching_current_completion(pane_query):
    provider = make_provider()
    provider.mark_input_received()
    assert (
        provider.get_status(_completed_turn("first query", "first answer"))
        == TerminalStatus.COMPLETED
    )
    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    provider.record_dispatched_message("Calculate 9 times 7")
    # Actual pipe-pane echo has no leading query marker or complete rendered
    # row. A busy marker follows the exact text being dispatched.
    raw = "Calculate9times7Enter:send\x1b[20;4H⠦ Waiting for response…\nEsc:cancel"
    assert provider.get_status(raw) == TerminalStatus.PROCESSING
    assert provider._current_turn_query_identity == "❯Calculate9times7"
    completed = _scrollable_completed_turn(pane_query + "      9:49 PM", "answer")
    expected = (
        TerminalStatus.COMPLETED
        if pane_query == "Calculate 9 times 7"
        else TerminalStatus.PROCESSING
    )
    assert provider.probe_stale_processing_capture(completed) == expected


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
@pytest.mark.parametrize("observed_query", ["first query", "second query", "third query"])
def test_two_captures_attribute_busy_query_to_recorded_dispatch(
    mock_pm, mock_get_backend, observed_query
):
    """A delayed A frame after completed A/B must not complete dispatched C."""

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    mock_get_backend.return_value = backend
    provider = make_provider()
    mock_pm.get_provider.return_value = provider
    monitor = StatusMonitor()

    def dispatch(query):
        monitor.notify_input_sent("test-terminal", assume_processing=True)
        monitor.clear_rolling_buffer("test-terminal", provider)
        provider.mark_input_received()
        provider.record_dispatched_message(query)

    for query in ("first query", "second query"):
        dispatch(query)
        monitor._process_chunk(
            "test-terminal", f"     ❯ {query}\nWaiting for response…\nEsc:cancel\n"
        )
        monitor._process_chunk("test-terminal", _completed_turn(query, "answer"))
        assert monitor.get_status("test-terminal") == TerminalStatus.COMPLETED

    predecessor_identity = provider._last_completion_identity
    dispatch("third query")
    # The new paste may have been dropped. Both A and B can repaint after the
    # reset; being distinct from immediate predecessor B cannot attribute A.
    monitor._process_chunk(
        "test-terminal", f"     ❯ {observed_query}\nWaiting for response…\nEsc:cancel"
    )
    monitor._buffer_changed_at["test-terminal"] = -1000.0
    backend.get_history.return_value = _completed_turn(observed_query, "answer")

    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    monitor._last_stale_capture_check["test-terminal"] = None
    expected = (
        TerminalStatus.COMPLETED if observed_query == "third query" else TerminalStatus.PROCESSING
    )
    assert monitor.get_status("test-terminal") == expected
    assert monitor._last_status["test-terminal"] == expected
    assert backend.get_history.call_count == 2
    if expected == TerminalStatus.PROCESSING:
        assert provider._turn_activity_seen is False
        assert provider._current_turn_query_identity is None
        assert provider._last_completion_identity == predecessor_identity


def test_old_busy_query_cannot_replace_attributed_current_dispatch():
    provider = make_provider()
    provider.mark_input_received()
    assert (
        provider.get_status(_completed_turn("second query", "answer")) == TerminalStatus.COMPLETED
    )
    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    provider.record_dispatched_message("third query")
    assert (
        provider.get_status("     ❯ third   query     9:49 PM\nWaiting for response…\nEsc:cancel")
        == TerminalStatus.PROCESSING
    )
    assert provider._current_turn_query_identity == "❯thirdquery"

    assert (
        provider.get_status("     ❯ first query\nWaiting for response…\nEsc:cancel")
        == TerminalStatus.PROCESSING
    )
    assert provider._turn_activity_seen is True
    assert provider._current_turn_query_identity == "❯thirdquery"
    assert (
        provider.probe_stale_processing_capture(_completed_turn("first query", "answer"))
        == TerminalStatus.PROCESSING
    )
    assert (
        provider.probe_stale_processing_capture(_completed_turn("third query", "answer"))
        == TerminalStatus.COMPLETED
    )


@pytest.mark.parametrize(
    ("previous_query", "dispatched_query", "observed_query"),
    [
        ("third query", "third query", "third query"),
        ("third", "third query", "third query"),
        ("third query extended", "third query", "third query"),
        ("second query", "third query extended", "third query"),
        ("second query", "third query", "third query extended"),
    ],
)
def test_recorded_dispatch_does_not_disambiguate_repeated_or_prefix_queries(
    previous_query, dispatched_query, observed_query
):
    provider = make_provider()
    provider.mark_input_received()
    assert (
        provider.get_status(_completed_turn(previous_query, "answer")) == TerminalStatus.COMPLETED
    )
    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    provider.record_dispatched_message(dispatched_query)
    assert (
        provider.get_status(f"     ❯ {observed_query}\nWaiting for response…\nEsc:cancel")
        == TerminalStatus.PROCESSING
    )
    assert provider._turn_activity_seen is False
    assert provider._current_turn_query_identity is None
    assert (
        provider.probe_stale_processing_capture(_completed_turn(observed_query, "new answer"))
        == TerminalStatus.PROCESSING
    )


def test_dispatched_text_without_busy_evidence_cannot_complete_current_turn():
    provider = make_provider()
    provider.mark_input_received()
    assert (
        provider.get_status(_completed_turn("first query", "first answer"))
        == TerminalStatus.COMPLETED
    )
    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    provider.record_dispatched_message("Calculate 9 times 7")
    provider.get_status("Calculate9times7Enter:send\nCtrl+x:shortcuts")
    assert provider._turn_activity_seen is False
    assert (
        provider.probe_stale_processing_capture(_completed_turn("Calculate 9 times 7", "answer"))
        == TerminalStatus.PROCESSING
    )


def test_current_timestamp_cannot_make_repeated_query_distinct():
    provider = make_provider()
    provider.mark_input_received()
    assert (
        provider.get_status(_completed_turn("repeat query     9:48 PM", "answer"))
        == TerminalStatus.COMPLETED
    )
    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    provider.record_dispatched_message("repeat query")
    assert (
        provider.get_status("repeatqueryEnter:send\nWaiting for response…\nEsc:cancel")
        == TerminalStatus.PROCESSING
    )
    assert provider._turn_activity_seen is False
    assert (
        provider.probe_stale_processing_capture(
            _completed_turn("repeat query     9:49 PM", "answer")
        )
        == TerminalStatus.PROCESSING
    )


def test_prompt_submission_and_lifecycle_properties():
    provider = make_provider()
    assert provider.paste_enter_count == 1
    assert provider.paste_submit_delay == 0.4
    assert provider.blocks_orchestrated_input_while_waiting_user_answer is True
    assert provider.exit_cli() == "/quit"
    assert provider.supports_screen_detection is False
    assert provider.supports_direct_status_probe is False
    assert provider.supports_stale_processing_capture is True


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("grok_cli_idle.txt", TerminalStatus.IDLE),
        ("grok_cli_processing.txt", TerminalStatus.PROCESSING),
        ("grok_cli_permission.txt", TerminalStatus.WAITING_USER_ANSWER),
        ("grok_cli_login.txt", TerminalStatus.WAITING_USER_ANSWER),
        ("grok_cli_telemetry_banner.txt", TerminalStatus.IDLE),
        ("grok_cli_error.txt", TerminalStatus.ERROR),
    ],
)
def test_status_fixtures(fixture, expected):
    assert make_provider().get_status(load_fixture(fixture)) == expected


def test_completed_requires_dispatched_turn():
    provider = make_provider()
    completed = load_fixture("grok_cli_completed.txt")
    assert provider.get_status(completed) == TerminalStatus.IDLE
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED


def test_processing_wins_even_when_empty_composer_is_visible():
    output = load_fixture("grok_cli_processing.txt")
    assert "│ ❯" in output
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_stale_processing_before_current_completion_is_ignored():
    provider = make_provider()
    provider.mark_input_received()
    output = "Waiting for response…\nEsc:cancel\n" + load_fixture("grok_cli_completed.txt")
    assert provider.get_status(output) == TerminalStatus.COMPLETED


def test_stale_permission_and_error_before_current_ready_are_ignored():
    output = (
        load_fixture("grok_cli_permission.txt")
        + "\nError: old transient error\n"
        + load_fixture("grok_cli_idle.txt")
    )
    assert make_provider().get_status(output) == TerminalStatus.IDLE


def _limit_picker() -> str:
    """Build the boxed usage-limit picker as captured on grok 1.0.13."""

    return (
        "  ┃  You hit your weekly limit.\n"
        "  ┃\n"
        "  ┃  1 (○) Upgrade tier      Upgrade to a higher tier for more usage\n"
        "  ┃  2 (○) Buy more credits  Purchase credits to keep using Grok Build\n"
        "  ┃  3 (○) Try Again         Resubmit the last prompt once you have usage again\n"
        "  ┃\n"
        "  ┃  ↑/↓ navigate · y copy                                                Enter:submit\n"
        "  ┃\n"
        "  Tab:next answer  │  Esc:scrollback  │  Shift+x:dismiss\n"
    )


def _raw_limit_picker() -> str:
    """The same picker as grok writes it to the pipe-pane FIFO.

    Cursor-positioned cells and SGR runs, not pre-rendered text, so callers
    exercise ``strip_terminal_escapes`` the way ``StatusMonitor`` does.
    """

    return (
        "\x1b[30;1H\x1b[38;5;203m┃\x1b[6G\x1b[1mYou hit your weekly limit.\x1b[0m"
        "\x1b[31;1H\x1b[38;5;203m┃\x1b[0m"
        "\x1b[32;1H\x1b[38;5;203m┃\x1b[6G\x1b[0m1 (○) Upgrade tier"
        "\x1b[32GUpgrade to a higher tier for more usage"
        "\x1b[33;1H\x1b[38;5;203m┃\x1b[6G\x1b[0m2 (○) Buy more credits"
        "\x1b[32GPurchase credits to keep using Grok Build"
        "\x1b[34;1H\x1b[38;5;203m┃\x1b[6G\x1b[0m3 (○) Try Again"
        "\x1b[32GResubmit the last prompt once you have usage again"
        "\x1b[35;1H\x1b[38;5;203m┃\x1b[6G\x1b[2m↑/↓ navigate · y copy"
        "\x1b[70GEnter:submit\x1b[0m"
        "\x1b[36;1H\x1b[2mTab:next answer\x1b[22G│\x1b[25GEsc:scrollback"
        "\x1b[42G│\x1b[45GShift+x:dismiss\x1b[0m"
    )


def _raw_generic_picker() -> str:
    """A picker with the same 1.0.13 footers but no usage-limit refusal."""

    return (
        "\x1b[30;1H\x1b[38;5;203m┃\x1b[6G\x1b[1mPick an option\x1b[0m"
        "\x1b[31;1H\x1b[38;5;203m┃\x1b[6G\x1b[0m1 (○) Option A"
        "\x1b[32;1H\x1b[38;5;203m┃\x1b[6G\x1b[0m2 (○) Option B"
        "\x1b[33;1H\x1b[38;5;203m┃\x1b[6G\x1b[2m↑/↓ navigate · y copy"
        "\x1b[70GEnter:submit\x1b[0m"
        "\x1b[34;1H\x1b[2mTab:next answer\x1b[22G│\x1b[25GEsc:scrollback"
        "\x1b[42G│\x1b[45GShift+x:dismiss\x1b[0m"
    )


def _raw_processing_frame() -> str:
    """The spinner redraw grok emits while a turn is actually running."""

    return (
        "\x1b[40;1H\x1b[2m⠦\x1b[4GWaiting for response… 0.7s\x1b[0m"
        "\x1b[49;1H\x1b[2mShift+Tab:mode\x1b[20G│\x1b[23GEsc:cancel\x1b[0m"
    )


def test_weekly_limit_picker_after_stale_waiting_is_error():
    """grok 1.0.13's weekly-limit picker classifies as ERROR so a blocking
    handoff fails immediately instead of reporting PROCESSING until timeout.

    Guards the issue #756 regression: the stale "Waiting for response…"/
    "Esc:cancel" PROCESSING marker left by the turn that hit the limit still
    precedes the picker in the buffer, and the picker's own footer
    ("Tab:next answer"/"Enter:submit") also matches WAITING_USER_PATTERN, so
    this pane previously reported PROCESSING indefinitely.
    """
    output = "Waiting for response…\nEsc:cancel\n" + _limit_picker()
    assert make_provider().get_status(output) == TerminalStatus.ERROR


def test_generic_picker_with_tab_next_answer_is_waiting_user_answer():
    """A picker of the same shape but without the limit refusal stays
    WAITING_USER_ANSWER.

    Guards against the limit-picker ERROR check widening into "any picker
    carrying a Tab:next answer / Enter:submit footer is an error".
    """
    picker = (
        "  ┃  Pick an option\n"
        "  ┃\n"
        "  ┃  1 (○) Option A\n"
        "  ┃  2 (○) Option B\n"
        "  ┃\n"
        "  ┃  ↑/↓ navigate · y copy                                                Enter:submit\n"
        "  ┃\n"
        "  Tab:next answer  │  Esc:scrollback  │  Shift+x:dismiss\n"
    )
    assert make_provider().get_status(picker) == TerminalStatus.WAITING_USER_ANSWER


def test_raw_limit_picker_after_stale_processing_is_error():
    """The captured picker still classifies as ERROR when fed as a raw frame.

    Positive control for the recency ordering added below: the picker is the
    newest structure in the append-only buffer, so the stale
    "Waiting for response…"/"Esc:cancel" marker of the turn that hit the limit
    must not pull the pane back to PROCESSING.
    """
    output = _raw_processing_frame() + _raw_limit_picker()
    assert make_provider().get_status(output) == TerminalStatus.ERROR


def test_limit_picker_erased_by_clear_screen_before_processing_is_processing():
    """A limit picker that ``ESC[2J ESC[H`` erased must not beat the frame that
    replaced it.

    Guards the P2 review finding: the raw FIFO buffer is append-only and
    ``strip_terminal_escapes`` drops the erase sequence without removing the
    picker text, so the boxed refusal and its own footer still match here. Only
    position distinguishes them, so the limit-picker ERROR check is ordered
    against ``last_processing``; base (pre-PR) behavior for this frame is
    PROCESSING and this must match it.
    """
    output = _raw_limit_picker() + "\x1b[2J\x1b[H" + _raw_processing_frame()
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_limit_picker_erased_by_home_and_erase_to_end_before_processing_is_processing():
    """Same regression as above for the home-plus-erase-to-end redraw form.

    ``ESC[H ESC[J`` clears from the cursor to the end of the screen instead of
    clearing the whole screen; both leave the erased picker in the raw buffer,
    so both must fall through to the newer processing frame.
    """
    output = _raw_limit_picker() + "\x1b[H\x1b[J" + _raw_processing_frame()
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_quoted_limit_picker_panel_before_processing_is_processing():
    """A full boxed-panel quotation of the refusal cannot abort a live turn.

    Guards the review's second reproduction: an assistant answer that reprints
    the whole panel -- box glyphs, options and picker footers -- satisfies the
    structural check, so the ERROR branch must still lose to the processing
    evidence that follows it.
    """
    output = (
        "     ❯ Show me exactly what grok prints when the quota runs out.\n\n"
        "    It draws this panel:\n\n" + _limit_picker() + "\n" + _raw_processing_frame()
    )
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_generic_picker_erased_before_processing_is_processing():
    """An erased ordinary picker must not report WAITING_USER_ANSWER over a
    live turn either.

    Guards the companion half of the P2 finding: the 1.0.13 footers
    ("Tab:next answer"/"Enter:submit") are classified through their own check
    ordered against ``last_processing`` rather than being added to
    ``WAITING_USER_PATTERN``, whose branch is gated only against completion and
    ready evidence.
    """
    output = _raw_generic_picker() + "\x1b[2J\x1b[H" + _raw_processing_frame()
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_old_error_then_current_processing_is_processing():
    """A stale "Error:" line must not abort a turn that is still running.

    Guards the ordering of the generic ERROR check against newer processing
    evidence: an earlier error followed by a live "Waiting for response…"/
    "Esc:cancel" frame is PROCESSING, not ERROR.
    """
    output = "Error: transient tool failure\n" + "⠦ Waiting for response… 0.7s\nEsc:cancel\n"
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_quoted_weekly_limit_prose_without_picker_is_processing():
    """Assistant prose quoting the limit sentence must not classify as ERROR.

    Guards the structural anchor on the limit pattern: only the boxed picker
    line (plus a picker footer after it) counts, never an arbitrary transcript
    substring during a working turn.
    """
    output = (
        "     ❯ What does grok print once the quota runs out?\n\n"
        '    It answers with "You hit your weekly limit." and offers three choices.\n\n'
        "    ⠦ Waiting for response… 0.7s\n"
        "  Shift+Tab:mode  │  Esc:cancel\n"
    )
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_old_error_then_current_ready_footer_is_idle():
    """A stale "Error:" line followed by a current ready footer stays IDLE.

    Guards the unchanged base behavior for the plain old-error case that has
    no picker and no newer processing marker.
    """
    output = "Error: old transient error\n" + load_fixture("grok_cli_idle.txt")
    assert make_provider().get_status(output) == TerminalStatus.IDLE


def test_old_idle_then_current_processing_is_processing():
    output = load_fixture("grok_cli_idle.txt") + "\n" + load_fixture("grok_cli_processing.txt")
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_unknown_and_empty_output():
    provider = make_provider()
    assert provider.get_status("") == TerminalStatus.UNKNOWN
    assert provider.get_status(None) == TerminalStatus.UNKNOWN
    assert provider.get_status("unrecognized live screen") == TerminalStatus.UNKNOWN


def test_ansi_and_cursor_sequences_are_normalized_for_status():
    output = "\x1b[2J\x1b[1G\x1b[32m⠦ Waiting for response…\x1b[0m\nEsc:cancel"
    assert make_provider().get_status(output) == TerminalStatus.PROCESSING


def test_raw_cursor_positioned_idle_composer_from_live_pipe_pane():
    """Grok positions │, ❯, │ with separate CUP sequences in raw logs."""
    output = load_fixture("grok_cli_idle.raw.ansi.txt")
    assert make_provider().get_status(output) == TerminalStatus.IDLE


def test_raw_cursor_positioned_completion_overrides_stale_processing():
    """Worked-for is CUP-positioned mid-redraw in Grok's append-only log."""
    provider = make_provider()
    provider.mark_input_received()
    output = load_fixture("grok_cli_completed.raw.ansi.txt")
    assert provider.get_status(output) == TerminalStatus.COMPLETED


def test_live_raw_completion_with_block_cursor_before_footer_is_completed():
    """Grok 1.0.0 pipe-pane output places a block cursor before Ctrl+x."""
    provider = make_provider()
    provider.mark_input_received()
    output = (
        "\x1b[38;6H\x1b[2mWorked for 24s\x1b[38;220H\x1b[22m"
        "█                               █\x1b[49;22H"
        "\x1b[1mCtrl+x\x1b[22m:shortcuts"
    )
    assert provider.get_status(output) == TerminalStatus.COMPLETED


def test_worked_for_prose_and_composer_without_footer_is_not_completion():
    provider = make_provider()
    provider.mark_input_received()
    output = "     ❯ Question\nanswer\nWorked for 24s\n│ ❯ │"
    assert provider.get_status(output) == TerminalStatus.PROCESSING


def test_second_turn_prose_cannot_replace_stale_completion_fingerprint():
    provider = make_provider()
    provider.mark_input_received()
    first = load_fixture("grok_cli_completed.txt")
    assert provider.get_status(first) == TerminalStatus.COMPLETED

    provider.mark_input_received()
    output = (
        first
        + "\n     ❯ New question\n"
        + "     The benchmark Worked for 2.0s total\n"
        + "  Shift+Tab:mode  │  Ctrl+x:shortcuts\n"
    )
    assert provider.get_status(output) == TerminalStatus.PROCESSING


@pytest.mark.parametrize(
    "prose",
    [
        "The benchmark Worked for 2.0s total",
        "- Worked for 2.0s on parsing",
    ],
)
def test_worked_for_prose_during_active_turn_is_not_completion(prose):
    provider = make_provider()
    provider.mark_input_received()
    output = f"Waiting for response…\n{prose}\n│❯│\nEsc:cancel"
    assert provider.get_status(output) == TerminalStatus.PROCESSING


def test_evicted_raw_completion_ordinal_does_not_match_tail_prose():
    """A raw marker outside the 8 KiB tail must not complete same-duration prose."""

    provider = make_provider()
    provider.mark_input_received()
    old_raw = _completed_turn("first question", "first answer", raw=True)
    padding = ("padding line that evicts prior chrome\n") * 400
    current = (
        "Waiting for response…\n"
        "     ❯ second question\n"
        "     The benchmark Worked for 2.0s total\n"
        "  Shift+Tab:mode  │  Ctrl+x:shortcuts\n"
    )
    output = f"{old_raw}\n{padding}{current}"
    clean = strip_terminal_escapes(output)
    tail = clean[-_STATUS_TAIL_CHARS:]
    assert "first question" not in tail
    assert tail.count("Worked for 2.0s") == 1
    assert "The benchmark Worked for 2.0s total" in tail
    assert provider.get_status(output) == TerminalStatus.PROCESSING


def test_dispatch_before_new_output_does_not_false_complete():
    provider = make_provider()
    provider.mark_input_received()
    assert provider.get_status(load_fixture("grok_cli_idle.txt")) == TerminalStatus.PROCESSING


def test_second_dispatch_does_not_re_report_previous_completion():
    provider = make_provider()
    completed = load_fixture("grok_cli_completed.txt")
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.PROCESSING
    assert provider.get_status(load_fixture("grok_cli_processing.txt")) == TerminalStatus.PROCESSING
    assert provider.get_status(load_fixture("grok_cli_second_turn.txt")) == TerminalStatus.COMPLETED


def test_stale_completion_guard_remains_armed_after_processing_frame():
    provider = make_provider()
    first = load_fixture("grok_cli_completed.txt")
    provider.mark_input_received()
    assert provider.get_status(first) == TerminalStatus.COMPLETED
    provider.mark_input_received()
    assert provider.get_status(load_fixture("grok_cli_processing.txt")) == TerminalStatus.PROCESSING
    # A delayed/stale raw-buffer frame from turn one must not finish turn two.
    assert provider.get_status(first) == TerminalStatus.PROCESSING


def test_previous_completion_before_new_turn_activity_stays_processing():
    provider = make_provider()
    completed = _completed_turn("first", "first response")
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED

    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.PROCESSING


def test_processing_then_stale_completion_then_new_completion():
    provider = make_provider()
    first = _completed_turn("first", "first response")
    provider.mark_input_received()
    assert provider.get_status(first) == TerminalStatus.COMPLETED

    provider.mark_input_received()
    assert provider.get_status("Waiting for response…\nEsc:cancel") == TerminalStatus.PROCESSING
    assert provider.get_status(first) == TerminalStatus.PROCESSING
    second = first + "\n" + _completed_turn("second", "second response")
    assert provider.get_status(second) == TerminalStatus.COMPLETED


def test_long_distinct_turns_with_identical_duration_complete():
    provider = make_provider()
    first = _completed_turn("first question", "a" * 9_100)
    provider.mark_input_received()
    assert provider.get_status(first) == TerminalStatus.COMPLETED

    provider.mark_input_received()
    second = first + "\n" + _completed_turn("second question", "b" * 9_100)
    assert provider.get_status(second) == TerminalStatus.COMPLETED


def test_identical_completion_marker_survives_rolling_buffer_eviction():
    """A shifted stale marker must not pin a later long turn in PROCESSING."""

    provider = make_provider()
    buffer_limit = 1_024
    first = _completed_turn("first question", "a" * (buffer_limit + 200))[-buffer_limit:]
    second = _completed_turn("second question", "b" * (buffer_limit + 200))[-buffer_limit:]
    # Both retained suffixes have lost their query/response identity; only the
    # identical ``Worked for 2.0s`` completion chrome remains.
    assert "first question" not in first
    assert "second question" not in second

    with patch(
        "cli_agent_orchestrator.services.settings_service.get_server_settings",
        return_value={"state_buffer_max": buffer_limit},
    ):
        provider.mark_input_received()
        assert provider.get_status(first) == TerminalStatus.COMPLETED

        provider.mark_input_received()
        processing = (first + "\nWaiting for response…\nEsc:cancel")[-buffer_limit:]
        assert provider.get_status(processing) == TerminalStatus.PROCESSING
        assert provider.get_status(second) == TerminalStatus.COMPLETED


def test_byte_identical_consecutive_turns_have_distinct_generations():
    provider = make_provider()
    completed = _completed_turn("repeat exactly", "same response")
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED

    provider.mark_input_received()
    assert provider.get_status(completed + "\n" + completed) == TerminalStatus.COMPLETED


def test_buffer_clear_generation_rejects_coalesced_identical_completion_replay():
    """A busy frame in a fresh generation is NOT ownership of the new turn.

    This drives the same order used by ``terminal_service.send_input``:
    completed first turn, arm StatusMonitor, clear its rolling buffer while
    notifying Grok, mark the input received, then receive one FIFO chunk with
    both a processing marker and a BYTE-IDENTICAL completion. A dropped paste
    whose old busy frame and finished frame are replayed after the clear
    produces exactly those bytes, and the stream coordinate space restarts at
    the reset, so neither the generation change nor the spinner proves which
    turn drew them. The completion must therefore stay PROCESSING.
    """

    provider = make_provider()
    monitor = StatusMonitor()
    completed = _completed_turn("repeat exactly", "same response")
    coalesced = f"Waiting for response…\nEsc:cancel\n{completed}"

    with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as manager:
        manager.get_provider.return_value = provider

        provider.mark_input_received()
        monitor._process_chunk("test-terminal", completed)
        assert monitor._last_status["test-terminal"] == TerminalStatus.COMPLETED
        assert provider._last_completion_identity is not None

        monitor.notify_input_sent("test-terminal")
        monitor.clear_rolling_buffer("test-terminal", provider)
        provider.mark_input_received()
        monitor._process_chunk("test-terminal", coalesced)
        assert monitor._last_status["test-terminal"] == TerminalStatus.PROCESSING


def test_buffer_clear_generation_rejects_stale_identical_completion_without_activity():
    """An old completed screen after clear is not proof a new turn completed."""

    provider = make_provider()
    monitor = StatusMonitor()
    completed = _completed_turn("repeat exactly", "same response")

    with patch("cli_agent_orchestrator.services.status_monitor.provider_manager") as manager:
        manager.get_provider.return_value = provider

        provider.mark_input_received()
        monitor._process_chunk("test-terminal", completed)
        assert monitor._last_status["test-terminal"] == TerminalStatus.COMPLETED

        monitor.notify_input_sent("test-terminal")
        monitor.clear_rolling_buffer("test-terminal", provider)
        provider.mark_input_received()
        monitor._process_chunk("test-terminal", completed)

    assert monitor._last_status["test-terminal"] == TerminalStatus.PROCESSING


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
def test_stale_processing_direct_probe_recovers_rendered_completion(mock_pm, mock_get_backend):
    """A quiet stale raw PROCESSING buffer self-heals from the live Grok pane.

    Regression guard for #813: the pipe-pane stream can retain the turn's busy
    markers after Grok has already rendered ``Worked for ...`` and returned to
    the empty composer.  Grok now opts into StatusMonitor's rendered
    capture-pane fallback, which still requires two matching ready reads before
    changing the latched status.
    """

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    backend.get_history.return_value = load_fixture("grok_cli_completed.txt")
    mock_get_backend.return_value = backend

    provider = make_provider()
    provider.mark_input_received()
    processing = load_fixture("grok_cli_processing.txt")
    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    raw_fifo_baseline = provider._last_status_buffer
    raw_fifo_stream_start = provider._last_status_buffer_stream_start
    mock_pm.get_provider.return_value = provider

    monitor = StatusMonitor()
    # PROCESSING was genuinely observed in the current input generation; that
    # is what authorizes stale-pane recovery once the raw buffer goes quiet.
    monitor._apply_detection("test-terminal", TerminalStatus.PROCESSING)
    monitor._buffers["test-terminal"] = processing
    monitor._buffer_changed_at["test-terminal"] = -1000.0

    # First rendered ready sample is only a candidate.
    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    assert monitor._last_status["test-terminal"] == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None
    assert provider._awaiting_turn_activity is True
    assert provider._last_status_buffer == raw_fifo_baseline
    assert provider._last_status_buffer_stream_start == raw_fifo_stream_start

    # The second matching sample confirms the live viewport and heals the
    # stale raw-stream classification.
    monitor._last_stale_capture_check["test-terminal"] = None
    assert monitor.get_status("test-terminal") == TerminalStatus.COMPLETED
    assert monitor._last_status["test-terminal"] == TerminalStatus.COMPLETED
    assert provider._last_completion_identity is not None
    assert provider._last_completion_stream_offset is None
    assert provider._awaiting_turn_activity is False
    assert provider._last_status_buffer == raw_fifo_baseline
    assert provider._last_status_buffer_stream_start == raw_fifo_stream_start
    backend.get_history.assert_called_with(
        "test-session", "test-window", strip_escapes=True, visible_only=True
    )


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
def test_direct_probe_does_not_complete_new_turn_from_previous_rendered_completion(
    mock_pm, mock_get_backend
):
    """A previous turn's settled viewport is not completion evidence for a new turn."""

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    mock_get_backend.return_value = backend

    provider = make_provider()
    completed = load_fixture("grok_cli_completed.txt")
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED

    # Arm a second turn, but let capture-pane still show the previous completed
    # frame.  Grok's completion identity guard must keep the direct probe busy.
    provider.mark_input_received()
    mock_pm.get_provider.return_value = provider

    backend.get_history.return_value = completed

    monitor = StatusMonitor()
    monitor._last_status["test-terminal"] = TerminalStatus.PROCESSING
    monitor._buffers["test-terminal"] = ""
    monitor._buffer_changed_at["test-terminal"] = -1000.0

    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    monitor._last_stale_capture_check["test-terminal"] = None
    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    assert monitor._last_status["test-terminal"] == TerminalStatus.PROCESSING


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
def test_monitor_pane_fallback_rejects_identical_turn_after_fresh_processing(
    mock_pm, mock_get_backend
):
    """The pane fallback must not finish a byte-identical replay of the old turn.

    Turn 1 was recovered from the rendered pane, so its completion has no raw
    stream coordinate. Turn 2's paste is dropped, but a busy frame and turn 1's
    byte-identical completion are replayed into the new generation. That busy
    frame is not ownership: the predecessor's own busy frame is replayed too.
    The two-read capture-pane fallback must stay PROCESSING instead of latching
    COMPLETED from the stale pane.
    """

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    mock_get_backend.return_value = backend

    provider = make_provider()
    completed = _completed_turn("repeat query", "same answer")
    backend.get_history.return_value = completed
    provider.mark_input_received()
    detected = provider.probe_stale_processing_capture(completed)
    assert detected == TerminalStatus.COMPLETED
    assert provider.commit_stale_processing_capture(completed, detected) is True
    assert provider._last_completion_stream_offset is None
    mock_pm.get_provider.return_value = provider

    monitor = StatusMonitor()
    monitor.notify_input_sent("test-terminal")
    monitor.clear_rolling_buffer("test-terminal", provider)
    provider.mark_input_received()

    processing = "     ❯ repeat query\nWaiting for response…\nEsc:cancel"
    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    monitor._apply_detection("test-terminal", TerminalStatus.PROCESSING)
    monitor._buffers["test-terminal"] = processing
    monitor._buffer_changed_at["test-terminal"] = -1000.0

    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    monitor._last_stale_capture_check["test-terminal"] = None
    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    assert monitor._last_status["test-terminal"] == TerminalStatus.PROCESSING


def test_stale_processing_capture_opt_in_does_not_certify_deferred_task_pickup():
    """A retained old completion must not disable dropped-paste recovery.

    Grok returns PROCESSING for that frame after a new dispatch on purpose: it
    means "do not finish the new turn from stale completion", not "the new task
    definitely started". The stale-PROCESSING recovery opt-in must therefore
    remain separate from terminal_service's deferred-init direct probe.
    """

    from cli_agent_orchestrator.services import terminal_service as ts

    provider = make_provider()
    completed = load_fixture("grok_cli_completed.txt")
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.PROCESSING

    with (
        patch.object(ts, "_worker_is_started_direct") as direct_probe,
        patch.object(ts, "_message_in_composer", return_value=False),
        patch.object(ts, "dispatch_input") as resend,
    ):
        assert ts.redeliver_dropped_message("test-terminal", "new task", 1, provider) is False

    direct_probe.assert_not_called()
    resend.assert_called_once()


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
def test_unparsed_previous_completion_cannot_complete_new_dropped_turn(mock_pm, mock_get_backend):
    """A PROCESSING latch from turn 1 cannot heal turn 2 from turn-1's pane.

    This is the #813 wedge that a completion-identity-only guard cannot cover:
    turn 1's raw FIFO never parses its completion, so Grok has no previous
    completion identity.  If turn 2 is dispatched and its paste is dropped,
    the rendered pane still shows turn 1's completion.  The old PROCESSING
    observation belongs to the previous input generation and therefore cannot
    authorize stale-pane recovery for turn 2.
    """

    provider = make_provider()
    processing = load_fixture("grok_cli_processing.txt")
    completed = load_fixture("grok_cli_completed.txt")

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    backend.get_history.return_value = completed
    mock_get_backend.return_value = backend

    provider.mark_input_received()
    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None
    mock_pm.get_provider.return_value = provider

    monitor = StatusMonitor()
    monitor._apply_detection("test-terminal", TerminalStatus.PROCESSING)
    monitor._buffers["test-terminal"] = processing
    monitor._buffer_changed_at["test-terminal"] = -1000.0
    assert monitor._processing_generation["test-terminal"] == 0

    # Turn 2 begins, but no real provider output follows: cached PROCESSING is
    # retained while the capture generation advances to 1.
    monitor.notify_input_sent("test-terminal")
    monitor.clear_rolling_buffer("test-terminal", provider)
    provider.mark_input_received()
    monitor._buffer_changed_at["test-terminal"] = -1000.0

    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    monitor._last_stale_capture_check["test-terminal"] = None
    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    assert monitor._last_status["test-terminal"] == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None
    # Recovery is ineligible before current-generation PROCESSING evidence, so
    # the stale rendered pane is never sampled at all.
    backend.get_history.assert_not_called()


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
def test_unparsed_previous_completion_stays_blocked_after_fresh_processing_redetect(
    mock_pm, mock_get_backend
):
    """Generic PROCESSING is not enough to attribute an identity-less old pane.

    A post-dispatch repaint can make raw status detection say PROCESSING even
    when the new paste was never accepted.  That legitimately marks the monitor
    generation as active, but turn 1's completion is still unattributable
    because Grok never parsed/committed its identity.  The rendered fallback
    must therefore stay PROCESSING rather than complete turn 2 from the stale
    pane.
    """

    provider = make_provider()
    processing = load_fixture("grok_cli_processing.txt")
    completed = load_fixture("grok_cli_completed.txt")

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    backend.get_history.return_value = completed
    mock_get_backend.return_value = backend

    provider.mark_input_received()
    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None
    mock_pm.get_provider.return_value = provider

    monitor = StatusMonitor()
    monitor._apply_detection("test-terminal", TerminalStatus.PROCESSING)
    monitor.notify_input_sent("test-terminal")
    monitor.clear_rolling_buffer("test-terminal", provider)
    provider.mark_input_received()

    # Model the review finding: some fresh post-dispatch redraw is classified
    # PROCESSING even though the paste itself was dropped.  This makes the
    # monitor's generation gate eligible, but is not completion attribution.
    monitor._apply_detection("test-terminal", TerminalStatus.PROCESSING)
    monitor._buffer_changed_at["test-terminal"] = -1000.0

    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    monitor._last_stale_capture_check["test-terminal"] = None
    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    assert monitor._last_status["test-terminal"] == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None
    assert backend.get_history.call_count == 2


def test_unparsed_previous_completion_cannot_complete_new_turn_via_raw_redraw():
    """A delayed raw redraw cannot attribute turn N-1's pane to turn N.

    This is the raw-FIFO sibling of the stale-capture generation guard.  A
    dropped new paste may still be followed by delayed redraw bytes from the
    previous completed screen; the prefix can look PROCESSING and the full
    redraw can look structurally COMPLETED. Without a predecessor completion
    identity, neither frame proves that the new turn ran.
    """

    provider = make_provider()
    processing = load_fixture("grok_cli_processing.txt")
    old_completion = load_fixture("grok_cli_completed.txt")

    provider.mark_input_received()
    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    provider._last_dispatch_time -= 10

    assert provider.get_status(old_completion[:256]) == TerminalStatus.PROCESSING
    assert provider.get_status(old_completion) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None


def test_full_redelivery_is_not_a_new_logical_turn():
    """A redelivered dropped paste must complete its own first turn.

    First delivery of turn 1 is dropped, then CAO re-delivers the SAME dispatch
    via ``send_input()``.  The second delivery is another *attempt*, not a new
    logical turn: counting it as one would leave ``_turns == 2`` with no
    predecessor completion identity, which the fail-closed guards then treat as
    an unattributable old pane and reject the genuinely successful resend's real
    completion forever.
    """

    provider = make_provider()
    processing = load_fixture("grok_cli_processing.txt")
    completed = load_fixture("grok_cli_completed.txt")

    provider.mark_input_received()
    assert provider._turns == 1
    assert provider._last_completion_identity is None

    # ``send_input`` clears the rolling buffer (fresh byte-generation) and then
    # marks the redelivery instead of a new dispatch.
    provider.notify_status_buffer_reset(1)
    provider.mark_redelivery_received()

    assert provider._turns == 1
    assert provider._awaiting_turn_activity is True
    assert provider._turn_activity_seen is False
    assert provider._last_completion_identity is None

    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    assert provider.get_status(processing + "\n" + completed) == TerminalStatus.COMPLETED
    assert provider._last_completion_identity is not None


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
def test_redelivered_turn_recovers_stale_processing_from_rendered_pane(mock_pm, mock_get_backend):
    """The redelivered first turn still self-heals a stale PROCESSING latch.

    The stale-pane probe's identity-less fail-closed guard is keyed on the
    logical turn count, so a redelivery must not push turn 1 past it.
    """

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    backend.get_history.return_value = load_fixture("grok_cli_completed.txt")
    mock_get_backend.return_value = backend

    provider = make_provider()
    processing = load_fixture("grok_cli_processing.txt")
    provider.mark_input_received()
    provider.mark_redelivery_received()
    assert provider._turns == 1
    mock_pm.get_provider.return_value = provider

    monitor = StatusMonitor()
    monitor._apply_detection("test-terminal", TerminalStatus.PROCESSING)
    monitor._buffers["test-terminal"] = processing
    monitor._buffer_changed_at["test-terminal"] = -1000.0

    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    monitor._last_stale_capture_check["test-terminal"] = None
    assert monitor.get_status("test-terminal") == TerminalStatus.COMPLETED
    assert monitor._last_status["test-terminal"] == TerminalStatus.COMPLETED
    assert provider._last_completion_identity is not None


def test_pane_recovered_completion_cannot_complete_dropped_next_turn():
    """Unknown raw offset after pane recovery must not bless an old query redraw."""

    provider = make_provider()
    completed = _completed_turn("first query", "first answer")
    provider.mark_input_received()

    detected = provider.probe_stale_processing_capture(completed)
    assert detected == TerminalStatus.COMPLETED
    assert provider.commit_stale_processing_capture(completed, detected) is True
    assert provider._last_completion_stream_offset is None
    assert provider._last_completion_query_identity is not None

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()

    # Turn 2's paste is dropped. The previous completed pane is redrawn into
    # the fresh raw generation. Its old query must not count as turn-2 activity.
    assert provider.get_status(completed) == TerminalStatus.PROCESSING
    assert provider._turn_activity_seen is False


def test_pane_recovered_predecessor_replay_cannot_complete_dropped_turn():
    """A replayed busy frame is NOT ownership of the dropped new turn (#813).

    Turn 1 was recovered from the rendered pane, so its completion has no raw
    stream coordinate. Turn 2 is dispatched and its paste is dropped, but turn
    1's busy frame and turn 1's completion are replayed into the fresh buffer
    generation. The predecessor's own busy frame is replayed right along with
    it, so neither the generation change nor the spinner proves which turn drew
    these bytes. The byte-identical completion must stay PROCESSING.
    """

    provider = make_provider()
    completed = _completed_turn("repeat query", "same answer")
    provider.mark_input_received()
    detected = provider.probe_stale_processing_capture(completed)
    assert detected == TerminalStatus.COMPLETED
    assert provider.commit_stale_processing_capture(completed, detected) is True
    assert provider._last_completion_stream_offset is None
    predecessor_identity = provider._last_completion_identity

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    busy = "     ❯ repeat query\nWaiting for response…\nEsc:cancel"
    assert provider.get_status(busy) == TerminalStatus.PROCESSING
    # A same-query spinner is not attributable, in this or any generation.
    assert provider._turn_activity_seen is False

    # Delayed replay: the old busy frame and the old completion in one chunk.
    assert provider.get_status(busy + "\n" + completed) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity == predecessor_identity
    assert provider._awaiting_turn_activity is True


def test_known_offset_predecessor_replay_cannot_complete_dropped_turn():
    """The same replay must fail closed when the predecessor's raw offset IS known.

    A known offset cannot attribute a fresh-generation completion: the rolling
    stream coordinate space restarts at the dispatch reset, so a replayed
    completion lands at a small viewport-relative position that says nothing
    about the predecessor. The busy frame is replayed too, so it is not
    ownership either.
    """

    provider = make_provider()
    completed = _completed_turn("repeat query", "same answer")
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED
    assert provider._last_completion_stream_offset is not None
    predecessor_identity = provider._last_completion_identity

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    busy = "     ❯ repeat query\nWaiting for response…\nEsc:cancel"
    assert provider.get_status(busy) == TerminalStatus.PROCESSING

    assert provider.get_status(busy + "\n" + completed) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity == predecessor_identity
    assert provider._awaiting_turn_activity is True


@pytest.mark.parametrize(
    "rendered_query", ["repeat query", "repeat\n       query", "repeat que\nry"]
)
def test_raw_completion_replayed_as_rendered_pane_stays_processing(rendered_query):
    provider = make_provider()
    raw = _completed_turn("repeat query", "same answer", raw=True)
    rendered = _completed_turn(rendered_query, "same answer")
    provider.mark_input_received()
    assert provider.get_status(raw) == TerminalStatus.COMPLETED
    previous_identity = provider._last_completion_identity
    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    busy = "     ❯ repeat query\nWaiting for response…\nEsc:cancel"
    assert provider.get_status(busy) == TerminalStatus.PROCESSING
    assert provider.probe_stale_processing_capture(rendered) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity == previous_identity
    assert provider._awaiting_turn_activity is True


@patch("cli_agent_orchestrator.backends.registry.get_backend")
@patch("cli_agent_orchestrator.services.status_monitor.provider_manager")
@pytest.mark.parametrize("raw_busy_chrome", [False, True])
@pytest.mark.parametrize(
    "rendered_query", ["repeat query", "repeat\n       query", "repeat que\nry"]
)
def test_two_rendered_captures_do_not_complete_dropped_turn_after_raw_predecessor(
    mock_pm, mock_get_backend, raw_busy_chrome, rendered_query
):
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    backend.get_history.return_value = _completed_turn(rendered_query, "same answer")
    mock_get_backend.return_value = backend
    provider = make_provider()
    mock_pm.get_provider.return_value = provider
    provider.mark_input_received()
    raw = _completed_turn("repeat query", "same answer", raw=True)
    if raw_busy_chrome:
        raw = raw.replace("\n\nsame answer", "\nWaiting for response…\nEsc:cancel\n\nsame answer")
    assert provider.get_status(raw) == TerminalStatus.COMPLETED
    previous_identity = provider._last_completion_identity
    monitor = StatusMonitor()
    monitor.notify_input_sent("test-terminal")
    monitor.clear_rolling_buffer("test-terminal", provider=provider)
    provider.mark_input_received()
    busy = f"     ❯ {rendered_query}\nWaiting for response…\nEsc:cancel"
    monitor._buffers["test-terminal"] = busy
    monitor._buffer_changed_at["test-terminal"] = -1000.0
    monitor._apply_detection("test-terminal", provider.get_status(busy))
    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    monitor._last_stale_capture_check["test-terminal"] = None
    assert monitor.get_status("test-terminal") == TerminalStatus.PROCESSING
    assert backend.get_history.call_count == 2
    assert provider._last_completion_identity == previous_identity
    assert provider._awaiting_turn_activity is True


def test_cross_generation_completion_without_query_stays_processing():
    """A fresh-generation completion with no preceding query has nothing to attribute.

    A truncated replay can leave only the old ``Worked for`` chrome plus a
    replayed busy marker; with the query evicted there is no current-turn query
    identity to compare, so the completion must fail closed.
    """

    provider = make_provider()
    completed = _completed_turn("repeat query", "same answer")
    provider.mark_input_received()
    detected = provider.probe_stale_processing_capture(completed)
    assert provider.commit_stale_processing_capture(completed, detected) is True

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    chrome = "     Worked for 2.0s\n\n  Shift+Tab:mode  │  Ctrl+x:shortcuts"
    assert (
        provider.get_status("Waiting for response…\nEsc:cancel\n" + chrome)
        == TerminalStatus.PROCESSING
    )


def test_pane_probe_rejects_replayed_identical_turn_after_dropped_paste():
    """The rendered-pane route must not use a replayed busy frame as ownership."""

    provider = make_provider()
    completed = _completed_turn("repeat query", "same answer")
    provider.mark_input_received()
    detected = provider.probe_stale_processing_capture(completed)
    assert detected == TerminalStatus.COMPLETED
    assert provider.commit_stale_processing_capture(completed, detected) is True
    assert provider._last_completion_stream_offset is None
    predecessor_identity = provider._last_completion_identity

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    processing = "     ❯ repeat query\nWaiting for response…\nEsc:cancel"
    assert provider.get_status(processing) == TerminalStatus.PROCESSING

    # The settled pane carries no busy frame, but the replayed old completion is
    # still unattributable without an independent current-turn signal.
    assert provider.probe_stale_processing_capture(completed) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity == predecessor_identity


def test_pane_recovered_replay_without_busy_frame_stays_processing():
    """A stale previous-pane replay that brings no busy frame is not a new turn."""

    provider = make_provider()
    completed = _completed_turn("first query", "first answer")
    provider.mark_input_received()
    detected = provider.probe_stale_processing_capture(completed)
    assert detected == TerminalStatus.COMPLETED
    assert provider.commit_stale_processing_capture(completed, detected) is True
    assert provider._last_completion_stream_offset is None

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()

    # Turn 2's paste is dropped, so only the old completed screen comes back.
    assert provider.get_status(completed) == TerminalStatus.PROCESSING
    assert provider._turn_activity_seen is False
    assert provider.probe_stale_processing_capture(completed) == TerminalStatus.PROCESSING


def test_distinct_query_can_use_pane_recovery_after_interrupted_predecessor(
    monkeypatch,
):
    """Distinct current-turn activity re-enables #813 pane recovery without an old completion ID."""

    provider = make_provider()
    provider.mark_input_received()
    assert (
        provider.get_status("     ❯ first query\nWaiting for response…\nEsc:cancel")
        == TerminalStatus.PROCESSING
    )
    assert provider._last_completion_identity is None

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    assert (
        provider.get_status("     ❯ second query\nWaiting for response…\nEsc:cancel")
        == TerminalStatus.PROCESSING
    )
    assert provider._turn_activity_seen is True
    assert provider._current_turn_query_identity != provider._previous_turn_query_identity

    completed = _completed_turn("second query", "second answer")
    detected = provider.probe_stale_processing_capture(completed)
    assert detected == TerminalStatus.COMPLETED
    assert provider.commit_stale_processing_capture(completed, detected) is True
    assert provider._last_completion_identity is not None


def test_same_query_different_answer_is_unattributable_after_dispatch_reset():
    """Different raw/pane content alone cannot attribute a repeated-query turn."""

    provider = make_provider()
    first = _completed_turn("repeat query", "first answer")
    provider.mark_input_received()
    detected = provider.probe_stale_processing_capture(first)
    assert detected == TerminalStatus.COMPLETED
    assert provider.commit_stale_processing_capture(first, detected) is True
    assert provider._last_completion_stream_offset is None

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    processing = "     ❯ repeat query\nWaiting for response…\nEsc:cancel"
    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    assert provider._turn_activity_seen is False

    second = _completed_turn("repeat query", "different answer")
    assert provider.get_status(processing + "\n" + second) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is not None


def test_distinct_query_recovers_after_unparsed_predecessor_completion():
    """Fresh distinct query+processing can re-establish ownership without an old completion ID."""

    provider = make_provider()
    first_processing = "     ❯ first query\nWaiting for response…\nEsc:cancel"
    provider.mark_input_received()
    assert provider.get_status(first_processing) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None
    assert provider._current_turn_query_identity is not None

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    second_processing = "     ❯ second query\nWaiting for response…\nEsc:cancel"
    assert provider.get_status(second_processing) == TerminalStatus.PROCESSING
    assert provider._turn_activity_seen is True

    second_completed = _completed_turn("second query", "second answer")
    assert (
        provider.get_status(second_processing + "\n" + second_completed) == TerminalStatus.COMPLETED
    )
    assert provider._last_completion_identity is not None


def test_coalesced_processing_and_completion_recovers_without_predecessor_identity():
    """A distinct turn whose busy and finished frames share one burst must complete.

    Turn 1 is interrupted while still busy, so no completion identity is ever
    parsed for it. Turn 2's processing and completion then arrive in the SAME
    raw observation. The completion is newer, so the position branch never ran:
    without recording the busy frame first, ``_turn_activity_seen`` stays False
    and the identity-less guard rejects the distinct turn forever.
    """

    provider = make_provider()
    first_processing = "     ❯ first query\nWaiting for response…\nEsc:cancel"
    provider.mark_input_received()
    assert provider.get_status(first_processing) == TerminalStatus.PROCESSING
    assert provider._last_completion_identity is None

    provider.notify_status_buffer_reset(1)
    provider.mark_input_received()
    second_processing = "     ❯ second query\nWaiting for response…\nEsc:cancel"
    second_completed = _completed_turn("second query", "second answer")

    coalesced = second_processing + "\n" + second_completed
    assert provider.get_status(coalesced) == TerminalStatus.COMPLETED
    assert provider._last_completion_identity is not None
    assert provider._turn_activity_seen is True


def test_redeliver_dropped_message_full_resend_preserves_logical_turn(monkeypatch):
    """End-to-end: the real redelivery boundary forwards a same-turn redelivery.

    Drives ``redeliver_dropped_message`` -> ``send_input`` -> provider hook so
    the distinction is exercised where it is owned, not only through the
    provider API: the dropped paste's full re-send must leave the logical turn
    count alone while the redelivered turn really running still completes.
    """

    from cli_agent_orchestrator.services import terminal_service as ts

    processing = load_fixture("grok_cli_processing.txt")
    completed = load_fixture("grok_cli_completed.txt")

    monitor = StatusMonitor()
    provider = make_provider(terminal_id="grok-redelivery")
    provider.mark_input_received()
    assert provider._turns == 1

    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None

    monkeypatch.setattr(ts, "status_monitor", monitor)
    monkeypatch.setattr(ts, "get_backend", lambda: backend)
    monkeypatch.setattr(
        ts, "get_terminal_metadata", lambda _: {"tmux_session": "s", "tmux_window": "w"}
    )
    monkeypatch.setattr(ts.provider_manager, "get_provider", lambda _: provider)
    monkeypatch.setattr(ts, "inject_memory_context", lambda message, *_: message)
    monkeypatch.setattr(ts, "update_last_active", lambda _: None)
    monkeypatch.setattr(ts, "_message_in_composer", lambda *_: None)

    assert ts.redeliver_dropped_message("grok-redelivery", "do the task", 1, provider) is False
    backend.send_keys.assert_called_once()

    assert provider._turns == 1
    assert provider.get_status(processing) == TerminalStatus.PROCESSING
    assert provider.get_status(processing + "\n" + completed) == TerminalStatus.COMPLETED


def test_stale_capture_commit_is_pure_after_off_lock_probe():
    """Commit must not re-run get_status while StatusMonitor holds its lock."""

    provider = make_provider()
    completed = load_fixture("grok_cli_completed.txt")
    provider.mark_input_received()
    provider._last_dispatch_time -= 10

    detected = provider.probe_stale_processing_capture(completed)
    assert detected == TerminalStatus.COMPLETED

    with patch.object(provider, "get_status", side_effect=AssertionError("commit re-probed")):
        assert provider.commit_stale_processing_capture(completed, detected) is True

    assert provider._last_completion_identity is not None


def test_stale_capture_probe_cannot_rollback_concurrent_new_turn():
    """Speculative rollback must not erase a concurrent new-turn boundary."""

    import threading

    provider = make_provider()
    completed = load_fixture("grok_cli_completed.txt")
    provider.mark_input_received()
    assert provider.get_status(completed) == TerminalStatus.COMPLETED
    assert provider._turns == 1
    assert provider._awaiting_turn_activity is False

    probe_entered = threading.Event()
    release_probe = threading.Event()
    mark_started = threading.Event()
    mark_finished = threading.Event()
    original = provider._get_status_unlocked

    def blocked_probe(output):
        probe_entered.set()
        assert release_probe.wait(2.0)
        return original(output)

    probe_result = []
    with patch.object(provider, "_get_status_unlocked", side_effect=blocked_probe):
        probe_thread = threading.Thread(
            target=lambda: probe_result.append(provider.probe_stale_processing_capture(completed))
        )
        probe_thread.start()
        assert probe_entered.wait(1.0)

        def begin_new_turn():
            mark_started.set()
            provider.mark_input_received()
            mark_finished.set()

        mark_thread = threading.Thread(target=begin_new_turn)
        mark_thread.start()
        assert mark_started.wait(1.0)
        # The new-turn mutation is serialized behind the speculative probe.
        assert mark_finished.wait(0.05) is False

        release_probe.set()
        probe_thread.join(2.0)
        mark_thread.join(2.0)

    assert not probe_thread.is_alive()
    assert not mark_thread.is_alive()
    assert probe_result
    assert provider._turns == 2
    assert provider._awaiting_turn_activity is True
    assert provider._turn_activity_seen is False


@pytest.mark.parametrize("raw", [False, True])
def test_long_turn_completion_uses_full_transcript_for_rendered_and_raw_output(raw):
    provider = make_provider()
    first = _completed_turn("first", "a" * 9_100, raw=raw)
    provider.mark_input_received()
    assert provider.get_status(first) == TerminalStatus.COMPLETED

    provider.mark_input_received()
    second = first + "\n" + _completed_turn("second", "b" * 9_100, raw=raw)
    assert provider.get_status(second) == TerminalStatus.COMPLETED


def test_extract_completed_response_preserves_markdown_and_code():
    response = make_provider().extract_last_message_from_script(
        load_fixture("grok_cli_completed.txt")
    )
    assert response == "Here is the answer with **Markdown**.\n\n```python\nprint(42)\n```"
    assert "Thought" not in response
    assert "Worked for" not in response
    assert "Return a concise answer" not in response


def test_extract_second_turn_uses_last_boundaries_only():
    combined = (
        load_fixture("grok_cli_completed.txt") + "\n" + load_fixture("grok_cli_second_turn.txt")
    )
    response = make_provider().extract_last_message_from_script(combined)
    assert response == "SECOND_TURN_OK"
    assert "Here is the answer" not in response


def test_extract_removes_tool_and_telemetry_chrome():
    output = """     ❯ Complete the task.

     ◆ Thought for 1.0s
  ┃  ◆ Run a tool
  ┃  tool output
     Final answer.
  Help improve Grok [Opt out] [Opt in]
     Worked for 2.0s
"""
    assert make_provider().extract_last_message_from_script(output) == "Final answer."


def test_extract_strips_ansi_and_terminal_timestamp():
    output = (
        "     ❯ Question                                      4:43 AM\n\n"
        "     \x1b[32mUnicode ✓\x1b[0m                         4:44 AM\n\n"
        "     Worked for 1.0s\n"
    )
    assert make_provider().extract_last_message_from_script(output) == "Unicode ✓"


def test_extract_realistic_ansi_fixture():
    assert (
        make_provider().extract_last_message_from_script(
            load_fixture("grok_cli_completed.ansi.txt")
        )
        == "ANSI-safe response."
    )


@pytest.mark.parametrize(
    ("output", "message"),
    [
        ("     ❯ Question\nanswer", "completion boundary"),
        ("answer\nWorked for 1.0s", "user query"),
        ("     ❯ Question\n◆ Thought for 1s\nWorked for 1.0s", "Empty"),
    ],
)
def test_extract_invalid_output_raises(output, message):
    with pytest.raises(ValueError, match=message):
        make_provider().extract_last_message_from_script(output)


def _profile(**kwargs) -> AgentProfile:
    values = {
        "name": "grok-worker",
        "description": "test",
        "system_prompt": "You are a careful worker.",
    }
    values.update(kwargs)
    return AgentProfile(**values)


def test_build_command_requires_official_binary():
    with patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value=None):
        with pytest.raises(ProviderError, match=r"not on \$PATH"):
            make_provider()._build_grok_command()


def test_build_command_required_flags_and_unrestricted_tools(tmp_path):
    provider = make_provider(allowed_tools=["*"])
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.shutil.which",
            return_value="/opt/grok/bin/grok",
        ),
    ):
        parts = shlex.split(provider._build_grok_command())
    assert parts[0] == "env"
    assert f"GROK_HOME={provider.grok_home}" in parts
    assert "/opt/grok/bin/grok" in parts
    assert "--no-alt-screen" in parts
    assert "--always-approve" in parts
    assert "--no-subagents" in parts
    assert "GROK_SUBAGENTS=0" in parts
    assert "GROK_WORKFLOWS=0" in parts
    assert "GROK_GOAL=0" in parts
    assert "--deny" not in parts
    assert "--disable-web-search" not in parts
    provider.cleanup()


def test_default_command_disables_every_native_worker_route(tmp_path):
    provider = make_provider()
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
    ):
        parts = shlex.split(provider._build_grok_command())
    assert "--no-subagents" in parts
    assert "GROK_SUBAGENTS=0" in parts
    assert "GROK_WORKFLOWS=0" in parts
    assert "GROK_GOAL=0" in parts
    provider.cleanup()


def test_profile_can_explicitly_enable_native_grok_workflows(tmp_path):
    provider = make_provider(agent_profile="grok-native")
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
            return_value=_profile(grokNativeWorkflows=True),
        ),
    ):
        parts = shlex.split(provider._build_grok_command())
    assert "--no-subagents" not in parts
    assert "GROK_SUBAGENTS=1" in parts
    assert "GROK_WORKFLOWS=1" in parts
    assert "GROK_GOAL=1" in parts
    provider.cleanup()


def test_directory_trust_fixture_is_recognized():
    output = (
        "Do you trust the contents of this directory?\n"
        "Grok Build may run or modify contents in this directory, posing security risks.\n"
        "Yes, proceed  y\nNo, quit  n"
    )
    assert DIRECTORY_TRUST_PATTERN.search(output)


def test_build_command_model_precedence_rules_and_skill_prompt(tmp_path):
    profile = _profile(model="profile-model")
    provider = make_provider(
        agent_profile="grok-worker",
        model="explicit-model",
        skill_prompt="## Available Skills\n- cao-supervisor",
    )
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
            return_value=profile,
        ),
    ):
        command = provider._build_grok_command()
        parts = shlex.split(command)
        assert parts[parts.index("--model") + 1] == "explicit-model"
        rules = _rules_text(command, provider)
    assert "You are a careful worker." in rules
    assert "## Available Skills" in rules
    assert "cao-supervisor" in rules
    provider.cleanup()


def _rules_text(command: str, provider) -> str:
    """Resolve the ``--rules "$(cat <file>)"`` fragment to the file's content."""
    match = re.search(r'--rules "\$\(cat (.+?)\)"$', command)
    assert match, command
    rules_file = Path(shlex.split(match.group(1))[0])
    assert rules_file.parent == provider.grok_home
    assert stat.S_IMODE(rules_file.stat().st_mode) & 0o077 == 0
    return rules_file.read_text(encoding="utf-8")


def test_rules_ride_a_file_so_the_launch_line_stays_short_and_denies_come_first(tmp_path):
    """A multi-KB profile must not push the permission flags past the tty line limit."""
    long_skills = "## Available Skills\n" + "\n".join(
        f"- skill-{i}: does thing {i}" for i in range(400)
    )
    provider = make_provider(
        agent_profile="grok-worker",
        allowed_tools=["fs_read", "fs_list", "@cao-mcp-server"],
        skill_prompt=long_skills,
    )
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
            return_value=_profile(),
        ),
    ):
        command = provider._build_grok_command()
    rules = _rules_text(command, provider)
    assert len(rules.encode()) > 4096  # the text itself is well past MAX_CANON
    assert len(command.encode()) < 4096  # but the line typed into the pane is not
    assert "skill-399" in rules and "You are a careful worker." in rules
    assert "skill-399" not in command  # nothing of the text is inlined
    # Every permission flag precedes the rules fragment on the line.
    rules_at = command.index("--rules")
    for flag in ("--permission-mode", "--allow", "--deny", "--disable-web-search"):
        assert flag in command and command.rindex(flag) < rules_at, flag
    provider.cleanup()


def test_no_rules_means_no_rules_flag_and_no_file(tmp_path):
    provider = make_provider(allowed_tools=["*"])
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
    ):
        command = provider._build_grok_command()
    assert "--rules" not in command
    assert not (provider.grok_home / "rules.md").exists()
    provider.cleanup()


def test_profile_model_is_fallback(tmp_path):
    provider = make_provider(agent_profile="grok-worker")
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
            return_value=_profile(model="profile-model"),
        ),
    ):
        parts = shlex.split(provider._build_grok_command())
    assert parts[parts.index("--model") + 1] == "profile-model"
    provider.cleanup()


def test_restricted_command_uses_deny_by_default_with_native_denies(tmp_path):
    provider = make_provider(allowed_tools=["fs_read", "fs_list", "@cao-mcp-server"])
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
    ):
        parts = shlex.split(provider._build_grok_command())
    denied = [parts[index + 1] for index, part in enumerate(parts) if part == "--deny"]
    assert "Bash" in denied
    assert "Edit" in denied
    assert "Write" in denied
    assert "Read" not in denied
    assert "Grep" not in denied
    assert "--always-approve" not in parts
    assert parts[parts.index("--permission-mode") + 1] == "dontAsk"
    allowed = [parts[index + 1] for index, part in enumerate(parts) if part == "--allow"]
    assert {"Read", "NotebookRead", "Grep", "Glob", "MCPTool(cao-mcp-server__*)"} <= set(allowed)
    assert "Bash" not in allowed
    # Live Grok 1.0.0 probing showed --deny WebSearch alone is insufficient.
    assert "--disable-web-search" in parts
    provider.cleanup()


def test_restricted_command_allows_only_valid_configured_mcp_servers(tmp_path):
    profile = _profile(
        mcpServers={
            "inventory": {"command": "inventory-mcp"},
            "github.com": {"command": "github-mcp"},
            "1password": {"command": "password-mcp"},
            "invalid name": {"command": "unused-mcp"},
        }
    )
    provider = make_provider(
        agent_profile="grok-worker",
        allowed_tools=[
            "@cao-mcp-server",
            "@inventory",
            "@github.com",
            "@1password",
            "@builtin",
            "@*",
            "@foo*",
            "@foo)",
            "@invalid name",
            "@unconfigured",
        ],
    )
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
            return_value=profile,
        ),
    ):
        parts = shlex.split(provider._build_grok_command())

    allowed = [parts[index + 1] for index, part in enumerate(parts) if part == "--allow"]
    expected_mcp_rules = {
        "MCPTool(cao-mcp-server__*)",
        "MCPTool(inventory__*)",
        "MCPTool(github.com__*)",
        "MCPTool(1password__*)",
    }
    assert expected_mcp_rules <= set(allowed)
    assert not any(
        candidate.startswith("MCPTool(") and candidate not in expected_mcp_rules
        for candidate in allowed
    )
    provider.cleanup()


# ---------------------------------------------------------------------------
# Documented ``@glob`` grants (docs/agent-plugins.md:207, example at :225).
#
# ``_permitted_mcp_server_refs`` converted each ``@...`` entry to one exact
# server name and required that literal to be configured, so the ``@plugin-*``
# the documentation tells an operator to write resolved to nothing and the
# launch command carried no ``MCPTool(...)`` rule at all. Asserted on the
# command string rather than the resolver's return value, because the command
# is the artifact that decides what Grok actually permits.
# ---------------------------------------------------------------------------


def _grok_mcp_rules(provider, profile, tmp_path) -> set[str]:
    """Return the ``MCPTool(...)`` rules in the launch command Grok is given."""

    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
            return_value=profile,
        ),
    ):
        parts = shlex.split(provider._build_grok_command())
    try:
        return {
            parts[index + 1]
            for index, part in enumerate(parts)
            if part == "--allow" and parts[index + 1].startswith("MCPTool(")
        }
    finally:
        provider.cleanup()


def _plugin_profile(**extra) -> AgentProfile:
    """A profile whose configured servers include a plugin-delivered one."""

    servers = {
        "plugin-tools": {"command": "plugin-tools-mcp"},
        "other-tools": {"command": "other-tools-mcp"},
    }
    servers.update(extra.pop("mcpServers", {}))
    return _profile(mcpServers=servers, **extra)


def test_grok_honors_a_documented_glob_mcp_grant(tmp_path):
    """``@plugin-*`` must reach the launch command as the concrete server's rule."""

    provider = make_provider(agent_profile="grok-worker", allowed_tools=["fs_read", "@plugin-*"])

    rules = _grok_mcp_rules(provider, _plugin_profile(), tmp_path)

    assert "MCPTool(plugin-tools__*)" in rules, (
        f"the documented @plugin-* grant authorized nothing; Grok was launched with "
        f"{sorted(rules)} (docs/agent-plugins.md:207)"
    )


def test_grok_glob_grant_does_not_reach_a_non_matching_server(tmp_path):
    """The glob is a filter, not a switch: a sibling server stays denied."""

    provider = make_provider(agent_profile="grok-worker", allowed_tools=["fs_read", "@plugin-*"])

    rules = _grok_mcp_rules(provider, _plugin_profile(), tmp_path)

    assert "MCPTool(other-tools__*)" not in rules


def test_grok_glob_grant_is_case_sensitive(tmp_path):
    """``@PLUGIN-*`` must not match ``plugin-tools`` on any platform.

    ``fnmatch.fnmatch`` case-folds wherever ``os.path.normcase`` does, which
    would silently widen the grant on a case-insensitive host. The rule uses
    ``fnmatchcase``.
    """

    provider = make_provider(agent_profile="grok-worker", allowed_tools=["fs_read", "@PLUGIN-*"])

    rules = _grok_mcp_rules(provider, _plugin_profile(), tmp_path)

    assert "MCPTool(plugin-tools__*)" not in rules
    assert not any(rule.startswith("MCPTool(plugin") for rule in rules), sorted(rules)


def test_grok_glob_grant_never_invents_an_unconfigured_server(tmp_path):
    """A pattern matching nothing configured must not be interpolated raw.

    The pattern is expanded against the concrete configured names only. A rule
    built from the pattern itself would hand Grok ``MCPTool(ghost-*__*)`` and
    authorize whatever later answered to it.
    """

    provider = make_provider(
        agent_profile="grok-worker",
        allowed_tools=["fs_read", "@cao-mcp-server", "@ghost-*"],
    )

    rules = _grok_mcp_rules(provider, _plugin_profile(), tmp_path)

    assert rules == {"MCPTool(cao-mcp-server__*)"}, sorted(rules)


def test_grok_exact_and_star_grants_are_unchanged(tmp_path):
    """The controls: exact membership still works and ``"*"`` is untouched."""

    exact = make_provider(agent_profile="grok-worker", allowed_tools=["fs_read", "@plugin-tools"])
    assert "MCPTool(plugin-tools__*)" in _grok_mcp_rules(exact, _plugin_profile(), tmp_path)

    unrestricted = make_provider(allowed_tools=["*"])
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
    ):
        parts = shlex.split(unrestricted._build_grok_command())
    # "*" takes the unrestricted branch, which emits no permission rules at all.
    assert "--always-approve" in parts
    assert not any(part.startswith("MCPTool(") for part in parts)
    unrestricted.cleanup()


def test_web_capability_omits_disable_flag(tmp_path):
    provider = make_provider(allowed_tools=["web_fetch"])
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
    ):
        parts = shlex.split(provider._build_grok_command())
    assert "--disable-web-search" not in parts
    provider.cleanup()


def test_explicit_empty_allowlist_denies_every_native_surface(tmp_path):
    provider = make_provider(allowed_tools=[])
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
    ):
        parts = shlex.split(provider._build_grok_command())
    denied = [parts[index + 1] for index, part in enumerate(parts) if part == "--deny"]
    assert denied == ["*"]
    assert parts[parts.index("--permission-mode") + 1] == "dontAsk"
    assert "--allow" not in parts
    assert "--disable-web-search" in parts
    provider.cleanup()


def test_missing_profile_is_not_wrapped():
    with patch(
        "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
        side_effect=FileNotFoundError("missing"),
    ):
        with pytest.raises(FileNotFoundError, match="missing"):
            make_provider(agent_profile="missing")._load_profile()


def test_malformed_profile_is_wrapped():
    with patch(
        "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
        side_effect=ValueError("bad yaml"),
    ):
        with pytest.raises(ProviderError, match="bad yaml"):
            make_provider(agent_profile="broken")._load_profile()


def test_private_home_and_atomic_mcp_config(tmp_path):
    provider = make_provider(terminal_id="terminal/with traversal ..")
    servers = {
        "cao-mcp-server": {
            "command": "/usr/bin/cao-mcp-server",
            "args": ["--flag", "unicode-✓"],
            "env": {"EXISTING": "value"},
            "timeout": 321,
        },
        "remote": {
            "url": "https://mcp.example.invalid/mcp",
            "type": "http",
            "headers": {"Authorization": "Bearer placeholder"},
        },
        "events": {
            "url": "https://mcp.example.invalid/events",
            "type": "sse",
        },
    }
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = provider._prepare_grok_home(servers)

    home.relative_to(tmp_path / "grok" / "terminals")
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    config = home / "config.toml"
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    text = config.read_text(encoding="utf-8")
    assert '[mcp_servers."cao-mcp-server"]' in text
    assert '"CAO_TERMINAL_ID" = "terminal/with traversal .."' in text
    assert '"EXISTING" = "value"' in text
    assert "startup_timeout_sec = 321" in text
    assert "tool_timeout_sec = 321" in text
    assert 'type = "http"\nurl = "https://mcp.example.invalid/mcp"' in text
    assert 'type = "sse"\nurl = "https://mcp.example.invalid/events"' in text
    assert '[mcp_servers."remote".headers]' in text
    assert "grok mcp add" not in text
    provider.cleanup()
    assert not home.exists()


def test_auth_is_symlinked_not_copied(tmp_path):
    fake_user_home = tmp_path / "user"
    auth = fake_user_home / ".grok" / "auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text('{"secret":"not-copied"}', encoding="utf-8")
    cao_home = tmp_path / "cao"
    provider = make_provider()
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", cao_home),
        patch("cli_agent_orchestrator.providers.grok_cli.Path.home", return_value=fake_user_home),
    ):
        home = provider._prepare_grok_home(None)
    link = home / "auth.json"
    assert link.is_symlink()
    assert link.resolve() == auth.resolve()
    provider.cleanup()
    assert auth.read_text(encoding="utf-8") == '{"secret":"not-copied"}'


def test_auth_honors_existing_custom_grok_home(tmp_path, monkeypatch):
    source_home = tmp_path / "configured-grok-home"
    source_home.mkdir()
    auth = source_home / "auth.json"
    auth.write_text('{"credential":"placeholder"}', encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(source_home))
    provider = make_provider()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path / "cao"):
        isolated_home = provider._prepare_grok_home(None)
    assert (isolated_home / "auth.json").resolve() == auth.resolve()
    provider.cleanup()


def test_distinct_terminals_get_distinct_homes(tmp_path):
    first = make_provider(terminal_id="one")
    second = make_provider(terminal_id="two")
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        first_home = first._prepare_grok_home(None)
        second_home = second._prepare_grok_home(None)
    assert first_home != second_home
    assert (first_home / "config.toml").exists()
    assert (second_home / "config.toml").exists()
    first.cleanup()
    assert not first_home.exists()
    assert second_home.exists()
    second.cleanup()


def test_cleanup_is_idempotent(tmp_path):
    provider = make_provider()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        provider._prepare_grok_home(None)
    provider.cleanup()
    provider.cleanup()
    assert provider.grok_home is None


def test_cleanup_reconstructs_deterministic_home_after_restart(tmp_path):
    original = make_provider(terminal_id="restored-terminal")
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = original._prepare_grok_home(None)
        restored = make_provider(terminal_id="restored-terminal")
        assert restored.grok_home is None
        restored.cleanup()
    assert not home.exists()
    assert restored.grok_home is None


def test_cleanup_refuses_tampered_path_outside_managed_root(tmp_path):
    provider = make_provider()
    outside = tmp_path / "outside"
    outside.mkdir()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        provider._grok_home = outside
        provider.cleanup()
    assert outside.exists()


def test_cleanup_unlinks_managed_home_symlink_without_following_target(tmp_path):
    provider = make_provider()
    target = tmp_path / "auth-source"
    target.mkdir()
    target_file = target / "keep.txt"
    target_file.write_text("keep", encoding="utf-8")
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = provider._home_path()
        home.parent.mkdir(parents=True)
        home.symlink_to(target, target_is_directory=True)
        provider.cleanup()
    assert not home.exists()
    assert target_file.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("symlinked_ancestor", ["cao_home", "grok", "terminals"])
def test_cleanup_refuses_symlinked_managed_ancestor(tmp_path, symlinked_ancestor):
    """Never let a lexical CAO path escape through a symlinked ancestor."""

    provider = make_provider(terminal_id=f"symlinked-{symlinked_ancestor}")
    configured_home = tmp_path / "configured-cao-home"
    outside = tmp_path / "outside"
    outside.mkdir()

    if symlinked_ancestor == "cao_home":
        real_home = outside / "real-cao-home"
        real_home.mkdir()
        configured_home.symlink_to(real_home, target_is_directory=True)
        managed_root = real_home / "grok" / "terminals"
    elif symlinked_ancestor == "grok":
        configured_home.mkdir()
        grok_target = outside / "grok"
        grok_target.mkdir()
        (configured_home / "grok").symlink_to(grok_target, target_is_directory=True)
        managed_root = grok_target / "terminals"
    else:
        (configured_home / "grok").mkdir(parents=True)
        terminals_target = outside / "terminals"
        terminals_target.mkdir()
        (configured_home / "grok" / "terminals").symlink_to(
            terminals_target, target_is_directory=True
        )
        managed_root = terminals_target

    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", configured_home):
        escaped_home = managed_root / provider._home_path().name
        escaped_home.mkdir(parents=True)
        sentinel = escaped_home / "must-not-delete"
        sentinel.write_text("keep", encoding="utf-8")

        provider.cleanup()

    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_bundled_server_gains_this_cao_address(monkeypatch):
    """P3-2: Grok is resolver-routed (``_render_mcp_config`` calls
    ``resolve_mcp_server_config``) but was only covered through the resolver's
    own unit tests, not at the provider level."""
    monkeypatch.setenv("CAO_API_PORT", "9899")
    monkeypatch.delenv("CAO_API_HOST", raising=False)
    monkeypatch.delenv("CAO_HOME_DIR", raising=False)
    rendered = make_provider()._render_mcp_config(
        {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
    )
    assert 'CAO_API_PORT" = "9899"' in rendered


def test_default_cao_mcp_config_is_unchanged(monkeypatch):
    for key in ("CAO_API_HOST", "CAO_API_PORT", "CAO_HOME_DIR"):
        monkeypatch.delenv(key, raising=False)
    rendered = make_provider()._render_mcp_config(
        {"cao-mcp-server": {"command": "cao-mcp-server", "args": []}}
    )
    assert "CAO_API_PORT" not in rendered
    assert "CAO_HOME_DIR" not in rendered


def test_url_mcp_rejects_unknown_transport():
    with pytest.raises(ProviderError, match="unsupported URL transport"):
        make_provider()._render_mcp_config(
            {"unknown": {"url": "https://mcp.example.invalid", "type": "websocket"}}
        )


def test_cleanup_failure_keeps_home_retryable(tmp_path):
    provider = make_provider()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = provider._prepare_grok_home(None)
    with patch(
        "cli_agent_orchestrator.providers.grok_cli.shutil.rmtree",
        side_effect=OSError("busy"),
    ):
        provider.cleanup()
    assert provider.grok_home == home
    provider.cleanup()
    assert provider.grok_home is None
    assert not home.exists()


def test_cleanup_stops_residual_process_before_removing_home(tmp_path):
    provider = make_provider()
    proc = MagicMock()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = provider._prepare_grok_home(None)
        with (
            patch.object(GrokCliProvider, "_pids_using_home", side_effect=[{12345}, set()]),
            patch.object(GrokCliProvider, "_inspect_home_process", return_value=proc),
        ):
            provider.cleanup()

    proc.send_signal.assert_called_once_with(signal.SIGTERM)
    assert not home.exists()


def test_cleanup_retains_home_when_residual_process_cannot_stop(tmp_path):
    provider = make_provider()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = provider._prepare_grok_home(None)
        with patch.object(provider, "_stop_home_processes", return_value=False):
            provider.cleanup()

    assert home.exists()
    assert provider.grok_home == home


def test_cleanup_retains_home_when_process_scan_is_unavailable(tmp_path):
    provider = make_provider()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = provider._prepare_grok_home(None)
        with (
            patch(
                "cli_agent_orchestrator.providers.grok_cli.psutil.pids",
                side_effect=psutil.Error("blocked"),
            ),
            patch("cli_agent_orchestrator.providers.grok_cli.os.kill") as kill,
            patch("cli_agent_orchestrator.providers.grok_cli.shutil.rmtree") as rmtree,
        ):
            provider.cleanup()

    kill.assert_not_called()
    rmtree.assert_not_called()
    assert home.exists()
    assert provider.grok_home == home


def test_cleanup_is_retryable_when_portable_process_inspection_is_unavailable(tmp_path):
    """Simulate a macOS/permission failure without depending on Linux ``/proc``."""

    provider = make_provider()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path):
        home = provider._prepare_grok_home(None)
        with patch.object(GrokCliProvider, "_pids_using_home", side_effect=[None, set()]):
            assert provider.cleanup() is False
            assert home.exists()
            # The next lifecycle attempt gets a fresh process enumeration and
            # completes; this is the contract ProviderManager relies on.
            assert provider.cleanup() is True
    assert not home.exists()


def test_home_process_scan_fails_closed_for_unreadable_same_user_environment(tmp_path):
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.psutil.pids", return_value=[987654]),
        patch.object(GrokCliProvider, "_pid_uses_home", return_value=None),
    ):
        assert GrokCliProvider._pids_using_home(tmp_path) is None


def test_home_process_fails_closed_when_candidate_environment_is_protected(tmp_path):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = "grok"
    proc.exe.return_value = "/usr/local/bin/grok"
    proc.cmdline.return_value = ["grok"]
    proc.environ.side_effect = psutil.AccessDenied(pid=12345)
    with patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is None


@pytest.mark.parametrize(
    "executable, cmdline, environ_matches_home",
    [
        ("/usr/bin/python3", [], False),
        ("", ["python3", "/usr/local/bin/cao-mcp-server"], True),
    ],
)
def test_home_process_empty_identity_during_exec_is_uncertain(
    tmp_path, executable, cmdline, environ_matches_home
):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = "python3"
    proc.exe.return_value = executable
    proc.cmdline.return_value = cmdline
    proc.environ.return_value = {"GROK_HOME": str(tmp_path)} if environ_matches_home else {}
    with patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is None


def _process_reading_empty(name="python3"):
    """What Linux shows for a moment while a process starts a new program or ends."""
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = name
    proc.exe.return_value = ""
    proc.cmdline.return_value = []
    proc.environ.return_value = {}
    return proc


def test_cleanup_removes_home_when_an_unrelated_process_is_just_ending(tmp_path):
    """Any Python process that ended during the scan used to keep the home."""
    provider = make_provider()
    looks = [_process_reading_empty(), psutil.NoSuchProcess(pid=12345)]
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.psutil.pids", return_value=[12345]),
        patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", side_effect=looks),
    ):
        home = provider._prepare_grok_home(None)
        assert provider.cleanup() is True
    assert not home.exists()


def test_scan_finds_an_owner_that_was_just_starting_a_program(tmp_path):
    """Looking again must find the live owner, not rule it out."""
    owner = _process_reading_empty("grok")
    owner.exe.return_value = "/usr/local/bin/grok"
    owner.cmdline.return_value = ["grok"]
    owner.environ.return_value = {"GROK_HOME": str(tmp_path)}
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.psutil.pids", return_value=[12345]),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.psutil.Process",
            side_effect=[_process_reading_empty("grok"), owner],
        ),
    ):
        assert GrokCliProvider._pids_using_home(tmp_path) == {12345}


def test_an_owner_that_ends_just_before_the_signal_does_not_keep_the_home(tmp_path):
    with (
        patch.object(GrokCliProvider, "_pids_using_home", side_effect=[{12345}, set()]),
        patch.object(GrokCliProvider, "_inspect_home_process", side_effect=[None, False]),
    ):
        assert GrokCliProvider._stop_home_processes(tmp_path) is True


def test_cleanup_retains_home_while_a_process_stays_unreadable(tmp_path):
    provider = make_provider()
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.psutil.pids", return_value=[12345]),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.psutil.Process",
            return_value=_process_reading_empty(),
        ),
    ):
        home = provider._prepare_grok_home(None)
        assert provider.cleanup() is False
    assert home.exists()


@pytest.mark.parametrize("blocked_attribute", ["uids", "exe", "cmdline"])
def test_cleanup_retains_home_when_process_identity_inspection_is_protected(
    tmp_path, blocked_attribute
):
    """Identity metadata is uncertain on macOS too, so cleanup must fail closed."""

    provider = make_provider()
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = "grok"
    proc.exe.return_value = "/usr/local/bin/grok"
    proc.cmdline.return_value = ["grok"]
    getattr(proc, blocked_attribute).side_effect = psutil.AccessDenied(pid=12345)

    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.psutil.pids", return_value=[12345]),
        patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.rmtree") as rmtree,
    ):
        home = provider._prepare_grok_home(None)
        assert provider.cleanup() is False

    proc.send_signal.assert_not_called()
    rmtree.assert_not_called()
    assert home.exists()


def test_home_process_ignores_different_uid_before_environment_inspection(tmp_path):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid() + 1

    with patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is False

    proc.exe.assert_not_called()


def test_home_process_ignores_process_that_exited_before_inspection(tmp_path):
    with patch(
        "cli_agent_orchestrator.providers.grok_cli.psutil.Process",
        side_effect=psutil.NoSuchProcess(pid=12345),
    ):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is False


@pytest.mark.parametrize(
    "threads, expected", [([1], False), ([2], None), (psutil.ZombieProcess(pid=12345), False)]
)
def test_grok_executable_zombie_error_needs_a_thread_count(tmp_path, threads, expected):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = "grok"
    proc.status.side_effect = [psutil.STATUS_SLEEPING, psutil.STATUS_ZOMBIE]
    proc.exe.side_effect = psutil.ZombieProcess(pid=12345)
    proc.num_threads.side_effect = threads

    with patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is expected
    proc.num_threads.assert_called_once_with()
    proc.environ.assert_not_called()


def test_home_process_stop_rechecks_home_before_signalling_reused_pid(tmp_path):
    with (
        patch.object(GrokCliProvider, "_pids_using_home", side_effect=[{12345}, set()]),
        patch.object(GrokCliProvider, "_inspect_home_process", return_value=False),
    ):
        assert GrokCliProvider._stop_home_processes(tmp_path) is True


def test_home_process_stop_does_not_signal_reused_pid_after_identity_verification(tmp_path):
    """psutil's process object rejects PID reuse between inspect and signal."""
    proc = MagicMock()
    proc.send_signal.side_effect = psutil.NoSuchProcess(pid=12345)
    with (
        patch.object(GrokCliProvider, "_pids_using_home", side_effect=[{12345}, set()]),
        patch.object(GrokCliProvider, "_inspect_home_process", return_value=proc),
        patch("cli_agent_orchestrator.providers.grok_cli.os.kill") as raw_kill,
    ):
        assert GrokCliProvider._stop_home_processes(tmp_path) is True

    proc.send_signal.assert_called_once_with(signal.SIGTERM)
    raw_kill.assert_not_called()


def test_home_process_recognizes_exact_cao_mcp_argv_with_private_home(tmp_path):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = "python3"
    proc.exe.return_value = "/usr/bin/python3"
    proc.cmdline.return_value = ["python3", "/usr/local/bin/cao-mcp-server"]
    proc.environ.return_value = {"GROK_HOME": str(tmp_path)}
    with (patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc),):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is True


@pytest.mark.parametrize(
    "cmdline",
    [
        b"python3\0/tmp/cao-mcp-server-evil\0",
        b"python3\0-c\0cao-mcp-server\0",
    ],
)
def test_home_process_rejects_nonexact_cao_mcp_argv_token(tmp_path, cmdline):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = "python3"
    proc.exe.return_value = "/usr/bin/python3"
    proc.cmdline.return_value = [item.decode() for item in cmdline.split(b"\0") if item]
    with (patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc),):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is False


def test_home_process_rejects_arbitrary_python_even_with_matching_home(tmp_path):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.name.return_value = "python3"
    proc.exe.return_value = "/usr/bin/python3"
    proc.cmdline.return_value = ["python3", "-c"]
    with (patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc),):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is False


def test_home_process_rejects_non_grok_executable_with_matching_home(tmp_path):
    proc = MagicMock()
    proc.uids.return_value.effective = os.geteuid()
    proc.exe.return_value = "/tmp/notgrok-helper"
    proc.cmdline.return_value = ["notgrok-helper"]
    proc.environ.return_value = {"GROK_HOME": str(tmp_path)}
    with patch("cli_agent_orchestrator.providers.grok_cli.psutil.Process", return_value=proc):
        assert GrokCliProvider._pid_uses_home(12345, tmp_path) is False


@pytest.mark.asyncio
async def test_startup_trust_screen_fails_explicitly_without_auto_acceptance():
    provider = make_provider()
    trust_screen = (
        "Do you trust the contents of this directory?\n"
        "Grok Build may run or modify contents in this directory, posing security risks.\n"
        "Yes, proceed  y\nNo, quit  n"
    )
    with (
        patch.object(status_monitor, "get_buffer", return_value=trust_screen),
        patch.object(status_monitor, "get_status"),
    ):
        with pytest.raises(ProviderError, match="does not automatically trust"):
            await provider._wait_for_startup_ready(timeout=1)


@pytest.mark.asyncio
async def test_startup_ready_accepts_idle_status():
    provider = make_provider()
    with (
        patch.object(status_monitor, "get_buffer", return_value="normal composer"),
        patch.object(status_monitor, "get_status", return_value=TerminalStatus.IDLE),
    ):
        await provider._wait_for_startup_ready(timeout=1)


@pytest.mark.asyncio
async def test_initialize_success_is_async_and_repairs_config_mode(tmp_path):
    provider = make_provider()
    backend = MagicMock()
    event_loop_progressed = False

    async def progress_loop():
        nonlocal event_loop_progressed
        await asyncio.sleep(0)
        event_loop_progressed = True

    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch.object(provider, "_wait_for_startup_ready", new=AsyncMock()),
        patch("cli_agent_orchestrator.providers.grok_cli.get_backend", return_value=backend),
        patch("cli_agent_orchestrator.services.status_monitor.status_monitor.notify_input_sent"),
    ):
        result, _ = await asyncio.gather(provider.initialize(), progress_loop())
    assert result is True
    assert event_loop_progressed is True
    # notify_input_sent only arms StatusMonitor stickiness. A CLI launch is not
    # a user task and must not increment the provider's turn counter.
    assert provider._turns == 0
    backend.send_keys.assert_called_once()
    assert stat.S_IMODE((provider.grok_home / "config.toml").stat().st_mode) == 0o600
    provider.cleanup()


@pytest.mark.asyncio
async def test_initialize_shell_timeout_cleans_partial_state(tmp_path):
    provider = make_provider()
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.wait_for_shell",
            new=AsyncMock(return_value=False),
        ),
    ):
        with pytest.raises(TimeoutError, match="Shell initialization"):
            await provider.initialize()
    assert provider.grok_home is None


@pytest.mark.asyncio
async def test_initialize_cli_timeout_removes_generated_home(tmp_path):
    provider = make_provider()
    backend = MagicMock()
    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            provider,
            "_wait_for_startup_ready",
            new=AsyncMock(side_effect=TimeoutError("Grok CLI initialization timed out after 60s")),
        ),
        patch("cli_agent_orchestrator.providers.grok_cli.get_backend", return_value=backend),
        patch("cli_agent_orchestrator.services.status_monitor.status_monitor.notify_input_sent"),
    ):
        with pytest.raises(TimeoutError, match="Grok CLI initialization"):
            await provider.initialize()
    assert provider.grok_home is None


@pytest.mark.asyncio
async def test_initialize_failure_offloads_recursive_cleanup(tmp_path):
    provider = make_provider()
    backend = MagicMock()
    original_cleanup = provider.cleanup
    cleanup_threaded = False

    async def observing_to_thread(function, *args, **kwargs):
        nonlocal cleanup_threaded
        if function == original_cleanup:
            cleanup_threaded = True
        return function(*args, **kwargs)

    with (
        patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path),
        patch("cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/bin/grok"),
        patch(
            "cli_agent_orchestrator.providers.grok_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            provider,
            "_wait_for_startup_ready",
            new=AsyncMock(side_effect=TimeoutError("Grok CLI initialization timed out after 60s")),
        ),
        patch("cli_agent_orchestrator.providers.grok_cli.get_backend", return_value=backend),
        patch("cli_agent_orchestrator.providers.grok_cli.asyncio.to_thread", observing_to_thread),
        patch("cli_agent_orchestrator.services.status_monitor.status_monitor.notify_input_sent"),
    ):
        with pytest.raises(TimeoutError, match="Grok CLI initialization"):
            await provider.initialize()
    assert cleanup_threaded is True


def test_atomic_write_repairs_existing_permissive_mode(tmp_path):
    target = tmp_path / "config.toml"
    target.write_text("old", encoding="utf-8")
    os.chmod(target, 0o664)
    make_provider()._atomic_write_private(target, "new\n")
    assert target.read_text(encoding="utf-8") == "new\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_streamable_http_is_written_as_grok_http():
    """Reproduced by review 3 on #584: CAO and Grok name the same transport differently.

    The Agent Plugins ``mcp.json`` schema and CAO's mapper use the MCP spec's
    ``streamable-http``; Grok's TOML calls it ``http``. Before the alias, wiring
    Grok into plugin delivery meant a schema-valid plugin server raised
    ``ProviderError`` out of ``_render_mcp_config`` — during terminal creation,
    so the whole agent failed to launch rather than losing one tool.
    """
    rendered = make_provider()._render_mcp_config(
        {"remote": {"url": "https://mcp.example.invalid", "type": "streamable-http"}}
    )
    assert 'type = "http"' in rendered
    assert "streamable-http" not in rendered


def test_sse_is_still_written_as_sse():
    """SSE requires an explicit type in Grok, so it must not collapse to http."""
    rendered = make_provider()._render_mcp_config(
        {"remote": {"url": "https://mcp.example.invalid", "type": "sse"}}
    )
    assert 'type = "sse"' in rendered


def test_the_profile_load_is_wrapped_in_plugin_delivery(tmp_path, monkeypatch):
    """The launch-time seam: Grok must see installed plugins' MCP servers.

    Asserted on the provider key as well as the call, because the key selects the
    transport row — passing the module name instead of the ``ProviderType`` value
    would silently fall through to the stdio-only default.
    """
    from cli_agent_orchestrator.models.provider import ProviderType

    calls = []

    def spy(profile, provider=None):
        calls.append((profile, provider))
        return profile

    monkeypatch.setattr("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path)
    monkeypatch.setattr("cli_agent_orchestrator.providers.grok_cli._with_plugin_mcp", spy)
    monkeypatch.setattr(
        "cli_agent_orchestrator.providers.grok_cli.load_agent_profile",
        lambda _name: _profile(),
    )

    provider = make_provider(agent_profile="analyst")
    with patch(
        "cli_agent_orchestrator.providers.grok_cli.shutil.which", return_value="/usr/bin/grok"
    ):
        provider._build_grok_command()

    assert calls, "grok built its command without passing the profile through plugin delivery"
    assert all(provider_key == ProviderType.GROK_CLI.value for _, provider_key in calls), calls


def _fake_grok(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake-grok"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def _worker_config(tmp_path: Path, binary: str) -> dict:
    provider = make_provider()
    with patch("cli_agent_orchestrator.providers.grok_cli.CAO_HOME_DIR", tmp_path / "cao"):
        home = provider._prepare_grok_home(None, binary)
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
        provider.cleanup()
    return config


def test_worker_config_disables_only_user_hooks_that_wait_for_folder_trust(tmp_path):
    def hook(plugin: str, waits: bool = True) -> dict:
        return {
            "source": {"type": "plugin", "plugin_name": plugin},
            "waitsForFolderTrust": waits,
        }

    report = {
        "plugins": [
            {"name": "hooky", "scope": "user"},
            {"name": "quiet", "scope": "user"},
            {"name": "from-repo", "scope": "project"},
        ],
        "hooks": [
            hook("hooky"),
            hook("quiet", waits=False),
            hook("from-repo"),
            {"source": {"type": "user"}, "waitsForFolderTrust": True},
        ],
    }
    binary = _fake_grok(tmp_path, f"cat <<'JSON'\n{json.dumps(report)}\nJSON")

    config = _worker_config(tmp_path, binary)

    assert config["compat"]["claude"]["hooks"] is False
    assert config["compat"]["cursor"]["hooks"] is False
    assert config["plugins"]["disabled"] == ["hooky"]
    assert config["toolset"]["bash"]["login_shell_capture"] is False
    assert "folder_trust" not in config


@pytest.mark.parametrize("body", ["exit 2", "echo not-json", "echo '{}'", "echo '[]'"])
def test_unreadable_grok_inspect_keeps_the_rest_of_the_worker_config(tmp_path, body):
    config = _worker_config(tmp_path, _fake_grok(tmp_path, body))

    assert config["compat"]["claude"]["hooks"] is False
    assert "plugins" not in config
