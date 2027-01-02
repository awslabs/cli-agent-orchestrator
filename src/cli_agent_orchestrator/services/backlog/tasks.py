"""Task-linked attempts (2b): the worker's check, and the task, terminal and launch reconcile.

The reconcile reads ``tasks``, ``task_events``, ``terminals`` and ``launch_records`` with plain
SQL inside the projector's fenced write transaction. What closes an attempt is the state of
those rows, never the name of a history row: a worker may become eligible again only once it
is proven gone, or the item is final.
"""

import hashlib
import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from . import conductor, requests, store
from .models import Attempt, Projection, Snapshot


def derived_check(check: Any) -> Any:
    """The item's check with only its artifact leaves; None when no artifact leaf remains.

    Person leaves are the operator's, and task records don't accept ``git_contains@1``.
    """
    if not isinstance(check, dict):
        return None
    if "kind" in check and check["kind"] != "artifact_present@1":
        return None
    for combinator in ("all", "any"):
        if combinator in check:
            children = [
                child
                for child in (derived_check(entry) for entry in check[combinator])
                if child is not None
            ]
            if not children:
                return None
            return children[0] if len(children) == 1 else {combinator: children}
    return check


def check_hash(check: Any) -> str:
    return hashlib.sha256(requests.canonical(check).encode()).hexdigest()


@dataclass(frozen=True)
class Assignment:
    assignment_id: str
    assigned_at: int | None
    worker_launch_id: int | None


def epoch_ms(created_at: object) -> int | None:
    """task_events.created_at is ISO-8601 text; None when it can't be read (fails closed as late)."""
    try:
        return int(datetime.fromisoformat(str(created_at)).timestamp() * 1000)
    except (ValueError, TypeError, OverflowError):
        return None


def latest_assignment(connection: sqlite3.Connection, task_id: str) -> Assignment | None:
    """The task's latest ``task.assigned`` row, as #1675's current_assignment reads it."""
    row = connection.execute(
        """SELECT id, created_at, payload FROM task_events
           WHERE task_id=? AND kind='task.assigned' ORDER BY rowid DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        launch = json.loads(row[2]).get("worker_launch_id")
    except (ValueError, AttributeError):
        launch = None
    launch = launch if type(launch) is int and launch >= 1 else None
    return Assignment(row[0], epoch_ms(row[1]), launch)


def _task(connection: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT id, state, assignee FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    return row


def _unverified(attempt: Attempt, reason: str) -> Attempt:
    if (attempt.status, attempt.status_reason) == ("unverified", reason):
        return attempt
    return replace(attempt, status="unverified", status_reason=reason, version=attempt.version + 1)


def _close(attempt: Attempt, reason: str, now: int) -> Attempt:
    return requests.close_attempt(attempt, reason, now)


def _launch(
    connection: sqlite3.Connection, attempt: Attempt, assignee: str | None, now: int
) -> tuple[bool, Attempt]:
    """(proven gone, the attempt after the launch check) for an assigned task's worker."""
    exists = assignee is not None and conductor.terminal_exists(connection, assignee)
    launch_id = attempt.worker_launch_id
    row = conductor.launch_row(connection, launch_id) if launch_id is not None else None
    newest = conductor.newest_open_launch(connection, assignee) if assignee is not None else None
    if attempt.verified_launch:
        over = (
            row is None
            or row["ended_at"] is not None
            or (newest != launch_id and (exists or newest is not None))
        )
        if over and not exists:
            return True, _close(attempt, "launch_ended", now)
        if over:
            return False, _unverified(attempt, "launch_ended_row_kept")
        if not exists:
            return False, _unverified(attempt, "launch_missing")
        return False, _active(attempt, now)
    if not exists:
        # An unverified launch is proven gone only when no terminals row holds the id.
        return True, _close(attempt, "launch_ended", now)
    if launch_id is None:
        return False, _unverified(attempt, "launch_null")
    if row is None:
        return False, _unverified(attempt, "launch_missing")
    if row["terminal_id"] != assignee:
        return False, _unverified(attempt, "launch_mismatch")
    if row["ended_at"] is not None or newest != launch_id:
        return False, _unverified(attempt, "launch_stale")
    return False, _active(attempt, now)


def _active(attempt: Attempt, now: int) -> Attempt:
    if attempt.status == "active" and attempt.verified_launch:
        return attempt
    return replace(
        attempt,
        status="active",
        status_reason=None,
        verified_launch=True,
        activated_at=attempt.activated_at if attempt.activated_at is not None else now,
        version=attempt.version + 1,
    )


def reconcile_one(connection: sqlite3.Connection, attempt: Attempt, now: int) -> Attempt:
    """One live task attempt against its task, terminal and launch rows."""
    if attempt.kind != "task" or not attempt.live or attempt.status == "delivered":
        return attempt
    if attempt.task_id is None:
        if attempt.reserved_until is not None and now >= attempt.reserved_until:
            return _close(attempt, "reservation_expired", now)
        return attempt
    task = _task(connection, attempt.task_id)
    if task is None:
        return _unverified(attempt, "task_missing")
    latest = latest_assignment(connection, attempt.task_id)
    if attempt.assignment_id is None:
        deadline = attempt.reserved_until
        if (
            latest is not None
            and latest.assigned_at is not None
            and deadline is not None
            and latest.assigned_at < deadline
        ):
            # Assigned in time, even when first seen after the deadline: one row, no expiry.
            attempt = replace(
                attempt,
                assignment_id=latest.assignment_id,
                assigned_at=latest.assigned_at,
                worker_launch_id=latest.worker_launch_id,
                version=attempt.version + 1,
            )
        elif deadline is not None and now >= deadline:
            return _close(attempt, "reservation_expired", now)
        else:
            return attempt
    if latest is None or latest.assignment_id != attempt.assignment_id:
        # A re-assignment means a release happened first.
        return _close(attempt, "task_released", now)
    state = task["state"]
    if state == "ready":
        return _close(attempt, "task_released", now)
    if state == "done":
        return replace(
            attempt, status="delivered", status_reason="task_done", version=attempt.version + 1
        )
    gone, checked = _launch(connection, attempt, task["assignee"], now)
    if state in ("held", "cancelled"):
        reason = "task_held" if state == "held" else "task_cancelled"
        # The assignee is kept and the worker may still run: close only once it is gone.
        return _close(attempt, reason, now) if gone else _unverified(attempt, reason)
    if state != "assigned":
        return _unverified(attempt, "task_missing")
    return checked


def reconcile(connection: sqlite3.Connection, attempts: dict[str, Attempt], now: int) -> None:
    for attempt_id, attempt in list(attempts.items()):
        if attempt.kind == "task" and attempt.live:
            attempts[attempt_id] = reconcile_one(connection, attempt, now)


def late_attempt_id(workplace: str, task_id: str, assignment_id: str) -> str:
    text = requests.canonical(["backlog-late-assignment-v1", workplace, task_id, assignment_id])
    return hashlib.sha256(text.encode()).hexdigest()


def _closed_with_assigned_task(
    connection: sqlite3.Connection, slug: str, attempts: dict[str, Attempt]
) -> dict[str, Attempt]:
    """Closed task attempts whose task is assigned now, newest close first per task."""
    found: dict[str, Attempt] = {}
    rows = connection.execute(
        """SELECT a.* FROM backlog_attempts a JOIN tasks t ON t.id = a.task_id
           WHERE a.workplace=? AND a.kind='task' AND a.closed_at IS NOT NULL
             AND t.state='assigned'
           ORDER BY a.closed_at DESC, a.attempt_id""",
        (slug,),
    ).fetchall()
    stored = [store.attempt_from_row(row) for row in rows]
    in_memory = [a for a in attempts.values() if a.kind == "task" and not a.live and a.task_id]
    for attempt in in_memory + stored:
        current = attempts.get(attempt.attempt_id, attempt)
        if current.live or current.task_id is None:
            continue
        found.setdefault(current.task_id, current)
    return found


def late_assignments(
    connection: sqlite3.Connection,
    snapshot: Snapshot,
    attempts: dict[str, Attempt],
    final: set[str],
    now: int,
) -> dict[str, tuple[str, str, str]]:
    """Adopt a late assignment, or report a conflict per item: (live, closed, assignment).

    Recomputed every refresh from the joined rows; it needs no table.
    """
    slug = snapshot.workplace.slug
    if not any(a.kind == "task" for a in attempts.values()) and (
        connection.execute(
            "SELECT 1 FROM backlog_attempts WHERE workplace=? AND kind='task' LIMIT 1", (slug,)
        ).fetchone()
        is None
    ):
        # No task attempt was ever opened here, so no task can be linked to one.
        return {}
    held = (
        {
            (task_id, assignment_id)
            for task_id, assignment_id in connection.execute(
                """SELECT task_id, assignment_id FROM backlog_attempts
               WHERE workplace=? AND assignment_id IS NOT NULL""",
                (slug,),
            )
        }
        | {(a.task_id, a.assignment_id) for a in attempts.values() if a.assignment_id}
    )
    live_tasks = {a.task_id for a in attempts.values() if a.live and a.task_id}
    weights = {item.item_id: item.weight for item in snapshot.items.values()}
    conflicts: dict[str, tuple[str, str, str]] = {}
    for task_id, closed in _closed_with_assigned_task(connection, slug, attempts).items():
        if task_id in live_tasks:
            continue
        latest = latest_assignment(connection, task_id)
        if latest is None or (task_id, latest.assignment_id) in held:
            continue
        item_id = closed.item_id
        if item_id in final or item_id not in weights:
            continue
        live = requests.live_attempt(attempts, item_id)
        if live is not None:
            conflicts[item_id] = (live.attempt_id, closed.attempt_id, latest.assignment_id)
            continue
        prior: Projection | None = snapshot.projections.get(item_id)
        adopted = Attempt(
            attempt_id=late_attempt_id(slug, task_id, latest.assignment_id),
            item_id=item_id,
            kind="task",
            status="reserved",
            opened_by="late_assignment",
            weight=weights[item_id],
            actor=closed.actor,
            trust=closed.trust,
            opened_at=now,
            task_id=task_id,
            request_id=closed.request_id or closed.attempt_id,
            task_check_hash=closed.task_check_hash,
            assignment_id=latest.assignment_id,
            assigned_at=latest.assigned_at,
            worker_launch_id=latest.worker_launch_id,
            conductor_launch_id=closed.conductor_launch_id,
            ready_since_at_open=prior.ready_since if prior is not None else None,
            episode_id_at_open=prior.episode_id if prior is not None else None,
        )
        adopted = reconcile_one(connection, adopted, now)
        attempts[adopted.attempt_id] = adopted
        held.add((task_id, latest.assignment_id))
        live_tasks.add(task_id)
    return conflicts
