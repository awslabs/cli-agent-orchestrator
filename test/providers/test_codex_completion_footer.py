"""Codex 0.155+ ends a turn with a completion footer ("Worked for 32s • 4:19 PM").

Codex streams the final answer with no spinner. Before the footer is drawn, a
frame of a streaming answer looked like a finished turn: the handoff returned a
partial reply, or, when the user message had scrolled away, a spinner line. The
frames below are trimmed from live codex-cli 0.160.0 panes (2026-10-11), except
the Daybreak refusal and picker frames, which follow Codex's renderer.
"""

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.codex import (
    COMPLETION_FOOTER_PATTERN,
    EXIT_CHECK_INTERVAL_S,
    CodexProvider,
    _banner_version,
    _body_rows,
    _compute_tui_footer_cutoff,
    _dispatched_echoes,
    _is_completion_footer,
)
from cli_agent_orchestrator.services import terminal_service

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


# Notice::Disabled as Codex draws it (tui/src/history_cell/notices.rs).
DISABLED_REFUSAL = [
    "ⓘ This content can’t be shown",
    "  Daybreak is currently off. If you’re doing authorized security work, turn it on and try",
    "  your request again.",
    "  Learn more: https://help.openai.com/en/articles/20001326",
]


def footer_provider(version=V0160) -> CodexProvider:
    provider = CodexProvider("test1234", "test-session", "window-0")
    provider._codex_version = version
    provider._ends_turns_with_footer = True
    return provider


def screen(*rows: str) -> list[str]:
    return [*rows, COMPOSER, STATUS_BAR]


REFUSAL = "■ exceeded retry limit, last status: 429 Too Many Requests"


def dispatched_provider(baseline, message="Say hello"):
    provider = footer_provider((0, 177, 4))
    provider.mark_input_received()
    with patch("cli_agent_orchestrator.providers.codex.get_backend") as backend:
        backend.return_value.get_history.return_value = "\n".join(baseline)
        provider.record_dispatched_message(message)
    return provider


def test_first_task_refusal_reports_only_the_bounded_error_line():
    provider = dispatched_provider(screen(*BANNER))
    error_row = f"\x1b[31m{REFUSAL}\x1b[0m\x01\x7f\u202e " + "x" * 400
    frame = screen("› Say hello", "", error_row)
    assert provider.get_error_message("\n".join(frame)) == (REFUSAL + " " + "x" * 400)[:300]


def test_refusal_remains_visible_when_codex_elides_a_long_task():
    provider = dispatched_provider(screen(*BANNER))
    frame = screen("› [Pasted Content 1024 chars]", "", REFUSAL)
    assert provider.get_error_message("\n".join(frame)) == REFUSAL


def test_captured_conversation_interruption_is_not_a_task_refusal():
    provider = dispatched_provider(screen(*BANNER))
    raw = (Path(__file__).parent / "fixtures/codex_approval_edits_raw.txt").read_text()
    interruption = next(
        line for line in raw.splitlines() if line.startswith("■ Conversation interrupted")
    )
    frame = screen("› Say hello", "", interruption)
    assert provider.get_error_message("\n".join(frame)) is None
    assert provider.get_status_from_screen(frame) != TerminalStatus.ERROR


def test_previous_refusal_or_quoted_error_is_not_current_task_failure():
    earlier = screen("› Earlier task", "", REFUSAL)
    provider = dispatched_provider(earlier)
    assert provider.get_error_message("\n".join(earlier)) is None
    quoted = screen("› Say hello", "• An example of a failed request:", REFUSAL)
    assert provider.get_error_message("\n".join(quoted)) is None
    refused = screen("› Earlier task", REFUSAL, "› Say hello", REFUSAL)
    assert provider.get_error_message("\n".join(refused)) == REFUSAL


def test_new_working_row_takes_precedence_over_an_earlier_error():
    provider = dispatched_provider(screen(*BANNER))
    frame = screen("› Say hello", REFUSAL, "◦ Working (3s • esc to interrupt)")
    assert provider.get_error_message("\n".join(frame)) is None


def test_new_square_row_below_a_previous_task_is_not_a_refusal():
    provider = dispatched_provider(screen("› Earlier task"))
    frame = screen("› Earlier task", "■ Unrelated notice")
    assert provider.get_error_message("\n".join(frame)) is None


def test_a_startup_error_without_a_submitted_user_cell_is_not_a_task_refusal():
    provider = dispatched_provider(screen(*BANNER))
    assert provider.get_error_message("\n".join(screen(*BANNER, REFUSAL))) is None


@pytest.mark.asyncio
async def test_confirm_first_task_stops_before_retrying_a_codex_refusal(monkeypatch):
    provider = dispatched_provider(screen(*BANNER))
    backend = MagicMock()
    backend.get_history.return_value = "\n".join(screen("› Say hello", REFUSAL))
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(
        terminal_service, "_wait_for_post_dispatch_start", AsyncMock(return_value=False)
    )
    resend = MagicMock(return_value=(False, None))
    monkeypatch.setattr(terminal_service, "redeliver_dropped_message_with_boundary", resend)

    with pytest.raises(RuntimeError, match=REFUSAL):
        await terminal_service._confirm_worker_started_or_resubmit(
            provider.terminal_id, "Say hello", None, None, None, provider=provider
        )
    resend.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("line_count", "dropped"), [(46, False), (60, False), (60, True)])
async def test_confirmation_reads_a_multiline_task_beyond_the_viewport(
    monkeypatch, line_count, dropped
):
    lines = [f"Line {i + 1} of the delivery check" for i in range(line_count)]
    message = "\n".join(lines)
    baseline = screen(*BANNER)
    provider = dispatched_provider(baseline, message)
    rows = (
        baseline
        if dropped
        else [
            *BANNER,
            "› " + lines[0],
            *("  " + line for line in lines[1:]),
            "",
            REFUSAL,
            "",
            "",
            COMPOSER,
            "",
            STATUS_BAR,
        ]
    )
    backend = MagicMock()

    def capture(*args, visible_only=False, tail_lines=None, **kwargs):
        count = 50 if visible_only else 50 + (tail_lines or len(rows))
        return "\n".join(rows[-count:])

    backend.get_history.side_effect = capture
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(
        terminal_service, "_wait_for_post_dispatch_start", AsyncMock(side_effect=[False, True])
    )
    resend = MagicMock(return_value=(False, 3))
    monkeypatch.setattr(terminal_service, "redeliver_dropped_message_with_boundary", resend)

    confirmation = terminal_service._confirm_worker_started_or_resubmit(
        provider.terminal_id, message, None, None, None, provider=provider
    )
    if dropped:
        assert await confirmation
        resend.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match=REFUSAL):
            await confirmation
        resend.assert_not_called()


@pytest.mark.asyncio
async def test_a_failed_refusal_capture_still_allows_delivery_recovery(monkeypatch):
    provider = dispatched_provider(screen(*BANNER))
    backend = MagicMock()
    backend.get_history.side_effect = OSError("capture failed")
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(
        terminal_service, "_wait_for_post_dispatch_start", AsyncMock(side_effect=[False, True])
    )
    resend = MagicMock(return_value=(False, 2))
    monkeypatch.setattr(terminal_service, "redeliver_dropped_message_with_boundary", resend)

    assert await terminal_service._confirm_worker_started_or_resubmit(
        provider.terminal_id, "Say hello", None, None, None, provider=provider
    )
    resend.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["earlier-status", "bare-enter", "last-resend"])
async def test_refusal_wins_when_pickup_evidence_is_inconclusive(monkeypatch, evidence):
    provider = dispatched_provider(screen(*BANNER))
    refused = "\n".join(screen("› Say hello", REFUSAL))
    backend = MagicMock()
    backend.get_history.return_value = (
        refused if evidence == "earlier-status" else "\n".join(screen(*BANNER))
    )
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(
        terminal_service, "_observe_post_dispatch_start", AsyncMock(return_value=(False, True))
    )
    monkeypatch.setattr(
        terminal_service, "_wait_for_post_dispatch_start", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(terminal_service, "_message_in_composer", lambda *args: False)
    monkeypatch.setattr(terminal_service, "_capture_current_composer_region", lambda tid: "")
    monkeypatch.setattr(
        terminal_service.status_monitor, "get_status", lambda tid: TerminalStatus.IDLE
    )
    monkeypatch.setattr(terminal_service, "_DEFERRED_SUBMIT_MAX_RESUBMITS", 1)

    def recover(*args, boundary_samples, **kwargs):
        backend.get_history.return_value = refused
        boundary_samples.bare_enter_sent = evidence == "bare-enter"
        return False, 3

    resend = MagicMock(side_effect=recover)
    monkeypatch.setattr(terminal_service, "redeliver_dropped_message_with_boundary", resend)
    with pytest.raises(RuntimeError, match=REFUSAL):
        await terminal_service._confirm_worker_started_or_resubmit(
            provider.terminal_id,
            "Say hello",
            None,
            None,
            None,
            provider=provider,
            dispatch_generation=2,
            earlier_dispatch_generation=1 if evidence == "earlier-status" else None,
        )
    assert resend.call_count == (0 if evidence == "earlier-status" else 1)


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


_MESSAGE = "Review the security patch."
_HISTORY = ("› earlier task", "• earlier answer", "  Worked for 2s • 4:10 PM", "")
_BLOCK = (
    f"› {_MESSAGE}",
    "ⓘ This content can’t be shown",
    "  Learn more: https://help.openai.com/en/articles/20001326",
)


def _attributed(baseline_frame: list[str], message: str = _MESSAGE) -> CodexProvider:
    """A footer-mode provider that recorded ``message`` over ``baseline_frame``."""
    provider = footer_provider()
    with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
        get_backend.return_value.get_history.return_value = "\n".join(baseline_frame)
        provider.notify_status_buffer_reset(1)
        provider.mark_input_received()
        provider.record_dispatched_message(message)
    return provider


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
        """Codex Daybreak / content-filter refusal draws ⓘ instead of ■ or a footer."""
        daybreak = [
            "• Ran git diff --stat",
            "  └ 10 files changed",
            "",
            "ⓘ This content can’t be shown",
            "  We take extra care with some cybersecurity requests. If you’re doing authorized security work, apply for Daybreak to get",
            "  broader access.",
            "  Learn more: https://help.openai.com/en/articles/20001326",
            "  Apply for Daybreak: https://openai.com/form/enterprise-trusted-access-for-cyber/",
        ]
        # With user task visible and prior tool activity
        frame = screen(*TASK, *daybreak)
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.COMPLETED

        # Immediate refusal with no prior assistant bullet must still COMPLETE (not IDLE)
        immediate = screen(*TASK, "ⓘ This content can't be shown", "  Apply for Daybreak")
        assert footer_provider().get_status_from_screen(immediate) == TerminalStatus.COMPLETED

        # Long turn where user task scrolled off the viewport (with and without prior bullet)
        scrolled = screen(*daybreak)
        assert footer_provider().get_status_from_screen(scrolled) == TerminalStatus.COMPLETED
        scrolled_bare = screen(*daybreak[3:])
        assert footer_provider().get_status_from_screen(scrolled_bare) == TerminalStatus.COMPLETED

        # Clipped viewport where STATUS_BAR no longer fits, leaving refusal + composer
        no_status_bar = [*TASK, *daybreak, COMPOSER]
        assert footer_provider().get_status_from_screen(no_status_bar) == TerminalStatus.COMPLETED

    def test_quoted_or_unrelated_info_cell_does_not_end_turn(self):
        """Only a terminal column-0 content-refusal cell ends a footer-mode turn early.
        These frames already read PROCESSING on main; this pins that."""
        quoted = screen(*TASK, "• ⓘ This content can’t be shown")
        assert footer_provider().get_status_from_screen(quoted) == TerminalStatus.PROCESSING

        unrelated = screen(*TASK, "• Ran pytest", "ⓘ Context compacted")
        assert footer_provider().get_status_from_screen(unrelated) == TerminalStatus.PROCESSING

        split = screen(*TASK, "• Ran pytest", "ⓘ", "This content can’t be shown")
        assert footer_provider().get_status_from_screen(split) == TerminalStatus.PROCESSING

        # Streaming activity after an earlier refusal line must stay PROCESSING
        continuing = screen(*TASK, "ⓘ This content can’t be shown", "• Continuing next step")
        assert footer_provider().get_status_from_screen(continuing) == TerminalStatus.PROCESSING

    def test_stale_pre_dispatch_daybreak_refusal_does_not_complete_new_turn(self):
        """An unchanged pre-dispatch refusal frame must not complete the next dispatch."""
        stale_frame = screen(
            *TASK,
            "• Ran git diff --stat",
            "  └ 10 files changed",
            "",
            "ⓘ This content can’t be shown",
            "  Apply for Daybreak: https://openai.com/form/enterprise-trusted-access-for-cyber/",
        )
        provider = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.return_value = "\n".join(stale_frame)
            provider.notify_status_buffer_reset(1)
            provider.mark_input_received()
            provider.record_dispatched_message("Review the next file.")
        assert provider.get_status_from_screen(stale_frame) == TerminalStatus.PROCESSING

    def test_refusal_after_an_earlier_refusal_needs_the_echo(self):
        """A new refusal can look exactly like an old one. With one on screen before
        the dispatch, a new one counts only below this message's echo."""
        refusal = [
            "ⓘ This content can’t be shown",
            "  Apply for Daybreak: https://openai.com/form/enterprise-trusted-access-for-cyber/",
        ]
        for baseline_frame in (
            screen(*TASK, "• Ran git diff --stat", "  └ 10 files changed", "", *refusal),
            screen(*refusal),
        ):
            provider = footer_provider()
            with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
                get_backend.return_value.get_history.return_value = "\n".join(baseline_frame)
                provider.notify_status_buffer_reset(1)
                provider.mark_input_received()
                provider.record_dispatched_message("Run the auth tests.")
            # The echo scrolled off, so this could still be the old refusal.
            no_echo = screen("• Ran pytest test/auth.py", "  └ 4 passed", "", *refusal)
            assert provider.get_status_from_screen(no_echo) == TerminalStatus.PROCESSING
            with_echo = screen(
                "› Run the auth tests.", "• Ran pytest test/auth.py", "  └ 4 passed", "", *refusal
            )
            assert provider.get_status_from_screen(with_echo) == TerminalStatus.COMPLETED

    def test_two_refusals_in_view_the_last_one_decides(self):
        """With two refusal cells on screen, the last one ends the turn and is the
        only one extracted."""
        apply_refusal = [
            "ⓘ This content can’t be shown",
            "  Apply for Daybreak: https://openai.com/form/enterprise-trusted-access-for-cyber/",
        ]
        frame = screen(
            *apply_refusal, "• Ran pytest test/auth.py", "  └ 4 passed", "", *DISABLED_REFUSAL
        )
        provider = footer_provider()
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.extract_last_message_from_script("\n".join(frame)) == "\n".join(
            DISABLED_REFUSAL
        )

    def test_identical_retry_after_a_refusal_waits(self):
        """The same message refused again can't be told apart from the old turn on
        screen, so it reads UNKNOWN, which keeps the terminal's last status."""
        prompt = "Review the security patch."
        refusal = [
            "ⓘ This content can’t be shown",
            "  We take extra care with some cybersecurity requests.",
            "  Apply for Daybreak: https://openai.com/form/enterprise-trusted-access-for-cyber/",
        ]
        block = [f"› {prompt}", *refusal]
        earlier = ["› earlier task", "• earlier answer", "  Worked for 2s • 4:10 PM"]
        # The pr-review F2 frame: a multi-line message whose old echo scrolled off.
        message = "Review the patch.\nCheck auth.\nReport findings."
        echo = ["› Review the patch.", "  Check auth.", "  Report findings."]
        cases = [
            (prompt, screen(*block), screen(*block, *block)),
            (prompt, screen(*block, *block), screen(*block, *block, *block)),
            (prompt, screen(*earlier, *block, *block), screen(*block, *block, *block)),
            (prompt, screen(*block), screen(*block, f"› {prompt}", "  Worked for 1s • 4:20 PM")),
            (
                message,
                screen("  Worked for 2s • 4:10 PM", *echo, *refusal),
                screen(echo[-1], *refusal, *echo, *refusal),
            ),
        ]
        for msg, baseline_frame, frame in cases:
            provider = footer_provider()
            with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
                get_backend.return_value.get_history.return_value = "\n".join(baseline_frame)
                provider.notify_status_buffer_reset(1)
                provider.mark_input_received()
                provider.record_dispatched_message(msg)
            assert provider.get_status_from_screen(frame) == TerminalStatus.UNKNOWN

    def test_daybreak_disabled_picker_is_waiting_user_answer(self):
        """Notice::Disabled renders the refusal cell and opens an interactive enable picker;
        CAO must report WAITING_USER_ANSWER so queued inbox text is never typed into it."""
        disabled_refusal = DISABLED_REFUSAL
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

        # With dispatch attribution active
        provider = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.return_value = "\n".join(
                screen("› prev", "• ok", "  Worked for 1s • 4:18 PM")
            )
            provider.notify_status_buffer_reset(1)
            provider.mark_input_received()
            provider.record_dispatched_message("Explain the bug")
        assert provider.get_status_from_screen(with_bar) == TerminalStatus.WAITING_USER_ANSWER

        # Once dismissed back to idle composer, Disabled refusal still completes cleanly
        dismissed = screen(*TASK, *disabled_refusal)
        assert footer_provider().get_status_from_screen(dismissed) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        "hint",
        [
            "enter select · esc back",
            "tab select · esc back",
            "ctrl+j select · q back",
            "^J select · ctrl+x g back",
            "shift+back tab select · esc back",
        ],
    )
    def test_daybreak_picker_with_remapped_keys_is_waiting_user_answer(self, hint):
        """Codex draws the picker hint from the user's keymap."""
        picker = [
            "  Turn on Daybreak for your next request?",
            "",
            "",
            "› 1. Enable Daybreak",
            "  2. Not now",
            "",
            f"  {hint}",
        ]
        frame = [*TASK, *DISABLED_REFUSAL, "", *picker]
        for rows in (frame, [*frame, STATUS_BAR]):
            assert (
                footer_provider().get_status_from_screen(rows) == TerminalStatus.WAITING_USER_ANSWER
            )

    @pytest.mark.parametrize(
        "rows",
        [
            ("  Turn on Daybreak for your next request?",),
            ("  Turn on Daybreak for your next request?", "", "", "› 1. Enable Daybreak"),
            ("  Turn on Daybreak for your next",),
            ("  Turn on Daybreak for your next", "  request?", "", "", "› 1. Enable Day"),
            ("› 1. Enable Daybreak",),
            ("› 1. Enable Daybreak", "  2. Not now"),
            ("› 1.",),
        ],
    )
    def test_refusal_does_not_end_turn_while_picker_is_drawn(self, rows):
        """Codex draws the picker after the refusal, so a frame can end on its
        title or first option, which also reads as a composer row."""
        provider = _attributed(screen(*_HISTORY))
        frame = [*_HISTORY, *_BLOCK, "", *rows]
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        assert provider.get_status_from_screen([*frame, STATUS_BAR]) != TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        "rows",
        [
            ("› 1. Next step",),
            ("› Turn on Daybreak",),
            ("› 2",),
            ("  1. Check the scope.", "  Turn on Daybreak to continue.", "", "›"),
        ],
    )
    def test_only_the_pickers_own_rows_hold_a_refusal_back(self, rows):
        """A draft in the composer, or a refusal body row that numbers or
        mentions Daybreak, is not the picker."""
        provider = _attributed(screen(*_HISTORY))
        frame = [*_HISTORY, *_BLOCK, "", *rows]
        assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen([*frame, STATUS_BAR]) == TerminalStatus.COMPLETED

    def test_first_refusal_with_the_echo_scrolled_off_completes(self):
        """With no refusal on screen before the dispatch, a refusal on screen
        now is new even when the echo above it has scrolled off."""
        provider = _attributed(screen(*_HISTORY))
        assert provider.get_status_from_screen(screen(*_HISTORY)) == TerminalStatus.PROCESSING
        refusal = list(_BLOCK[1:])
        assert provider.get_status_from_screen(screen(*refusal)) == TerminalStatus.COMPLETED
        assert provider.get_status_from_screen([*refusal, COMPOSER]) == TerminalStatus.COMPLETED

    @pytest.mark.parametrize("capture", [RuntimeError("tmux gone"), ""], ids=["failed", "empty"])
    def test_refusal_waits_without_a_pre_dispatch_read(self, capture):
        """Without that read the old refusal on screen can't be told from a new
        one, so the turn waits. A pane CAO never sent to ends on a refusal."""
        frame = screen(*_HISTORY, *_BLOCK)
        provider = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.side_effect = [capture]
            provider.notify_status_buffer_reset(1)
            provider.mark_input_received()
            provider.record_dispatched_message("Run the auth tests.")
        assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
        assert footer_provider().get_status_from_screen(frame) == TerminalStatus.COMPLETED

    def test_refusal_waits_while_the_pre_dispatch_read_is_taken(self):
        """A status read between marking the dispatch and installing its read
        sees the old refusal."""
        frame = screen(*_HISTORY, *_BLOCK)
        provider = footer_provider()
        during = []

        def get_history(*args, **kwargs):
            during.append(provider.get_status_from_screen(frame))
            return "\n".join(frame)

        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.side_effect = get_history
            provider.notify_status_buffer_reset(1)
            provider.mark_input_received()
            provider.record_dispatched_message("Run the auth tests.")
        assert during == [TerminalStatus.UNKNOWN]

    def test_a_read_taken_mid_redraw_still_shows_the_old_refusal(self):
        """Without the composer in the read, its body stops above the echo, but
        the refusal under it still counts."""
        provider = _attributed([*_HISTORY, *_BLOCK], "Run the auth tests.")
        assert provider.get_status_from_screen(screen(*_HISTORY, *_BLOCK)) != (
            TerminalStatus.COMPLETED
        )

    def test_refusal_needs_the_composer_under_it(self):
        """Codex writes the refusal before it draws the bottom pane, which may be
        the picker, so a frame with nothing under the refusal has not ended."""
        provider = _attributed(screen(*_HISTORY))
        assert provider.get_status_from_screen([*_HISTORY, *_BLOCK]) != TerminalStatus.COMPLETED
        # The echo above the refusal is not the composer.
        no_composer = [*_HISTORY, *_BLOCK, STATUS_BAR]
        assert provider.get_status_from_screen(no_composer) != TerminalStatus.COMPLETED
        assert (
            provider.get_status_from_screen([*_HISTORY, *_BLOCK, COMPOSER])
            == TerminalStatus.COMPLETED
        )

    def test_clipped_status_bar_daybreak_extraction_and_trailing_notice_cutoff(self):
        """With the status bar clipped, extraction excludes the trailing idle composer
        while preserving genuine submitted prompts, and stops before trailing notices."""
        daybreak = [
            "ⓘ This content can’t be shown",
            "  We take extra care with some cybersecurity requests.",
            "  Apply for Daybreak: https://openai.com/form/enterprise-trusted-access-for-cyber/",
        ]
        provider = footer_provider()

        # Bare refusal + clipped composer (no status bar)
        bare_clipped = "\n".join([*TASK, *daybreak, COMPOSER])
        assert provider.extract_last_message_from_script(bare_clipped) == "\n".join(daybreak)

        # Tool call + refusal + clipped composer (must return refusal, not earlier tool output)
        tool_clipped = "\n".join(
            [*TASK, "• Ran git diff --stat", "  └ 10 files changed", "", *daybreak, COMPOSER]
        )
        assert provider.extract_last_message_from_script(tool_clipped) == "\n".join(daybreak)

        # Scrolled refusal (no user prompt) + clipped composer (fallback branch)
        scrolled_clipped = "\n".join([*daybreak, COMPOSER])
        assert provider.extract_last_message_from_script(scrolled_clipped) == "\n".join(daybreak)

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

        # Nor is an indented bottom-pane row after a blank row
        with_background = "\n".join(
            screen(
                *TASK,
                *daybreak,
                "",
                "  1 background terminal running · /ps to view · /stop to close",
            )
        )
        assert provider.extract_last_message_from_script(with_background) == "\n".join(daybreak)

        # An indented row is reply text, even when it reads like a suggestion
        quoted = "\n".join([*TASK, "• Copy this line:", "  › Explain this codebase"])
        assert provider.extract_last_message_from_script(quoted).endswith("› Explain this codebase")

        # Genuine submitted prompt after an earlier refusal must NOT be stripped as an idle composer
        pending_next_turn = "\n".join([*TASK, *daybreak, "› Follow-up question"])
        with pytest.raises(ValueError):
            provider.extract_last_message_from_script(pending_next_turn)

        # Even if the user literally submitted text matching a built-in suggestion placeholder,
        # dispatch attribution preserves it as a submitted prompt rather than returning the stale refusal
        dispatched_suggestion = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.return_value = "\n".join(screen(*TASK, *daybreak))
            dispatched_suggestion.notify_status_buffer_reset(1)
            dispatched_suggestion.mark_input_received()
            dispatched_suggestion.record_dispatched_message("Explain this codebase")
        clipped_submitted = "\n".join([*TASK, *daybreak, "› Explain this codebase"])
        with pytest.raises(ValueError):
            dispatched_suggestion.extract_last_message_from_script(clipped_submitted)

    def test_reflowed_stale_refusal_frame_does_not_complete(self):
        """Resizing the pane over the old refused turn must not complete the next one."""
        apply_refusal = [
            "ⓘ This content can’t be shown",
            "  We take extra care with some cybersecurity requests.",
            "  Apply for Daybreak: https://openai.com/form/enterprise-trusted-access-for-cyber/",
        ]

        # 1. Resized stale frame wrapping tool output and splitting a long URL mid-word must NOT complete
        baseline_wide = screen(
            *TASK,
            "• Ran pytest test/auth/session_revocation_guard_test.py",
            "  └ 4 passed in auth verification suite",
            "",
            *apply_refusal,
        )
        stale_narrow = screen(
            *TASK,
            "• Ran pytest test/auth/session_",
            "  revocation_guard_test.py",
            "  └ 4 passed in auth",
            "    verification suite",
            "",
            "ⓘ This content can’t be shown",
            "  We take extra care with some",
            "  cybersecurity requests.",
            "  Apply for Daybreak: https://openai.com/form/",
            "  enterprise-trusted-access-for-cyber/",
        )
        provider_resize = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.return_value = "\n".join(baseline_wide)
            provider_resize.notify_status_buffer_reset(1)
            provider_resize.mark_input_received()
            provider_resize.record_dispatched_message("Run the next suite.")
        assert provider_resize.get_status_from_screen(stale_narrow) == TerminalStatus.PROCESSING

        # 1b. Expanding the viewport above a clipped baseline (`└ 4 passed`) reveals old header
        #     without adding new output and must NOT complete
        clipped_baseline = screen("  └ 4 passed", "", *apply_refusal)
        expanded_stale = screen("• Ran pytest test/a.py", "  └ 4 passed", "", *apply_refusal)
        provider_expand = footer_provider()
        with patch("cli_agent_orchestrator.providers.codex.get_backend") as get_backend:
            get_backend.return_value.get_history.return_value = "\n".join(clipped_baseline)
            provider_expand.notify_status_buffer_reset(1)
            provider_expand.mark_input_received()
            provider_expand.record_dispatched_message("Run the next suite.")
        assert provider_expand.get_status_from_screen(expanded_stale) == TerminalStatus.PROCESSING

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


def test_bordered_idle_composer_excluded_from_transcript():
    """Codex 0.174.0 draws horizontal borders around the idle composer."""
    border = "─" * 115
    body = [
        "› User task",
        "• The task is complete.",
        "",
        "  Worked for 4s • 12:10 PM",
        "",
    ]
    frame = body + [
        border,
        "› Ask Codex to do anything",
        border,
        "  GPT-6.1 Terra low · ~/Repos/cao-test · User task",
        "  ← for agents · ? for shortcuts",
    ]

    assert _compute_tui_footer_cutoff(frame) == len("\n".join(body))


def test_bordered_user_message_preserved_in_transcript():
    """Do not mistake arbitrary user text for a known idle placeholder."""
    border = "─" * 115
    body = [
        "› Previous task",
        "• Previous response.",
        "",
        border,
        "› Actual user message",
        border,
    ]
    frame = body + [
        "  GPT-6.1 Terra low · ~/Repos/cao-test",
        "  ← for agents · ? for shortcuts",
    ]

    assert _compute_tui_footer_cutoff(frame) == len("\n".join(body))


# Trimmed from the supplied 0.174.0 capture; IDs and working directory are sanitized.
CAPTURE_0174 = Path(__file__).parent / "fixtures/codex_v0174_bordered_completed.txt"


def test_captured_bordered_completed_status_and_extraction():
    frame = CAPTURE_0174.read_text()
    provider = footer_provider((0, 174, 0))

    assert provider.get_status_from_screen(frame.splitlines()) == TerminalStatus.COMPLETED

    # Known pre-existing limitation: response attribution may include
    # an indented bullet from the forwarded worker message.
    # This test verifies the exact footer extraction boundary without
    # changing the existing response attribution behavior.
    expected = (
        "• I’ve read the task context and am waiting for the "
        "developer proposal. I’ll send the review to terminal "
        "supervisor1 through CAO\n"
        "  and\n"
        "  remain available for revisions.\n"
        "\n"
        "\n"
        "• The reviewer has read the task and is waiting for the "
        "developer’s proposal. The supervisor terminal ID is "
        "supervisor1; the developer\n"
        "  is developer1 and the reviewer is reviewer1.\n"
        "\n"
        "  The proposal and review are still pending. "
        "All three terminals remain open."
    )

    assert provider.extract_last_message_from_script(frame) == expected


@pytest.mark.parametrize("separator", [[], [""]], ids=["adjacent", "blank"])
def test_background_notice_above_bordered_composer(separator):
    border = "─" * 40
    frame = [
        "› Task",
        "• The task is complete.",
        "  Worked for 2s • 4:19 PM",
        BACKGROUND_NOTICE,
        *separator,
        border,
        COMPOSER,
        border,
        STATUS_BAR,
        SHORTCUTS_BAR,
    ]
    provider = footer_provider((0, 174, 0))
    assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
    assert provider.extract_last_message_from_script("\n".join(frame)) == "• The task is complete."


@pytest.mark.parametrize("bordered", [False, True], ids=["unbordered", "bordered"])
@pytest.mark.parametrize("padding", ["", "  \t "], ids=["empty", "whitespace"])
@pytest.mark.parametrize("notice", [False, True], ids=["no-notice", "notice"])
def test_completed_composer_with_trailing_viewport_rows(bordered, padding, notice):
    border = "─" * 40
    composer = [border, COMPOSER, border] if bordered else [COMPOSER]
    response = "• The task is complete.\n\n  Indented  detail."
    frame = [
        "› Task",
        *response.split("\n"),
        "  Worked for 2s • 4:19 PM",
        *([BACKGROUND_NOTICE] if notice else []),
        *composer,
        STATUS_BAR,
        SHORTCUTS_BAR,
        *([padding] * 25),
    ]
    provider = footer_provider((0, 174, 0))
    assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
    assert provider.extract_last_message_from_script("\n".join(frame)) == response


@pytest.mark.parametrize("padding", [[], [" \t "] * 25], ids=["none", "viewport"])
def test_bordered_background_notice_without_footer_is_preserved(padding):
    border = "─" * 40
    body = ["› Task", "• The task is complete.", BACKGROUND_NOTICE]
    frame = [*body, border, COMPOSER, border, STATUS_BAR, SHORTCUTS_BAR, *padding]
    provider = footer_provider((0, 174, 0))
    assert _body_rows("\n".join(frame).rstrip()) == body
    assert provider.get_status_from_screen(frame) != TerminalStatus.COMPLETED
    assert provider.extract_last_message_from_script("\n".join(frame)) == (
        "• The task is complete.\n" + BACKGROUND_NOTICE
    )


@pytest.mark.parametrize("draft", [["› typed draft"], ["› typed draft", "  continuation"]])
def test_bordered_typed_draft_is_not_idle_placeholder(draft):
    border = "─" * 40
    body = ["› Task", "• Reply", border, *draft, border]
    assert _compute_tui_footer_cutoff(body + [STATUS_BAR]) == len("\n".join(body))


@pytest.mark.parametrize(
    "body,bordered,status,answer",
    [
        (
            ["› Task", "• Working (12s • esc to interrupt)"],
            True,
            TerminalStatus.PROCESSING,
            "• Working (12s • esc to interrupt)",
        ),
        (BANNER, True, TerminalStatus.IDLE, None),
        (
            ["› Task", "• Done", "  Worked for 2s • 4:19 PM"],
            False,
            TerminalStatus.COMPLETED,
            "• Done",
        ),
    ],
)
def test_synthetic_frame_status_and_extraction(body, bordered, status, answer):
    border = "─" * 40
    composer = [border, COMPOSER, border] if bordered else [COMPOSER]
    frame = [*body, *composer, STATUS_BAR, SHORTCUTS_BAR]
    provider = footer_provider((0, 174, 0))
    assert provider.get_status_from_screen(frame) == status
    if answer is None:
        with pytest.raises(ValueError, match="no assistant marker"):
            provider.extract_last_message_from_script("\n".join(frame))
    else:
        assert provider.extract_last_message_from_script("\n".join(frame)) == answer


PLACEHOLDERS = [
    "Explain this codebase",
    "Summarize recent commits",
    "Implement {feature}",
    "Find and fix a bug in @filename",
    "Write tests for @filename",
    "Improve documentation in @filename",
    "Run /review on my current changes",
    "Use /skills to list available skills",
    "Ask Codex to do anything",
]


@given(
    width=st.integers(min_value=3, max_value=200),
    pad=st.text(alphabet=" \t", max_size=5),
    placeholder=st.sampled_from(PLACEHOLDERS),
    transcript=st.lists(
        st.text(alphabet="abc 012", min_size=1, max_size=40), min_size=1, max_size=8
    ),
    blanks=st.lists(st.sampled_from(["", " ", "\t"]), max_size=3),
)
def test_bordered_placeholder_cutoff_property(width, pad, placeholder, transcript, blanks):
    """Matching borders and a known placeholder preserve every transcript row."""
    border = "─" * width
    body = ["› Task", *transcript, "• Response", "  Worked for 2s • 4:19 PM", ""]
    frame = body + [
        pad + border + pad,
        pad + "› " + placeholder + pad,
        pad + border + pad,
        *blanks,
        STATUS_BAR,
    ]
    assert _compute_tui_footer_cutoff(frame) == len("\n".join(body))


@given(
    width=st.integers(min_value=3, max_value=200),
    message=st.text(alphabet="abc 012", min_size=1, max_size=40).filter(str.strip),
    different=st.booleans(),
)
def test_nonmatching_borders_or_user_message_preserved_property(width, message, different):
    """A different border or non-placeholder message remains transcript content."""
    top = "─" * width
    bottom = "─" * (width + 1) if different else top
    prompt = COMPOSER if different else "› " + message
    body = ["› Task", "• Response", top, prompt, bottom]
    assert _compute_tui_footer_cutoff(body + [STATUS_BAR]) == len("\n".join(body))


@pytest.mark.parametrize(
    "status_rows",
    [
        [
            "  gpt-6 max · 45% left",
            SHORTCUTS_BAR,
        ],
        [],
        [
            "",
            "",
            STATUS_BAR,
            SHORTCUTS_BAR,
        ],
    ],
    ids=[
        "F1-status-without-path",
        "F6-no-status-bar",
        "F8-blank-rows",
    ],
)
def test_bordered_completed_composer_variants(status_rows):
    border = "─" * 40
    response = "• Done"

    frame = [
        "› Task",
        response,
        "  Worked for 2s • 4:19 PM",
        border,
        COMPOSER,
        border,
        *status_rows,
    ]

    provider = footer_provider((0, 174, 0))

    assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED

    assert provider.extract_last_message_from_script("\n".join(frame)) == response


@pytest.mark.parametrize(
    "border",
    [
        "─",
        "──",
        "=" * 40,
        "-" * 40,
    ],
    ids=[
        "single-character",
        "two-characters",
        "equals-signs",
        "ascii-hyphens",
    ],
)
def test_invalid_bordered_idle_composer_preserved(border):
    transcript = [
        "› Task",
        "• Done",
        "  Worked for 2s • 4:19 PM",
        border,
        COMPOSER,
        border,
    ]

    frame = [
        *transcript,
        STATUS_BAR,
        SHORTCUTS_BAR,
    ]

    cutoff = _compute_tui_footer_cutoff(frame)

    assert cutoff == len("\n".join(transcript))
