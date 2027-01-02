"""Slice 3 (3a-2): what in a workplace is waiting for a person, built at read time (§5.2).

Every row comes from committed rows in the caller's read transaction, and nothing is written. An
item is listed once, under its first reason. The rows go to the backlog's own route and leaf. With
``backlog.wake.needs_you_feed`` on, the shared ``GET /needs-you`` gets them as ``shared`` cuts them.
"""

import hashlib
import json
import re
import shlex
import sqlite3
from datetime import datetime, timezone
from typing import Any

from . import conductor, facts, store, tasks, wakes
from .models import LOCAL_OPERATOR, Principal

# The listing order. An item keeps the first reason it meets.
REASONS = (
    "conductor_unbound",
    "wake_failing",
    "wake_stalled",
    "approval_required",
    "person_accept",
    "delivered_check_failing",
    "dependency_cancelled",
    "user_hold",
    "late",
)


# The only group names that go into a command. Plain or in single quotes, sh, bash, zsh, fish and
# tcsh all read these characters the same. They differ on others, such as a backslash or `!`.
_COMMAND_GROUP = re.compile(r"[A-Za-z0-9 ._:/-]+")


def command(leaf: str, slug: str, *arguments: str) -> str:
    """A `cao backlog` line that works when pasted unchanged into a shell.

    It is built from validated ids, which no shell reads differently. A key may start with `-`, so
    it never reads as an option.
    """
    end = ["--"] if any(argument.startswith("-") for argument in arguments) else []
    return shlex.join(["cao", "backlog", leaf, "--workplace", slug, *end, *arguments])


def approve_group(slug: str, group: str) -> str | None:
    """The command that approves the group, or None when its name doesn't fit in one.

    An agent may have written the name, and no quoting of free text is safe in every shell. A name
    may start with `-`, so it is joined to its option.
    """
    if not _COMMAND_GROUP.fullmatch(group):
        return None
    return shlex.join(["cao", "backlog", "approve", "--workplace", slug, f"--group={group}"])


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds")


def shared(row: dict[str, Any]) -> dict[str, Any]:
    """The row as the shared ``GET /needs-you`` lists it: no title, key, group or ask.

    The row's own id can end with a group's name, which an agent may have written, and it changes
    when the group's oldest item is approved. Here a digest of the name stands for the group.
    """
    if "group" in row:
        subject = ["group-" + hashlib.sha256(row["group"].encode()).hexdigest()[:16]]
    else:
        subject = [row["item_id"]] if "item_id" in row else []
    return {
        "kind": row["kind"],
        "id": ":".join(["backlog", row["workplace"], *subject, row["reason"]]),
        "waiting_since": row["waiting_since"],
    }


def own_leaf(leaf: dict) -> bool:
    return bool(leaf["kind"] == "person_accepted@1" and leaf["who"] == LOCAL_OPERATOR.identity)


def _passes_on_acceptance(check: dict) -> bool:
    """Whether the operator's acceptance alone passes the check, whatever the other leaves say."""
    if "any" in check:
        return any(_passes_on_acceptance(child) for child in check["any"])
    if "all" in check:
        return all(_passes_on_acceptance(child) for child in check["all"])
    return own_leaf(check)


def acceptance_matters(check: Any, failed: int) -> bool:
    """Whether accepting an item with ``failed`` failing leaves can still change its outcome.

    An unmet person leaf counts as failing, so the operator's own leaves are taken off first. Every
    other leaf must then pass or be unknown, unless the acceptance passes the check by itself.
    """
    if not isinstance(check, dict):
        return False
    own = sum(own_leaf(leaf) for leaf in facts.leaves(check))
    return own > 0 and (failed <= own or _passes_on_acceptance(check))


def rows(
    connection: sqlite3.Connection,
    slug: str,
    settings: wakes.WakeSettings | None,
    *,
    attempts: bool = True,
    reader: Principal | None = LOCAL_OPERATOR,
) -> list[dict[str, Any]]:
    """The workplace's needs-you rows: by reason in ``REASONS`` order, then time, then key.

    With no ``settings`` wakes are off, and the reasons that a wake pass finds are left out. The
    attempts table exists only once attempts were on, so ``attempts`` says if it may be read.

    A row has an ``action`` only if it can be pasted and ``reader`` may run it. The local operator
    may run them all. When wakes are off, filers may release their holds. A ``reader`` of None may
    change nothing.
    """
    store.workplace(connection, slug)
    found: list[tuple[int, int, str, dict[str, Any]]] = []
    listed: set[str] = set()

    def add(
        reason: str,
        since: int,
        action: str | None,
        item: sqlite3.Row | None = None,
        *,
        group: str | None = None,
        extra: dict[str, Any] | None = None,
        filer: str | None = None,
    ) -> None:
        subject = f"{item['item_id']}:{reason}" if item is not None else reason
        suffix = f":{group}" if group is not None else ""
        row = {
            "kind": "backlog_item" if item is not None else "backlog_workplace",
            "id": f"backlog:{slug}:{subject}{suffix}",
            "waiting_since": _iso(since),
            "workplace": slug,
        }
        if item is not None:
            listed.add(item["item_id"])
            row |= {"item_id": item["item_id"], "key": item["item_key"]}
        row |= {"reason": reason, "who": "user"}
        filed = reader is not None and reader.identity == filer
        if action is not None and (reader == LOCAL_OPERATOR or filed):
            row["action"] = action
        row |= extra or {}
        found.append((REASONS.index(reason), since, item["item_key"] if item else "", row))

    items = _items(connection, slug, attempts)
    # The next three read different rules or checks, so no item meets two of them.
    _approvals(items, slug, add)
    for item in items:
        if _acceptable(connection, slug, item):
            delivered = item["rule"] == "attempt_delivered"
            add(
                "person_accept",
                item["delivered_at"] if delivered else item["ready_since"],
                command("accept", slug, item["item_key"]),
                item,
            )
    for item in items:
        if attempts and _failing_delivery(item):
            add(
                "delivered_check_failing",
                item["delivered_at"],
                command("close-attempt", slug, item["item_key"], item["attempt_id"]),
                item,
            )
    if settings is not None:
        by_id = {item["item_id"]: item for item in items}
        for blocker in _cancelled_prerequisites(connection, slug):
            blocked = by_id.get(blocker["item_id"])
            if blocked is None or blocked["item_id"] in listed:
                continue
            key = blocker["item_key"]
            hold_id = blocker["hold_id"]
            add(
                "dependency_cancelled",
                max(blocker["cancelled_at"], blocked["entered_at"]),
                (
                    command("release", slug, blocked["item_key"], hold_id)
                    if hold_id is not None
                    else command("undepend", slug, blocked["item_key"], key)
                ),
                blocked,
                extra={"cancelled_prerequisite": key},
            )
    holds = _user_holds(connection, slug)
    for item in items:
        # Only a hold the last projection still counts as active, oldest first.
        active = [holds[held] for held in json.loads(item["hold_ids"]) if held in holds]
        if item["item_id"] not in listed and active:
            hold = active[0]
            release = command("release", slug, item["item_key"], hold["hold_id"])
            # An agent may have written the ask, so it stays out of the command.
            add(
                "user_hold",
                hold["created_at"],
                release,
                item,
                extra={"ask": hold["ask"]},
                filer=hold["created_by"] if settings is None else None,
            )

    if settings is None:
        return _in_order(found)
    late = wakes.late_items(connection, slug, settings)
    gate, _ = wakes.conductor_gate(connection, slug)
    has_ready = any(item["state"] == "ready" for item in items)
    has_work = any(item["rule"] not in ("approval_required", "parked") for item in items)
    unbound_since = _unbound_since(connection, slug, gate) if gate != "live" and has_work else None
    folded = 0
    for item in items:
        mark = late.get(item["item_id"])
        if mark is None or item["item_id"] in listed:
            continue
        if (
            unbound_since is not None
            and not settings.simulated
            and mark["reason"] == "ready_too_long"
        ):
            # One cause, one row: with no conductor nothing could have been started.
            folded += 1
            continue
        extra = {"simulated": True} if settings.simulated else None
        add("late", mark["since"], command("show", slug, item["item_key"]), item, extra=extra)
    if unbound_since is not None:
        add(
            "conductor_unbound",
            unbound_since,
            # Without a target it lists the sessions to choose from.
            conductor.bind_command(slug),
            extra={"ready_count": folded} if folded or not has_ready else None,
        )
    paused = wakes.paused(connection, slug, settings)
    if paused is not None:
        add(*paused, command("wakes", slug))
    return _in_order(found)


def _in_order(found: list[tuple[int, int, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [row for *_, row in sorted(found, key=lambda entry: entry[:3])]


def _items(connection: sqlite3.Connection, slug: str, attempts: bool) -> list[sqlite3.Row]:
    """Open items by key, each with when it entered its rule and when its attempt was delivered.

    ``state_changed`` is recorded whenever the rule changes, so the latest one dates the current
    rule. ``computed_at`` can't: every refresh rewrites it, so it's only the fallback.
    """

    def latest(kind: str) -> str:
        return f"""(SELECT h.created_at FROM backlog_history h
                    WHERE h.workplace=i.workplace AND h.item_id=i.item_id
                      AND h.kind='backlog.{kind}' ORDER BY h.sequence DESC LIMIT 1)"""

    attempt = "a.attempt_id" if attempts else "NULL"
    live = (
        """LEFT JOIN backlog_attempts a
              ON a.workplace=i.workplace AND a.item_id=i.item_id AND a.closed_at IS NULL"""
        if attempts
        else ""
    )
    return connection.execute(
        f"""SELECT i.item_id, i.item_key, i.group_name, i.check_spec, i.check_hash,
                   p.state, p.rule, p.ready_since, p.check_result, p.check_event_id, p.hold_ids,
                   {attempt} AS attempt_id,
                   COALESCE({latest("state_changed")}, p.computed_at) AS entered_at,
                   CASE WHEN p.rule='attempt_delivered'
                        THEN COALESCE({latest("attempt_delivered")}, p.computed_at)
                   END AS delivered_at
            FROM backlog_items i
            JOIN backlog_projection p ON p.workplace=i.workplace AND p.item_id=i.item_id
            {live}
            WHERE i.workplace=? AND p.state NOT IN ('done','cancelled') ORDER BY i.item_key""",
        (slug,),
    ).fetchall()


def _approvals(items: list[sqlite3.Row], slug: str, add: Any) -> None:
    """One row per group, dated and named by its oldest item; an item with no group has its own."""
    waiting = sorted(
        (item for item in items if item["rule"] == "approval_required"),
        key=lambda item: (item["entered_at"], item["item_key"]),
    )
    groups: set[str] = set()
    for item in waiting:
        group = item["group_name"]
        if group is None:
            action = command("approve", slug, item["item_key"])
            add("approval_required", item["entered_at"], action, item)
        elif group not in groups:
            groups.add(group)
            line = approve_group(slug, group)
            extra = {"group": group}
            add("approval_required", item["entered_at"], line, item, group=group, extra=extra)


def _acceptable(connection: sqlite3.Connection, slug: str, item: sqlite3.Row) -> bool:
    """Delivered, or ready but person-only, and the operator's acceptance can change the outcome."""
    check = json.loads(item["check_spec"]) if item["check_spec"] is not None else None
    if item["rule"] != "attempt_delivered" and not (
        item["rule"] == "eligible" and tasks.derived_check(check) is None
    ):
        return False
    accepted = connection.execute(
        """SELECT 1 FROM backlog_acceptances
           WHERE workplace=? AND item_id=? AND check_hash=? AND who=?""",
        (slug, item["item_id"], item["check_hash"], LOCAL_OPERATOR.identity),
    ).fetchone()
    if accepted is not None:
        return False
    evaluated = connection.execute(
        "SELECT payload FROM backlog_history WHERE workplace=? AND event_id=?",
        (slug, item["check_event_id"]),
    ).fetchone()
    counts = json.loads(evaluated[0]).get("leaf_counts") if evaluated is not None else None
    return acceptance_matters(check, (counts or {}).get("fail", 0))


def _failing_delivery(item: sqlite3.Row) -> bool:
    """Delivered, with a failing check that has no person leaf."""
    return (
        item["rule"] == "attempt_delivered"
        and item["check_result"] == "fail"
        and not any(
            leaf["kind"] == "person_accepted@1"
            for leaf in facts.leaves(json.loads(item["check_spec"]))
        )
    )


def _user_holds(connection: sqlite3.Connection, slug: str) -> dict[str, sqlite3.Row]:
    """Open holds on exactly `user`, the projector's own comparison."""
    return {
        row["hold_id"]: row
        for row in connection.execute(
            """SELECT hold_id, ask, created_at, created_by FROM backlog_holds
               WHERE workplace=? AND closed_at IS NULL AND who='user'""",
            (slug,),
        )
    }


def active_user_holds(connection: sqlite3.Connection, slug: str) -> list[dict[str, Any]]:
    """List every projected user hold, even when a single item has several."""
    store.workplace(connection, slug)
    return [
        dict(row)
        for row in connection.execute(
            """SELECT i.item_key AS key, i.title, h.hold_id, h.ask
               FROM backlog_projection p
               JOIN backlog_items i ON i.workplace=p.workplace AND i.item_id=p.item_id
               JOIN json_each(p.hold_ids) active
               JOIN backlog_holds h ON h.workplace=p.workplace AND h.hold_id=active.value
               WHERE p.workplace=? AND p.state NOT IN ('done','cancelled')
                 AND h.who='user' AND h.closed_at IS NULL
               ORDER BY h.created_at, i.item_key, h.hold_id""",
            (slug,),
        )
    ]


def _cancelled_prerequisites(connection: sqlite3.Connection, slug: str) -> list[sqlite3.Row]:
    return connection.execute(
        """WITH blockers(item_id, prerequisite_id, hold_id) AS (
               SELECT item_id, prerequisite_id, NULL
               FROM backlog_dependencies WHERE workplace=?
               UNION ALL
               SELECT p.item_id, h.referenced_item_id, h.hold_id
               FROM backlog_projection p
               JOIN json_each(p.hold_ids) active
               JOIN backlog_holds h ON h.workplace=p.workplace AND h.hold_id=active.value
               WHERE p.workplace=? AND p.state NOT IN ('done','cancelled')
                 AND h.referenced_item_id IS NOT NULL AND h.closed_at IS NULL
           )
           SELECT b.item_id, b.hold_id, i.item_key, p.cancelled_at
           FROM blockers b
           JOIN backlog_items i ON i.workplace=? AND i.item_id=b.prerequisite_id
           JOIN backlog_projection p ON p.workplace=i.workplace AND p.item_id=i.item_id
           WHERE p.state='cancelled'
           ORDER BY p.cancelled_at, i.item_key, b.hold_id""",
        (slug, slug, slug),
    ).fetchall()


def _unbound_since(connection: sqlite3.Connection, slug: str, gate: str) -> int | None:
    """When a refresh recorded a lost binding or a wake pass found no conductor."""
    if gate in conductor.LOST_STATES:
        binding = conductor.binding_row(connection, slug)
        if binding is not None and binding["observed"] in conductor.LOST_STATES:
            return int(binding["observed_at"])
    row = connection.execute(
        "SELECT unbound_since FROM backlog_wake_workplace WHERE workplace=?", (slug,)
    ).fetchone()
    since: int | None = row["unbound_since"] if row is not None else None
    return since
