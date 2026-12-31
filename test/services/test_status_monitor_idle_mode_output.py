"""Idle output that changes no cell must not hold the stale-PROCESSING gate shut (#1367).

``agy`` repeats one 39-byte block of terminal-mode sequences while it sits at its ready
prompt. ``test/providers/fixtures/agy_idle_mode_block_timed.json`` is that block with the
arrival times measured on a live pane: 60 arrivals in 125 s, 1.99 to 2.21 s apart. The block
changes no screen cell, but each arrival reset the 3 s quiet gate and dropped the pending
capture candidate, so ``get_status()`` never reached the ``capture-pane`` fallback and a
composite that still read PROCESSING was never corrected.

The tests drive the real ``StatusMonitor``, the real pyte compositor and the real agy provider
on a fake clock. Only ``capture-pane`` is faked, and it answers with the ready screen of the
same recorded turn.
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Callable, List, Tuple
from unittest.mock import MagicMock, PropertyMock, patch

import pyte
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.antigravity_cli import AntigravityCliProvider
from cli_agent_orchestrator.services import status_monitor as sm_module
from cli_agent_orchestrator.services.status_monitor import (
    STALE_PROCESSING_BUFFER_QUIET_S,
    StatusMonitor,
)

FIXTURES = Path(__file__).resolve().parents[1] / "providers" / "fixtures"
TURN = (FIXTURES / "agy_turn_end_stale_esc_to_cancel.txt").read_bytes().decode("utf-8")
TIMED = json.loads((FIXTURES / "agy_idle_mode_block_timed.json").read_text(encoding="utf-8"))
MODE_BLOCK = bytes.fromhex(TIMED["chunk_hex"]).decode("ascii")

# The turn recorded in the fixture, cut where agy prints "ready for input": the screen at that
# byte is the turn still working (a spinner row and the "esc to cancel" footer).
WORKING = TURN[: TURN.index("\x1b]9;Antigravity CLI is ready for input")]

# The bound the issue asks for: how long after the last real output the fallback must have
# healed a stale composite. One quiet gate (3 s), then two reads one capture interval (3 s)
# apart; the poller below runs every second, so 10 s is the gate, the confirm and slack.
HEAL_WITHIN_S = 10.0
POLL_EVERY_S = 1.0


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _rendered_ready_pane() -> str:
    """The pane after the recorded turn ends, as ``capture-pane`` would print it."""
    with _patched_monitor_deps(_tmux_backend()):
        monitor = StatusMonitor()
        provider = AntigravityCliProvider("t1", "s", "w")
        provider._turns = 1
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            for i in range(0, len(TURN), 4096):
                monitor._process_chunk("t1", TURN[i : i + 4096])
        lines, _ = monitor._screen_lines("t1")
    rows = [ln.rstrip() for ln in (lines or [])]
    return "\n".join(rows).rstrip()


def _tmux_backend() -> MagicMock:
    """A tmux-like backend: no event inbox, no native agent state."""
    backend = MagicMock()
    backend.supports_event_inbox.return_value = False
    backend.get_native_status.return_value = None
    return backend


def _patched_monitor_deps(backend: MagicMock):
    """The collaborators a unit test cannot have: server settings, status queue, backend."""
    stack = types.SimpleNamespace()
    patches = [
        patch.object(sm_module, "get_server_settings", return_value={"state_buffer_max": 32768}),
        patch.object(sm_module, "_queue_status_transition"),
        patch("cli_agent_orchestrator.backends.registry.get_backend", return_value=backend),
    ]

    class _Ctx:
        def __enter__(self):
            for p in patches:
                p.start()
            return stack

        def __exit__(self, *exc):
            for p in reversed(patches):
                p.stop()

    return _Ctx()


def _working_monitor(backend: MagicMock, clock: _Clock):
    """A monitor whose composite is the working turn and whose status is PROCESSING."""
    provider = AntigravityCliProvider("t1", "s", "w")
    provider._turns = 1
    monitor = StatusMonitor()
    with patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = provider
        monitor.notify_input_sent("t1")
        for i in range(0, len(WORKING), 4096):
            monitor._process_chunk("t1", WORKING[i : i + 4096])
    assert monitor._detect_screen("t1", provider) == TerminalStatus.PROCESSING, "premise"
    monitor._last_status["t1"] = TerminalStatus.PROCESSING
    return monitor, provider


def _run_idle(
    chunk_at: Callable[[int], str], horizon_s: float
) -> Tuple[List[Tuple[float, TerminalStatus]], StatusMonitor, MagicMock]:
    """Replay the measured idle arrivals after the working turn, polling get_status().

    ``chunk_at(i)`` is the i-th idle chunk. Returns the (seconds since the last real output,
    status) pair of every poll, the monitor, and the backend.
    """
    clock = _Clock()
    backend = _tmux_backend()
    backend.get_history.return_value = _rendered_ready_pane()
    arrivals = [t for t in TIMED["arrival_s"] if t <= horizon_s]
    polls: List[Tuple[float, TerminalStatus]] = []
    fake_time = types.SimpleNamespace(monotonic=clock.monotonic)
    with _patched_monitor_deps(backend), patch.object(sm_module, "time", fake_time):
        monitor, provider = _working_monitor(backend, clock)
        start = clock.now
        events = sorted(
            [(t, "chunk", i) for i, t in enumerate(arrivals)]
            + [(k * POLL_EVERY_S, "poll", k) for k in range(1, int(horizon_s / POLL_EVERY_S) + 1)]
        )
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            for t, kind, i in events:
                clock.now = start + t
                if kind == "chunk":
                    monitor._process_chunk("t1", chunk_at(i))
                else:
                    status = monitor.get_status("t1")
                    polls.append((t, status))
    return polls, monitor, backend


def _first_ready(polls: List[Tuple[float, TerminalStatus]]):
    ready = (TerminalStatus.IDLE, TerminalStatus.COMPLETED)
    return next((t for t, s in polls if s in ready), None)


def test_the_recording_measures_the_interval_the_issue_could_only_assume():
    """The measured block and interval: the facts the fix rests on."""
    arrivals = TIMED["arrival_s"]
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    assert len(arrivals) == TIMED["chunk_count"] == 60
    assert TIMED["chunk_bytes"] == len(MODE_BLOCK) == 39
    assert min(gaps) > 1.9 and max(gaps) < 2.3
    # Every gap is shorter than the quiet gate, which is why the gate never opened.
    assert max(gaps) < STALE_PROCESSING_BUFFER_QUIET_S
    assert "\x1b[?2004h" in MODE_BLOCK and all(
        ch == "\x1b" or ch.isprintable() for ch in MODE_BLOCK
    )


def test_a_stale_composite_is_healed_while_agy_repeats_its_idle_mode_block():
    polls, monitor, backend = _run_idle(lambda i: MODE_BLOCK, horizon_s=120.0)

    healed_at = _first_ready(polls)
    assert healed_at is not None, (
        "get_status() stayed PROCESSING for the whole recording: the mode block reset the quiet "
        f"gate on each of its {len(TIMED['arrival_s'])} arrivals "
        f"({backend.get_history.call_count} capture-pane reads)"
    )
    assert healed_at <= HEAL_WITHIN_S, healed_at
    assert monitor._last_status["t1"] in (TerminalStatus.IDLE, TerminalStatus.COMPLETED)


def test_real_output_at_the_same_cadence_still_holds_the_gate_shut():
    """Control: a chunk that changes a cell every 2.1 s is activity, so no capture happens."""

    def spinner(i: int) -> str:
        return f"\x1b[1;1H{i:04d}"  # rewrites the first row's text each time

    polls, monitor, backend = _run_idle(spinner, horizon_s=60.0)

    assert _first_ready(polls) is None
    assert backend.get_history.call_count == 0
    assert all(status == TerminalStatus.PROCESSING for _, status in polls)


def test_idle_mode_blocks_reuse_the_display_but_recheck_the_provider():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        provider = pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        idle = "\x1b[>4;2m\x1b[?2004h"
        with patch.object(pyte.Screen, "display", new_callable=PropertyMock) as render:
            monitor._process_chunk("t1", idle)
            render.assert_not_called()

        monitor._process_chunk("t1", "? for shortcuts")
        assert monitor.cached_status("t1") == TerminalStatus.IDLE
        monitor.notify_input_sent("t1")
        provider.mark_input_received()

        with patch.object(pyte.Screen, "display", new_callable=PropertyMock) as render:
            for chunk in [idle, MODE_BLOCK, idle]:
                monitor._process_chunk("t1", chunk)
                monitor._on_screen_quiescent("t1", provider)
            render.assert_not_called()
        assert monitor.cached_status("t1") == TerminalStatus.COMPLETED

        monitor._process_chunk("t1", "\r\x1b[2Kesc to cancel")
        assert monitor.cached_status("t1") == TerminalStatus.PROCESSING


@given(
    st.lists(
        st.sampled_from(
            [MODE_BLOCK, "abc", "界", "\r", "\n", "\x1b[2J", "\x1bc", "\x1b[?3h", "\x1b[?3l"]
        ),
        min_size=1,
        max_size=12,
    )
)
@example(["界", "界", "\r", "abc", "\x1b[2J", "ok"])
def test_screen_reads_match_a_fresh_render(chunks):
    """After each feed, every reader sees the current screen, even if a prior reader edited its list."""
    with (
        _patched_monitor_deps(_tmux_backend()),
        patch.object(sm_module, "PYTE_SCREEN_COLS", 16),
        patch.object(sm_module, "PYTE_SCREEN_ROWS", 4),
    ):
        monitor = StatusMonitor()
        for chunk in chunks:
            with monitor._lock:
                monitor._feed_screen_locked("t1", chunk)
            lines, _ = monitor._screen_lines("t1")
            try:
                expected = monitor._screens["t1"][0].display
            except IndexError:  # A partially overwritten wide cell can leave an empty stub.
                assert lines is None
            else:
                assert lines == expected
                lines.clear()


def test_a_mode_block_is_buffered_but_is_not_activity():
    clock = _Clock()
    backend = _tmux_backend()
    backend.get_history.return_value = ""
    fake_time = types.SimpleNamespace(monotonic=clock.monotonic)
    with _patched_monitor_deps(backend), patch.object(sm_module, "time", fake_time):
        monitor, provider = _working_monitor(backend, clock)
        changed_at = monitor._buffer_changed_at["t1"]
        generation = monitor._capture_generation["t1"]
        output_generation = monitor._output_generation["t1"]
        monitor._pending_stale_capture["t1"] = (TerminalStatus.IDLE, clock.now, generation)

        clock.now += 2.1
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            monitor._process_chunk("t1", MODE_BLOCK)

        assert monitor._buffer_changed_at["t1"] == changed_at
        assert monitor._capture_generation["t1"] == generation
        assert "t1" in monitor._pending_stale_capture
        assert monitor._output_generation["t1"] == output_generation + 1
        assert monitor._buffers["t1"].endswith(MODE_BLOCK)

        clock.now += 2.1
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            monitor._process_chunk("t1", "\x1b[1;1Hnew words")

        assert monitor._buffer_changed_at["t1"] == clock.now
        assert monitor._capture_generation["t1"] == generation + 1
        assert "t1" not in monitor._pending_stale_capture


def test_the_first_chunk_of_a_terminal_still_starts_the_gate_clock():
    """A terminal whose only output so far is mode output must not have no clock at all."""
    clock = _Clock()
    fake_time = types.SimpleNamespace(monotonic=clock.monotonic)
    provider = AntigravityCliProvider("t1", "s", "w")
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "time", fake_time):
        monitor = StatusMonitor()
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            monitor._process_chunk("t1", MODE_BLOCK)
    assert monitor._buffer_changed_at["t1"] == clock.now


ONE_CELL = "\x1b[2J\x1b[Hx"  # one visible "x" at the top left
# Every row of the 200-row compositor holds "x", cursor on the last row.
ALL_ROWS_X = "\x1b[2J\x1b[H" + "x\r\n" * (sm_module.PYTE_SCREEN_ROWS - 1) + "x"


def _claude():
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

    return ClaudeCodeProvider("t1", "s", "w")


def _agy():
    return AntigravityCliProvider("t1", "s", "w")


@pytest.mark.parametrize(
    "make_provider, setup, chunks, changes",
    [
        (_agy, ONE_CELL, [MODE_BLOCK], [False]),
        (_agy, ONE_CELL, ["\x1b[3;7H"], [False]),  # cursor move only
        (_agy, ONE_CELL, ["\x1b[38;5;153m\x1b[0m"], [False]),  # colour set and reset, no text
        (_agy, ONE_CELL, ["\x1b[H\x1b[31mx\x1b[0m"], [False]),  # colour on existing text
        (_agy, ONE_CELL, ["\x1b[Hx"], [False]),  # the same character again
        (_agy, ONE_CELL, ["\x1b[Hy"], [True]),  # a different character
        (_agy, ONE_CELL, ["\x1b[2J"], [True]),  # erases the one visible cell
        (_agy, ONE_CELL, ["\x1b[2J\x1b[Hx"], [False]),  # clear and redraw in one chunk
        (_agy, ONE_CELL, ["\x1b[2J", "\x1b[Hx"], [True, True]),  # clear, then redraw
        (_agy, ALL_ROWS_X, ["\r\nx"], [False]),  # scrolls one row; every row still reads "x"
        (_agy, ONE_CELL, ["\x1b[200;1H\r\n"], [True]),  # scroll moves "x" up a row
        (_claude, ONE_CELL, [MODE_BLOCK], [False]),  # same rule for another screen provider
        (_claude, ONE_CELL, ["\x1b[Hy"], [True]),
    ],
    ids=[
        "mode-block",
        "cursor-move",
        "colour-only",
        "colour-on-existing-text",
        "same-char",
        "new-char",
        "erase",
        "clear-and-redraw-one-chunk",
        "clear-then-redraw-two-chunks",
        "scroll-identical-rows",
        "scroll-moves-text",
        "claude-mode-block",
        "claude-new-char",
    ],
)
def test_which_chunks_count_as_changing_the_screen(make_provider, setup, chunks, changes):
    provider = make_provider()
    assert provider.supports_screen_detection is True
    monitor = StatusMonitor()
    seen = []
    with _patched_monitor_deps(_tmux_backend()):
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            monitor._process_chunk("t1", setup)
            for chunk in chunks:
                before = monitor._capture_generation["t1"]
                monitor._process_chunk("t1", chunk)
                seen.append(monitor._capture_generation["t1"] == before + 1)
    assert seen == changes


def test_a_provider_without_a_screen_counts_every_chunk():
    """Raw detection has no composite to compare, so the old rule stands."""
    provider = MagicMock()
    provider.supports_screen_detection = False
    provider.supports_direct_status_probe = False
    provider.get_status.return_value = TerminalStatus.PROCESSING
    monitor = StatusMonitor()
    with _patched_monitor_deps(_tmux_backend()):
        with patch.object(sm_module, "provider_manager") as pm:
            pm.get_provider.return_value = provider
            monitor._process_chunk("t1", "spinner")
            before = monitor._capture_generation["t1"]
            monitor._process_chunk("t1", MODE_BLOCK)
    assert monitor._capture_generation["t1"] == before + 1


def _earned(monitor: StatusMonitor) -> int:
    with monitor._lock:
        return monitor._earned_generation_locked("t1")


def test_a_status_is_stamped_at_the_last_chunk_that_changed_the_screen():
    """The stamp trails the output generation by the chunks that changed no cell (#1484)."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", ONE_CELL)
        assert _earned(monitor) == monitor._output_generation["t1"] == 1

        monitor._process_chunk("t1", MODE_BLOCK)
        monitor._process_chunk("t1", MODE_BLOCK)
        assert monitor._output_generation["t1"] == 3, "the generation counts every chunk"
        assert _earned(monitor) == 1, "but the stamp stays where the screen last changed"

        monitor._process_chunk("t1", "\x1b[Hy")
        assert _earned(monitor) == monitor._output_generation["t1"] == 4


def test_a_terminal_that_has_only_ever_seen_mode_output_earns_nothing():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        for _ in range(3):
            monitor._process_chunk("t1", MODE_BLOCK)
        assert monitor._output_generation["t1"] == 3
        assert _earned(monitor) == 0


def test_without_a_screen_every_chunk_still_earns_its_generation():
    provider = MagicMock()
    provider.supports_screen_detection = False
    provider.supports_direct_status_probe = False
    provider.get_status.return_value = TerminalStatus.PROCESSING
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = provider
        monitor = StatusMonitor()
        monitor._process_chunk("t1", "spinner")
        monitor._process_chunk("t1", MODE_BLOCK)
        assert _earned(monitor) == monitor._output_generation["t1"] == 2


def _seeded_monitor() -> StatusMonitor:
    """A monitor that has seen a changed screen and then one chunk that changed nothing."""
    monitor = StatusMonitor()
    monitor._process_chunk("t1", ONE_CELL)
    monitor._process_chunk("t1", MODE_BLOCK)
    assert monitor._screen_rows["t1"] and monitor._unchanged_chunk_run["t1"] == 1
    return monitor


def test_forgetting_a_terminal_drops_the_screen_change_state():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = _seeded_monitor()
        monitor.clear_terminal("t1")
    assert "t1" not in monitor._screen_displays
    assert "t1" not in monitor._screen_rows
    assert "t1" not in monitor._unchanged_chunk_run


def test_a_buffer_reset_drops_the_screen_change_state_with_the_generations():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = _seeded_monitor()
        monitor.reset_buffer("t1")
    assert "t1" not in monitor._screen_displays
    assert "t1" not in monitor._screen_rows
    assert "t1" not in monitor._unchanged_chunk_run
    assert "t1" not in monitor._output_generation


def test_a_re_attach_reset_keeps_the_stamp_in_step_with_the_generation():
    """keep_turn_tracking keeps the output generation, so it keeps what the stamp is read from."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = _seeded_monitor()
        before = _earned(monitor)
        monitor.reset_buffer("t1", keep_turn_tracking=True)
        assert "t1" not in monitor._screen_displays
        assert "t1" not in monitor._screen_rows, "the screen itself is dropped"
        assert monitor._output_generation["t1"] == 2
        assert _earned(monitor) == before == 1


class _FailsOnce(dict):
    """A per-row text store whose first read of a row fails (a failure inside the loop)."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.armed = True

    def get(self, *args, **kwargs):
        if self.armed:
            self.armed = False
            raise RuntimeError("cannot compare")
        return super().get(*args, **kwargs)


def test_a_failed_comparison_counts_as_a_change():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", ONE_CELL)
        generation = monitor._capture_generation["t1"]
        failing = _FailsOnce(monitor._screen_rows["t1"])
        monitor._screen_rows["t1"] = failing

        monitor._process_chunk("t1", MODE_BLOCK)  # no row is dirty: the store is not read
        monitor._process_chunk("t1", "\x1b[3;1Hz")  # a row is dirty: the read fails

        assert failing.armed is False, "premise: the comparison failed"
        assert monitor._capture_generation["t1"] == generation + 1, "failure reads as activity"
        assert "t1" not in monitor._screen_rows, "what could not be compared is dropped"
        assert _earned(monitor) == monitor._output_generation["t1"]


def test_a_failed_comparison_is_followed_by_a_full_comparison():
    """The text of rows nobody rewrites must be read again, or their later erase goes unseen."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", ONE_CELL)  # row 0 holds "x" and is never rewritten
        monitor._screen_rows["t1"] = _FailsOnce(monitor._screen_rows["t1"])
        monitor._process_chunk("t1", "\x1b[3;1Hz")  # fails inside the comparison loop

        monitor._process_chunk("t1", "\x1b[5;1Hq")  # the next chunk touches an unrelated row
        generation = monitor._capture_generation["t1"]
        monitor._process_chunk("t1", "\x1b[1;1H\x1b[K")  # erases row 0
        assert monitor._capture_generation["t1"] == generation + 1, "the erase must be seen"

        monitor._process_chunk("t1", "\x1b[3;1Hz")  # the same text again is no change
        assert monitor._capture_generation["t1"] == generation + 1


def test_a_partial_write_before_a_feed_error_invalidates_the_cached_display():
    with _patched_monitor_deps(_tmux_backend()):
        monitor = StatusMonitor()
        with monitor._lock:
            monitor._feed_screen_locked("t1", "x")
        lines, _ = monitor._screen_lines("t1")
        assert lines[0].rstrip() == "x"

        screen, stream = monitor._screens["t1"]
        feed = stream.feed

        def write_then_fail(chunk):
            feed(chunk[:1])
            raise ValueError("interrupted feed")

        with patch.object(stream, "feed", write_then_fail), monitor._lock:
            with pytest.raises(ValueError, match="interrupted feed"):
                monitor._feed_screen_locked("t1", "yz")

        lines, _ = monitor._screen_lines("t1")
        assert lines == screen.display
        assert lines[0].rstrip() == "xy"


def test_a_screen_feed_that_raises_leaves_the_bookkeeping_as_before():
    """A pyte error mid-chunk still counts as activity and drops a pending capture candidate."""

    class _BrokenStream:
        def feed(self, chunk):
            raise ValueError("pyte could not parse this")

    clock = _Clock()
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        with patch.object(sm_module, "time", types.SimpleNamespace(monotonic=clock.monotonic)):
            pm.get_provider.return_value = _agy()
            monitor = StatusMonitor()
            monitor._process_chunk("t1", ONE_CELL)
            screen, _stream = monitor._screens["t1"]
            monitor._screens["t1"] = (screen, _BrokenStream())
            generation = monitor._capture_generation["t1"]
            monitor._pending_stale_capture["t1"] = (TerminalStatus.IDLE, clock.now, generation)
            clock.now += 5.0

            with pytest.raises(ValueError):
                monitor._process_chunk("t1", MODE_BLOCK)

            assert monitor._buffer_changed_at["t1"] == clock.now, "the gate clock restarted"
            assert monitor._capture_generation["t1"] == generation + 1
            assert "t1" not in monitor._pending_stale_capture


def _full_screen() -> str:
    """Every row of the compositor holds 100 characters: about 20,000 cells."""
    rows = sm_module.PYTE_SCREEN_ROWS
    return "\x1b[2J\x1b[H" + "\r\n".join("w" * 100 for _ in range(rows))  # the cursor is last


def test_a_scroll_of_a_full_screen_counts_as_a_change_without_comparing_every_row():
    """One line of output on a full screen dirties every row; reading them all is not paid."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", _full_screen())
        generation = monitor._capture_generation["t1"]

        monitor._process_chunk("t1", "\r\n" + "w" * 100)  # scrolls: every row is dirty

        assert monitor._capture_generation["t1"] == generation + 1, "a change, as before the check"
        assert monitor._screen_rows["t1"] is None, "the text on record is now unknown"


def test_a_full_screen_that_cannot_be_read_within_budget_counts_every_rewrite_as_a_change():
    """Conservative while the text on record is unknown and the screen is too full to rebuild."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", _full_screen())
        monitor._process_chunk("t1", "\r\n" + "w" * 100)  # unknown from here
        for _ in range(3):
            generation = monitor._capture_generation["t1"]
            monitor._process_chunk("t1", "\x1b[1;1Hw")  # the same character, again
            assert monitor._capture_generation["t1"] == generation + 1
        generation = monitor._capture_generation["t1"]
        monitor._process_chunk("t1", MODE_BLOCK)  # no row is dirty: never a change
        assert monitor._capture_generation["t1"] == generation


def test_unknown_text_on_a_screen_within_budget_is_rebuilt_and_then_trusted():
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", ONE_CELL)
        monitor._screen_rows["t1"] = None  # a repaint left the text on record unknown
        generation = monitor._capture_generation["t1"]

        monitor._process_chunk("t1", "\x1b[Hx")  # the same text, but nothing to compare it with
        assert monitor._capture_generation["t1"] == generation + 1
        assert monitor._screen_rows["t1"] == {0: {0: "x"}}

        monitor._process_chunk("t1", "\x1b[Hx")  # known now: no change
        assert monitor._capture_generation["t1"] == generation + 1


def test_the_cell_budget_is_a_small_multiple_of_the_chunk():
    """At the limit the row is compared; one cell over, the chunk counts as a change."""
    floor = 50
    rewrite = "\x1b[1;1Hx"  # one character of a row that already holds that text
    budget = sm_module.SCREEN_COMPARE_CELLS_PER_CHAR * len(rewrite) + floor
    for cells, expect_change in ((budget, False), (budget + 1, True)):
        with (
            _patched_monitor_deps(_tmux_backend()),
            patch.object(sm_module, "provider_manager") as pm,
            patch.object(sm_module, "SCREEN_COMPARE_CELLS_FLOOR", floor),
        ):
            pm.get_provider.return_value = _agy()
            monitor = StatusMonitor()
            paint = "\x1b[1;1H" + "x" * cells  # one row, short of the 400-column wrap
            monitor._process_chunk("t1", paint)
            monitor._process_chunk("t1", paint)  # known text, unchanged
            generation = monitor._capture_generation["t1"]
            monitor._process_chunk("t1", rewrite)
            changed = monitor._capture_generation["t1"] == generation + 1
            assert changed is expect_change, (cells, budget)


def test_a_reset_that_blanks_a_screen_of_unknown_text_counts_as_a_change():
    """Text on record unknown (after a scroll over budget), then ESC c erases the screen.

    The reset leaves a blank screen that fits the budget. Every row then compares equal to
    "never written", so without a rebuild the chunk would read as no change although a full
    screen of text is gone.
    """
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", _full_screen())
        monitor._process_chunk("t1", "\r\n" + "w" * 100)  # a scroll over budget: unknown
        assert monitor._screen_rows["t1"] is None, "premise: the text on record is unknown"
        generation = monitor._capture_generation["t1"]

        monitor._process_chunk("t1", "\x1bc")  # RIS: a full reset, the buffer is empty

        assert monitor._capture_generation["t1"] == generation + 1, "the blanked screen is a change"
        assert monitor._screen_rows["t1"] == {}, "the record is rebuilt: every row blank"

        monitor._process_chunk("t1", "\x1bc")  # a second reset of a blank screen: nothing changed
        assert monitor._capture_generation["t1"] == generation + 1


def test_a_reset_after_a_failed_comparison_counts_as_a_change():
    """A failed comparison also leaves the text on record unknown, and a reset must be seen."""
    with _patched_monitor_deps(_tmux_backend()), patch.object(sm_module, "provider_manager") as pm:
        pm.get_provider.return_value = _agy()
        monitor = StatusMonitor()
        monitor._process_chunk("t1", ONE_CELL)  # row 0 holds "x"
        monitor._screen_rows["t1"] = _FailsOnce(monitor._screen_rows["t1"])
        monitor._process_chunk("t1", "\x1b[3;1Hz")  # fails: the record is dropped
        assert "t1" not in monitor._screen_rows, "premise: the text on record is unknown"
        generation = monitor._capture_generation["t1"]

        monitor._process_chunk("t1", "\x1bc")  # RIS: every row is blank now

        assert monitor._capture_generation["t1"] == generation + 1
