"""One generation for the stamp, the dispatch boundary and the reported counter (#1486 review, F1).

``StatusMonitor`` stamps a status with the generation of the last chunk that changed a screen
cell. The dispatch boundary a send samples, and the ``output_generation`` that
``GET /terminals/{id}`` reports, used to be the raw count of every chunk. ``cao session send
--wait`` (``poll_until_done``) compares the three, and agy's idle mode block (39 bytes, every
2.1 s, no cell changes) made the raw counter pass the boundary while the stamp stayed behind:
after the 8 s grace the wait ended on the previous turn's answer, for a message that never
reached the pane.

All three now come from one counter, the screen generation, so a chunk that changes no cell
moves none of them. These tests drive the real ``StatusMonitor``, the real pyte compositor, the
real agy provider and the real ``poll_until_done`` on a fake clock; the only fakes are the
clock, ``capture-pane`` and the HTTP transport (which is fed by the real
``terminal_service.get_terminal``).
"""

from __future__ import annotations

import functools
import random
import types
from contextlib import ExitStack
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import MagicMock, patch

import click
import pytest

from cli_agent_orchestrator.models.terminal import Terminal, TerminalStatus
from cli_agent_orchestrator.providers.antigravity_cli import AntigravityCliProvider
from cli_agent_orchestrator.services import status_monitor as sm_module
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.status_monitor import StatusMonitor
from cli_agent_orchestrator.utils import terminal as terminal_utils
from cli_agent_orchestrator.utils.terminal import poll_until_done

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
from .test_status_monitor_lost_dispatch import CONSUMED

TID = "t1"
META = {
    "id": TID,
    "tmux_window": "agy-t1",
    "tmux_session": "s-1486",
    "provider": "antigravity_cli",
    "agent_profile": "developer",
    "last_active": datetime(2026, 12, 17),
}
WORKING_SCREEN = "\x1b[2J\x1b[H" + WORKING


class _RawProvider:
    """A provider that reads raw output: no screen, a fixed verdict."""

    supports_screen_detection = False

    def get_status(self, buffer: str) -> TerminalStatus:
        return TerminalStatus.IDLE


@functools.lru_cache(maxsize=1)
def _ready_pane() -> str:
    """The pane after the recorded turn, as capture-pane prints it. Built once: it feeds the
    whole recorded turn through pyte, which is the slow part of every scenario here."""
    return _rendered_ready_pane()


def _finish_a_turn(monitor: StatusMonitor) -> None:
    """The recorded turn on the screen and COMPLETED applied. Detection is skipped while the
    turn is fed (its verdicts are not the point, and each one renders the whole screen)."""
    detect = monitor._schedule_screen_detection
    monitor._schedule_screen_detection = lambda *args, **kwargs: None  # type: ignore[assignment]
    for i in range(0, len(TURN), 4096):
        monitor._process_chunk(TID, TURN[i : i + 4096])
    monitor._schedule_screen_detection = detect  # type: ignore[assignment]
    monitor._apply_detection(TID, TerminalStatus.COMPLETED)


class _World:
    """A real monitor on a finished agy turn, a fake clock, and the real terminal service."""

    def __init__(self) -> None:
        self.clock = _Clock()
        self.backend = _tmux_backend()
        self.backend.get_history.return_value = _ready_pane()
        self.provider = AntigravityCliProvider(TID, "s", "w")
        self.provider._turns = 1
        self.stack = ExitStack()

    def __enter__(self) -> "_World":
        s = self.stack
        s.enter_context(_patched_monitor_deps(self.backend))
        s.enter_context(
            patch.object(sm_module, "time", types.SimpleNamespace(monotonic=self.clock.monotonic))
        )
        pm = s.enter_context(patch.object(sm_module, "provider_manager"))
        pm.get_provider.return_value = self.provider
        self.monitor = StatusMonitor()
        # terminal_service: the real functions over the real monitor, the database faked.
        tmod = "cli_agent_orchestrator.services.terminal_service"
        s.enter_context(patch.object(terminal_service, "status_monitor", self.monitor))
        tpm = s.enter_context(patch(f"{tmod}.provider_manager"))
        tpm.get_provider.return_value = self.provider
        s.enter_context(patch(f"{tmod}.get_terminal_metadata", return_value=dict(META)))
        s.enter_context(patch(f"{tmod}.get_deferred_init_failure", return_value=None))
        s.enter_context(patch(f"{tmod}.callback_terminal_id_for_session", return_value=None))
        s.enter_context(patch(f"{tmod}.get_kept_terminal", return_value=None))
        s.enter_context(patch(f"{tmod}.terminal_input_refusal", return_value=None))
        s.enter_context(patch(f"{tmod}.inject_memory_context", side_effect=lambda m, *_a: m))
        s.enter_context(patch(f"{tmod}._refuse_if_provider_gone"))
        s.enter_context(patch(f"{tmod}.update_last_active"))
        s.enter_context(patch(f"{tmod}.get_backend", return_value=MagicMock()))
        _finish_a_turn(self.monitor)
        self.clock.now += 60.0
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stack.close()

    def mode_block(self, times: int = 1) -> None:
        for _ in range(times):
            self.monitor._process_chunk(TID, MODE_BLOCK)

    def dispatch(self) -> int:
        """The real ``dispatch_input``: what ``POST /terminals/{id}/input`` samples."""
        return terminal_service.dispatch_input(TID, "do the new task")

    def body(self) -> Dict[str, Any]:
        """The body ``GET /terminals/{id}`` sends, through the real model."""
        return Terminal(**terminal_service.get_terminal(TID)).model_dump()


# ---------------------------------------------------------------------------
# The counter itself. Checked before anything is built on it: it must never go down within
# one server lifetime (a counter below a sampled boundary is read as a server restart).
# ---------------------------------------------------------------------------


def _ops(monitor: StatusMonitor, rng: random.Random, n: int) -> List[Callable[[], None]]:
    """A random mix of everything that touches the generations, as callables."""
    ops: List[Callable[[], None]] = []
    statuses = [TerminalStatus.PROCESSING, TerminalStatus.COMPLETED, TerminalStatus.IDLE]
    for i in range(n):
        kind = rng.choice(
            [
                "change",
                "change",
                "mode",
                "mode",
                "clear",
                "attach",
                "replay",
                "send",
                "send_latch",
                "status",
            ]
        )
        if kind == "change":
            row = rng.randint(1, 20)
            ops.append(lambda r=row, i=i: monitor._process_chunk(TID, f"\x1b[{r};1Hline {i}"))
        elif kind == "mode":
            ops.append(lambda: monitor._process_chunk(TID, MODE_BLOCK))
        elif kind == "clear":
            ops.append(lambda: monitor.clear_rolling_buffer(TID))
        elif kind == "attach":
            ops.append(lambda: monitor.reset_buffer(TID, keep_turn_tracking=True))
        elif kind == "replay":
            ops.append(lambda: monitor.replay_viewport(TID, WORKING_SCREEN))
        elif kind == "send":
            ops.append(lambda: monitor.notify_input_sent(TID))
        elif kind == "status":
            status = rng.choice(statuses)
            ops.append(lambda s=status: monitor._apply_detection(TID, s))
        else:
            ops.append(lambda: monitor.notify_input_sent(TID, assume_processing=True))
    return ops


@pytest.mark.parametrize("seed", [1486, 1, 7, 2026])
def test_the_output_generation_never_goes_down_and_never_falls_below_a_stamp(seed):
    """Across chunks that change a cell and ones that do not, a buffer clear, a re-attach
    (``reset_buffer`` keeping the turn), a viewport replay and both kinds of send."""
    with _World() as world:
        monitor = world.monitor
        # Detection is stubbed: this is about the counters, and every verdict renders the screen.
        monitor._schedule_screen_detection = lambda *args, **kwargs: None  # type: ignore
        rng = random.Random(seed)
        seen = monitor.output_generation(TID)
        for op in _ops(monitor, rng, 300):
            op()
            now = monitor.output_generation(TID)
            assert now >= seen, f"the counter went down: {seen} -> {now}"
            with monitor._lock:
                stamp = monitor._status_generation.get(TID, 0)
            assert stamp <= now, (stamp, now)
            seen = now
        assert seen > 0


def test_a_server_restart_or_a_plain_reset_starts_the_counter_over():
    """Not part of the guarantee above: the counter restarts with the process, which is what
    ``poll_until_done`` reads as a restart. ``reset_buffer`` without ``keep_turn_tracking`` and
    ``clear_terminal`` forget the terminal, so they do the same."""
    with _World() as world:
        monitor = world.monitor
        assert monitor.output_generation(TID) > 0
        world.dispatch()
        assert TID in monitor._dispatch_raw_generation
        monitor.reset_buffer(TID, keep_turn_tracking=True)  # a re-attach keeps the turn
        assert monitor.output_generation(TID) > 0
        assert TID in monitor._dispatch_raw_generation
        monitor.reset_buffer(TID)
        assert monitor.output_generation(TID) == 0
        assert TID not in monitor._dispatch_raw_generation
        _finish_a_turn(monitor)
        world.dispatch()
        monitor.clear_terminal(TID)
        assert monitor.output_generation(TID) == 0
        assert TID not in monitor._dispatch_raw_generation


# ---------------------------------------------------------------------------
# What the counter counts
# ---------------------------------------------------------------------------


def test_a_chunk_that_changes_no_cell_does_not_advance_the_output_generation():
    with _World() as world:
        monitor = world.monitor
        before = monitor.output_generation(TID)
        world.mode_block(5)
        assert monitor.output_generation(TID) == before
        monitor._process_chunk(TID, CONSUMED)
        assert monitor.output_generation(TID) > before


def test_the_output_generation_is_the_stamp_a_status_earned_by_the_last_cell_change_carries():
    with _World() as world:
        monitor = world.monitor
        monitor._process_chunk(TID, "\x1b[2;1Hfirst")
        world.mode_block(3)
        assert monitor.output_generation(TID) == monitor._screen_generation_locked(TID)
        # A status stamped now is stamped with the same number.
        monitor.notify_input_sent(TID)  # arms the revert, so PROCESSING replaces COMPLETED
        monitor._apply_detection(TID, TerminalStatus.PROCESSING)
        assert monitor.status_observation(TID).status == TerminalStatus.PROCESSING
        assert monitor.status_observation(TID).output_generation == monitor.output_generation(TID)


def test_a_provider_that_reads_raw_output_still_counts_every_chunk():
    """No screen, so no chunk is known to change nothing: every one is output, as before."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _RawProvider()
        monitor = StatusMonitor()
        for n in range(1, 6):
            monitor._process_chunk(TID, MODE_BLOCK)
            assert monitor.output_generation(TID) == n
            assert monitor._output_generation[TID] == n
        assert not monitor._unchanged_chunk_run


# ---------------------------------------------------------------------------
# One counter for the boundary and the report
# ---------------------------------------------------------------------------


def test_the_boundary_a_send_samples_is_the_number_the_terminal_reports_with_no_output_since():
    """Mode blocks arrive before the send (the raw count is ahead of the screen count). The
    boundary and the reported counter must still be one number, and stay one number while only
    mode blocks arrive. Changing only the reported number breaks this: the report would sit
    below the boundary, which a client reads as a server restart."""
    with _World() as world:
        world.mode_block(4)
        boundary = world.dispatch()
        assert world.body()["output_generation"] == boundary
        world.mode_block(4)
        body = world.body()
        assert body["output_generation"] == boundary
        assert body["status_generation"] <= boundary
        world.monitor._process_chunk(TID, CONSUMED)
        assert world.body()["output_generation"] > boundary


def test_a_status_pinned_by_a_replay_never_exceeds_the_boundary_the_send_sampled():
    """A re-attach replay pins the status read from it to the send's boundary. With mode blocks
    before the send the raw count is ahead of the screen count, and a pin made in the raw domain
    would sit above a boundary sampled from the screen counter, reading as proof of delivery."""
    with _World() as world:
        monitor = world.monitor
        world.mode_block(6)
        monitor.reset_buffer(TID, keep_turn_tracking=True)  # the re-attach
        boundary = world.dispatch()
        monitor.replay_viewport(TID, TURN)  # the replayed screen: a finished turn
        monitor._apply_detection(TID, TerminalStatus.COMPLETED)
        observation = monitor.status_observation(TID)
        assert observation.output_generation <= boundary, (observation, boundary)
        assert monitor.started_on_last_input(TID) is False


def test_an_unchanged_replay_after_a_send_is_still_pinned():
    """The order of a send and a replay is judged on the raw count of chunks, as it always was:
    a replay that changes no cell, arriving after a send, is still handled as a replay."""
    with _World() as world:
        monitor = world.monitor
        monitor.reset_buffer(TID, keep_turn_tracking=True)
        monitor.notify_input_sent(TID)
        assert TID not in monitor._replay_pin
        monitor.replay_viewport(TID, MODE_BLOCK)  # no row is dirty
        assert TID in monitor._replay_pin
        assert monitor._allow_processing_revert.get(TID) is True


def test_a_send_that_lands_right_after_a_replay_is_not_pinned():
    """The send was counted after the replay's chunk, whatever the screen did: nothing to pin."""
    with _World() as world:
        monitor = world.monitor
        monitor.reset_buffer(TID, keep_turn_tracking=True)
        counted = monitor._process_chunk

        def counted_then_sent(terminal_id: str, chunk: str) -> int:
            generation = counted(terminal_id, chunk)
            monitor.notify_input_sent(terminal_id)  # lands between the chunk and the check
            return generation

        monitor._process_chunk = counted_then_sent  # type: ignore[method-assign]
        monitor.replay_viewport(TID, MODE_BLOCK)
        assert TID not in monitor._replay_pin


# ---------------------------------------------------------------------------
# ``cao session send --wait`` against the real monitor, with agy's recorded idle block
# ---------------------------------------------------------------------------


class _Wait:
    """``poll_until_done`` on a fake clock, fed by the real ``get_terminal``.

    ``sleep`` advances the clock and delivers the chunks that are due, as the FIFO reader would,
    so a script says when each chunk arrives rather than how many polls pass.
    """

    def __init__(self, world: _World, start: float) -> None:
        self.world = world
        self.start = start
        self.script: List[tuple] = []
        self.polls = 0

    def at(self, seconds: float, chunk: str) -> None:
        self.script.append((seconds, chunk))
        self.script.sort(key=lambda item: item[0])

    def idle_blocks(self, horizon_s: float) -> None:
        for t in TIMED["arrival_s"]:
            if t <= horizon_s:
                self.at(t, MODE_BLOCK)

    def _deliver_due(self) -> None:
        while self.script and self.world.clock.now - self.start >= self.script[0][0]:
            self.world.monitor._process_chunk(TID, self.script.pop(0)[1])

    def sleep(self, seconds: float) -> None:
        self.world.clock.now += seconds
        self._deliver_due()

    def get(self, url: str, timeout: Optional[float] = None) -> MagicMock:
        self.polls += 1
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = self.world.body()
        return response

    def run(self, boundary: Optional[int], timeout: float = 40.0) -> float:
        """Run the real wait. Returns the fake seconds it took; raises what it raises."""
        fake_time = types.SimpleNamespace(time=lambda: self.world.clock.now, sleep=self.sleep)
        with (
            patch.object(terminal_utils, "time", fake_time),
            patch("cli_agent_orchestrator.utils.terminal.api_http.get", side_effect=self.get),
        ):
            poll_until_done(TID, timeout, polling_interval=1.0, min_generation=boundary)
        return self.world.clock.now - self.start


def test_a_dropped_message_is_not_answered_with_the_previous_turns_output_after_the_grace(capsys):
    """The pane never receives the send and agy keeps repeating its idle block. The wait must
    keep refusing the previous turn's COMPLETED, through the 8 s grace and past it, until it
    times out. Before the screen generation, the block moved the counter past the boundary and
    the wait finished on the previous answer after the grace, with only a warning."""
    with _World() as world:
        boundary = world.dispatch()
        wait = _Wait(world, world.clock.now)
        wait.idle_blocks(60.0)
        with pytest.raises(click.ClickException) as raised:
            wait.run(boundary, timeout=40.0)
        assert "Timed out" in raised.value.message
        assert "no output has landed since the send" in raised.value.message
        assert wait.polls > 8 + 5, "it must have been refusing well past the grace"
        err = capsys.readouterr().err
        assert "produced output after the send" not in err
        assert "finishing on the current frame" not in err
        assert world.monitor.started_on_last_input(TID) is False


def test_known_limit_a_turn_that_leaves_every_row_as_it_was_is_not_seen_as_output():
    """The other side of the rule (docs/inbox-delivery.md, Submit Confirmation): output that
    rewrites a row with the very text it already held changes no cell, so it is not output. The
    counter stays at the boundary and the wait times out instead of finishing. Pinned as a
    limit, not as a promise."""
    with _World() as world:
        world.monitor._process_chunk(TID, "\x1b[2;1Hthe same line")
        boundary = world.dispatch()
        world.monitor._process_chunk(TID, "\x1b[2;1Hthe same line")  # a reply, identical on screen
        assert world.body()["output_generation"] == boundary
        wait = _Wait(world, world.clock.now)
        with pytest.raises(click.ClickException) as raised:
            wait.run(boundary, timeout=20.0)
        assert "no output has landed since the send" in raised.value.message


def test_a_normal_turn_ends_the_wait_on_its_own_completion_without_a_warning(capsys):
    with _World() as world:
        boundary = world.dispatch()
        wait = _Wait(world, world.clock.now)
        wait.idle_blocks(60.0)
        wait.at(0.5, WORKING_SCREEN)  # the agent takes it and works
        for i in range(0, len(TURN), 4096):  # ... and finishes
            wait.at(4.0, TURN[i : i + 4096])
        took = wait.run(boundary, timeout=60.0)
        assert 4.0 <= took < 20.0
        assert "Warning" not in capsys.readouterr().err
        assert world.body()["status"] == "completed"


def test_a_very_fast_turn_still_finishes_after_the_grace_with_a_warning(capsys):
    """The answer lands in one chunk and no PROCESSING is ever sampled, so the stamp is not
    re-earned: the wait gives it the grace and then finishes on the frame, saying so."""
    with _World() as world:
        boundary = world.dispatch()
        wait = _Wait(world, world.clock.now)
        wait.at(0.5, CONSUMED)
        wait.idle_blocks(60.0)
        took = wait.run(boundary, timeout=60.0)
        assert 8.0 <= took < 20.0
        assert "produced output after the send" in capsys.readouterr().err


def test_a_real_server_restart_still_degrades_at_once_with_a_warning(capsys):
    """The server restarts after the send: its counters start over, below the old boundary."""
    with _World() as world:
        world.mode_block(3)
        boundary = world.dispatch()
        assert boundary > 1
        world.monitor.clear_terminal(TID)  # the new process knows nothing of this terminal
        world.monitor._process_chunk(TID, TURN)  # one chunk, so well below the boundary
        world.monitor._apply_detection(TID, TerminalStatus.COMPLETED)
        wait = _Wait(world, world.clock.now)
        took = wait.run(boundary, timeout=60.0)
        assert took < 3.0
        assert "server restarted" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# The other readers of the boundary and of the generations
# ---------------------------------------------------------------------------


def test_the_phone_answer_digest_does_not_change_with_a_mode_block_but_does_with_the_screen():
    """``/answer`` refuses a digest that differs from the one ``/answer-options`` gave. The
    digest includes the output generation; an idle mode block must not change it."""
    from cli_agent_orchestrator.api import main as api_main

    with _World() as world:
        output = "Allow this action? (y/n)"
        first = api_main._prompt_digest(world.body(), output)
        world.mode_block(5)
        assert api_main._prompt_digest(world.body(), output) == first
        world.monitor._process_chunk(TID, CONSUMED)
        assert api_main._prompt_digest(world.body(), output) != first


def test_post_dispatch_confirmation_does_not_accept_a_dropped_send_after_mode_blocks():
    """``_wait_for_post_dispatch_start`` (deferred-init confirmation) with the real boundary."""
    import asyncio

    with _World() as world:
        world.mode_block(3)
        boundary = world.dispatch()
        world.mode_block(10)
        started = asyncio.run(
            terminal_service._wait_for_post_dispatch_start(
                TID, boundary, timeout=0.05, polling_interval=0.01
            )
        )
        assert started is False
        world.monitor._process_chunk(TID, WORKING_SCREEN)  # the pane answers
        started = asyncio.run(
            terminal_service._wait_for_post_dispatch_start(
                TID, boundary, timeout=1.0, polling_interval=0.01
            )
        )
        assert started is True


def test_inbox_pickup_does_not_accept_a_dropped_send_after_mode_blocks():
    """The inbox's wait for evidence that a delivery began, with the real boundary."""
    from cli_agent_orchestrator.services import inbox_service

    with _World() as world:
        service = inbox_service.InboxService.__new__(inbox_service.InboxService)
        world.mode_block(3)
        boundary = world.dispatch()
        world.mode_block(10)
        with (
            patch.object(inbox_service, "status_monitor", world.monitor),
            patch.object(inbox_service, "INBOX_SUBMIT_CONFIRM_TIMEOUT", 0.05),
        ):
            assert service._wait_for_pickup(TID, boundary) is False
            world.monitor._process_chunk(TID, WORKING_SCREEN)
            assert service._wait_for_pickup(TID, boundary) is True


def test_the_delegation_callback_does_not_read_a_dropped_send_as_started():
    """``delegation_callback_service`` asks ``started_on_last_input``."""
    with _World() as world:
        world.mode_block(3)
        world.dispatch()
        world.mode_block(10)
        assert world.monitor.started_on_last_input(TID) is False
        world.monitor._process_chunk(TID, WORKING_SCREEN)
        assert world.monitor.started_on_last_input(TID) is True
