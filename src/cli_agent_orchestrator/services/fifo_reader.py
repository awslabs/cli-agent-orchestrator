"""FIFO reader for streaming terminal output from tmux pipe-pane.

Publisher: terminal.{id}.output
"""

import codecs
import errno
import logging
import os
import re
import selectors
import stat
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from cli_agent_orchestrator.constants import (
    FIFO_DIR,
    PIPE_LIVENESS_CHECK_INTERVAL_S,
    PIPE_LIVENESS_COLD_START_GRACE_S,
    PIPE_LIVENESS_FRAME_MATCH_MIN_FOLDED,
    PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS,
    PIPE_LIVENESS_MAX_PROBE_FAILURES,
    PIPE_LIVENESS_MAX_REARM_FAILURES,
    PIPE_LIVENESS_STALL_CHECKS,
)
from cli_agent_orchestrator.services.event_bus import bus

logger = logging.getLogger(__name__)

CHUNK_SIZE = 4096

# How often a parked reader re-checks its stop flag. Bounds both shutdown
# latency and the cost of an idle terminal (one select wakeup per interval).
_POLL_INTERVAL = 0.5

# Coalesce rapid-fire chunks into one publish per window. TUI providers (kiro-cli)
# animate a spinner at ~10 fps; every frame is a separate FIFO write, and each
# write would otherwise publish an event. With two subscribers (StatusMonitor,
# LogWriter) sharing a bounded async queue (1024 slots), that fills the queue in
# seconds and drops events wholesale — including the worker's real state
# transitions that assign/handoff rely on. Batching every 50ms of chunks into
# one event drops the publish rate ~20x during bursts while staying well under
# the status monitor's 200ms quiescence debounce, so status detection is
# unaffected. Downstream consumers concatenate the batched bytes as before.
_COALESCE_WINDOW = 0.05

# Hard cap on how much data accumulates before an early flush. Prevents a single
# publish from growing unboundedly during a heavy sustained burst (e.g. a big
# response streaming from an LLM). 64KB is 16x CHUNK_SIZE — one flush per burst
# of ~16 back-to-back reads is fine.
_COALESCE_MAX_BYTES = 64 * 1024

# Most characters kept of what the pipe carried since the liveness baseline.
# Only the end is compared, with at most one captured pane tail.
_CARRIED_MAX_CHARS = 64 * 1024

# Type of the per-terminal callbacks the pipe-pane liveness watchdog needs.
# Kept as injected callables so FifoManager stays backend-agnostic (it knows
# nothing about tmux sessions/windows or the backend) and unit-testable with
# fakes. terminal_service wires the real backend calls at create_reader time.
PaneProbe = Callable[[], str]  # returns the live pane content (tmux capture-pane tail)
RearmPipe = Callable[[], None]  # re-attaches pipe-pane (stop then start, NOT a bare toggle)
FifoBufferProbe = Callable[[], str]  # returns the FIFO-fed StatusMonitor buffer tail
# returns the FIFO side already rendered through the same pyte screen the
# status pipeline composites, or None when that screen is not active
FifoScreenProbe = Callable[[], Optional[str]]

# CSI/OSC/other escape sequences as tmux pipe-pane emits them (SGR runs,
# cursor movement, erase-line redraws, window-title changes). The CSI
# parameter range is the full ECMA-48 parameter-byte class 0x30-0x3F, so
# private-parameter prefixes like xterm modifyOtherKeys ("\x1b[>4;1m",
# emitted by kiro-cli) are stripped too, plus the unbracketed nF/Fe/Fs forms
# real terminals emit (ESC 7/8, ESC =/>, ESC ( B).
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[ -/]*[0-~]"
)
# C0 controls other than \t\n\r: \x0f (SI) is TERM=screen's sgr0.
_C0_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
# EL (erase-in-line) sequences: a bare CR directly before one of these is a
# same-line redraw, not a wrap continuation.
_EL_AFTER_CR = re.compile(r"\x1b\[[0-9;]*K")


def _normalize_stream_text(text: str) -> str:
    """Reduce raw pipe-pane bytes toward the pane's rendered text shape.

    Approximate by design: on a static pane a mismatch only withholds a
    re-baseline, so the worst case is a stall caught one cycle later. On a
    moving pane a persistent mismatch withholds re-baselines for as long as
    bytes keep arriving, so the stall check runs only once the FIFO goes
    silent — never against a delivering pipe.

    A bare CR is a same-line redraw only when an erase follows it (an EL
    sequence like ``\\x1b[2K``): the pre-CR fragment was overwritten, so only
    the post-CR fragment survives the row. Every other bare CR is a wrap
    continuation — readline's autowrap workaround at the pane width emits
    ``" \\r"`` at the last column — so both fragments are kept as separate
    rows and the row comparison can align with the pane's wrapped rows.
    """
    rows: List[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        start = 0
        pos = 0
        while True:
            cr = line.find("\r", pos)
            if cr == -1:
                rows.append(line[start:])
                break
            # match(line, pos) instead of slicing: a CR-dense line (progress
            # bars, spinners) would otherwise copy the whole tail per CR,
            # O(N^2) on the single watchdog thread serving every terminal.
            if _EL_AFTER_CR.match(line, cr + 1):
                # Redraw: the row starts at the redrawn text.
                start = cr + 1
            else:
                # Wrap continuation: the fragment before the CR is its own row.
                rows.append(line[start:cr])
                start = cr + 1
            pos = cr + 1
    normalized = [_C0_RE.sub("", _ANSI_ESCAPE_RE.sub("", row)).rstrip() for row in rows]
    while normalized and not normalized[-1]:
        normalized.pop()
    return "\n".join(normalized)


def _strip_ws(text: str) -> str:
    return "".join(text.split())


def _frame_rows(text: str) -> List[str]:
    """Rendered tail as rows: escapes stripped, rows right-trimmed, trailing
    blank rows (pyte's padded grid, capture-pane's blank viewport rows)
    dropped."""
    rows = [row.rstrip() for row in _ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n").split("\n")]
    while rows and not rows[-1]:
        rows.pop()
    return rows


def _strip_reattach_seed(seed_text: str, pane_text: str) -> str:
    """Drop the pane rows already visible when a surviving pipe re-attached.

    A re-attached pipe-pane never carried pre-restart lines, so comparing the
    full pane tail against the new FIFO stream rejects a working pipe after
    even one new line (issue #1997). Only exact leading context rows (plus the
    matching prefix of the boundary row) are stripped; every post-reattach row
    remains subject to ``_fifo_reached_frame``'s stall checks.

    ``_new_output_was_carried`` uses it with the current baseline as the seed.
    """
    seed_rows = _frame_rows(seed_text)
    pane_rows = _frame_rows(pane_text)
    if not seed_rows or not pane_rows:
        return pane_text
    context = seed_rows[:-1]
    boundary = seed_rows[-1]
    for offset in range(len(context) + 1):
        prefix = context[offset:]
        # When pre-reattach context exists, require at least one exact context
        # row after top scroll-off so a lone matching prompt cannot strip new
        # output; for a one-row seed (offset == 0), callers check the full pane
        # first before falling back to stripping.
        if offset > 0 and not prefix:
            continue
        prefix_len = len(prefix)
        if prefix_len >= len(pane_rows) or pane_rows[:prefix_len] != prefix:
            continue
        row = pane_rows[prefix_len]
        tail = pane_rows[prefix_len + 1 :]
        if row == boundary:
            remaining = tail
        elif row.startswith(boundary):
            remainder = row[len(boundary) :].lstrip()
            remaining = [remainder, *tail] if remainder else tail
        else:
            remaining = pane_rows[prefix_len:]
        # Never collapse a pane that still equals the seed to empty, or
        # _fifo_reached_frame would return True for any stale FIFO side.
        return "\n".join(remaining) if remaining else pane_text
    return pane_text


def _fifo_reached_frame(
    screen_text: Optional[str],
    pane_text: str,
    fifo_buffer: str = "",
    *,
    require_two_row_anchor: bool = False,
) -> bool:
    """Has the FIFO side reached the live pane's current frame?

    Row-anchored on the pane's TRAILING rows only — the last
    ``min(pane rows, side rows)`` of each side must be equal, in order. The
    pane can legitimately hold rows above that window which the FIFO side
    never saw and must not be vetoed by: pipe-pane attaches after the shell
    has already drawn its first prompt, so the capture tail starts with a
    row the rolling buffer lacks; and a cleared pyte grid holds no scrollback
    while ``capture-pane -S`` still returns history. The attach nudge's
    Enter echo leaves a blank leading row on the FIFO side, which is dropped
    for the same reason. A pane appends at the
    bottom (in-place TUI repaints aside), so a frame the FIFO has not
    reached must show inside the trailing window: a stalled buffer's last
    rows are the pre-stall rows, not the pane's newest ones.

    When the two sides wrap the same content differently — tmux soft-wraps
    the pane at its width while the raw stream line and the wider pyte grid
    stay unwrapped — a whitespace-folded suffix match decides instead,
    trusted only above ``PIPE_LIVENESS_FRAME_MATCH_MIN_FOLDED``.

    The exact-row match is trusted only when its window carries real
    evidence: either it covers the pane's every row (after a ``clear`` both
    sides legitimately collapse to the same single prompt row), or it
    anchors at least two non-blank rows. A one-row window anchored on the
    pane's last row alone is no proof at all — a redrawn bottom prompt row
    coincides with a stalled side no matter how much never-piped output
    sits above it, and latching that frame would hide the exact stall this
    watchdog exists to catch.

    When ``require_two_row_anchor`` is True (the reattach-seed-stripped fallback),
    even a window covering the whole pane must anchor at least two non-blank
    rows; a stripped single prompt row cannot claim the ``clear`` exemption.

    A False here never strikes a delivering pipe: the caller only uses it to
    decide whether a byte-arrived interval may re-baseline.
    """
    pane_rows = _frame_rows(pane_text)
    if not pane_rows:
        return True
    if screen_text is not None:
        side_rows = _frame_rows(screen_text)
    else:
        side_rows = _normalize_stream_text(fifo_buffer).split("\n")
        while side_rows and not side_rows[-1]:
            side_rows.pop()
    # The attach nudge's Enter echo renders blank leading rows on the FIFO
    # side whichever form it is read in — the raw buffer's head, or the
    # pyte grid's first rows — and no pane row corresponds to them. With
    # equal row counts one blank row would occupy the anchor window and
    # mask the match, and several would shift it entirely.
    first_non_blank = next((i for i, row in enumerate(side_rows) if row), len(side_rows))
    side_rows = side_rows[first_non_blank:]
    if not side_rows:
        return False
    k = min(len(pane_rows), len(side_rows))
    window = pane_rows[-k:]
    anchored = sum(1 for row in window if row)
    if side_rows[-k:] == window and (
        anchored >= 2 or (not require_two_row_anchor and k == len(pane_rows))
    ):
        return True
    if require_two_row_anchor and anchored < 2:
        return False
    folded_window = _strip_ws("\n".join(window))
    if len(folded_window) < PIPE_LIVENESS_FRAME_MATCH_MIN_FOLDED:
        return False
    return _strip_ws("\n".join(side_rows)).endswith(folded_window)


def _new_output_was_carried(baseline: str, pane_text: str, carried: str) -> bool:
    """Did all that the pane shows since ``baseline`` come through the pipe?

    ``_fifo_reached_frame`` pairs whole rows, which a working pipe can fail:
    a row that was half drawn before is carried only from its middle ("echo hi"
    for the pane's "$ echo hi"), bash ends bracketed paste with a bare CR that
    reads as a blank row, and every input clears the StatusMonitor buffer. Here
    only the text after the baseline has to be there, without whitespace.

    ``carried`` must hold only what arrived after the baseline. A pipe that died
    since then has not carried the pane's newest text, so it still fails, unless
    the lost text only repeats the end of what was carried.
    """
    new = _strip_ws("".join(_frame_rows(_strip_reattach_seed(baseline, pane_text))))
    return bool(new) and _strip_ws(_normalize_stream_text(carried)).endswith(new)


def _ensure_fifo(fifo_path) -> None:
    """Create ``fifo_path`` as an owner-only FIFO, or accept an existing FIFO.

    ``os.mkfifo`` is exclusive by nature (it fails with EEXIST rather than
    replacing anything), so a leftover FIFO from an earlier run is kept while a
    regular file or a symlink planted at the predictable path is refused.
    ``lstat`` rather than ``stat``: a symlink AT the path is the thing to
    refuse, whatever it points to. The mode is 0600 on top of the 0700
    ``FIFO_DIR``; the tmux pipe-pane writer runs as the same user.
    """
    try:
        os.mkfifo(fifo_path, 0o600)
    except FileExistsError:
        pass
    if not stat.S_ISFIFO(os.lstat(fifo_path).st_mode):
        raise OSError(errno.EEXIST, f"{fifo_path} exists and is not a FIFO; refusing to use it")


def _open_fifo(fifo_path, flags: int) -> int:
    """``os.open`` the FIFO with ``O_NOFOLLOW`` and confirm the descriptor is a FIFO.

    Closes the window between :func:`_ensure_fifo` and the open: a symlink
    swapped in meanwhile fails the open (ELOOP), and anything that is not a
    FIFO once opened is closed and refused instead of being read from or
    written to.
    """
    # O_NOFOLLOW is POSIX.1-2008; every platform with os.mkfifo that CAO runs
    # on (Linux, macOS, the BSDs) has it.
    fd = os.open(str(fifo_path), flags | os.O_NOFOLLOW)
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise OSError(errno.EEXIST, f"{fifo_path} is not a FIFO; refusing to use it")
    except BaseException:
        os.close(fd)
        raise
    return fd


class FifoManager:
    """Manages FIFO lifecycle: create named pipe, start reader thread, stop and cleanup.

    Also runs a pipe-pane liveness watchdog (issue #388): tmux can silently
    stop forwarding a pane's output to the FIFO after a burst of alternate-screen
    redraws — the pane keeps rendering but the piped copy freezes, and nothing
    errors (``pane_pipe`` still reports 1, the reader thread is healthy, there is
    simply no data to read). From inside the FIFO reader a stalled forwarder is
    indistinguishable from a genuinely idle terminal, so the watchdog compares
    tmux's *live* pane content against whether the FIFO delivered any bytes: pane
    diverged from its last known-healthy baseline + FIFO silent = a stall, which
    it self-heals by re-arming the pipe. The baseline is pinned across checks
    (not just the previous one) so a stall that settles into a new static frame
    right after the burst — instead of staying visibly in flux — is still caught
    (harness-control#148). A delivering interval never strikes: whether it may
    re-baseline past a frame is decided by ``_fifo_reached_frame``, which
    requires the FIFO side to have actually reached the pane's trailing rows
    (issue #711).

    Also runs a separate cold-start check (harness-control#93): the
    divergence logic above can only ever catch a pipe that WAS delivering
    and then stalled — it needs a baseline to diverge from. A pipe that has
    been dead since the terminal was created never gets one: an already-idle
    shell prompt renders once and then never changes, so every check sees
    identical content and "diverged" is permanently False. This is the
    common, live-reproduced shape of #93 — a shell that IS genuinely ready,
    sitting on a stable prompt, whose FIFO simply never forwarded anything
    (tmux's ``pipe-pane -o`` only captures output produced after it attaches;
    a fast shell can draw its prompt in the same instant, and the guaranteed
    "nudge a fresh prompt through the pipe" keystroke terminal_service.py
    already sends is not 100% reliable under load). The cold-start check is
    independent of any baseline: has the FIFO delivered ANYTHING since
    registration, within a short, fixed grace period? If not — and the live
    pane already shows real content — re-arm immediately instead of waiting
    on a divergence that structurally cannot happen.
    """

    def __init__(self):
        self._readers: Dict[str, threading.Event] = {}  # terminal_id -> stop flag
        self._threads: Dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

        # ---- pipe-pane liveness watchdog state (issue #388) ----
        # Monotonic timestamp of the last time this terminal is considered to
        # have delivered real, current output. Read by the watchdog to tell a
        # stalled pipe (pane moving, FIFO silent) from a genuinely idle one.
        # Updated from two places, not just the reader thread (round-3
        # Copilot review on #397, flagging this comment as stale): the reader
        # thread bumps it on every real byte pulled off the FIFO, AND
        # _rearm_stalled_pipe() also bumps it after a successful re-arm +
        # replay — deliberately, so the check immediately following a re-arm
        # sees "FIFO advanced" (via the replay, which bypasses the FIFO/
        # reader thread entirely) and doesn't misread the just-fixed pipe as
        # still stalled on the very next tick.
        self._last_data_at: Dict[str, float] = {}
        # Monotonic timestamp of when this reader was registered, and whether
        # the FIFO has EVER delivered a real byte since — the cold-start check
        # (harness-control#93) is "has anything come through, within this much
        # time of registration", entirely independent of the baseline/diverge
        # bookkeeping below (which presupposes at least one healthy delivery
        # to establish a baseline against). Tracked for every reader (like
        # _last_data_at above), not just enrolled ones, so the bookkeeping
        # stays uniform; only enrolled terminals ever have it consulted.
        self._registered_at: Dict[str, float] = {}
        self._ever_delivered: Dict[str, bool] = {}
        # Cold-start re-arm attempts (self-ROAST finding: a rearm() call that
        # succeeds does NOT mean the FIFO actually started delivering — only
        # the reader thread pulling a real byte off it flips _ever_delivered.
        # A genuinely, permanently dead pipe would otherwise re-trigger the
        # cold-start check every grace period forever. Bounded the same way
        # the rearm()-exception path already is, via a dedicated counter so
        # the two failure classes — "rearm() raised" vs. "rearm() succeeded
        # but the pipe still never delivered" — don't get conflated.
        self._cold_start_attempts: Dict[str, int] = {}
        # Per-terminal probes/re-arm callbacks (only tmux/pipe-pane terminals
        # register these; herdr and callers that pass none are never watched).
        self._pane_probe: Dict[str, PaneProbe] = {}
        self._rearm: Dict[str, RearmPipe] = {}
        self._fifo_buffer_probe: Dict[str, FifoBufferProbe] = {}
        self._fifo_screen_probe: Dict[str, FifoScreenProbe] = {}
        # Pre-reattach pane snapshot for survivors (cold_start_check=False) so
        # lines printed before restart are excluded from _fifo_reached_frame
        # comparisons (issue #1997).
        self._reattach_seed: Dict[str, str] = {}
        # Per-terminal watchdog bookkeeping: (last_pane_content, last_check_monotonic,
        # consecutive_diverging_checks). The full tail string (not a hash) is
        # stored so an accidental hash collision can never mask a real stall.
        self._liveness: Dict[str, Tuple[str, float, int]] = {}
        # What the pipe carried since that baseline (its last _CARRIED_MAX_CHARS).
        # Not the StatusMonitor buffer: every input clears that one.
        self._carried: Dict[str, str] = {}
        # Consecutive re-arm *failures* per terminal (rearm() raised). Reset on
        # any successful re-arm; once it hits PIPE_LIVENESS_MAX_REARM_FAILURES
        # the terminal is dropped from the watchdog instead of retrying forever.
        self._rearm_failures: Dict[str, int] = {}
        # Consecutive liveness-*probe* failures per terminal (probe() raised — the
        # session/window/whole tmux server is gone). Reset on any successful probe;
        # once it hits PIPE_LIVENESS_MAX_PROBE_FAILURES the terminal is dropped from
        # the watchdog instead of re-probing (and logging a traceback) every tick
        # forever (harness-control#845).
        self._probe_failures: Dict[str, int] = {}
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None

        FIFO_DIR.mkdir(parents=True, exist_ok=True)

    def create_reader(
        self,
        terminal_id: str,
        pane_probe: Optional[PaneProbe] = None,
        rearm: Optional[RearmPipe] = None,
        fifo_buffer_probe: Optional[FifoBufferProbe] = None,
        fifo_screen_probe: Optional[FifoScreenProbe] = None,
        *,
        cold_start_check: bool = True,
    ) -> bool:
        """Create FIFO and start reader thread.

        ``pane_probe``/``rearm`` are optional and only supplied by pipe-pane
        (tmux) callers. When both are given, the terminal is enrolled in the
        liveness watchdog (issue #388). Callers that omit them (or backends
        without pipe-pane) get exactly the old behavior — no watchdog.
        ``fifo_buffer_probe``/``fifo_screen_probe`` refine the health
        comparison in ``_fifo_reached_frame``.

        When ``cold_start_check=False`` (e.g., re-attaching a surviving pane
        after a server restart), ``_ever_delivered`` is seeded ``True`` so an
        idle pane with pre-existing content does not trigger cold-start tail
        replays or get dropped from the watchdog, and the current pane snapshot
        is recorded so pre-restart rows are excluded from frame-reach checks
        (issue #1997); the divergence check still protects against real stalls.

        Returns ``True`` if a new reader was created, or ``False`` if a reader
        already existed for ``terminal_id``.
        """
        fifo_path = FIFO_DIR / f"{terminal_id}.fifo"

        enroll = pane_probe is not None and rearm is not None

        with self._lock:
            if terminal_id in self._readers:
                return False

        # Capture the pre-reattach pane outside self._lock before starting the
        # reader so a redundant attach never probes and slow tmux calls never
        # block other terminals.
        reattach_seed: Optional[str] = None
        if not cold_start_check and pane_probe is not None:
            try:
                reattach_seed = pane_probe()
            except Exception:
                logger.debug(
                    "reattach seed probe for %s failed; skipping seed capture",
                    terminal_id,
                    exc_info=True,
                )
                reattach_seed = None

        with self._lock:
            if terminal_id in self._readers:
                return False

            _ensure_fifo(fifo_path)

            stop_flag = threading.Event()
            thread = threading.Thread(
                target=self._reader_loop,
                args=(terminal_id, fifo_path, stop_flag),
                daemon=True,
                name=f"fifo-{terminal_id}",
            )
            self._readers[terminal_id] = stop_flag
            self._threads[terminal_id] = thread
            # Seed the liveness clock BEFORE pipe-pane starts so the first
            # watchdog check has a baseline; the reader bumps it on real data.
            now = time.monotonic()
            self._last_data_at[terminal_id] = now
            self._registered_at[terminal_id] = now
            self._ever_delivered[terminal_id] = not cold_start_check
            if pane_probe is not None and rearm is not None:
                self._pane_probe[terminal_id] = pane_probe
                self._rearm[terminal_id] = rearm
            if fifo_buffer_probe is not None:
                self._fifo_buffer_probe[terminal_id] = fifo_buffer_probe
            if fifo_screen_probe is not None:
                self._fifo_screen_probe[terminal_id] = fifo_screen_probe
            if reattach_seed:
                self._reattach_seed[terminal_id] = reattach_seed
            thread.start()

        if enroll:
            self._ensure_watchdog()

        logger.info("Started FIFO reader for terminal %s", terminal_id)
        return True

    def resync(self, terminal_id: str) -> bool:
        """Answer a latched gap in ``terminal_id``'s stream with a fresh snapshot.

        Re-arms the pipe first, so output from here on flows through a fresh
        forwarder, then captures the live pane through the registered probe
        and hands the snapshot to the status monitor directly (see
        ``StatusMonitor.resync_from_snapshot``), not through the bus, which can
        drop it. True when the gap latch is cleared; False when there was none
        to clear, the terminal has no probe, the capture failed, or another gap
        arrived meanwhile (the caller retries).
        """
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        generation = status_monitor.stream_gap_generation(terminal_id)
        if generation is None:
            return False
        with self._lock:
            probe = self._pane_probe.get(terminal_id)
            rearm = self._rearm.get(terminal_id)
        if probe is None or rearm is None:
            return False
        try:
            rearm()
            content = probe()
        except Exception:
            logger.warning("could not resync terminal %s", terminal_id, exc_info=True)
            return False
        with self._lock:
            if terminal_id in self._pane_probe:
                self._last_data_at[terminal_id] = time.monotonic()
                # The pipe was just re-armed and the snapshot stands in for
                # what it has not forwarded yet: not a cold start to re-arm.
                self._ever_delivered[terminal_id] = True
        # Same CRLF replay as _rearm_stalled_pipe, for the same reason.
        return status_monitor.resync_from_snapshot(
            terminal_id, content.replace("\n", "\r\n"), generation
        )

    def has_reader(self, terminal_id: str) -> bool:
        """Whether a reader is running for ``terminal_id``."""
        with self._lock:
            return terminal_id in self._readers

    def stop_reader(self, terminal_id: str) -> bool:
        """Stop the reader thread (if running) and delete the FIFO file.

        Returns True only when the tracked reader has actually exited and the
        FIFO path is gone. Most callers ignore this — they tear down for side
        effects — but the deferred-init tombstone reclaimer uses it as a hard
        completeness signal, so a leaked reader thread or an unremovable file
        keeps the runtime cleanup retryable instead of being recorded as done.
        Timed-out readers remain tracked, with their stop flags set, until a
        later call observes their exit. They cannot be replaced in the meantime.

        The unlink is best-effort about the ABSENT case and runs even when no
        in-memory reader is tracked for ``terminal_id`` — e.g. retention cleanup
        iterating DB terminals after a server restart, where ``_readers`` is
        empty but stale ``*.fifo`` files may still be on disk. Without it those
        files would accumulate unbounded.
        """
        with self._lock:
            stop_flag = self._readers.get(terminal_id)
            thread = self._threads.get(terminal_id)
            if stop_flag is not None:
                stop_flag.set()
            # Drop watchdog bookkeeping so a re-created terminal starts clean and
            # the watchdog stops probing a gone pane.
            self._pane_probe.pop(terminal_id, None)
            self._rearm.pop(terminal_id, None)
            self._fifo_buffer_probe.pop(terminal_id, None)
            self._fifo_screen_probe.pop(terminal_id, None)
            self._reattach_seed.pop(terminal_id, None)
            self._liveness.pop(terminal_id, None)
            self._carried.pop(terminal_id, None)
            self._last_data_at.pop(terminal_id, None)
            self._rearm_failures.pop(terminal_id, None)
            self._registered_at.pop(terminal_id, None)
            self._ever_delivered.pop(terminal_id, None)
            self._cold_start_attempts.pop(terminal_id, None)
            self._probe_failures.pop(terminal_id, None)

        # Deliberately NOT stopping the watchdog thread here even when this was
        # the last enrolled terminal: doing it under a "now idle" check raced
        # against a concurrent create_reader() enrolling a new terminal between
        # this method releasing the lock and calling stop_watchdog() — the
        # watchdog thread that create_reader's _ensure_watchdog() decided was
        # still alive and reusable could be torn down out from under the newly
        # enrolled terminal, leaving it silently unwatched. A single lingering
        # thread waking every PIPE_LIVENESS_CHECK_INTERVAL_S to iterate an empty
        # dict is a cheap, correctness-preserving tradeoff instead; it is
        # actually torn down at process shutdown (api/main.py's lifespan).
        fifo_path = FIFO_DIR / f"{terminal_id}.fifo"

        complete = True
        if thread is not None:
            # The reader never blocks in open()/read() (non-blocking fd +
            # select with a timeout), so setting the flag is sufficient once
            # any in-flight publish finishes. No write-side "wakeup" open is
            # needed; the old wakeup raced with the reader's reopen cycle and
            # could strand the thread forever in a blocking FIFO open on an
            # unlinked inode (issue #382).
            thread.join(timeout=2.0)
            if thread.is_alive():
                # A slow in-flight publish can outlast the join even though
                # FIFO I/O is non-blocking. Keep it tracked for the next stop.
                logger.warning(
                    "FIFO reader thread for terminal %s did not exit "
                    "within 2s; retaining it for cleanup retry",
                    terminal_id,
                )
                complete = False
            else:
                logger.info("Stopped FIFO reader for terminal %s", terminal_id)

        with self._lock:
            # Another stop may have finished this generation and a subsequent
            # create may have replaced it while we joined. Never remove that
            # replacement's references or FIFO, or report it as reclaimed.
            if (
                self._readers.get(terminal_id) is not stop_flag
                or self._threads.get(terminal_id) is not thread
            ):
                return False
            if complete:
                self._readers.pop(terminal_id, None)
                self._threads.pop(terminal_id, None)

            # Unlink even for an untracked stale FIFO or a pending stop. Keep
            # this under the creation lock so a new reader cannot claim the
            # path between dropping the exited reader and removing its FIFO.
            try:
                fifo_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                complete = False
                logger.warning("Failed to remove FIFO for terminal %s: %s", terminal_id, exc)

        return complete

    def _reader_loop(self, terminal_id: str, fifo_path, stop_flag: threading.Event) -> None:
        """Read chunks from FIFO and publish to the event bus.

        Never blocks in a FIFO ``open()`` (issue #382): the previous design
        opened the pipe with a plain blocking ``O_RDONLY`` and reopened on
        every EOF, which parked the thread in the kernel's ``wait_for_partner``
        whenever no writer was attached. ``stop_reader``'s write-side wakeup
        only worked if the thread happened to be inside ``open()`` at that
        instant — miss the window (post-EOF reopen, error sleep) and the
        thread was stranded forever on an inode whose name had been unlinked.
        Accumulated leaks eventually wedged the whole server.

        Instead:
        - the read end is opened ``O_RDONLY | O_NONBLOCK``, which succeeds
          immediately for a FIFO even with no writer;
        - a keepalive write end is held by this process, so the pipe never
          reaches writer-count zero — ``select`` therefore only reports the fd
          readable when actual data arrives (avoiding the busy EOF spin a
          writer-less non-blocking FIFO would otherwise produce), and tmux
          detaching its ``pipe-pane`` writer produces no EOF churn at all;
        - ``select`` uses a timeout so the stop flag is observed within
          ``_POLL_INTERVAL`` seconds regardless of traffic.

        Chunks are also coalesced (``_COALESCE_WINDOW``) before publishing.
        Kiro's TUI animates a spinner at ~10 fps and each frame is a separate
        FIFO write — publishing one event per raw read floods the shared
        async queue (1024 slots, drop-on-full), and the dropped events wiped
        out worker state transitions that assign/handoff rely on. Batching
        every 50ms of chunks into one event drops the publish rate ~20x
        during bursts while staying well under the status monitor's 200ms
        quiescence debounce, so detection is unaffected and consumers see
        the same bytes in the same order.

        Liveness bookkeeping for the pipe-pane watchdog (issue #388) is
        recorded independent of coalescing, right when bytes are pulled off
        the FIFO — the watchdog only cares whether the FIFO delivered data
        in a window, not whether/when that data was published.
        """
        topic = f"terminal.{terminal_id}.output"
        read_fd = -1
        keepalive_fd = -1
        selector: selectors.BaseSelector | None = None
        pending = bytearray()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        # Time at which the currently-accumulating batch started.
        batch_start = 0.0
        try:
            # Non-blocking read open of a FIFO succeeds immediately (POSIX),
            # writer attached or not.
            read_fd = _open_fifo(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
            # With our read end open, a non-blocking write open cannot ENXIO.
            keepalive_fd = _open_fifo(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
            selector = selectors.DefaultSelector()
            selector.register(read_fd, selectors.EVENT_READ)

            while not stop_flag.is_set():
                # Wait at most _COALESCE_WINDOW so we always flush pending data
                # within one window even when the writer went silent mid-burst
                # (e.g. kiro's TUI paused between spinner frames). The
                # _POLL_INTERVAL upper bound is still honored when nothing has
                # been received yet (pending is empty).
                timeout = _COALESCE_WINDOW if pending else _POLL_INTERVAL
                readable = selector.select(timeout)
                if readable:
                    try:
                        raw = os.read(read_fd, CHUNK_SIZE)
                    except BlockingIOError:
                        raw = b""
                    if raw:
                        # Record liveness for the pipe-pane watchdog (issue
                        # #388): the watchdog treats "pane advanced but no
                        # byte delivered since the last check" as a stall.
                        # This must be recorded the instant bytes are pulled
                        # off the FIFO, independent of the coalescing/publish
                        # schedule below — the watchdog cares whether the FIFO
                        # delivered data, not whether/when a batch flushed.
                        #
                        # Only the current, active reader may update watchdog
                        # state. stop_reader keeps timed-out readers tracked
                        # but drops their liveness state immediately; a late
                        # read must not resurrect it. Check the generation and
                        # stop flag under the same lock as teardown and writes.
                        with self._lock:
                            if (
                                self._readers.get(terminal_id) is stop_flag
                                and not stop_flag.is_set()
                            ):
                                self._last_data_at[terminal_id] = time.monotonic()
                                self._ever_delivered[terminal_id] = True
                        if not pending:
                            batch_start = time.monotonic()
                        pending.extend(raw)

                # Flush conditions: window elapsed, size cap hit, or select
                # returned nothing (writer went idle). "Writer went idle"
                # matters because kiro's TUI can stop emitting bytes mid-turn
                # (waiting on an LLM response) — we must publish what we have
                # so status detection can see the current buffer state.
                if pending and (
                    time.monotonic() - batch_start >= _COALESCE_WINDOW
                    or len(pending) >= _COALESCE_MAX_BYTES
                    or not readable
                ):
                    text = decoder.decode(pending)
                    if text:
                        with self._lock:
                            if (
                                self._readers.get(terminal_id) is stop_flag
                                and terminal_id in self._pane_probe
                            ):
                                carried = self._carried.get(terminal_id, "") + text
                                self._carried[terminal_id] = carried[-_CARRIED_MAX_CHARS:]
                        bus.publish(topic, {"data": text})
                    pending.clear()
        except Exception as e:
            if not stop_flag.is_set():
                logger.error("FIFO reader for terminal %s exiting on error: %s", terminal_id, e)
        finally:
            # Flush any unpublished bytes so the last frame of a torn-down
            # terminal isn't lost — status/log consumers may need it.
            try:
                text = decoder.decode(pending, final=True)
                if text:
                    bus.publish(topic, {"data": text})
            except Exception:
                pass
            if selector is not None:
                try:
                    selector.close()
                except Exception:  # noqa: BLE001
                    pass
            for fd in (read_fd, keepalive_fd):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    # ---- pipe-pane liveness watchdog (issue #388) ---------------------------

    def _ensure_watchdog(self) -> None:
        """Start the single background watchdog thread on first enrolled reader."""
        with self._lock:
            if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
                return
            self._watchdog_stop.clear()
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                daemon=True,
                name="fifo-pipe-watchdog",
            )
            self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        """Stop the watchdog thread (shutdown / tests)."""
        self._watchdog_stop.set()
        thread = self._watchdog_thread
        if thread is not None:
            thread.join(timeout=2.0)

    def _watchdog_loop(self) -> None:
        while not self._watchdog_stop.wait(PIPE_LIVENESS_CHECK_INTERVAL_S):
            # Snapshot under _lock: create_reader()/stop_reader() mutate
            # _pane_probe concurrently (enroll/unenroll), and iterating a dict
            # while it's being resized raises RuntimeError — which would kill
            # this thread and permanently disable the watchdog (round-3
            # Copilot review on #397). The lock is released before calling
            # _check_pipe_liveness(), which takes it again itself per-terminal
            # — so no lock is held across the slow probe()/rearm() calls.
            with self._lock:
                terminal_ids = list(self._pane_probe.keys())
            for terminal_id in terminal_ids:
                try:
                    self._check_pipe_liveness(terminal_id)
                except Exception:
                    logger.exception("pipe-pane liveness check failed for terminal %s", terminal_id)

    def _take_baseline_locked(
        self, terminal_id: str, content: str, now: float, carried_before: int
    ) -> None:
        """Pin ``content`` as the healthy baseline and forget what was carried
        before it. Text that arrived during the check stays: the pane may have
        been captured without it. Caller holds the lock."""
        self._liveness[terminal_id] = (content, now, 0)
        self._carried[terminal_id] = self._carried.get(terminal_id, "")[carried_before:]

    def _check_pipe_liveness(self, terminal_id: str) -> None:
        """One liveness check for a terminal: re-arm a stalled pipe-pane forwarder.

        A stalled forwarder is invisible from inside the FIFO reader (no bytes to
        read, exactly like an idle terminal). The only ground truth is tmux's own
        live pane content, which keeps rendering through the stall. So:

        - FIFO delivered bytes since the last check AND its side reached the
          live pane frame AND the capture is not blank
                                    -> healthy: re-baseline to the live
          frame (a blank capture mid-``clear`` would seed a baseline the
          next silent check diverges from).
          It also counts as reached when all that the pane shows since the
          baseline came through the pipe (``_new_output_was_carried``).
        - FIFO delivered bytes but its side has NOT reached the live frame
                                      -> delivering: never a strike (a
          normalization mismatch on a busy pane must not re-arm a healthy
          pipe), and no re-baseline either — that would latch a frame the FIFO
          never showed (#711). The sticky baseline survives, so a stall that
          follows is caught against the pre-stall baseline once the FIFO goes
          silent.
        - FIFO silent AND pane content matches the baseline
                                      -> idle: do nothing.
        - FIFO silent AND pane content diverged from the baseline
                                      -> stall: strike; re-arm after
          ``PIPE_LIVENESS_STALL_CHECKS`` consecutive checks.

        Strikes reset on ANY byte arrival, so a genuinely partial stall whose
        pipe trickles one byte per interval is never caught — inherent to the
        bytes/no-bytes signal, and no worse than the #388 watchdog this
        extends.

        The baseline is pinned to the pane content last observed while the FIFO
        was confirmed delivering data (or the first-ever observation) — NOT to
        the immediately-previous check's content. This matters for a "burst-then-
        settle" stall: tmux can silently stop forwarding mid-burst and the pane
        then settles into a new, different, static frame before the next poll
        observes it (e.g. an AskUserQuestion menu finishing its render and
        sitting idle awaiting input — harness-control#148's live repro). Comparing
        only against the immediately-previous check's content would see exactly
        one diverging check (baseline -> new frame) followed by unchanging checks
        thereafter (new frame -> same new frame), resetting the strike counter to
        0 forever — even though the FIFO-fed buffer is permanently stuck on stale
        mid-burst content. Pinning the baseline until the FIFO actually delivers
        data again means every check keeps comparing against the ORIGINAL
        pre-stall content, so a settle-and-freeze keeps accumulating strikes
        exactly like an ongoing divergence would.

        Requiring BOTH "diverged from baseline" and "FIFO silent" is what stops a
        legitimately idle terminal (pane unchanged, FIFO silent) from triggering
        a needless re-pipe. Re-arm only after ``PIPE_LIVENESS_STALL_CHECKS``
        consecutive checks confirm the divergence persists (default 2 — a single
        diverging check can be a false positive on a healthy-but-bursty pipe).

        Before any of that, a separate cold-start check (harness-control#93)
        runs first: has the FIFO delivered ANYTHING since the terminal was
        registered, within ``PIPE_LIVENESS_COLD_START_GRACE_S``? This is not
        a variant of the divergence logic — it is checked instead of it,
        because divergence requires a healthy baseline to diverge FROM, and a
        pipe that's been dead since t=0 never gets one. See module docstring.
        """
        probe = self._pane_probe.get(terminal_id)
        rearm = self._rearm.get(terminal_id)
        if probe is None or rearm is None:
            return
        fifo_buffer_probe = self._fifo_buffer_probe.get(terminal_id)
        fifo_screen_probe = self._fifo_screen_probe.get(terminal_id)

        # Clock BEFORE the probes: a burst landing inside them counts toward
        # the next interval instead of striking a healthy pipe.
        now = time.monotonic()
        with self._lock:
            carried_before = len(self._carried.get(terminal_id, ""))

        # probe() is a slow tmux `capture-pane` call — deliberately made
        # without holding self._lock so it never blocks stop_reader() (or
        # other terminals' housekeeping) for its duration.
        try:
            content = probe()
        except Exception:
            # The session/window/whole tmux server is gone, so probe() raises
            # (e.g. libtmux ObjectDoesNotExist) and will keep raising every tick.
            # Nothing downstream (the re-arm / cold-start counters) is ever reached
            # on this path, so without a dedicated bound a dead terminal produces an
            # unbounded per-tick traceback storm across every ghost terminal
            # (harness-control#845). Bound it exactly like the re-arm and cold-start
            # give-up paths: count consecutive probe failures and, after
            # PIPE_LIVENESS_MAX_PROBE_FAILURES, drop the terminal from the watchdog,
            # emitting ONE summary WARNING instead of a traceback per tick.
            with self._lock:
                # stop_reader() may have unenrolled this terminal while probe()
                # was in flight; don't resurrect state for a terminal that's gone.
                if terminal_id not in self._pane_probe:
                    return
                failures = self._probe_failures.get(terminal_id, 0) + 1
                if failures >= PIPE_LIVENESS_MAX_PROBE_FAILURES:
                    self._pane_probe.pop(terminal_id, None)
                    self._rearm.pop(terminal_id, None)
                    self._fifo_buffer_probe.pop(terminal_id, None)
                    self._fifo_screen_probe.pop(terminal_id, None)
                    self._reattach_seed.pop(terminal_id, None)
                    self._liveness.pop(terminal_id, None)
                    self._carried.pop(terminal_id, None)
                    self._rearm_failures.pop(terminal_id, None)
                    self._registered_at.pop(terminal_id, None)
                    self._ever_delivered.pop(terminal_id, None)
                    self._cold_start_attempts.pop(terminal_id, None)
                    self._probe_failures.pop(terminal_id, None)
                    give_up = True
                else:
                    self._probe_failures[terminal_id] = failures
                    give_up = False
            if give_up:
                logger.warning(
                    "pipe-pane liveness probe for terminal %s failed %d consecutive "
                    "times (session/window/server gone); dropping it from the watchdog",
                    terminal_id,
                    PIPE_LIVENESS_MAX_PROBE_FAILURES,
                )
            else:
                logger.debug(
                    "pipe-pane liveness probe for terminal %s failed (%d/%d); will retry",
                    terminal_id,
                    failures,
                    PIPE_LIVENESS_MAX_PROBE_FAILURES,
                )
            return
        # Phase 1 (short lock): read the state this check decides on. The FIFO
        # probes and the frame comparison are expensive (a pyte render under
        # StatusMonitor's lock, regex passes over the whole buffer), so they
        # run outside self._lock and only when their result can change the
        # decision: a delivering interval always compares, a silent interval
        # only when the pane diverged from the baseline (#717 F9/F10), and an
        # idle or first-observation check never does.
        with self._lock:
            # stop_reader() may have unenrolled this terminal while probe()
            # was in flight above. Re-check membership before touching any
            # per-terminal state: writing back unconditionally (the previous
            # behavior) would resurrect dict entries for a terminal that is
            # gone — _watchdog_loop only ever iterates _pane_probe, so a
            # resurrected entry in _liveness/_last_data_at is never revisited
            # and never cleaned up, leaking slowly across create/stop churn.
            if terminal_id not in self._pane_probe:
                return
            # probe() succeeded — the session is reachable again, so clear any
            # accumulated probe-failure strikes (harness-control#845): a brief
            # transient must never accumulate across recoveries into a false drop.
            self._probe_failures.pop(terminal_id, None)
            last_data_at = self._last_data_at.get(terminal_id, 0.0)
            prev = self._liveness.get(terminal_id)
            ever_delivered = self._ever_delivered.get(terminal_id, True)
            registered_at = self._registered_at.get(terminal_id)
            reattach_seed = self._reattach_seed.get(terminal_id)
            carried = self._carried.get(terminal_id, "")
            baseline_content: Optional[str] = None
            last_check_at = 0.0
            strikes = 0
            diverged = False
            bytes_arrived = False
            if prev is not None:
                baseline_content, last_check_at, strikes = prev
                diverged = content != baseline_content
                bytes_arrived = last_data_at >= last_check_at
            need_frame_evidence = prev is not None and (
                bytes_arrived
                or (diverged and (fifo_screen_probe is not None or fifo_buffer_probe is not None))
            )

        # Phase 2 (no lock): both FIFO-side probes take StatusMonitor's lock
        # (and the screen probe may render a pyte grid) and the frame
        # comparison regexes the whole buffer — all outside self._lock so
        # they never block stop_reader() or a reader thread's liveness
        # write. The screen tier decides alone; the rolling buffer is read
        # only when there is no screen. None means "no usable evidence".
        frame_reached: Optional[bool] = None
        screen_text = None
        fifo_buffer: Optional[str] = None
        if need_frame_evidence:
            if fifo_screen_probe is not None:
                try:
                    screen_text = fifo_screen_probe()
                except Exception:
                    logger.debug(
                        "fifo screen probe for %s failed; using raw-buffer comparison",
                        terminal_id,
                        exc_info=True,
                    )
                    screen_text = None
            if screen_text is not None:
                frame_reached = _fifo_reached_frame(screen_text, content)
            elif fifo_buffer_probe is not None:
                try:
                    fifo_buffer = fifo_buffer_probe()
                except Exception:
                    logger.debug(
                        "fifo buffer probe for %s failed; skipping its evidence this check",
                        terminal_id,
                        exc_info=True,
                    )
                    fifo_buffer = None
                if fifo_buffer is not None:
                    frame_reached = _fifo_reached_frame(None, content, fifo_buffer)
            if frame_reached is False and reattach_seed:
                # Check the unstripped pane first so a one-row seed never strips
                # a prompt the FIFO already carries after `clear`. A stripped
                # pane must anchor at least two non-blank rows so a repeated
                # prompt cannot pass the #711 one-row guard.
                frame_pane = _strip_reattach_seed(reattach_seed, content)
                if frame_pane != content:
                    frame_reached = (
                        _fifo_reached_frame(screen_text, frame_pane, require_two_row_anchor=True)
                        if screen_text is not None
                        else _fifo_reached_frame(
                            None, frame_pane, fifo_buffer or "", require_two_row_anchor=True
                        )
                    )

            # Not while the StatusMonitor buffer shows nothing: an input has emptied it,
            # and without a replay a dead pipe would leave the status stuck.
            buffer_is_blank = fifo_buffer is not None and not _normalize_stream_text(fifo_buffer)
            if frame_reached is False and baseline_content is not None and not buffer_is_blank:
                frame_reached = _new_output_was_carried(baseline_content, content, carried)

        do_rearm = False
        cold_start = False
        cold_start_give_up = False
        with self._lock:
            if terminal_id not in self._pane_probe:
                return
            last_data_at = self._last_data_at.get(terminal_id, 0.0)
            bytes_arrived = prev is not None and last_data_at >= last_check_at

            # ---- cold-start check (harness-control#93) ----
            # `.get(..., True)` / `registered_at is None` default to "not a
            # cold start": entries created via create_reader() always have
            # both set, but tests that poke _pane_probe/_rearm/_last_data_at
            # directly (bypassing create_reader) leave them absent, and must
            # keep exercising only the pre-existing divergence path.
            ever_delivered = self._ever_delivered.get(terminal_id, True)
            registered_at = self._registered_at.get(terminal_id)
            if (
                not ever_delivered
                and registered_at is not None
                and now - registered_at >= PIPE_LIVENESS_COLD_START_GRACE_S
                and content.strip()
            ):
                # The FIFO has never delivered a single byte in the grace
                # period since registration, yet the live pane already has
                # real content — the forwarder never started, full stop.
                #
                # self-ROAST finding: a rearm() call SUCCEEDING does not mean
                # the pipe actually started delivering — only the reader
                # thread pulling a real byte off it flips `ever_delivered`
                # (the replay below publishes straight to the event bus,
                # bypassing the FIFO entirely, so it never touches that
                # flag). Without a bound, a genuinely, permanently dead pipe
                # would re-trigger this exact branch every grace period
                # forever: an unbounded stop/start + replay loop, live-
                # reproduced (5/5 checks all re-armed with a never-delivering
                # fake FIFO). Bounded the same way the rearm()-exception path
                # already is, via a dedicated counter/constant so the two
                # failure classes don't get conflated.
                attempts = self._cold_start_attempts.get(terminal_id, 0) + 1
                if attempts > PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS:
                    cold_start_give_up = True
                    self._pane_probe.pop(terminal_id, None)
                    self._rearm.pop(terminal_id, None)
                    self._fifo_buffer_probe.pop(terminal_id, None)
                    self._fifo_screen_probe.pop(terminal_id, None)
                    self._reattach_seed.pop(terminal_id, None)
                    self._liveness.pop(terminal_id, None)
                    self._carried.pop(terminal_id, None)
                    self._rearm_failures.pop(terminal_id, None)
                    self._registered_at.pop(terminal_id, None)
                    self._ever_delivered.pop(terminal_id, None)
                    self._cold_start_attempts.pop(terminal_id, None)
                    self._probe_failures.pop(terminal_id, None)
                else:
                    self._cold_start_attempts[terminal_id] = attempts
                    # Reset the grace-period clock so the NEXT evaluation is
                    # a fresh grace period after THIS attempt, not literally
                    # the very next watchdog tick (~PIPE_LIVENESS_CHECK_
                    # INTERVAL_S later) — gives each rearm a real chance to
                    # start delivering before being judged again.
                    self._registered_at[terminal_id] = now
                    cold_start = True
                    do_rearm = True
                    # Reset liveness bookkeeping to the post-rearm state so
                    # the divergence check starts clean on the next tick
                    # instead of possibly re-triggering off a baseline
                    # captured before rearm.
                    self._take_baseline_locked(terminal_id, content, now, carried_before)
            else:
                if prev is None:
                    # First observation: establish a baseline, never act on it.
                    self._take_baseline_locked(terminal_id, content, now, carried_before)
                else:
                    baseline_content, _last_check_at, strikes = prev

                    if bytes_arrived and frame_reached is not False and content.strip():
                        # Healthy: the FIFO reached the live pane frame, or
                        # there is no FIFO-side evidence and the #388
                        # bytes-arrived heuristic decides (a caller enrolled
                        # without probes re-baselines on byte arrival). A
                        # blank capture (mid-`clear`) would seed a baseline
                        # the next silent check diverges from.
                        self._take_baseline_locked(terminal_id, content, now, carried_before)
                    elif bytes_arrived:
                        # Delivering, so never a strike, and the byte arrival
                        # itself is evidence of life: strikes reset, exactly
                        # as any byte arrival did before this watchdog grew a
                        # frame check. Re-baselining here would latch a frame
                        # the FIFO never showed (#711), so the sticky
                        # baseline stays; a stall that follows is caught once
                        # the FIFO goes silent.
                        self._liveness[terminal_id] = (baseline_content, now, 0)
                    elif diverged and frame_reached:
                        # frame_reached is True only from real probe evidence
                        # here: None (no evidence) took the healthy branch
                        # above via the #388 bytes-arrived heuristic.
                        # The pipe is silent but the FIFO side has caught up
                        # to the live pane (the reader's coalesce window and
                        # the StatusMonitor queue can lag the read that set
                        # last_data_at): the frame WAS delivered, so this is
                        # a reconcile, not a stall — advance the baseline and
                        # leave strikes alone rather than striking a pipe
                        # that just delivered (#717 panel F1). A blank pane
                        # lands here too (nothing on it is undelivered):
                        # striking it would re-arm a terminal that stays
                        # blank every few checks, forever. A stall behind the
                        # blank frame still diverges once the pane draws.
                        self._take_baseline_locked(terminal_id, content, now, carried_before)
                    elif diverged:
                        # FIFO silent since the last check. Compare against the
                        # STICKY baseline (last known-healthy content), not the
                        # previous check's content — see docstring for why this
                        # matters for a burst-then-settle stall. Full tail
                        # string compared, not a hash: a hash collision would
                        # make this False and mask a real stall (negligible
                        # probability, but the string is just as cheap to
                        # compare and collision-free).
                        #
                        # Tradeoff (round-3 review, call-me-ram): pinning the
                        # baseline means ANY one-shot pane divergence seen
                        # while the FIFO happens to be silent — not just a
                        # genuine stall — now accumulates strikes toward a
                        # re-arm, where the old previous-check comparison
                        # would have reset on the very next unchanging check.
                        # E.g. an attached client resizing the pane, causing
                        # tmux to rewrap the captured tail once, then nothing
                        # further changing. The cost of a false-positive
                        # re-arm here is mild (a stop/start on an otherwise-
                        # idle pipe plus one snapshot replay), and it's the
                        # unavoidable price of catching a stall that settles
                        # into a new static frame — accepted deliberately.
                        strikes += 1
                        if strikes >= PIPE_LIVENESS_STALL_CHECKS:
                            do_rearm = True
                            strikes = 0

                        # Baseline is intentionally left unchanged (not reset
                        # to `content`) so a burst-then-settle stall keeps
                        # accumulating strikes against the original pre-stall
                        # baseline across checks where the now-static content
                        # no longer changes.
                        self._liveness[terminal_id] = (baseline_content, now, strikes)
                    else:
                        # Idle: pane unchanged and the FIFO silent.
                        self._liveness[terminal_id] = (baseline_content, now, 0)

        if cold_start_give_up:
            logger.error(
                "pipe-pane forwarder for terminal %s never started delivering after "
                "%d cold-start re-arm attempts — giving up and dropping it from the "
                "liveness watchdog",
                terminal_id,
                PIPE_LIVENESS_MAX_COLD_START_ATTEMPTS,
            )
            return

        if not do_rearm:
            return

        self._rearm_stalled_pipe(terminal_id, content, rearm, cold_start=cold_start)

    def _rearm_stalled_pipe(
        self, terminal_id: str, content: str, rearm: RearmPipe, *, cold_start: bool
    ) -> None:
        """Re-arm a confirmed-stalled pipe-pane forwarder and replay the live
        pane snapshot into the pipeline, shared by both stall checks above —
        they differ only in HOW a stall is detected, not in what happens once
        one is confirmed.

        Bytes lost during the stall are gone (tmux never buffered them), but
        the pane's *current* content is not — replay it into the pipeline so
        the StatusMonitor buffer / GET output immediately reflect the live
        screen instead of staying frozen until the agent happens to emit
        something new. This is also what makes the cold-start case actually
        resolve: the replay publishes straight to the event bus, bypassing
        the FIFO reader entirely, so wait_for_shell()'s buffer read is
        satisfied even though the FIFO itself never delivered a byte.

        capture-pane output is joined with a bare "\\n" (clients/tmux.py's
        get_history), which is linefeed-without-carriage-return. pyte's
        screen (fed by StatusMonitor for CAO_PYTE_STATUS providers — on by
        default, and opted into by claude_code, exactly the provider #388
        was filed against) defaults LNM (line-feed/new-line mode) off, so a
        bare "\\n" advances the row without returning to column 0: each
        replayed line renders indented past the previous one
        ("staircasing"), and the composited screen no longer matches the
        real pane until a later cursor-addressed repaint happens to paper
        over it — meaning status detection can stay broken after the very
        re-arm meant to fix it. Replaying with "\\r\\n" makes pyte treat it as
        a real newline, matching what a real terminal does with tmux's own
        capture-pane output. The replay additionally starts on a fresh line
        when the stale buffer tail ends mid-line, so the replayed content
        cannot splice onto it.
        """
        logger.warning(
            "pipe-pane forwarder for terminal %s appears %s — re-arming",
            terminal_id,
            (
                "never started forwarding (cold-start, harness-control#93)"
                if cold_start
                else "stalled (the FIFO side never reached the live pane frame)"
            ),
        )
        try:
            rearm()
        except Exception:
            logger.exception("failed to re-arm pipe-pane for terminal %s", terminal_id)
            with self._lock:
                if terminal_id not in self._pane_probe:
                    return
                failures = self._rearm_failures.get(terminal_id, 0) + 1
                self._rearm_failures[terminal_id] = failures
                give_up = failures >= PIPE_LIVENESS_MAX_REARM_FAILURES
                if give_up:
                    self._pane_probe.pop(terminal_id, None)
                    self._rearm.pop(terminal_id, None)
                    self._fifo_buffer_probe.pop(terminal_id, None)
                    self._fifo_screen_probe.pop(terminal_id, None)
                    self._reattach_seed.pop(terminal_id, None)
                    self._liveness.pop(terminal_id, None)
                    self._carried.pop(terminal_id, None)
                    self._rearm_failures.pop(terminal_id, None)
                    self._registered_at.pop(terminal_id, None)
                    self._ever_delivered.pop(terminal_id, None)
                    self._cold_start_attempts.pop(terminal_id, None)
                    self._probe_failures.pop(terminal_id, None)
            if give_up:
                # Not a silent retry-forever: a re-arm that keeps failing
                # (e.g. the tmux pane is gone) previously re-struck and
                # re-attempted every ~PIPE_LIVENESS_STALL_CHECKS intervals
                # indefinitely, each logging at WARNING/exception — bounded
                # but noisy forever. Give up after N consecutive failures and
                # say so loudly instead.
                logger.error(
                    "pipe-pane forwarder for terminal %s failed to re-arm %d "
                    "consecutive times — giving up and dropping it from the "
                    "liveness watchdog",
                    terminal_id,
                    failures,
                )
            return

        # A stale tail ending mid-line would splice onto the first replayed
        # line ("sh-4.2$printf") and strike into another re-arm; a tail
        # already at a line terminator needs no extra blank line.
        buffer_tail = ""
        buffer_probe = self._fifo_buffer_probe.get(terminal_id)
        if buffer_probe is not None:
            try:
                buffer_tail = buffer_probe()
            except Exception:
                buffer_tail = ""
        replay = content.replace("\n", "\r\n")
        if buffer_tail and not buffer_tail.endswith(("\n", "\r")):
            replay = "\r\n" + replay
        with self._lock:
            if terminal_id not in self._pane_probe:
                return
            self._rearm_failures.pop(terminal_id, None)
            self._last_data_at[terminal_id] = time.monotonic()

        bus.publish(f"terminal.{terminal_id}.output", {"data": replay})


# Module-level singleton
fifo_manager = FifoManager()
