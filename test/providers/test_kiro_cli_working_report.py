"""A Kiro seat is working while Kiro's own last report says so.

Kiro draws the "ask a question or describe a task" placeholder in its prompt row while a pasted
message waits there, and it emits ``state=working`` when it takes the message. The words "Thinking..."
and "Kiro is working" are drawn only later, in the same redraw. Between the report and those words
``get_status`` found no processing text, saw the placeholder and returned IDLE. The status monitor then
latched IDLE, because the arm set by the input was already used up by the first PROCESSING reading, and
a task handoff ended while the seat was still working.

Most buffers below are built by hand from the control sequences the rule reads. The cut-at-every-
character tests use a real capture, test/providers/fixtures/kiro_cli_7501_working.txt, loaded like the
other kiro_cli_7501_*.txt fixtures.

A test whose docstring says "Pins" passes without the fix too. It guards behaviour the fix must not
change, not the bug.
"""

from test.providers.test_kiro_cli_7501_traces import load_cuts
from typing import Optional
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.kiro_cli import ERROR_INDICATORS, KiroCliProvider

PROFILE = "developer"

PLACEHOLDER = (
    "\x1b[2K\x1b[39m\u203a  \x1b[7m\x1b[0mask a question or describe a task \u21b5\x1b[39m\r\n"
)
PASTE_BOX = "\x1b[2K\x1b[39m\u203a \x1b[7m 3 lines \u25b8 \x1b[0m Press Tab to expand\r\n"
ECHO = "\x1b[2K\x1b[48;2;38;38;38m  the task\x1b[0m\r\n"
THINKING = "\x1b[2K\x1b[0m\u2022 Thinking... (esc to cancel)\r\n"
SELECTOR_FOOTER = "esc to cancel \u00b7 \u2191\u2193 to navigate \u00b7 \u21b5 to select\r\n"
SELECTOR = "\u276f Yes\r\n" + SELECTOR_FOOTER
PERMISSION_DIALOG = (
    "\x1b[38;2;238;238;238m" + "\u2500" * 40 + "\x1b[39m\r\n"
    " shell requires approval\r\n"
    " \u276f Yes, single permission\r\n"
    "   Trust, always allow in this session\r\n"
    "   No (Tab to edit)\r\n"
    "\x1b[38;2;238;238;238m" + "\u2500" * 40 + "\x1b[39m\r\n"
    " esc to close \u00b7 \u2191\u2193 to navigate \u00b7 \u21b5 to select\r\n"
)
ERROR_TEXT = f"\x1b[2K\x1b[31m{ERROR_INDICATORS[0]}\x1b[39m\r\n"


def report(state: str, app: str = "kiro-cli") -> str:
    return f"\x1b]7501;state={state}:app={app}\x07"


# The window the bug lived in: the placeholder is drawn, Kiro has reported working, the redraw
# that names the work has not arrived yet.
BEFORE_WORDS = PLACEHOLDER + PASTE_BOX + report("working") + ECHO


def provider(mock_backend=None, pane_command: Optional[str] = None) -> KiroCliProvider:
    """A provider as the status monitor sees it (see test_kiro_cli_7501_traces.provider)."""
    p = KiroCliProvider("working-report", "cao-working-report", "window-0", PROFILE)
    if mock_backend is not None:
        mock_backend.return_value.get_pane_current_command.return_value = pane_command
        p.shell_baseline = "zsh"
        p._initialized = True
    return p


@patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
class TestWorkingReport:
    def test_working_report_after_placeholder_is_processing(self, mock_backend):
        """The failing case: no processing words yet, the placeholder is above the report."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS) == TerminalStatus.PROCESSING

    def test_working_report_alone_is_processing_without_a_backend(self, mock_backend):
        """A provider that has not finished initializing has no shell baseline to compare."""
        assert provider().get_status(BEFORE_WORDS) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize("state", ["idle", "clear"])
    def test_later_report_ends_the_rule(self, mock_backend, state):
        """Pins: a later idle or clear report leaves the buffer IDLE, as on main."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + report(state)) == TerminalStatus.IDLE

    def test_later_done_report_waits_for_the_placeholder(self, mock_backend):
        """A done report ends the working rule, but the turn is finished only once Kiro has drawn
        its placeholder after the report (#1827). Before that the frame is still being drawn."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + report("done")) == TerminalStatus.PROCESSING
        assert p.get_status(BEFORE_WORDS + report("done") + PLACEHOLDER) == TerminalStatus.COMPLETED

    def test_later_report_wins_over_an_earlier_working_report(self, mock_backend):
        """Pins: one report may carry several fields; the parser keeps the last value of state."""
        p = provider(mock_backend, pane_command="kiro-cli")
        both = PLACEHOLDER + "\x1b]7501;state=working:state=idle:app=kiro-cli\x07"
        assert p.get_status(both) == TerminalStatus.IDLE

    def test_placeholder_drawn_after_the_report_ends_the_rule(self, mock_backend):
        """Pins: a placeholder drawn after the working report reads IDLE, as on main."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + PLACEHOLDER) == TerminalStatus.IDLE

    def test_legacy_prompt_drawn_after_the_report_ends_the_rule(self, mock_backend):
        """Pins: a legacy prompt drawn after the working report reads IDLE, as on main."""
        p = provider(mock_backend, pane_command="kiro-cli")
        legacy = f"\x1b[38;5;13m[{PROFILE}] > \x1b[0m"
        assert p.get_status(BEFORE_WORDS + legacy) == TerminalStatus.IDLE

    def test_exited_to_the_shell_is_not_processing(self, mock_backend):
        """Pins: Kiro died mid-turn, its last report says working, the pane shows the shell. This
        buffer has no "Thinking..." in it; with that text drawn, the existing check for it reads
        PROCESSING whatever the pane shows, on main as well."""
        p = provider(mock_backend, pane_command="zsh")
        assert p.get_status(BEFORE_WORDS) == TerminalStatus.IDLE

    def test_report_from_another_app_is_ignored(self, mock_backend):
        """Pins: only a report from kiro-cli counts; another app's report leaves the buffer IDLE."""
        p = provider(mock_backend, pane_command="kiro-cli")
        other = PLACEHOLDER + PASTE_BOX + report("working", app="other-tool") + ECHO
        assert p.get_status(other) == TerminalStatus.IDLE

    def test_processing_words_still_decide_when_they_arrive(self, mock_backend):
        """Pins: "Thinking..." after the report reads PROCESSING, as on main."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + THINKING) == TerminalStatus.PROCESSING

    def test_blocked_report_after_working_still_waits(self, mock_backend):
        """Pins: the new rule must not outrank the permission rule; the last report decides."""
        p = provider(mock_backend, pane_command="kiro-cli")
        blocked = report("blocked:kind=permission")
        assert p.get_status(BEFORE_WORDS + blocked) == TerminalStatus.WAITING_USER_ANSWER

    def test_error_text_after_the_report_still_reads_error(self, mock_backend):
        """Pins main's ERROR for this buffer. A rule that ran before the error check read PROCESSING."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + ERROR_TEXT) == TerminalStatus.ERROR

    def test_selector_after_the_report_still_waits(self, mock_backend):
        """Pins main's WAITING_USER_ANSWER for a selector (cursor and footer) drawn after the working
        report. A rule that ran before the selector check read PROCESSING."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + SELECTOR) == TerminalStatus.WAITING_USER_ANSWER

    def test_permission_dialog_after_the_report_reads_as_on_main(self, mock_backend):
        """A permission dialog drawn after the working report, with no blocked report, reads IDLE on
        main: its permission check is skipped once the last report says working, and the placeholder
        above the dialog rules out the no-prompt checks. Pins that result: the new rule leaves an
        open dialog as it was rather than turning it into PROCESSING."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + PERMISSION_DIALOG) == TerminalStatus.IDLE

    def test_blocked_report_after_the_dialog_still_waits(self, mock_backend):
        """Pins: a dialog followed by a blocked report is WAITING_USER_ANSWER, as on main."""
        p = provider(mock_backend, pane_command="kiro-cli")
        blocked = report("blocked:kind=permission")
        assert (
            p.get_status(BEFORE_WORDS + PERMISSION_DIALOG + blocked)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_error_text_with_processing_words_still_reads_processing(self, mock_backend):
        """Pins: "Thinking..." drawn after the error outranks it, with or without the new rule."""
        p = provider(mock_backend, pane_command="kiro-cli")
        assert p.get_status(BEFORE_WORDS + ERROR_TEXT + THINKING) == TerminalStatus.PROCESSING


# --- the real capture ------------------------------------------------------------------------------

CUTS = load_cuts("working")
BEFORE_REPORT = CUTS["a"]
WORKING_REPORT = CUTS["w"]
AFTER_REPORT = CUTS["e"]
WHOLE_TURN = BEFORE_REPORT + WORKING_REPORT + AFTER_REPORT + CUTS["t"] + CUTS["d"]
FIRST_PLACEHOLDER_END = BEFORE_REPORT.index("ask a question or describe a task") + len(
    "ask a question or describe a task"
)
FIRST_THINKING_END = len(BEFORE_REPORT + WORKING_REPORT + AFTER_REPORT) + len("Thinking...")


def test_capture_holds_what_the_tests_rely_on():
    """Pins (guards the fixture itself): the order of the placeholder, the report and the first processing words."""
    assert BEFORE_REPORT.startswith(report("idle"))
    assert "Press Tab to expand" in BEFORE_REPORT
    assert WORKING_REPORT == report("working")
    assert "Thinking..." not in BEFORE_REPORT + WORKING_REPORT + AFTER_REPORT
    assert "Kiro is working" not in BEFORE_REPORT + WORKING_REPORT + AFTER_REPORT
    assert "Thinking..." in CUTS["t"]
    assert CUTS["d"].startswith(report("done"))
    assert "ask a question or describe a task" in CUTS["d"]


@patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
class TestRealCapture:
    def test_idle_until_the_report_has_arrived_then_processing(self, mock_backend):
        """Cut at every character from the first placeholder to the first "Thinking...".

        Before the working report has fully arrived the placeholder is all there is, so IDLE is
        right. From the last byte of the report on, Kiro says it is working. Without the fix this
        stays IDLE until "Thinking..." is drawn.
        """
        p = provider(mock_backend, pane_command="kiro-cli")
        report_done = len(BEFORE_REPORT) + len(WORKING_REPORT)
        wrong = []
        for cut in range(FIRST_PLACEHOLDER_END, FIRST_THINKING_END + 1):
            status = p.get_status(WHOLE_TURN[:cut])
            expected = TerminalStatus.IDLE if cut < report_done else TerminalStatus.PROCESSING
            if status != expected:
                wrong.append((cut, status.value, expected.value))
        assert wrong == []

    def test_second_turn_working_report_turns_completed_into_processing(self, mock_backend):
        """Two turns of the capture, joined, cut between the second turn's working report and its
        "Thinking...".

        The first turn's finished frame is still in the buffer, so without the second working
        report this buffer reads ready: the idle report Kiro sends as the next message is pasted,
        and the placeholder after it (IDLE since #1827; before that, COMPLETED from the first
        turn's response box). The report turns that reading into PROCESSING at every cut. A
        working rule moved after the ready checks would leave it ready, and a handoff to a reused
        seat would end in this gap.
        """
        p = provider(mock_backend, pane_command="kiro-cli")
        second_turn_start = WHOLE_TURN + BEFORE_REPORT
        assert p.get_status(second_turn_start + AFTER_REPORT) == TerminalStatus.IDLE
        report_end = len(second_turn_start) + len(WORKING_REPORT)
        second_turn = second_turn_start + WORKING_REPORT + AFTER_REPORT
        wrong = []
        for cut in range(report_end, len(second_turn) + 1):
            status = p.get_status(second_turn[:cut])
            if status != TerminalStatus.PROCESSING:
                wrong.append((cut, status.value))
        assert wrong == []

    def test_processing_to_the_end_of_the_turn_then_completed(self, mock_backend):
        """Pins: from "Thinking..." to the answer it is PROCESSING, and the finished turn is
        COMPLETED. Both hold on main."""
        p = provider(mock_backend, pane_command="kiro-cli")
        answer_end = len(WHOLE_TURN) - len(CUTS["d"])
        for cut in range(FIRST_THINKING_END, answer_end + 1, 7):
            assert p.get_status(WHOLE_TURN[:cut]) == TerminalStatus.PROCESSING, cut
        assert p.get_status(WHOLE_TURN) == TerminalStatus.COMPLETED
