"""Keep finished child agents inspectable instead of tearing them down (#1225 phase 1).

While ``terminal.keep_finished.enabled`` is on, a finished CHILD (a terminal whose
row records the agent that created it, ``caller_id``) is left running and idle
instead of being exited and deleted, so someone can open its pane afterwards and see
what it did and which tools it called. Two paths ask for that, both agent-side:

* a ``handoff`` that succeeded (the run-step route installs :func:`keep_finished`
  as the success-teardown hook), and
* an agent's ``delete_terminal`` call (the MCP tool sends ``keep_if_enabled``).

Everything else is unchanged: operator deletes, session teardown, workflows, flows,
remote workers, and every failure path.

A kept child is still torn down later, the normal way (:func:`teardown_kept`), by the
reaper (:func:`reap`) once it has been idle past ``idle_window_minutes``, or to make
room under ``max_per_session``. A child CAO sees working is never reaped, nor is one
whose status CAO can read while an inbox message waits for it or is being typed.

The state is one content-free row per kept terminal in ``kept_terminals``; see
``clients.database.KeptTerminalModel``.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from cli_agent_orchestrator.backends import registry as backend_registry
from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.inbox_service import inbox_service
from cli_agent_orchestrator.services.settings_service import (
    KEEP_FINISHED_DEFAULTS,
    KEEP_FINISHED_SETTING,
    KeepFinishedSettings,
    KeepFinishedSettingsError,
    get_keep_finished_settings,
)
from cli_agent_orchestrator.services.status_monitor import status_monitor

logger = logging.getLogger(__name__)

# How often the reaper looks at kept children. The window is in minutes, so a
# minute's granularity is the same order as the setting itself.
REAPER_INTERVAL_SECONDS = 60

# Bound unreadable status without process-local retry state (also survives restart).
UNREADABLE_GRACE_SECONDS = 60

# Bound repeated snapshot invalidation by concurrent keeps or reaper extensions.
MAX_CAP_PROBE_ROUNDS = 3

# A child in either state is working, or waiting on a person, and is never reaped
# or evicted. Read raw from status_monitor, like flow_service._is_terminal_busy.
BUSY_STATUSES = frozenset({TerminalStatus.PROCESSING, TerminalStatus.WAITING_USER_ANSWER})

KEEP_OFF = KeepFinishedSettings(**KEEP_FINISHED_DEFAULTS)

# Serializes keep decisions, so two children finishing at once in one session can
# never both take the last slot. One cao-server owns a CAO home (server_lock), so a
# process lock is enough. Teardowns run outside it.
_keep_lock = threading.Lock()


@dataclass(frozen=True)
class KeepOutcome:
    """What a keep request did. ``note`` is the sentence to tell the caller, if any."""

    kept: bool
    kept_until: Optional[datetime] = None
    note: Optional[str] = None
    evicted: Tuple[str, ...] = field(default_factory=tuple)


# The answer whenever keeping does not apply (setting off, not a child, no row):
# the caller does exactly what it did before #1225, and says nothing new.
NOT_APPLICABLE = KeepOutcome(kept=False)


# The last invalid-block message logged, so a typo warns once, not once a minute.
# Best-effort diagnostic deduplication across request/reaper threads: a race may
# duplicate or suppress a warning, but never affects settings validation or keeping.
_last_invalid_setting: Optional[str] = None


def current_settings() -> KeepFinishedSettings:
    """The keep setting, or OFF when it is invalid (a typo can only give today's behaviour).

    An invalid block is logged once per distinct error, then at debug level, so the
    reaper's once-a-minute read does not repeat the same warning all day.
    """
    global _last_invalid_setting
    try:
        settings = get_keep_finished_settings()
    except KeepFinishedSettingsError as exc:
        if str(exc) != _last_invalid_setting:
            _last_invalid_setting = str(exc)
            logger.warning("%s; keeping finished agents is OFF until it is fixed", exc)
        else:
            logger.debug("%s; keeping finished agents is still OFF", exc)
        return KEEP_OFF
    _last_invalid_setting = None
    return settings


def log_startup_posture() -> None:
    """Log the keep setting once at server start when it is on or invalid; silent when off."""
    try:
        settings = get_keep_finished_settings()
    except KeepFinishedSettingsError as exc:
        logger.error(
            "%s is invalid: %s. Keeping finished agents stays OFF until you fix it.",
            KEEP_FINISHED_SETTING,
            exc,
        )
        return
    if settings.enabled:
        logger.info(
            "keeping finished agents: ON (idle window %d min, max %d per session, on_cap=%s)",
            settings.idle_window_minutes,
            settings.max_per_session,
            settings.on_cap,
        )


def _status(terminal_id: str) -> Optional[TerminalStatus]:
    try:
        return status_monitor.get_status(terminal_id)
    except Exception as exc:  # noqa: BLE001 — an unreadable status is "can't tell"
        logger.warning("keep: could not read the status of terminal %s: %s", terminal_id, exc)
        return None


def _is_idle(terminal_id: str) -> bool:
    """True only when CAO can read the status and it is not busy."""
    status = _status(terminal_id)
    return status is not None and status not in BUSY_STATUSES


def _message_waits(terminal_id: str) -> bool:
    """True when an inbox message waits to be typed into this kept child."""
    return bool(database.get_pending_inbox_counts([terminal_id]).get(terminal_id))


def _is_unused(terminal_id: str) -> bool:
    """True when CAO may evict this kept child: it is idle and no message waits for it.

    The caller holds the terminal's inbox delivery lock: a delivery marks its message
    DELIVERED before typing it, while the status still shows the previous turn.
    """
    return not _message_waits(terminal_id) and _is_idle(terminal_id)


def _may_be_evicted(terminal_id: str) -> bool:
    """Whether to choose this kept child for eviction. :func:`_evict` checks it again."""
    with inbox_service.hold_delivery_if_idle(terminal_id) as held:
        return held and _is_unused(terminal_id)


def _runtime_is_live(metadata: Dict[str, Any]) -> bool:
    """True only on positive proof that this terminal's own pane is still there.

    A keep is only worth anything for a live agent someone can look at, and a row
    whose runtime is gone is exactly the one a delete must not skip: a failed create
    whose rollback retained the row for a deferred provider cleanup (the 424 replay
    of #1221 names it so it can be deleted), or a deferred-init failure tombstone.
    Identity is proved by terminal id (``cleanup_terminal_exact`` with
    ``close=False``, as the retention sweep does), never by the reusable
    session/window name. Anything short of STILL_PRESENT -- ABSENT, UNKNOWN, an
    error -- reads as "not live", so such a row is deleted as before.
    """
    if (
        metadata.get("deferred_init_failure")
        or metadata.get("deferred_init_external_owner")
        or metadata.get("deferred_init_runtime_reclaimed")
    ):
        return False
    try:
        result = backend_registry.get_backend().cleanup_terminal_exact(
            str(metadata["id"]),
            metadata.get("tmux_session"),
            metadata.get("tmux_window"),
            close=False,
        )
    except Exception as exc:  # noqa: BLE001 — unproven liveness is "not live" here
        logger.warning("keep: could not prove terminal %s is live: %s", metadata.get("id"), exc)
        return False
    return getattr(result, "outcome", None) == TerminalCleanupOutcome.STILL_PRESENT


def keep_finished(
    terminal_id: str, *, reason: str, registry: Optional[PluginRegistry] = None
) -> KeepOutcome:
    """Keep ``terminal_id`` instead of tearing it down, if the setting says so.

    ``reason`` is ``"handoff"`` (a handoff succeeded) or ``"delete_terminal"`` (an
    agent asked to delete it). Returns :data:`NOT_APPLICABLE` when the setting is
    off or invalid, the row is gone, the terminal is not a child, or its runtime is
    not provably live (see :func:`_runtime_is_live`); the caller then tears it down
    exactly as before. Otherwise the outcome says whether it was kept, until when,
    and what happened to any child evicted to stay within the cap.

    A note never claims a teardown: whether one happened is the caller's to report
    (#1203's ``torn_down``, or the delete's own answer), and an eviction is reported
    as what it really did.

    Never tears down ``terminal_id`` itself: when it is not kept the CALLER does
    its usual teardown, so the not-kept path is the pre-#1225 path. Evicted children
    are torn down here, after the decision, outside the lock.

    An agent's delete of a child that is working is a cancellation, whether or not
    the child is already kept: its mark, if any, is dropped and the delete runs. A
    mark whose window has already ended is dropped the same way, so no caller is
    ever told "kept until" a time in the past. The existing-mark check, the cap count
    and the mark itself all happen under one lock, and the child never counts toward
    its own cap, so two racing deletes of one child can neither evict it nor evict
    someone else for it.
    """
    settings = current_settings()
    if not settings.enabled:
        return NOT_APPLICABLE
    metadata = terminal_service.get_terminal_metadata(terminal_id)
    if not metadata or not metadata.get("caller_id") or not _runtime_is_live(metadata):
        return NOT_APPLICABLE
    if reason == "delete_terminal" and not _is_idle(terminal_id):
        # An agent deleting a child that is still working is cancelling it. Keeping
        # it would leave it running and spending tokens, so it is deleted as before --
        # also when it was kept earlier and has started working again.
        with _keep_lock:
            database.unmark_terminal_kept(terminal_id)
        return KeepOutcome(kept=False, note="Not kept: it was still working.")

    session_name = str(metadata["tmux_session"])
    cap = settings.max_per_session
    candidates: Optional[List[Dict[str, Any]]] = None
    idle: List[str] = []
    probe_rounds = 0
    while True:
        with _keep_lock:
            existing = database.get_kept_terminal(terminal_id)
            if existing is not None:
                if existing["kept_until"] > database._utcnow():
                    return KeepOutcome(kept=True, kept_until=existing["kept_until"], note=KEPT_NOTE)
                database.unmark_terminal_kept(terminal_id)
                return KeepOutcome(kept=False, note="Not kept: its keep window had ended.")
            kept = [
                row
                for row in database.list_kept_terminals(session_name)
                if row["terminal_id"] != terminal_id
            ]
            evict: List[str] = []
            needs_probe = False
            if len(kept) >= cap:
                if settings.on_cap == "dont_keep":
                    return KeepOutcome(kept=False, note=_cap_note(len(kept), cap, "dont_keep"))
                if candidates != kept:
                    if probe_rounds >= MAX_CAP_PROBE_ROUNDS:
                        return KeepOutcome(
                            kept=False,
                            note=_cap_note(len(kept), cap, settings.on_cap)
                            + " The kept agents changed during status probes; no agent was evicted.",
                        )
                    probe_rounds += 1
                    # Snapshot membership AND windows. A removed/re-marked or extended
                    # victim invalidates the probes, as does a concurrent new keep.
                    candidates = kept
                    needs_probe = True
                else:
                    needed = len(kept) - cap + 1
                    if len(idle) < needed:
                        return KeepOutcome(
                            kept=False,
                            note=(
                                f"Not kept: this session already keeps {len(kept)} finished agents "
                                f"({KEEP_FINISHED_SETTING}.max_per_session={cap}) and too few of "
                                "them could be closed just now."
                            ),
                        )
                    evict = idle[:needed]
            if not needs_probe:
                kept_until = database._utcnow() + timedelta(minutes=settings.idle_window_minutes)
                mark = database.mark_terminal_kept(
                    terminal_id, session_name, kept_until=kept_until, reason=reason, evict=evict
                )
                if mark is None:
                    return NOT_APPLICABLE
                if not mark.written:
                    return KeepOutcome(kept=True, kept_until=mark.kept_until, note=KEPT_NOTE)
                break
        # Status reads can fork tmux; never hold the process-global decision lock.
        idle = [row["terminal_id"] for row in kept if _may_be_evicted(row["terminal_id"])]

    # Only the marks the database really removed are torn down.
    note = KEPT_NOTE
    for victim in mark.evicted:
        note += " " + _eviction_sentence(victim, _evict(victim, registry), cap)
    return KeepOutcome(kept=True, kept_until=kept_until, note=note, evicted=mark.evicted)


# The rest of a kept child's report; callers put "kept until <time>" in front of it.
KEPT_NOTE = (
    f"Keeping finished agents is on for this machine ({KEEP_FINISHED_SETTING}): CAO tears "
    "it down once it has been idle that long (a waiting message can make it longer), and an "
    "operator delete still removes it at once."
)


def _cap_note(count: int, cap: int, on_cap: str) -> str:
    return (
        f"Not kept: this session already keeps {count} finished agents "
        f"({KEEP_FINISHED_SETTING}.max_per_session={cap}, on_cap={on_cap})."
    )


def _eviction_sentence(terminal_id: str, outcome: str, cap: int) -> str:
    """Say what really happened to an evicted child: never a teardown that didn't happen."""
    lead = (
        f"To stay within {KEEP_FINISHED_SETTING}.max_per_session={cap}, the kept agent "
        f"{terminal_id} is no longer kept"
    )
    if outcome == "torn_down":
        return f"{lead} and was torn down."
    if outcome == "gone":
        return f"{lead} and was already gone."
    if outcome == "left_alone":
        return f"{lead}; it may be in use or closing already, so it was not torn down here."
    return (
        f"{lead}, but its teardown did not complete, so it was not torn down; "
        "an operator delete is required."
    )


def _evict(terminal_id: str, registry: Optional[PluginRegistry]) -> str:
    """Tear down an evicted child: ``torn_down``, ``gone``, ``left_alone`` or ``not_torn_down``.

    Never raises. Its keep mark is already gone, so the cap holds whatever happens here.
    """
    try:
        with inbox_service.hold_delivery_if_idle(terminal_id) as held:
            if not held or not _is_unused(terminal_id):
                # Since the choice it got a message or started working, or its lock is held:
                # by a delivery, by a check, or by the pass that closes it.
                logger.warning(
                    "keep: terminal %s may be in use or closing already; not torn down for the "
                    "cap, no longer kept",
                    terminal_id,
                )
                return "left_alone"
            if teardown_kept(terminal_id, end_reason="kept_evicted", registry=registry):
                return "torn_down"
    except Exception as exc:  # noqa: BLE001 — an eviction must not fail the new keep
        logger.warning("keep: failed to tear down evicted terminal %s: %s", terminal_id, exc)
    if database.get_terminal_metadata(terminal_id) is None:
        return "gone"
    logger.warning("keep: terminal %s is no longer kept; operator delete is required", terminal_id)
    return "not_torn_down"


def teardown_kept(
    terminal_id: str, *, end_reason: str, registry: Optional[PluginRegistry] = None
) -> bool:
    """Tear a kept child down the normal way, snapshot FIRST. True when its row is gone.

    1. scrollback + snapshot.json (0600), while the CLI still shows everything;
    2. the provider's exit command (best-effort);
    3. the runtime: window, worktree, provider cleanup (a Kiro helper's private home
       goes here, and only here), the ephemeral name;
    4. the row, with the launch record's ``end_reason``.

    ``terminal_service.delete_terminal`` is NOT used: it would take a second
    snapshot after the exit command and overwrite the first. A deferred runtime
    cleanup (Grok) leaves the terminal row and any existing keep mark, so the reaper
    retries marked children. Eviction has already removed the mark; an operator
    delete is required if the terminal row remains.
    """
    metadata = terminal_service.capture_terminal_snapshot(terminal_id)
    if metadata is None:
        database.unmark_terminal_kept(terminal_id)
        return False
    try:
        terminal_service.exit_terminal_cli(terminal_id)
    except Exception as exc:  # noqa: BLE001 — graceful exit is best-effort, as in handoff
        logger.warning("keep: failed to send the exit command to %s: %s", terminal_id, exc)
    if not terminal_service.dismantle_terminal_runtime(terminal_id, metadata):
        logger.warning("keep: teardown of %s deferred", terminal_id)
        return False
    return terminal_service.delete_terminal_row(
        terminal_id, metadata, registry=registry, end_reason=end_reason
    )


def reap(registry: Optional[PluginRegistry] = None) -> Dict[str, int]:
    """One reaper pass over every kept child. Never raises; returns counts by outcome.

    Runs whatever the setting says now, so turning it off never strands a kept child:
    those still expire on schedule. A child's status is read under its inbox delivery
    lock: read before, it could say idle for a child that a delivery just put to work.

    * The lock is not free: nothing changes (``in_use``).
    * The status cannot be read: nothing changes (``unknown``) until
      ``UNREADABLE_GRACE_SECONDS`` after the end of the window. From then on the child is
      torn down, also while a message waits for it.
    * Busy: the window starts again from now.
    * Any other status, past the window: torn down (``kept_expired``), but not while a
      message waits (``in_use``).

    Then, while the setting is on, a session holding more than ``max_per_session`` (the
    operator lowered it) loses the oldest ones that can be closed just then.
    """
    counts: Counter[str] = Counter()
    try:
        # Nothing kept (always the case while the setting is off): one read, no write.
        if not database.list_kept_terminals():
            return {}
        counts["orphans"] += database.delete_orphan_kept_rows()
        settings = current_settings()
        window = timedelta(minutes=settings.idle_window_minutes)
        now = database._utcnow()
        for row in database.list_kept_terminals():
            terminal_id = row["terminal_id"]
            try:
                with inbox_service.hold_delivery_if_idle(terminal_id) as held:
                    if not held:
                        counts["in_use"] += 1
                        continue
                    status = _status(terminal_id)
                    if status is None and now < row["kept_until"] + timedelta(
                        seconds=UNREADABLE_GRACE_SECONDS
                    ):
                        counts["unknown"] += 1
                    elif status in BUSY_STATUSES:
                        database.extend_kept_until(terminal_id, now + window)
                        counts["busy"] += 1
                    elif row["kept_until"] > now:
                        continue
                    elif status is not None and _message_waits(terminal_id):
                        counts["in_use"] += 1
                    elif teardown_kept(terminal_id, end_reason="kept_expired", registry=registry):
                        counts["expired"] += 1
                    elif database.get_terminal_metadata(terminal_id) is None:
                        counts["gone"] += 1
                    else:
                        counts["deferred"] += 1
            except Exception as exc:  # noqa: BLE001 — one child must not stop the pass
                logger.warning("keep reaper: terminal %s: %s", terminal_id, exc)
                counts["errors"] += 1
        if settings.enabled:
            _trim_to_cap(settings.max_per_session, registry, counts)
    except Exception as exc:  # noqa: BLE001 — a maintenance pass never raises
        logger.warning("keep reaper pass failed: %s", exc)
        counts["errors"] += 1
    result = {key: value for key, value in counts.items() if value}
    if result:
        logger.info("keep reaper: %s", result)
    return result


def _trim_to_cap(cap: int, registry: Optional[PluginRegistry], counts: Counter[str]) -> None:
    by_session: Dict[str, List[Dict[str, Any]]] = {}
    for row in database.list_kept_terminals():
        by_session.setdefault(row["session_name"], []).append(row)
    for rows in by_session.values():
        excess = len(rows) - cap
        if excess <= 0:
            continue
        for row in rows:
            if excess <= 0:
                break
            terminal_id = row["terminal_id"]
            if not _may_be_evicted(terminal_id):
                continue
            with _keep_lock:
                removed = database.unmark_terminal_kept(terminal_id)
            if not removed:
                continue  # someone else removed it first; nothing to tear down here
            excess -= 1
            _evict(terminal_id, registry)
            counts["evicted"] += 1
