"""One workplace at a glance: every open item with what it waits for, and the last ones done.

It is built for a page that asks again and again, so it is one read for the whole list. It takes the
same reader and scope as the single item. Nothing is written.
"""

import json
import sqlite3
from typing import Any

from . import conductor, facts, person_rows, store, tasks, wakes
from .models import ITEM_FINAL, LOCAL_OPERATOR, Attempt, Item, Principal, Projection

OPEN_LIMIT = 500
DONE_LIMIT = 10
# Dependencies and holds shown per item. The counts beside them are complete.
BLOCKER_LIMIT = 5
# Conditions of unapproved checks that one answer looks at. Each can read links on a slow disk.
CONDITION_LIMIT = 200

# `state_changed` is recorded whenever the rule changes, so the latest one dates the current rule.
# A late item is there at any place in the order: only its own row says that it is late.
_OPEN = f"""
    SELECT v.*, COALESCE((SELECT h.created_at FROM backlog_history h
                          WHERE h.workplace=v.workplace AND h.item_id=v.item_id
                            AND h.kind='backlog.state_changed'
                          ORDER BY h.sequence DESC LIMIT 1), v.computed_at) AS entered_at
    FROM (SELECT o.*, ROW_NUMBER() OVER (ORDER BY o.priority DESC, o.item_key) AS place
          FROM ({store._ITEM_VIEW} AND p.state NOT IN ('done','cancelled')) o) v
    WHERE v.place<=? OR v.item_id IN (SELECT value FROM json_each(?))
    ORDER BY v.place
"""


def read(
    connection: sqlite3.Connection,
    slug: str,
    now: int,
    *,
    attempts: bool = False,
    settings: wakes.WakeSettings | None = None,
    reader: Principal | None = LOCAL_OPERATOR,
) -> dict[str, Any]:
    """The workplace's overview. The caller's read transaction makes it one snapshot.

    ``settings`` are the active wakes'. ``reader`` is who asks, or None if they may change nothing.
    """
    status = store.workplace_status(connection, slug, now)
    late = wakes.late_items(connection, slug, settings) if settings is not None else None
    rows = connection.execute(_OPEN, (slug, OPEN_LIMIT, json.dumps(list(late or ())))).fetchall()
    open_items = _open_items(connection, slug, rows, now, attempts)
    if late is not None:
        for item in open_items:
            item["late"] = late.get(item["item_id"])
    total = sum(n for state, n in status["counts"].items() if state not in ITEM_FINAL)
    done = connection.execute(
        store._ITEM_VIEW + " AND p.state='done' ORDER BY p.done_at DESC, i.item_key LIMIT ?",
        (slug, DONE_LIMIT),
    ).fetchall()
    return {
        "workplace": slug,
        "computed_at": status["computed_at"],
        "counts": status["counts"],
        "needs_you": _needs_you(connection, slug, settings, attempts, reader),
        "open": open_items,
        "open_truncated": len(rows) < total,
        "done": [
            {
                "item_id": row["item_id"],
                "key": row["item_key"],
                "title": row["title"],
                "done_at": row["done_at"],
            }
            for row in done
        ],
    }


def _needs_you(
    connection: sqlite3.Connection,
    slug: str,
    settings: wakes.WakeSettings | None,
    attempts: bool,
    reader: Principal | None,
) -> list[dict[str, Any]]:
    """The needs-you rows, each with what a page needs to show it without another read.

    None is cut off: a cap would hide what the user is asked. A late item isn't here, because its
    own row says so. A row has a command only if the server would accept it from ``reader``.
    """
    found = [
        row
        for row in person_rows.rows(connection, slug, settings, attempts=attempts, reader=reader)
        if row["reason"] != "late"
    ]
    ids = tuple(row["item_id"] for row in found if "item_id" in row)
    items = store.blocker_rows(connection, slug, "backlog_items", "item_id", ids)
    root = store.workplace(connection, slug).root
    left = CONDITION_LIMIT
    for row in found:
        if "item_id" in row:
            row["title"] = items[row["item_id"]]["title"]
        if row["reason"] == "person_accept":
            # One acceptance answers all of them.
            row["asks"] = _asks(json.loads(items[row["item_id"]]["check_spec"]))
            row["ask"] = row["asks"][0]
        if row["reason"] == "approval_required":
            fields, looked_at = _approval(
                connection, slug, root, row["item_id"], row.get("group"), left
            )
            left -= looked_at
            row |= fields
            if row["without_check"] or row["invalid_check"] or row["not_checked"]:
                row.pop("action", None)
    return found


def _approval(
    connection: sqlite3.Connection,
    slug: str,
    root: str,
    item_id: str,
    group: str | None,
    left: int,
) -> tuple[dict[str, Any], int]:
    """What the approval covers and what makes the server refuse it, and the conditions looked at.

    It refuses an item with no check, and one whose check was valid once but isn't any more. The
    server validates each check again when it approves, so this does the same. With more than
    ``left`` conditions it looks at none, so a big group leaves the limit to the rows after it.
    """
    which, value = ("i.item_id", item_id) if group is None else ("i.group_name", group)
    covered = [
        (row, json.loads(row["check_spec"]) if row["check_spec"] is not None else None)
        for row in connection.execute(
            f"""SELECT i.title, i.item_key, i.check_spec FROM backlog_items i
                JOIN backlog_projection p ON p.workplace=i.workplace AND p.item_id=i.item_id
                WHERE i.workplace=? AND {which}=? AND i.approved_at IS NULL
                  AND p.state NOT IN ('done','cancelled') ORDER BY i.title, i.item_key""",
            (slug, value),
        )
    ]
    conditions = sum(len(list(facts.leaves(check))) for _, check in covered if check is not None)
    looks = conditions <= left
    bare = next((row for row, check in covered if check is None), None)
    invalid = next(
        (
            row
            for row, check in covered
            if looks and check is not None and facts.validated_hash(check, root) is None
        ),
        None,
    )
    return {
        "approves": len(covered),
        "without_check": bare["title"] if bare else None,
        "without_check_key": bare["item_key"] if bare else None,
        "invalid_check": invalid["title"] if invalid else None,
        "invalid_check_key": invalid["item_key"] if invalid else None,
        "not_checked": not looks,
        "unprintable_group": group is not None and not group.isprintable(),
    }, (conditions if looks else 0)


def _open_items(
    connection: sqlite3.Connection, slug: str, rows: list[sqlite3.Row], now: int, attempts: bool
) -> list[dict[str, Any]]:
    entries = [(row, store.item_from_row(row), store.projection_from_row(row)) for row in rows]
    live = (
        {attempt.item_id: attempt for attempt in store._live_attempts(connection, slug).values()}
        if attempts
        else {}
    )
    agents = _agents(connection, list(live.values()))
    needed = {id_ for *_, p in entries for id_ in p.dependency_ids[:BLOCKER_LIMIT]}
    held = {id_ for *_, p in entries for id_ in p.hold_ids[:BLOCKER_LIMIT]}
    prerequisites = store.blocker_rows(connection, slug, "backlog_items", "item_id", tuple(needed))
    holds = store.hold_rows(connection, slug, tuple(held))

    def render(row: sqlite3.Row, item: Item, projection: Projection) -> dict[str, Any]:
        attempt = live.get(item.item_id)
        dependencies = [prerequisites[id_] for id_ in projection.dependency_ids[:BLOCKER_LIMIT]]
        return {
            "item_id": item.item_id,
            "key": item.key,
            "title": item.title,
            "group": item.group,
            "state": projection.state,
            "rule": projection.rule,
            "since": row["entered_at"],
            "ready_since": projection.ready_since,
            "park_reason": item.park_reason,
            "ask": next(iter(_asks(item.check)), None),
            "dependency_count": len(projection.dependency_ids),
            "dependencies": [
                {"key": entry["item_key"], "title": entry["title"]} for entry in dependencies
            ],
            "hold_count": len(projection.hold_ids),
            "holds": [
                store.render_hold(holds[id_], now) for id_ in projection.hold_ids[:BLOCKER_LIMIT]
            ],
            "pull_requests": _pull_requests(item, projection),
            "attempt": (
                {
                    "kind": attempt.kind,
                    "status": attempt.status,
                    "opened_at": attempt.opened_at,
                    "assigned_at": attempt.assigned_at,
                }
                if attempt is not None
                else None
            ),
            "agent": agents.get(attempt.task_id) if attempt is not None else None,
        }

    return [render(*entry) for entry in entries]


def _asks(check: Any) -> list[str]:
    """What the check asks the operator, each question once. Empty when no leaf is for them."""
    if not isinstance(check, dict):
        return []
    own = (leaf["ask"] for leaf in facts.leaves(check) if person_rows.own_leaf(leaf))
    return list(dict.fromkeys(own))


def _pull_requests(item: Item, projection: Projection) -> list[dict[str, Any]]:
    """The pull requests that an item waiting on GitHub names in its check, each once."""
    if projection.rule not in ("github_pending", "ci_repo_wide") or item.check is None:
        return []
    found = {(leaf["repo"], leaf["pr"]) for leaf in facts.github_leaves(item.check)}
    return [{"repo": repo, "pr": number} for repo, number in sorted(found)]


def _agents(
    connection: sqlite3.Connection, attempts: list[Attempt]
) -> dict[str | None, dict[str, Any]]:
    """The worker's terminal by task id, for each attempt whose verified worker still has the task.

    The attempt is as the last refresh left it, and the task may have gone to someone else since.
    So its assignment must still be the task's latest, and its launch the terminal's live one.
    """
    agents: dict[str | None, dict[str, Any]] = {}
    for attempt in attempts:
        if not attempt.verified_launch or attempt.task_id is None:
            continue
        if attempt.status not in ("active", "delivered") or attempt.worker_launch_id is None:
            continue
        latest = tasks.latest_assignment(connection, attempt.task_id)
        if latest is None or latest.assignment_id != attempt.assignment_id:
            continue
        worker = connection.execute(
            """SELECT w.id, w.agent_profile FROM tasks t JOIN terminals w ON w.id=t.assignee
               WHERE t.id=? AND t.state IN ('assigned','done')""",
            (attempt.task_id,),
        ).fetchone()
        if worker is not None and conductor.launch_live(
            connection, attempt.worker_launch_id, worker["id"]
        ):
            agents[attempt.task_id] = {
                "terminal_id": worker["id"],
                "profile": worker["agent_profile"],
            }
    return agents
