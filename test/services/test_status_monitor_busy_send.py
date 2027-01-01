"""A turn end read just after a send to a busy terminal is not the new message's (#2140).

A message sent while a turn runs can meet that turn's end: the agent wrote it before the paste
arrived, and CAO reads it after it marked the new input. The monitor took it as the new
message's COMPLETED, which used up the PROCESSING arm, so the new turn's PROCESSING was refused
and the terminal read COMPLETED, with the old turn's stamp, for the whole new turn.

The provider tests drive the real ``dispatch_input``, the real ``StatusMonitor`` and the real
providers over a mocked pane. The old turn's end is fed from inside ``send_keys``, after the
pre-write hook took the dispatch boundary. A fake clock stands for the submit delay and the
settle window, and ``_Loop`` runs the timers on it where nobody polls.

Two rules. While no new turn was seen, a held end is applied within a bounded time, whatever happens
during the hold. Once PROCESSING was read after the Enter, the held end is history: only a read that
shows ready can end the new turn.
"""

from __future__ import annotations

import asyncio
import threading
import time as real_time
from pathlib import Path
from typing import Any, Callable, List, NamedTuple
from unittest.mock import MagicMock, patch

import pyte
import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.codex import CodexProvider
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider
from cli_agent_orchestrator.providers.omp import OmpProvider
from cli_agent_orchestrator.providers.vibe_cli import VibeCliProvider
from cli_agent_orchestrator.services import status_monitor as sm_module
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.status_monitor import (
    TURN_END_SETTLE_S,
    StatusMonitor,
)

FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures"
TID = "abcd1234"
PROCESSING = TerminalStatus.PROCESSING
COMPLETED = TerminalStatus.COMPLETED
IDLE = TerminalStatus.IDLE
UNKNOWN = TerminalStatus.UNKNOWN
# When a held end is applied at the latest, counted from the end or the Enter.
SETTLED = 4.5  # the window, 1 s of retries, and the Enter 1 s after the pane write


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class _Timer:
    def __init__(self, when: float, callback, args) -> None:
        self.when, self.callback, self.args, self.cancelled = when, callback, args, False

    def cancel(self) -> None:
        self.cancelled = True


class _Loop:
    """The server loop on the fake clock: timers fire in ``run_for``, tasks run at once."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.timers: List[_Timer] = []

    def call_soon_threadsafe(self, callback, *args) -> None:
        callback(*args)

    def call_later(self, delay: float, callback, *args) -> _Timer:
        self.timers.append(_Timer(self.clock.now + delay, callback, args))
        return self.timers[-1]

    def create_task(self, coro) -> MagicMock:
        async def run() -> None:
            await coro

        asyncio.run(run())
        return MagicMock()

    def live(self) -> List[_Timer]:
        self.timers = [t for t in self.timers if not t.cancelled]
        return self.timers

    def run_for(self, seconds: float) -> None:
        end = self.clock.now + seconds
        while due := [t for t in self.live() if t.when <= end]:
            timer = min(due, key=lambda t: t.when)
            self.timers.remove(timer)
            self.clock.now = max(self.clock.now, timer.when)
            timer.callback(*timer.args)
        self.clock.now = end


class Turns(NamedTuple):
    """The output of two turns: turn 1 up to its end, its end, turn 2's work, turn 2's end."""

    provider: object
    busy: List[str]
    old_end: List[str]
    work: List[str]
    end: List[str]


def _raw(name: str) -> str:
    return (FIXTURES / name).read_bytes().decode("utf-8")


def _cut(text: str, size: int = 512) -> List[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def _screen(rows: List[str]) -> str:
    return "\x1b[2J\x1b[H" + "\r\n".join(rows)


def _kiro() -> Turns:
    # Trimmed from a kiro-cli 3.14.0 recording: the frames of a turn, without the spinner ones.
    report = "\x1b]7501;state={}:app=kiro-cli\x07"
    working = (
        "\x1b[26;1HThinking... (esc to cancel)"
        "\x1b[44;3H Kiro is working · 0s · Type to steer · Ctrl+S to queue\x1b[K"
    )
    end = (
        "\x1b[22;3Hturn 0.10 credits · session 0.10 credits · 1s\x1b[44;3H"
        + report.format("done")
        + "\x1b[44;4Hask a question or describe a task ↵\x1b[K"
    )
    start = "\x1b[44;3Hsecond message" + report.format("working") + working
    provider = KiroCliProvider(TID, "s", "w", "developer")
    return Turns(provider, [report.format("working") + working], [end], [start, working], [end])


def _vibe() -> Turns:
    stream = _raw("vibe_two_turns_hook_retry.raw.txt")
    working, done = (f"\x1b]7501;state={s}:app=vibe" for s in ("working", "done"))
    start_1 = stream.index(working)
    end_1 = stream.index(done)
    start_2 = stream.index(working, end_1)
    end_2 = stream.index(done, start_2)
    provider = VibeCliProvider(TID, "s", "w", "developer")
    provider._log_seeded = True
    return Turns(
        provider,
        _cut(stream[start_1:end_1]),
        _cut(stream[end_1:start_2]),
        _cut(stream[start_2:end_2], 8192),
        _cut(stream[end_2:]),
    )


def _omp() -> Turns:
    # One recorded turn, played twice. The late read starts at one of its last spinner rows,
    # which is what makes OMP count the old turn as this message's.
    stream = _raw("omp18_tool_turn.raw.txt")
    start = stream.index("Use the bash tool to run exactly") - 150
    end = stream.index("\x1b]7501;state=done:app=omp")
    late = end - 4000
    return Turns(
        OmpProvider(TID, "s", "w", "developer"),
        _cut(stream[start:late]),
        _cut(stream[late:]),
        _cut(stream[start:end], 4096),
        [stream[end:]],
    )


def _claude() -> Turns:
    busy = _raw("claude_code_865_stop_hooks_spinner.txt").split("\n")
    ended = _raw("claude_code_865_turn_ended.txt").split("\n")
    box = max(i for i, row in enumerate(ended) if row.startswith("❯")) - 1
    above, below = ended[:box] + ["❯ second message", ""], ended[box:]
    return Turns(
        ClaudeCodeProvider(TID, "s", "w", "developer"),
        [_screen(busy)],
        [_screen(ended)],
        [_screen(above + [f"✶ Frosting… ({n}s · ↓ 7{n} tokens)", ""] + below) for n in (1, 2)],
        [_screen(above + ["● reply", "", "✻ Baked for 9s · done 12:28 PM", ""] + below)],
    )


def _codex() -> Turns:
    provider = CodexProvider(TID, "s", "w", "developer")
    provider._codex_version = (0, 169, 0)
    provider._ends_turns_with_footer = True
    below = ["› Ask Codex to do anything", "  gpt-6 max · /tmp/project    ⚠ 1 warning · f2 to view"]
    first = ["› first message", "• first reply"]
    ended = first + ["  Worked for 2s • 4:19 PM"]
    second = ended + ["› second message"]
    return Turns(
        provider,
        [_screen(first + ["• Working (2s • esc to interrupt)"] + below)],
        [_screen(ended + below)],
        [_screen(second + [f"• Working ({n}s • esc to interrupt)"] + below) for n in (1, 2)],
        [_screen(second + ["• second reply", "  Worked for 9s • 4:20 PM"] + below)],
    )


class _Bench:
    """The monitor and ``dispatch_input`` with everything around them mocked."""

    def __init__(self, provider, loop: Any = None, *, timers: bool = False) -> None:
        self.provider = provider
        self.clock = _Clock()
        self.loop = _Loop(self.clock)  # used with ``timers``
        self.published: List[str] = []
        self.backend = MagicMock()
        self.backend.supports_event_inbox.return_value = False
        self.backend.get_native_status.return_value = None
        self.backend.get_pane_current_command.return_value = "agent"
        self.backend.get_history.return_value = ""
        self.monitor = StatusMonitor()
        self.monitor._loop = self.loop if timers else loop
        provider._initialized = True
        provider.shell_baseline = "zsh"
        metadata = {"tmux_session": "s", "tmux_window": "w", "provider": "p"}
        registry = "cli_agent_orchestrator.backends.registry.get_backend"
        self.patches = [
            patch.object(sm_module.provider_manager, "get_provider", return_value=provider),
            patch.object(sm_module, "_queue_status_transition", return_value=None),
            patch.object(
                sm_module, "get_server_settings", return_value={"state_buffer_max": 32768}
            ),
            patch.object(sm_module.bus, "publish", side_effect=self._publish),
            patch(registry, return_value=self.backend),
            patch.object(terminal_service, "get_backend", return_value=self.backend),
            patch.object(terminal_service, "status_monitor", self.monitor),
            patch.object(terminal_service, "get_terminal_metadata", return_value=metadata),
            patch.object(terminal_service, "terminal_input_refusal", return_value=None),
            patch.object(terminal_service, "inject_memory_context", side_effect=lambda m, *_: m),
            patch.object(terminal_service, "_refuse_if_provider_gone"),
            patch.object(terminal_service, "update_last_active"),
        ]
        if loop is None:
            self.patches.append(patch.object(sm_module, "time", self.clock))
        module = type(provider).__module__
        if module != __name__:
            self.patches.append(patch(f"{module}.get_backend", return_value=self.backend))

    def _publish(self, topic: str, data: dict) -> None:
        self.published.append(data["status"])

    def __enter__(self) -> "_Bench":
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc) -> None:
        for p in reversed(self.patches):
            p.stop()

    def feed(self, chunks: List[str]) -> List[TerminalStatus]:
        """Feed the chunks; return the status a poller reads after each."""
        statuses = []
        for chunk in chunks:
            self.monitor._process_chunk(TID, chunk)
            statuses.append(self.status())
        return statuses

    def status(self) -> TerminalStatus:
        return self.monitor.get_status(TID)

    def stamp(self) -> int:
        generation = self.monitor.status_observation(TID).output_generation
        assert generation is not None
        return generation

    def send(self, text: str, while_typing: Callable[[], object] = lambda: None) -> int:
        """``dispatch_input``; ``while_typing`` runs between the pane write and the Enter."""

        def send_keys(
            *_args, submit_delay: float, enter_count: int, pre_write_hook, **_kwargs
        ) -> None:
            pre_write_hook()
            while_typing()
            self.clock.now += submit_delay + 0.5 * (enter_count - 1)  # as the backends do

        self.backend.send_keys.side_effect = send_keys
        return terminal_service.dispatch_input(TID, text)


ALL = pytest.mark.parametrize(
    "turns", [_kiro, _vibe, _omp, _claude, _codex], ids=lambda f: f.__name__.strip("_")
)
# OMP itself reads PROCESSING after a third message until its next turn ends: see
# ``test_omp_stays_processing_after_a_third_message_until_that_turn_ends``.
ALL_BUT_OMP = pytest.mark.parametrize(
    "turns", [_kiro, _vibe, _claude, _codex], ids=lambda f: f.__name__.strip("_")
)


def _run_first_turn(bench: _Bench, case: Turns) -> None:
    bench.send("first message", lambda: bench.feed(case.busy))
    bench.loop.run_for(0.5)
    assert bench.monitor.cached_status(TID) == PROCESSING, "premise: turn 1 runs"


@ALL
def test_the_old_turns_end_is_not_the_new_messages_completion(turns):
    case = turns()
    with _Bench(case.provider) as bench:
        bench.send("first message", lambda: bench.feed(case.busy))
        assert bench.status() == PROCESSING, "premise: turn 1 runs"
        bench.published.clear()

        seen: List[TerminalStatus] = []
        boundary = bench.send("second message", lambda: seen.extend(bench.feed(case.old_end)))
        seen += bench.feed(case.work)
        assert set(seen) == {PROCESSING}
        bench.clock.now += 60.0
        assert bench.status() == PROCESSING, "still working long after the settle window"
        before_end = bench.monitor.output_generation(TID)

        # The new turn's own end counts at once: nothing moves the clock here.
        assert bench.feed(case.end)[-1] == COMPLETED
        assert bench.stamp() > before_end >= boundary
        assert bench.published == ["completed"]


@ALL
def test_one_end_after_a_queued_message_still_completes_it_once(turns):
    """The message joined the running turn (measured on kiro-cli 3.14.0): one end, no new turn."""
    case = turns()
    with _Bench(case.provider) as bench:
        bench.send("first message", lambda: bench.feed(case.busy))
        bench.published.clear()
        boundary = bench.send("second message")
        assert bench.feed(case.old_end)[-1] == PROCESSING
        bench.clock.now += TURN_END_SETTLE_S + 0.1
        assert bench.status() == COMPLETED
        assert bench.stamp() > boundary
        assert bench.monitor.started_on_last_input(TID) is True
        bench.clock.now += 60.0
        assert bench.status() == COMPLETED
        assert bench.published == ["completed"]


# ---------------------------------------------------------------------------
# The rule itself, with a provider that reads its status from the last word it was sent.
# ---------------------------------------------------------------------------


class _WordProvider:
    paste_enter_count = 1
    paste_submit_delay = 1.0
    supports_screen_detection = False
    assume_processing_on_dispatch = False
    blocks_orchestrated_input_while_waiting_user_answer = False

    def get_status(self, buffer: str) -> TerminalStatus:
        words = buffer.split()
        return TerminalStatus(words[-1]) if words else TerminalStatus.UNKNOWN

    def notify_status_buffer_reset(self, epoch: int) -> None: ...

    def mark_input_received(self) -> None: ...

    def record_dispatched_message(self, message: str) -> None: ...


class _ScreenProvider(_WordProvider):
    """Read from the screen. Its raw buffer says nothing about the status."""

    supports_screen_detection = True
    status_recheck_uses_screen = True

    def get_status(self, buffer: str) -> TerminalStatus:
        return IDLE

    def get_status_from_screen(self, lines: List[str]) -> TerminalStatus:
        return super().get_status(" ".join(lines))


def _busy_bench(provider: Any = None, *, timers: bool = False) -> _Bench:
    """A bench for the rule tests; ``_start_turn`` makes its terminal run turn 1."""
    return _Bench(provider or _WordProvider(), timers=timers)


def _start_turn(bench: _Bench) -> None:
    bench.send("first message", lambda: bench.feed(["processing "]))
    assert bench.status() == PROCESSING


@pytest.mark.parametrize("ready", [IDLE, COMPLETED])
def test_a_send_to_a_ready_terminal_is_not_held(ready):
    with _busy_bench() as bench:
        bench.feed([f"{ready.value} "])
        bench.send("message")
        assert bench.feed(["processing ", "completed "]) == [PROCESSING, COMPLETED]


@pytest.mark.parametrize("ready", [IDLE, COMPLETED])
def test_both_ready_statuses_are_held_until_the_window_ends(ready):
    with _busy_bench() as bench:
        _start_turn(bench)
        bench.send("second message")  # the Enter is pressed when this returns
        bench.clock.now += 5.0  # the turn goes on for a while
        assert bench.feed([f"{ready.value} "]) == [PROCESSING]
        bench.clock.now += TURN_END_SETTLE_S - 0.1
        assert bench.status() == PROCESSING
        bench.clock.now += 0.2
        assert bench.status() == ready


def test_the_window_starts_at_the_enter_when_the_end_came_before_it():
    with _busy_bench() as bench:
        bench.provider.paste_submit_delay = 10.0
        _start_turn(bench)
        bench.send("second message", lambda: bench.feed(["completed "]))
        assert bench.status() == PROCESSING, "the end is 10 s old, the Enter is not"
        bench.clock.now += TURN_END_SETTLE_S + 0.1
        assert bench.status() == COMPLETED


@pytest.mark.parametrize("status", [TerminalStatus.ERROR, TerminalStatus.WAITING_USER_ANSWER])
def test_error_and_waiting_are_never_held(status):
    with _busy_bench() as bench:
        _start_turn(bench)
        bench.send("second message")
        assert bench.feed([f"{status.value} "]) == [status]


def test_a_ready_flicker_before_the_enter_does_not_let_the_real_old_end_through():
    with _busy_bench() as bench:
        _start_turn(bench)
        seen: List[TerminalStatus] = []
        bench.send(
            "second message",
            lambda: seen.extend(bench.feed(["completed ", "processing ", "completed "])),
        )
        assert seen == [PROCESSING] * 3
        assert bench.feed(["processing ", "completed "]) == [PROCESSING, COMPLETED]


def test_a_third_message_during_the_window_starts_it_again():
    with _busy_bench() as bench:
        _start_turn(bench)
        bench.send("second message", lambda: bench.feed(["completed "]))
        bench.clock.now += TURN_END_SETTLE_S - 0.5
        bench.send("third message")
        # The buffer is cleared by the send; the old end is drawn again.
        assert bench.feed(["completed "]) == [PROCESSING]
        assert bench.feed(["processing ", "completed "]) == [PROCESSING, COMPLETED]


def test_a_processing_that_was_only_assumed_is_no_running_turn():
    """A resend to an agent that never started: its fast reply must not wait."""
    with _busy_bench() as bench:
        bench.provider.assume_processing_on_dispatch = True
        bench.feed(["idle "])
        bench.send("message")
        assert bench.status() == PROCESSING, "premise: the dispatch latch"
        bench.send("message, sent again")
        assert bench.feed(["completed "]) == [COMPLETED]


def test_no_pane_is_captured_while_an_end_is_held():
    """A confirmed capture commits provider state, so it must not be read and then held."""
    with _busy_bench() as bench:
        bench.provider.paste_submit_delay = 4.0
        _start_turn(bench)
        bench.send("second message")
        with patch.object(bench.monitor, "_fresh_capture_pane_status", return_value=None) as read:
            bench.status()
            read.assert_called_once()  # the pane is quiet for 4 s, and no end is held
            read.reset_mock()
            bench.clock.now += 5.0
            with patch.object(bench.monitor, "_buffer_changed_at", {TID: bench.clock.now - 4.0}):
                bench.monitor._running_turn[TID].submit_at = bench.clock.now
                bench.monitor._apply_detection(TID, COMPLETED)
                assert bench.status() == PROCESSING
            read.assert_not_called()


def test_a_turn_end_found_in_the_pane_is_held_too():
    with _busy_bench() as bench:
        _start_turn(bench)
        bench.clock.now += 10.0
        bench.send("second message")
        with patch.object(bench.monitor, "_fresh_capture_pane_status", return_value=COMPLETED):
            bench.monitor._running_turn[TID].submit_at = bench.clock.now
            assert bench.status() == PROCESSING
        bench.clock.now += SETTLED
        assert bench.status() == COMPLETED


def test_the_window_is_two_seconds_from_the_output_that_ended_the_turn():
    """Not from the read that found the end, which can be much later."""
    assert TURN_END_SETTLE_S == 2.0
    with _busy_bench() as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.clock.now += 5.0
        with patch.object(bench.provider, "get_status", return_value=UNKNOWN):
            bench.feed(["completed "])
        bench.clock.now += 1.5
        assert bench.status() == PROCESSING
        bench.clock.now += 0.45
        assert bench.status() == PROCESSING
        bench.clock.now += 0.1
        assert bench.status() == COMPLETED


def test_forgetting_a_terminal_drops_the_hold_and_a_re_attach_keeps_it():
    with _busy_bench(timers=True) as bench:
        for forget, kept in (
            (lambda: bench.monitor.reset_buffer(TID, keep_turn_tracking=True), True),
            (lambda: bench.monitor.reset_buffer(TID), False),
            (lambda: bench.monitor.clear_terminal(TID), False),
        ):
            bench.monitor.clear_terminal(TID)
            _start_turn(bench)
            bench.send("message", lambda: bench.feed(["completed "]))
            assert TID in bench.monitor._running_turn, "premise"
            forget()
            assert (TID in bench.monitor._running_turn) is kept
            assert (TID in bench.monitor._turn_end_timer) is kept


# ---------------------------------------------------------------------------
# No new turn was seen: the held end is applied late rather than never. No test in this part polls,
# unless it says so.
# ---------------------------------------------------------------------------


@ALL_BUT_OMP
def test_a_send_that_draws_nothing_does_not_lose_the_held_end(turns):
    case = turns()
    with _Bench(case.provider, timers=True) as bench:
        _run_first_turn(bench, case)
        bench.published.clear()
        bench.send("second message", lambda: bench.feed(case.old_end))
        bench.loop.run_for(0.5)
        boundary = bench.send("third message")
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]
        assert bench.monitor.cached_status(TID) == COMPLETED
        assert bench.stamp() <= boundary, "it is no answer to the third message"
        assert bench.monitor.started_on_last_input(TID) is False
        # The third message starts late: its turn still shows, as after any send.
        bench.monitor._process_chunk(TID, case.work[0])
        assert bench.feed(case.work)[-1] == PROCESSING


def test_a_processing_read_never_applies_the_held_end():
    """Also when no output is newer than the held end: the provider waits for the message."""

    class Waits(_WordProvider):
        def get_status(self, buffer: str) -> TerminalStatus:
            return super().get_status(buffer) if buffer else PROCESSING

    with _busy_bench(Waits(), timers=True) as bench:
        _start_turn(bench)
        bench.send("second message", lambda: bench.feed(["completed "]))
        boundary = bench.send("third message")
        bench.published.clear()
        bench.loop.run_for(600.0)
        assert bench.published == [] and bench.loop.live() == []
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["completed"] and bench.stamp() > boundary


@ALL_BUT_OMP
def test_a_repaint_of_the_old_end_is_no_answer_to_a_later_message(turns):
    """The agent is slow to show the turn, and the ready screen is drawn again meanwhile."""
    case = turns()
    with _Bench(case.provider, timers=True) as bench:
        _run_first_turn(bench, case)
        bench.send("second message", lambda: bench.feed(case.old_end))
        bench.loop.run_for(0.3)
        boundary = bench.send("third message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, case.old_end[-1])
        bench.loop.run_for(6.0)
        assert bench.published == ["completed"]
        assert bench.stamp() <= boundary
        _late_turn(bench, case, boundary)


@pytest.mark.parametrize("redraw", [True, False], ids=["redraw", "silence"])
def test_omp_stays_processing_after_a_third_message_until_that_turn_ends(redraw):
    """OMP counts the messages it was sent, so the old end no longer reads ready.

    With a redraw this is as before #2140. In silence it is not: the old end was then applied at
    once, for the second message, and stood.
    """
    case = _omp()
    with _Bench(case.provider, timers=True) as bench:
        _run_first_turn(bench, case)
        bench.send("second message", lambda: bench.feed(case.old_end))
        bench.loop.run_for(0.3)
        boundary = bench.send("third message")
        bench.published.clear()
        if redraw:
            bench.monitor._process_chunk(TID, case.old_end[-1])
        bench.loop.run_for(60.0)
        assert bench.published == []
        bench.feed(case.work)
        bench.feed(case.end)
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"] and bench.stamp() > boundary


@ALL
def test_an_end_read_before_the_boundary_is_no_answer_after_a_repaint(turns):
    """It is read after ``notify_input_sent`` and before the pane write."""
    case = turns()
    with _Bench(case.provider, timers=True) as bench:
        _run_first_turn(bench, case)
        record = case.provider.record_dispatched_message

        def old_end(message: str) -> None:
            record(message)
            bench.feed(case.old_end)
            bench.loop.run_for(0.5)
            assert bench.monitor._running_turn[TID].ended_at is not None, "premise: it was read"

        with patch.object(case.provider, "record_dispatched_message", old_end):
            boundary = bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, case.old_end[-1])
        bench.loop.run_for(6.0)
        assert bench.published == ["completed"]
        assert bench.stamp() <= boundary
        _late_turn(bench, case, boundary)


def _late_turn(bench: _Bench, case: Turns, boundary: int) -> None:
    bench.published.clear()
    bench.feed(case.work)
    bench.loop.run_for(0.5)
    assert bench.published == ["processing"]
    bench.feed(case.end)
    bench.loop.run_for(SETTLED)
    assert bench.published == ["processing", "completed"]
    assert bench.stamp() > boundary


def test_a_later_turn_in_one_burst_keeps_the_first_stamp():
    """As on ``main``: with no PROCESSING read it cannot be told from a repaint."""
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message", lambda: bench.feed(["completed "]))
        boundary = bench.send("third message")
        bench.published.clear()
        with patch.object(bench.monitor, "_schedule_raw_detection"):  # it is one burst
            bench.monitor._process_chunk(TID, "processing ")
            bench.monitor._process_chunk(TID, "idle ")
        bench.loop.run_for(SETTLED)
        assert bench.published == ["idle"], "the latest status"
        assert bench.stamp() <= boundary


def test_an_end_applied_for_a_queued_message_uses_up_its_arm():
    """As on ``main``: a busy frame drawn afterwards is redraw noise, not a turn."""
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        boundary = bench.send("second message")
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(SETTLED)
        assert bench.monitor.cached_status(TID) == COMPLETED and bench.stamp() > boundary
        bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(1.0)
        assert bench.monitor.cached_status(TID) == COMPLETED


@pytest.mark.parametrize("fails", [False, True])
def test_an_end_wiped_by_the_buffer_clear_is_not_lost(fails):
    """It lands between ``notify_input_sent`` and the clear, and the send may then fail."""
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.published.clear()
        clear = bench.monitor.clear_rolling_buffer

        def end_then_clear(*args) -> None:
            bench.monitor._process_chunk(TID, "completed ")
            clear(*args)

        with patch.object(bench.monitor, "clear_rolling_buffer", end_then_clear):
            if fails:
                with pytest.raises(RuntimeError):
                    bench.send("second message", MagicMock(side_effect=RuntimeError("no pane")))
            else:
                bench.send("second message")
        assert bench.published == []
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


def test_a_key_press_does_not_lose_the_held_end():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(1.5)
        bench.monitor.notify_input_sent(TID)  # as ``send_special_key`` does
        bench.loop.run_for(1.5)
        assert bench.published == [], "the key can start the new turn, so the window starts again"
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


def test_a_key_press_while_the_old_turn_runs_keeps_the_wait_for_its_end():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.monitor.notify_input_sent(TID)
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == []
        bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(60.0)
        assert bench.published == []
        before = bench.monitor.output_generation(TID)
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["completed"] and bench.stamp() > before


# ---------------------------------------------------------------------------
# A new turn was seen: nothing but a read that shows ready ends it.
# ---------------------------------------------------------------------------


@ALL
@pytest.mark.parametrize("message", [False, True], ids=["key", "message"])
def test_input_during_the_new_turn_does_not_bring_the_old_end_back(turns, message):
    """The new turn then sits on a static busy screen, as during a long tool call."""
    case = turns()
    with _Bench(case.provider, timers=True) as bench:
        _run_first_turn(bench, case)
        bench.send("second message", lambda: bench.feed(case.old_end))
        bench.feed(case.work)
        bench.loop.run_for(0.5)
        bench.published.clear()
        if message:
            boundary = bench.send("third message")
        else:
            bench.monitor.notify_input_sent(TID)
            boundary = bench.monitor.output_generation(TID)
        for _ in range(60):
            bench.loop.run_for(10.0)
            assert bench.status() == PROCESSING
        assert bench.published == []
        bench.feed(case.work)
        bench.feed(case.end)
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]
        assert bench.stamp() > boundary


@pytest.mark.parametrize("prints", [False, True])
def test_a_new_turn_that_shows_no_status_for_two_minutes_is_not_over(prints):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        boundary = bench.send("second message")
        bench.published.clear()
        bench.feed(["completed ", "processing "])
        bench.monitor._process_chunk(TID, "unknown ")
        for _ in range(120):
            bench.loop.run_for(1.0)
            assert bench.status() == PROCESSING
            if prints:
                bench.monitor._process_chunk(TID, "unknown ")
        assert bench.published == []
        bench.loop.run_for(1.0)
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["completed"]
        assert bench.stamp() == bench.monitor.output_generation(TID) > boundary


def test_a_new_turn_that_only_a_poll_sees_is_seen():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        with patch.object(bench.monitor, "_schedule_raw_detection"):  # mid-burst
            bench.monitor._process_chunk(TID, "processing ")
            assert bench.status() == PROCESSING
            bench.monitor._process_chunk(TID, "unknown ")
        bench.loop.run_for(60.0)
        assert bench.published == []


def test_a_poll_that_read_before_the_end_does_not_discard_it():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.monitor._process_chunk(TID, "processing ")
        bench.published.clear()
        redetect = bench.monitor._redetect

        def late(*args):
            verdict = redetect(*args)
            bench.monitor._apply_detection(TID, COMPLETED)
            return verdict

        with patch.object(bench.monitor, "_redetect", late):
            assert bench.status() == PROCESSING
        turn = bench.monitor._running_turn[TID]
        assert turn.ended_at is not None and not turn.new_turn


@pytest.mark.parametrize("reader", ["timer", "poll"])
def test_the_new_turns_end_read_during_a_busy_read_is_not_discarded(reader):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        boundary = bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(1.0)
        with patch.object(bench.monitor, "_schedule_raw_detection"):
            bench.monitor._process_chunk(TID, "processing ")

        def end() -> None:
            bench.monitor._process_chunk(TID, "completed ")

        if reader == "timer":
            with _during_the_read(bench, end):
                bench.loop.run_for(1.2)
        else:
            redetect = bench.monitor._redetect

            def late(*args):
                verdict = redetect(*args)
                end()
                return verdict

            with patch.object(bench.monitor, "_redetect", late):
                bench.status()
        assert bench.published == ["completed"]
        assert bench.stamp() > boundary
        bench.loop.run_for(60.0)
        assert bench.published == ["completed"]


def test_a_key_press_during_the_new_turn_does_not_delay_its_end():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.feed(["completed ", "processing "])
        bench.published.clear()
        bench.monitor.notify_input_sent(TID)
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["completed"]


def test_a_message_during_the_new_turn_can_race_that_turns_end_too():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.feed(["completed ", "processing "])
        bench.published.clear()
        bench.send("third message", lambda: bench.feed(["completed "]))
        bench.loop.run_for(1.0)
        bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(60.0)
        assert bench.published == []


def test_a_new_turn_read_from_older_output_is_seen():
    """Newer output with no status lands during the read that shows the new turn."""
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(1.0)  # past the quiet timer of that chunk

        def output() -> None:
            bench.monitor._process_chunk(TID, "unknown ")

        with (
            _during_the_read(bench, output),
            patch.object(bench.monitor, "_schedule_raw_detection"),
        ):
            bench.monitor._process_chunk(TID, "processing ")
            bench.loop.run_for(60.0)
        assert bench.published == []


def test_a_new_turn_seen_just_before_the_held_end_is_applied_wins():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.feed(["completed ", "unknown "])
        apply = bench.monitor._apply_detection
        raced: List[int] = []

        def race(*args, **kwargs) -> bool:
            if kwargs.get("no_signal") and not raced:
                raced.append(1)
                bench.monitor._process_chunk(TID, "processing ")
            return apply(*args, **kwargs)

        with patch.object(bench.monitor, "_apply_detection", race):
            bench.loop.run_for(60.0)
        assert raced and bench.published == []


def test_after_a_stray_busy_frame_only_the_pane_capture_is_left():
    """As on ``main`` for any stale PROCESSING. No timer of the hold goes on."""

    class Capture(_ScreenProvider):
        session_name = window_name = "x"

    with (
        patch.object(sm_module, "CAO_PYTE_STATUS", True),
        _busy_bench(Capture(), timers=True) as bench,
    ):
        _start_turn(bench)
        bench.send("second message")
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(0.5)
        bench.published.clear()
        assert bench.loop.live() == []
        bench.loop.run_for(600.0)
        assert bench.published == []
        bench.backend.get_history.return_value = "completed"
        assert bench.status() == PROCESSING, "one capture is not trusted"
        bench.loop.run_for(3.1)
        assert bench.status() == COMPLETED and bench.published == ["completed"]
        assert bench.loop.live() == []


@pytest.mark.parametrize(
    "turns, corrected",
    [(_claude, True), (_codex, True), (_omp, False)],
    ids=lambda v: v.__name__.strip("_") if callable(v) else "",
)
def test_a_pane_capture_corrects_a_stray_busy_frame_unless_omp_reported_working(turns, corrected):
    """OMP's last report decides, and it is an escape sequence that no pane capture shows."""
    case = turns()
    pane = pyte.Screen(220, 50)
    stream = pyte.Stream(pane)
    for chunk in case.busy + case.old_end:
        stream.feed(chunk)
    with _Bench(case.provider, timers=True) as bench:
        _run_first_turn(bench, case)
        bench.send("second message")
        for chunk in case.old_end:
            bench.monitor._process_chunk(TID, chunk)
        bench.loop.run_for(0.5)
        bench.monitor._process_chunk(TID, case.work[0])  # and then nothing
        bench.loop.run_for(60.0)
        assert bench.monitor.cached_status(TID) == PROCESSING, "premise: the frame reads busy"
        bench.backend.get_history.return_value = "\n".join(row.rstrip() for row in pane.display)
        for _ in range(10):
            bench.status()
            bench.loop.run_for(1.0)
        assert bench.backend.get_history.call_count >= 2
        assert bench.status() == (COMPLETED if corrected else PROCESSING)


# ---------------------------------------------------------------------------
# The read at the end of the window: failures, races, other callers.
# ---------------------------------------------------------------------------


def test_a_poll_on_an_event_loop_does_not_read_there():
    with _busy_bench() as bench:
        _start_turn(bench)
        bench.send("second message", lambda: bench.monitor._process_chunk(TID, "completed "))
        bench.send("third message")
        bench.clock.now += SETTLED
        threads: List[int] = []
        read = bench.monitor._read_status

        def reading(*args) -> TerminalStatus:
            threads.append(threading.get_ident())
            return read(*args)

        async def poll() -> None:
            bench.status()
            while bench.monitor._detect_tasks:
                await asyncio.sleep(0.001)

        with patch.object(bench.monitor, "_read_status", reading):
            asyncio.run(poll())
        assert threads and threading.get_ident() not in threads
        assert bench.monitor.cached_status(TID) == COMPLETED


def test_without_a_running_loop_a_poll_releases_the_end():
    never_runs = asyncio.new_event_loop()
    try:
        for loop in (None, never_runs):
            with (
                _Bench(_WordProvider(), loop) as bench,
                patch.object(sm_module, "time", bench.clock),
            ):
                _start_turn(bench)
                bench.send(
                    "second message", lambda: bench.monitor._process_chunk(TID, "completed ")
                )
                bench.send("third message")
                bench.published.clear()
                assert bench.status() == PROCESSING
                bench.clock.now += SETTLED
                assert bench.monitor.status_observation(TID).status == COMPLETED
                assert bench.published == ["completed"]
    finally:
        never_runs.close()


@pytest.mark.parametrize("failures", [1, 1000])
def test_a_read_that_fails_does_not_lose_the_end(failures):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(1.0)
        with patch.object(bench.monitor, "_schedule_raw_detection"):
            bench.monitor._process_chunk(TID, "completed ")  # so the read is tried again
        get_provider = sm_module.provider_manager.get_provider
        get_provider.side_effect = [ValueError("no such row")] * failures + [bench.provider] * 9
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


def test_an_error_inside_the_check_does_not_lose_the_end():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(1.0)
        effects = [RuntimeError("bug"), COMPLETED]
        with patch.object(bench.monitor, "_read_status", side_effect=effects):
            bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


def test_an_unreadable_screen_is_read_again_before_the_end_is_applied():
    """The new turn is half drawn when the window ends."""
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.feed(["completed ", "unknown "])
        bench.loop.run_for(TURN_END_SETTLE_S + 0.2)
        assert bench.published == []
        bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(60.0)
        assert bench.published == []


def _during_the_read(bench: _Bench, action: Callable[[], object], times: int = 1) -> Any:
    """Patch the check so that ``action`` happens between its read and its apply."""
    read = bench.monitor._read_status
    left = [times]

    def read_then_act(*args) -> TerminalStatus:
        verdict = read(*args)
        if left[0]:
            left[0] -= 1
            action()
        return verdict

    return patch.object(bench.monitor, "_read_status", read_then_act)


def test_a_verdict_that_newer_output_outdates_is_not_applied():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")

        def new_turn() -> None:
            # As when the chunk is mid-burst: no detection has seen it yet.
            with patch.object(bench.monitor, "_schedule_raw_detection"):
                bench.monitor._process_chunk(TID, "processing ")

        with _during_the_read(bench, new_turn):
            bench.loop.run_for(SETTLED)
        assert bench.published == []
        assert TID in bench.monitor._running_turn


def test_output_during_every_read_does_not_lose_the_end():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")

        def output() -> None:
            with patch.object(bench.monitor, "_schedule_raw_detection"):
                bench.monitor._process_chunk(TID, "completed ")

        with _during_the_read(bench, output, times=1000):
            bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


@pytest.mark.parametrize("last", ["completed", "error", "waiting_user_answer"])
def test_the_last_reading_counts_when_output_lands_during_every_read(last):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "idle ")
        bench.loop.run_for(1.0)
        with patch.object(bench.monitor, "_schedule_raw_detection"):
            bench.monitor._process_chunk(TID, f"{last} ")

            def output() -> None:
                bench.monitor._process_chunk(TID, f"{last} ")

            with _during_the_read(bench, output, times=1000):
                bench.loop.run_for(SETTLED)
        assert bench.published == [last]


def test_the_latest_of_two_ready_readings_is_the_one_applied():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.feed(["idle ", "completed ", "unknown "])
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


def test_the_retries_are_paced():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.feed(["completed ", "unknown "])
        reads: List[float] = []
        with _during_the_read(bench, lambda: reads.append(bench.clock.now), times=1000):
            bench.loop.run_for(SETTLED)
        assert bench.monitor.cached_status(TID) == COMPLETED
        assert 3 <= len(reads) <= 5


def test_a_chunk_that_changes_no_cell_does_not_outdate_the_verdict():
    with (
        patch.object(sm_module, "CAO_PYTE_STATUS", True),
        _busy_bench(_ScreenProvider(), timers=True) as bench,
    ):
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(1.0)
        applied: List[float] = []
        with (
            _during_the_read(
                bench,
                lambda: (
                    bench.monitor._process_chunk(TID, "\x1b[?25l"),
                    applied.append(bench.clock.now),
                ),
            ),
            patch.object(bench.monitor, "_schedule_screen_detection"),
        ):
            bench.loop.run_for(1.2)
        assert applied and bench.published == ["completed"]


def test_the_check_reads_the_screen_of_a_screen_provider():
    with (
        patch.object(sm_module, "CAO_PYTE_STATUS", True),
        _busy_bench(_ScreenProvider(), timers=True) as bench,
    ):
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(1.0)
        with patch.object(bench.monitor, "_schedule_screen_detection"):
            bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(SETTLED)
        assert bench.published == [], "the screen shows the new turn"


def test_a_read_from_before_a_further_send_is_not_applied_after_it():
    """The original defect again, had the check only compared output."""
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        # At the last try the output is not compared, so only the turn tells them apart.
        bench.monitor._running_turn[TID].check_at = bench.clock.now + SETTLED

        def send() -> None:  # ``dispatch_input`` read the status before the check did
            bench.monitor.notify_input_sent(TID, busy=True)
            bench.monitor.expect_submit(TID, 1.0)
            bench.monitor.clear_rolling_buffer(TID)

        with _during_the_read(bench, send):
            bench.loop.run_for(SETTLED + 0.1)
        assert bench.published == []
        bench.loop.run_for(1.0)  # the Enter
        bench.monitor._process_chunk(TID, "processing ")
        assert bench.monitor.cached_status(TID) == PROCESSING
        bench.loop.run_for(1.0)
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["completed"]


@pytest.mark.parametrize("read", ["completed ", "unknown "])
def test_nothing_is_written_for_a_terminal_deleted_during_the_read(read):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.feed(["completed ", read])
        bench.monitor._running_turn[TID].check_at = bench.clock.now + SETTLED
        reads: List[int] = []

        def delete() -> None:
            reads.append(1)
            bench.monitor.clear_terminal(TID)

        with _during_the_read(bench, delete):
            bench.loop.run_for(SETTLED * 2)
        assert reads and bench.published == []
        assert bench.monitor.cached_status(TID) is None
        assert bench.loop.live() == []


@pytest.mark.parametrize("status", [TerminalStatus.ERROR, TerminalStatus.WAITING_USER_ANSWER])
def test_a_send_after_an_error_or_a_prompt_is_not_held(status):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.feed([f"{status.value} "])
        assert TID not in bench.monitor._running_turn
        bench.monitor.notify_input_sent(TID)  # the operator answers or restarts
        bench.feed(["processing ", "completed "])
        bench.loop.run_for(0.5)
        assert bench.monitor.cached_status(TID) == COMPLETED
        bench.send("third message")
        bench.feed(["processing "])
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["completed"]


def test_an_applied_end_leaves_nothing_behind():
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message", lambda: bench.feed(["completed "]))
        bench.loop.run_for(SETTLED)
        assert bench.monitor.cached_status(TID) == COMPLETED
        assert bench.monitor._running_turn == {} and bench.loop.live() == []
        bench.send("third message")
        assert bench.feed(["processing "]) == [PROCESSING]
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.monitor.cached_status(TID) == COMPLETED


@pytest.mark.parametrize("held_before", [False, True])
def test_a_re_attach_during_the_wait_does_not_publish_the_old_end(held_before):
    """It forgets the last status, and replays the screen, which can show the old end."""
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        if held_before:
            bench.monitor._process_chunk(TID, "completed ")
        bench.published.clear()
        bench.monitor.reset_buffer(TID, keep_turn_tracking=True)
        bench.monitor.replay_viewport(TID, "completed ")
        assert bench.published == [] and bench.status() == UNKNOWN
        bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(0.5)
        assert bench.published == ["processing"] and bench.status() == PROCESSING
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["processing", "completed"]
        assert bench.status() == COMPLETED


@pytest.mark.parametrize("replayed", ["completed ", "unknown ", ""])
def test_a_re_attach_during_the_hold_does_not_lose_the_end(replayed):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        boundary = bench.send("second message")
        bench.monitor._process_chunk(TID, "completed ")
        bench.published.clear()
        bench.monitor.reset_buffer(TID, keep_turn_tracking=True)
        if replayed:
            bench.monitor.replay_viewport(TID, replayed)
        bench.loop.run_for(SETTLED)
        assert bench.published[-1] == "completed" and "processing" not in bench.published
        assert bench.status() == COMPLETED
        assert bench.stamp() > boundary, "read before the replay, so it is the message's"


@pytest.mark.parametrize("then", ["", "unknown "])
def test_an_end_first_seen_in_a_replay_is_no_answer_to_the_message(then):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        boundary = bench.send("second message")
        bench.monitor.reset_buffer(TID, keep_turn_tracking=True)
        bench.monitor.replay_viewport(TID, "completed ")
        if then:
            bench.monitor._process_chunk(TID, then)
        bench.loop.run_for(SETTLED)
        assert bench.status() == COMPLETED
        assert bench.stamp() <= boundary


def test_the_wait_starts_at_the_last_enter_however_slow_the_send_is():
    """The preparation before the pane write takes 10 s, and the Enter is pressed twice."""
    with _busy_bench(timers=True) as bench:
        bench.provider.paste_enter_count = 2
        _start_turn(bench)
        bench.published.clear()

        def slow(_message: str) -> None:
            bench.feed(["completed ", "processing ", "completed "])
            bench.loop.run_for(10.0)

        def old_turn() -> None:
            bench.clock.now += 1.2  # after the first Enter, before the second
            bench.feed(["completed ", "processing ", "completed "])
            bench.clock.now -= 1.2

        with patch.object(bench.provider, "record_dispatched_message", slow):
            bench.send("second message", old_turn)
        bench.loop.run_for(1.0)
        assert bench.published == []
        bench.monitor._process_chunk(TID, "processing ")
        bench.loop.run_for(0.5)
        bench.monitor._process_chunk(TID, "completed ")
        bench.loop.run_for(0.5)
        assert bench.published == ["completed"]


@pytest.mark.parametrize("re_attached", [False, True])
def test_a_further_send_keeps_the_hold_open_until_its_enter(re_attached):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.monitor._process_chunk(TID, "completed ")
        if re_attached:
            bench.monitor.reset_buffer(TID, keep_turn_tracking=True)
            assert bench.status() == UNKNOWN, "premise"
        bench.published.clear()

        def prepare(_message: str) -> None:
            bench.loop.run_for(10.0)
            assert bench.loop.live() == [], "no timer for an Enter that is not known yet"

        with patch.object(bench.provider, "record_dispatched_message", prepare):
            bench.send("third message")
        assert bench.published == []
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


@pytest.mark.parametrize("failure", ["preparation", "no hook"])
def test_a_send_without_a_pane_write_does_not_keep_the_hold_open(failure):
    with _busy_bench(timers=True) as bench:
        _start_turn(bench)
        bench.send("second message")
        bench.published.clear()
        bench.monitor._process_chunk(TID, "completed ")
        if failure == "preparation":
            error = patch.object(
                bench.provider, "record_dispatched_message", side_effect=RuntimeError("x")
            )
            with error, pytest.raises(Exception):
                bench.send("third message")
        else:
            bench.backend.send_keys.side_effect = None
            terminal_service.dispatch_input(TID, "third message")
        bench.loop.run_for(SETTLED)
        assert bench.published == ["completed"]


def test_a_flickering_turn_keeps_one_timer():
    with _busy_bench(timers=True) as bench:
        bench.provider.paste_submit_delay = 1000.0
        _start_turn(bench)

        def flicker() -> None:
            for _ in range(200):
                bench.feed(["completed "])
                bench.loop.run_for(0.3)
                bench.feed(["processing "])
                bench.loop.run_for(0.3)
            bench.feed(["completed "])

        bench.send("second message", flicker)
        due = bench.monitor._on_turn_end_due
        assert len([t for t in bench.loop.live() if t.callback == due]) == 1


def test_a_poll_does_not_return_a_ready_verdict_that_newer_output_outdates():
    """As before #2140, also when no turn end is held: the inbox would type into a busy agent."""
    with (
        patch.object(sm_module, "CAO_PYTE_STATUS", True),
        _busy_bench(_ScreenProvider()) as bench,
    ):
        _start_turn(bench)
        bench.loop.run_for(1.0)
        redetect = bench.monitor._redetect

        def output_after_the_read(terminal_id: str, buffer: str) -> Any:
            verdict = redetect(terminal_id, buffer)
            bench.monitor._process_chunk(TID, "processing ")
            return verdict

        with patch.object(bench.monitor, "_schedule_screen_detection"):
            bench.monitor._process_chunk(TID, "completed ")
            with patch.object(
                bench.monitor, "_redetect", side_effect=output_after_the_read
            ) as read:
                assert bench.status() == PROCESSING
        assert read.call_count == 1
        assert bench.monitor.cached_status(TID) == PROCESSING
        assert bench.published == ["processing"]


# ---------------------------------------------------------------------------
# The same with a real loop, real timers and a real clock; the windows are short.
# ---------------------------------------------------------------------------


def _run_until(loop, done: Callable[[], bool], limit_s: float = 5.0) -> None:
    deadline = real_time.monotonic() + limit_s
    while not done():
        assert real_time.monotonic() < deadline, "the timers never got there"
        loop.run_until_complete(asyncio.sleep(0.01))


def _timed(new_turn: bool) -> List[str]:
    """Statuses published after the old end, with no poll; ``new_turn``: turn 2 starts and runs."""
    loop = asyncio.new_event_loop()
    try:
        with (
            patch.object(sm_module, "TURN_END_SETTLE_S", 0.3),
            patch.object(sm_module, "PYTE_QUIESCENCE_DELAY_S", 0.02),
            _Bench(_WordProvider(), loop) as bench,
        ):
            bench.provider.paste_submit_delay = 0.0
            _start_turn(bench)
            bench.published.clear()
            bench.send("second message")
            checks: List[object] = []
            settled = bench.monitor._settle_turn_end

            def on_settled(*args) -> None:
                settled(*args)
                checks.append(args)

            with patch.object(bench.monitor, "_settle_turn_end", on_settled):
                bench.monitor._process_chunk(TID, "completed ")
                _run_until(loop, lambda: TID in bench.monitor._turn_end_timer)
                _run_until(loop, lambda: not bench.monitor._quiesce_handle)
                if new_turn:
                    bench.monitor._process_chunk(TID, "processing ")
                    loop.run_until_complete(asyncio.sleep(0.6))
                    assert checks == [] and TID not in bench.monitor._turn_end_timer
                    return bench.published
                _run_until(loop, lambda: bool(checks) and not bench.monitor._detect_tasks)
            assert len(checks) == 1, "one timer for one held end"
            return bench.published
    finally:
        loop.close()


def test_a_held_end_is_published_when_it_settles_without_a_poll():
    assert _timed(new_turn=False) == ["completed"]


def test_the_timer_publishes_nothing_when_a_new_turn_has_started():
    assert _timed(new_turn=True) == []


def test_the_timer_reads_the_terminal_again_instead_of_applying_the_held_end():
    """The new turn's output is still in one burst with the old end: no detection has seen it."""
    loop = asyncio.new_event_loop()
    try:
        with (
            patch.object(sm_module, "TURN_END_SETTLE_S", 0.1),
            patch.object(sm_module, "PYTE_QUIESCENCE_DELAY_S", 60.0),
            _Bench(_WordProvider(), loop) as bench,
        ):
            bench.provider.paste_submit_delay = 0.0
            _start_turn(bench)
            bench.published.clear()
            bench.send("second message")
            # Once turn 1 is seen working, the rest of the burst is only read by a poll or a timer.
            assert bench.feed(["processing ", "completed "]) == [PROCESSING] * 2
            bench.monitor._process_chunk(TID, "processing ")
            turn = bench.monitor._running_turn[TID]
            assert not turn.new_turn, "premise: the new turn was not seen yet"
            _run_until(loop, lambda: turn.new_turn)
            _run_until(loop, lambda: not bench.monitor._detect_tasks)
            assert bench.published == []
            assert bench.monitor.cached_status(TID) == PROCESSING
    finally:
        loop.close()
