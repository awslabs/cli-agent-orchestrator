"""Read-side queries for the backlog's SQLite records."""

import json
import sqlite3
from collections import Counter
from dataclasses import asdict

from . import requests
from .models import ITEM_FINAL, Hold, Item, Projection, Rule, Snapshot, Source, Workplace

PAGE_SIZE = 100
MAX_PAGE = 200


class NotFound(Exception):
    """The addressed record does not exist in this workplace."""


def workplace(connection: sqlite3.Connection, slug: str) -> Workplace:
    row = connection.execute(
        """SELECT slug,root,root_device,root_inode,input_revision,refresh_id,computed_at,
                  duration_ms,heartbeat_at FROM backlog_workplaces WHERE slug=?""",
        (slug,),
    ).fetchone()
    if row is None:
        raise NotFound
    return Workplace(**dict(row))


def _item(row: sqlite3.Row) -> Item:
    return Item(
        item_id=row["item_id"],
        key=row["item_key"],
        title=row["title"],
        group=row["group_name"],
        priority=row["priority"],
        weight=row["weight"],
        check=json.loads(row["check_spec"]) if row["check_spec"] is not None else None,
        source_key=row["source_key"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        version=row["version"],
        check_hash=row["check_hash"],
        approved_at=row["approved_at"],
        approved_by=row["approved_by"],
        approval_trust=row["approval_trust"],
        park_reason=row["park_reason"],
    )


def _projection(row: sqlite3.Row) -> Projection:
    return Projection(
        state=row["state"],
        rule=row["rule"],
        ready_since=row["ready_since"],
        episode_id=row["episode_id"],
        suspended_at=row["suspended_at"],
        done_at=row["done_at"],
        cancelled_at=row["cancelled_at"],
        check_result=row["check_result"],
        check_event_id=row["check_event_id"],
        dependency_ids=tuple(json.loads(row["dependency_ids"])),
        hold_ids=tuple(json.loads(row["hold_ids"])),
        recheck_hold_id=row["recheck_hold_id"],
    )


def snapshot(connection: sqlite3.Connection, slug: str) -> Snapshot:
    result = Snapshot(workplace(connection, slug))
    for row in connection.execute(
        "SELECT * FROM backlog_items WHERE workplace=? ORDER BY item_key", (slug,)
    ):
        entry = _item(row)
        result.items[entry.key] = entry
    for row in connection.execute("SELECT * FROM backlog_projection WHERE workplace=?", (slug,)):
        result.projections[row["item_id"]] = _projection(row)
    for item_id, prerequisite_id in connection.execute(
        "SELECT item_id,prerequisite_id FROM backlog_dependencies WHERE workplace=?", (slug,)
    ):
        result.dependencies.setdefault(item_id, set()).add(prerequisite_id)
    for row in connection.execute(
        """SELECT hold_id,item_id,who,ask,referenced_item_id,created_by,created_at,returns_at,
                  closed_at FROM backlog_holds WHERE workplace=? AND closed_at IS NULL""",
        (slug,),
    ):
        result.holds[row["hold_id"]] = Hold(**dict(row))
    for key, generation, health, at in connection.execute(
        "SELECT source_key,generation,health,observed_at FROM backlog_sources WHERE workplace=?",
        (slug,),
    ):
        result.sources[key] = Source(generation, health, at)
    result.pending = requests.pending(connection, slug)
    return result


_ITEM_VIEW = """
    SELECT i.*,p.state,p.rule,p.ready_since,p.episode_id,p.suspended_at,p.done_at,p.cancelled_at,
           p.check_result,p.check_event_id,p.dependency_ids,p.hold_ids,p.recheck_hold_id,p.computed_at
    FROM backlog_items i JOIN backlog_projection p
      ON p.workplace=i.workplace AND p.item_id=i.item_id
    WHERE i.workplace=?
"""


def _summary(row: sqlite3.Row) -> dict:
    return {
        "item_id": row["item_id"],
        "key": row["item_key"],
        **{
            field: row[field]
            for field in (
                "title",
                "priority",
                "weight",
                "state",
                "rule",
                "ready_since",
                "episode_id",
                "done_at",
                "cancelled_at",
                "check_result",
                "computed_at",
            )
        },
    }


def list_items(
    connection: sqlite3.Connection,
    slug: str,
    *,
    key: str | None = None,
    state: str | None = None,
    after: str | None = None,
    limit: int = PAGE_SIZE,
) -> dict:
    workplace(connection, slug)
    clauses = []
    params: list[str | int] = [slug]
    for value, clause in (
        (key, "i.item_key=?"),
        (state, "p.state=?"),
        (after, "i.item_key>?"),
    ):
        if value is not None:
            clauses.append(clause)
            params.append(value)
    where = "".join(" AND " + clause for clause in clauses)
    rows = connection.execute(
        _ITEM_VIEW + where + " ORDER BY i.item_key LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    return {
        "items": [_summary(row) for row in rows[:limit]],
        "next_cursor": rows[limit - 1]["item_key"] if len(rows) > limit else None,
    }


def _item_row(connection: sqlite3.Connection, slug: str, item_id: str) -> sqlite3.Row:
    row: sqlite3.Row | None = connection.execute(
        _ITEM_VIEW + " AND i.item_id=?", (slug, item_id)
    ).fetchone()
    if row is None:
        raise NotFound
    return row


def _blocker_rows(
    connection: sqlite3.Connection,
    slug: str,
    table: str,
    id_field: str,
    ids: tuple[str, ...],
) -> dict[str, sqlite3.Row]:
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    return {
        row[id_field]: row
        for row in connection.execute(
            f"SELECT * FROM {table} WHERE workplace=? AND {id_field} IN ({placeholders})",
            (slug, *ids),
        )
    }


def show(connection: sqlite3.Connection, slug: str, item_id: str, now: int) -> dict:
    row = _item_row(connection, slug, item_id)
    item = _item(row)
    projection = _projection(row)
    dependencies = projection.dependency_ids[:MAX_PAGE]
    holds = projection.hold_ids[:MAX_PAGE]
    dependency_rows = _blocker_rows(connection, slug, "backlog_items", "item_id", dependencies)
    hold_rows = _blocker_rows(connection, slug, "backlog_holds", "hold_id", holds)

    def render_hold(hold_id: str) -> dict:
        hold = hold_rows[hold_id]
        return {
            field: hold[field]
            for field in ("hold_id", "who", "ask", "referenced_item_id", "created_at", "returns_at")
        } | {"overdue": hold["returns_at"] is not None and now >= hold["returns_at"]}

    blockers: list[Rule] = []
    if projection.rule in ("invalid_check", "source_unavailable"):
        blockers.append(projection.rule)
    if dependencies:
        blockers.append("dependency_pending")
    park_reason = item.park_reason if projection.state not in ITEM_FINAL else None
    if park_reason is not None:
        blockers.append("parked")
    if holds:
        blockers.append("active_hold")
    if item.approved_at is None and projection.state not in ITEM_FINAL:
        blockers.append("approval_required")

    return {
        **_summary(row),
        "blockers": blockers,
        "park_reason": park_reason,
        "group": item.group,
        "version": item.version,
        "check": item.check,
        "check_hash": item.check_hash,
        "approved_at": item.approved_at,
        "approval_trust": item.approval_trust,
        "source_key": item.source_key,
        "check_event_id": projection.check_event_id,
        "dependency_count": len(projection.dependency_ids),
        "dependencies": [dependency_rows[item_id]["item_key"] for item_id in dependencies],
        "hold_count": len(projection.hold_ids),
        "holds": [render_hold(hold_id) for hold_id in holds],
        "recheck_hold_id": projection.recheck_hold_id,
    }


def item_history(
    connection: sqlite3.Connection,
    slug: str,
    item_id: str,
    after: int,
    limit: int,
) -> dict:
    _item_row(connection, slug, item_id)
    rows = connection.execute(
        """SELECT sequence,event_id,kind,created_at,payload FROM backlog_history
           WHERE workplace=? AND item_id=? AND sequence>? ORDER BY sequence LIMIT ?""",
        (slug, item_id, after, limit + 1),
    ).fetchall()
    return {
        "events": [{**dict(row), "payload": json.loads(row["payload"])} for row in rows[:limit]],
        "next_cursor": rows[limit - 1]["sequence"] if len(rows) > limit else None,
    }


def describe_workplace(connection: sqlite3.Connection, slug: str) -> dict:
    record = asdict(workplace(connection, slug))
    return {
        key: record[key] for key in ("slug", "root", "refresh_id", "computed_at", "duration_ms")
    }


def workplace_status(connection: sqlite3.Connection, slug: str, now: int) -> dict:
    record = workplace(connection, slug)
    counts = dict(
        connection.execute(
            "SELECT state, COUNT(*) FROM backlog_projection WHERE workplace=? GROUP BY state",
            (slug,),
        )
    )
    source_counts: Counter[str] = Counter()
    for generation, health, observed_at in connection.execute(
        """SELECT s.generation,s.health,s.observed_at
           FROM (SELECT source_key FROM backlog_sources WHERE workplace=?
                 UNION SELECT source_key FROM backlog_items WHERE workplace=? AND source_key IS NOT NULL) k
           LEFT JOIN backlog_sources s ON s.workplace=? AND s.source_key=k.source_key""",
        (slug, slug, slug),
    ):
        source = Source(generation, health, observed_at) if generation is not None else None
        source_counts[
            "healthy" if source is not None and source.available(now) else "degraded"
        ] += 1
    return {
        "workplace": slug,
        "counts": counts,
        "source_health": dict(source_counts),
        "refresh_id": record.refresh_id,
        "computed_at": record.computed_at,
        "duration_ms": record.duration_ms,
    }
