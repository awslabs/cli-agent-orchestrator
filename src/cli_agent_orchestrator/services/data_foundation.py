"""Data Foundation P0: settings, the durable event sink, and retention sweeps.

The durable event store is OFF by default (``data_foundation.events.enabled``,
env ``CAO_EVENT_STORE_ENABLED``). With it off nothing is written to the
``events`` table and the in-memory ``EventLog`` behaves exactly as before.

``spawn_edges`` rows are written whatever the setting, like ``launch_records``
(see ``docs/design/data-foundation-p0.md`` section 5.2). Their retention is
``data_foundation.spawn_edges.retention_days``.

Disk writes never block the caller: ``EventLog.append`` hands each row to one
FIFO writer thread (order preserved), and a backlog past ``SINK_CAPACITY``
drops the row from disk only. Only a metadata projection reaches disk
(``disk_projection``). Expired rows are pruned at startup and then every
``PRUNE_INTERVAL_S`` by ``event_store_prune_daemon``, whether or not events arrive.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from concurrent.futures import wait as wait_futures
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from cli_agent_orchestrator.services.config_service import ConfigService

logger = logging.getLogger(__name__)

EVENTS_ENABLED_KEY = "data_foundation.events.enabled"
EVENTS_RETENTION_KEY = "data_foundation.events.retention_days"
SPAWN_EDGES_RETENTION_KEY = "data_foundation.spawn_edges.retention_days"

DEFAULT_EVENTS_RETENTION_DAYS = 14
DEFAULT_SPAWN_EDGES_RETENTION_DAYS = 90

#: Most rows waiting for the writer thread; past it a row is dropped from disk only.
SINK_CAPACITY = 10_000

#: How often cao-server prunes expired events while it runs.
PRUNE_INTERVAL_S = 3600.0

#: Longest the server waits at shutdown for queued event writes before it drops them.
SINK_SHUTDOWN_TIMEOUT_S = 5.0


_EVENTS_ENV_VAR = "CAO_EVENT_STORE_ENABLED"

# (settings path, file signature, env value) -> answer. Read on every event, so
# settings.json is parsed again only when the file or the env var changes.
_enabled_cache: Optional[Tuple[Tuple[Any, ...], bool]] = None


def _settings_signature() -> Tuple[Any, ...]:
    path = ConfigService.path()
    try:
        st = path.stat()
        file_sig: Optional[Tuple[int, int, int]] = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        file_sig = None
    return (str(path), file_sig, os.environ.get(_EVENTS_ENV_VAR))


def event_store_enabled() -> bool:
    """Whether ``EventLog`` rows are also written to the ``events`` table.

    Cached: settings.json is read again only when its inode, size or mtime, or
    the ``CAO_EVENT_STORE_ENABLED`` env var, changes. A check costs one ``stat``.
    """
    global _enabled_cache
    try:
        key = _settings_signature()
    except Exception:
        key = None
    cached = _enabled_cache
    if key is not None and cached is not None and cached[0] == key:
        return cached[1]
    try:
        value = ConfigService.get(EVENTS_ENABLED_KEY, default=False) is True
    except Exception:
        logger.warning("Could not read %s; the event store stays off", EVENTS_ENABLED_KEY)
        return False
    if key is not None:
        _enabled_cache = (key, value)
    return value


def _retention_days(key: str, default: int) -> int:
    try:
        value = ConfigService.get(key, default=default)
    except Exception:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        logger.warning("Ignoring invalid %s=%r; using %d", key, value, default)
        return default
    return value


def event_store_retention_days() -> int:
    """Days stored events are kept; ``0`` keeps them forever."""
    return _retention_days(EVENTS_RETENTION_KEY, DEFAULT_EVENTS_RETENTION_DAYS)


def spawn_edges_retention_days() -> int:
    """Days ended launches' lineage edges are kept; ``0`` keeps them forever."""
    return _retention_days(SPAWN_EDGES_RETENTION_KEY, DEFAULT_SPAWN_EDGES_RETENTION_DAYS)


def _cutoff(days: int) -> Optional[datetime]:
    """Rows older than this expire; ``None`` keeps all. Never raises.

    A window past the calendar's start (``retention_days=10000000``) saturates to
    the earliest datetime, so nothing expires instead of the sweep raising.
    """
    if days == 0:
        return None
    try:
        return datetime.now(timezone.utc) - timedelta(days=days)
    except OverflowError:
        return datetime.min.replace(tzinfo=timezone.utc)


def prune_expired_events() -> int:
    """Delete stored events past their retention window. Never raises."""
    cutoff = _cutoff(event_store_retention_days())
    if cutoff is None:
        return 0
    try:
        from cli_agent_orchestrator.clients import database

        return database.prune_events(cutoff)
    except Exception as e:
        logger.warning(f"Event store prune failed: {e}")
        return 0


def prune_expired_spawn_edges() -> int:
    """Delete ended launches' edges past their retention window. Never raises."""
    cutoff = _cutoff(spawn_edges_retention_days())
    if cutoff is None:
        return 0
    try:
        from cli_agent_orchestrator.clients import database

        return database.prune_spawn_edges(cutoff)
    except Exception as e:
        logger.warning(f"Spawn edge prune failed: {e}")
        return 0


#: Disk bounds for the id strings an agent can supply (``/agui/v1/emit_ui`` takes
#: them unbounded). A real terminal id is 8 hex chars; session and component
#: names are short labels. shortcut: truncation, not refusal, so the live ring
#: and stream are unchanged; bound the route's fields if they need refusing.
MAX_STORED_TERMINAL_ID = 64
MAX_STORED_LABEL = 256


def _bounded(value: Any, limit: int) -> Any:
    return value[:limit] if isinstance(value, str) else value


def disk_projection(event: Dict[str, Any]) -> Dict[str, Any]:
    """The copy of an ``EventLog`` row that may be stored: metadata only.

    An agent UI intent (``/agui/v1/emit_ui``, ``InProcessUiEmitter``) carries
    agent-authored ``ui.props`` (approval text, choice prompts). The live ring and
    stream keep them; disk keeps only the component name, so a row refilled after
    a restart replays the intent without its props. The agent-suppliable
    ``terminal_id``, ``session_name`` and component name are length-bounded.
    """
    row = {
        **event,
        "terminal_id": _bounded(event.get("terminal_id"), MAX_STORED_TERMINAL_ID),
        "session_name": _bounded(event.get("session_name"), MAX_STORED_LABEL),
    }
    detail = event.get("detail")
    if not isinstance(detail, dict) or not isinstance(detail.get("ui"), dict):
        return row
    src = detail["ui"]
    ui: Dict[str, Any] = {
        "component": _bounded(src.get("component"), MAX_STORED_LABEL),
        "props_stored": False,
    }
    # A refusal record's fold count (services/agui/refusal.py) is metadata: keep a
    # positive integer only, as the AG-UI adapter does (agui_stream.py, more_refused).
    more = src.get("more_refused")
    if isinstance(more, int) and not isinstance(more, bool) and more > 0:
        ui["more_refused"] = more
    return {**row, "detail": {**detail, "ui": ui}}


async def event_store_prune_daemon() -> None:
    """cao-server task: prune expired events every ``PRUNE_INTERVAL_S``. Never dies.

    Runs whatever the setting, so rows kept from when the store was on still age
    out after it is turned off. The startup pass is ``cleanup_old_data``.
    """
    while True:
        await asyncio.sleep(PRUNE_INTERVAL_S)
        try:
            await asyncio.to_thread(prune_expired_events)
        except Exception:
            logger.exception("Event store prune daemon error")


def load_recent_events(since: datetime, limit: int) -> List[Dict[str, Any]]:
    """The stored rows the ring refills from (see ``database.load_recent_events``). May raise."""
    from cli_agent_orchestrator.clients import database

    return database.load_recent_events(since, limit)


class EventSink:
    """One FIFO writer thread for ``events`` rows, bounded, never blocking the caller."""

    def __init__(self, capacity: int = SINK_CAPACITY) -> None:
        self._capacity = capacity
        self._executor: Optional[ThreadPoolExecutor] = None
        self._lock = threading.Lock()
        self._pending = 0
        self.dropped = 0
        self._last_drop_log = 0.0
        self.write_failures = 0
        self._last_failure_log = float("-inf")
        self._closed = False
        self._futures: "set[Future[None]]" = set()

    @property
    def closed(self) -> bool:
        """True once ``shutdown`` has started: later rows are dropped."""
        return self._closed

    def submit(self, event: Dict[str, Any]) -> None:
        """Queue ``event`` for disk. Call with the ring's lock held to keep disk order."""
        with self._lock:
            if self._closed:
                self.dropped += 1
                return
            if self._pending >= self._capacity:
                self.dropped += 1
                now = time.monotonic()
                if now - self._last_drop_log >= 60.0:
                    self._last_drop_log = now
                    logger.warning(
                        "Event store backlog full; %d row(s) not written to disk", self.dropped
                    )
                return
            self._pending += 1
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="cao-event-store"
                )
            # Submitted under the same lock as the closed check, so shutdown()
            # cannot close the executor in between (submit itself is quick).
            future = self._executor.submit(self._write, event)
            self._futures.add(future)
        future.add_done_callback(self._futures.discard)

    def _write(self, event: Dict[str, Any]) -> None:
        try:
            from cli_agent_orchestrator.clients import database

            database.insert_events([event])
        except Exception as e:
            # Rate-limited like the backlog-full warning: a DB fault (locked past
            # the busy timeout, disk full) would otherwise log once per event.
            with self._lock:
                self.write_failures += 1
                now = time.monotonic()
                log_now = now - self._last_failure_log >= 60.0
                if log_now:
                    self._last_failure_log = now
                failures = self.write_failures
            if log_now:
                logger.warning(
                    "Event store write failed (%d failure(s) so far), latest for %s: %s",
                    failures,
                    event.get("id"),
                    e,
                )
        finally:
            with self._lock:
                self._pending -= 1

    def shutdown(self, timeout: float = SINK_SHUTDOWN_TIMEOUT_S) -> int:
        """Stop taking rows, drain, cancel the rest, and wait for the writer: all by ``timeout``.

        The queue drains until ``timeout`` minus a grace slice; whatever is still
        queued then is cancelled, and the grace slice waits for the one write that
        is running to commit, so the caller (the lifespan, before it releases the
        server lock) sees no write left in flight. A write still running past the
        deadline is logged; one SQLite write is bounded by its busy timeout.
        Returns how many queued rows were cancelled.
        """
        deadline = time.monotonic() + timeout
        grace = min(1.0, timeout / 2)
        with self._lock:
            self._closed = True
            executor = self._executor
        if executor is None:
            return 0
        try:
            executor.submit(lambda: None).result(timeout=max(0.0, timeout - grace))
        except FutureTimeout:
            pass
        with self._lock:
            # Snapshot first: a cancelled future's done-callback drops it from the set.
            outstanding = list(self._futures)
        executor.shutdown(wait=False, cancel_futures=True)
        cancelled = sum(1 for f in outstanding if f.cancelled())
        _, running = wait_futures(outstanding, timeout=max(0.0, deadline - time.monotonic()))
        if cancelled:
            logger.warning("Event store shutdown: %d queued row(s) not written to disk", cancelled)
        if running:
            logger.error("Event store shutdown: a disk write was still running at the deadline")
        return cancelled

    def flush(self, timeout: float = 30.0) -> None:
        """Wait for every row queued so far (tests)."""
        with self._lock:
            executor = None if self._closed else self._executor
        if executor is not None:
            done: Future[None] = executor.submit(lambda: None)
            done.result(timeout=timeout)


_sink: Optional[EventSink] = None
_sink_lock = threading.Lock()

#: The trace ids of each terminal id's CURRENT launch incarnation, as cao-server
#: records them (``terminal_service``). ``EventLog.append`` stamps the disk row with
#: them when the event happens, so a delayed writer never has to guess the
#: incarnation from table state that may have changed since (a reused id, an
#: unrecorded launch, a teardown). ``(None, None)``: the incarnation has no edge.
#: shortcut: bounded LRU, so an evicted id falls back to the writer's time-based
#: lookup; enough for any realistic number of live terminals.
LAUNCH_TRACE_CAPACITY = 10_000
_launch_traces: "OrderedDict[str, Tuple[Optional[str], Optional[str]]]" = OrderedDict()
_launch_traces_lock = threading.Lock()


def note_launch_trace(terminal_id: str, trace_id: Optional[str], span_id: Optional[str]) -> None:
    """Record the trace ids a new incarnation of ``terminal_id`` stamps its events with."""
    with _launch_traces_lock:
        _launch_traces.pop(terminal_id, None)
        _launch_traces[terminal_id] = (trace_id, span_id)
        while len(_launch_traces) > LAUNCH_TRACE_CAPACITY:
            _launch_traces.popitem(last=False)


def launch_trace_of(terminal_id: Optional[str]) -> Optional[Tuple[Optional[str], Optional[str]]]:
    """The current incarnation's trace ids, or None when this process never noted one."""
    if not terminal_id:
        return None
    with _launch_traces_lock:
        return _launch_traces.get(terminal_id)


def get_event_sink() -> EventSink:
    """The process-wide sink (lazily created). After shutdown it stays closed."""
    global _sink
    with _sink_lock:
        if _sink is None:
            _sink = EventSink()
        return _sink


def open_event_sink() -> None:
    """Replace a closed sink with a fresh one (cao-server startup, ``attach_store``)."""
    global _sink
    with _sink_lock:
        if _sink is not None and _sink.closed:
            _sink = EventSink()


def shutdown_event_sink(timeout: float = SINK_SHUTDOWN_TIMEOUT_S) -> int:
    """Bounded stop of the sink (cao-server shutdown). Never raises.

    The closed sink stays the singleton, so an event appended after shutdown is
    dropped instead of opening a new writer after the server lock is released.
    A server restarted in the same process (tests) reopens it in ``attach_store``.
    """
    global _sink
    with _sink_lock:
        if _sink is None:
            _sink = EventSink()
        sink = _sink
    try:
        return sink.shutdown(timeout)
    except Exception:
        logger.warning("Event store shutdown failed", exc_info=True)
        return 0


def flush_event_sink(timeout: float = 30.0) -> None:
    """Wait for the queued event writes, if a sink exists."""
    with _sink_lock:
        sink = _sink
    if sink is not None:
        sink.flush(timeout)
