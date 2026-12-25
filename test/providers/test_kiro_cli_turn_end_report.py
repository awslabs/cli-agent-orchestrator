"""Kiro's own last OSC 7501 report decides how a turn ended (#1827).

kiro-cli reports ``state=done`` when a turn finishes, ``state=error`` when it ends in an error and
``state=idle`` when it is cancelled. ``get_status`` used to read the end of a turn only from screen
text (green arrow, credits footer, response box), and each change of that text left a finished turn
reading IDLE. The report now decides, once Kiro has drawn its placeholder or prompt after it; the
screen-text rules stay as the fallback for a buffer with no report.

Buffers are built by hand from the control sequences the rules read, except the footer test, which
edits a real kiro-cli 3.14.0 capture (test/providers/fixtures/kiro_cli_7501_3_14_0_v2_turns.txt).
"""

from test.providers.kiro_7501_replay import input_points, load_stream
from test.providers.test_kiro_cli_working_report import (
    ECHO,
    ERROR_TEXT,
    PERMISSION_DIALOG,
    PLACEHOLDER,
    THINKING,
    provider,
    report,
)
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus

REPLY = "\x1b[2K\x1b[0m\u2022 READY\r\n"
FOOTER = "\x1b[2K\x1b[2mturn 0.11 credits \u00b7 session 0.11 credits \u00b7 1s\x1b[0m\r\n"
TURN = PLACEHOLDER + report("working") + ECHO + THINKING + REPLY + FOOTER


def child(state: str, child_id: str = "crew-1") -> str:
    """A report kiro-cli sends for one of its children: it carries ``id`` and ``title``."""
    return f"\x1b]7501;state={state}:id={child_id}:title=Y3JldyBtZW1iZXI=:app=kiro-cli\x07"


@patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
class TestTurnEndReport:
    def test_done_then_placeholder_is_completed(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(TURN + report("done") + PLACEHOLDER) == TerminalStatus.COMPLETED

    def test_done_before_the_placeholder_is_processing(self, mock_backend):
        """The reply and footer are drawn, then the report, then the placeholder; the frame is
        complete only with the placeholder."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(TURN + report("done")) == TerminalStatus.PROCESSING

    def test_error_then_placeholder_is_error(self, mock_backend):
        """The error text of the captured 3.14.0 error turn is not in ERROR_INDICATORS; the report
        is the only sign that the turn failed."""
        p = provider(mock_backend, pane_command="kiro-cli")
        failed = "\x1b[2K\u2022 The model 'x' is not available.\r\n"
        buffer = PLACEHOLDER + report("working") + ECHO + THINKING + failed + report("error")
        assert p.get_status(buffer) == TerminalStatus.PROCESSING
        assert p.get_status(buffer + PLACEHOLDER) == TerminalStatus.ERROR

    def test_idle_after_working_is_idle(self, mock_backend):
        """A turn cancelled with Esc or Ctrl+C: Kiro reports idle, not done."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(TURN + report("idle") + PLACEHOLDER) == TerminalStatus.IDLE

    def test_idle_report_after_a_finished_turn_is_idle(self, mock_backend):
        """Pins with a different reason: the screen of a finished turn is still there, but Kiro's
        last report says idle, so the old box no longer reads COMPLETED."""
        p = provider(mock_backend, pane_command="kiro-cli")
        finished = TURN + report("done") + PLACEHOLDER
        assert p.get_status(finished + report("idle") + PLACEHOLDER) == TerminalStatus.IDLE

    def test_error_text_still_wins_over_a_done_report(self, mock_backend):
        """ERROR_INDICATORS stay ahead of the report rule."""
        p = provider(mock_backend, pane_command="kiro-cli")
        buffer = TURN + ERROR_TEXT + report("done") + PLACEHOLDER
        assert p.get_status(buffer) == TerminalStatus.ERROR

    def test_done_report_from_another_app_is_ignored(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        other = "\x1b]7501;state=done:app=omp\x07"
        assert p.get_status(TURN + other + PLACEHOLDER) != TerminalStatus.COMPLETED

    def test_split_report_counts_as_absent(self, mock_backend):
        """A report cut before its BEL does not match; the previous report stays in force."""
        p = provider(mock_backend, pane_command="kiro-cli")
        partial = report("done")[:-1]
        assert p.get_status(TURN + partial) == TerminalStatus.PROCESSING

    def test_pane_back_at_the_shell_is_left_to_the_exit_check(self, mock_backend):
        """After /quit Kiro sends no clear when its last report was done. The pane is the shell
        again, and the report rule does not read the old turn as COMPLETED."""
        p = provider(mock_backend, pane_command="zsh")
        buffer = TURN + report("done") + PLACEHOLDER + "Session ended.\r\n% "
        assert p.get_status(buffer) != TerminalStatus.COMPLETED


@patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
class TestChildReports:
    """kiro-cli 3.x reports each child it runs (crew members, sub-agents) with ``id=``."""

    def test_child_done_does_not_end_the_session_turn(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(TURN + child("done")) == TerminalStatus.PROCESSING

    def test_child_blocked_does_not_wait(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        buffer = TURN + child("blocked:kind=permission")
        assert p.get_status(buffer) == TerminalStatus.PROCESSING

    def test_child_clear_does_not_hide_the_session_done(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        buffer = TURN + report("done") + PLACEHOLDER + child("clear")
        assert p.get_status(buffer) == TerminalStatus.COMPLETED


@patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
class TestQuestion:
    """``state=blocked:kind=question``: the agent waits for the answer to its own question."""

    def test_question_is_waiting(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        buffer = TURN + report("blocked:kind=question")
        assert p.get_status(buffer) == TerminalStatus.WAITING_USER_ANSWER

    def test_answered_question_resumes(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        buffer = TURN + report("blocked:kind=question") + report("working") + THINKING
        assert p.get_status(buffer) == TerminalStatus.PROCESSING

    def test_unknown_blocked_kind_does_not_wait(self, mock_backend):
        """Pins: only the kinds kiro-cli sends today wait; any other kind reads as on main."""
        p = provider(mock_backend, pane_command="kiro-cli")
        buffer = TURN + report("blocked:kind=other")
        assert p.get_status(buffer) != TerminalStatus.WAITING_USER_ANSWER

    def test_permission_dialog_still_waits(self, mock_backend):
        """Pins: the permission report reads as on main (#1426)."""
        p = provider(mock_backend, pane_command="kiro-cli")
        buffer = TURN + report("blocked:kind=permission") + PERMISSION_DIALOG
        assert p.get_status(buffer) == TerminalStatus.WAITING_USER_ANSWER


@patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s,
        lambda s: s.replace("credits", "kredits"),
        lambda s: s.replace("turn", "trn").replace("session", "sesh"),
    ],
    ids=["as-captured", "credits-word-changed", "turn-and-session-words-changed"],
)
def test_real_turn_is_completed_whatever_the_footer_says(mock_backend, edit):
    """A real kiro-cli 3.14.0 first turn, from the message sent to the next message, with the footer
    words edited. The report decides, so a new footer wording no longer leaves the turn IDLE."""
    stream = load_stream("3_14_0_v2_turns")
    first, second = input_points(stream, ("Reply with exactly", "Run the shell command"))
    p = provider(mock_backend, pane_command="kiro-cli")
    assert p.get_status(edit(stream[first:second])) == TerminalStatus.COMPLETED
