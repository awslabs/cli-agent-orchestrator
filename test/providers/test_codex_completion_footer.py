"""Codex 0.155+ ends a turn with a completion footer ("Worked for 32s • 4:19 PM").

Codex streams the final answer with no spinner. Before the footer is drawn, a
frame of a streaming answer looked like a finished turn: the handoff returned a
partial reply, or, when the user message had scrolled away, a spinner line. The
frames below are trimmed from live codex-cli 0.160.0 panes (2026-10-11).
"""

import json
import re
import time
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.codex import (
    APPROVAL_PROMPT_FOOTER,
    COMPLETION_FOOTER_PATTERN,
    EXIT_CHECK_INTERVAL_S,
    PICKER_HINT_ROW_PATTERN,
    CodexProvider,
    _banner_version,
    _body_rows,
    _compute_tui_footer_cutoff,
    _dispatched_echoes,
    _is_completion_footer,
    _RefusalWriteScanner,
)

STATUS_BAR = "  gpt-6 max · /tmp/project                       ⚠ 1 warning · f2 to view"
SHORTCUTS_BAR = "  ← for agents · ? for shortcuts                       ⚠ 1 warning · f2 to view"
COMPOSER = "› Ask Codex to do anything"
BANNER = [
    "╭──────────────────────────────────────────╮",
    "│ >_ OpenAI Codex (v0.160.0)               │",
    "│     /tmp/project                         │",
    "╰──────────────────────────────────────────╯",
    "  To get started, describe a task or try one of these commands:",
    "  /init - create an AGENTS.md file with instructions for Codex",
]
TASK = [
    "› Analyze Dataset A: [1, 2, 3, 4, 5].",
    "  Calculate mean, median, and standard deviation.",
]
V0160 = (0, 160, 0)


def footer_provider(version=V0160) -> CodexProvider:
    provider = CodexProvider("test1234", "test-session", "window-0")
    provider._codex_version = version
    provider._ends_turns_with_footer = True
    return provider


def screen(*rows: str) -> list[str]:
    return [*rows, COMPOSER, STATUS_BAR]


def dispatch(provider: CodexProvider, message: str, baseline_frame: list[str]) -> CodexProvider:
    """Send ``message`` as terminal_service does, over a pane showing ``baseline_frame``."""
    with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
        get_backend.return_value.get_history.return_value = "\n".join(baseline_frame)
        provider.notify_status_buffer_reset((provider._buffer_epoch or 0) + 1)
        provider.mark_input_received()
        provider.record_dispatched_message(message)
    return provider


def attributed_provider(baseline_frame: list[str], message: str) -> CodexProvider:
    """A footer-mode provider that recorded ``message`` over ``baseline_frame``."""
    return dispatch(footer_provider(), message, baseline_frame)


def write(provider: CodexProvider, *chunks: str) -> CodexProvider:
    """Hand pane output to the provider as StatusMonitor does, in its buffer epoch."""
    for chunk in chunks:
        provider.record_status_chunk(chunk, provider._buffer_epoch or 0)
    return provider


def history_rows(*rows: str) -> str:
    """Pane output that adds ``rows`` to Codex's history, the way
    insert_history.rs writes a row: "\\r\\n", colors, erase to end of line, spans."""
    return "".join(f"\r\n\x1b[39;49m\x1b[K{row}\x1b[39m\x1b[49m\x1b[0m" for row in rows)


def user_cell(message: str) -> str:
    """Pane output that adds the user message cell of ``message`` to history,
    in the shape of a live codex-cli 0.169 stream (a shaded row above and
    below, "› " in bold and dim)."""
    first, *rest = message.split("\n")
    return history_rows("", f"\x1b[1m\x1b[2m› \x1b[22m{first}", *(f"  {line}" for line in rest), "")


def refused(provider: CodexProvider, message: str) -> CodexProvider:
    """Write the turn of ``message`` ending in a refusal cell, as Codex does."""
    return write(provider, user_cell(message), REFUSAL_WRITE)


TASK_MESSAGE = (
    "Analyze Dataset A: [1, 2, 3, 4, 5].\nCalculate mean, median, and standard deviation."
)


REFUSAL_HEADING = "ⓘ This content can’t be shown"
APPLY_ROW = "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access"
# The heading as Codex styles it: an accent-colored "ⓘ " span, then the title
# in bold (history_cell/notices.rs, SafetyAccessBlockCell).
REFUSAL_HEADING_SPANS = (
    "\x1b[38;2;99;168;248;49mⓘ \x1b[1m\x1b[39;49mThis content can’t be shown\x1b[22m"
)
# A refusal cell added to history in a 29-row pane, in the escape shapes of a
# live codex-cli 0.169 stream: a scroll region above the composer, the cursor
# at its last row, one "\r\n" row per line (the first one blank, as before
# every cell after the first), then the region and cursor reset.
REFUSAL_WRITE = (
    "\x1b[1;20r\x1b[19;1H"
    + history_rows("", REFUSAL_HEADING_SPANS, f"\x1b[2m{APPLY_ROW}")
    + "\x1b[r\x1b[24;3H"
)
# What Codex writes before it writes the whole transcript again after a width
# change, /clear or a thread switch
# (custom_terminal.rs clear_scrollback_and_visible_screen_ansi).
HISTORY_CLEAR = "\x1b[r\x1b[0m\x1b[H\x1b[2J\x1b[3J\x1b[H"
# Notice::Disabled as Codex draws it at 80 columns (codex-rs/tui/src/chatwidget/
# snapshots/codex_tui__chatwidget__tests__daybreak_refusal_parent_owned.snap).
DISABLED_REFUSAL = (
    REFUSAL_HEADING,
    "  Daybreak is currently off. If you’re doing authorized security work, turn it",
    "  on and try your request again.",
    "  Learn more: https://help.openai.com/en/articles/20001326",
)


class TestSeparateShortcutsBar:
    @pytest.mark.parametrize("separator", [[], [""]])
    def test_completed_turn_and_extraction(self, separator):
        frame = [
            *TASK,
            "• Mean 3.",
            "  Worked for 2s • 4:19 PM",
            "",
            COMPOSER,
            STATUS_BAR,
            *separator,
            SHORTCUTS_BAR,
        ]
        provider = footer_provider((0, 169, 0))
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• Mean 3."
        assert provider.extract_current_composer("\n".join(frame)) == ""

    def test_active_turn_remains_processing(self):
        frame = [*TASK, "• Working (12s • esc to interrupt)", COMPOSER, STATUS_BAR, SHORTCUTS_BAR]
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.PROCESSING

    def test_streaming_reply_with_quoted_footer_is_not_completed(self):
        frame = [
            *TASK,
            "• Example:",
            "  Worked for 2s • 4:19 PM",
            "  More text follows",
            COMPOSER,
            STATUS_BAR,
            SHORTCUTS_BAR,
        ]
        assert footer_provider().get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_quoted_footer_and_background_notice_match_visual_heuristic(self):
        frame = [
            *TASK,
            "• Example:",
            "  Worked for 2s • 4:19 PM",
            "  1 background terminal running · /ps to view · /stop to close",
            COMPOSER,
            STATUS_BAR,
            SHORTCUTS_BAR,
        ]
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_quoted_background_notice_is_preserved_in_response(self):
        notice = "  1 background terminal running · /ps to view · /stop to close"
        frame = [*TASK, "• Notice:", notice, COMPOSER, STATUS_BAR, SHORTCUTS_BAR]
        provider = footer_provider((0, 169, 0))
        assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• Notice:\n" + notice

    def test_scrolled_user_message_does_not_include_composer_or_bars(self):
        frame = ["• Mean 3.", "  Worked for 2s • 4:19 PM", COMPOSER, STATUS_BAR, SHORTCUTS_BAR]
        assert footer_provider().extract_last_message_from_script("\n".join(frame)) == "Mean 3."

    def test_draft_preserves_contiguous_status_lookalike(self):
        frame = [
            *TASK,
            "• Mean 3.",
            "  Worked for 2s • 4:19 PM",
            "› draft message",
            STATUS_BAR,
            SHORTCUTS_BAR,
        ]
        # A contiguous status-looking row can be actual draft text.
        assert footer_provider().extract_current_composer("\n".join(frame)) == (
            "› draft message\n" + STATUS_BAR
        )


class TestComposerWithoutStatusBar:
    @pytest.mark.parametrize("path", ["/tmp/x", "~/x"])
    @pytest.mark.parametrize("status_rows", [[], [STATUS_BAR]])
    @pytest.mark.parametrize("hints", ["  ? for shortcuts", SHORTCUTS_BAR])
    @pytest.mark.parametrize("composer", ["› check foo · {path} and report", "›"])
    @pytest.mark.parametrize("completed", [False, True])
    def test_draft_is_not_a_status_row(self, path, status_rows, hints, composer, completed):
        draft = composer.format(path=path)
        frame = [
            "› old task",
            "• old reply",
            "  Worked for 1s • 4:18 PM",
            "› current task",
            "• result",
            *(["  Worked for 2s • 4:19 PM"] if completed else []),
            "",
            draft,
            "",
            *status_rows,
            hints,
        ]
        provider = footer_provider((0, 169, 0))
        pane = "\n".join(frame)
        assert provider.extract_current_composer(pane) == ("" if draft == "›" else draft)
        expected = TerminalStatus.COMPLETED if completed else TerminalStatus.PROCESSING
        assert provider.get_status_from_screen(frame) == expected
        assert provider.extract_last_message_from_script(pane) == "• result"

    @pytest.mark.parametrize("path", ["/tmp/x", "~/x"])
    @pytest.mark.parametrize("status_rows", [[], [STATUS_BAR]])
    def test_multiline_draft_preserves_continuation(self, path, status_rows):
        draft = [f"› check foo · {path}", "  and report"]
        frame = ["› old task", "• old reply", *draft, "", *status_rows, SHORTCUTS_BAR]
        assert footer_provider((0, 169, 0)).extract_current_composer("\n".join(frame)) == (
            "\n".join(draft)
        )


class TestFooterBoundaries:
    @pytest.mark.parametrize("path", ["/tmp/x", "~/x"])
    def test_reply_without_tui_preserves_task_containing_path(self, path):
        frame = [f"› check foo · {path} and report", "• result"]
        provider = footer_provider((0, 169, 0))
        pane = "\n".join(frame)
        assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING
        assert provider.extract_last_message_from_script(pane) == "• result"
        assert provider.extract_current_composer(pane) is None

    @pytest.mark.parametrize("frame", [["  ? for shortcuts"], ["", "  ? for shortcuts"]])
    def test_hints_without_composer_do_not_return_history(self, frame):
        assert footer_provider((0, 169, 0)).extract_current_composer("\n".join(frame)) is None

    def test_hint_separated_by_more_than_three_rows_preserves_draft(self):
        frame = ["› old task", "• old reply", "› draft", "", "", "", "  ? for shortcuts"]
        assert footer_provider((0, 169, 0)).extract_current_composer("\n".join(frame)) == "› draft"

    def test_notice_without_preceding_row_is_not_completion(self):
        frame = [BACKGROUND_NOTICE, "›", STATUS_BAR, SHORTCUTS_ROW]
        provider = footer_provider((0, 169, 0))
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        assert provider.extract_current_composer("\n".join(frame)) == ""
        with pytest.raises(ValueError, match="No Codex response found"):
            provider.extract_last_message_from_script("\n".join(frame))

    @pytest.mark.parametrize("completed", [False, True])
    def test_notice_after_blank_rows_requires_completion_footer(self, completed):
        frame = [
            "› task",
            "• result",
            *(["  Worked for 2s • 4:19 PM"] if completed else []),
            "",
            "",
            BACKGROUND_NOTICE,
            "",
            "› draft",
            STATUS_BAR,
            SHORTCUTS_ROW,
        ]
        provider = footer_provider((0, 169, 0))
        pane = "\n".join(frame)
        assert provider.get_status_from_screen(frame) == (
            TerminalStatus.COMPLETED if completed else TerminalStatus.PROCESSING
        )
        assert provider.extract_last_message_from_script(pane) == (
            "• result" if completed else "• result\n\n\n" + BACKGROUND_NOTICE
        )
        assert provider.extract_current_composer(pane) == "› draft\n" + STATUS_BAR


class TestCompletionFooterPattern:
    @pytest.mark.parametrize(
        "line",
        [
            "  Worked for 32s • 4:19 PM",
            "  Worked for 2s • 16:19",
            "  Worked for <1s • 4:19 PM",
            "  Worked for 1h 2m 3s • Oct 3 4:19 PM",
            "  Worked for 5s • 4:19 PM • 3 tool calls (2s)",
            "  Worked for 1m 5s · done 4:19 PM",
            "  done 4:19 PM",
            "  done Oct 3 at 4:19 PM",
            "  4:19 PM",
            "  16:19",
        ],
    )
    def test_footer_forms_of_0_155_and_later(self, line):
        assert re.search(COMPLETION_FOOTER_PATTERN, line, re.MULTILINE), line

    @pytest.mark.parametrize(
        "line",
        [
            # 0.154 and earlier: a rule ABOVE the final message, not a turn end.
            "─ Worked for 1m 5s ────────────────────────────",
            "  The meeting is at 4:19 PM today.",
            "  12:30 and 13:00",
            # A live footer always has the time; without it, this is reply text.
            "  Worked for 1m 5s",
            "  Worked for 2s",
            STATUS_BAR,
            "",
        ],
    )
    def test_other_lines_are_not_a_footer(self, line):
        assert not re.search(COMPLETION_FOOTER_PATTERN, line, re.MULTILINE), line

    @pytest.mark.parametrize(
        ("line", "version", "expected"),
        [
            ("  Worked for 32s • 4:19 PM", V0160, True),
            ("  done 4:19 PM", (0, 155, 0), True),
            # Only 0.156 to 0.158 draw a bare time; a reply row can look the same.
            ("  4:19 PM", (0, 158, 0), True),
            ("  4:19 PM", V0160, False),
            ("  09:00 · Standup", V0160, False),
        ],
    )
    def test_bare_time_is_a_footer_only_where_codex_draws_one(self, line, version, expected):
        assert _is_completion_footer(line, version) is expected


class TestStatusWithCompletionFooter:
    def test_fresh_terminal_is_idle(self):
        assert footer_provider().get_status_from_screen(screen(*BANNER)) == TerminalStatus.IDLE

    def test_streaming_answer_without_footer_is_processing(self):
        """No spinner while the answer streams; the old rules read COMPLETED here."""
        frame = screen(
            *BANNER,
            *TASK,
            "• The mean and median of [1, 2, 3, 4, 5] are both 3, because the values",
            "  are evenly spaced around the middle value.",
        )
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.PROCESSING

    def test_footer_after_the_reply_is_completed(self):
        frame = screen(*BANNER, *TASK, "• Mean 3, median 3.", "", "  Worked for 32s • 4:19 PM")
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_streaming_reply_whose_newest_row_reads_worked_for_is_processing(self):
        """A reply row such as "Worked for 2s" is not the footer (no time)."""
        frame = screen(*TASK, "• Summary:", "  Worked for 2s")
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.PROCESSING
        assert footer_provider()._strip_completion_footer("• Summary:\n  Worked for 2s") == (
            "• Summary:\n  Worked for 2s"
        )

    def test_streaming_reply_whose_newest_row_is_a_time_is_processing(self):
        frame = screen(*TASK, "• Agenda:", "  09:00 · Standup")
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.PROCESSING

    def test_user_message_with_nothing_under_it_is_unknown(self):
        """A torn redraw, or a turn that has not drawn its first row: no
        evidence either way, so StatusMonitor keeps the last status."""
        frame = screen(*BANNER, *TASK)
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.UNKNOWN

    def test_footer_like_line_in_the_user_message_does_not_complete(self):
        frame = screen("› Plan the day:", "  Worked for 5s • 4:19 PM")
        assert footer_provider().get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_long_answer_whose_user_message_scrolled_away_is_processing(self):
        frame = screen(*(f"  Row {n} of a long template." for n in range(40)))
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.PROCESSING

    def test_long_answer_whose_user_message_scrolled_away_completes_on_footer(self):
        frame = screen(
            *(f"  Row {n} of a long template." for n in range(40)),
            "",
            "  Worked for 55s • 4:15 PM",
        )
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("with_status_bar", [False, True])
    def test_attributed_long_reply_completes_after_echo_and_message_scroll_away(
        self, with_status_bar
    ):
        provider = TestEmptyDispatchedTurn()._dispatched_provider("a very long task " * 8)
        frame = [
            *(f"• Reply row {n}" for n in range(40)),
            "  Worked for 55s • 4:15 PM",
            COMPOSER,
            *([STATUS_BAR] if with_status_bar else []),
        ]
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_attributed_long_prose_reply_completes_with_0_169_blank_rows(self):
        """Codex 0.169 leaves two blank rows between the completion footer and
        the composer. A dispatched reply longer than the pane shows neither the
        echo nor a bullet, only prose rows, then the footer and the blank rows
        (#1390). The turn must still read as completed."""
        provider = TestEmptyDispatchedTurn()._dispatched_provider("a very long task " * 8)
        provider._codex_version = (0, 169, 0)
        frame = [
            *(f"  Row {n} of a long review, plain prose." for n in range(40)),
            "",
            "  Worked for 55s • 4:15 PM",
            "",
            "",
            COMPOSER,
            STATUS_BAR,
            SHORTCUTS_BAR,
        ]
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_previous_turn_footer_does_not_complete_the_next_turn(self):
        frame = screen(
            *TASK,
            "• Mean 3, median 3.",
            "  Worked for 32s • 4:19 PM",
            "› Now analyze Dataset B.",
            "• Working (3s • esc to interrupt)",
        )
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.PROCESSING

    def test_frame_without_status_bar_is_unknown(self):
        """A redraw in progress: UNKNOWN keeps the last status in StatusMonitor."""
        frame = [*TASK, "• Mean 3, median 3.", COMPOSER]
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.UNKNOWN

    def test_finished_turn_without_status_bar_is_completed(self):
        """The bar can stop fitting the pane (an attach resize); the footer of
        the turn still ends it."""
        frame = [*TASK, "• Mean 3, median 3.", "  Worked for 32s • 4:19 PM", COMPOSER]
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_blank_rows_at_the_end_of_a_pane_read(self):
        frame = "\n".join([*screen(*BANNER), "", "   ", ""])
        assert footer_provider().get_status(frame) == TerminalStatus.IDLE

    def test_error_cell_ends_the_turn_without_footer(self):
        frame = screen(*TASK, "■ stream disconnected before completion")
        assert footer_provider().get_status_from_screen(frame) != TerminalStatus.PROCESSING

    def test_content_refusal_daybreak_cell_ends_turn_without_footer(self):
        """Codex Daybreak / content-filter refusal draws ⓘ instead of ■ or a footer,
        once Codex has written the dispatched message's cell and then the refusal."""
        daybreak = [
            "• Ran git diff --stat",
            "  └ 10 files changed",
            "",
            "ⓘ This content can’t be shown",
            "  We take extra care with some cybersecurity requests. If you’re doing authorized security work, apply for Daybreak to get",
            "  broader access.",
            "  Learn more: https://help.openai.com/en/articles/20001326",
            "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access",
        ]
        provider = refused(
            attributed_provider(
                screen("› prev", "• ok", "  Worked for 1s • 4:18 PM"), TASK_MESSAGE
            ),
            TASK_MESSAGE,
        )
        # With user task visible and prior tool activity
        frame = screen(*TASK, *daybreak)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

        # Immediate refusal with no prior assistant bullet must still COMPLETE (not IDLE)
        immediate = screen(*TASK, "ⓘ This content can't be shown", "  Apply for Daybreak")
        assert provider.get_status_from_screen(immediate) == TerminalStatus.COMPLETED

        # Long turn where user task scrolled off the viewport (with and without prior bullet)
        scrolled = screen(*daybreak)
        assert provider.get_status_from_screen(scrolled) == TerminalStatus.COMPLETED
        scrolled_bare = screen(*daybreak[3:])
        assert provider.get_status_from_screen(scrolled_bare) == TerminalStatus.COMPLETED

        # Clipped viewport where STATUS_BAR no longer fits, leaving refusal + composer
        no_status_bar = [*TASK, *daybreak, COMPOSER]
        assert provider.get_status_from_screen(no_status_bar) == TerminalStatus.COMPLETED

        # The same frames with no refusal written since the dispatch, or with no
        # dispatch on record: the screen alone cannot date a refusal.
        for unwritten in (frame, immediate, scrolled, scrolled_bare, no_status_bar):
            dispatched = attributed_provider(
                screen("› prev", "• ok", "  Worked for 1s • 4:18 PM"), TASK_MESSAGE
            )
            assert dispatched.get_status_from_screen(unwritten) != TerminalStatus.COMPLETED
            watched = refused(footer_provider(), TASK_MESSAGE)
            assert watched.get_status_from_screen(unwritten) != TerminalStatus.COMPLETED

    def test_quoted_or_unrelated_info_cell_does_not_end_turn(self):
        """Only a terminal column-0 content-refusal cell ends a footer-mode turn early,
        even after a refusal was written. These frames also read PROCESSING on main,
        before refusal cells ended a turn."""
        provider = refused(
            attributed_provider(
                screen("› prev", "• ok", "  Worked for 1s • 4:18 PM"), TASK_MESSAGE
            ),
            TASK_MESSAGE,
        )
        quoted = screen(*TASK, "• ⓘ This content can’t be shown")
        assert provider.get_status_from_screen(quoted) == TerminalStatus.PROCESSING

        unrelated = screen(*TASK, "• Ran pytest", "ⓘ Context compacted")
        assert provider.get_status_from_screen(unrelated) == TerminalStatus.PROCESSING

        # Streaming activity after an earlier refusal line must stay PROCESSING
        continuing = screen(*TASK, "ⓘ This content can’t be shown", "• Continuing next step")
        assert provider.get_status_from_screen(continuing) == TerminalStatus.PROCESSING

    def test_stale_pre_dispatch_daybreak_refusal_does_not_complete_new_turn(self):
        """A refusal written for one dispatch does not complete the next one."""
        stale_frame = screen(
            *TASK,
            "• Ran git diff --stat",
            "  └ 10 files changed",
            "",
            "ⓘ This content can’t be shown",
            "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access",
        )
        provider = refused(
            attributed_provider(
                screen("› prev", "• ok", "  Worked for 1s • 4:18 PM"), TASK_MESSAGE
            ),
            TASK_MESSAGE,
        )
        assert provider.get_status_from_screen(stale_frame) == TerminalStatus.COMPLETED
        dispatch(provider, "Review the next file.", stale_frame)
        assert provider.get_status_from_screen(stale_frame) == TerminalStatus.PROCESSING
        # Nor does the same refusal still on its way to CAO after the dispatch.
        write(provider, REFUSAL_WRITE)
        assert provider.get_status_from_screen(stale_frame) == TerminalStatus.PROCESSING

    def test_a_refusal_written_after_the_dispatch_ends_the_turn(self):
        """A new tool result and refusal complete once Codex writes them."""
        baseline_frame = screen(
            *TASK,
            "• Ran git diff --stat",
            "  └ 10 files changed",
            "",
            "ⓘ This content can’t be shown",
            "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access",
        )
        new_frame = screen(
            "• Ran pytest test/auth.py",
            "  └ 4 passed",
            "",
            "ⓘ This content can’t be shown",
            "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access",
        )
        provider = attributed_provider(baseline_frame, "Run the auth tests.")
        assert provider.get_status_from_screen(new_frame) != TerminalStatus.COMPLETED
        write(provider, user_cell("Run the auth tests."))
        write(provider, history_rows("• Ran pytest test/auth.py", "  └ 4 passed", ""))
        assert provider.get_status_from_screen(new_frame) != TerminalStatus.COMPLETED
        write(provider, REFUSAL_WRITE)
        assert provider.get_status_from_screen(new_frame) == TerminalStatus.COMPLETED

    def test_empty_retry_after_a_refused_identical_prompt_is_not_attributed(self):
        """An empty turn ends on a bare footer, a rule of the footer path that this
        change leaves as on main: the echo of a repeated message is attributed only
        after the previous attempt's footer, and a refused attempt draws none, so
        this retry keeps the last status and waits for the timeout."""
        prompt = "Review the security patch."
        block = (f"› {prompt}", REFUSAL_HEADING, APPLY_ROW)
        provider = attributed_provider(screen(*block), prompt)
        retry_frame = screen(*block, f"› {prompt}", "  Worked for 1s • 4:20 PM")
        assert provider.get_status_from_screen(retry_frame) != TerminalStatus.COMPLETED

    def test_latest_of_two_refusal_cells_decides(self):
        """With two refusal cells in one searched region, only the last one can
        end the turn, and extraction returns only that cell."""
        older = [REFUSAL_HEADING, "  We take extra care with some cybersecurity requests."]
        frame = screen(*older, "• Ran pytest test/auth.py", "  └ 4 passed", "", *DISABLED_REFUSAL)
        provider = refused(
            attributed_provider(screen("› prev", "• ok", "  Worked for 1s • 4:18 PM"), "Run it."),
            "Run it.",
        )
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "\n".join(
            DISABLED_REFUSAL
        )
        assert (
            provider.get_status_from_screen(screen(*older, "• Ran pytest test/auth.py"))
            == TerminalStatus.PROCESSING
        )

    def test_footer_turn_after_a_refusal_keeps_the_footer_rules(self):
        """The baseline's last turn ended with a footer, after an earlier refused
        attempt of the same message. A taller pane that reveals an older footer
        is not a new turn, and the refusal path does not take over."""
        footer = "  Worked for 1s • 4:12 PM"
        baseline = ["› Review the patch.", REFUSAL_HEADING, APPLY_ROW, "› Q", "• ok", footer]
        provider = attributed_provider(screen(*baseline), "Review the patch.")
        assert (
            provider.get_status_from_screen(screen(footer, *baseline)) != TerminalStatus.COMPLETED
        )

    def test_answered_retry_with_clipped_status_bar_completes(self):
        """A retry answered normally after a refusal, drawn without the status
        bar, completes through the reply evidence."""
        prompt = "Review the security patch."
        block = [f"› {prompt}", REFUSAL_HEADING, APPLY_ROW]
        provider = attributed_provider(screen(*block), prompt)
        reply = [f"› {prompt}", "• Here is the review.", "  Worked for 3s • 4:20 PM"]
        for composer in ("› ", COMPOSER):
            frame = [*block, *reply, composer]
            assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
            assert provider.extract_last_message_from_script("\n".join(frame)) == (
                "• Here is the review."
            )

    @pytest.mark.parametrize(
        "hint",
        [
            "enter select · esc back",
            "ctrl+j select · q back",
            "^J select · ctrl+x g back",
            "⌃j select · ⌃[ back",
            "⇧enter select · ⌥← back",
            "ctrl+x ctrl+s select · f2 back",
            # crossterm's names for other keys, and a punctuation key.
            "enter select · delete back",
            "fwd del back",
            "⌃delete back",
            "back tab back",
            "- select · esc back",
            # One list action unbound: Codex leaves out that half of the hint.
            "enter select",
            "esc back",
        ],
    )
    def test_daybreak_picker_with_any_keymap_is_waiting(self, hint):
        """Codex builds the picker hint from the user's keymap: "<key> select ·
        <key> back" (picker_hint_line_for_keymap in bottom_pane/popup_consts.rs)."""
        picker = [
            "  Turn on Daybreak for your next request?",
            "",
            "› 1. Enable Daybreak",
            "  2. Not now",
            "",
            f"  {hint}",
        ]
        frame = [*TASK, *DISABLED_REFUSAL, "", *picker, STATUS_BAR]
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.parametrize(
        "line",
        [
            "  enter select · esc cancel",
            "  enter select · esc quit",
            "  Then go back to the list and select one.",
            "• enter select · esc back is the picker hint",
            # Codex insets the hint by two columns.
            "enter select · esc back",
            # Prose rows with a word before "select" or "back" that is not a key.
            "  and select",
            "  or roll back",
            "  Please select",
            "  go back",
            "  • select",
            "• Rolling back",
            "■ Failed back",
            # Labels Codex cannot configure: function keys end at F24, character
            # keys are printable ASCII, and a modifier is not repeated.
            "  f99 back",
            "  f1١ back",
            "  é select",
            "  ⌃⌃j select",
            "  ctrl+ctrl+j select",
            "  ⇧⌃j select",
            "  shift+ctrl+j select",
        ],
    )
    def test_picker_hint_needs_codexs_labels_on_their_own_row(self, line):
        """Codex never draws these rows, so they are not a picker hint."""
        assert not re.match(PICKER_HINT_ROW_PATTERN, line)

    @pytest.mark.parametrize(
        "row",
        [
            "• Rolling back",
            "• Please select",
            "  and select",
            "  or roll back",
            "■ Failed back",
            # Rows that read as a hint: the composer under them decides.
            "  home back",
            "  a select",
            "  - back",
            "  enter select · esc back",
        ],
    )
    @pytest.mark.parametrize("composer", ["›", COMPOSER])
    def test_prose_under_a_numbered_user_message_is_not_a_picker(self, row, composer):
        """A numbered user message has a column-0 cursor over a second option row.
        A row under it that ends in "select" or "back" is not a live hint while the
        composer is drawn below it: a live picker replaces the composer."""
        frame = ["› 1. Revert the migration", "  2. Re-run the suite", row, composer, STATUS_BAR]
        assert footer_provider().get_status_from_screen(frame) != TerminalStatus.WAITING_USER_ANSWER

    def test_picker_hint_does_not_widen_the_startup_gate(self):
        """The picker hint is matched only by the menu detector, not by the
        startup gate that APPROVAL_PROMPT_FOOTER feeds."""
        assert not re.search(APPROVAL_PROMPT_FOOTER, "  enter select · esc back")

    def test_daybreak_disabled_picker_is_waiting_user_answer(self):
        """Notice::Disabled renders the refusal cell and opens an interactive enable picker;
        CAO must report WAITING_USER_ANSWER so queued inbox text is never typed into it."""
        disabled_refusal = list(DISABLED_REFUSAL)
        picker = [
            "  Turn on Daybreak for your next request?",
            "",
            "",
            "› 1. Enable Daybreak",
            "  2. Not now",
            "",
            "  enter select · esc back",
        ]

        # Picker without status bar
        no_bar = [*TASK, *disabled_refusal, "", *picker]
        assert (
            footer_provider().get_status_from_screen(no_bar) == TerminalStatus.WAITING_USER_ANSWER
        )

        # Picker with status bar drawn underneath
        with_bar = [*TASK, *disabled_refusal, "", *picker, STATUS_BAR]
        assert (
            footer_provider().get_status_from_screen(with_bar) == TerminalStatus.WAITING_USER_ANSWER
        )

        # Tool output + refusal + picker
        after_tool = [
            *TASK,
            "• Ran git diff --stat",
            "  └ 3 files changed",
            "",
            *disabled_refusal,
            "",
            *picker,
        ]
        assert (
            footer_provider().get_status_from_screen(after_tool)
            == TerminalStatus.WAITING_USER_ANSWER
        )

        # After a dispatch whose refusal was written, the open picker still waits.
        provider = attributed_provider(
            screen("› prev", "• ok", "  Worked for 1s • 4:18 PM"), TASK_MESSAGE
        )
        refused(provider, TASK_MESSAGE)
        assert provider.get_status_from_screen(with_bar) == TerminalStatus.WAITING_USER_ANSWER

        # Codex erases the composer and the status bar, writes the refusal, and
        # only then draws the picker. The frames in between have no composer.
        assert provider.get_status_from_screen([*TASK, *disabled_refusal]) != (
            TerminalStatus.COMPLETED
        )
        for rows in range(1, len(picker)):
            frame = [*TASK, *disabled_refusal, "", *picker[:rows]]
            assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED, rows
            assert provider.get_status_from_screen([*frame, STATUS_BAR]) != (
                TerminalStatus.COMPLETED
            ), rows

        # Once dismissed back to idle composer, Disabled refusal still completes cleanly
        dismissed = screen(*TASK, *disabled_refusal)
        assert provider.get_status_from_screen(dismissed) == TerminalStatus.COMPLETED

    def test_clipped_status_bar_daybreak_extraction_and_trailing_notice_cutoff(self):
        """With the status bar clipped, extraction drops a trailing placeholder row
        only once a refusal was written for the dispatch, and the refusal cell ends
        at its last row."""
        daybreak = [
            "ⓘ This content can’t be shown",
            "  We take extra care with some cybersecurity requests.",
            "  Apply for Daybreak: https://chatgpt.com/admin/status-and-access",
        ]
        task_message = "\n".join(row[2:] for row in TASK)
        previous = screen("› prev", "• ok", "  Worked for 1s • 4:18 PM")
        provider = attributed_provider(previous, task_message)

        # An empty composer row is never a submitted prompt.
        bare_empty = "\n".join([*TASK, *daybreak, "› "])
        assert footer_provider().extract_last_message_from_script(bare_empty) == "\n".join(daybreak)

        # Before a refusal is written for this dispatch, a row that reads like a
        # placeholder may be a submitted prompt, so it stays.
        bare_clipped = "\n".join([*TASK, *daybreak, COMPOSER])
        with pytest.raises(ValueError):
            provider.extract_last_message_from_script(bare_clipped)

        # A user message cannot be drawn below the refusal written for this
        # dispatch, so the row under it is the composer.
        refused(provider, task_message)
        assert provider.extract_last_message_from_script(bare_clipped) == "\n".join(daybreak)
        tool_clipped = "\n".join(
            [*TASK, "• Ran git diff --stat", "  └ 10 files changed", "", *daybreak, COMPOSER]
        )
        assert provider.extract_last_message_from_script(tool_clipped) == "\n".join(daybreak)
        scrolled_clipped = "\n".join([*daybreak, COMPOSER])
        assert provider.extract_last_message_from_script(scrolled_clipped) == "\n".join(daybreak)

        # Also when the dispatched message reads like that placeholder.
        suggestion = attributed_provider(previous, "Explain this codebase")
        refused(suggestion, "Explain this codebase")
        typed = "\n".join(["› Explain this codebase", *daybreak, "› Explain this codebase"])
        assert suggestion.extract_last_message_from_script(typed) == "\n".join(daybreak)

        # Trailing column-0 notices (e.g. usage warnings) after the refusal are not swallowed
        with_trailing_notices = "\n".join(
            screen(
                *TASK,
                *daybreak,
                "",
                "⚠ Approaching weekly usage limit (85% used).",
                "ⓘ Context compacted.",
            )
        )
        extracted = provider.extract_last_message_from_script(with_trailing_notices)
        assert extracted == "\n".join(daybreak)
        assert "Approaching weekly usage limit" not in extracted
        assert "Context compacted" not in extracted

        # Nor is an indented bottom-pane row: the cell has no blank row inside it.
        background = "  1 background terminal running · /ps to view · /stop to close"
        with_background = "\n".join(screen(*TASK, *daybreak, "", background))
        assert provider.extract_last_message_from_script(with_background) == "\n".join(daybreak)

        # A submitted prompt after an earlier refusal is not the composer.
        pending_next_turn = "\n".join([*TASK, *daybreak, "› Follow-up question"])
        with pytest.raises(ValueError):
            provider.extract_last_message_from_script(pending_next_turn)

        # Nor is a prompt typed in the pane that reads like a placeholder, with no
        # refusal written.
        manual = "\n".join([*TASK, *daybreak, "› Explain this codebase"])
        with pytest.raises(ValueError):
            footer_provider().extract_last_message_from_script(manual)

    def test_raw_stream_keeps_the_older_rules(self):
        """With CAO_PYTE_STATUS=false the raw stream is parsed. It keeps every
        redraw, so a stale status bar or footer can follow the live rows."""
        frame = "\n".join(screen(*TASK, "• Mean 3, median 3."))
        assert footer_provider().get_status(frame) == TerminalStatus.COMPLETED

    def test_release_without_footer_keeps_the_older_rules(self):
        """origin/main reads IDLE here; a footer-like line in the user
        message must not change that on a release without the footer."""
        provider = CodexProvider("test1234", "test-session", "window-0")
        frame = screen("› Plan the day:", "  09:00 · Standup")
        assert provider.get_status_from_screen(frame) == TerminalStatus.IDLE


class TestEmptyDispatchedTurn:
    MESSAGE = (
        "ACK: agente disponible\n\n"
        "[Message from terminal worker. Use send_message MCP tool for any follow-up work.]"
    )

    def _dispatched_provider(
        self,
        message=None,
        baseline="› Earlier task.\n" + COMPOSER + "\n" + STATUS_BAR,
    ):
        provider = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.return_value = baseline
            provider.notify_status_buffer_reset(1)
            provider.mark_input_received()
            provider.record_dispatched_message(message or self.MESSAGE)
        return provider

    @pytest.mark.parametrize("with_status_bar", [False, True])
    def test_current_full_echo_and_short_footer_complete_and_extract_empty(self, with_status_bar):
        provider = self._dispatched_provider()
        fixture = Path(__file__).parent / "fixtures/codex_empty_turn_completed.txt"
        capture = fixture.read_text()
        if not with_status_bar:
            capture = capture.replace("\n" + STATUS_BAR, "")
        frame = capture.splitlines()
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script(capture) == ""

    def test_footer_in_user_text_without_actual_footer_does_not_complete(self):
        provider = self._dispatched_provider("Worked for 5s • 4:19 PM")
        frame = screen("› Worked for 5s • 4:19 PM")
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_identical_baseline_frame_is_not_current_turn_evidence(self):
        frame = (
            Path(__file__)
            .parent.joinpath("fixtures/codex_empty_turn_completed.txt")
            .read_text()
            .splitlines()
        )
        provider = self._dispatched_provider("\n".join(frame))
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    @pytest.mark.parametrize("with_status_bar", [False, True])
    def test_previous_turn_footer_cannot_complete_a_new_dispatch(self, with_status_bar):
        previous = "\n".join(
            [
                "› Previous task",
                "• Previous answer",
                "  Worked for 2s • 4:19 PM",
                COMPOSER,
                STATUS_BAR,
            ]
        )
        provider = self._dispatched_provider("new task", baseline=previous)
        frame = [
            "› Previous task",
            "• Previous answer",
            "  Worked for 2s • 4:19 PM",
            COMPOSER,
            *([STATUS_BAR] if with_status_bar else []),
        ]

        detected = provider.get_status_from_screen(frame)
        assert detected != TerminalStatus.COMPLETED
        if not with_status_bar:
            assert detected == TerminalStatus.UNKNOWN

    @pytest.mark.parametrize("with_status_bar", [False, True])
    @pytest.mark.parametrize("include_previous_user", [False, True])
    def test_previous_reply_and_footer_outside_viewport_cannot_complete_dispatch(
        self, include_previous_user, with_status_bar
    ):
        previous_rows = ["• Previous answer", "  Worked for 2s • 4:19 PM"]
        if include_previous_user:
            previous_rows.insert(0, "› Previous task")
        previous = "\n".join([*previous_rows, COMPOSER, STATUS_BAR])
        provider = self._dispatched_provider("new task", baseline=previous)
        frame = [
            "• Previous answer",
            "  Worked for 2s • 4:19 PM",
            COMPOSER,
            *([STATUS_BAR] if with_status_bar else []),
        ]

        detected = provider.get_status_from_screen(frame)
        assert detected != TerminalStatus.COMPLETED
        if not with_status_bar:
            assert detected == TerminalStatus.UNKNOWN

    @pytest.mark.parametrize("with_status_bar", [False, True])
    def test_new_reply_after_previous_footer_completes_without_echo(self, with_status_bar):
        previous = "\n".join(
            [
                "› Previous task",
                "• Previous answer",
                "  Worked for 2s • 4:19 PM",
                COMPOSER,
                STATUS_BAR,
            ]
        )
        provider = self._dispatched_provider("new task", baseline=previous)
        frame = [
            "• Current answer after the previous turn",
            "  Worked for 5s • 4:20 PM",
            COMPOSER,
            *([STATUS_BAR] if with_status_bar else []),
        ]
        capture = "\n".join(frame)

        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert not provider._empty_current_dispatch(capture)

    def test_previous_footer_without_visible_user_echo_cannot_complete_dispatch(self):
        provider = self._dispatched_provider("new task whose echo is not visible")
        frame = screen("  Worked for 2s • 4:19 PM")

        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_stale_footer_without_echo_cannot_complete_without_status_bar(self):
        provider = self._dispatched_provider("new task whose echo is not visible")
        frame = ["  Worked for 2s • 4:19 PM", COMPOSER]

        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        "rows",
        [
            ["› abc extra", "  Worked for 1s • 4:19 PM"],
            ["› abc", "  continuation extra", "  Worked for 1s • 4:19 PM"],
        ],
    )
    def test_text_after_dispatch_echo_on_final_physical_row_is_not_discarded(self, rows):
        provider = self._dispatched_provider("abc")
        frame = screen(*rows)

        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_echo_matcher_rejects_same_row_suffix_and_accepts_exact_wrapping(self):
        assert _dispatched_echoes(["› abc extra"], "abc") == []
        assert _dispatched_echoes(["› abc", "  def"], "abcdef") == [(0, 2)]

    def test_captured_word_wrapped_initial_dispatch_completes(self):
        """Sanitized 226-column capture from the e8948af1 inbox stall."""
        fixture = Path(__file__).parent / "fixtures/codex_word_wrapped_completed.json"
        captured = json.loads(fixture.read_text())
        provider = self._dispatched_provider(captured["message"])

        assert provider.get_status_from_screen(captured["screen"]) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("with_status_bar", [False, True])
    @pytest.mark.parametrize("reply", [[], ["• Acknowledged."]])
    def test_word_wrapped_multiline_dispatch_completes(self, with_status_bar, reply):
        message = (
            "ACK: agent available\n\n"
            "[Message from terminal worker01. Use send_message MCP tool for any follow-up work.]"
        )
        provider = self._dispatched_provider(message)
        frame = [
            "› ACK: agent",
            "  available",
            "",
            "  [Message from terminal worker01. Use send_message MCP",
            "  tool for any follow-up work.]",
            "",
            *reply,
            "  Worked for <1s • 7:46 AM",
            COMPOSER,
        ]
        if with_status_bar:
            frame.append(STATUS_BAR)

        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        if not reply:
            assert provider.extract_last_message_from_script("\n".join(frame)) == ""

    def test_word_wrapped_echo_with_footer_in_user_text_does_not_complete(self):
        provider = self._dispatched_provider("Meeting notes\nWorked for 5s • 4:19 PM")
        frame = screen("› Meeting", "  notes", "  Worked for 5s • 4:19 PM")

        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_word_wrapped_echo_already_in_baseline_does_not_complete_new_dispatch(self):
        frame = screen("› abc", "  def", "  Worked for 5s • 4:19 PM")
        provider = self._dispatched_provider("abc def", baseline="\n".join(frame))

        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_empty_current_turn_completes_without_status_bar(self):
        provider = self._dispatched_provider()
        frame = [
            "› ACK: agente disponible",
            "",
            "  [Message from terminal worker. Use send_message MCP tool for any follow-up work.]",
            "",
            "  Worked for <1s • 7:46 AM",
            COMPOSER,
        ]

        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == ""

    def test_identical_message_needs_a_new_echo_after_the_previous_footer(self):
        fixture = Path(__file__).parent / "fixtures/codex_empty_turn_completed.txt"
        baseline = fixture.read_text()
        provider = self._dispatched_provider(baseline=baseline)
        frame = screen(
            "› ACK: agente disponible",
            "",
            "  [Message from terminal worker. Use send_message MCP tool for any follow-up work.]",
            "",
            "  Worked for <1s • 7:46 AM",
            "› ACK: agente disponible",
            "",
            "  [Message from terminal worker. Use send_message MCP tool for any follow-up work.]",
            "",
            "  Worked for <1s • 7:47 AM",
        )

        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_full_38_row_pane_with_chrome_maps_the_repeated_empty_turn(self):
        notice = "ACK: agent available"
        baseline = [f"history {i}" for i in range(32)] + [
            "› " + notice,
            "",
            "  Worked for <1s • 7:46 AM",
            COMPOSER,
            "",
            STATUS_BAR,
        ]
        current = [f"history {i}" for i in range(3, 32)] + [
            "› " + notice,
            "",
            "  Worked for <1s • 7:46 AM",
            "› " + notice,
            "",
            "  Worked for <1s • 7:47 AM",
            COMPOSER,
            "",
            STATUS_BAR,
        ]
        assert len(baseline) == len(current) == 38
        provider = self._dispatched_provider(notice, baseline="\n".join(baseline))

        capture = "\n".join(current)
        assert provider.get_status_from_screen(current) == TerminalStatus.COMPLETED
        assert provider._empty_current_dispatch(capture)
        assert provider.extract_last_message_from_script(capture) == ""

    def test_prepended_old_echo_is_not_a_fresh_repeat(self):
        notice = "ACK: agent available"
        baseline = [
            "› " + notice,
            "",
            "  Worked for <1s • 7:46 AM",
            COMPOSER,
            "",
            STATUS_BAR,
        ]
        provider = self._dispatched_provider(notice, baseline="\n".join(baseline))
        current = [f"newly visible history {i}" for i in range(10)] + [
            "› " + notice,
            "",
            "  Worked for <1s • 7:46 AM",
        ]

        assert provider._current_dispatch_echo_end("\n".join(current)) is None
        assert not provider._empty_current_dispatch("\n".join(current))
        assert provider.get_status_from_screen(screen(*current)) != TerminalStatus.COMPLETED

    def test_ambiguous_exact_alignment_is_rejected(self):
        provider = self._dispatched_provider("message")
        baseline = ("before", "  Worked for <1s • 7:46 AM", "after")
        current = [*baseline, *baseline]

        assert provider._map_baseline_row(baseline, current, 1) is None

    @pytest.mark.parametrize(
        ("message", "rendered_echo"),
        [
            ("Run:\\tmake test", "› Run:    make test"),
            ("Done.  \\nNext step", "› Done.\n  Next step"),
        ],
    )
    def test_tab_and_trailing_spaces_in_sent_message_do_not_prove_empty(
        self, message, rendered_echo
    ):
        provider = self._dispatched_provider(message)
        capture = rendered_echo + "\n  Worked for <1s • 7:46 AM"

        assert not provider._empty_current_dispatch(capture)

    def test_repeated_message_in_full_pane_uses_aligned_scroll_boundary(self):
        msg = "repeat"
        prior = [f"context {i}" for i in range(31)] + ["› repeat", "  Worked for 2s • 4:18 PM"]
        baseline = "\n".join(prior)
        provider = self._dispatched_provider(msg, baseline=baseline)
        # The pane stays at 38 rows: two old rows leave at the top, while a new
        # identical echo and footer arrive at the bottom.
        current = [f"context {i}" for i in range(2, 31)] + [
            "› repeat",
            "  Worked for 2s • 4:18 PM",
            "› repeat",
            "  Worked for <1s • 4:19 PM",
        ]
        capture = "\n".join(current)
        assert provider._current_dispatch_echo_end(capture) == 30
        assert provider.get_status_from_screen(current) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script(capture) == ""

    def test_echo_matcher_keeps_tabs_and_trailing_spaces_significant(self):
        assert _dispatched_echoes(["› abc\tdef"], "abc def") == []
        assert _dispatched_echoes(["› abc def  "], "abc def") == []


_P = "› Review the security patch."
_F = "  Worked for 1s • 4:12 PM"
_BLOCK = (_P, REFUSAL_HEADING, APPLY_ROW)
_HISTORY = ("› earlier task", "• earlier answer", _F, "")
# Frames whose turn ends on a refusal cell: retries in panes of several
# heights, old screens resized or redrawn, and new turns after other ones. The
# screen can't tell which of them show a new refusal; the output can.
REFUSAL_FRAMES = {
    "one block": [*_BLOCK],
    "two identical blocks": [*_BLOCK * 2],
    "three identical blocks": [*_BLOCK * 3],
    "full pane, 8 rows": [*_HISTORY, *_BLOCK * 3][-8:],
    "full pane, 7 rows": [*_HISTORY, *_BLOCK * 3][-7:],
    "only the refusal": [REFUSAL_HEADING, APPLY_ROW],
    "refusal body rewrapped": [
        _P,
        REFUSAL_HEADING,
        "  Daybreak is currently off. If you’re doing authorized",
        "  security work, turn it on and try your request again.",
        "  Learn more:",
        "  https://help.openai.com/en/articles/20001326",
    ],
    "multiline echo, top scrolled off": [
        "  Report findings.",
        REFUSAL_HEADING,
        APPLY_ROW,
        "› Review the patch.",
        "  Check auth.",
        "  Report findings.",
        REFUSAL_HEADING,
        APPLY_ROW,
    ],
    "echo of a tab": ["› Review    the patch.", REFUSAL_HEADING, APPLY_ROW],
    "a change in spaces alone": ["• Ran echo 'ab'", "  └ ab", "", REFUSAL_HEADING, APPLY_ROW],
    "command output cut at another width": [
        "› Run the auth tests.",
        "• Ran pytest test/auth.py",
        "  └ test_login_session_guard",
        "    PASSED",
        "    +3 lines (ctrl+o to expand)",
        "",
        REFUSAL_HEADING,
        APPLY_ROW,
    ],
    "session path cut at another width": [
        "  OpenAI Codex (v0.160.0)",
        "     ~/projects/…/my-service",
        "",
        *_BLOCK,
    ],
    "table rewrapped": [
        "• Summary",
        "  │ Alpha │ Beta │",
        "  │ foo   │ baz  │",
        "  │ bar   │ qux  │",
        _F,
        "",
        *_BLOCK,
    ],
    "blockquote rewrapped": [
        "• Note",
        "  > Never reuse a nonce across distinct",
        "  > AES-GCM ciphertexts.",
        _F,
        "",
        *_BLOCK,
    ],
    "tool call cut at another width": ["• Called github.search_repositories(que…", "", *_BLOCK],
    "retry after an intervening turn": [*_BLOCK, "", "› Q", "• ok", _F, "", *_BLOCK],
    "new message after an intervening turn": [
        REFUSAL_HEADING,
        APPLY_ROW,
        "",
        "› Q",
        "• ok",
        _F,
        "",
        "› Audit billing.",
        REFUSAL_HEADING,
        APPLY_ROW,
    ],
    "tool call, then a refusal": [
        "› Audit billing.",
        "• Ran pytest",
        "  └ 4 passed",
        "",
        REFUSAL_HEADING,
        APPLY_ROW,
    ],
    "background terminal row under it": [
        *_BLOCK,
        "",
        "  1 background terminal running · /ps to view · /stop to close",
    ],
}


def _turn_message(rows: list[str]) -> Optional[str]:
    """The message of the last user cell in ``rows``, if one is shown."""
    starts = [index for index, row in enumerate(rows) if re.match(r"›[^\S\n]*\S", row)]
    if not starts:
        return None
    lines = [rows[starts[-1]][2:]]
    for row in rows[starts[-1] + 1 :]:
        if row.strip() and not row[:1].isspace():
            break
        lines.append(row.strip())
    return "\n".join(lines).strip()


def _last_refusal_cell(rows: list[str]) -> str:
    start = max(index for index, row in enumerate(rows) if row == REFUSAL_HEADING)
    end = next((i for i in range(start + 1, len(rows)) if not rows[i].strip()), len(rows))
    return "\n".join(rows[start:end])


class TestRefusalWrittenAfterDispatch:
    """After a dispatch, a refusal on the screen ends the turn only if Codex
    wrote the dispatched message's cell and then a refusal cell to the pane,
    with nothing in between that may draw earlier history again. Refusal
    cells repeat word for word, so the frame alone decides nothing."""

    @pytest.mark.parametrize("rows", REFUSAL_FRAMES.values(), ids=REFUSAL_FRAMES.keys())
    def test_the_output_not_the_frame_dates_the_refusal(self, rows):
        frame = screen(*rows)
        message = _turn_message(rows) or "Brand new task."
        # Nothing written since the dispatch: the refusal on screen is old,
        # whatever the pane's size, scroll position or width.
        provider = attributed_provider(frame, message)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        # The previous turn's refusal still on its way to CAO.
        write(provider, REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        # The old transcript written again after a clear (a resize reflow).
        provider = attributed_provider(frame, message)
        write(provider, HISTORY_CLEAR, history_rows(*rows[:-2]), user_cell(message))
        write(provider, REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        # The message's cell, then a refusal cell: the turn ended on it.
        provider = refused(attributed_provider(frame, message), message)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == (
            _last_refusal_cell(rows)
        )

    def test_without_a_status_bar(self):
        frame = [*_BLOCK, *_BLOCK, COMPOSER]
        provider = attributed_provider(frame, "Review the security patch.")
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        refused(provider, "Review the security patch.")
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_without_a_dispatch_a_refusal_does_not_end_the_turn(self):
        """A pane CAO watches but did not drive reads as on main."""
        frame = screen(*_HISTORY, *_BLOCK)
        provider = refused(footer_provider(), "Review the security patch.")
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_each_delivery_starts_over(self):
        message = "Review the security patch."
        frame = screen(*_HISTORY, *_BLOCK)
        provider = refused(attributed_provider(frame, message), message)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        dispatch(provider, message, frame)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        refused(provider, message)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        # A redelivery of the same logical message starts over too.
        provider.mark_redelivery_received()
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.return_value = "\n".join(frame)
            provider.record_dispatched_message(message)
        refused(provider, message)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_only_the_dispatched_messages_cell_opens_the_turn(self):
        frame = screen(*_BLOCK)
        provider = attributed_provider(frame, "Review the security patch.")
        # The previous turn's cell and refusal, written again with no clear
        # seen (a replay the dispatch began in the middle of).
        write(provider, user_cell("Audit billing."), REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        # The message drawn in the composer is not its cell.
        write(provider, "\x1b[23;1H\x1b[1m›\x1b[22m Review the security patch.\x1b[24;3H")
        write(provider, REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        refused(provider, "Review the security patch.")
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        ("message", "cell"),
        [
            # Wrapped at the pane width: the first row is a prefix.
            ("Review the security patch now.", "Review the security\n  patch now."),
            # A tab drawn as spaces, and a multiline message.
            ("Review\tthe patch.\nThen report.", "Review    the patch.\nThen report."),
            # Leading blank lines are not drawn.
            ("\n\nReview the patch.", "Review the patch."),
        ],
    )
    def test_the_messages_cell_as_codex_draws_it(self, message, cell):
        first, *rest = cell.split("\n")
        frame = screen(f"› {first}", *(f"  {line}" for line in rest), REFUSAL_HEADING, APPLY_ROW)
        provider = attributed_provider(frame, message)
        write(provider, user_cell(cell), REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_a_failed_baseline_does_not_matter(self):
        """The pre-dispatch capture serves the footer path; a refusal needs none."""
        provider = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.side_effect = RuntimeError("pane gone")
            provider.notify_status_buffer_reset(1)
            provider.mark_input_received()
            provider.record_dispatched_message("Review the security patch.")
        frame = screen(*_BLOCK)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        refused(provider, "Review the security patch.")
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_a_clear_first_keeps_the_last_status_and_a_clear_after_does_not(self):
        message = "Review the security patch."
        frame = screen(*_BLOCK)
        provider = attributed_provider(frame, message)
        write(provider, user_cell(message), HISTORY_CLEAR, REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        provider = refused(attributed_provider(frame, message), message)
        write(provider, HISTORY_CLEAR)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_the_heading_is_one_row(self):
        """Codex draws the glyph and the title on one row (notices.rs)."""
        frame = screen(_P, "ⓘ", "  This content can’t be shown", APPLY_ROW)
        provider = refused(attributed_provider(frame, _P[2:]), _P[2:])
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        ("earlier", "message"),
        [
            # A shorter message, a message with the same first line, and one
            # that differs only in spaces. Their cells are still on their way
            # to CAO when the new message is dispatched.
            ("Review", "Review the security patch."),
            ("# Task\nAudit module A", "# Task\nAudit module B"),
            ("Ticket 12\nFix the login.", "Ticket 12\nFix the logout."),
            ("A B", "AB C"),
        ],
    )
    def test_only_the_whole_message_opens_the_turn(self, earlier, message):
        frame = screen(*_HISTORY, *_BLOCK)
        provider = attributed_provider(frame, message)
        write(provider, user_cell(earlier), REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        "message",
        [
            "Review the patch.\n\nThen report what you found.",
            "# Task\n\nAudit module B.\n\n- auth\n- billing",
        ],
    )
    def test_blank_lines_inside_the_message(self, message):
        """Codex draws a blank line of a message with the cell's indent."""
        first, *rest = message.split("\n")
        frame = screen(f"› {first}", *(f"  {line}" for line in rest), "", *_BLOCK[1:])
        provider = refused(attributed_provider(frame, message), message)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        # ... and so does a cell whose blank lines carry no text at all.
        cell = history_rows("", f"› {first}", *(f"  {line}" if line else "" for line in rest), "")
        provider = write(attributed_provider(frame, message), cell, REFUSAL_WRITE)
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_nothing_written_after_a_changed_capture(self):
        """The pre-dispatch capture and the frame differ (a tool row cut at
        another width), and nothing was written since the dispatch: the
        refusal on the frame is old."""
        baseline = screen(
            "› earlier task",
            "• Called github.search_repositories(query: 'cao daybreak refusal')",
            "",
            *_BLOCK,
        )
        frame = screen("• Called github.search_repositories(que…", "", *_BLOCK)
        provider = attributed_provider(baseline, "Review the security patch.")
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED

    def test_a_refusal_needs_the_composer_under_it(self):
        """Codex erases the composer and status bar before it writes a refusal
        and draws the bottom pane after it."""
        message = "Review the security patch."
        provider = refused(attributed_provider(screen(*_HISTORY), message), message)
        assert provider.get_status_from_screen([*_HISTORY, *_BLOCK]) != TerminalStatus.COMPLETED
        assert provider.get_status_from_screen([*_HISTORY, *_BLOCK, COMPOSER]) == (
            TerminalStatus.COMPLETED
        )

    @pytest.mark.parametrize(
        ("body", "composer"),
        [
            # Drafts: numbered, or starting like a picker row but not one.
            ((), ("› 1. Next step",)),
            ((), ("› Turn on Daybreak",)),
            ((), ("› 2",)),
            # Refusal body rows that number or mention Daybreak.
            (("  1. Check the scope.", "  Turn on Daybreak to continue."), ("›",)),
        ],
    )
    def test_only_the_daybreak_pickers_rows_hold_a_refusal_back(self, body, composer):
        message = "Review the security patch."
        provider = refused(attributed_provider(screen(*_HISTORY), message), message)
        frame = [*_HISTORY, *_BLOCK, *body, "", *composer]
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen([*frame, STATUS_BAR]) == TerminalStatus.COMPLETED
        # A draft of several rows is told apart from the rows above it only
        # by the status bar under it.
        draft = [*_HISTORY, *_BLOCK, "", "› Plan:", "  1. Next step", STATUS_BAR]
        assert provider.get_status_from_screen(draft) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        "rows",
        [
            ("  Turn on Daybreak for your next",),
            ("  Turn on Daybreak for your next", "  request?", "", "", "› 1. Enable Day"),
            ("› 1. Enable Daybreak",),
            ("› 1. Enable Daybreak", "  2. Not now"),
            # Cut short, with no title above (a title always keeps a row in
            # Codex, so this is a margin).
            ("› 1. Enable Day",),
            ("› 1.",),
        ],
    )
    def test_a_picker_wrapped_or_cut_holds_a_refusal_back(self, rows):
        """A narrow pane wraps the title between words; a frame can end mid-row."""
        message = "Review the security patch."
        provider = refused(attributed_provider(screen(*_HISTORY), message), message)
        frame = [*_HISTORY, *_BLOCK, "", *rows]
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        assert provider.get_status_from_screen([*frame, STATUS_BAR]) != TerminalStatus.COMPLETED

    def test_status_reads_do_not_change_what_was_written(self):
        frame = screen(*_BLOCK)
        provider = attributed_provider(frame, "Review the security patch.")
        provider.probe_processing_from_screen(frame)
        provider.get_status_from_screen(frame)
        provider.extract_last_message_from_script("\n".join(frame))
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED


_MESSAGE = "Review the security patch."


class TestRefusalWriteScanner:
    """The pane output after a dispatch, as StatusMonitor hands it over."""

    _MESSAGE = _MESSAGE

    @classmethod
    def _scan(cls, *chunks: str, cell: bool = True) -> tuple[bool, bool]:
        scanner = _RefusalWriteScanner()
        scanner.arm(cls._MESSAGE)
        for chunk in (user_cell(cls._MESSAGE),) * cell + chunks:
            scanner.feed(chunk)
        return scanner.refusal_written, scanner.history_redrawn

    @pytest.mark.parametrize(
        "output",
        [
            REFUSAL_WRITE,
            # After other rows of the same insertion.
            history_rows("• Ran pytest", "  └ 4 passed", "", REFUSAL_HEADING_SPANS, ""),
            # A wide row: its continuation rows are cleared under a saved cursor.
            history_rows("")
            + "\r\n\x1b7\x1b[1B\x1b[1G\x1b[K\x1b8\x1b[39;49m\x1b[K"
            + REFUSAL_HEADING_SPANS
            + "\r\n",
            # The biology notice spells the title with an ASCII apostrophe.
            history_rows("", "ⓘ \x1b[1mThis content can't be shown\x1b[22m", ""),
            # Sequences that do not move the cursor: a character set, a bell,
            # a hyperlink ended by ST, a cursor shape.
            history_rows("", "\x1b(B\x07\x1b]8;;https://x.test\x1b\\" + REFUSAL_HEADING_SPANS, ""),
            history_rows("", "\x1b[2 q" + REFUSAL_HEADING_SPANS, ""),
            # Column 0 written with a zero or a leading zero.
            history_rows("") + "\x1b[3;0H\x1b[K" + REFUSAL_HEADING_SPANS + "\r\n",
            history_rows("") + "\x1b[3;01H\x1b[K" + REFUSAL_HEADING_SPANS + "\r\n",
            history_rows("") + "\x1b[0G\x1b[K" + REFUSAL_HEADING_SPANS + "\r\n",
        ],
    )
    def test_a_refusal_row_after_the_messages_cell(self, output):
        assert self._scan(output) == (True, False)

    # A hyperlink ended by ST in the heading row, and one ended by BEL.
    _LINKED_REFUSAL = history_rows(
        "",
        "\x1b]8;;https://x.test\x1b\\" + REFUSAL_HEADING_SPANS + "\x1b]8;;\x1b\\",
        "  \x1b]8;;https://x.test\x07Apply\x1b]8;;\x07",
        "",
    )

    @pytest.mark.parametrize("refusal", [REFUSAL_WRITE, _LINKED_REFUSAL])
    def test_every_split_of_the_output(self, refusal):
        output = user_cell(self._MESSAGE) + refusal
        for cut in range(1, len(output)):
            assert self._scan(output[:cut], output[cut:], cell=False) == (True, False), cut

    def test_one_character_at_a_time(self):
        output = user_cell(self._MESSAGE) + self._LINKED_REFUSAL
        assert self._scan(*output, cell=False) == (True, False)
        passthrough = "\x1bPtmux;" + REFUSAL_WRITE.replace("\x1b", "\x1b\x1b") + "\x1b\\"
        assert self._scan(*passthrough) == (False, False)
        assert self._scan(*(passthrough + REFUSAL_WRITE)) == (True, False)

    @pytest.mark.parametrize(
        "output",
        [
            # Quoted in a reply, a tool result or a user message: not at column 0.
            history_rows("  " + REFUSAL_HEADING_SPANS, ""),
            history_rows("  └ " + REFUSAL_HEADING_SPANS, ""),
            history_rows("› " + REFUSAL_HEADING_SPANS, ""),
            # Drawn by the viewport (the composer, the active cell): no row
            # erase from column 0. Shapes from a live codex-cli 0.169 stream.
            "\x1b[24;1H\x1b[1m›\x1b[22m " + REFUSAL_HEADING_SPANS + "\x1b[24;3H",
            "\x1b[5;3H" + REFUSAL_HEADING_SPANS + "\x1b[6;1H",
            "\x1b[26;15H\x1b[0m\x1b[49m\x1b[K\x1b[26;1H" + REFUSAL_HEADING_SPANS + "\x1b[27;1H",
            # A capture-pane snapshot replayed after a pipe re-arm has no erase.
            "\r\n\x1b[38;2;99;168;248mⓘ \x1b[1mThis content can’t be shown\x1b[0m\r\n",
            # A line feed alone keeps the column.
            "\x1b[K abc\n" + REFUSAL_HEADING_SPANS + "\r\n",
            # A cursor restored to where it was saved, with none saved.
            "\x1b8\x1b[K" + REFUSAL_HEADING_SPANS + "\r\n",
            # Text before the heading on the same row.
            history_rows("", "x" + REFUSAL_HEADING_SPANS, ""),
            # Not the first row of a cell: a long row wrapped onto the next
            # row, a row cleared by the viewport, a wide row's cleared rows.
            history_rows("", "• " + "x" * 70, REFUSAL_HEADING_SPANS, ""),
            history_rows("", "• x") + "\x1b[5;1H\x1b[K" + history_rows(REFUSAL_HEADING_SPANS, ""),
            history_rows("", "• x")
            + "\r\n\x1b7\x1b[1B\x1b[1G\x1b[K\x1b8\x1b[39;49m\x1b[K"
            + REFUSAL_HEADING_SPANS
            + "\r\n",
            # InsertHistoryMode::FullScreen (Windows Terminal) moves to its
            # first row instead of feeding a line: not read.
            "\x1b[J\x1b[3;1H\x1b[39;49m\x1b[K" + history_rows(REFUSAL_HEADING_SPANS, ""),
            # Inside a string (DCS, APC, PM, SOS) passed through by tmux,
            # every ESC in it doubled.
            *(
                f"\x1b{kind}tmux;" + REFUSAL_WRITE.replace("\x1b", "\x1b\x1b") + "\x1b\\"
                for kind in "P_^X"
            ),
        ],
    )
    def test_a_heading_that_is_not_a_new_refusal_row(self, output):
        assert self._scan(output) == (False, False)

    def test_a_refusal_before_the_messages_cell_does_not_count(self):
        assert self._scan(REFUSAL_WRITE, cell=False) == (False, False)
        assert self._scan(REFUSAL_WRITE, user_cell(self._MESSAGE), cell=False) == (False, False)
        assert self._scan(user_cell("Audit billing."), REFUSAL_WRITE, cell=False) == (
            False,
            False,
        )

    def test_a_longer_message_with_a_blank_line_is_not_the_message(self):
        """Codex can draw a blank line of a message with no text when it
        rewraps the cell: the cell goes on after it."""
        scanner = _RefusalWriteScanner()
        scanner.arm("Review")
        scanner.feed(history_rows("", "› Review", "", "  Then summarize", "") + REFUSAL_WRITE)
        assert scanner.refusal_written is False

    def test_an_unarmed_scanner_sees_nothing(self):
        scanner = _RefusalWriteScanner()
        scanner.feed(user_cell(self._MESSAGE) + REFUSAL_WRITE)
        assert (scanner.refusal_written, scanner.history_redrawn) == (False, False)

    @pytest.mark.parametrize(
        "redraw",
        [
            "\x1b[2J",
            "\x1b[3J",
            "\x1b[02J",
            "\x1b[03J",
            "\x1bc",
            "\x1b[?1049h",
            "\x1b[?1047h",
            "\x1b[?47h",
            "\x1b[?2004;1049h",
            "\x1b[?1049;2004h",
        ],
    )
    def test_a_redraw_first_hides_a_later_refusal(self, redraw):
        assert self._scan(redraw, REFUSAL_WRITE) == (False, True)
        assert self._scan(redraw + REFUSAL_WRITE) == (False, True)
        assert self._scan(redraw, user_cell(self._MESSAGE), REFUSAL_WRITE, cell=False) == (
            False,
            True,
        )
        assert self._scan(REFUSAL_WRITE, redraw) == (True, False)

    def test_long_output_is_linear(self):
        noise = ("\r\n\x1b[39;49m\x1b[K" + "\x1b[1m\x1b[22m" * 20 + "• x") * 5000
        started = time.perf_counter()
        assert self._scan(noise, "\r" * 50000 + "ⓘ" * 50000, "\x1b[" * 20000) == (False, False)
        # An unterminated string or sequence read in small pieces, and a
        # passthrough string full of doubled ESCs.
        assert self._scan("\x1b]52;c;", *("x" * 1024 for _ in range(2000))) == (False, False)
        assert self._scan("\x1bPtmux;" + "\x1b\x1b[K" * 200000) == (False, False)
        assert self._scan("\x1b[", *("1" * 1024 for _ in range(2000))) == (False, False)
        assert time.perf_counter() - started < 2.0

    def test_a_sequence_cut_by_the_dispatch_stays_whole(self):
        scanner = _RefusalWriteScanner()
        scanner.feed("\x1b[")
        scanner.arm(self._MESSAGE)
        scanner.feed("2J" + user_cell(self._MESSAGE) + REFUSAL_WRITE)
        assert (scanner.refusal_written, scanner.history_redrawn) == (False, True)
        # A row under way when the dispatch began is not counted.
        scanner = _RefusalWriteScanner()
        scanner.feed(user_cell(self._MESSAGE) + "\r\n\x1b[39;49m\x1b[K")
        scanner.arm(self._MESSAGE)
        scanner.feed(REFUSAL_HEADING_SPANS + history_rows("", "x"))
        assert scanner.refusal_written is False

    @pytest.mark.parametrize(
        ("message", "cell"),
        [
            # Codex drops CSI sequences and control characters (sanitize_user_text).
            ("\x1b[31mReview\x1b[0m the\x07 patch.", "Review the patch."),
            ("Review the patch.\u2028Now.", "Review the patch.\u2028Now."),
            # Combining marks and joined emoji are drawn as they were sent.
            ("Check cafe\u0301", "Check cafe\u0301"),
            ("See 👩\u200d💻 today", "See 👩\u200d💻 today"),
        ],
    )
    def test_the_message_as_codex_shows_it(self, message, cell):
        scanner = _RefusalWriteScanner()
        scanner.arm(message)
        scanner.feed(user_cell(cell) + REFUSAL_WRITE)
        assert scanner.refusal_written is True


class TestDispatchedEchoWrapping:
    @pytest.mark.parametrize(
        ("message", "rows"),
        [
            ("abc def", ["› abc", "  def"]),
            ("abc   def", ["› abc", "  def"]),
            ("abc def ghi", ["› abc", "  def", "  ghi"]),
            ("abc def", ["› abc", "   def"]),
            ("abc def", ["› abc de", "  f"]),
            ("acción 😀 漢字", ["› acción", "  😀", "  漢字"]),
            ("abc def\n\nghi jkl", ["› abc", "  def", "", "  ghi", "  jkl"]),
        ],
    )
    def test_spaces_omitted_only_at_soft_wrap_boundaries(self, message, rows):
        assert _dispatched_echoes(rows, message) == [(0, len(rows))]

    @pytest.mark.parametrize(
        ("message", "rows"),
        [
            ("abc def", ["› abcdef"]),
            ("abc  def", ["› abc def"]),
            ("abc def", ["› abc", "  def extra"]),
            ("abc def", ["› abc", "    def"]),
            ("abc\tdef", ["› abc", "  def"]),
            ("abc\u00a0def", ["› abc", "  def"]),
            ("abc\ndef", ["› abc def"]),
            ("abc\n\ndef", ["› abc", "  def"]),
            ("abc\n def", ["› abc", "  def"]),
        ],
    )
    def test_other_whitespace_and_row_suffixes_remain_significant(self, message, rows):
        assert _dispatched_echoes(rows, message) == []


class TestSpinnerQuotedByAToolResult:
    def test_spinner_above_the_footer_is_history(self):
        """A handoff result quoted a worker's spinner line, and the supervisor
        then read PROCESSING after its turn had ended, so its inbox never
        delivered."""
        frame = screen(
            *TASK,
            "• Called cao-mcp-server.handoff({...})",
            '    {"success": true, "output": "• Working (12s • esc to interrupt)"}',
            "• I've assigned the analyses and requested the report template.",
            "  Worked for 1m 36s • 4:10 PM",
        )
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_live_spinner_is_processing(self):
        frame = screen(*TASK, "• Working (12s • esc to interrupt)")
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.PROCESSING

    def test_torn_frame_with_a_live_spinner_is_processing(self):
        """The mid-burst probe sees mostly half-drawn frames; a drawn spinner
        is still evidence of a working turn."""
        frame = [*TASK, "• Working (5s • esc to interrupt)", COMPOSER]
        provider = footer_provider()
        assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING
        assert provider.probe_processing_from_screen(frame) is True


class TestExitCheck:
    @staticmethod
    def _provider(mock_backend, pane_command):
        mock_backend.return_value.get_native_status.return_value = None
        mock_backend.return_value.get_pane_current_command.return_value = pane_command
        provider = footer_provider()
        provider._initialized = True
        provider.shell_baseline = "zsh"
        return provider

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_busy_frames_read_the_pane_at_most_once_per_interval(self, mock_backend):
        """The lookup costs about 0.1 s of tmux calls on StatusMonitor's one
        consumer; reading it for every frame put the status of five Codex
        terminals one to two minutes behind."""
        provider = self._provider(mock_backend, "codex")
        busy = screen(*TASK, "• Working (5s • esc to interrupt)")

        for _ in range(5):
            assert provider.get_status_from_screen(busy) == TerminalStatus.PROCESSING

        assert mock_backend.return_value.get_pane_current_command.call_count == 1

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_a_ready_verdict_always_reads_the_pane(self, mock_backend):
        provider = self._provider(mock_backend, "codex")
        ready = screen(*TASK, "• Mean 3.", "  Worked for 2s • 4:19 PM")

        for _ in range(3):
            assert provider.get_status_from_screen(ready) == TerminalStatus.COMPLETED

        assert mock_backend.return_value.get_pane_current_command.call_count == 3

    @patch("cli_agent_orchestrator.providers.codex.time")
    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_busy_frames_read_the_pane_again_after_the_interval(self, mock_backend, mock_time):
        provider = self._provider(mock_backend, "codex")
        busy = screen(*TASK, "• Working (5s • esc to interrupt)")
        mock_time.monotonic.side_effect = [100.0, 100.5, 100.0 + EXIT_CHECK_INTERVAL_S]

        for _ in range(3):
            provider.get_status_from_screen(busy)

        assert mock_backend.return_value.get_pane_current_command.call_count == 2

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_a_shell_prompt_under_a_stale_codex_footer_is_error(self, mock_backend):
        """Codex killed without cleanup leaves its status bar on the screen,
        and a "❯" prompt can take the composer row."""
        provider = self._provider(mock_backend, "zsh")
        frame = [*TASK, "• Mean 3.", "❯ ", STATUS_BAR]

        assert provider.get_status_from_screen(frame) == TerminalStatus.ERROR

    @patch("cli_agent_orchestrator.providers.codex.get_backend")
    def test_exit_to_the_shell_is_error(self, mock_backend):
        provider = self._provider(mock_backend, "zsh")
        frame = [*TASK, "To continue this session, run: codex resume 01a1", "me · ~/project %"]

        assert provider.get_status_from_screen(frame) == TerminalStatus.ERROR


class TestFooterHelpers:
    @pytest.mark.parametrize(
        ("text", "version"),
        [
            (">_ OpenAI Codex (v0.160.0)", (0, 160, 0)),
            ("OpenAI Codex (v0.98.0)", (0, 98, 0)),
            ("no banner", (0, 0, 0)),
        ],
    )
    def test_banner_version(self, text, version):
        assert _banner_version(text) == version

    def test_footer_is_stripped_from_a_reply(self):
        reply = "OK\n\n  Worked for 2s • 4:19 PM"
        assert footer_provider()._strip_completion_footer(reply) == "OK"

    def test_time_rows_of_a_reply_are_kept(self):
        reply = "• Agenda:\n  09:00 · Standup\n  10:00 · Review\n\n  Worked for 2s • 4:19 PM"
        assert footer_provider()._strip_completion_footer(reply) == (
            "• Agenda:\n  09:00 · Standup\n  10:00 · Review"
        )

    def test_release_without_footer_strips_nothing(self):
        provider = CodexProvider("test1234", "test-session", "window-0")
        reply = "• Agenda:\n  09:00 · Standup"
        assert provider._strip_completion_footer(reply) == reply

    def test_reply_that_is_only_a_time_is_kept(self):
        assert footer_provider()._strip_completion_footer("16:19") == "16:19"

    def test_extraction_drops_the_footer(self):
        output = "\n".join([*TASK, "• OK", "", "  Worked for 2s • 4:19 PM", COMPOSER, STATUS_BAR])
        assert footer_provider().extract_last_message_from_script(output) == "• OK"


class TestFooterReleaseDetection:
    @staticmethod
    async def _initialize(history: str) -> CodexProvider:
        provider = CodexProvider("test1234", "test-session", "window-0")
        backend = MagicMock()
        backend.get_history.return_value = history
        # The shell at the baseline read, codex at every exit check after the launch (#1018).
        pane_commands = iter(["zsh"])
        backend.get_pane_current_command.side_effect = lambda *_a, **_k: next(
            pane_commands, "codex"
        )
        with (
            patch("cli_agent_orchestrator.providers.codex.get_backend", return_value=backend),
            patch("cli_agent_orchestrator.providers.codex.wait_for_shell", return_value=True),
            patch("cli_agent_orchestrator.providers.codex.wait_until_status", return_value=True),
            patch("cli_agent_orchestrator.providers.codex.asyncio.sleep", new_callable=AsyncMock),
            patch.object(provider, "_build_codex_command", return_value="codex"),
            patch.object(provider, "_handle_trust_prompt", new_callable=AsyncMock),
            patch.object(provider, "_current_startup_state", new_callable=AsyncMock),
        ):
            await provider.initialize()
        return provider

    @pytest.mark.asyncio
    async def test_release_with_footer_and_status_bar(self):
        provider = await self._initialize("\n".join(screen(*BANNER)))
        assert provider._ends_turns_with_footer is True
        assert provider._codex_version == V0160

    @pytest.mark.asyncio
    async def test_blank_rows_at_the_end_of_the_capture(self):
        """A capture of the pane ends with its blank rows."""
        provider = await self._initialize("\n".join([*screen(*BANNER), "", "", "   ", ""]))
        assert provider._ends_turns_with_footer is True

    @pytest.mark.asyncio
    async def test_release_before_the_footer(self):
        history = "\n".join(screen(*[row.replace("0.160.0", "0.154.0") for row in BANNER]))
        provider = await self._initialize(history)
        assert provider._ends_turns_with_footer is False

    @pytest.mark.asyncio
    async def test_status_bar_that_the_pattern_does_not_know(self):
        provider = await self._initialize("\n".join([*BANNER, COMPOSER, "  my custom line"]))
        assert provider._ends_turns_with_footer is False


class TestCaoToolsAreNotDeferred:
    @patch("cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile")
    def test_only_the_cao_server_skips_tool_search(self, mock_load_profile):
        profile = MagicMock()
        profile.model = None
        profile.system_prompt = ""
        profile.codexProfile = None
        profile.codexConfig = None
        profile.mcpServers = {
            "cao-mcp-server": {"type": "stdio", "command": "cao-mcp-server", "args": []},
            "other": {"type": "stdio", "command": "other-server", "args": []},
        }
        mock_load_profile.return_value = profile

        command = CodexProvider(
            "test1234", "test-session", "window-0", "supervisor"
        )._build_codex_command()

        assert 'mcp_servers.cao-mcp-server.omit_tools_from=["deferred"]' in command
        assert "mcp_servers.other.omit_tools_from" not in command

    def test_poller_recheck_reads_the_screen(self):
        assert CodexProvider.status_recheck_uses_screen is True


BACKGROUND_NOTICE = "  1 background terminal running · /ps to view · /stop to close"
SHORTCUTS_ROW = "  ? for shortcuts"
OBSERVED_SHORTCUTS_ROW = "← for agents · ? for shortcuts · ⚠ 1 warning · f2 to view"


def background_screen(*rows):
    return [*rows, BACKGROUND_NOTICE, COMPOSER, STATUS_BAR, SHORTCUTS_ROW]


def observed_background_screen(*rows):
    return [*rows, "", BACKGROUND_NOTICE, "", "", COMPOSER, "", STATUS_BAR, OBSERVED_SHORTCUTS_ROW]


class TestObservedBackgroundLayout:
    def test_dispatched_turn_completes_and_extracts_response(self):
        baseline = observed_background_screen("› old", "• old reply", "  Worked for 1s • 3:42 AM")
        provider = TestEmptyDispatchedTurn()._dispatched_provider(
            "1+1", baseline="\n".join(baseline)
        )
        provider._codex_version = (0, 169, 0)
        frame = observed_background_screen(
            "› old",
            "• old reply",
            "  Worked for 1s • 3:42 AM",
            "› 1+1",
            "• 2",
            "  Worked for 1s • 3:43 AM",
        )
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• 2"
        assert provider.extract_current_composer("\n".join(frame)) == ""

    @pytest.mark.parametrize("activity", ["• 4", "• Working (3s • esc to interrupt)"])
    def test_next_turn_remains_active_until_its_footer(self, activity):
        previous = ["› 1+1", "• 2", "  Worked for 1s • 3:43 AM"]
        baseline = observed_background_screen(*previous)
        provider = TestEmptyDispatchedTurn()._dispatched_provider(
            "2+2", baseline="\n".join(baseline)
        )
        provider._codex_version = (0, 169, 0)
        frame = observed_background_screen(*previous, "› 2+2", activity)
        assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING
        frame = observed_background_screen(*previous, "› 2+2", "• 4", "  Worked for 1s • 3:44 AM")
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• 4"

    def test_editable_composer_excludes_status_rows(self):
        frame = observed_background_screen("› task", "• result", "  Worked for 1s • 3:43 AM")
        frame[frame.index(COMPOSER)] = "› draft"
        assert footer_provider().extract_current_composer("\n".join(frame)) == "› draft"

    def test_activity_after_quoted_footer_stays_processing(self):
        frame = observed_background_screen(
            "› task",
            "• Example:",
            "  Worked for 1s • 3:43 AM",
            "• Working (3s • esc to interrupt)",
        )
        assert (
            footer_provider((0, 169, 0)).get_status_from_screen(frame) == TerminalStatus.PROCESSING
        )

    def test_spoofed_footer_and_notice_are_indistinguishable(self):
        # Screen text cannot tell these quoted rows from Codex's own chrome.
        frame = observed_background_screen("› quote", "• Example:", "  Worked for 1s • 3:43 AM")
        assert (
            footer_provider((0, 169, 0)).get_status_from_screen(frame) == TerminalStatus.COMPLETED
        )


class TestBackgroundTerminalChrome:
    def test_completed_turn_and_extraction_share_body_cutoff(self):
        body = ["› 1+1", "• 2", "  Worked for 1s • 4:19 PM"]
        frame = background_screen(*body)
        provider = footer_provider((0, 169, 0))
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• 2"
        assert _body_rows("\n".join(frame)) == body
        assert _compute_tui_footer_cutoff(frame) == len("\n".join(body))

    @pytest.mark.parametrize("activity", ["• 2", "• Working (3s • esc to interrupt)"])
    def test_notice_does_not_end_active_turn(self, activity):
        frame = background_screen("› 1+1", activity)
        assert (
            footer_provider((0, 169, 0)).get_status_from_screen(frame) == TerminalStatus.PROCESSING
        )

    def test_previous_footer_does_not_end_current_turn(self):
        frame = background_screen("› 1+1", "• 2", "  Worked for 1s • 4:19 PM", "› 2+2", "• 4")
        assert (
            footer_provider((0, 169, 0)).get_status_from_screen(frame) == TerminalStatus.PROCESSING
        )

    def test_notice_in_answer_is_preserved(self):
        frame = background_screen(
            "› quote it",
            "• Notice:",
            BACKGROUND_NOTICE,
            "  More text.",
            "  Worked for 1s • 4:19 PM",
        )
        result = footer_provider((0, 169, 0)).extract_last_message_from_script("\n".join(frame))
        assert BACKGROUND_NOTICE in result
        assert "More text." in result

    def test_partial_notice_and_redraw_are_not_completion_evidence(self):
        provider = footer_provider((0, 169, 0))
        partial = ["› task", "• output", "1 background terminal running", COMPOSER, STATUS_BAR]
        assert provider.get_status_from_screen(partial) == TerminalStatus.PROCESSING
        assert "1 background terminal running" in _body_rows("\n".join(partial))
        redraw = ["› task", "• output", BACKGROUND_NOTICE, COMPOSER]
        assert provider.get_status_from_screen(redraw) != TerminalStatus.COMPLETED

    def test_fallback_and_editable_composer_exclude_chrome(self):
        provider = footer_provider((0, 169, 0))
        frame = background_screen("• 2", "  Worked for 1s • 4:19 PM")
        assert provider.extract_last_message_from_script("\n".join(frame)) == "2"
        editable = ["• earlier", BACKGROUND_NOTICE, "› draft text", STATUS_BAR, SHORTCUTS_ROW]
        assert (
            provider.extract_current_composer("\n".join(editable)) == "› draft text\n" + STATUS_BAR
        )

    def test_attribution_with_previous_background_notice(self):
        baseline = background_screen("› old", "• old answer", "  Worked for 1s • 4:18 PM")
        provider = TestEmptyDispatchedTurn()._dispatched_provider(
            "new", baseline="\n".join(baseline)
        )
        provider._codex_version = (0, 169, 0)
        current = background_screen(
            "› old", "• old answer", "  Worked for 1s • 4:18 PM", "› new", "• new answer"
        )
        assert provider.get_status_from_screen(current) == TerminalStatus.PROCESSING
        current.insert(5, "  Worked for 1s • 4:19 PM")
        assert provider.get_status_from_screen(current) == TerminalStatus.COMPLETED

    def test_empty_composer_does_not_extend_extraction_past_body(self):
        frame = [
            "› 1+1",
            "• 2",
            "  Worked for 1s • 4:19 PM",
            BACKGROUND_NOTICE,
            "›",
            STATUS_BAR,
            SHORTCUTS_ROW,
        ]
        provider = footer_provider((0, 169, 0))
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• 2"

    def test_blank_between_status_rows_preserves_cutoff_and_composer(self):
        body = ["› 1+1", "• 2", "  Worked for 1s • 4:19 PM"]
        frame = [*body, BACKGROUND_NOTICE, COMPOSER, STATUS_BAR, "", SHORTCUTS_ROW]
        provider = footer_provider((0, 169, 0))
        assert _compute_tui_footer_cutoff(frame) == len("\n".join(body))
        assert _body_rows("\n".join(frame)) == body
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• 2"
        editable = ["› draft", STATUS_BAR, "", SHORTCUTS_ROW]
        assert provider.extract_current_composer("\n".join(editable)) == "› draft\n" + STATUS_BAR

    @pytest.mark.parametrize("baseline_has_background", [False, True])
    def test_empty_dispatch_with_background_transition(self, baseline_has_background):
        previous = ["› old", "• old answer", "  Worked for 1s • 4:18 PM"]
        baseline = background_screen(*previous) if baseline_has_background else screen(*previous)
        provider = TestEmptyDispatchedTurn()._dispatched_provider(
            "new", baseline="\n".join(baseline)
        )
        provider._codex_version = (0, 169, 0)
        current_body = [*previous, "› new", "  Worked for 1s • 4:19 PM"]
        current = (
            screen(*current_body) if baseline_has_background else background_screen(*current_body)
        )
        assert provider.get_status_from_screen(current) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(current)) == ""

    def test_scrolled_echo_with_background_requires_new_activity(self):
        previous = background_screen("› old", "• old answer", "  Worked for 1s • 4:18 PM")
        provider = TestEmptyDispatchedTurn()._dispatched_provider(
            "a task whose echo scrolled away", baseline="\n".join(previous)
        )
        provider._codex_version = (0, 169, 0)
        stale = background_screen("• old answer", "  Worked for 1s • 4:18 PM")
        assert provider.get_status_from_screen(stale) != TerminalStatus.COMPLETED
        current = background_screen("• new answer", "  Worked for 2s • 4:19 PM")
        assert provider.get_status_from_screen(current) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("previous_turn", [False, True])
    def test_final_quoted_notice_without_footer_remains_in_answer(self, previous_turn):
        history = ["› old", "• old answer", "  Worked for 1s • 4:18 PM"] if previous_turn else []
        frame = [
            *history,
            "› quote it",
            "• Notice:",
            BACKGROUND_NOTICE,
            COMPOSER,
            STATUS_BAR,
            SHORTCUTS_ROW,
        ]
        provider = footer_provider((0, 169, 0))
        assert provider.get_status_from_screen(frame) == TerminalStatus.PROCESSING
        assert provider.extract_last_message_from_script("\n".join(frame)) == (
            "• Notice:\n" + BACKGROUND_NOTICE
        )
        assert BACKGROUND_NOTICE in _body_rows("\n".join(frame))


class TestMultilineDraftFooter:
    @pytest.mark.parametrize("path", ["/tmp/x", "~/x"])
    @pytest.mark.parametrize("status_rows", [[], [STATUS_BAR]])
    @pytest.mark.parametrize("completed", [False, True])
    def test_draft_is_excluded_from_body(self, path, status_rows, completed):
        body = ["› old task", "• old reply"]
        if completed:
            body.append("  Worked for 2s • 4:19 PM")
        frame = [*body, "› check foo", f"  and report · {path}", *status_rows, "", SHORTCUTS_ROW]
        provider = footer_provider((0, 169, 0))
        # Preserve the whole ambiguous contiguous block, including a row that
        # could be configurable status or additional draft text.
        assert provider.extract_current_composer("\n".join(frame)) == "\n".join(
            ["› check foo", f"  and report · {path}", *status_rows]
        )
        assert _body_rows("\n".join(frame)) == body
        expected = TerminalStatus.COMPLETED if completed else TerminalStatus.PROCESSING
        assert provider.get_status_from_screen(frame) == expected
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• old reply"

    def test_multiline_draft_preserves_completion_notice(self):
        body = ["› old task", "• old reply", "  Worked for 2s • 4:19 PM"]
        frame = [*body, BACKGROUND_NOTICE, "› draft", "  continuation", STATUS_BAR, SHORTCUTS_ROW]
        provider = footer_provider((0, 169, 0))
        assert _body_rows("\n".join(frame)) == body
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "• old reply"


class TestConservativeDraftBoundaries:
    @pytest.mark.parametrize("path", ["/tmp/x", "~/x"])
    @pytest.mark.parametrize("prefix", ["and  report", "gpt-custom", "codex", "o1", "my-model"])
    @pytest.mark.parametrize("status_separator", [[], ["", "  my-model · /tmp/project"]])
    def test_status_like_continuation_is_preserved(self, path, prefix, status_separator):
        draft = ["› check foo", f"  {prefix} · {path}"]
        frame = ["› task", "• result", *draft, *status_separator, "", SHORTCUTS_ROW]
        provider = footer_provider((0, 169, 0))
        assert provider.extract_current_composer("\n".join(frame)) == "\n".join(draft)

    @pytest.mark.parametrize("path", ["/tmp/x", "~/x"])
    def test_arbitrary_status_separated_from_draft_is_excluded(self, path):
        frame = [
            "› task",
            "• result",
            "› check foo",
            "  and report",
            "",
            f"  my-model · {path}",
            SHORTCUTS_ROW,
        ]
        assert footer_provider((0, 169, 0)).extract_current_composer("\n".join(frame)) == (
            "› check foo\n  and report"
        )

    @pytest.mark.parametrize("trailing_blanks", [[], ["", ""]])
    def test_redraw_without_composer_preserves_indented_reply(self, trailing_blanks):
        body = ["› task", "• result", "", "  important detail"]
        frame = [*body, *trailing_blanks, STATUS_BAR, SHORTCUTS_ROW]
        pane = "\n".join(frame)
        assert _body_rows(pane) == body
        assert footer_provider((0, 169, 0)).extract_last_message_from_script(pane) == (
            "• result\n\n  important detail"
        )
