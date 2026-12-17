"""A dropped submission must not be certified as started by output that changes no cell (#1484).

After ``notify_input_sent`` the pane may never receive the submission and keep showing the
previous turn's ready screen. ``agy`` keeps writing a block of terminal-mode sequences that
changes no cell. Those chunks must not let a stale ready screen be stamped as an observation
made after the dispatch: ``started_on_last_input`` has to stay False, and the generation
``status_observation`` reports has to stay at or below the dispatch boundary, or a lost
dispatch is reported as delivered (``terminal_service._wait_for_post_dispatch_start``, the
inbox and the delegation callback all trust one of the two).

The scenario is the one recorded in issue #1484: the real ``StatusMonitor``, the real pyte
compositor and the real agy provider on a fake clock, with the recorded mode block at its
measured cadence. Only ``capture-pane`` is faked.

What this does not assert, on purpose: that ``get_status()`` never reads COMPLETED. The pane
really is at its ready prompt, so once the quiet gate (3 s) is past, the capture-pane fallback
of #1367 reads it and the status reaches COMPLETED with or without mode chunks, exactly as the
quiet-pane control does. Asserting "never COMPLETED for 60 s" would require removing that heal.
What is asserted is the part that was wrong: no COMPLETED before the quiet pane's own, because
the early COMPLETED came from screen detection reading the unchanged ready screen after a
mode block, not from the heal. A status is not proof of delivery; ``started_on_last_input``
and the status generation are.
"""

from __future__ import annotations

import types
from typing import List, NamedTuple, Optional
from unittest.mock import patch

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.antigravity_cli import AntigravityCliProvider
from cli_agent_orchestrator.services import status_monitor as sm_module
from cli_agent_orchestrator.services.status_monitor import (
    STALE_PROCESSING_BUFFER_QUIET_S,
    StatusMonitor,
)

from .test_status_monitor_idle_mode_output import (
    MODE_BLOCK,
    TIMED,
    TURN,
    WORKING,
    _Clock,
    _patched_monitor_deps,
    _rendered_ready_pane,
    _tmux_backend,
)

# The agent takes the submission and rewrites a row of the pane. The ready box stays on the
# screen, so the turn is fast enough that PROCESSING is never seen.
CONSUMED = "\x1b[2;1Hthe answer to the new task"
# The agent takes the submission and paints its working screen (spinner row, "esc to cancel").
WORKING_SCREEN = "\x1b[2J\x1b[H" + WORKING


class Poll(NamedTuple):
    t: float
    status: TerminalStatus
    started: bool
    # ``status_observation`` generation minus the dispatch boundary the send sampled: above
    # zero means the status was earned by output that landed after the send.
    stamp_past_boundary: int


def _run(
    with_mode_chunks: bool,
    horizon_s: float = 60.0,
    consumed_at: Optional[float] = None,
    consumed_chunk: str = CONSUMED,
) -> List[Poll]:
    """Finish a turn, dispatch a new input, then poll for ``horizon_s`` simulated seconds.

    ``consumed_at`` is None for a dropped submission: the pane never changes. Otherwise the
    agent takes the submission at that second and writes ``consumed_chunk``. At a second where
    a mode block also arrives, the agent's chunk comes first.
    """
    clock = _Clock()
    backend = _tmux_backend()
    backend.get_history.return_value = _rendered_ready_pane()
    fake_time = types.SimpleNamespace(monotonic=clock.monotonic)
    provider = AntigravityCliProvider("t1", "s", "w")
    provider._turns = 1
    polls: List[Poll] = []
    with _patched_monitor_deps(backend), patch.object(sm_module, "time", fake_time):
        monitor = StatusMonitor()
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            # A finished turn: the ready screen is on the pane, the status is COMPLETED.
            for i in range(0, len(TURN), 4096):
                monitor._process_chunk("t1", TURN[i : i + 4096])
            monitor._apply_detection("t1", TerminalStatus.COMPLETED)
            clock.now += 60.0
            # A new task is sent. Whether the pane receives it is the point of each test.
            monitor.notify_input_sent("t1", assume_processing=True)
            monitor.clear_rolling_buffer("t1", provider)  # as terminal_service.dispatch_input
            boundary = monitor.output_generation("t1")
            assert monitor.get_status("t1") == TerminalStatus.PROCESSING, "premise"
            start = clock.now
            arrivals = [t for t in TIMED["arrival_s"] if t <= horizon_s] if with_mode_chunks else []
            events = sorted(
                [(t, "chunk") for t in arrivals]
                + [(float(k), "poll") for k in range(1, int(horizon_s) + 1)]
            )
            consumed = False
            for t, kind in events:
                clock.now = start + t
                if consumed_at is not None and not consumed and t >= consumed_at:
                    consumed = True
                    monitor._process_chunk("t1", consumed_chunk)
                if kind == "chunk":
                    monitor._process_chunk("t1", MODE_BLOCK)
                else:
                    observation = monitor.status_observation("t1")
                    assert observation.output_generation is not None
                    polls.append(
                        Poll(
                            t,
                            observation.status,
                            monitor.started_on_last_input("t1"),
                            observation.output_generation - boundary,
                        )
                    )
    return polls


def _first_completed(polls: List[Poll]) -> Optional[float]:
    return next((p.t for p in polls if p.status == TerminalStatus.COMPLETED), None)


def test_mode_only_chunks_do_not_certify_a_dropped_submission():
    polls = _run(with_mode_chunks=True)
    started = [(p.t, p.status.value) for p in polls if p.started]
    assert not started, f"a dropped submission was reported as started: {started[:3]}"
    late = [(p.t, p.stamp_past_boundary) for p in polls if p.stamp_past_boundary > 0]
    assert not late, f"a status was stamped as earned after a dispatch nothing answered: {late[:3]}"


def test_a_mode_block_does_not_bring_a_dropped_submission_to_completed_early():
    """The quiet gate holds: with the mode block the status is no earlier than on a quiet pane."""
    quiet = _first_completed(_run(with_mode_chunks=False))
    with_block = _first_completed(_run(with_mode_chunks=True))
    assert quiet is not None and quiet >= STALE_PROCESSING_BUFFER_QUIET_S
    assert with_block is not None, "the capture-pane fallback must still heal a quiet pane"
    assert with_block >= quiet, f"COMPLETED at {with_block} s, a quiet pane gets there at {quiet} s"


def test_a_quiet_pane_does_not_certify_a_dropped_submission():
    """Control: no output at all (the behaviour on main without mode chunks)."""
    polls = _run(with_mode_chunks=False)
    assert not [p for p in polls if p.started]
    assert not [p for p in polls if p.stamp_past_boundary > 0]


def test_a_consumed_fast_turn_still_reads_started_with_no_mode_chunks():
    """Control: the pane changes after the dispatch, and no PROCESSING is ever sampled."""
    polls = _run(with_mode_chunks=False, consumed_at=0.5)
    assert not [p for p in polls if p.t < 0.5 and p.started]
    after = [p for p in polls if p.t >= 0.5]
    assert after and all(p.started for p in after), after[:3]
    assert all(p.status == TerminalStatus.COMPLETED for p in after), after[:3]
    assert all(p.stamp_past_boundary > 0 for p in after), after[:3]


def test_mode_chunks_after_a_consumed_fast_turn_do_not_undo_it():
    """Control: the real change lands first, then the mode block keeps arriving."""
    polls = _run(with_mode_chunks=True, consumed_at=0.0)
    assert polls and all(p.started for p in polls), polls[:3]
    assert all(p.status == TerminalStatus.COMPLETED for p in polls), polls[:3]
    assert all(p.stamp_past_boundary > 0 for p in polls), polls[:3]


def test_a_working_screen_after_a_mode_block_still_reads_started():
    """Control: a mode block lands first, then the agent takes the submission and works.

    The mode block is read as the old ready screen, but it earns nothing. The working screen
    that follows is PROCESSING observed after the dispatch, which is what credits the turn.
    """
    polls = _run(with_mode_chunks=True, consumed_at=0.5, consumed_chunk=WORKING_SCREEN)
    assert not [p for p in polls if p.t < 0.5 and p.started]
    after = [p for p in polls if p.t >= 0.5]
    assert after and all(p.started for p in after), after[:3]


# ---------------------------------------------------------------------------
# The timer-driven path: a running event loop, so detection runs on the rising edge and again
# when the quiescence timer fires, as it does in the server. The loop is real (the timers are
# real, shortened); only the clock the quiet gate reads is fake.
# ---------------------------------------------------------------------------

QUIESCENCE_S = 0.05
SETTLE_S = 0.25  # long enough for a quiescence timer and its worker-thread detection


class _Timed:
    """A monitor on a real loop, with a finished agy turn on the pane and an input dispatched."""

    def __init__(self) -> None:
        import asyncio

        self.asyncio = asyncio
        self.clock = _Clock()
        self.loop = asyncio.new_event_loop()
        self.backend = _tmux_backend()
        self.backend.get_history.return_value = _rendered_ready_pane()
        self.provider = AntigravityCliProvider("t1", "s", "w")
        self.provider._turns = 1
        self.patches = [
            _patched_monitor_deps(self.backend),
            patch.object(sm_module, "time", types.SimpleNamespace(monotonic=self.clock.monotonic)),
            patch.object(sm_module, "PYTE_QUIESCENCE_DELAY_S", QUIESCENCE_S),
            patch.object(sm_module, "provider_manager"),
        ]

    def __enter__(self) -> "_Timed":
        entered = [p.__enter__() for p in self.patches]
        entered[-1].get_provider.return_value = self.provider
        self.monitor = StatusMonitor()
        self.monitor._loop = self.loop
        for i in range(0, len(TURN), 4096):
            self.monitor._process_chunk("t1", TURN[i : i + 4096])
        self.settle()
        self.monitor._apply_detection("t1", TerminalStatus.COMPLETED)
        self.clock.now += 60.0
        self.monitor.notify_input_sent("t1", assume_processing=True)
        self.monitor.clear_rolling_buffer("t1", self.provider)  # as dispatch_input
        self.boundary = self.monitor.output_generation("t1")
        assert self.monitor.get_status("t1") == TerminalStatus.PROCESSING, "premise"
        return self

    def __exit__(self, *exc) -> None:
        self.loop.close()
        for p in reversed(self.patches):
            p.__exit__(*exc)

    def settle(self, seconds: float = SETTLE_S) -> None:
        self.loop.run_until_complete(self.asyncio.sleep(seconds))

    def drain(self, limit_s: float = 5.0) -> None:
        """Run the loop until the timers and detection tasks the chunks started have finished.

        Driven by those events, not by a number of seconds: it returns when there is nothing left
        to wait for. ``limit_s`` only stops a test that would otherwise hang.
        """
        import time as real_time

        self.loop.run_until_complete(self.asyncio.sleep(0))  # lets the quiescence timer be armed
        deadline = real_time.monotonic() + limit_s
        while self.monitor._quiesce_handle.get("t1") is not None or self.monitor._detect_tasks:
            assert real_time.monotonic() < deadline, "the timers and detections never finished"
            self.loop.run_until_complete(self.asyncio.sleep(0.005))

    def stamp_past_boundary(self) -> int:
        observation = self.monitor.status_observation("t1")
        assert observation.output_generation is not None
        return observation.output_generation - self.boundary


def test_a_quick_reply_after_a_mode_block_is_credited_like_one_without_a_mode_block():
    """A mode block lands first, then the agent answers in one burst with no PROCESSING frame.

    The mode block's ready verdict is the screen the dispatch found and must not be applied
    while the dispatch's PROCESSING latch holds, or the status is already COMPLETED when the
    answer arrives, an unchanged ready status is not stamped again, and the turn reads as not
    started (which ``_wait_for_post_dispatch_start`` turns into a resubmission).
    """
    with _Timed() as quiet:
        quiet.monitor._process_chunk("t1", CONSUMED)
        quiet.drain()
        # Only this test moves the fake clock and it has not, while the capture-pane fallback
        # needs 3 s of it: so this COMPLETED came from the reply's own screen detection.
        assert quiet.monitor.get_status("t1") == TerminalStatus.COMPLETED
        assert quiet.monitor.started_on_last_input("t1") is True
        assert quiet.stamp_past_boundary() > 0

    with _Timed() as block:
        block.monitor._process_chunk("t1", MODE_BLOCK)
        block.drain()  # the block's burst ends: the reply is a rising edge, as in production
        assert block.monitor.get_status("t1") == TerminalStatus.PROCESSING
        block.monitor._process_chunk("t1", CONSUMED)
        block.drain()
        # Same as without the block: the fake clock has not moved (only this test moves it) and
        # the capture-pane fallback needs 3 s of it, so this COMPLETED is the reply's own detection.
        assert block.monitor.get_status("t1") == TerminalStatus.COMPLETED
        assert block.monitor.started_on_last_input("t1") is True
        assert block.stamp_past_boundary() > 0


def test_a_reply_inside_the_mode_blocks_burst_is_credited_at_quiescence():
    with _Timed() as block:
        block.monitor._process_chunk("t1", MODE_BLOCK)
        block.monitor._process_chunk("t1", CONSUMED)  # still bursting: detection waits for quiet
        block.drain()  # the quiescence timer fires and the screen is read
        # The fake clock has not moved, so the 3 s capture-pane fallback is not what credited it.
        assert block.monitor.get_status("t1") == TerminalStatus.COMPLETED
        assert block.monitor.started_on_last_input("t1") is True
        assert block.stamp_past_boundary() > 0


def test_a_dropped_submission_stays_processing_until_the_quiet_gate_on_the_timer_path():
    """No COMPLETED before the gate, ``started`` never true, and the fallback still heals it."""

    def first_completed(with_block: bool) -> Optional[float]:
        with _Timed() as run:
            if with_block:
                run.monitor._process_chunk("t1", MODE_BLOCK)
                run.settle()
            found = None
            for second in range(1, 8):
                run.clock.now += 1.0
                if with_block and second % 2 == 0:
                    run.monitor._process_chunk("t1", MODE_BLOCK)
                    run.settle()
                status = run.monitor.get_status("t1")
                assert run.monitor.started_on_last_input("t1") is False, second
                assert run.stamp_past_boundary() <= 0, second
                if status == TerminalStatus.COMPLETED and found is None:
                    found = float(second)
            return found

    quiet = first_completed(with_block=False)
    block = first_completed(with_block=True)
    assert quiet is not None and quiet >= STALE_PROCESSING_BUFFER_QUIET_S
    assert block is not None, "the capture-pane fallback must still heal a quiet pane"
    assert block >= quiet, (block, quiet)


# ---------------------------------------------------------------------------
# A re-attach replay (#1664) pins a status read from it to the boundary the send sampled. A
# chunk that changes no cell must not end that pin.
# ---------------------------------------------------------------------------


def test_a_mode_block_does_not_end_the_replay_pin():
    from cli_agent_orchestrator.services import terminal_service

    with _Timed() as run:
        monitor = run.monitor
        # A new input is pending when the pane is re-attached and its viewport replayed.
        monitor.reset_buffer("t1", keep_turn_tracking=True)
        monitor.notify_input_sent("t1")
        sent_at = monitor.output_generation("t1")  # the boundary the send samples
        # A live chunk leaves the terminal bursting, so the replay's detection is deferred.
        monitor._process_chunk("t1", "\x1b[1;1Hloading")
        monitor.replay_viewport("t1", TURN)
        assert monitor._replay_pin.get("t1") is not None, "premise: the replay pinned"
        # agy's idle mode block lands before the deferred detection runs.
        monitor._process_chunk("t1", MODE_BLOCK)
        run.settle()  # the quiescence timer fires and the replay's ready screen is applied

        observation = monitor.status_observation("t1")
        assert observation.status in (TerminalStatus.COMPLETED, TerminalStatus.IDLE)
        assert observation.output_generation <= sent_at, (observation, sent_at)
        assert monitor.started_on_last_input("t1") is False
        with patch.object(terminal_service, "status_monitor", monitor):
            confirmed = run.loop.run_until_complete(
                terminal_service._wait_for_post_dispatch_start(
                    "t1", sent_at, timeout=0.05, polling_interval=0.01
                )
            )
        assert confirmed is False


# ---------------------------------------------------------------------------
# The dispatch latch marker: set by an optimistic dispatch, gone once anything replaces it.
# ---------------------------------------------------------------------------


def _latched_monitor() -> StatusMonitor:
    monitor = StatusMonitor()
    monitor._process_chunk("t1", "\x1b[Hold ready screen")
    monitor.notify_input_sent("t1", assume_processing=True)
    assert "t1" in monitor._dispatch_latch, "premise"
    return monitor


def test_a_ready_status_replaces_the_dispatch_latch_marker():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = AntigravityCliProvider("t1", "s", "w")
        monitor = _latched_monitor()
        monitor._apply_detection("t1", TerminalStatus.COMPLETED)
        assert "t1" not in monitor._dispatch_latch


def test_a_plain_dispatch_leaves_no_dispatch_latch_marker():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = AntigravityCliProvider("t1", "s", "w")
        monitor = _latched_monitor()
        monitor.notify_input_sent("t1")  # a later send that guesses nothing
        assert "t1" not in monitor._dispatch_latch


def test_forgetting_or_resetting_a_terminal_drops_the_dispatch_latch_marker():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = AntigravityCliProvider("t1", "s", "w")
        for forget in (
            lambda m: m.clear_terminal("t1"),
            lambda m: m.reset_buffer("t1"),
            lambda m: m.reset_buffer("t1", keep_turn_tracking=True),
        ):
            monitor = _latched_monitor()
            forget(monitor)
            assert "t1" not in monitor._dispatch_latch


def test_quiescence_without_a_loop_detects_from_the_screen_unless_it_is_the_old_one():
    """``_on_screen_quiescent`` with no event loop (offline replay) detects inline."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        provider = AntigravityCliProvider("t1", "s", "w")
        provider._turns = 1
        pm.get_provider.return_value = provider
        monitor = StatusMonitor()
        for i in range(0, len(TURN), 4096):
            monitor._process_chunk("t1", TURN[i : i + 4096])
        monitor.notify_input_sent("t1", assume_processing=True)
        assert monitor._loop is None

        monitor._on_screen_quiescent("t1", provider)  # the screen is the one the dispatch found
        assert monitor.get_status("t1") == TerminalStatus.PROCESSING

        monitor._process_chunk("t1", CONSUMED)  # a cell changed: the screen is read again
        monitor._on_screen_quiescent("t1", provider)
        assert monitor.get_status("t1") == TerminalStatus.COMPLETED


# ---------------------------------------------------------------------------
# The poll re-check. Claude Code, Codex and Qwen re-read the screen when get_status() polls a
# cached PROCESSING (``status_recheck_uses_screen``), a path the chunk-driven detection above
# does not cover. agy re-reads the raw buffer, so these tests use ClaudeCodeProvider.
# ---------------------------------------------------------------------------

CLAUDE_READY = (
    "\x1b[2J\x1b[H● the previous answer\r\n\r\n"
    + "─" * 40
    + "\r\n❯ \r\n"
    + "─" * 40
    + "\r\n  ? for shortcuts"
)
CLAUDE_REPLY = "\x1b[1;1H● the answer to the new task"


class _ClaudeDispatched:
    """A monitor on a finished Claude Code turn with an optimistic dispatch just sent."""

    def __init__(self) -> None:
        from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

        self.clock = _Clock()
        self.backend = _tmux_backend()
        # What capture-pane prints for the same ready screen.
        self.backend.get_history.return_value = CLAUDE_READY.split("\x1b[H", 1)[1].replace(
            "\r\n", "\n"
        )
        self.provider = ClaudeCodeProvider("t1", "s", "w")
        assert self.provider.status_recheck_uses_screen is True, "premise"
        self.patches = [
            _patched_monitor_deps(self.backend),
            patch.object(sm_module, "time", types.SimpleNamespace(monotonic=self.clock.monotonic)),
            patch.object(sm_module, "provider_manager"),
        ]

    def __enter__(self) -> "_ClaudeDispatched":
        entered = [p.__enter__() for p in self.patches]
        entered[-1].get_provider.return_value = self.provider
        self.monitor = StatusMonitor()
        self.monitor._process_chunk("t1", CLAUDE_READY)
        self.monitor._apply_detection("t1", TerminalStatus.COMPLETED)
        self.clock.now += 60.0
        self.monitor.notify_input_sent("t1", assume_processing=True)
        self.monitor.clear_rolling_buffer("t1", self.provider)  # as dispatch_input
        self.boundary = self.monitor.output_generation("t1")
        assert self.monitor.get_status("t1") == TerminalStatus.PROCESSING, "premise"
        return self

    def __exit__(self, *exc) -> None:
        for p in reversed(self.patches):
            p.__exit__(*exc)

    def stamp_past_boundary(self) -> int:
        observation = self.monitor.status_observation("t1")
        assert observation.output_generation is not None
        return observation.output_generation - self.boundary


def test_the_poll_re_check_does_not_apply_the_old_screen_while_the_dispatch_latch_holds():
    with _ClaudeDispatched() as run:
        run.monitor._process_chunk("t1", MODE_BLOCK)  # refills the buffer the poll re-reads
        for _ in range(3):
            assert run.monitor.get_status("t1") == TerminalStatus.PROCESSING
        assert run.monitor.started_on_last_input("t1") is False
        assert run.stamp_past_boundary() <= 0


def test_a_quick_reply_is_credited_after_a_poll_that_saw_only_a_mode_block():
    with _ClaudeDispatched() as run:
        run.monitor._process_chunk("t1", MODE_BLOCK)
        assert run.monitor.get_status("t1") == TerminalStatus.PROCESSING
        run.monitor._process_chunk("t1", CLAUDE_REPLY)  # the agent answers, no PROCESSING frame
        assert run.monitor.get_status("t1") == TerminalStatus.COMPLETED
        assert run.monitor.started_on_last_input("t1") is True
        assert run.stamp_past_boundary() > 0


def test_the_capture_pane_fallback_still_heals_a_dispatch_that_nothing_answered():
    """Claude Code, a mode block, and a quiet pane: COMPLETED after the gate, never started."""
    with _ClaudeDispatched() as run:
        run.monitor._process_chunk("t1", MODE_BLOCK)
        seen = []
        for second in range(1, 9):
            run.clock.now += 1.0
            seen.append((second, run.monitor.get_status("t1")))
            assert run.monitor.started_on_last_input("t1") is False
        healed = next((t for t, s in seen if s == TerminalStatus.COMPLETED), None)
        assert healed is not None, seen
        assert healed >= STALE_PROCESSING_BUFFER_QUIET_S, seen
        assert run.stamp_past_boundary() <= 0


def test_the_dispatch_latch_marker_is_set_in_the_critical_section_that_applies_the_guess():
    """The marker is set in the critical section that applies the guess, not after it.

    ``_queue_status_transition`` is called under the monitor's lock, right after the status
    is applied. The marker must already be set when it is called, and the lock still held.
    This does not stop a verdict landing before the apply, after the revert is armed.
    """
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = AntigravityCliProvider("t1", "s", "w")
        monitor = StatusMonitor()
        monitor._apply_detection("t1", TerminalStatus.COMPLETED)
        seen = []
        sm_module._queue_status_transition.side_effect = lambda tid, status: seen.append(
            (status, tid in monitor._dispatch_latch, monitor._lock._is_owned())
        )

        monitor.notify_input_sent("t1", assume_processing=True)

        assert seen == [(TerminalStatus.PROCESSING, True, True)]


def test_the_poll_re_check_reads_the_screen_again_once_a_cell_has_changed():
    """The rule lifts on the first cell change, so a poll that gets there before the chunk's own
    detection credits the reply."""
    with _ClaudeDispatched() as run:
        run.monitor._schedule_screen_detection = lambda *args, **kwargs: None  # the poll wins
        run.monitor._process_chunk("t1", CLAUDE_REPLY)
        assert run.monitor.get_status("t1") == TerminalStatus.COMPLETED
        assert run.monitor.started_on_last_input("t1") is True
        assert run.stamp_past_boundary() > 0
