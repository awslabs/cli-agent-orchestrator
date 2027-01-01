"""Monitors terminal status by accumulating output and detecting changes.

Consumer: terminal.{id}.output
Publisher: terminal.{id}.status
"""

import asyncio
import logging
import math
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Set, Tuple

from cli_agent_orchestrator.constants import (
    CAO_PYTE_STATUS,
    PYTE_MIDBURST_PROBE_S,
    PYTE_QUIESCENCE_DELAY_S,
    PYTE_SCREEN_COLS,
    PYTE_SCREEN_ROWS,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services.event_bus import bus
from cli_agent_orchestrator.services.settings_service import get_server_settings
from cli_agent_orchestrator.utils.event import terminal_id_from_topic

if TYPE_CHECKING:
    import pyte

    from cli_agent_orchestrator.providers.base import BaseProvider

logger = logging.getLogger(__name__)


# The one thread that writes tmux status transitions (issue #1082). Detection
# runs on the event loop (the quiescence handlers) as well as on worker
# threads, and a SQLite commit can wait up to the driver's 5 s lock timeout,
# so the write never runs on the loop. One thread fed in transition order also
# keeps each terminal's rows in that order: compute_busy_seconds reads them
# by id. Created on first use.
_status_event_writer: Optional[ThreadPoolExecutor] = None
_status_event_writer_lock = threading.Lock()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _status_event_executor() -> ThreadPoolExecutor:
    global _status_event_writer
    with _status_event_writer_lock:
        if _status_event_writer is None:
            _status_event_writer = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="cao-launch-status"
            )
        return _status_event_writer


def _write_status_transition(terminal_id: str, status: str, observed_at: datetime) -> None:
    try:
        from cli_agent_orchestrator.clients import database

        database.record_launch_status_event(terminal_id, status, observed_at)
    except Exception:
        logger.debug("Launch status event recording failed for %s", terminal_id, exc_info=True)


def _queue_status_transition(terminal_id: str, status: "TerminalStatus") -> Optional[Future]:
    """Hand one tmux status transition to the writer thread (issue #1082).

    Call it in the critical section that decided the change: ``observed_at``
    is then the transition time, and the queue order is the transition order.
    herdr terminals never reach this: their transitions come from herdr's own
    ``agent_status`` events (``HerdrInboxService``), not from polling
    ``get_status()``. Side-effect only: never raises, so a recording failure
    can never affect the status any caller observes.
    """
    try:
        return _status_event_executor().submit(
            _write_status_transition, terminal_id, status.value, _utcnow()
        )
    except Exception:
        logger.debug("Launch status event recording failed for %s", terminal_id, exc_info=True)
        return None


def _wait_for_status_write_off_loop(write: Optional[Future]) -> None:
    """Let a worker-thread caller return only once its row is written, as when
    it wrote inline. On the event loop, never wait.

    The wait is deliberate: it keeps parity with the old inline write, so a
    caller that reads the row back right after the transition finds it. It
    runs outside the monitor lock, and only on a real transition, but under
    SQLite lock contention it can add up to the driver's 5 s timeout to that
    worker thread's call.
    """
    if write is None:
        return
    try:
        asyncio.get_running_loop()
        return
    except RuntimeError:
        pass
    try:
        write.result()
    except Exception:
        logger.debug("Launch status event recording failed", exc_info=True)


# Statuses that represent a stable "ready" state — the agent has finished
# producing output and is waiting for further input. Once latched, the
# StatusMonitor will not regress to PROCESSING until ``notify_input_sent``
# is called (signalling that a new processing cycle is starting).
#
# Why: the event-driven pipeline derives status from a rolling state buffer,
# and TUI redraws (cursor positioning, status-bar refreshes) routinely
# evict the idle/response markers that the per-provider get_status() relies
# on. That makes status flap rapidly between IDLE/COMPLETED and PROCESSING
# in the seconds following completion. Without stickiness, both
# wait_until_status (server-side) and the e2e tests' HTTP polling miss the
# brief "ready" windows and time out (PR #273 codex 60s init timeouts,
# completion-timeout failures).
class StatusObservation(NamedTuple):
    """A terminal status plus the output generation it was earned at (None for herdr)."""

    status: TerminalStatus
    output_generation: Optional[int]


_STICKY_READY_STATUSES = frozenset(
    {
        TerminalStatus.IDLE,
        TerminalStatus.COMPLETED,
        TerminalStatus.WAITING_USER_ANSWER,
        TerminalStatus.ERROR,
    }
)
# What a turn that ran to its end reads as. After a send to a busy terminal it can be the old
# turn's end, so it is held (#2140).
_TURN_END_STATUSES = frozenset(  # subset-ok: an error or a prompt stops a turn; it is never held
    {TerminalStatus.IDLE, TerminalStatus.COMPLETED}
)

# Stale-PROCESSING self-heal (#558). get_status()'s cheap re-check re-derives from the SAME
# rolling buffer the FIFO pipeline feeds — and the moment a process goes genuinely idle it also
# stops emitting output, so that buffer stops changing. If its final content never happened to
# parse as a ready state (the idle marker rotated out of the bounded window, or a truncated
# escape corrupted the tail), re-running detection on the unchanging buffer returns
# PROCESSING/UNKNOWN forever: the pane already shows the finished response while every poller
# sees PROCESSING. The #397 pipe-liveness watchdog cannot see this either — the FIFO delivered
# its bytes, so the pipe looks healthy. Observed live: a queued message sat undelivered for
# ~10 minutes until a manual tmux resize forced a redraw. The self-heal reads the pane directly
# via get_backend().get_history() (a real ``tmux capture-pane``, NOT the FIFO-fed buffer — tmux
# always holds the current rendered state regardless of output volume) and re-detects from that.
# This constant rate-limits those reads: get_status() is a hot path (every wait_until_status
# poll, every UI refresh, fleet-wide) and a capture-pane is a real subprocess fork — unbounded,
# it would recreate the fork-storm class run()'s own docstring documents.
STALE_PROCESSING_CAPTURE_INTERVAL_S = 3.0

# The interval above bounds how OFTEN the fallback re-runs; this gates WHETHER it runs at all.
# Without it, every genuinely busy terminal would eat a capture-pane subprocess every ~3s for
# the entire duration of every ordinary turn, on top of the fifo watchdog's own probing. The
# wedge's actual signature is "the rolling buffer stopped changing", so require exactly that:
# only attempt a capture once no new chunk has been appended for this long. A terminal
# mid-burst never reaches the fallback at all.
STALE_PROCESSING_BUFFER_QUIET_S = 3.0
#
# "No new chunk" means no chunk that changed the composited screen when the provider is read
# through the pyte screen (#1367). A TUI that is idle can still write on a timer without
# touching a cell: agy repeats one 39-byte block of terminal-mode sequences about every 2.1 s
# (measured; test/providers/fixtures/agy_idle_mode_block_timed.json). Counted as output, it
# held this gate shut forever, and its arrival also dropped the pending capture candidate each
# time, so the capture-pane fallback above never ran and a wrong composite was never corrected.
# A chunk that leaves every row's text as it was is not activity: it is still appended to the
# rolling buffer, but it does not reset the gate, advance the capture generation, drop a
# candidate or advance the screen generation (the number ``output_generation()`` reports, the
# dispatch boundary and the status stamps are all counted in it). Colour or attribute changes on
# unchanged text count as no change, because status detection reads text only. Without a screen
# (raw detection), every chunk counts as before. Such a chunk is also never proof that a
# submission was received: a status is stamped with the last chunk that changed a cell (#1484,
# see ``_earned_generation_locked``).

# Cost bound of the cell-change check above. Comparing a row's text costs about a tenth of a
# microsecond per cell it holds, and pyte marks every row dirty on a scroll or a screen clear,
# so a one-line chunk on a full 200-row screen would read tens of thousands of cells. The check
# reads at most this many cells per character of the chunk, plus the floor, and counts the
# chunk as a change (the behaviour before the check existed) when the rows hold more.
SCREEN_COMPARE_CELLS_PER_CHAR = 2
SCREEN_COMPARE_CELLS_FLOOR = 512

# A ready verdict from a single capture is never honored on its own — it must repeat on the
# next eligible read (see _fresh_capture_pane_status). This bounds how far apart those two
# reads may be: a candidate older than this is dropped and confirmation starts over. Without
# the bound, a candidate recorded during one turn could sit in the map indefinitely and be
# "confirmed" by one lone mid-repaint frame much later — exactly the single-frame latch the
# two-read confirm exists to prevent.
STALE_PROCESSING_CONFIRM_TTL_S = 2 * STALE_PROCESSING_CAPTURE_INTERVAL_S

# How long the first turn end after a message to a busy terminal is held before it counts for
# that message (#2140). The end can be the old turn's, read just after the send: the agent then
# starts the new turn as soon as it has the text and the Enter. Or the message was queued into
# the running turn, and the one end is the right one. Only a new turn starting tells them apart,
# so the end counts once none has started for this long. Counted from the later of the end and
# the Enter. Long enough for an agent on a loaded host to draw its first busy frame; well inside
# the 8 s that submit confirmation waits.
TURN_END_SETTLE_S = 2.0

# When the read at the end of the window shows no status, or newer output outdates it, it is
# repeated every TURN_END_RETRY_S. If no new turn was seen after TURN_END_RETRY_LIMIT_S either, the
# held end is applied as it was read. Once a new turn was seen, no elapsed time makes the terminal
# ready: only a read that shows ready does.
TURN_END_RETRY_S = 0.25
TURN_END_RETRY_LIMIT_S = 1.0


class _RunningTurn:
    """A turn that was running when a message was sent, until its end is told apart (#2140).

    It waits for a turn end, then holds that end, and is dropped when a status other than
    PROCESSING is applied. PROCESSING read while the end is held means that the new turn runs:
    the held end is then discarded for good, and the next end is the new turn's own.
    Every input makes a new object, so a read that began before one is recognized by identity.
    """

    def __init__(self, submit_at: float, boundary: int) -> None:
        self.submit_at = submit_at  # when the last Enter is due (monotonic); inf until known
        self.boundary = boundary  # generation at the input: an earlier end is no answer to it
        self.new_turn = False  # PROCESSING was read after the held end and the Enter
        # The held end: the time of its output, the latest status read, the generation at which an
        # end was first read, and the generation of the latest reading.
        self.ended_at: Optional[float] = None
        self.verdict: Optional[TerminalStatus] = None
        self.stamp = 0
        self.read_at = 0
        self.check_at = 0.0  # when the next read is due, if later than the window
        self.no_signal = False  # the reads showed no status: apply the held end as it is

    def settles_at(self) -> float:
        ended_at = self.submit_at if self.ended_at is None else self.ended_at
        return max(self.submit_at, ended_at) + TURN_END_SETTLE_S

    def due_at(self) -> Optional[float]:
        """When the terminal must be read again, or None while no end is held."""
        return None if self.ended_at is None else max(self.settles_at(), self.check_at)

    def after_input(self, submit_at: float, boundary: int, *, message: bool) -> "_RunningTurn":
        """The state after a further input, which must not lose a held end or the turn.

        A message sent to the new turn can race that turn's end just as well, so it starts over.
        A key press asks for no turn of its own and leaves the new turn as it is.
        """
        turn = _RunningTurn(submit_at, boundary)
        turn.new_turn = self.new_turn and not message
        turn.ended_at, turn.verdict = self.ended_at, self.verdict
        turn.stamp, turn.read_at = self.stamp, self.read_at
        return turn


class StatusMonitor:
    """Accumulates terminal output into rolling buffers and detects status changes."""

    def __init__(self):
        # Guards _buffers/_last_status/_allow_processing_revert. State is
        # touched from the asyncio consumer (_process_chunk), FastAPI's
        # threadpool (send_input → notify_input_sent, get_status), inbox
        # delivery worker threads, and cleanup_old_data's thread. Individual
        # dict ops are GIL-atomic, but the latch logic is a read-modify-write
        # sequence (read armed → decide transition → consume arm) that must
        # not interleave with notify_input_sent, or a freshly-armed gate can
        # be consumed by a decision taken against stale state.
        self._lock = threading.RLock()
        self._buffers: Dict[str, str] = {}
        # Monotonic per-terminal byte-buffer generation.  A provider that
        # remembers positions across get_status() calls needs an explicit reset
        # boundary when send_input discards the old rolling buffer; content
        # overlap alone cannot distinguish a fresh, byte-identical turn from a
        # stale screen redraw.
        self._buffer_epochs: Dict[str, int] = {}
        self._last_status: Dict[str, TerminalStatus] = {}
        # Generation in which PROCESSING was last established from provider
        # output/screen evidence. A cached PROCESSING latch can survive
        # notify_input_sent() into the next turn, so the status value alone is
        # not enough to authorize stale-pane self-heal for that new turn.
        self._processing_generation: Dict[str, int] = {}
        # Waiting evidence cannot authorize recovery in a later input generation.
        self._waiting_generation: Dict[str, int] = {}
        # Per-terminal flag: when True, the next provider-detected PROCESSING
        # is honored and stickiness reset. Set by notify_input_sent() whenever
        # external input is sent to the terminal (paste-bombed by send_input
        # or backend.send_keys via provider init). Without this, latched
        # IDLE/COMPLETED would freeze the terminal forever even when the
        # agent is genuinely processing new work.
        self._allow_processing_revert: Dict[str, bool] = {}
        # Per-terminal monotonic timestamp of the last mid-burst PROCESSING probe
        # (PYTE_MIDBURST_PROBE_S rate limit); absent until the first probe.
        self._midburst_probe_at: Dict[str, float] = {}
        # Per-terminal capture generation at the last notify_input_sent, i.e. where
        # the current turn begins. Every chunk of the turn that changes the screen (every
        # chunk, without a screen) advances the capture generation past it, so
        # "PROCESSING was observed in THIS turn" is
        # ``_processing_generation > _dispatch_generation``; a stamp at or below
        # it predates the turn's own output (#814). Absent means never dispatched
        # (fresh terminal, or state lost on restart) and any stamp counts.
        self._dispatch_generation: Dict[str, int] = {}
        # Per-terminal SCREEN generation at the last notify_input_sent (see
        # ``_screen_generation_locked``: the same counter ``output_generation()`` reports and
        # statuses are stamped with). A COMPLETED whose ``_status_generation`` is above it was
        # earned by output that changed the screen after that input (see started_on_last_input).
        self._dispatch_output_generation: Dict[str, int] = {}
        # Per-terminal RAW chunk count at the same moment. It orders a send against a
        # re-attach replay (``replay_viewport``), which asks whether the replay's chunk was
        # counted after the send, and a chunk that changes no cell is still a chunk there.
        self._dispatch_raw_generation: Dict[str, int] = {}
        # Per-terminal monotonic time of the last notify_input_sent, and of the
        # last native PROCESSING/WAITING report (note_native_activity). Only
        # event-inbox backends (herdr) use the pair: they feed no output
        # through _process_chunk, so they have no generations to compare.
        self._input_sent_at: Dict[str, float] = {}
        self._native_activity_at: Dict[str, float] = {}
        # Per-terminal monotonic timestamp of the last stale-PROCESSING capture-pane
        # attempt — the STALE_PROCESSING_CAPTURE_INTERVAL_S rate limit. Absence is None,
        # deliberately NOT 0.0: time.monotonic()'s reference point is arbitrary, so a 0.0
        # sentinel is indistinguishable from a genuine reading and could rate-limit the
        # very first check before it ever runs.
        self._last_stale_capture_check: Dict[str, Optional[float]] = {}
        # Inbox reconciliation alone polls too slowly to confirm within the TTL.
        self._stale_capture_handle: Dict[str, asyncio.TimerHandle] = {}
        # Per-terminal monotonic timestamp of the last output that counted as activity: with a
        # pyte screen, the last chunk that changed a cell (or the first chunk ever); without
        # one, the last chunk. A chunk that changes no cell, such as agy's idle mode block, is
        # appended to the buffer but does not move it. The STALE_PROCESSING_BUFFER_QUIET_S
        # quiet gate reads this. Same None-vs-0.0 sentinel rule as above.
        self._buffer_changed_at: Dict[str, Optional[float]] = {}
        # Per-terminal (status, monotonic, generation) candidate from a
        # stale-PROCESSING capture, awaiting a second confirming read before being
        # honored (see _fresh_capture_pane_status). Cleared on confirm, on an
        # intervening PROCESSING/UNKNOWN read, on expiry past
        # STALE_PROCESSING_CONFIRM_TTL_S, by a chunk that changes the screen landing in
        # _process_chunk (any chunk, without a screen), and by notify_input_sent — new input
        # or new output means
        # whatever the pane showed before no longer describes the terminal. The
        # third element is the generation sampled BEFORE the candidate's pane
        # read: every mutation of this map is rejected unless that generation is
        # still current, so a read that straddled a turn/output boundary can never
        # seed (or confirm) a candidate — see _fresh_capture_pane_status.
        self._pending_stale_capture: Dict[str, Tuple[TerminalStatus, float, int]] = {}
        # A twice-confirmed narrow stale-capture verdict that still awaits the
        # final generation/status apply gate.  Grok's detector is stateful, so
        # speculative pane reads are side-effect-free and only this payload is
        # allowed to commit provider state once the monitor is ready to latch it.
        self._confirmed_stale_capture_commit: Dict[str, Tuple[int, object, str, TerminalStatus]] = (
            {}
        )
        # Per-terminal turn/output generation. Bumped under the lock by
        # notify_input_sent (a new turn began) and by _process_chunk when the chunk is
        # activity (it changed a cell, or there is no screen). A capture-pane verdict is only
        # applied if the generation it was
        # sampled under is still current at apply time: checking _last_status alone
        # cannot see a new turn, because notify_input_sent deliberately leaves
        # _last_status == PROCESSING while arming the revert — a stale ready verdict
        # applied across that boundary would consume the arm and latch-block the new
        # turn's genuine PROCESSING.
        self._capture_generation: Dict[str, int] = {}
        # Per-terminal RAW chunk count. Bumped under the lock by _process_chunk alone,
        # for every chunk and never by notify_input_sent. It is the staleness token of a
        # detection (a verdict read before a chunk landed is not applied after it), so it
        # counts chunks that change no cell too. It is NOT what output_generation() exposes:
        # that is the screen generation (``_screen_generation_locked``), which drops the
        # chunks that changed nothing. On a raw provider the two are the same number. It is
        # kept separate from _capture_generation on purpose: that counter must ALSO advance on
        # notify_input_sent (a new turn invalidates in-flight capture verdicts),
        # and a counter that moves on arm cannot distinguish "the worker produced
        # output" from "we sent keys again" -- a resubmit's own arm would satisfy
        # the gate on a still-cached pre-dispatch COMPLETED. The byte-buffer epoch
        # that clear_rolling_buffer hands stateful providers is not a substitute
        # either: it advances on CLEAR, never on output, so it cannot say whether
        # anything arrived after the boundary.
        self._output_generation: Dict[str, int] = {}
        # Per-terminal SCREEN generation at which ``_last_status`` was last EARNED:
        # stamped under the lock whenever a detected status is applied (a change)
        # or genuine PROCESSING evidence is re-observed. A status VALUE cannot
        # say when it was earned; this says which output it was computed from.
        # Delivery confirmation (PR #566, review round 9) compares it with the
        # generation sampled at the dispatch boundary: only a status whose OWN
        # stamp is newer than the dispatch is evidence for that dispatch. A
        # sticky pre-dispatch COMPLETED keeps its old stamp no matter how many
        # unrelated frames bump the screen generation afterwards.
        self._status_generation: Dict[str, int] = {}
        # Per-terminal count of the chunks since the last one that changed the screen's text
        # (zero when the latest chunk changed it, and always zero without a screen). A status
        # is stamped with the output generation minus this, which is the generation of the last
        # chunk that changed a cell (#1484). A chunk that changes no cell, such as agy's idle
        # mode block, advances ``_output_generation`` but is not evidence of anything on the
        # pane, so it must not let a stale ready screen read as earned after a dispatch.
        self._unchanged_chunk_run: Dict[str, int] = {}
        # Terminals whose PROCESSING was asserted by ``notify_input_sent(assume_processing=True)``
        # and has not been replaced by another status since. This is provenance, not a
        # reading of the status field: the latch is a guess made at the dispatch, and a ready
        # verdict from a screen the dispatch has not touched must not replace it (#1484).
        self._dispatch_latch: Set[str] = set()
        # Terminals that got a message while a turn ran, and whose next turn end can
        # therefore be the old turn's (#2140). See ``_hold_turn_end_locked``.
        self._running_turn: Dict[str, _RunningTurn] = {}
        # The one timer of that entry, and when it fires (monotonic).
        self._turn_end_timer: Dict[str, Tuple[asyncio.TimerHandle, float]] = {}
        # terminal_id -> (replay ceiling, pinned generation), set by replay_viewport
        # while an input is pending across a viewport replay; see
        # _earned_generation_locked.
        self._replay_pin: Dict[str, Tuple[int, int]] = {}
        # Per-terminal marker: the current IDLE was reached from COMPLETED (the
        # completion box was evicted or scrolled while the latch was armed). The
        # return trip IDLE -> COMPLETED is then the same finished turn's box being
        # re-read, not a completion the worker earned, and must not re-stamp
        # ``_status_generation`` (PR #566, round 10). Set on COMPLETED -> IDLE,
        # consumed by the return trip, cleared by any other transition. It
        # survives ``notify_input_sent`` on purpose: a dispatch (or a redelivery)
        # does not change what is on screen, and clearing it on every arm let a
        # repaint of the old completion box confirm a re-sent task that never
        # ran (see ``notify_input_sent``).
        self._idle_from_completed: Dict[str, bool] = {}
        # --- pyte rendered-screen detection state (only used when CAO_PYTE_STATUS
        # is on AND the provider opts in via supports_screen_detection) ---
        # Per-terminal pyte Screen+Stream that composites the raw byte stream
        # into a rendered viewport. Detection runs against the composited screen
        # on two edges only — rising (output resumed) and quiescence (output
        # stopped for PYTE_QUIESCENCE_DELAY_S) — never mid-burst, which is what
        # keeps status flap-free.
        self._screens: Dict[str, Tuple["pyte.Screen", "pyte.Stream"]] = {}
        # Reuse the full viewport across idle mode sequences, never the verdict:
        # a provider may see a new turn or a timeout on an identical screen.
        self._screen_displays: Dict[str, List[str]] = {}
        # Per-terminal rendered text of each screen row the screen has marked dirty, so a
        # chunk that rewrites the screen to what it already showed (or touches no row) can be
        # told from one that changes it (#1367). An absent row reads as blank.
        self._screen_rows: Dict[str, Optional[Dict[int, Dict[int, str]]]] = {}
        self._bursting: Dict[str, bool] = {}
        # The last screen re-check of a poller, per terminal: (output generation,
        # verdict). A poll on the same output reuses the verdict instead of
        # rendering the screen again under the lock (see _redetect).
        self._recheck_cache: Dict[str, Tuple[int, TerminalStatus]] = {}
        # Pending quiescence-detect timer handle per terminal (loop.call_later).
        self._quiesce_handle: Dict[str, asyncio.TimerHandle] = {}
        # The event loop that owns the quiescence timers. Captured when the
        # first timer is scheduled (on the loop thread). clear_terminal /
        # reset_buffer can run OFF that thread (cleanup_old_data is dispatched
        # via asyncio.to_thread), and TimerHandle.cancel() is not thread-safe,
        # so the cancel is marshaled back onto this loop. See
        # _cancel_quiesce_handle.
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Strong references to in-flight quiescence-detection tasks. asyncio only
        # keeps a WEAK reference to tasks created via loop.create_task, so without
        # this a detection task can be garbage-collected mid-run and silently drop
        # a status transition. Tasks remove themselves on completion.
        self._detect_tasks: set = set()

    async def run(self) -> None:
        """Subscribe to output events and detect status changes.

        ``_process_chunk`` runs provider status detection which, for tmux-backed
        providers, shells out to the ``tmux`` binary via libtmux (a blocking
        ``subprocess`` fork/exec — e.g. kiro's ``get_pane_current_command`` in
        Check 3). Running that inline on the event loop meant every output chunk
        from every worker forked tmux ON the loop; with a few concurrent workers
        streaming, that fork storm froze the whole server (no /health, assign
        POSTs stranded until the MCP client's ~120s timeout). Offload
        ``_process_chunk`` to a worker thread so the loop stays free.

        Chunks are processed one at a time (each ``to_thread`` is awaited before
        the next ``queue.get()``), so per-terminal ordering and the latch's
        read-modify-write sequence are preserved exactly as before.
        """
        # Capture the loop up front, on the loop thread, so the debounce timers
        # scheduled from the worker thread can be marshaled back onto it.
        self._loop = asyncio.get_running_loop()
        queue = bus.subscribe("terminal.*.output")
        logger.info("StatusMonitor started")

        while True:
            try:
                event = await queue.get()
                terminal_id = terminal_id_from_topic(event["topic"])
                await asyncio.to_thread(self._handle_output, terminal_id, event["data"])
            except Exception as e:
                logger.exception(f"Error in StatusMonitor: {e}")

    def _handle_output(self, terminal_id: str, payload: Dict[str, Any]) -> None:
        """Route one ``terminal.*.output`` payload: live output or a viewport replay."""
        if payload.get("replay"):
            self.replay_viewport(terminal_id, payload["data"])
        else:
            self._process_chunk(terminal_id, payload["data"])

    def replay_viewport(self, terminal_id: str, chunk: str) -> None:
        """Detect from a re-attach's viewport snapshot without crediting a pending input (#663).

        The snapshot is the screen as it is when the pipe is re-attached, not
        output of the last input sent. It is detected like any chunk, so an
        idle agent leaves UNKNOWN even when an input is still pending (one that
        went to a dead or replaced window never shows work). But it must not
        count as that input's work: a previous answer still on screen would
        otherwise read as the new turn's COMPLETED. So when an input is pending
        across the replay, its boundary moves past the replayed output, and
        ``started_on_last_input`` keeps waiting for real output, the status
        latched from the replay keeps a generation at or below that boundary
        (so ``status_observation`` does not offer it as the input's result), and the
        PROCESSING arm ``notify_input_sent`` set is restored (a ready status
        latched from the replay would otherwise block that input's genuine
        PROCESSING).

        The pending check is taken under the lock when the replay is processed,
        not when it was published, so an input dispatched in between (its
        ``notify_input_sent`` landing before this chunk) is covered as well.
        """
        with self._lock:
            dispatched = self._dispatch_generation.get(terminal_id)
            credited = dispatched is not None and self._turn_credited_locked(terminal_id)
            turn = self._running_turn.get(terminal_id)
            if turn is not None and turn.verdict == TerminalStatus.COMPLETED:
                # Read before the replay and still held (#2140): it counts as if applied.
                sent_at = self._dispatch_output_generation.get(terminal_id, 0)
                credited = credited or turn.stamp > sent_at
        replay_generation = self._process_chunk(terminal_id, chunk)
        with self._lock:
            current = self._dispatch_generation.get(terminal_id)
            if current is None:
                return
            if current == dispatched and credited:
                return  # the turn had already shown work before the replay
            if self._dispatch_raw_generation.get(terminal_id, 0) >= replay_generation:
                return  # the input was sent after the replay landed
            boundary = self._dispatch_output_generation.get(terminal_id, 0)
            # A status latched from the replay was stamped with the replay's
            # generation, past the boundary the send sampled: status_observation
            # would then offer it as this input's result (send --wait, inbox
            # pickup). Pin it to the boundary so it reads as pre-input.
            if self._status_generation.get(terminal_id, 0) > boundary:
                self._status_generation[terminal_id] = boundary
            turn = self._running_turn.get(terminal_id)
            if turn is not None:
                turn.stamp = min(turn.stamp, boundary)  # the same for an end held from it
            self._dispatch_generation[terminal_id] = self._capture_generation.get(terminal_id, 0)
            ceiling = self._screen_generation_locked(terminal_id)
            self._dispatch_output_generation[terminal_id] = ceiling
            self._dispatch_raw_generation[terminal_id] = self._output_generation.get(terminal_id, 0)
            self._allow_processing_revert[terminal_id] = True
            # Detection of the replay may still be pending (debounced while the
            # terminal was bursting, or at quiescence): pin what it stamps too.
            self._replay_pin[terminal_id] = (ceiling, boundary)

    def _earned_generation_locked(self, terminal_id: str) -> int:
        """Output generation a status stamped now is earned at. Caller holds ``self._lock``.

        Normally the output generation of the last chunk that changed the screen's text
        (#1484): a chunk that changed no cell is buffered and counted as output, but it
        shows nothing happened on the pane, so a ready screen read after it is the screen
        the dispatch found, not the dispatched turn's. While a viewport replay is
        still the newest output and the input pending across it has shown
        nothing since (see ``replay_viewport``), a status detected from it,
        including by a later debounced or quiescence detection, is stamped with
        the boundary that input's send sampled, so ``status_observation`` does
        not offer the replayed screen as that input's result. New output or a
        new input ends the pin.
        """
        pinned_to = self._replay_pinned_to_locked(terminal_id)
        if pinned_to is not None:
            return pinned_to
        self._replay_pin.pop(terminal_id, None)
        return self._screen_generation_locked(terminal_id)

    def _screen_generation_locked(self, terminal_id: str) -> int:
        """Output generation of the last chunk that changed the screen's text (#1484).

        Caller holds ``self._lock``. ``_output_generation`` counts every chunk; this drops
        the chunks since the last one that changed a cell. It is the ONE generation behind
        ``output_generation()`` (what ``GET /terminals/{id}`` reports and what a send samples as
        its dispatch boundary), ``_dispatch_output_generation`` and every status stamp, so the
        three numbers a waiter compares are always in the same units. For a provider read from
        raw output it is ``_output_generation`` itself.

        It never goes down while the terminal is known: ``_output_generation`` and
        ``_unchanged_chunk_run`` are only ever dropped together (``clear_terminal``, a
        ``reset_buffer`` that does not keep the turn), and a chunk either leaves this value
        alone (one more of each) or raises it (the run resets to zero).
        """
        return max(
            0,
            self._output_generation.get(terminal_id, 0)
            - self._unchanged_chunk_run.get(terminal_id, 0),
        )

    def _screen_unchanged_since_dispatch_locked(self, terminal_id: str) -> bool:
        """True while a ready verdict read from the screen could only be the old screen.

        Caller holds ``self._lock``. After ``notify_input_sent(assume_processing=True)`` the
        status is latched PROCESSING without evidence. If no cell has changed since the
        dispatch, the screen is still the one the dispatch found, so what it reads as is the
        previous turn's ready screen. Applying that verdict would consume the dispatch's
        PROCESSING arm and stamp a COMPLETED that the reply, when it comes, cannot refresh
        (an unchanged ready status is not stamped again). A cell change since the dispatch
        ends this: the verdict is read from a screen the dispatch's output has touched.
        """
        if terminal_id not in self._dispatch_latch:
            return False
        dispatched = self._dispatch_generation.get(terminal_id)
        if dispatched is None or self._turn_credited_locked(terminal_id):
            return False
        return self._screen_generation_locked(terminal_id) <= self._dispatch_output_generation.get(
            terminal_id, 0
        )

    def _apply_screen_detection(self, terminal_id: str, provider) -> None:
        """Detect from the pyte screen and apply, unless the screen is still the old one."""
        with self._lock:
            if self._screen_unchanged_since_dispatch_locked(terminal_id):
                return
        self._apply_detection(terminal_id, self._detect_screen(terminal_id, provider))

    def _replay_pinned_to_locked(self, terminal_id: str) -> Optional[int]:
        """The pinned generation while the replay pin holds, else None. Caller holds the lock."""
        pin = self._replay_pin.get(terminal_id)
        if pin is None:
            return None
        ceiling, pinned_to = pin
        # A chunk that changed no cell is not new output here: counted raw, an idle mode block
        # would end the pin before the replay's deferred detection runs, and that detection
        # would then be stamped past the boundary the send sampled.
        generation = self._screen_generation_locked(terminal_id)
        if generation <= ceiling and self._dispatch_output_generation.get(terminal_id) == ceiling:
            return pinned_to
        return None

    def _process_chunk(self, terminal_id: str, chunk: str) -> int:
        """Append chunk to the rolling buffer and (re)detect status.

        Returns the RAW output generation this chunk was counted as (every chunk counts, see
        ``_output_generation``). ``replay_viewport`` uses it to order the chunk against a send.

        Two detection paths share one latch/publish backend (_apply_detection):
        - RAW (default, every provider): regex over the rolling state buffer
          (``state_buffer_max`` bytes, server setting), run on every chunk.
          Unchanged legacy behavior.
        - SCREEN (pyte): when CAO_PYTE_STATUS is on AND the provider opts in
          via supports_screen_detection, the chunk is fed to a per-terminal
          pyte screen and detection runs only on the rising edge (output
          resumed) and at quiescence (output stopped) — see
          _schedule_screen_detection.
        """
        provider = provider_manager.get_provider(terminal_id)
        use_screen = (
            CAO_PYTE_STATUS
            and provider is not None
            and getattr(provider, "supports_screen_detection", False)
        )
        state_buffer_max = get_server_settings()["state_buffer_max"]

        with self._lock:
            buffer = self._buffers.get(terminal_id, "") + chunk
            recorder = getattr(provider, "record_status_chunk", None)
            if callable(recorder):
                recorder(chunk, self._buffer_epochs.get(terminal_id, 0))
            # Acceptance evidence is separate from generic/debounced status.
            # Observe the complete current-generation prefix before eviction,
            # atomically with clear_rolling_buffer's epoch notification.
            observer = getattr(provider, "observe_execution_output", None)
            if callable(observer):
                observer(
                    buffer,
                    self._buffer_epochs.get(terminal_id, 0),
                    truncated=len(buffer) > state_buffer_max,
                )
            if len(buffer) > state_buffer_max:
                buffer = buffer[-state_buffer_max:]
            self._buffers[terminal_id] = buffer
            # The chunk is always in the buffer, and the output generation always advances,
            # so a cached re-check on the old buffer is never reused.
            output_generation = self._output_generation.get(terminal_id, 0) + 1
            self._output_generation[terminal_id] = output_generation
            # With a screen, learn whether the chunk changed any cell. Without one (raw
            # detection) every chunk is activity, as before. A feed that raises counts as
            # activity too: the bookkeeping below runs either way and the error propagates
            # afterwards, as it did when this ran before the feed.
            screen_changed = True
            capture_handle = None
            try:
                if use_screen:
                    screen_changed = self._feed_screen_locked(terminal_id, chunk)
            finally:
                capture_handle = self._note_chunk_activity_locked(terminal_id, screen_changed)
            capture_generation = self._capture_generation.get(terminal_id, 0)

        self._cancel_quiesce_handle(capture_handle)
        if not use_screen:
            # Debounced raw detection: same rising-edge + quiescence pattern as
            # the pyte path.  Detects immediately on the first chunk after quiet
            # (catches PROCESSING transition), then waits for output to settle
            # before re-detecting (catches IDLE/COMPLETED without running costly
            # regex on every single chunk during bursts).
            self._schedule_raw_detection(terminal_id, buffer, capture_generation)
            return output_generation

        self._schedule_screen_detection(terminal_id, provider)
        return output_generation

    def _note_chunk_activity_locked(self, terminal_id: str, screen_changed: bool) -> Optional[Any]:
        """Gate and candidate bookkeeping for one chunk. Caller holds ``self._lock``.

        Returns the pending capture timer handle to cancel (after the lock is released), or
        None. A chunk that changed a cell is real new output: the stale-PROCESSING quiet
        gate keys off it (see STALE_PROCESSING_BUFFER_QUIET_S), and it advances the capture
        generation and kills any pending capture candidate. Output arriving means the
        terminal is demonstrably alive, so a ready verdict sampled before this chunk no
        longer describes it and must not be confirmable by a later read. A chunk that
        changed no cell is none of that (#1367); the very first chunk of a terminal still
        starts the gate's clock.
        """
        capture_handle = None
        if screen_changed or self._buffer_changed_at.get(terminal_id) is None:
            self._buffer_changed_at[terminal_id] = time.monotonic()
        if screen_changed:
            self._unchanged_chunk_run.pop(terminal_id, None)
            self._capture_generation[terminal_id] = self._capture_generation.get(terminal_id, 0) + 1
            self._pending_stale_capture.pop(terminal_id, None)
            self._confirmed_stale_capture_commit.pop(terminal_id, None)
            capture_handle = self._stale_capture_handle.pop(terminal_id, None)
        else:
            self._unchanged_chunk_run[terminal_id] = (
                self._unchanged_chunk_run.get(terminal_id, 0) + 1
            )
        return capture_handle

    def _apply_detection(
        self,
        terminal_id: str,
        detected: TerminalStatus,
        *,
        processing_evidence: bool = True,
        output_generation: Optional[int] = None,
        capture_generation: Optional[int] = None,
        expected_status: Optional[TerminalStatus] = None,
        check_status: bool = False,
        dispatch_latch: bool = False,
        running_turn: Optional[_RunningTurn] = None,
        no_signal: bool = False,
    ) -> bool:
        """Apply the sticky-latch rules to a freshly detected status and publish
        on change. Shared by the raw and pyte detection paths.

        ``dispatch_latch`` marks the PROCESSING applied here as the guess of
        ``notify_input_sent(assume_processing=True)``, in the same critical section.

        ``output_generation`` is the output generation that the verdict was
        read from. When newer output has landed since, the verdict is stale and
        is not applied; the return value is False. Otherwise it is True.
        ``running_turn`` refuses the verdict in the same way when that turn is no longer the
        current one: a message was sent, a status applied or the terminal deleted since.
        ``no_signal`` applies that turn's held end although the terminal shows no status, unless
        a new turn was seen meanwhile.

        Stickiness: once a ready status is latched, refuse downgrades unless
        notify_input_sent() armed a revert. Two kinds of downgrade are blocked:
        1. ready → PROCESSING/UNKNOWN — buffer-eviction / mid-redraw flap.
        2. COMPLETED → IDLE — the response marker evicts before the user marker.
        The arm is consumed only by a genuine PROCESSING transition or an
        init-style non-ready → ready upgrade, never by a ready → ready flap
        (which would block the input's real PROCESSING and let InboxService
        paste into a busy agent).
        """
        with self._lock:
            if (
                output_generation is not None
                and self._output_generation.get(terminal_id, 0) != output_generation
            ):
                return False
            if (
                capture_generation is not None
                and self._capture_generation.get(terminal_id, 0) != capture_generation
            ):
                return False
            if check_status and self._last_status.get(terminal_id) != expected_status:
                return False
            if running_turn is not None and self._running_turn.get(terminal_id) is not running_turn:
                return False
            if running_turn is not None and no_signal:
                if running_turn.ended_at is None:
                    return False
                running_turn.no_signal = True
            # Refresh even if PROCESSING is already cached: after a new input
            # generation, seeing real PROCESSING again is what makes a later
            # quiet-buffer capture eligible for recovery.
            if detected == TerminalStatus.PROCESSING and processing_evidence:
                self._processing_generation[terminal_id] = self._capture_generation.get(
                    terminal_id, 0
                )
                self._note_processing_after_turn_end_locked(terminal_id)
            if detected == TerminalStatus.WAITING_USER_ANSWER:
                self._waiting_generation[terminal_id] = self._capture_generation.get(terminal_id, 0)
            changed = self._apply_detection_locked(terminal_id, detected)
            if dispatch_latch:
                # Marked in the critical section that applies the guess. A verdict can still land
                # after notify_input_sent arms the revert and before this apply. If it consumes the
                # arm, the guess is refused and the marker stays until the next status change or
                # dispatch; until then the rule only skips verdicts read from an unchanged screen.
                self._dispatch_latch.add(terminal_id)
            status_write = _queue_status_transition(terminal_id, detected) if changed else None
            if (
                not changed
                and detected == TerminalStatus.PROCESSING
                and processing_evidence
                and self._last_status.get(terminal_id) == TerminalStatus.PROCESSING
            ):
                # Still PROCESSING on fresh evidence: the cached value is
                # re-earned by this output, so its stamp moves with it. Ready
                # statuses are deliberately NOT re-stamped on an unchanged
                # re-detection -- a full-screen repaint composites the previous
                # turn's completion box and re-parses as the same COMPLETED, and
                # that is exactly the stale reading a stamp must not refresh.
                self._status_generation[terminal_id] = self._earned_generation_locked(terminal_id)
        if changed:
            # Publish outside the lock — subscribers must never be able to
            # re-enter StatusMonitor while the latch state is mid-update.
            bus.publish(f"terminal.{terminal_id}.status", {"status": detected.value})
            logger.info(f"Terminal {terminal_id} status changed: {detected.value}")
            # Off the loop, wait for the row on purpose (see the helper);
            # queued above, so the write order is already fixed.
            _wait_for_status_write_off_loop(status_write)
        return True

    def _apply_detection_locked(self, terminal_id: str, detected: TerminalStatus) -> bool:
        """Sticky-latch core of _apply_detection. Caller MUST hold self._lock.

        Split out so callers that need to validate a precondition and apply in
        ONE critical section (the stale-PROCESSING capture path revalidating its
        generation) can do so without a check-then-apply gap for
        notify_input_sent to slip through. Returns True when the status changed;
        the caller must then queue the change with _queue_status_transition
        while it still holds the lock, and publish it on the bus AFTER
        releasing the lock (see _apply_detection for why).
        """
        last = self._last_status.get(terminal_id)

        # UNKNOWN is "no signal", not a state: never let it overwrite a known
        # status. Mid-turn the screen can momentarily show neither a spinner
        # nor the prompt (e.g. while a tool runs), which the detector reports
        # as UNKNOWN; downgrading a known PROCESSING to UNKNOWN there is a
        # spurious transition (observed live as processing->unknown->completed).
        #
        # Do NOT narrow this to "suppress only when not armed" (to let an
        # armed new turn clear a stale ready status). It does not actually
        # close that window — the rising-edge frame right after a paste still
        # composites the PREVIOUS turn's COMPLETED box, so get_status() reports
        # ready whether or not UNKNOWN is let through — and it opens a worse
        # one: an armed ready->UNKNOWN->ready re-render (torn paste frame, then
        # the prior turn repainted before the new spinner draws) makes the
        # bounce back to COMPLETED a non-ready->ready upgrade that CONSUMES the
        # revert arm. The genuine PROCESSING that follows is then latch-blocked
        # and the terminal reads ready for the entire busy turn — exactly what
        # InboxService must never paste into. See
        # test_armed_unknown_then_ready_rerender_keeps_processing. The initial
        # UNKNOWN (last is None, nothing detected yet) is still allowed through.
        if detected == TerminalStatus.UNKNOWN and last is not None:
            return False

        armed = self._allow_processing_revert.get(terminal_id, False)
        if (
            last in (TerminalStatus.IDLE, TerminalStatus.COMPLETED)
            and detected == TerminalStatus.PROCESSING
        ):
            # A native swarm can start another batch without a new CAO input.
            # Only explicit current-generation provider evidence may revoke the
            # ready latch; generic spinners/redraws retain the existing rules.
            armed = armed or self._has_pending_native_swarm(terminal_id)
        if not armed:
            if last in _STICKY_READY_STATUSES and detected in (
                TerminalStatus.PROCESSING,
                TerminalStatus.UNKNOWN,
            ):
                return False
            if last == TerminalStatus.COMPLETED and detected == TerminalStatus.IDLE:
                return False

        if detected == last:
            return False
        held: Optional[_RunningTurn] = None
        if detected in _STICKY_READY_STATUSES:
            if detected in _TURN_END_STATUSES:
                turn = self._running_turn.get(terminal_id)
                if turn is not None and not turn.new_turn:
                    if self._hold_turn_end_locked(terminal_id, turn, detected):
                        return False
                    held = turn
            # The turn is over, or it stopped at an error or a prompt. Those are never held: after
            # one, the next end belongs to whatever the user or the agent does then.
            self._drop_running_turn_locked(terminal_id)

        self._last_status[terminal_id] = detected
        if detected != TerminalStatus.PROCESSING:
            self._dispatch_latch.discard(terminal_id)
        # Earned now, from whatever output has landed so far (see
        # ``status_observation``). Optimistic latches arrive here too
        # (notify_input_sent(assume_processing=True)); they are stamped with
        # the pre-send generation, which is by construction not newer than the
        # dispatch boundary sampled right after, so they never confirm a send.
        #
        # Two transitions do NOT re-stamp: COMPLETED -> IDLE, and the IDLE ->
        # COMPLETED that returns from it. Once notify_input_sent has armed the
        # latch, COMPLETED -> IDLE is let through, so a swallowed Enter whose echo
        # frame parses IDLE and whose next repaint composites the previous turn's
        # completion box would otherwise re-stamp that old COMPLETED past the
        # dispatch boundary and confirm a send that never happened. That round
        # trip is the same finished turn read twice. Every other way of reaching
        # COMPLETED is stamped, in particular IDLE -> COMPLETED when the IDLE was
        # the pre-dispatch baseline (a fresh worker sits at IDLE after init, and a
        # fast turn can land spinner and answer in one chunk with no PROCESSING
        # detected in between): that IS this task's completion, and refusing it
        # would resubmit the task to a worker that has already done it (round-10
        # review, P2).
        completed_to_idle = last == TerminalStatus.COMPLETED and detected == TerminalStatus.IDLE
        returning_to_completed = (
            last == TerminalStatus.IDLE
            and detected == TerminalStatus.COMPLETED
            and self._idle_from_completed.get(terminal_id, False)
        )
        if completed_to_idle:
            self._idle_from_completed[terminal_id] = True
        else:
            self._idle_from_completed.pop(terminal_id, None)
            if not returning_to_completed:
                self._status_generation[terminal_id] = self._earned_generation_locked(terminal_id)
        if detected == TerminalStatus.PROCESSING:
            self._allow_processing_revert[terminal_id] = False
        elif (
            detected in _STICKY_READY_STATUSES
            and last not in _STICKY_READY_STATUSES
            # A ready status read from a viewport replay is not the pending
            # input's answer: keep its PROCESSING arm (see replay_viewport).
            and self._replay_pinned_to_locked(terminal_id) is None
        ):
            self._allow_processing_revert[terminal_id] = False
        if held is not None:
            self._status_generation[terminal_id] = held.stamp
            # An end from before the last send leaves that send's arm alone, as it does when it is
            # applied before the send. So does one applied without seeing a ready terminal: a new
            # turn that shows up later must still be able to read PROCESSING.
            if held.no_signal or held.stamp <= held.boundary:
                self._allow_processing_revert[terminal_id] = True

        return True

    def _hold_turn_end_locked(
        self, terminal_id: str, turn: _RunningTurn, detected: TerminalStatus
    ) -> bool:
        """Whether a turn end read now may still be the old turn's (#2140). Caller holds the lock.

        Applying it would use up the PROCESSING arm of the message sent while that turn ran:
        the new turn's PROCESSING would then be refused, and the old end would stand as the
        message's result until the next send. The status stays as it is instead, and the
        terminal is read again when the end has settled (``_settle_turn_end``).
        """
        if turn.no_signal:
            return False
        now = time.monotonic()
        # The latest status counts, with the stamp of the first reading. A later one with no
        # PROCESSING in between can be a repaint of the old end, so it is not stamped again, as
        # the latch does not stamp a ready status again.
        turn.read_at = self._earned_generation_locked(terminal_id)
        if turn.verdict is None:
            turn.stamp = turn.read_at
        turn.verdict = detected
        if turn.ended_at is None:
            # The end is on the screen since the last output, not since this read of it.
            changed_at = self._buffer_changed_at.get(terminal_id)
            turn.ended_at = now if changed_at is None else changed_at
            turn.check_at = 0.0
            self._schedule_turn_end_check(terminal_id, turn)
        return now < turn.settles_at()

    def _note_processing_after_turn_end_locked(self, terminal_id: str) -> None:
        """PROCESSING was read while a turn end is held: that end was not the message's.

        After the Enter it is the new turn, whose own end counts at once. Before the Enter no
        new turn can have started, so the old one still runs and its real end is yet to come.
        Either way the held end is history: only a later read that shows ready can end the turn.
        """
        turn = self._running_turn.get(terminal_id)
        if turn is None or turn.ended_at is None:
            return
        turn.new_turn = time.monotonic() >= turn.submit_at
        turn.ended_at = turn.verdict = None
        self._cancel_turn_end_timer_locked(terminal_id)

    def _drop_running_turn_locked(self, terminal_id: str) -> None:
        """Forget the running turn and its timer. Caller holds the lock."""
        self._running_turn.pop(terminal_id, None)
        self._cancel_turn_end_timer_locked(terminal_id)

    def _cancel_turn_end_timer_locked(self, terminal_id: str) -> None:
        timer = self._turn_end_timer.pop(terminal_id, None)
        if timer is not None:
            self._cancel_quiesce_handle(timer[0])

    def _schedule_turn_end_check(self, terminal_id: str, turn: _RunningTurn) -> None:
        """Have the terminal read again when ``turn`` is due, from any thread.

        Event consumers (the inbox, callbacks) need the status published without a poll. There
        is one timer per terminal, and only while an end is held. When the due time moves later
        (``expect_submit``), the timer fires early, finds nothing due and is armed again.
        Without a running loop (unit tests, offline replay) the next ``get_status`` does it.
        """
        loop = self._loop or self._running_loop()
        if loop is None:
            return

        def arm() -> None:
            with self._lock:
                due_at = turn.due_at()
                if self._running_turn.get(terminal_id) is not turn:
                    return
                if due_at is None or due_at == math.inf:
                    return
                timer = self._turn_end_timer.get(terminal_id)
                if timer is not None:
                    if timer[1] <= due_at:
                        return
                    timer[0].cancel()
                # The margin keeps a timer that fires early from finding nothing due.
                delay_s = max(0.0, due_at - time.monotonic()) + 0.05
                handle = loop.call_later(delay_s, self._on_turn_end_due, terminal_id, turn)
                self._turn_end_timer[terminal_id] = (handle, due_at)

        try:
            loop.call_soon_threadsafe(arm)
        except RuntimeError:
            pass  # the loop closed during shutdown

    def _on_turn_end_due(self, terminal_id: str, turn: _RunningTurn) -> None:
        """Timer callback, on the loop; the read can block, so it runs on a worker thread."""
        with self._lock:
            if self._running_turn.get(terminal_id) is not turn:
                return
            self._turn_end_timer.pop(terminal_id, None)
        loop = self._loop or self._running_loop()
        if loop is not None:
            self._spawn_tracked(loop, asyncio.to_thread(self._settle_turn_end, terminal_id, turn))

    def _settle_turn_end(self, terminal_id: str, turn: _RunningTurn) -> None:
        """Read the terminal if ``turn`` is due and apply what it shows, or else the held end.

        A new turn that started since the end was held wins. Runs from the timer and from
        ``get_status``. Nothing is applied once ``turn`` is no longer the current one.
        """
        try:
            self._settle_turn_end_once(terminal_id, turn)
        except Exception:
            # Not lost: the check below is scheduled again.
            logger.exception("Reading the turn end of %s failed", terminal_id)
        self._schedule_turn_end_check(terminal_id, turn)

    def _settle_turn_end_once(self, terminal_id: str, turn: _RunningTurn) -> None:
        with self._lock:
            now = time.monotonic()
            due_at = turn.due_at()
            if self._running_turn.get(terminal_id) is not turn or due_at is None or now < due_at:
                return
            turn.check_at = now + TURN_END_RETRY_S
            last_try = now >= turn.settles_at() + TURN_END_RETRY_LIMIT_S
            buffer = self._buffers.get(terminal_id, "")
            capture_generation = self._capture_generation.get(terminal_id, 0)
            read_at = self._earned_generation_locked(terminal_id)
        detected = self._read_status(terminal_id, buffer)
        if detected == TerminalStatus.PROCESSING:
            self._apply_new_turn(terminal_id, turn, read_at)
            return
        if detected != TerminalStatus.UNKNOWN and self._apply_detection(
            terminal_id, detected, capture_generation=capture_generation, running_turn=turn
        ):
            return
        if not last_try:
            return
        with self._lock:
            if turn.ended_at is None or turn.verdict is None:
                return  # a new turn was seen meanwhile
            if detected != TerminalStatus.UNKNOWN:
                turn.verdict = detected  # the last reading, though newer output has landed
            verdict = turn.verdict
        self._apply_detection(terminal_id, verdict, running_turn=turn, no_signal=True)

    def _apply_new_turn(self, terminal_id: str, turn: _RunningTurn, read_at: int) -> None:
        """Apply a PROCESSING that was read, at generation ``read_at``, after an end was held.

        An end read from newer output than that is not the held one but the new turn's own.
        """
        with self._lock:
            own_end = turn.verdict if turn.read_at > read_at else None
            capture_generation = self._capture_generation.get(terminal_id, 0)
        self._apply_detection(terminal_id, TerminalStatus.PROCESSING, running_turn=turn)
        if own_end is not None:
            self._apply_detection(
                terminal_id, own_end, capture_generation=capture_generation, running_turn=turn
            )

    def _read_status(self, terminal_id: str, buffer: str) -> TerminalStatus:
        """Detect from what this provider's output path reads; UNKNOWN when that fails."""
        try:
            provider = provider_manager.get_provider(terminal_id)
            if CAO_PYTE_STATUS and getattr(provider, "supports_screen_detection", False):
                return self._detect_screen(terminal_id, provider)
            return self._detect_status(terminal_id, buffer)
        except Exception:
            # get_provider raises for a terminal whose row is gone.
            logger.warning("Could not read the status of %s", terminal_id, exc_info=True)
            return TerminalStatus.UNKNOWN

    @staticmethod
    def _has_pending_native_swarm(terminal_id: str) -> bool:
        provider = provider_manager.get_provider(terminal_id)
        return getattr(provider, "has_pending_native_swarm", False) is True

    # ----- pyte rendered-screen detection (edge-debounced) -------------------

    def _feed_screen_locked(self, terminal_id: str, chunk: str) -> bool:
        """Feed a chunk into the terminal's pyte screen. Caller holds the lock.

        Lazily creates the Screen+Stream so pyte is only imported/used when the
        screen path is active for this terminal.

        Returns whether the chunk changed the text of any screen row (#1367). Only the
        rows pyte marked dirty are rendered and compared with their last rendered text, so
        a chunk of mode sequences costs nothing. Any failure to compare reports a change,
        which keeps the old behaviour of counting the chunk as activity.
        """
        scr = self._screens.get(terminal_id)
        fresh = scr is None  # a screen with no history: a blank one has lost nothing
        if scr is None:
            import pyte

            class _StatusScreen(pyte.Screen):
                """Passive compositor with a pyte 0.8.2 private-DSR shim.

                ``pyte.Stream`` dispatches DEC-private device-status reports
                (for example ``CSI ? 6 n``) as
                ``report_device_status(..., private=True)``, but the released
                0.8.2 ``Screen.report_device_status`` signature accepts only
                ``mode``. Modern TUIs, including Kimi Code 2.1.x, emit those
                queries during ordinary redraws, so an otherwise harmless DSR
                used to raise ``TypeError`` and abort this chunk before screen
                detection was scheduled.

                CAO uses pyte only as a passive renderer; it never feeds the
                terminal responses generated by DSR back to the provider. A
                private DSR therefore has no useful side effect here and can be
                ignored safely. Non-private DSR keeps pyte's normal behaviour.
                """

                def report_device_status(self, mode: int, **kwargs) -> None:
                    if kwargs.get("private"):
                        return
                    super().report_device_status(mode)

                def report_device_attributes(self, *modes: int, **kwargs) -> None:
                    # ``pyte.Stream`` also forwards every CSI parameter in a
                    # device-attributes sequence positionally. pyte 0.8.2's
                    # Screen method accepts at most one, so a VT-style
                    # ``CSI ? 1 ; 2 c`` / ``CSI 1 ; 2 c`` frame otherwise
                    # raises before the rest of the TUI redraw is composited.
                    # CAO never wires Screen.write_process_input back to the
                    # provider, so DA replies have no useful side effect here;
                    # consume the query/response shape exactly like private DSR.
                    return

                def set_margins(
                    self, top: Optional[int] = None, bottom: Optional[int] = None, **kwargs
                ) -> None:
                    # ``CSI ? Pm r`` is xterm's restore-DEC-private-modes, not
                    # DECSTBM. pyte 0.8.2 dispatches it here with private=True,
                    # which its set_margins does not accept; as with private
                    # DSR/DA above, a passive compositor ignores it.
                    if kwargs.get("private"):
                        return
                    # An omitted or zero DECSTBM parameter means its default:
                    # top 1, bottom the last line. So ``CSI ; r`` (and
                    # ``CSI 0 ; 0 r``) resets the scroll region to the full
                    # screen in xterm and tmux, and ``CSI 5 ; r`` is 5..end.
                    # pyte 0.8.2 parses the empty parameters as ``(0, 0)``, reads
                    # that as a one-row region, ignores it, and keeps the
                    # PREVIOUS region, so a later cursor-down stops at the old
                    # bottom margin. agy 1.5.0 ends its ready frame with
                    # ``CSI 1;46 r ... CSI ; r`` and then moves down to its
                    # footer row: under the stale margin "? for shortcuts"
                    # landed four rows too high and the old "esc to cancel"
                    # stayed on the bottom row, so the screen read PROCESSING
                    # after agy was idle and init timed out.
                    #
                    # This shim serves every screen-detecting provider. Like any
                    # accepted DECSTBM it homes the cursor, now also on an empty
                    # or zero ``CSI r`` (pyte's own reset path did not), which is
                    # what a VT terminal does.
                    top = top or 1
                    bottom = bottom or self.lines
                    if (top, bottom) == (1, self.lines):
                        super().set_margins()
                        self.cursor_position()
                        return
                    super().set_margins(top, bottom)

            class _StatusStream(pyte.Stream):
                """pyte 0.8.2 stream with HPA bound to its real final byte.

                HPA (horizontal position absolute) is ``CSI Pn ```, as in the
                DEC VT510 manual and tmux. pyte 0.8.2 (and its master) binds
                HPA to ``'`` instead, so ``CSI 3 ``` is dropped and the column
                is not reset. agy sends it after a line feed in place of a
                carriage return; with it dropped the column keeps growing, the
                text wraps at the screen width, and the composite drifts rows
                below the real pane. agy then moves the cursor down by a
                relative amount from the wrong row, so its ready footer lands
                on a different row from the one it redraws, and the old
                ``esc to cancel`` footer survives below it, in the composite
                only. HPA moves to a column exactly as CHA does, so it maps to
                the same ``cursor_to_column``. The copy leaves pyte's global
                table alone, and a pyte that binds HPA itself maps it to the
                same method.
                """

                csi = {**pyte.Stream.csi, "`": "cursor_to_column"}

                def _parser_fsm(self):
                    """Consume string controls (DCS, SOS, PM, APC) and draw nothing.

                    pyte 0.8.2 has no state for ``ESC P`` (and ``ESC X``, ``ESC ^``,
                    ``ESC _``): it drops the two bytes and draws the payload as text
                    at the cursor. Claude Code wraps its desktop notification for
                    tmux as ``ESC P tmux; ESC ESC ] 9 ; ... BEL ESC \\``, which tmux
                    draws nothing for, so the text landed on the row under the
                    cursor, the ``1. Yes`` row of a permission dialog (#2072).
                    Only an ESC received at the ground state starts a string, so an
                    ``ESC P`` inside an OSC payload or a CSI stays pyte's. The ESC is
                    held until the next character, which may arrive in the next
                    chunk, and passed on with it when it starts no string. Inside a
                    string ``ESC \\`` ends it, ``ESC ESC`` (tmux's doubled ESC) and
                    BEL do not, CAN or SUB cancels it, and an ESC before any other
                    character ends it and starts that escape sequence, so a lost
                    terminator cannot hide the output that follows. The parser
                    yields true only at the ground state, as pyte's does, so
                    ``feed`` never draws string contents as plain text.
                    """
                    parser = super()._parser_fsm()
                    send = parser.send
                    ground = next(parser)
                    introducers = frozenset("PX^_")
                    while True:
                        char = yield ground
                        if char != "\x1b" or not ground:
                            ground = send(char)
                            continue
                        char = yield None  # the ESC is held until the next character
                        while char in introducers:
                            char = None
                            while True:
                                inner = yield None
                                if inner == "\x1b":
                                    inner = yield None
                                    if inner == "\x1b":
                                        continue
                                    if inner != "\\":
                                        char = inner
                                    break
                                if inner in "\x18\x1a":
                                    break
                        if char is not None:
                            send("\x1b")
                            ground = send(char)

            screen = _StatusScreen(PYTE_SCREEN_COLS, PYTE_SCREEN_ROWS)
            stream = _StatusStream(screen)
            scr = (screen, stream)
            self._screens[terminal_id] = scr
        try:
            scr[1].feed(chunk)
        finally:
            # The comparison below consumes dirty. Invalidate first, including
            # when a feed raised after a partial write or resized the screen.
            if scr[0].dirty:
                self._screen_displays.pop(terminal_id, None)
        try:
            changed = self._screen_text_changed_locked(terminal_id, scr[0], len(chunk), fresh)
            if fresh and not changed:
                self._screen_displays[terminal_id] = [" " * scr[0].columns] * scr[0].lines
            return changed
        except Exception:
            logger.debug("screen change check failed for %s", terminal_id, exc_info=True)
            self._screen_rows.pop(terminal_id, None)
            return True

    def _screen_text_changed_locked(
        self, terminal_id: str, rendered, chunk_len: int, fresh: bool = False
    ) -> bool:
        """Whether the chunk just fed changed the text of any row. Caller holds the lock.

        Only the rows pyte marked dirty are read, and each row's text is compared with what
        it read the last time. Three cases are not compared row by row, so the check never
        costs more than a small multiple of feeding the chunk:

        - No row is dirty (a mode block): nothing changed, and nothing is read.
        - The rows to read hold more cells than ``SCREEN_COMPARE_CELLS_PER_CHAR`` per
          character of the chunk, plus a floor (a scroll or a repaint of a full screen
          dirties every row for a one-line chunk): the chunk counts as a change, as it did
          before this check existed, and the text on record is marked unknown.
        - The text on record is unknown (a first chunk, a failed comparison, or a repaint
          above): every row is read, not only the dirty ones, once the cell budget allows.
          A row nobody rewrites would otherwise stay unrecorded and its later erase would
          compare equal. While the screen is too full to read within the budget, each chunk
          that dirties a row counts as a change. Once it is rebuilt, the chunk that rebuilt
          it counts as a change too: there was nothing to compare it with, and a reset that
          blanks the screen would otherwise read as rows equal to "never written". The
          first chunk of a new screen (``fresh``) is the exception: it has no text to lose.
        """
        dirty = rendered.dirty
        if not dirty:
            return False
        rows = self._screen_rows.get(terminal_id)
        to_read = dirty if rows is not None else range(rendered.lines)
        budget = SCREEN_COMPARE_CELLS_PER_CHAR * chunk_len + SCREEN_COMPARE_CELLS_FLOOR
        cells = 0
        for y in to_read:
            cells += len(rendered.buffer[y])
            if cells > budget:
                dirty.clear()
                self._screen_rows[terminal_id] = None
                return True
        unknown = rows is None and not fresh
        if rows is None:
            rows = self._screen_rows[terminal_id] = {}
        else:
            to_read = sorted(dirty)
        dirty.clear()
        # With no text on record for a screen that has had output, nothing says the rows did
        # not change: a reset that blanks it reads as rows equal to "never written". A dirty
        # row is a change.
        changed = unknown
        for y in to_read:
            # The row's text: its written cells, keyed by column. pyte stores only written
            # cells, so this costs what the row holds, not the screen width. Blank cells
            # are left out so that "erased" and "never written" agree.
            text = {x: c.data for x, c in rendered.buffer[y].items() if c.data != " "}
            if text != rows.get(y, {}):
                rows[y] = text
                changed = True
        return changed

    def _screen_lines(self, terminal_id: str) -> Tuple[Optional[List[str]], str]:
        """Render the terminal's composited pyte screen under the lock.

        Returns ``(lines, buffer)``. ``lines`` is None when the render itself
        failed — distinct from an empty list (no screen yet, or a blank one), so
        a caller can take the raw-buffer fallback only for a real failure.
        """
        with self._lock:
            scr = self._screens.get(terminal_id)
            buffer = self._buffers.get(terminal_id, "")
            try:
                if scr is None:
                    return [], buffer
                if terminal_id not in self._screen_displays:
                    self._screen_displays[terminal_id] = scr[0].display
                return self._screen_displays[terminal_id].copy(), buffer
            except Exception:
                # pyte can transiently hold zero-length cell data while rendering
                # complex TUI redraws. Report the failure so status detection can
                # fall back to the raw buffer instead of letting the quiescence
                # callback tear down status monitoring.
                logger.exception(
                    "Error rendering screen status for %s; falling back to raw buffer",
                    terminal_id,
                )
                return None, buffer

    def get_screen_text(self, terminal_id: str, max_rows: int = 25) -> Optional[str]:
        """Return the bottom of the terminal's rendered pyte screen as text.

        This is the text a person sees (non-blank rows with trailing space
        removed, last ``max_rows``). With the default ``max_rows`` it matches
        the region Claude Code's screen WAITING rule reads (``rows[-25:]``).
        Other providers may read a different region (Codex reads the whole
        rendered screen), as may the capture-pane and ``seed_from_viewport``
        recoveries. Returns ``None`` when the terminal has no screen (pyte
        status is off, or the provider has no screen detection), when the
        render failed, or when the screen is blank, so a caller can fall back
        to the raw buffer.
        """
        lines, _buffer = self._screen_lines(terminal_id)
        if not lines:
            return None
        rows = [ln.rstrip() for ln in lines if ln.strip()]
        if not rows:
            return None
        return "\n".join(rows[-max_rows:])

    def _detect_screen(
        self, terminal_id: str, provider: Optional["BaseProvider"]
    ) -> TerminalStatus:
        """Detect status from the terminal's composited pyte screen."""
        rendered, buffer = self._screen_lines(terminal_id)
        fallback_buffer: Optional[str] = None if rendered is not None else buffer
        lines: List[str] = rendered or []
        if fallback_buffer is not None:
            if provider is None:
                return TerminalStatus.UNKNOWN
            try:
                return provider.get_status(fallback_buffer)
            except Exception:
                logger.exception("Error detecting fallback status for %s", terminal_id)
                return TerminalStatus.UNKNOWN
        if not lines or provider is None:
            return TerminalStatus.UNKNOWN
        try:
            return provider.get_status_from_screen(lines)
        except Exception:
            # Full traceback: screen detectors are new and can trip on
            # unexpected TUI frames; the stack makes such regressions debuggable.
            logger.exception(f"Error detecting screen status for {terminal_id}")
            return TerminalStatus.UNKNOWN

    def _schedule_screen_detection(self, terminal_id: str, provider) -> None:
        """Edge-debounce detection on the pyte screen.

        Rising edge (first chunk after quiet) → detect immediately (catches the
        PROCESSING transition the instant work resumes). Quiescence (no new
        chunk for PYTE_QUIESCENCE_DELAY_S) → detect again (the TUI repaint has
        settled, so the screen shows the true end state). Detection NEVER runs
        mid-burst, which is what eliminates the flaps naive per-chunk rendered
        detection produces.
        """
        loop = self._loop or self._running_loop()
        if loop is None:
            # No event loop (unit tests / offline replay): detect immediately
            # on the current screen — deterministic, no timing.
            self._apply_screen_detection(terminal_id, provider)
            return

        with self._lock:
            was_bursting = self._bursting.get(terminal_id, False)
            self._bursting[terminal_id] = True
            handle = self._quiesce_handle.pop(terminal_id, None)
        self._cancel_quiesce_handle(handle)

        if not was_bursting:
            self._apply_screen_detection(terminal_id, provider)
        else:
            self._midburst_processing_probe(terminal_id, provider)

        self._arm_quiesce_timer(loop, terminal_id, self._on_screen_quiescent, provider)

    def _midburst_processing_probe(self, terminal_id: str, provider) -> None:
        """Catch a busy turn whose TUI never goes quiet.

        A spinner redrawn every second keeps the terminal bursting for the whole
        turn, so neither edge fires while the agent works and the rising-edge
        frame (composited before the spinner drew) leaves a ready status latched.
        While bursting and not yet PROCESSING, probe the rendered screen at most
        every PYTE_MIDBURST_PROBE_S and apply ONLY a PROCESSING verdict: a
        half-drawn frame can plausibly show a spinner, but it can also show a
        stale ready box, so ready statuses still wait for quiescence.

        The probe asks ``provider.probe_processing_from_screen()``, a pure
        predicate, NOT the full detector: ignoring a detector's verdict does not
        undo what the detector did to reach it. minimax_code's get_status()
        commits ``_last_completion_identity``/``_last_completion_buffer_epoch``
        and clears ``_awaiting_turn`` before returning COMPLETED, and grok_cli's
        sets ``_turn_activity_seen`` — run against a mid-redraw frame whose
        verdict is then dropped, that bookkeeping still lands, and a completion
        waiter can finish the next turn on stale output. So the probe is
        restricted to providers that opt in with
        ``supports_midburst_processing_probe`` and promise a side-effect-free
        predicate; everyone else keeps edge-only detection.

        The "already PROCESSING, nothing to add" skip is keyed on PROCESSING
        being OBSERVED in this turn (``_processing_observed_this_turn_locked``),
        not on the status field reading PROCESSING. ``assume_processing_on_dispatch``
        publishes PROCESSING from the paste onward with ``processing_evidence=False``
        — an optimistic latch, not an observation — so keying on the field alone
        silently disabled the probe for exactly the turn it covers (#814). The
        turn, not the chunk, is the unit: a key of "stamped at the current capture
        generation" is true only inside the chunk that stamped it and never on the
        next, so it silently removed the skip instead and the probe ran every
        PYTE_MIDBURST_PROBE_S for the whole busy turn.
        """
        if provider is None or not getattr(provider, "supports_midburst_processing_probe", False):
            return

        now = time.monotonic()
        with self._lock:
            generation = self._capture_generation.get(terminal_id, 0)
            if self._processing_observed_this_turn_locked(terminal_id):
                return
            last_probe = self._midburst_probe_at.get(terminal_id)
            if last_probe is not None and now - last_probe < PYTE_MIDBURST_PROBE_S:
                return
            self._midburst_probe_at[terminal_id] = now

        lines, _ = self._screen_lines(terminal_id)
        if not lines:
            # Render failed or the screen is empty: no evidence, no verdict. The
            # raw-buffer fallback _detect_screen uses is deliberately NOT taken
            # here — it would run a full detector for a probe.
            return
        try:
            busy = provider.probe_processing_from_screen(lines)
        except Exception:
            logger.exception("Error probing mid-burst status for %s", terminal_id)
            return
        if busy:
            self._apply_detection(
                terminal_id, TerminalStatus.PROCESSING, capture_generation=generation
            )

    def _processing_observed_this_turn_locked(self, terminal_id: str) -> bool:
        """True when the cached PROCESSING was earned by THIS turn's output.

        Caller MUST hold ``self._lock``. The latch field carries two meanings —
        observed, and asserted optimistically by ``notify_input_sent`` — and only
        the ``_processing_generation`` stamp tells them apart (#814). A stamp is
        this turn's when it is newer than the generation recorded at dispatch:
        every chunk of the turn advances the capture generation past that mark,
        while a stamp at or below it came from a frame rendered before any of
        this turn's output. Every reader that wants to stop looking because the
        terminal is "already busy" goes through here; the field alone is not
        evidence.
        """
        if self._last_status.get(terminal_id) != TerminalStatus.PROCESSING:
            return False
        observed_at = self._processing_generation.get(terminal_id)
        if observed_at is None:
            return False
        return observed_at > self._dispatch_generation.get(terminal_id, 0)

    def _on_screen_quiescent(self, terminal_id: str, provider) -> None:
        """Quiescence timer fired: output stopped, so the screen has settled.

        Fires on the loop; offload the (potentially blocking) screen detection
        to a worker thread so the loop stays free.
        """
        with self._lock:
            self._bursting[terminal_id] = False
            self._quiesce_handle.pop(terminal_id, None)

        async def _detect_and_apply() -> None:
            with self._lock:
                if self._screen_unchanged_since_dispatch_locked(terminal_id):
                    return
            detected = await asyncio.to_thread(self._detect_screen, terminal_id, provider)
            self._apply_detection(terminal_id, detected)

        loop = self._loop or self._running_loop()
        if loop is None:
            self._apply_screen_detection(terminal_id, provider)
        else:
            self._spawn_tracked(loop, _detect_and_apply())

    def _schedule_raw_detection(
        self, terminal_id: str, buffer: str, capture_generation: int
    ) -> None:
        """Edge-debounce detection on the raw rolling buffer.

        Detects on every chunk while the terminal is in a ready/armed state
        (to catch the IDLE→PROCESSING transition immediately). Once PROCESSING
        is observed, switches to quiescence-only detection (the busy→ready
        transition only matters after output settles). This prevents queue
        overflow during sustained output while ensuring InboxService never
        pastes into a busy terminal.

        Runs on a StatusMonitor worker thread (``run`` dispatches
        ``_process_chunk`` via ``asyncio.to_thread``), so the blocking
        ``_detect_status`` (which shells out to tmux) executes off the event
        loop. The quiescence timer is loop-affine, so it is armed on the
        captured loop via ``call_soon_threadsafe`` rather than the current
        thread's (nonexistent) loop.
        """
        loop = self._loop or self._running_loop()
        if loop is None:
            # No loop ever captured (unit tests / offline replay): detect
            # inline and skip the debounce timer.
            self._apply_detection(
                terminal_id,
                self._detect_status(terminal_id, buffer),
                capture_generation=capture_generation,
            )
            return

        with self._lock:
            was_bursting = self._bursting.get(terminal_id, False)
            self._bursting[terminal_id] = True
            handle = self._quiesce_handle.pop(terminal_id, None)
            last_status = self._last_status.get(terminal_id)
            # The dispatch latch reads PROCESSING before any evidence (#814): a
            # field-keyed debounce would stop looking at exactly the chunks that
            # carry the turn's real PROCESSING marker.
            latched_unobserved = (
                last_status == TerminalStatus.PROCESSING
                and not self._processing_observed_this_turn_locked(terminal_id)
            )
        self._cancel_quiesce_handle(handle)

        # While terminal is ready/armed, detect on every chunk so the
        # IDLE→PROCESSING transition is never missed (prevents stale-IDLE
        # delivery by InboxService). Once PROCESSING is observed, debounce.
        if (
            not was_bursting
            or last_status in _STICKY_READY_STATUSES
            or last_status is None
            or latched_unobserved
        ):
            detected = self._detect_status(terminal_id, buffer)
            self._apply_detection(terminal_id, detected, capture_generation=capture_generation)

        self._arm_quiesce_timer(loop, terminal_id, self._on_raw_quiescent)

    def _arm_quiesce_timer(self, loop, terminal_id: str, callback, *cb_args) -> None:
        """Schedule the quiescence timer on ``loop`` from any thread.

        ``loop.call_later`` is not thread-safe and this may run on a worker
        thread, so marshal the scheduling onto the loop with
        ``call_soon_threadsafe``. The resulting TimerHandle is stored from
        inside the marshaled closure (still on the loop thread) so cancel
        marshaling in ``_cancel_quiesce_handle`` stays correct. ``cb_args``
        are extra positional args passed to ``callback`` after ``terminal_id``.
        """

        def _arm() -> None:
            # Runs on the loop thread (via call_soon_threadsafe), so it is safe
            # to cancel a prior TimerHandle directly here. Cancel any existing
            # timer for this terminal BEFORE arming the new one: if several
            # chunks arrive in quick succession their _arm closures are queued
            # together, and without this the later closure would overwrite
            # _quiesce_handle while leaving the earlier timer live — two timers
            # then fire, and a stale one firing mid-burst causes early/duplicate
            # quiescence detections and status flaps. One outstanding timer per
            # terminal, always the latest.
            with self._lock:
                prior = self._quiesce_handle.get(terminal_id)
                if prior is not None:
                    prior.cancel()
                handle = loop.call_later(PYTE_QUIESCENCE_DELAY_S, callback, terminal_id, *cb_args)
                self._quiesce_handle[terminal_id] = handle

        try:
            loop.call_soon_threadsafe(_arm)
        except RuntimeError:
            # Loop closed during shutdown — quiescence re-detect is moot.
            pass

    def _on_raw_quiescent(self, terminal_id: str) -> None:
        """Quiescence timer fired for raw path: re-detect from current buffer.

        Fires on the event loop (via call_later), so the blocking
        ``_detect_status`` is offloaded to a worker thread to keep the loop
        free — a tmux ``get_pane_current_command`` here would otherwise fork
        on the loop.
        """
        with self._lock:
            self._bursting[terminal_id] = False
            self._quiesce_handle.pop(terminal_id, None)
            buffer = self._buffers.get(terminal_id, "")
            capture_generation = self._capture_generation.get(terminal_id, 0)
            status = self._last_status.get(terminal_id)

        def apply(detected: TerminalStatus) -> None:
            self._apply_detection(
                terminal_id,
                detected,
                capture_generation=capture_generation,
                expected_status=status,
                check_status=True,
            )

        async def _detect_and_apply() -> None:
            detected = await asyncio.to_thread(self._detect_status, terminal_id, buffer)
            apply(detected)

        loop = self._loop or self._running_loop()
        if loop is None:
            apply(self._detect_status(terminal_id, buffer))
        else:
            self._spawn_tracked(loop, _detect_and_apply())

    def _spawn_tracked(self, loop, coro) -> None:
        """Create a task on ``loop`` and hold a strong reference until it
        finishes, so asyncio's weak task references can't GC it mid-run."""
        task = loop.create_task(coro)
        self._detect_tasks.add(task)
        task.add_done_callback(self._detect_tasks.discard)

    @staticmethod
    def _running_loop() -> Optional[asyncio.AbstractEventLoop]:
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _cancel_quiesce_handle(self, handle: Optional[asyncio.TimerHandle]) -> None:
        """Cancel a quiescence timer safely from any thread.

        The timer is an asyncio.TimerHandle owned by ``self._loop``.
        TimerHandle.cancel() mutates loop-internal scheduling state and is NOT
        thread-safe, yet clear_terminal/reset_buffer can run off the loop thread
        (cleanup_old_data is dispatched via asyncio.to_thread). Marshal the
        cancel onto the owning loop with call_soon_threadsafe unless we are
        already on it.
        """
        if handle is None:
            return
        loop = self._loop
        if loop is None:
            handle.cancel()  # no loop ever captured (unit/offline path) — safe
            return
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            handle.cancel()
        else:
            try:
                loop.call_soon_threadsafe(handle.cancel)
            except RuntimeError:
                pass  # loop already closed during shutdown — the timer is moot

    def output_generation(self, terminal_id: str) -> int:
        """Return the terminal's current OUTPUT generation: the screen generation.

        Advances in exactly one place: ``_process_chunk``, when a chunk of output
        from the terminal lands AND it changes the screen (every chunk, for a provider
        read from raw output). A chunk that changes no cell, such as agy's idle block of
        terminal-mode sequences, leaves it alone. It does NOT advance in
        ``notify_input_sent``, so a value strictly greater than one sampled at a dispatch
        boundary means the terminal changed what is on screen after that boundary; in
        particular a redelivery's own arm cannot make it read that way.

        This is the one counter of the three numbers a waiter compares: the dispatch
        boundary a send samples (``terminal_service.dispatch_input``), the stamp a status
        was earned at (``status_observation``) and this value. They are all counted in
        the same units, and the value never goes down while the server knows the
        terminal, which is why a value below a sampled boundary can only mean that the
        server restarted. A counter that counted chunks the stamp does not (an idle block
        moves a raw count and no stamp) would let a send that never reached the pane look
        like output after it, once a waiter's grace ran out (#1486 review).

        What that does and does not prove: it proves the FIFO reader delivered a
        chunk that changed the screen after the sample, not that the chunk belongs to
        the dispatched task.
        A late startup frame (spinner redraw, MCP startup line) landing after the
        sample but before the pasted keys reach the pane counts too. That is the
        same approximation the rolling-buffer status detection already makes --
        it parses whatever bytes have landed since the clear -- and it is the
        conservative side of the previous defect, where a real completion was
        rejected. Callers gate a started STATUS on this; they do not treat the
        counter alone as completion evidence.

        This exists because a status VALUE cannot carry recency information.
        ``notify_input_sent`` deliberately leaves ``_last_status`` alone while
        arming the revert, so a ready status cached BEFORE a send is
        indistinguishable from one earned after it — the defect PR #566 hit when
        a pre-dispatch COMPLETED satisfied delivery confirmation instantly.

        The boundary must be sampled INSIDE the send, after the monitor is armed
        and the rolling buffer cleared but before any key reaches the pane (see
        ``terminal_service.dispatch_input``). Sampling after the send returns is
        too late: ``send_keys`` includes the provider's submit delay, during which
        a fast worker can emit and complete, and those chunks would then sit
        inside the baseline -- a genuine completion would read as pre-dispatch
        and the worker would be resubmitted to and finally torn down.

        Read-only and lock-guarded. Returns 0 for an unknown terminal, which is
        below any real generation and so never reads as "something happened".

        NOT meaningful for event-inbox backends (herdr): they start no FIFO
        reader, so ``_process_chunk`` never runs and this never advances.
        ``get_status`` derives their status on demand instead, which is why they
        have no staleness problem to solve and callers must not gate on this for
        them.
        """
        with self._lock:
            return self._screen_generation_locked(terminal_id)

    def cached_status(self, terminal_id: str) -> Optional[TerminalStatus]:
        """The last status applied to this terminal, or ``None`` if none ever was.

        A pure read of the in-memory table under its lock: it re-detects nothing, captures
        no pane, forks nothing, writes nothing and publishes nothing. ``get_status`` and
        ``status_observation`` can do all of those, so a caller that must stay cheap and
        side-effect free (a snapshot built for every event) reads this instead.

        It is the *last applied* reading, which is not always what ``get_status`` returns:

        - ``get_status`` flips a cached IDLE/COMPLETED to PROCESSING while a native swarm
          is pending; this does not.
        - ``get_status`` re-detects a cached PROCESSING (or WAITING_USER_ANSWER) from the
          buffer, and may recover it from a quiet pane with ``capture-pane`` (#558). This
          does not, so a stuck PROCESSING keeps its last reading until something calls
          ``get_status``.
        - A terminal the monitor has never applied a status to is ``None`` here, where
          ``get_status`` gives ``UNKNOWN``.

        On an event-inbox backend (herdr) nothing feeds the table, so this is ``None``
        there; those statuses are derived on demand and cannot be read without a shell-out.
        """
        with self._lock:
            return self._last_status.get(terminal_id)

    def status_observation(self, terminal_id: str) -> "StatusObservation":
        """Return the terminal's applied status together with the output generation it was earned at.

        ``get_status`` answers *what* the status is; this answers *what output it
        came from*. The pair is what a caller needs to decide whether a status is
        evidence for a particular dispatch: a status counts for a send only when
        its own ``output_generation`` is strictly greater than the generation
        sampled at that send's dispatch boundary (``dispatch_input``). Reading
        ``get_status()`` and ``output_generation()`` separately cannot establish
        that -- a COMPLETED latched from provider startup stays cached while an
        unrelated spinner redraw advances the counter, and the two reads then
        pair a pre-dispatch value with post-dispatch output (PR #566, round 9).

        Runs ``get_status`` first so the cached-PROCESSING fresh re-detections it
        performs are applied (and stamped) before the pair is read under the
        lock. The observation reports the APPLIED value: when a fresh detection
        is refused by the sticky latch, the applied status, not the refused one,
        is what every other reader sees, and it is the conservative choice here.

        Event-inbox backends (herdr) derive status on demand and never advance
        the output generation; for them the generation is reported as ``None``
        and callers must judge recency another way (see
        ``terminal_service._wait_for_post_dispatch_start``).
        """
        from cli_agent_orchestrator.backends.registry import get_backend

        status = self.get_status(terminal_id)
        if get_backend().supports_event_inbox():
            return StatusObservation(status, None)
        with self._lock:
            if terminal_id not in self._last_status:
                # No detection has ever been applied/stamped for this terminal --
                # there is no turn stamp to pair, so trust whatever get_status()
                # just computed (e.g. a persisted or natively-derived verdict)
                # instead of defaulting to UNKNOWN for a status that is actually
                # known.
                return StatusObservation(status, self._status_generation.get(terminal_id, 0))
            applied = self._last_status.get(terminal_id, TerminalStatus.UNKNOWN)
            return StatusObservation(applied, self._status_generation.get(terminal_id, 0))

    def started_on_last_input(self, terminal_id: str) -> bool:
        """True when the terminal has shown work on the last input sent to it.

        A ready status latched before an input stays cached after it until the
        monitor sees the new turn, so IDLE or COMPLETED alone cannot say whether
        the terminal has finished that input or has not started it yet. This
        answers the second question for the delegation callback: forwarding a
        terminal's last response in that window would forward the previous
        turn's answer.

        Pipe-pane backends (tmux) count any of: PROCESSING or
        WAITING_USER_ANSWER observed from output that landed after the input
        (the same stamps ``_processing_observed_this_turn_locked`` reads), or a
        COMPLETED earned from such output (a fast turn can reach COMPLETED with
        no PROCESSING detected in between). IDLE earned after the input does
        not count: a PROCESSING -> IDLE re-read of the old prompt is not
        evidence that the input ran. The optimistic PROCESSING latch of
        ``assume_processing_on_dispatch`` stamps neither, so it does not count.

        Event-inbox backends (herdr) feed no output here, so they count a
        native PROCESSING or WAITING_USER_ANSWER report (``note_native_activity``)
        made after the input. A turn that herdr never reports as working reads
        as not started, which is the safe side for the callback: it waits, up
        to its pickup timeout, instead of forwarding the previous answer.

        A terminal that has had no input since this monitor started tracking it
        (a fresh terminal, or state lost on restart) reads as started, because
        there is no newer input it could still be about to start.

        Thread Safety:
            Lock-guarded; safe from any thread.
        """
        from cli_agent_orchestrator.backends.registry import get_backend

        native = get_backend().supports_event_inbox()
        with self._lock:
            if native:
                sent_at = self._input_sent_at.get(terminal_id)
                if sent_at is None:
                    return True
                active_at = self._native_activity_at.get(terminal_id)
                return active_at is not None and active_at > sent_at
            return self._turn_credited_locked(terminal_id)

    def _turn_credited_locked(self, terminal_id: str) -> bool:
        """Pipe-pane half of ``started_on_last_input``. Caller holds ``self._lock``."""
        dispatched = self._dispatch_generation.get(terminal_id)
        if dispatched is None:
            return True
        if self._processing_generation.get(terminal_id, dispatched) > dispatched:
            return True
        if self._waiting_generation.get(terminal_id, dispatched) > dispatched:
            return True
        completed = self._last_status.get(terminal_id) == TerminalStatus.COMPLETED
        earned_at = self._status_generation.get(terminal_id, 0)
        return completed and earned_at > self._dispatch_output_generation.get(terminal_id, 0)

    def last_input_at(self, terminal_id: str) -> Optional[float]:
        """``time.monotonic()`` at the last ``notify_input_sent``, or None if none was seen.

        Lets a caller bound how long it waits for ``started_on_last_input``:
        an input that is never picked up (a lost paste, a swallowed Enter)
        never shows work.

        Thread Safety:
            Lock-guarded; safe from any thread.
        """
        with self._lock:
            return self._input_sent_at.get(terminal_id)

    def note_native_activity(self, terminal_id: str) -> None:
        """Record that an event-inbox backend reported the terminal working or blocked.

        herdr reports agent state on its own event socket rather than through
        terminal output, so ``started_on_last_input`` cannot see the turn
        start from output generations. ``HerdrInboxService`` calls this for
        every ``working`` or ``blocked`` report of a managed pane.

        Thread Safety:
            Lock-guarded; safe from any thread, including the event loop.
        """
        with self._lock:
            self._native_activity_at[terminal_id] = time.monotonic()

    def notify_input_sent(
        self,
        terminal_id: str,
        *,
        assume_processing: bool = False,
        busy: bool = False,
    ) -> None:
        """Arm the next PROCESSING transition.

        Call before any send_keys / paste that initiates a new processing
        cycle (terminal_service.send_input, provider.initialize warm-up
        and CLI-launch keystrokes). Without this, a previously-latched
        IDLE/COMPLETED would block the genuine PROCESSING transition.

        ``busy`` marks a message sent to a terminal that does not read ready. If a turn was observed
        running, that turn's end can be read after this call, and is then held (see
        ``_hold_turn_end_locked``). The caller must then report the Enter with ``expect_submit``;
        the hold stays open until it does. A PROCESSING only assumed at an earlier dispatch is no
        running turn, so a resend to an agent that never started does not delay its reply. Any
        further input, such as a key press, keeps the running turn and an end that is held.
        """
        with self._lock:
            turn = self._running_turn.get(terminal_id)
            observed = self._processing_observed_this_turn_locked(terminal_id)
            self._drop_running_turn_locked(terminal_id)
            boundary = self._screen_generation_locked(terminal_id)
            if turn is not None:
                submit_at = math.inf if busy else max(turn.submit_at, time.monotonic())
                turn = self._running_turn[terminal_id] = turn.after_input(
                    submit_at, boundary, message=busy
                )
                self._schedule_turn_end_check(terminal_id, turn)
            elif busy and observed:
                self._running_turn[terminal_id] = _RunningTurn(math.inf, boundary)
            self._allow_processing_revert[terminal_id] = True
            # A new turn is starting: whatever ready state a stale-PROCESSING capture saw
            # before this input no longer describes the terminal. Left armed, that candidate
            # could be "confirmed" by a single post-input read and latch ready against the
            # new turn's genuine PROCESSING. The generation bump additionally invalidates
            # any capture verdict already CONFIRMED but not yet applied — an in-flight
            # get_status() that sampled the pane before this input must not stamp its
            # stale verdict over the new turn (and consume the revert arm just set).
            self._pending_stale_capture.pop(terminal_id, None)
            self._confirmed_stale_capture_commit.pop(terminal_id, None)
            self._capture_generation[terminal_id] = self._capture_generation.get(terminal_id, 0) + 1
            capture_handle = self._stale_capture_handle.pop(terminal_id, None)
            # The previous turn's mid-burst probe throttle must not carry over: it
            # would otherwise swallow the new turn's first probe opportunity (#814).
            self._midburst_probe_at.pop(terminal_id, None)
            # Where this turn begins; a PROCESSING stamp has to get past it to count
            # as this turn's observation (see _processing_observed_this_turn_locked).
            self._dispatch_generation[terminal_id] = self._capture_generation[terminal_id]
            self._dispatch_output_generation[terminal_id] = self._screen_generation_locked(
                terminal_id
            )
            self._dispatch_raw_generation[terminal_id] = self._output_generation.get(terminal_id, 0)
            self._input_sent_at[terminal_id] = time.monotonic()
            self._dispatch_latch.discard(terminal_id)
            # ``_idle_from_completed`` is deliberately NOT cleared here. The marker
            # says the current IDLE is a previous COMPLETED with its box scrolled
            # off, and arming does not change what is on screen. Clearing it on
            # every arm made the flap guard cover only the first attempt: after a
            # swallowed Enter the deferred path re-sends the task, that re-send
            # arms again, and a repaint of the startup completion box then
            # re-stamped the old COMPLETED past the redelivery's boundary and
            # confirmed a task that never ran. Any stamped transition still
            # clears it, and a post-init IDLE never carries it, so a fresh
            # worker's first IDLE -> COMPLETED is still earned.
        self._cancel_quiesce_handle(capture_handle)
        if assume_processing:
            # Optimistic dispatch latch only; this is not provider evidence and
            # must not authorize stale-pane recovery for the new generation.
            self._apply_detection(
                terminal_id,
                TerminalStatus.PROCESSING,
                processing_evidence=False,
                dispatch_latch=True,
            )

    def expect_submit(self, terminal_id: str, submit_delay: float) -> None:
        """Say when the last Enter of the message being typed is due (#2140).

        Called right before the pane write, where the caller samples its dispatch boundary, or
        when the send is over without one. Until then a held end stays held, however long the
        preparation of the write takes.
        """
        with self._lock:
            turn = self._running_turn.get(terminal_id)
            if turn is not None:
                turn.submit_at = time.monotonic() + submit_delay
                turn.boundary = self._screen_generation_locked(terminal_id)
                self._schedule_turn_end_check(terminal_id, turn)

    def clear_rolling_buffer(self, terminal_id: str, provider=None) -> None:
        """Clear ONLY the rolling byte buffer for a terminal — preserves
        ``_last_status`` and ``_allow_processing_revert``.

        Used by send_input to drop stale pre-task content (e.g. kiro-cli 2.11's
        "ask a question" idle placeholder) so it can't combine with the
        input_received flag to trigger a false COMPLETED before the agent has
        rendered its processing indicator. Unlike ``reset_buffer``, this does
        NOT wipe the sticky-latch state, so the arm set by ``notify_input_sent``
        survives and the subsequent IDLE→PROCESSING transition is honored.

        When the active provider is supplied, it is synchronously notified of
        the new monotonically increasing byte-buffer epoch while this monitor's
        lock is held.  That makes the boundary atomic with respect to the
        output-consumer thread, which otherwise could parse the fresh first
        chunk against state from the discarded buffer.
        """
        with self._lock:
            self._buffers[terminal_id] = ""
            epoch = self._buffer_epochs.get(terminal_id, 0) + 1
            self._buffer_epochs[terminal_id] = epoch
            if provider is not None:
                provider.notify_status_buffer_reset(epoch)

    def _redetect(self, terminal_id: str, buffer: str) -> Tuple[TerminalStatus, Optional[int]]:
        """Detect status again for a poller, from the input that the provider reads.

        A provider that sets ``status_recheck_uses_screen`` reads the
        composited screen here too, not the raw buffer (see that flag). The
        render holds the lock that the output consumer needs, so a poll on
        output that has not changed reuses the last verdict.

        Returns the verdict and, for the screen, the output generation that it
        was read from, so that the caller applies it only while that output is
        current. A chunk that lands during the read makes the sample stale:
        UNKNOWN, which keeps the cached status. (The raw re-check keeps its
        older behavior: a TUI that keeps sending escape sequences while idle,
        such as kiro-cli, never stops advancing the generation.)
        """
        provider = provider_manager.get_provider(terminal_id)
        if not (
            CAO_PYTE_STATUS
            and provider is not None
            and getattr(provider, "supports_screen_detection", False)
            and getattr(provider, "status_recheck_uses_screen", False) is True
        ):
            return self._detect_status(terminal_id, buffer), None
        with self._lock:
            generation = self._output_generation.get(terminal_id, 0)
            if self._screen_unchanged_since_dispatch_locked(terminal_id):
                # The screen is still the one the dispatch found: no verdict, so the cached
                # PROCESSING stays and the capture-pane fallback is left to heal it (#1484).
                return TerminalStatus.UNKNOWN, generation
            cached = self._recheck_cache.get(terminal_id)
        if cached is not None and cached[0] == generation:
            return cached[1], generation
        verdict = self._detect_screen(terminal_id, provider)
        with self._lock:
            if self._output_generation.get(terminal_id, 0) != generation:
                return TerminalStatus.UNKNOWN, generation
            self._recheck_cache[terminal_id] = (generation, verdict)
        return verdict, generation

    def _detect_status(self, terminal_id: str, buffer: str) -> TerminalStatus:
        """Detect status: provider-specific patterns or UNKNOWN if no provider."""
        provider = provider_manager.get_provider(terminal_id)
        if provider is None:
            return TerminalStatus.UNKNOWN

        try:
            return provider.get_status(buffer)
        except Exception as e:
            logger.error(f"Error detecting status for {terminal_id}: {e}")
            return TerminalStatus.UNKNOWN

    def clear_terminal(self, terminal_id: str) -> None:
        """Free buffer and status for a deleted terminal."""
        with self._lock:
            self._buffers.pop(terminal_id, None)
            self._buffer_epochs.pop(terminal_id, None)
            self._last_status.pop(terminal_id, None)
            self._processing_generation.pop(terminal_id, None)
            self._waiting_generation.pop(terminal_id, None)
            self._allow_processing_revert.pop(terminal_id, None)
            self._midburst_probe_at.pop(terminal_id, None)
            self._dispatch_generation.pop(terminal_id, None)
            self._dispatch_output_generation.pop(terminal_id, None)
            self._dispatch_raw_generation.pop(terminal_id, None)
            self._input_sent_at.pop(terminal_id, None)
            self._native_activity_at.pop(terminal_id, None)
            self._drop_running_turn_locked(terminal_id)
            self._screens.pop(terminal_id, None)
            self._screen_displays.pop(terminal_id, None)
            self._screen_rows.pop(terminal_id, None)
            self._dispatch_latch.discard(terminal_id)
            self._bursting.pop(terminal_id, None)
            self._recheck_cache.pop(terminal_id, None)
            self._last_stale_capture_check.pop(terminal_id, None)
            self._buffer_changed_at.pop(terminal_id, None)
            self._pending_stale_capture.pop(terminal_id, None)
            self._confirmed_stale_capture_commit.pop(terminal_id, None)
            self._capture_generation.pop(terminal_id, None)
            self._output_generation.pop(terminal_id, None)
            self._status_generation.pop(terminal_id, None)
            self._unchanged_chunk_run.pop(terminal_id, None)
            self._replay_pin.pop(terminal_id, None)
            self._idle_from_completed.pop(terminal_id, None)
            handle = self._quiesce_handle.pop(terminal_id, None)
            capture_handle = self._stale_capture_handle.pop(terminal_id, None)
        self._cancel_quiesce_handle(handle)
        self._cancel_quiesce_handle(capture_handle)

    def reset_buffer(self, terminal_id: str, *, keep_turn_tracking: bool = False) -> None:
        """Clear the rolling buffer + last-known status WITHOUT forgetting the
        terminal.

        Used when a provider relaunches a different CLI mode on the SAME
        ``terminal_id`` (e.g. Kiro's TUI -> ``--legacy-ui`` fallback). Without
        this, the retry re-derives status from a buffer still full of stale bytes
        from the failed first attempt and can spuriously time out.

        ``keep_turn_tracking=True`` is for an on-demand re-attach of a terminal
        whose agent keeps running (#663): only what describes the old screen is
        dropped. The output, status and capture generations stay monotonic and
        the markers of an in-flight input survive, so a waiter that sampled a
        boundary before the re-attach (inbox submit confirmation,
        ``started_on_last_input``, ``cao session send --wait``) keeps comparing
        against the same counters instead of seeing them rewind to 0.
        """
        with self._lock:
            self._buffers[terminal_id] = ""
            self._last_status.pop(terminal_id, None)
            self._midburst_probe_at.pop(terminal_id, None)
            if not keep_turn_tracking:
                self._processing_generation.pop(terminal_id, None)
                self._waiting_generation.pop(terminal_id, None)
                self._allow_processing_revert.pop(terminal_id, None)
                self._dispatch_generation.pop(terminal_id, None)
                self._dispatch_output_generation.pop(terminal_id, None)
                self._dispatch_raw_generation.pop(terminal_id, None)
                self._input_sent_at.pop(terminal_id, None)
                self._native_activity_at.pop(terminal_id, None)
                self._drop_running_turn_locked(terminal_id)
            # Drop the rendered screen too so the relaunched CLI mode is
            # detected against a fresh viewport, not the failed attempt's.
            self._screens.pop(terminal_id, None)
            self._screen_displays.pop(terminal_id, None)
            self._screen_rows.pop(terminal_id, None)
            self._dispatch_latch.discard(terminal_id)
            self._bursting.pop(terminal_id, None)
            self._recheck_cache.pop(terminal_id, None)
            self._last_stale_capture_check.pop(terminal_id, None)
            self._buffer_changed_at.pop(terminal_id, None)
            self._pending_stale_capture.pop(terminal_id, None)
            self._confirmed_stale_capture_commit.pop(terminal_id, None)
            if not keep_turn_tracking:
                self._capture_generation.pop(terminal_id, None)
                self._output_generation.pop(terminal_id, None)
                self._status_generation.pop(terminal_id, None)
                self._unchanged_chunk_run.pop(terminal_id, None)
                self._replay_pin.pop(terminal_id, None)
            self._idle_from_completed.pop(terminal_id, None)
            handle = self._quiesce_handle.pop(terminal_id, None)
            capture_handle = self._stale_capture_handle.pop(terminal_id, None)
        self._cancel_quiesce_handle(handle)
        self._cancel_quiesce_handle(capture_handle)

    def get_status(self, terminal_id: str) -> TerminalStatus:
        """Get current terminal status — the single source of truth for both backends.

        Pipe-pane backends (tmux) return the last status pushed by the FIFO →
        EventBus → _process_chunk pipeline. Event-inbox backends (herdr) don't
        feed that pipeline (no FIFO reader is started for them), so _last_status
        would stay UNKNOWN forever; for those we derive status on demand from the
        provider, whose get_status() consults backend.get_native_status(). Doing
        it here means every caller (API status, init waits, busy checks, curator
        liveness) works on herdr without each having to special-case the backend.

        For the same reason a WAITING_USER_ANSWER answer is counted here as a dialog
        sighting for the terminal's pane-check hold, whoever asked (#2126). Only an
        event-inbox backend can have such a hold.
        """
        from cli_agent_orchestrator.backends.registry import get_backend

        if get_backend().supports_event_inbox():
            try:
                provider = provider_manager.get_provider(terminal_id)
            except Exception:
                provider = None
            if provider is not None:
                with self._lock:
                    buffer = self._buffers.get(terminal_id, "")
                try:
                    # The native (herdr) path ignores the buffer arg; pass the
                    # rolling buffer (empty for herdr) so the rare
                    # get_native_status()==None fallback still gets what we have.
                    # provider.get_status may shell out to the herdr CLI — call
                    # it outside the lock.
                    status = provider.get_status(buffer)
                except Exception as e:
                    logger.error(f"Error deriving native status for {terminal_id}: {e}")
                    return TerminalStatus.UNKNOWN
                if status == TerminalStatus.WAITING_USER_ANSWER:
                    # Imported here to avoid a cycle: terminal_service uses this module.
                    from cli_agent_orchestrator.services.terminal_service import (
                        note_dialog_sighting,
                    )

                    note_dialog_sighting(terminal_id)
                return status

        with self._lock:
            turn = self._running_turn.get(terminal_id)
            due_at = None if turn is None else turn.due_at()
        if turn is not None and due_at is not None and time.monotonic() >= due_at:
            # The timer normally does this; it cannot without a running loop.
            caller_loop = self._running_loop()
            if caller_loop is None:
                self._settle_turn_end(terminal_id, turn)
            else:
                # The read can block, so it does not run on an event loop.
                check = asyncio.to_thread(self._settle_turn_end, terminal_id, turn)
                self._spawn_tracked(caller_loop, check)

        revoked_ready = False
        revoke_write: Optional[Future] = None
        with self._lock:
            turn = self._running_turn.get(terminal_id)
            cached = self._last_status.get(terminal_id, TerminalStatus.UNKNOWN)
            if cached in (
                TerminalStatus.IDLE,
                TerminalStatus.COMPLETED,
            ) and self._has_pending_native_swarm(terminal_id):
                revoked_ready = self._apply_detection_locked(terminal_id, TerminalStatus.PROCESSING)
                if revoked_ready:
                    cached = TerminalStatus.PROCESSING
                    self._processing_generation[terminal_id] = self._capture_generation.get(
                        terminal_id, 0
                    )
                    revoke_write = _queue_status_transition(terminal_id, TerminalStatus.PROCESSING)
            # When cached status is PROCESSING, the debounced detection may be
            # stuck: TUI providers (kiro-cli) can send escape sequences
            # continuously after becoming idle, preventing the 200ms quiescence
            # timer from ever firing. Do a fresh detection from the current
            # buffer so poll-based callers (wait_until_status) catch the
            # PROCESSING→ready transition without waiting for stream silence.
            end_held = turn is not None and turn.ended_at is not None
            read_at = self._earned_generation_locked(terminal_id)
            if cached == TerminalStatus.PROCESSING:
                buffer = self._buffers.get(terminal_id, "")
            else:
                buffer = ""

        if revoked_ready:
            bus.publish(
                f"terminal.{terminal_id}.status", {"status": TerminalStatus.PROCESSING.value}
            )
            _wait_for_status_write_off_loop(revoke_write)

        recheck_empty = False
        if cached == TerminalStatus.PROCESSING and not buffer:
            # A provider whose verdict does not come from the buffer can change it on an
            # empty one (see status_recheck_on_empty_buffer).
            try:
                provider = provider_manager.get_provider(terminal_id)
            except Exception:
                provider = None
            recheck_empty = getattr(provider, "status_recheck_on_empty_buffer", False) is True

        if cached == TerminalStatus.PROCESSING and (buffer or recheck_empty):
            fresh, generation = self._redetect(terminal_id, buffer)
            logger.debug(
                f"get_status [{terminal_id}]: cached=PROCESSING, "
                f"fresh={fresh.value}, buffer_len={len(buffer)}"
            )
            if fresh != TerminalStatus.PROCESSING and fresh != TerminalStatus.UNKNOWN:
                applied = self._apply_detection(terminal_id, fresh, output_generation=generation)
                with self._lock:
                    if applied and turn is None and terminal_id not in self._running_turn:
                        return fresh
                    # Newer output landed after the read, so the verdict is stale, or it is a
                    # turn end that can be held (#2140).
                    return self._last_status.get(terminal_id, TerminalStatus.UNKNOWN)
            if fresh == TerminalStatus.PROCESSING and turn is not None and end_held:
                self._apply_new_turn(terminal_id, turn, read_at)  # only this read may show it

        if cached in (TerminalStatus.PROCESSING, TerminalStatus.WAITING_USER_ANSWER):
            # Waiting recovery requires a provider opt-in and a confirmed pane capture.
            # The cheap re-check above re-derives from the SAME rolling buffer the FIFO
            # pipeline feeds — once the process stops emitting output, that buffer stops
            # changing too, so the re-check can return PROCESSING/UNKNOWN forever while
            # the real pane already shows the finished response (#558; the module
            # constants above carry the full incident rationale). Consult the quiet gate
            # BEFORE anything that could fork: a terminal still streaming chunks is busy,
            # not wedged, and must not cost a subprocess call.
            with self._lock:
                changed_at = self._buffer_changed_at.get(terminal_id)
                # Pin the turn/output generation BEFORE the capture read. The pane
                # is sampled outside the lock; only a verdict whose generation is
                # still current at apply time may be applied (see below).
                generation = self._capture_generation.get(terminal_id, 0)
                # A capture commits provider state, so none is read while a turn end is held:
                # a ready verdict could only be held as well (#2140).
                turn = self._running_turn.get(terminal_id)
                end_held = turn is not None and turn.ended_at is not None
            buffer_is_quiet = (
                not end_held
                and changed_at is not None
                and time.monotonic() - changed_at >= STALE_PROCESSING_BUFFER_QUIET_S
            )
            if buffer_is_quiet:
                fresh_capture = self._fresh_capture_pane_status(terminal_id, generation)
                if fresh_capture is not None:
                    logger.debug(
                        f"get_status [{terminal_id}]: cached={cached.value} stale-buffer re-check, "
                        f"fresh capture-pane={fresh_capture.value}"
                    )
                    if (
                        fresh_capture != TerminalStatus.PROCESSING
                        and fresh_capture != TerminalStatus.UNKNOWN
                    ):
                        # The capture-pane read above ran OUTSIDE the lock — a real
                        # subprocess call, tens of milliseconds rather than microseconds —
                        # so the world can have moved: real new output can have resumed
                        # PROCESSING, or notify_input_sent can have started a whole new
                        # turn. The latter is invisible to a _last_status check (a new
                        # turn deliberately KEEPS _last_status == PROCESSING while arming
                        # the revert), which is why the generation pinned before the read
                        # is the authority here. Validate and apply in ONE critical
                        # section — a check-then-apply gap would let notify_input_sent
                        # slip between them, and the stale verdict would consume the arm
                        # it just set, latch-blocking the new turn's genuine PROCESSING.
                        status_write: Optional[Future] = None
                        with self._lock:
                            current_last_status = self._last_status.get(terminal_id)
                            generation_current = (
                                self._capture_generation.get(terminal_id, 0) == generation
                            )
                            apply_ok = generation_current and current_last_status == cached
                            if apply_ok:
                                commit_payload = self._confirmed_stale_capture_commit.pop(
                                    terminal_id, None
                                )
                                if commit_payload is not None:
                                    (
                                        commit_generation,
                                        commit_provider,
                                        commit_output,
                                        commit_expected,
                                    ) = commit_payload
                                    commit = getattr(
                                        commit_provider,
                                        "commit_stale_processing_capture",
                                        None,
                                    )
                                    if (
                                        commit_generation != generation
                                        or commit_expected != fresh_capture
                                        or not callable(commit)
                                        or commit(commit_output, commit_expected) is not True
                                    ):
                                        apply_ok = False
                                if apply_ok:
                                    changed = self._apply_detection_locked(
                                        terminal_id, fresh_capture
                                    )
                                    if turn is not None:
                                        # It can be a turn end that is now held (#2140).
                                        fresh_capture = self._last_status.get(terminal_id, cached)
                                    if changed:
                                        status_write = _queue_status_transition(
                                            terminal_id, fresh_capture
                                        )
                            else:
                                self._confirmed_stale_capture_commit.pop(terminal_id, None)
                        if apply_ok:
                            if changed:
                                bus.publish(
                                    f"terminal.{terminal_id}.status",
                                    {"status": fresh_capture.value},
                                )
                                logger.info(
                                    f"Terminal {terminal_id} status changed: "
                                    f"{fresh_capture.value}"
                                )
                                _wait_for_status_write_off_loop(status_write)
                            return fresh_capture
                        logger.debug(
                            f"get_status [{terminal_id}]: fresh capture-pane result "
                            "discarded — the terminal moved on (new input or new "
                            "output) while the capture-pane read was in flight"
                        )
                        # The pipeline got there first: hand back ITS status rather than
                        # the `cached` value snapshotted at entry, which is now one step
                        # stale.
                        if current_last_status is not None:
                            return current_last_status
        return cached

    def _fresh_capture_pane_status(
        self, terminal_id: str, generation: int
    ) -> Optional[TerminalStatus]:
        """Re-detect a stuck terminal from a confirmed fresh pane capture (#558).

        Waiting recovery also requires an opt-in and current-generation evidence.

        ``generation`` is the turn/output generation the caller pinned BEFORE
        deciding to capture. The pane read below runs unlocked, so
        notify_input_sent or _process_chunk can bump the generation (and clear the
        candidate map) while it is in flight; a verdict from such a read describes
        the pane from BEFORE that boundary. The caller's apply-time check cannot
        see this alone: it only rejects CONFIRMED verdicts, while a straddling
        first read would re-seed the candidate map AFTER the boundary cleared it,
        and the next poll — pinning the new, by-then-stable generation — would
        treat that pre-boundary entry as its matching first read and confirm it.
        So every candidate-map mutation here (seed, confirm-pop, busy-pop) is
        performed only if ``generation`` is still current under the lock.

        Reads the pane directly via ``get_backend().get_history()`` (a real ``tmux
        capture-pane``, not the FIFO-fed rolling buffer) and re-runs provider detection
        against it. tmux always holds the correct, current rendered pane state regardless
        of output volume, so this can see the ready state a stale buffer cannot.

        Detector routing: a capture-pane snapshot is RENDERED content — cursor moves
        resolved, lines in on-screen order — a different input shape from the raw byte
        stream most ``get_status()`` detectors are tuned against (see BaseProvider.
        get_status's input contract). Feeding a rendered frame to a raw-stream detector
        produces systematic misreads, not noise: in a rendered busy kiro frame the
        always-drawn composer placeholder sits physically BELOW the working line and the
        credits line, which its raw-stream ordering checks parse as COMPLETED — and a
        deterministic misread sails straight through the two-read confirm below, because
        both reads see the same bytes. Applied, that false ready sticky-latches, disarms
        _allow_processing_revert, and blocks the agent's genuine PROCESSING for the rest
        of the turn. So the capture is routed through the two existing opt-in predicates:
        ``supports_screen_detection`` providers get their purpose-built
        ``get_status_from_screen()`` (calibrated for exactly this composited-viewport
        shape). Providers that opt into either ``supports_direct_status_probe`` or the
        narrower ``supports_stale_processing_capture`` get ``get_status()``; the latter
        exists for detectors that are snapshot-safe here but whose conservative
        PROCESSING verdict is NOT valid proof that a newly delivered task started.
        Providers with none of these flags fail CLOSED: no capture, no verdict, the
        terminal stays PROCESSING until the pipeline resolves it.
        The read is viewport-only (``visible_only=True`` — capture-pane ``-S 0``): a
        ``tail_lines`` read would include scrollback ABOVE the viewport, and detectors
        that match anywhere in their input (kimi/kiro ERROR indicators) would resurrect
        text from finished turns. Only the currently rendered screen is evidence.

        A single capture is still not trusted even on a routed detector: Ink-style TUIs
        repaint by clear-then-rewrite, and a sample caught between those two steps can
        miss the spinner while the previous response box parses ready. The screen path
        never samples mid-burst for exactly this reason (_schedule_screen_detection);
        since this read fires at an arbitrary moment instead, it requires the SAME ready
        status on two consecutive reads — the confirming read arriving within
        STALE_PROCESSING_CONFIRM_TTL_S — before honoring it. The same confirm-don't-trust
        pattern claude_code's wait_until_input_ready uses. The confirm still earns its
        keep despite the quiet gate: the gate watches the FIFO-fed buffer, so a pane that
        repaints without reaching the wedged FIFO can differ between reads.

        Returns ``None`` when skipped (rate-limited, no provider, unroutable detector,
        unconfirmed candidate, or any read/detection failure) — the caller treats that
        identically to retaining the cached status. It is called for PROCESSING
        or explicitly opted-in waiting recovery; every failure path stays blocked.
        """
        now = time.monotonic()
        with self._lock:
            last_check = self._last_stale_capture_check.get(terminal_id)
            if last_check is not None and now - last_check < STALE_PROCESSING_CAPTURE_INTERVAL_S:
                return None
            self._last_stale_capture_check[terminal_id] = now

        try:
            provider = provider_manager.get_provider(terminal_id)
        except Exception as e:
            # get_provider() raises (not returns None) for a terminal it doesn't
            # recognize (not yet / no longer in the DB) — same defensive shape as
            # get_status()'s own event-inbox branch.
            logger.debug(f"_fresh_capture_pane_status [{terminal_id}]: get_provider failed: {e}")
            return None
        if provider is None:
            return None

        use_screen = getattr(provider, "supports_screen_detection", False)
        direct_probe = getattr(provider, "supports_direct_status_probe", False)
        stale_capture = getattr(provider, "supports_stale_processing_capture", False) is True
        if not use_screen and not direct_probe and not stale_capture:
            # Raw-stream-tuned detector with no snapshot-safe alternative (kiro_cli,
            # cursor_cli): a rendered frame cannot be trusted as its input — see the
            # docstring — so don't capture at all. Self-heal is opt-in via either flag,
            # never a guess; these providers stay PROCESSING until the pipeline resolves
            # them.
            return None

        # The narrow stale-capture contract (currently Grok) is intentionally
        # stronger than the legacy screen/direct-probe routes: a cached
        # PROCESSING latch can survive notify_input_sent() across turn
        # generations, so it may authorize recovery only when PROCESSING was
        # actually re-established from provider evidence in THIS generation.
        # Without this, a new turn whose paste was dropped can inherit turn 1's
        # PROCESSING latch and then "heal" from turn 1's still-rendered
        # completion pane.
        with self._lock:
            recovering_waiting = (
                self._last_status.get(terminal_id) == TerminalStatus.WAITING_USER_ANSWER
            )
            if recovering_waiting:
                if (
                    not stale_capture
                    or getattr(provider, "supports_stale_waiting_capture", False) is not True
                    or (
                        self._waiting_generation.get(terminal_id) != generation
                        and self._processing_generation.get(terminal_id) != generation
                    )
                ):
                    return None
            elif stale_capture and self._processing_generation.get(terminal_id) != generation:
                return None

        try:
            from cli_agent_orchestrator.backends.registry import get_backend

            # visible_only, NOT tail_lines: capture-pane's -S -N means "N history
            # lines ABOVE the viewport, plus the viewport" — a tail_lines read
            # includes scrollback, and detectors that match anywhere in their input
            # (kiro/kimi ERROR indicators) would resurrect text from finished turns.
            # Only the currently rendered screen is evidence about the current turn.
            fresh_output = get_backend().get_history(
                provider.session_name,
                provider.window_name,
                strip_escapes=True,
                visible_only=True,
            )
        except Exception as e:
            logger.debug(
                f"_fresh_capture_pane_status [{terminal_id}]: capture-pane read failed: {e}"
            )
            return None
        if not fresh_output:
            # A blank redraw breaks consecutive confirmation.
            with self._lock:
                if self._capture_generation.get(terminal_id, 0) == generation:
                    self._pending_stale_capture.pop(terminal_id, None)
                    self._confirmed_stale_capture_commit.pop(terminal_id, None)
            return None

        try:
            if use_screen:
                detected = provider.get_status_from_screen(fresh_output.splitlines())
            elif stale_capture:
                probe = getattr(provider, "probe_stale_processing_capture", None)
                if not callable(probe):
                    # The narrow capability is transactional by contract: if a
                    # provider opts in but cannot classify a pane without
                    # mutating its detector state, fail closed rather than let
                    # an unconfirmed sample advance turn bookkeeping.
                    return None
                detected = probe(fresh_output)
            else:
                detected = provider.get_status(fresh_output)
        except Exception as e:
            logger.debug(f"_fresh_capture_pane_status [{terminal_id}]: detection failed: {e}")
            return None

        if detected == TerminalStatus.PROCESSING or detected == TerminalStatus.UNKNOWN:
            # Not a ready candidate — nothing to confirm. Clear any pending one: a busy
            # read BETWEEN two ready reads means the terminal is genuinely still working,
            # so the earlier candidate no longer describes a settled pane. Only if this
            # read didn't straddle a boundary, though — a busy verdict from BEFORE a
            # notify_input_sent/_process_chunk bump says nothing about a candidate
            # legitimately seeded after it.
            with self._lock:
                if self._capture_generation.get(terminal_id, 0) == generation:
                    self._pending_stale_capture.pop(terminal_id, None)
                    self._confirmed_stale_capture_commit.pop(terminal_id, None)
            return detected

        now = time.monotonic()
        with self._lock:
            if self._capture_generation.get(terminal_id, 0) != generation:
                # The pane read straddled a turn/output boundary: the boundary already
                # cleared the candidate map, and this verdict describes the pane from
                # before it. Seeding it anyway would hand the NEXT poll (which pins the
                # new generation before its read) a pre-boundary first read to "confirm"
                # against — the exact single-frame latch the two-read confirm exists to
                # prevent. No mutation, no verdict.
                logger.debug(
                    f"_fresh_capture_pane_status [{terminal_id}]: candidate "
                    f"{detected.value} discarded — the terminal moved on (new input or "
                    "new output) while the capture-pane read was in flight"
                )
                return None
            pending = self._pending_stale_capture.get(terminal_id)
            if (
                pending is not None
                and pending[0] == detected
                and pending[2] == generation
                and now - pending[1] <= STALE_PROCESSING_CONFIRM_TTL_S
            ):
                # Second consecutive matching read, in time and within the same
                # turn/output generation — honor it.
                self._pending_stale_capture.pop(terminal_id, None)
                if stale_capture:
                    self._confirmed_stale_capture_commit[terminal_id] = (
                        generation,
                        provider,
                        fresh_output,
                        detected,
                    )
                confirmed = True
            else:
                # First sighting, a different candidate than the pending one, or a
                # candidate that aged out — (re)record with a fresh timestamp and wait
                # for the next read to agree.
                self._pending_stale_capture[terminal_id] = (detected, now, generation)
                confirmed = False
        if not confirmed:
            logger.debug(
                f"_fresh_capture_pane_status [{terminal_id}]: candidate {detected.value} "
                "recorded, awaiting a second confirming read before honoring it"
            )
            if detected in (TerminalStatus.IDLE, TerminalStatus.COMPLETED):
                self._schedule_stale_capture_confirmation(terminal_id, generation)
            return None
        return detected

    def _schedule_stale_capture_confirmation(self, terminal_id: str, generation: int) -> None:
        """Schedule a confirming read through the normal status gates."""
        loop = self._loop or self._running_loop()
        if loop is None:
            return

        def arm() -> None:
            with self._lock:
                pending = self._pending_stale_capture.get(terminal_id)
                if (
                    self._capture_generation.get(terminal_id, 0) != generation
                    or pending is None
                    or pending[2] != generation
                    or pending[0] not in (TerminalStatus.IDLE, TerminalStatus.COMPLETED)
                    or self._last_status.get(terminal_id)
                    not in (TerminalStatus.PROCESSING, TerminalStatus.WAITING_USER_ANSWER)
                    or terminal_id in self._stale_capture_handle
                ):
                    return
                self._loop = loop
                handle: asyncio.TimerHandle
                handle = loop.call_later(
                    STALE_PROCESSING_CAPTURE_INTERVAL_S,
                    lambda: self._on_stale_capture_confirmation(terminal_id, generation, handle),
                )
                self._stale_capture_handle[terminal_id] = handle

        try:
            loop.call_soon_threadsafe(arm)
        except RuntimeError:
            pass  # The server loop is shutting down.

    def _on_stale_capture_confirmation(
        self, terminal_id: str, generation: int, handle: asyncio.TimerHandle
    ) -> None:
        with self._lock:
            if self._stale_capture_handle.get(terminal_id) is not handle:
                return
            self._stale_capture_handle.pop(terminal_id, None)

        async def confirm() -> None:
            # A queued callback can outlive cancellation.
            with self._lock:
                pending = self._pending_stale_capture.get(terminal_id)
                if (
                    self._capture_generation.get(terminal_id, 0) != generation
                    or pending is None
                    or pending[2] != generation
                ):
                    return
            try:
                await asyncio.to_thread(self.get_status, terminal_id)
                # A concurrent poll may have consumed this capture's rate-limit slot.
                self._schedule_stale_capture_confirmation(terminal_id, generation)
            except Exception:
                logger.exception("Stale capture confirmation failed for %s", terminal_id)

        loop = self._loop or self._running_loop()
        if loop is not None:
            self._spawn_tracked(loop, confirm())

    def seed_from_viewport(
        self, terminal_id: str, session_name: str, window_name: str
    ) -> Optional[TerminalStatus]:
        """Seed initial status from a live pane viewport after server restart (#1438).

        Only ``WAITING_USER_ANSWER`` is applied (an open permission/approval dialog
        draws nothing until answered, so re-attaching the pipe alone would leave
        status ``UNKNOWN`` indefinitely). Any other verdict leaves status
        ``UNKNOWN`` for the live output stream to settle, and any read or
        detection failure seeds nothing.
        """
        with self._lock:
            if self._last_status.get(terminal_id) is not None:
                return None
            generation = self._capture_generation.get(terminal_id, 0)

        try:
            provider = provider_manager.get_provider(terminal_id)
        except Exception as e:
            logger.debug(f"seed_from_viewport [{terminal_id}]: get_provider failed: {e}")
            return None
        if provider is None:
            return None

        try:
            from cli_agent_orchestrator.backends.registry import get_backend

            viewport = get_backend().get_history(
                session_name,
                window_name,
                strip_escapes=True,
                visible_only=True,
            )
        except Exception as e:
            logger.debug(f"seed_from_viewport [{terminal_id}]: viewport read failed: {e}")
            return None
        if not viewport:
            return None

        use_screen = getattr(provider, "supports_screen_detection", False)
        probe = getattr(provider, "probe_stale_processing_capture", None)
        try:
            if use_screen:
                detected = provider.get_status_from_screen(viewport.splitlines())
            elif callable(probe):
                detected = probe(viewport)
            else:
                detected = provider.get_status(viewport)
        except Exception as e:
            logger.debug(f"seed_from_viewport [{terminal_id}]: detection failed: {e}")
            return None

        if detected != TerminalStatus.WAITING_USER_ANSWER:
            return None

        if self._apply_detection(
            terminal_id,
            TerminalStatus.WAITING_USER_ANSWER,
            capture_generation=generation,
            expected_status=None,
            check_status=True,
        ):
            return TerminalStatus.WAITING_USER_ANSWER
        return None

    def get_buffer(self, terminal_id: str) -> str:
        """Get accumulated output buffer for a terminal."""
        with self._lock:
            return self._buffers.get(terminal_id, "")

    def get_screen_display(self, terminal_id: str) -> Optional[str]:
        """Get the composited pyte screen as text, or None when unavailable.

        Collapses :meth:`_screen_lines`' deliberately distinct ``None`` (render
        failed) and ``[]`` (no screen yet) returns — for a caller that only
        needs "is there a rendered screen to compare against", both mean no.
        An all-blank screen counts as unavailable too: pyte returns the full
        padded grid, so a screen that never rendered carries no frame
        evidence, and the caller should fall back to the raw buffer.
        """
        lines, _ = self._screen_lines(terminal_id)
        if not lines:
            return None
        display = "\n".join(lines)
        return display if display.strip() else None

    def probe_execution_evidence(self, terminal_id: str, provider) -> bool:
        """Atomically inspect current-generation execution evidence.

        Kimi's execution-evidence parser is stateful: recognizing a live
        processing row latches acceptance on the provider.  Sampling the
        rolling buffer with :meth:`get_buffer` and invoking that parser after
        releasing this lock leaves a generation race: a new ``send_input`` can
        clear the buffer/reset the provider epoch between the two operations,
        after which the stale probe can certify old bytes as activity for the
        new turn.

        Keep the buffer snapshot and the provider latch mutation under the same
        lock used by :meth:`clear_rolling_buffer` and :meth:`_process_chunk`.
        An old probe may finish before a reset, or a reset may win first, but
        they cannot straddle the generation boundary.
        """
        checker = getattr(provider, "has_execution_evidence", None)
        if not callable(checker):
            return False
        with self._lock:
            return checker(self._buffers.get(terminal_id, "")) is True


# Module-level singleton
status_monitor = StatusMonitor()
