"""Read-side queries for the backlog's SQLite records."""

import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict
from typing import cast

from cli_agent_orchestrator.services.done_checks import evaluate_facts

from . import conductor, facts, requests
from .models import (
    GITHUB_SOURCE_PREFIX,
    ITEM_FINAL,
    Attempt,
    CloseAttempt,
    GitHubFacts,
    GitHubRecord,
    Hold,
    Item,
    Projection,
    Rule,
    Snapshot,
    Source,
    State,
    Workplace,
    parse_github_wait,
)

PAGE_SIZE = 100
MAX_PAGE = 200
# The original hold request retains its reference and filing time across refreshes.
_HOLD_REF = "CASE WHEN json_valid(r.intent) THEN json_extract(r.intent, '$.on') END"
_HOLD_VIEW = f"""
    SELECT h.workplace, h.hold_id, h.item_id, h.who, h.ask, h.referenced_item_id,
           h.created_by, h.created_at, h.returns_at, h.closed_at,
           r.received_at AS filed_at, {_HOLD_REF} AS ref
    FROM backlog_holds h LEFT JOIN backlog_requests r
      ON r.workplace=h.workplace AND r.request_id=h.hold_id
"""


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


_ATTEMPT_FIELDS = (
    "attempt_id",
    "item_id",
    "kind",
    "status",
    "opened_by",
    "weight",
    "actor",
    "trust",
    "opened_at",
    "version",
    "task_id",
    "request_id",
    "task_check_hash",
    "assignment_id",
    "assigned_at",
    "worker_launch_id",
    "conductor_launch_id",
    "reserved_until",
    "activated_at",
    "verified_launch",
    "source_key",
    "external_ref",
    "source_generation",
    "observed_at",
    "expires_at",
    "closed_at",
    "status_reason",
    "close_reason",
    "ready_since_at_open",
    "episode_id_at_open",
)


def _attempt(row: sqlite3.Row) -> Attempt:
    values = {field: row[field] for field in _ATTEMPT_FIELDS}
    values["verified_launch"] = bool(values["verified_launch"])
    return Attempt(**values)


attempt_from_row = _attempt
item_from_row = _item
projection_from_row = _projection


def attempt_rule(attempt: Attempt, conflict: bool = False) -> tuple[State, Rule]:
    """The first-match slot for a live attempt, rules 6a to 6e in order.

    A worker CAO can't verify never reads as working, and delivered work never reads as ready.
    """
    if conflict:
        return "unknown", "attempt_conflict"
    if attempt.status == "unverified":
        return "unknown", "attempt_unverified"
    if attempt.status == "stale":
        return "unknown", "attempt_stale"
    if attempt.status == "delivered":
        return "waiting", "attempt_delivered"
    if attempt.kind == "task":
        return "working", "attempt_active" if attempt.status == "active" else "attempt_reserved"
    return "working", "attempt_external"


def _live_attempts(
    connection: sqlite3.Connection, slug: str, extra: tuple[str, ...] = ()
) -> dict[str, Attempt]:
    placeholders = ",".join("?" for _ in extra)
    clause = f" OR attempt_id IN ({placeholders})" if extra else ""
    return {
        row["attempt_id"]: _attempt(row)
        for row in connection.execute(
            f"SELECT * FROM backlog_attempts WHERE workplace=? AND (closed_at IS NULL{clause})",
            (slug, *extra),
        )
    }


def _github_facts(raw: str, newer: str | None) -> GitHubFacts:
    """The stored facts, with the newer fields that are kept apart from them."""
    found = GitHubFacts.model_validate_json(raw)
    fields = json.loads(newer) if newer is not None else {}
    if not fields:
        return found
    prs = [pr.model_copy(update=fields.get(str(pr.pr), {})) for pr in found.prs]
    return found.model_copy(update={"prs": prs})


def load_sources(connection: sqlite3.Connection, slug: str) -> dict[str, Source]:
    sources = {}
    for (
        key,
        generation,
        health,
        observed_at,
        facts_at,
        confirmed_at,
        raw,
        newer,
    ) in connection.execute(
        """SELECT s.source_key,s.generation,s.health,s.observed_at,
                  g.facts_generation,g.confirmed_generation,g.facts,c.facts
           FROM backlog_sources s LEFT JOIN backlog_github_facts g
             ON g.workplace=s.workplace AND g.source_key=s.source_key
           LEFT JOIN backlog_github_newer_facts c
             ON c.workplace=g.workplace AND c.source_key=g.source_key
               AND c.facts_generation=g.facts_generation
           WHERE s.workplace=?""",
        (slug,),
    ):
        github = (
            GitHubRecord(facts_at, confirmed_at, _github_facts(raw, newer))
            if raw is not None
            else None
        )
        sources[key] = Source(generation, health, observed_at, github)
    return sources


def snapshot(
    connection: sqlite3.Connection,
    slug: str,
    *,
    attempts: bool = False,
    apply_attempts: bool = False,
    agents: bool = False,
) -> Snapshot:
    result = Snapshot(workplace(connection, slug))
    if agents:
        result.group_approvals = {
            group: (actor, trust)
            for group, actor, trust in connection.execute(
                "SELECT group_name, actor, trust FROM backlog_group_approvals WHERE workplace=?",
                (slug,),
            )
        }
        result.conductor_launch = conductor.live_binding(connection, slug)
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
        _HOLD_VIEW + "WHERE h.workplace=? AND h.closed_at IS NULL",
        (slug,),
    ):
        fields = dict(row)
        del fields["workplace"]
        result.holds[row["hold_id"]] = Hold(**fields)
    result.sources = load_sources(connection, slug)
    result.pending = requests.pending(connection, slug, apply_attempts=apply_attempts)
    if attempts:
        closes = tuple(
            entry.intent.attempt_id
            for entry in result.pending
            if isinstance(entry.intent, CloseAttempt)
        )
        result.attempts = _live_attempts(connection, slug, closes)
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


def blocker_rows(
    connection: sqlite3.Connection,
    slug: str,
    table: str,
    id_field: str,
    ids: tuple[str, ...],
) -> dict[str, sqlite3.Row]:
    """The rows with these ids. All ids go in one variable: SQLite limits how many there may be."""
    if not ids:
        return {}
    return {
        row[id_field]: row
        for row in connection.execute(
            f"""SELECT * FROM {table}
                WHERE workplace=? AND {id_field} IN (SELECT value FROM json_each(?))""",
            (slug, json.dumps(ids)),
        )
    }


def hold_rows(
    connection: sqlite3.Connection, slug: str, ids: tuple[str, ...]
) -> dict[str, sqlite3.Row]:
    return blocker_rows(connection, slug, f"({_HOLD_VIEW})", "hold_id", ids)


def ended_waits(connection: sqlite3.Connection, slug: str) -> list[sqlite3.Row]:
    """The holds whose end made their item ready, for the items that still are."""
    return connection.execute(
        f"""SELECT h.item_id, h.ref, p.ready_since
            FROM ({_HOLD_VIEW}) h JOIN backlog_projection p
              ON p.workplace=h.workplace AND p.item_id=h.item_id AND p.ready_since=h.closed_at
            WHERE h.workplace=? AND p.rule='eligible'""",
        (slug,),
    ).fetchall()


def render_hold(hold: sqlite3.Row, now: int) -> dict:
    body = {
        field: hold[field]
        for field in ("hold_id", "who", "ask", "referenced_item_id", "created_at", "returns_at")
    } | {"overdue": hold["returns_at"] is not None and now >= hold["returns_at"]}
    if parse_github_wait(hold["ref"]) is not None:
        body["ref"] = hold["ref"]
    return body


def show(
    connection: sqlite3.Connection, slug: str, item_id: str, now: int, *, attempts: bool = False
) -> dict:
    row = _item_row(connection, slug, item_id)
    live = None
    if attempts and row["state"] not in ITEM_FINAL:
        found = connection.execute(
            "SELECT * FROM backlog_attempts WHERE workplace=? AND item_id=? AND closed_at IS NULL",
            (slug, item_id),
        ).fetchone()
        live = _attempt(found) if found is not None else None
    item = _item(row)
    projection = _projection(row)
    dependencies = projection.dependency_ids[:MAX_PAGE]
    holds = projection.hold_ids[:MAX_PAGE]
    dependency_rows = blocker_rows(connection, slug, "backlog_items", "item_id", dependencies)
    held = hold_rows(connection, slug, holds)

    blockers: list[Rule] = []
    if projection.rule in ("invalid_check", "source_unavailable", "github_pending", "ci_repo_wide"):
        blockers.append(projection.rule)
    if live is not None:
        conflict = projection.rule == "attempt_conflict"
        blockers.append(attempt_rule(live, conflict)[1])
    if dependencies:
        blockers.append("dependency_pending")
    park_reason = item.park_reason if projection.state not in ITEM_FINAL else None
    if park_reason is not None:
        blockers.append("parked")
    if holds:
        blockers.append("active_hold")
    if item.approved_at is None and projection.state not in ITEM_FINAL:
        blockers.append("approval_required")

    body = {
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
        "holds": [render_hold(held[hold_id], now) for hold_id in holds],
        "recheck_hold_id": projection.recheck_hold_id,
    }
    if live is not None:
        body["attempt"] = render_attempt(live)
        if projection.rule == "attempt_delivered":
            body["next"] = _delivered_next(connection, slug, item)
    return body


def _has_person_leaf(check: object) -> bool:
    if not isinstance(check, dict):
        return False
    if check.get("kind") == "person_accepted@1":
        return True
    return any(_has_person_leaf(child) for key in ("all", "any") for child in check.get(key, ()))


def _delivered_next(connection: sqlite3.Connection, slug: str, item: Item) -> str:
    accepted = connection.execute(
        "SELECT 1 FROM backlog_acceptances WHERE workplace=? AND item_id=? AND check_hash=?",
        (slug, item.item_id, item.check_hash),
    ).fetchone()
    if _has_person_leaf(item.check) and accepted is None:
        return f"accept {item.key}"
    return "close-attempt or recheck"


def render_attempt(attempt: Attempt) -> dict:
    return {
        "attempt_id": attempt.attempt_id,
        "kind": attempt.kind,
        "status": attempt.status,
        "status_reason": attempt.status_reason,
        "opened_by": attempt.opened_by,
        "opened_at": attempt.opened_at,
        "observed_at": attempt.observed_at,
        "expires_at": attempt.expires_at,
        "closed_at": attempt.closed_at,
        "close_reason": attempt.close_reason,
        "task_id": attempt.task_id,
        "reserved_until": attempt.reserved_until,
        "activated_at": attempt.activated_at,
        "source_key": attempt.source_key,
        "external_ref": attempt.external_ref,
        "source_generation": attempt.source_generation,
        "weight": attempt.weight,
    }


def _attempt_detail(row: sqlite3.Row) -> dict:
    return render_attempt(_attempt(row)) | {
        field: row[field] for field in ("assignment_id", "worker_launch_id")
    }


def item_attempts(
    connection: sqlite3.Connection, slug: str, item_id: str, after: str | None, limit: int
) -> dict:
    _item_row(connection, slug, item_id)
    clause, params = "", cast(tuple[object, ...], ())
    if after is not None:
        cursor = connection.execute(
            "SELECT opened_at FROM backlog_attempts WHERE workplace=? AND item_id=? AND attempt_id=?",
            (slug, item_id, after),
        ).fetchone()
        if cursor is None:
            raise NotFound
        clause, params = " AND (opened_at, attempt_id) < (?, ?)", (cursor[0], after)
    rows = connection.execute(
        "SELECT * FROM backlog_attempts WHERE workplace=? AND item_id=?"
        + clause
        + " ORDER BY opened_at DESC, attempt_id DESC LIMIT ?",
        (slug, item_id, *params, limit + 1),
    ).fetchall()
    return {
        "attempts": [_attempt_detail(row) for row in rows[:limit]],
        "next_cursor": rows[limit - 1]["attempt_id"] if len(rows) > limit else None,
    }


def attempt(connection: sqlite3.Connection, slug: str, attempt_id: str) -> dict:
    workplace(connection, slug)
    row = connection.execute(
        "SELECT * FROM backlog_attempts WHERE workplace=? AND attempt_id=?", (slug, attempt_id)
    ).fetchone()
    if row is None:
        raise NotFound
    return _attempt_detail(row) | {"item_id": row["item_id"]}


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


def attempt_status(connection: sqlite3.Connection, slug: str) -> dict:
    live = dict(
        connection.execute(
            """SELECT status, COUNT(*) FROM backlog_attempts
               WHERE workplace=? AND closed_at IS NULL GROUP BY status""",
            (slug,),
        )
    )
    (heavy,) = connection.execute(
        """SELECT COUNT(*) FROM backlog_attempts
           WHERE workplace=? AND closed_at IS NULL AND weight='heavy'""",
        (slug,),
    ).fetchone()
    row = connection.execute(
        "SELECT observed FROM backlog_conductors WHERE workplace=?", (slug,)
    ).fetchone()
    return {
        "live_attempts": live,
        "heavy_live": heavy,
        "conductor": "unbound" if row is None else row[0],
    }


def github(connection: sqlite3.Connection, slug: str, now: int) -> dict:
    workplace(connection, slug)
    sources = load_sources(connection, slug)
    pull_requests = facts.github_prs(sources, now)
    repos = {}
    for source_key, source in sorted(sources.items()):
        record = source.github
        if record is None:
            continue
        confirmed = source.github_confirmed
        repos[source_key.removeprefix(GITHUB_SOURCE_PREFIX)] = {
            "source_generation": source.generation,
            "source_health": source.health,
            "facts_generation": record.facts_generation,
            "confirmed_generation": record.confirmed_generation,
            "age_ms": now - (source.observed_at if confirmed else record.facts_generation),
            "usable": confirmed and source.available(now),
            "facts": record.facts.model_dump(exclude_none=True),
        }
    wanted: dict[str, set[int]] = defaultdict(set)
    stuck = set()
    for key, check in connection.execute(
        """SELECT i.item_key,i.check_spec FROM backlog_items i JOIN backlog_projection p
             ON p.workplace=i.workplace AND p.item_id=i.item_id
           WHERE i.workplace=? AND i.approved_at IS NOT NULL AND i.check_spec IS NOT NULL
             AND p.state NOT IN ('done','cancelled')""",
        (slug,),
    ):
        for leaf in facts.github_leaves(json.loads(check)):
            repo, number = leaf["repo"], leaf["pr"]
            wanted[repo].add(number)
            pr = pull_requests.get((repo, number))
            if (
                pr is not None
                and pr.state != "open"
                and evaluate_facts(leaf, facts.github_observation(leaf, pr)) != "pass"
            ):
                stuck.add((key, repo, number))
    issues: dict[str, set[int]] = defaultdict(set)
    for (ref,) in connection.execute(
        f"""SELECT {_HOLD_REF} FROM backlog_projection p JOIN backlog_items i
              ON i.workplace=p.workplace AND i.item_id=p.item_id
            JOIN json_each(p.hold_ids) AS active
            JOIN backlog_requests r ON r.workplace=p.workplace AND r.request_id=active.value
            WHERE p.workplace=? AND i.approved_at IS NOT NULL
              AND p.state NOT IN ('done','cancelled')""",
        (slug,),
    ):
        if (wait := parse_github_wait(ref)) is not None:
            kind, repo, number, _ = wait
            (wanted if kind == "pr" else issues)[repo].add(number)
    return {
        "repos": repos,
        "wanted": {
            repo: {"prs": sorted(wanted[repo]), "issues": sorted(issues[repo])}
            for repo in sorted(wanted.keys() | issues.keys())
        },
        "stuck": [{"key": key, "repo": repo, "pr": number} for key, repo, number in sorted(stuck)],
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
    sources = load_sources(connection, slug)
    item_keys = {
        key
        for (key,) in connection.execute(
            "SELECT DISTINCT source_key FROM backlog_items WHERE workplace=? AND source_key IS NOT NULL",
            (slug,),
        )
    }
    for key in sorted(sources.keys() | item_keys):
        source = sources.get(key)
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
