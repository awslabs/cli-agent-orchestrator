"""A turn end read just after a send to a busy terminal is not the new message's (#2140).

A message sent while a turn runs can meet that turn's end: the agent wrote it before the paste
arrived, and CAO reads it after it marked the new input. The monitor took it as the new
message's COMPLETED, which used up the PROCESSING arm, so the new turn's PROCESSING was refused
and the terminal read COMPLETED, with the old turn's stamp, for the whole new turn.

The provider tests drive the real ``dispatch_input``, the real ``StatusMonitor`` and the real
providers over a mocked pane. The old turn's end is fed from inside ``send_keys``, after the
pre-write hook took the dispatch boundary. A fake clock stands for the submit delay and the
settle window.
"""

from __future__ import annotations

import asyncio
import time as real_time
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.codex import CodexProvider
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider
from cli_agent_orchestrator.providers.omp import OmpProvider
from cli_agent_orchestrator.providers.vibe_cli import VibeCliProvider
from cli_agent_orchestrator.services import status_monitor as sm_module
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.status_monitor import TURN_END_SETTLE_S, StatusMonitor

FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures"
TID = "abcd1234"
PROCESSING = TerminalStatus.PROCESSING
COMPLETED = TerminalStatus.COMPLETED
IDLE = TerminalStatus.IDLE


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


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

    def __init__(self, provider, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        self.provider = provider
        self.clock = _Clock()
        self.published: List[str] = []
        self.backend = MagicMock()
        self.backend.supports_event_inbox.return_value = False
        self.backend.get_native_status.return_value = None
        self.backend.get_pane_current_command.return_value = "agent"
        self.backend.get_history.return_value = ""
        self.monitor = StatusMonitor()
        self.monitor._loop = loop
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

        def send_keys(*_args, submit_delay: float, pre_write_hook, **_kwargs) -> None:
            pre_write_hook()
            while_typing()
            self.clock.now += submit_delay

        self.backend.send_keys.side_effect = send_keys
        return terminal_service.dispatch_input(TID, text)


ALL = pytest.mark.parametrize(
    "turns", [_kiro, _vibe, _omp, _claude, _codex], ids=lambda f: f.__name__.strip("_")
)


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


def _busy_bench() -> _Bench:
    """A bench whose terminal runs turn 1; use as a context manager, then call ``start``."""
    return _Bench(_WordProvider())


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


def test_no_pane_is_captured_while_its_verdict_could_only_be_held():
    """A confirmed capture commits provider state, so it must not be read and then held."""
    with _busy_bench() as bench:
        bench.provider.paste_submit_delay = 4.0
        _start_turn(bench)
        bench.send("second message")
        with patch.object(bench.monitor, "_fresh_capture_pane_status", return_value=None) as read:
            bench.clock.now += TURN_END_SETTLE_S - 0.1  # the pane is quiet for over 3 s
            bench.status()
            read.assert_not_called()
            bench.clock.now += 0.2
            bench.status()
            read.assert_called_once()


def test_forgetting_a_terminal_drops_the_hold_and_a_re_attach_keeps_it():
    with _busy_bench() as bench:
        for forget, kept in (
            (lambda: bench.monitor.reset_buffer(TID, keep_turn_tracking=True), True),
            (lambda: bench.monitor.reset_buffer(TID), False),
            (lambda: bench.monitor.clear_terminal(TID), False),
        ):
            bench.feed(["processing "])
            bench.send("message")
            assert TID in bench.monitor._running_turn, "premise"
            forget()
            assert (TID in bench.monitor._running_turn) is kept


# ---------------------------------------------------------------------------
# The timer path: nobody polls, as for the inbox and the callbacks. The loop, its timers and
# the clock are real; the windows are short.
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
            settled = bench.monitor._on_turn_end_settled

            def on_settled(*args) -> None:
                settled(*args)
                checks.append(args)

            with patch.object(bench.monitor, "_on_turn_end_settled", on_settled):
                bench.monitor._process_chunk(TID, "completed ")
                _run_until(loop, lambda: not bench.monitor._quiesce_handle)
                if new_turn:
                    bench.monitor._process_chunk(TID, "processing ")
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
            assert TID in bench.monitor._running_turn, "premise: the new turn was not seen yet"
            _run_until(loop, lambda: TID not in bench.monitor._running_turn)
            _run_until(loop, lambda: not bench.monitor._detect_tasks)
            assert bench.published == []
            assert bench.monitor.cached_status(TID) == PROCESSING
    finally:
        loop.close()
