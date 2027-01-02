"""KiroCliProvider remembers Kiro's latest OSC 7501 report across chunks (#1827).

The status monitor's rolling buffer keeps the last ``state_buffer_max`` bytes, and a full-screen
redraw (tmux attach or resize) can push Kiro's last report out of it. Kiro sends each report once
(it repeats one only on SIGCONT), so ``get_status`` would fall back to the screen-text rules, which
read a finished kiro-cli 3.14.0 turn as IDLE. ``record_status_chunk`` keeps the latest report; it
counts only when it came after the last input, and it is forgotten on a ``clear`` report, on a new
launch and when the pane is back at the shell.

The turn is the real kiro-cli 3.14.0 first turn in test/providers/fixtures/kiro_cli_7501_3_14_0_v2_turns.txt.
"""

import asyncio
from test.providers.kiro_7501_replay import STATE_BUFFER_MAX, input_points, load_stream
from test.providers.test_kiro_cli_working_report import PLACEHOLDER, provider, report
from unittest.mock import AsyncMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.kiro_cli import _PROGRAM_STATUS_PATTERN

STREAM = load_stream("3_14_0_v2_turns")
FIRST, SECOND = input_points(STREAM, ("Reply with exactly", "Run the shell command"))
# The first turn, from the message sent to just before the next one: working, the reply, done,
# the placeholder.
TURN = STREAM[FIRST:SECOND]
# The finished screen drawn again with no report, as tmux attach or resize makes Kiro do, repeated
# until the redraws alone fill the rolling buffer.
REDRAW = _PROGRAM_STATUS_PATTERN.sub("", TURN[TURN.index(report("done")) :])
FLOOD = REDRAW * (STATE_BUFFER_MAX // len(REDRAW) + 2)


class Feed:
    """Feed chunks the way the status monitor does: record each, then read the cropped buffer."""

    def __init__(self, p):
        self.p = p
        self.buffer = ""

    def send(self):
        """CAO sends a message: mark the input, then clear the rolling buffer."""
        self.p.mark_input_received()
        self.buffer = ""

    def chunk(self, data: str, size: int = 256) -> None:
        for start in range(0, len(data), size):
            piece = data[start : start + size]
            self.p.record_status_chunk(piece, 0)
            self.buffer = (self.buffer + piece)[-STATE_BUFFER_MAX:]

    def status(self) -> TerminalStatus:
        self.p._exit_checked_at = None
        return self.p.get_status(self.buffer)


def finished_then_flooded(p) -> Feed:
    feed = Feed(p)
    feed.send()
    feed.chunk(TURN)
    feed.chunk(FLOOD)
    return feed


def test_redraws_push_the_report_out_of_the_buffer():
    """Pins (guards the setup): after the flood the buffer holds no report but does hold the
    placeholder, and without memory the screen rules read the finished 3.14.0 turn as IDLE."""
    feed = Feed(provider())
    feed.chunk(TURN + FLOOD)
    assert "\x1b]7501;" not in feed.buffer
    assert "describe a task" in feed.buffer
    assert provider().get_status(feed.buffer) == TerminalStatus.IDLE


@patch("cli_agent_orchestrator.providers.kiro_cli.get_backend")
class TestReportMemory:
    def test_remembered_done_reads_completed(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        assert finished_then_flooded(p).status() == TerminalStatus.COMPLETED

    def test_remembered_error_reads_error(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = Feed(p)
        feed.send()
        feed.chunk(TURN.replace(report("done"), report("error")))
        feed.chunk(FLOOD)
        assert feed.status() == TerminalStatus.ERROR

    def test_done_from_before_the_last_input_is_not_used(self, mock_backend):
        """The next message is sent and Kiro has not reported on it yet: the old done is the
        previous turn's, and the buffer (cleared at the send) reads as the screen says."""
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = finished_then_flooded(p)
        feed.send()
        feed.chunk(PLACEHOLDER)
        assert feed.status() != TerminalStatus.COMPLETED

    def test_a_later_report_replaces_the_remembered_one(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = finished_then_flooded(p)
        feed.send()
        feed.chunk(report("working") + FLOOD)
        assert p._kiro_report is not None and p._kiro_report[1]["state"] == "working"
        assert feed.status() != TerminalStatus.COMPLETED

    def test_remembered_working_is_left_to_the_screen(self, mock_backend):
        """Pins: a remembered working report does not hold the terminal busy; the screen decides."""
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = Feed(p)
        feed.send()
        feed.chunk(report("working") + FLOOD)
        assert feed.status() == provider().get_status(feed.buffer)

    def test_clear_report_forgets(self, mock_backend):
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = Feed(p)
        feed.send()
        feed.chunk(TURN + report("clear") + FLOOD)
        assert p._kiro_report is None
        assert feed.status() != TerminalStatus.COMPLETED

    def test_pane_back_at_the_shell_forgets(self, mock_backend):
        """Kiro crashed or exited after a done report and sent no clear."""
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = finished_then_flooded(p)
        mock_backend.return_value.get_pane_current_command.return_value = "zsh"
        assert feed.status() != TerminalStatus.COMPLETED
        assert p._kiro_report is None
        mock_backend.return_value.get_pane_current_command.return_value = "kiro-cli"
        assert feed.status() != TerminalStatus.COMPLETED

    @pytest.mark.parametrize("cut", range(1, len(report("done"))))
    def test_report_split_across_reads(self, mock_backend, cut):
        """A report cut at any byte across two FIFO reads is remembered once it is complete."""
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = Feed(p)
        feed.send()
        done_at = TURN.index(report("done")) + cut
        feed.chunk(TURN[:done_at], size=len(TURN))
        assert p._kiro_report is not None and p._kiro_report[1]["state"] == "working"
        feed.chunk(TURN[done_at:], size=len(TURN))
        feed.chunk(FLOOD)
        assert feed.status() == TerminalStatus.COMPLETED

    @pytest.mark.parametrize(
        "foreign",
        [
            "\x1b]7501;state=done:id=crew-1:title=eA==:app=kiro-cli\x07",
            "\x1b]7501;state=done:app=omp\x07",
            "\x1b]7501;app=kiro-cli\x07",
        ],
        ids=["child", "other-app", "no-state"],
    )
    def test_reports_that_are_not_the_session_are_not_remembered(self, mock_backend, foreign):
        p = provider(mock_backend, pane_command="kiro-cli")
        feed = Feed(p)
        feed.send()
        feed.chunk(report("working") + foreign + FLOOD)
        assert p._kiro_report is not None and p._kiro_report[1]["state"] == "working"


def test_initialize_forgets_the_report_of_an_earlier_launch():
    """A relaunch in the same pane starts with no report, even when the old kiro-cli sent no clear."""
    p = provider()
    p.record_status_chunk(report("done"), 0)
    assert p._kiro_report is not None
    no_shell = AsyncMock(return_value=False)
    with patch("cli_agent_orchestrator.providers.kiro_cli.wait_for_shell", no_shell):
        with pytest.raises(TimeoutError):
            asyncio.run(p.initialize())
    assert p._kiro_report is None


def test_carry_is_bounded():
    """An OSC sequence that never ends keeps at most a bounded tail for the next read."""
    p = provider()
    p.record_status_chunk("\x1b]7501;" + "x" * 100_000, 0)
    assert 0 < len(p._osc_carry) <= 4096
