"""Slice 3 (3a-1, 3a-2, 3c): the wake rule, the pass, the claim, the ledger, late items and status.

The claim is the one path that delivers here: the conductor's Stop hook asks for ready work when a
turn ends (§4). There is no inbox message yet (3b). The pass and the claim write only the wake
tables and their events, never an item, projection, attempt or request row, and never bump
``input_revision``.
"""

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from cli_agent_orchestrator.utils.backlog_mode import wakes_active

from . import conductor, history, requests, store, tasks
from .migration import connect
from .models import (
    SOURCE_TTL_MS,
    BindConductor,
    ClearConductor,
    LateReason,
    SkipReason,
)

logger = logging.getLogger(__name__)

# A row whose status or path this binary doesn't know (a newer binary wrote it) counts for nobody.
STATUSES = (
    "dry_run",
    "claimed",
    "enqueuing",
    "queued",
    "pasted",
    "failed",
    "withdrawn",
    "orphaned",
    "lost",
)
PATHS = ("message", "stop_hook", "dry_run")
# The claim's waits, for the workplace lock and for the database, fit the hook's 3 s together.
CLAIM_WAIT_SECONDS = 0.5


@dataclass(frozen=True)
class WakeSettings:
    """The startup snapshot of the wake settings. Edits take effect at a restart."""

    mode: str
    reason: str | None = None
    max_per_episode: int = 3
    spacing_ms: int = 1_800_000
    min_interval_ms: int = 300_000
    max_items: int = 3
    late_ready_ms: int = 21_600_000
    needs_you_feed: bool = False

    @property
    def active(self) -> bool:
        return wakes_active(self.mode)

    @property
    def simulated(self) -> bool:
        return self.mode == "dry_run"

    @classmethod
    def from_numbers(cls, numbers: dict) -> "WakeSettings":
        mode = numbers["wake_mode"]
        if not wakes_active(mode):
            return cls(mode, numbers["wake_reason"])
        return cls(
            mode,
            numbers["wake_reason"],
            numbers["wake_max_per_episode"],
            numbers["wake_spacing_seconds"] * 1000,
            numbers["wake_min_interval_seconds"] * 1000,
            numbers["wake_max_items"],
            numbers["wake_late_ready_hours"] * 3_600_000,
            numbers["wake_needs_you_feed"],
        )


# ------------------------------------------------------------------ the rule (§2.1)


@dataclass
class Candidate:
    """A ready or near-ready item, with its first failing gate once evaluated."""

    item_id: str
    key: str
    weight: str
    priority: int
    state: str
    rule: str
    ready_since: int | None
    episode_id: str | None
    computed_at: int
    check: Any
    source_key: str | None
    title: str
    count: int = 0
    last: int | None = None
    late: str | None = None
    decision: str = "not_ready"
    ready_before_counts: bool = False


def conductor_gate(connection: sqlite3.Connection, slug: str) -> tuple[str, int | None]:
    """`live` with the bound launch, else `unbound`, `ended` or `missing`; the one address seam.

    `live` is 2c's `live_binding`: the stored `observed` is `live` and `launch_live` still holds.
    A bind or clear that is still pending counts as no bound conductor, as 2c's request planner
    treats it, so the preview, status and a later claim agree with the next pass.
    """
    if _binding_pending(connection, slug):
        return "unbound", None
    row = conductor.binding_row(connection, slug)
    if row is None:
        return "unbound", None
    launch = conductor.live_binding(connection, slug)
    if launch is not None:
        return "live", launch
    if row["observed"] != "live":
        return str(row["observed"]), None
    seen = conductor.observe(connection, row["launch_id"], row["terminal_id"])
    return ("missing" if seen == "live" else seen), None


def _binding_pending(connection: sqlite3.Connection, slug: str) -> bool:
    return any(
        isinstance(entry.intent, (BindConductor, ClearConductor))
        for entry in requests.pending(connection, slug, apply_attempts=True)
    )


def _workplace_row(connection: sqlite3.Connection, slug: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT * FROM backlog_wake_workplace WHERE workplace=?", (slug,)
    ).fetchone()
    if row is not None:
        return dict(row)
    return {
        "workplace": slug,
        "unbound_since": None,
        "last_real_wake_at": None,
        "last_real_wake_launch_id": None,
        "dry_run_last_wake_at": None,
        "last_skip_reason": None,
        "last_change_at": None,
        "message_path": "ok",
    }


def candidates(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings
) -> list[Candidate]:
    """Items in an open episode (suspended ones too) or with an active hold, in wake order.

    The order is priority descending, then `ready_since` ascending, then the key's bytes.
    """
    found = []
    episodes = {
        (row["item_id"], row["episode_id"]): row
        for row in connection.execute(
            """SELECT item_id, episode_id, wake_count, last_wake_at, dry_run_count,
                      dry_run_last_at, late_reason, dry_run_late_reason
               FROM backlog_wake_episodes
               WHERE workplace=? AND closed_at IS NULL""",
            (slug,),
        )
    }
    for row in connection.execute(
        """SELECT p.item_id, p.state, p.rule, p.priority, p.ready_since, p.episode_id,
                  p.computed_at, i.item_key, i.weight, i.check_spec, i.source_key, i.title
           FROM backlog_projection p JOIN backlog_items i
             ON i.workplace=p.workplace AND i.item_id=p.item_id
           WHERE p.workplace=? AND (p.episode_id IS NOT NULL OR p.hold_ids!='[]')""",
        (slug,),
    ):
        candidate = Candidate(
            item_id=row["item_id"],
            key=row["item_key"],
            weight=row["weight"],
            priority=row["priority"],
            state=row["state"],
            rule=row["rule"],
            ready_since=row["ready_since"],
            episode_id=row["episode_id"],
            computed_at=row["computed_at"],
            check=json.loads(row["check_spec"]) if row["check_spec"] is not None else None,
            source_key=row["source_key"],
            title=row["title"],
        )
        counts = episodes.get((candidate.item_id, candidate.episode_id))
        if counts is not None:
            # Each mode reads its own columns: dry-run never touches a real count or time.
            if settings.simulated:
                candidate.count, candidate.last = counts["dry_run_count"], counts["dry_run_last_at"]
                candidate.late = counts["dry_run_late_reason"]
            else:
                candidate.count, candidate.last = counts["wake_count"], counts["last_wake_at"]
                candidate.late = counts["late_reason"]
        found.append(candidate)
    found.sort(
        key=lambda c: (
            -c.priority,
            c.ready_since if c.ready_since is not None else 2**63,
            c.key.encode(),
        )
    )
    return found


def evaluate(
    connection: sqlite3.Connection,
    slug: str,
    settings: WakeSettings,
    max_heavy: int,
    now: int,
    unseen: frozenset[tuple[str, int]] = frozenset(),
) -> tuple[list[Candidate], list[Candidate]]:
    """Gates 1-8 in order for every candidate, and the selection a pass would take now.

    Gates 1-6 are "ready before counts". Attempts and sources are read here, in the caller's
    transaction, so an attempt reserved or a source gone stale since the refresh is seen.
    ``unseen`` holds (item, last wake time) pairs that spacing doesn't count, for the claim.
    """
    found = candidates(connection, slug, settings)
    live = {
        row[0]
        for row in connection.execute(
            "SELECT item_id FROM backlog_attempts WHERE workplace=? AND closed_at IS NULL",
            (slug,),
        )
    }
    (heavy_live,) = connection.execute(
        """SELECT COUNT(*) FROM backlog_attempts
           WHERE workplace=? AND closed_at IS NULL AND weight='heavy'""",
        (slug,),
    ).fetchone()
    sources = store.load_sources(connection, slug)
    selection: list[Candidate] = []
    heavy_taken = 0
    for candidate in found:
        source = sources.get(candidate.source_key) if candidate.source_key else None
        reason = None
        if (candidate.state, candidate.rule) != ("ready", "eligible") or not candidate.episode_id:
            reason = "not_ready"
        elif candidate.item_id in live:
            reason = "attempt_live"
        elif tasks.derived_check(candidate.check) is None:
            reason = "no_worker_check"
        elif candidate.source_key is not None and (source is None or not source.available(now)):
            reason = "source_unavailable"
        elif now - candidate.computed_at >= SOURCE_TTL_MS:
            reason = "projection_stale"
        elif candidate.weight == "heavy" and max_heavy - heavy_live - heavy_taken <= 0:
            reason = "heavy_capacity"
        candidate.ready_before_counts = reason is None
        if reason is None and candidate.count >= settings.max_per_episode:
            reason = "episode_cap"
        elif (
            reason is None
            and (candidate.item_id, candidate.last) not in unseen
            and _within(candidate.last, now, settings.spacing_ms)
        ):
            reason = "spacing"
        candidate.decision = reason or "would_wake"
        if reason is None and len(selection) < settings.max_items:
            selection.append(candidate)
            if candidate.weight == "heavy":
                heavy_taken += 1
    return found, selection


def workplace_gate(
    settings: WakeSettings, gate: str, launch: int | None, row: dict[str, Any], now: int
) -> str | None:
    """The first closed workplace gate, or None. 3b adds the message path's own three."""
    if not settings.active:
        return "mode_off"
    if settings.mode == "on" and gate != "live":
        # In dry_run the unbound gate is only recorded, so measure e runs with no conductor.
        return "conductor_unbound"
    if settings.simulated:
        if _within(row["dry_run_last_wake_at"], now, settings.min_interval_ms):
            return "conductor_spacing"
    elif row["last_real_wake_launch_id"] == launch and _within(
        row["last_real_wake_at"], now, settings.min_interval_ms
    ):
        return "conductor_spacing"
    return None


def _within(last: int | None, now: int, limit_ms: int) -> bool:
    """Whether a wake at ``last`` is less than ``limit_ms`` ago.

    A time later than now (the clock stepped back) counts as elapsed. Otherwise every wake would
    stop for as long as the clock had been ahead, restarts included. The episode cap still limits
    the repeats.
    """
    return last is not None and last <= now and now - last < limit_ms


# ------------------------------------------------------------------ the pass (§2.2)

_SKIPS: dict[str, SkipReason] = {
    "conductor_unbound": "conductor_unbound",
    "conductor_spacing": "conductor_spacing",
    "no_wake_ready": "no_wake_ready",
}


def after_refresh(
    database: Path,
    slug: str,
    settings: WakeSettings,
    *,
    refresh_id: str,
    committed: int | None,
    max_heavy: int,
    server_instance_id: str,
    mirror: bool,
    now: int,
) -> None:
    """The wake pass after a successful refresh, under its lock. It never raises into refresh."""
    try:
        _pass(
            database,
            slug,
            settings,
            refresh_id=refresh_id,
            committed=committed,
            max_heavy=max_heavy,
            server_instance_id=server_instance_id,
            mirror=mirror,
            now=now,
        )
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            # Best effort: the refresh holds the workplace lock, so it doesn't wait for the database
            # again just to record the skip. The next pass decides afresh.
            logger.warning("Backlog wake pass skipped (db_busy)")
            return
        logger.warning("Backlog wake pass skipped (%s)", type(exc).__name__)
        _skip_safely(database, slug, "pass_error", now, mirror)
    except Exception as exc:
        logger.warning("Backlog wake pass failed (%s)", type(exc).__name__)
        _skip_safely(database, slug, "pass_error", now, mirror)


def _skip_safely(database: Path, slug: str, reason: SkipReason, now: int, mirror: bool) -> None:
    try:
        with connect(database, "write") as connection:
            if _skip(connection, slug, _workplace_row(connection, slug), reason, now, mirror):
                _touch(connection, slug, now)
    except Exception as exc:
        logger.warning("Backlog wake skip not recorded (%s)", type(exc).__name__)


def _skip(
    connection: sqlite3.Connection,
    slug: str,
    row: dict[str, Any],
    reason: SkipReason,
    now: int,
    mirror: bool,
) -> bool:
    """Record a skip only when its reason changed; a wake resets it, so a repeat shows again."""
    if row["last_skip_reason"] == reason:
        return False
    _ensure_workplace(connection, slug)
    connection.execute(
        "UPDATE backlog_wake_workplace SET last_skip_reason=? WHERE workplace=?",
        (reason, slug),
    )
    history.record(connection, slug, now, "wake_skipped", mirror=mirror, skip_reason=reason)
    return True


def _ensure_workplace(connection: sqlite3.Connection, slug: str) -> None:
    connection.execute(
        "INSERT OR IGNORE INTO backlog_wake_workplace (workplace) VALUES (?)", (slug,)
    )


def _touch(connection: sqlite3.Connection, slug: str, now: int) -> None:
    connection.execute(
        """UPDATE backlog_wake_workplace SET last_change_at=?, version=version+1
           WHERE workplace=?""",
        (now, slug),
    )


def _episodes(connection: sqlite3.Connection, slug: str, now: int) -> bool:
    """Close the episodes the projection no longer shows; open a row for each new ready one."""
    changed = False
    current = {
        row[0]: row[1]
        for row in connection.execute(
            """SELECT item_id, episode_id FROM backlog_projection
               WHERE workplace=? AND episode_id IS NOT NULL""",
            (slug,),
        )
    }
    for item_id, episode_id in connection.execute(
        """SELECT item_id, episode_id FROM backlog_wake_episodes
           WHERE workplace=? AND closed_at IS NULL""",
        (slug,),
    ).fetchall():
        if current.get(item_id) != episode_id:
            connection.execute(
                """UPDATE backlog_wake_episodes SET closed_at=?, version=version+1
                   WHERE workplace=? AND item_id=? AND episode_id=? AND closed_at IS NULL""",
                (now, slug, item_id, episode_id),
            )
            changed = True
    inserted = connection.execute(
        """INSERT OR IGNORE INTO backlog_wake_episodes (workplace,item_id,episode_id,ready_since)
           SELECT workplace, item_id, episode_id, ready_since FROM backlog_projection
           WHERE workplace=? AND state='ready' AND rule='eligible' AND episode_id IS NOT NULL
             AND ready_since IS NOT NULL""",
        (slug,),
    )
    return changed or inserted.rowcount > 0


def _pass(
    database: Path,
    slug: str,
    settings: WakeSettings,
    *,
    refresh_id: str,
    committed: int | None,
    max_heavy: int,
    server_instance_id: str,
    mirror: bool,
    now: int,
) -> None:
    """W1: one write transaction. Nothing is written when nothing changed (§2.2)."""
    with connect(database, "write") as connection:
        row = _workplace_row(connection, slug)
        if store.workplace(connection, slug).input_revision != committed:
            # Something wrote after the refresh this pass follows; its hint brings the next pass.
            if _skip(connection, slug, row, "projection_moved", now, mirror):
                _touch(connection, slug, now)
            return
        gate, launch = conductor_gate(connection, slug)
        changed = _episodes(connection, slug, now)
        if (gate == "live") == (row["unbound_since"] is not None):
            _ensure_workplace(connection, slug)
            connection.execute(
                "UPDATE backlog_wake_workplace SET unbound_since=? WHERE workplace=?",
                (None if gate == "live" else now, slug),
            )
            changed = True
        found, selection = evaluate(connection, slug, settings, max_heavy, now)
        closed = workplace_gate(settings, gate, launch, row, now)
        if settings.simulated and closed is None and selection:
            _dry_run(
                connection,
                slug,
                selection,
                gate=gate,
                launch=launch,
                refresh_id=refresh_id,
                server_instance_id=server_instance_id,
                mirror=mirror,
                now=now,
            )
            changed = True
        elif settings.simulated or closed is not None:
            # In `on` an open pass writes no wake row and no skip: it keeps episodes and late
            # current for the claim, which is what delivers.
            reason = _SKIPS.get(closed or "no_wake_ready", "pass_error")
            changed = _skip(connection, slug, row, reason, now, mirror) or changed
        changed = _mark_late(connection, slug, found, settings, now, mirror) or changed
        if changed:
            _ensure_workplace(connection, slug)
            _touch(connection, slug, now)


def _late_reason(candidate: Candidate, settings: WakeSettings, now: int) -> LateReason | None:
    """Why a ready item is late now, from the gates as this pass read them (§5.1).

    A last wake later than now is elapsed, as for spacing. A ready time later than now is age zero:
    the mark lasts for the episode, so a clock that steps back must not mark a fresh item.
    """
    if candidate.decision in ("not_ready", "attempt_live") or candidate.ready_since is None:
        return None
    if candidate.decision == "episode_cap" and not _within(
        candidate.last, now, settings.spacing_ms
    ):
        return "woken_not_started"
    if now - candidate.ready_since >= settings.late_ready_ms:
        return "ready_too_long"
    return None


def _mark_late(
    connection: sqlite3.Connection,
    slug: str,
    found: list[Candidate],
    settings: WakeSettings,
    now: int,
    mirror: bool,
) -> bool:
    """Store late in the mode's own columns, with one event per episode, reason and mode.

    A mark lasts until its episode ends and keeps its first time. Only `ready_too_long` changes, to
    `woken_not_started`. The item's projection never moves.
    """
    prefix = "dry_run_" if settings.simulated else ""
    changed = False
    for candidate in found:
        reason = _late_reason(candidate, settings, now)
        if reason is None or candidate.late in (reason, "woken_not_started"):
            continue
        connection.execute(
            f"""UPDATE backlog_wake_episodes SET {prefix}late_reason=?,
                {prefix}late_at=COALESCE({prefix}late_at, ?), version=version+1
                WHERE workplace=? AND item_id=? AND episode_id=?""",
            (reason, now, slug, candidate.item_id, candidate.episode_id),
        )
        history.record(
            connection,
            slug,
            now,
            "late",
            mirror=mirror,
            item_id=candidate.item_id,
            late_reason=reason,
            episode_id=candidate.episode_id,
            ready_since=candidate.ready_since,
            simulated=settings.simulated,
        )
        changed = True
    return changed


def _dry_run(
    connection: sqlite3.Connection,
    slug: str,
    selection: list[Candidate],
    *,
    gate: str,
    launch: int | None,
    refresh_id: str,
    server_instance_id: str,
    mirror: bool,
    now: int,
) -> None:
    """One final `dry_run` ledger row; only the dry-run columns move (P1-3)."""
    _record_wake(
        connection,
        slug,
        selection,
        path="dry_run",
        status="dry_run",
        gate=gate,
        launch=launch,
        refresh_id=refresh_id,
        key=None,
        server_instance_id=server_instance_id,
        mirror=mirror,
        now=now,
    )
    _ensure_workplace(connection, slug)
    connection.execute(
        """UPDATE backlog_wake_workplace SET dry_run_last_wake_at=?, last_skip_reason=NULL
           WHERE workplace=?""",
        (now, slug),
    )


def _record_wake(
    connection: sqlite3.Connection,
    slug: str,
    selection: list[Candidate],
    *,
    path: Literal["dry_run", "stop_hook"],
    status: str,
    gate: str,
    launch: int | None,
    refresh_id: str | None,
    key: str | None,
    server_instance_id: str,
    mirror: bool,
    now: int,
) -> str:
    """One final ledger row with its items, counts and events. Each path counts in its own columns."""
    wake_id = uuid4().hex
    simulated = path == "dry_run"
    connection.execute(
        """INSERT INTO backlog_wakes
           (workplace,wake_id,path,status,conductor_launch_id,conductor_gate,refresh_id,
            idempotency_key,created_at,server_instance_id)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (slug, wake_id, path, status, launch, gate, refresh_id, key, now, server_instance_id),
    )
    counted = (
        "dry_run_count=dry_run_count+1, dry_run_last_at=?"
        if simulated
        else "wake_count=wake_count+1, last_path='stop_hook', last_wake_at=?"
    )
    items: list[dict[str, Any]] = []
    for position, candidate in enumerate(selection, start=1):
        connection.execute(
            """INSERT INTO backlog_wake_items
               (workplace,wake_id,item_id,episode_id,position,weight,prior_last_wake_at)
               VALUES (?,?,?,?,?,?,?)""",
            (
                slug,
                wake_id,
                candidate.item_id,
                candidate.episode_id,
                position,
                candidate.weight,
                candidate.last,
            ),
        )
        connection.execute(
            f"""UPDATE backlog_wake_episodes SET {counted}, version=version+1
                WHERE workplace=? AND item_id=? AND episode_id=?""",
            (now, slug, candidate.item_id, candidate.episode_id),
        )
        items.append(
            dict(
                item_id=candidate.item_id,
                wake_id=wake_id,
                episode_id=candidate.episode_id,
                wake_count=candidate.count + 1,
                path=path,
                simulated=simulated,
            )
        )
    history.record(
        connection,
        slug,
        now,
        "wake_sent",
        mirror=mirror,
        wake_id=wake_id,
        path=path,
        item_count=len(selection),
        simulated=simulated,
        conductor_launch_id=launch,
    )
    for item in items:
        history.record(connection, slug, now, "wake_item", mirror=mirror, **item)
    return wake_id


# ------------------------------------------------------------------ the text (§3.1)

MAX_LINE = 600
MAX_TITLE = 60
_STALE_NOTE = (
    "This list may be out of date by the time you read it; "
    "check backlog_list or `cao backlog list --state ready --workplace {slug}`."
)


def _entry(key: str, weight: str, title: str) -> str:
    """One item of the text. A title is quoted data on one line: no control or format character."""
    clean = "".join(char if char.isprintable() else " " for char in title)[:MAX_TITLE]
    return f"{key} ({weight}) {json.dumps(clean, ensure_ascii=False)}"


def _line(slug: str, wake_id: str, entries: list[str], at: int) -> str:
    stamp = datetime.fromtimestamp(at / 1000, timezone.utc).strftime("%H:%MZ")
    return f"ready: {'; '.join(entries)} [backlog {slug} wake {wake_id[:12]}, as of {stamp}]"


def _fitting(slug: str, selection: list[Candidate]) -> list[Candidate]:
    """The first items whose text fits the line. The rest are neither shown nor counted."""
    entries = [_entry(item.key, item.weight, item.title) for item in selection]
    while entries and len(_line(slug, "0" * 12, entries, 0)) > MAX_LINE:
        entries.pop()
    return selection[: len(entries)]


# ------------------------------------------------------------------ the claim (§4.3)


def claimant(connection: sqlite3.Connection, slug: str, caller_id: str) -> int | None:
    """The bound, live launch when ``caller_id`` is its terminal, else None. It writes nothing.

    Advisory, as for `start`, until agents have their own identity (#1674).
    """
    _, launch = conductor_gate(connection, slug)
    row = conductor.binding_row(connection, slug)
    return launch if row is not None and row["terminal_id"] == caller_id else None


def replay(connection: sqlite3.Connection, slug: str, key: str) -> dict[str, Any] | None:
    """The answer already given for ``key``, or None. It writes nothing."""
    row = connection.execute(
        "SELECT wake_id FROM backlog_wakes WHERE workplace=? AND idempotency_key=?", (slug, key)
    ).fetchone()
    return _answer(connection, slug, row["wake_id"]) if row is not None else None


def _answer(connection: sqlite3.Connection, slug: str, wake_id: str) -> dict[str, Any]:
    """What a claim hands over, built from its stored rows, so a replay says the same.

    An item's count is its episode's real wakes up to this one.
    """
    rows = connection.execute(
        """SELECT i.item_key, t.weight, i.title, t.episode_id, w.created_at,
                  (SELECT COUNT(*) FROM backlog_wake_items o JOIN backlog_wakes v
                     ON v.workplace=o.workplace AND v.wake_id=o.wake_id
                   WHERE o.workplace=t.workplace AND o.item_id=t.item_id
                     AND o.episode_id=t.episode_id AND v.rowid<=w.rowid
                     AND v.path!='dry_run' AND v.status!='withdrawn') AS wake_count
           FROM backlog_wakes w
           JOIN backlog_wake_items t ON t.workplace=w.workplace AND t.wake_id=w.wake_id
           JOIN backlog_items i ON i.workplace=t.workplace AND i.item_id=t.item_id
           WHERE w.workplace=? AND w.wake_id=? ORDER BY t.position""",
        (slug, wake_id),
    ).fetchall()
    entries = [_entry(row["item_key"], row["weight"], row["title"]) for row in rows]
    return {
        "wake_id": wake_id,
        "items": [
            {
                "key": row["item_key"],
                "weight": row["weight"],
                "title": row["title"],
                "episode_id": row["episode_id"],
                "wake_count": row["wake_count"],
            }
            for row in rows
        ],
        "text": f"{_line(slug, wake_id, entries, rows[0]['created_at'])}\n{_STALE_NOTE.format(slug=slug)}",
    }


def _unseen(connection: sqlite3.Connection, slug: str, launch: int) -> frozenset[tuple[str, int]]:
    """The items of a message this launch hasn't been given yet, each with that wake's time.

    Spacing counts from what the conductor saw, so the claim is such an item's first real view.
    """
    return frozenset(
        (row["item_id"], row["created_at"])
        for row in connection.execute(
            """SELECT i.item_id, w.created_at FROM backlog_wakes w JOIN backlog_wake_items i
                 ON i.workplace=w.workplace AND i.wake_id=w.wake_id
               WHERE w.workplace=? AND w.conductor_launch_id=? AND w.path='message'
                 AND w.status IN ('enqueuing','queued')""",
            (slug, launch),
        )
    )


def claim(
    database: Path,
    slug: str,
    settings: WakeSettings,
    *,
    caller_id: str,
    key: str,
    max_heavy: int,
    server_instance_id: str,
    mirror: bool,
    clock: Callable[[], int],
) -> tuple[str, dict[str, Any]]:
    """Pick and record the conductor's work in one write transaction, under the workplace lock.

    Everything is read again here, the time included: a time read before the locks could be earlier
    than another claim's wake, and a wake later than now counts as elapsed.
    """
    nothing: dict[str, Any] = {"items": []}
    with connect(database, "write", timeout=CLAIM_WAIT_SECONDS) as connection:
        now = clock()
        launch = claimant(connection, slug, caller_id)
        if launch is None:
            return "empty", nothing
        stored = replay(connection, slug, key)
        if stored is not None:
            return "replay", stored
        row = _workplace_row(connection, slug)
        if workplace_gate(settings, "live", launch, row, now) is not None:
            return "empty", nothing
        unseen = _unseen(connection, slug, launch)
        _, selection = evaluate(connection, slug, settings, max_heavy, now, unseen)
        selection = _fitting(slug, selection)
        if not selection:
            return "empty", nothing
        # The item may have become ready in a refresh that no pass has followed yet.
        _episodes(connection, slug, now)
        wake_id = _record_wake(
            connection,
            slug,
            selection,
            path="stop_hook",
            status="claimed",
            gate="live",
            launch=launch,
            refresh_id=None,
            key=key,
            server_instance_id=server_instance_id,
            mirror=mirror,
            now=now,
        )
        _ensure_workplace(connection, slug)
        connection.execute(
            """UPDATE backlog_wake_workplace SET last_real_wake_at=?, last_real_wake_launch_id=?,
               last_skip_reason=NULL, consecutive_failures=0,
               message_path=CASE message_path WHEN 'failing' THEN 'ok' ELSE message_path END
               WHERE workplace=?""",
            (now, launch, slug),
        )
        _touch(connection, slug, now)
        return "items", _answer(connection, slug, wake_id)


# ------------------------------------------------------------------ reads (§2.4, §5.3, §6.1)


def _render(candidate: Candidate) -> dict[str, Any]:
    return {
        "item_id": candidate.item_id,
        "key": candidate.key,
        "weight": candidate.weight,
        "priority": candidate.priority,
        "ready_since": candidate.ready_since,
        "episode_id": candidate.episode_id,
        "wake_count": candidate.count,
        "ready_before_counts": candidate.ready_before_counts,
        "decision": candidate.decision,
    }


def preview(
    connection: sqlite3.Connection,
    slug: str,
    settings: WakeSettings,
    max_heavy: int,
    now: int,
) -> dict[str, Any]:
    """What a dry-run pass, or in `on` a claim, would pick now from the last committed projection.

    It runs in the caller's read transaction and writes nothing in any mode.
    """
    store.workplace(connection, slug)
    gate, launch = conductor_gate(connection, slug)
    found, selection = evaluate(connection, slug, settings, max_heavy, now)
    if not settings.simulated:
        selection = _fitting(slug, selection)
    closed = workplace_gate(settings, gate, launch, _workplace_row(connection, slug), now)
    return {
        "mode": settings.mode,
        "as_of": now,
        "conductor_gate": gate,
        "workplace_gate": closed,
        "would_send": [] if closed else [candidate.item_id for candidate in selection],
        "items": [_render(candidate) for candidate in found],
    }


def ledger(
    connection: sqlite3.Connection, slug: str, after: int | None, limit: int
) -> dict[str, Any]:
    """Ledger rows newest first, with their items. Rows a newer binary wrote are left out."""
    store.workplace(connection, slug)
    marks = ",".join("?" for _ in STATUSES)
    paths = ",".join("?" for _ in PATHS)
    clause, params = ("", ()) if after is None else (" AND created_at<?", (after,))
    rows = connection.execute(
        f"""SELECT wake_id, path, status, conductor_gate, conductor_launch_id, refresh_id,
                   created_at, outcome_at FROM backlog_wakes
            WHERE workplace=? AND status IN ({marks}) AND path IN ({paths}){clause}
            ORDER BY created_at DESC, wake_id DESC LIMIT ?""",
        (slug, *STATUSES, *PATHS, *params, limit + 1),
    ).fetchall()
    wakes = []
    for row in rows[:limit]:
        items = connection.execute(
            """SELECT w.item_id, i.item_key AS key, w.episode_id, w.position, w.weight
               FROM backlog_wake_items w JOIN backlog_items i
                 ON i.workplace=w.workplace AND i.item_id=w.item_id
               WHERE w.workplace=? AND w.wake_id=? ORDER BY w.position""",
            (slug, row["wake_id"]),
        ).fetchall()
        wakes.append(dict(row) | {"items": [dict(item) for item in items]})
    return {
        "wakes": wakes,
        "next_cursor": rows[limit - 1]["created_at"] if len(rows) > limit else None,
    }


def workplace_status(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings, now: int
) -> dict[str, Any]:
    gate, launch = conductor_gate(connection, slug)
    row = _workplace_row(connection, slug)
    outstanding = connection.execute(
        """SELECT wake_id FROM backlog_wakes WHERE workplace=? AND path='message'
           AND status IN ('enqueuing','queued') ORDER BY created_at DESC LIMIT 1""",
        (slug,),
    ).fetchone()
    return {
        "mode": settings.mode,
        "conductor_gate": gate,
        "workplace_gate": workplace_gate(settings, gate, launch, row, now),
        # The message path is 3b's, behind `backlog.wake.message`; this binary has no path.
        "message_path": "off",
        "last_change_at": row["last_change_at"],
        "last_skip_reason": row["last_skip_reason"],
        "outstanding": outstanding[0] if outstanding is not None else None,
    }


def item_wake(
    connection: sqlite3.Connection,
    slug: str,
    item_id: str,
    episode_id: str | None,
    settings: WakeSettings,
) -> dict[str, Any]:
    """`show`'s `wake` field for the item's current episode, in the current mode's columns."""
    row = None
    if episode_id is not None:
        row = connection.execute(
            """SELECT * FROM backlog_wake_episodes
               WHERE workplace=? AND item_id=? AND episode_id=?""",
            (slug, item_id, episode_id),
        ).fetchone()
    paths = ("dry_run",) if settings.simulated else ("message", "stop_hook")
    outcome = connection.execute(
        f"""SELECT w.status FROM backlog_wake_items i JOIN backlog_wakes w
              ON w.workplace=i.workplace AND w.wake_id=i.wake_id
            WHERE i.workplace=? AND i.item_id=? AND i.episode_id=?
              AND w.path IN ({",".join("?" for _ in paths)})
            ORDER BY w.created_at DESC LIMIT 1""",
        (slug, item_id, episode_id, *paths),
    ).fetchone()
    if settings.simulated:
        count, last = (row["dry_run_count"], row["dry_run_last_at"]) if row else (0, None)
        path = "dry_run" if last is not None else None
    else:
        count, last = (row["wake_count"], row["last_wake_at"]) if row else (0, None)
        path = row["last_path"] if row else None
    body: dict[str, Any] = {
        "episode_id": episode_id,
        "wake_count": count,
        "last_wake_at": last,
        "last_path": path,
        "last_outcome": outcome[0] if outcome is not None else None,
    }
    if settings.simulated:
        body["simulated"] = True
    return body


def late_items(
    connection: sqlite3.Connection, slug: str, settings: WakeSettings
) -> dict[str, dict[str, Any]]:
    """Each late item's `late` field, in the current mode's columns, by item id.

    Late is an overlay on `eligible`: a suspended episode keeps its mark, and shows it again once
    its source is back.
    """
    prefix = "dry_run_" if settings.simulated else ""
    return {
        row["item_id"]: {
            "reason": row["reason"],
            "since": row["since"],
            "simulated": settings.simulated,
        }
        for row in connection.execute(
            f"""SELECT e.item_id, e.{prefix}late_reason AS reason, e.{prefix}late_at AS since
                FROM backlog_wake_episodes e JOIN backlog_projection p
                  ON p.workplace=e.workplace AND p.item_id=e.item_id AND p.episode_id=e.episode_id
                WHERE e.workplace=? AND p.rule='eligible' AND e.{prefix}late_reason IS NOT NULL""",
            (slug,),
        )
    }
