"""Conductor binding (2b): launch liveness, session resolution and the binding row.

Every function reads CAO's own ``terminals``, ``launch_records`` and ``spawn_edges`` rows with
plain SQL on the caller's connection, so the projector can run them inside its fenced write
transaction. Nothing here touches tmux, providers, files or the network.
"""

import json
import os
import sqlite3
from typing import Any

from . import history
from .models import MAX_LINEAGE_HOPS, BindConductor, ClearConductor, Observed, Pending

COUNTED_PRIMITIVES = ("operator_launch", "operator_add")
CANDIDATE_CAP = 50
SESSION_PREFIX = "cao-"
LOST_STATES = frozenset({"ended", "missing"})


def newest_open_launch(connection: sqlite3.Connection, terminal_id: str) -> int | None:
    """The terminal's current launch, if that has not ended.

    The same rule as ``database._current_open_launch_ids``: the launch that the terminal
    row names, or the newest open one when the row names none.
    """
    named = connection.execute(
        """SELECT l.id, l.ended_at FROM terminals t
           LEFT JOIN launch_records l ON l.launch_uid = t.launch_uid
           WHERE t.id=? AND t.launch_uid IS NOT NULL""",
        (terminal_id,),
    ).fetchone()
    if named is not None:
        return named[0] if named[1] is None else None
    row = connection.execute(
        "SELECT MAX(id) FROM launch_records WHERE terminal_id=? AND ended_at IS NULL",
        (terminal_id,),
    ).fetchone()
    return row[0] if row is not None else None


def terminal_exists(connection: sqlite3.Connection, terminal_id: str) -> bool:
    return (
        connection.execute("SELECT 1 FROM terminals WHERE id=?", (terminal_id,)).fetchone()
        is not None
    )


def launch_row(connection: sqlite3.Connection, launch_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        """SELECT id, terminal_id, session_name, target_name, created_at, ended_at
           FROM launch_records WHERE id=?""",
        (launch_id,),
    ).fetchone()
    return row


def launch_live(connection: sqlite3.Connection, launch_id: int, terminal_id: str) -> bool:
    """Open, its terminal's newest open launch, and the terminal row exists."""
    row = launch_row(connection, launch_id)
    return (
        row is not None
        and row["terminal_id"] == terminal_id
        and row["ended_at"] is None
        and newest_open_launch(connection, terminal_id) == launch_id
        and terminal_exists(connection, terminal_id)
    )


def observe(connection: sqlite3.Connection, launch_id: int, terminal_id: str) -> Observed:
    """`ended` wins over `missing`, because it says more."""
    row = launch_row(connection, launch_id)
    newest = newest_open_launch(connection, terminal_id)
    if (row is not None and row["ended_at"] is not None) or (
        newest is not None and newest != launch_id
    ):
        return "ended"
    if row is None or not terminal_exists(connection, terminal_id):
        return "missing"
    # The terminal's current launch has ended: this one is an older one of the same id.
    return "live" if newest == launch_id else "ended"


def iso(value: object) -> str | None:
    """Launch times are stored as naive UTC text; show them as ISO-8601 UTC."""
    if value is None:
        return None
    text = str(value).replace(" ", "T")
    return text if text.endswith("Z") or "+" in text[10:] else text + "Z"


def _classify(connection: sqlite3.Connection, terminal: sqlite3.Row) -> dict[str, Any]:
    launch_id = newest_open_launch(connection, terminal["id"])
    entry: dict[str, Any] = {
        "terminal_id": terminal["id"],
        "agent_profile": terminal["agent_profile"],
        "working_directory": terminal["working_directory"],
        "started_at": None,
        "launch_id": launch_id,
    }
    if launch_id is None:
        return entry | {"reason": "no_open_launch"}
    launch = launch_row(connection, launch_id)
    entry["started_at"] = iso(launch["created_at"]) if launch is not None else None
    edge = connection.execute(
        """SELECT parent_source, parent_terminal_id, parent_launch_id, root_reason, primitive
           FROM spawn_edges WHERE launch_id=?""",
        (launch_id,),
    ).fetchone()
    if edge is None:
        # Lineage unknown: listed, never picked.
        return entry | {"reason": "no_edge"}
    if (
        edge["parent_source"] == "root"
        and edge["parent_terminal_id"] is None
        and edge["parent_launch_id"] is None
    ):
        if edge["root_reason"] == "operator" and edge["primitive"] in COUNTED_PRIMITIVES:
            return entry | {"reason": "root", "root_reason": "operator"}
        return entry | {"reason": f"root:{edge['root_reason'] or 'unknown'}"}
    return entry | {"reason": f"child:{edge['parent_source']}"}


def _public(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        key: entry[key]
        for key in ("terminal_id", "agent_profile", "working_directory", "started_at", "reason")
    }


def resolve_session(connection: sqlite3.Connection, name: str) -> dict[str, Any]:
    """Find the session's one live operator-root terminal, or explain why there isn't one."""
    session = name
    rows = connection.execute(
        "SELECT * FROM terminals WHERE tmux_session=? ORDER BY id", (session,)
    ).fetchall()
    if not rows and not name.startswith(SESSION_PREFIX):
        session = SESSION_PREFIX + name
        rows = connection.execute(
            "SELECT * FROM terminals WHERE tmux_session=? ORDER BY id", (session,)
        ).fetchall()
    entries = [_classify(connection, row) for row in rows]
    roots = [entry for entry in entries if entry["reason"] == "root"]
    if not rows:
        session = name if name.startswith(SESSION_PREFIX) else SESSION_PREFIX + name
    result: dict[str, Any] = {
        "session": session,
        "session_found": bool(rows),
        "terminals": [_public(entry) for entry in entries],
    }
    if len(roots) == 1:
        return result | {"candidate": roots[0]}
    if roots:
        return result | {
            "reason": "several_root_terminals",
            "detail": f"session {session} has {len(roots)} root terminals",
        }
    return result | {
        "reason": "no_root_terminal",
        "detail": f"session {session} has no live root terminal",
    }


def resolve_terminal(connection: sqlite3.Connection, terminal_id: str) -> dict[str, Any] | None:
    """The terminal row and its current open launch, with get_spawn_parent_info semantics."""
    row = connection.execute("SELECT * FROM terminals WHERE id=?", (terminal_id,)).fetchone()
    if row is None:
        return None
    entry = _classify(connection, row) | {"session": row["tmux_session"]}
    return entry if entry["launch_id"] is not None else None


def resolved(entry: dict[str, Any], session: str | None) -> dict[str, Any]:
    return {
        "terminal_id": entry["terminal_id"],
        "agent_profile": entry["agent_profile"],
        "session": session,
        "started_at": entry["started_at"],
        "working_directory": entry["working_directory"],
    }


def _under(path: str | None, root: str) -> bool:
    """Compared by path component, never by string prefix."""
    if not path:
        return False
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or os.path.commonpath([real, base]) == base


def candidates(connection: sqlite3.Connection, root: str) -> dict[str, Any]:
    """Live operator-root terminals in every session, newest launch first, capped."""
    found = []
    for row in connection.execute("SELECT * FROM terminals"):
        entry = _classify(connection, row)
        if entry["reason"] == "root":
            found.append((entry, row["tmux_session"]))
    found.sort(key=lambda pair: (pair[0]["started_at"] or "", pair[0]["launch_id"]), reverse=True)
    return {
        "candidates": [
            {
                "session": session,
                "terminal_id": entry["terminal_id"],
                "agent_profile": entry["agent_profile"],
                "started_at": entry["started_at"],
                "root_reason": "operator",
                "working_directory": entry["working_directory"],
                "under_workplace_root": _under(entry["working_directory"], root),
            }
            for entry, session in found[:CANDIDATE_CAP]
        ],
        "total": len(found),
    }


def bind_command(slug: str) -> str:
    return f"cao conductor backlog set --workplace {slug}"


def binding_row(connection: sqlite3.Connection, slug: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM backlog_conductors WHERE workplace=?", (slug,)
    ).fetchone()
    return row


def live_binding(connection: sqlite3.Connection, slug: str) -> int | None:
    """The bound launch when the binding is `live` and its launch still is, else None."""
    row = binding_row(connection, slug)
    if row is None or row["observed"] != "live":
        return None
    if not launch_live(connection, row["launch_id"], row["terminal_id"]):
        return None
    return int(row["launch_id"])


def descends(connection: sqlite3.Connection, launch_id: int, ancestor: int) -> bool:
    """Whether the launch descends from ``ancestor`` through recorded parent launches.

    At most ``MAX_LINEAGE_HOPS`` hops. A missing or pruned edge ends the walk: unknown
    lineage is not lineage.
    """
    current = launch_id
    for _ in range(MAX_LINEAGE_HOPS):
        row = connection.execute(
            "SELECT parent_launch_id FROM spawn_edges WHERE launch_id=?", (current,)
        ).fetchone()
        if row is None or row[0] is None:
            return False
        current = row[0]
        if current == ancestor:
            return True
    return False


def binding_state(row: sqlite3.Row | None) -> str:
    return "unbound" if row is None else str(row["observed"])


def _outcome(
    connection: sqlite3.Connection,
    slug: str,
    request: Pending,
    now: int,
    reason: str | None,
    *,
    mirror: bool,
    unchanged: bool = False,
) -> None:
    status = "rejected" if reason is not None else "applied"
    # A same-launch bind is applied; its stored reason marks `unchanged` for the receipt.
    stored = "unchanged" if unchanged else reason
    connection.execute(
        """INSERT INTO backlog_request_outcomes
           (workplace,request_id,status,reason,item_id,applied_at) VALUES (?,?,?,?,NULL,?)""",
        (slug, request.request_id, status, stored, now),
    )
    history.record(
        connection,
        slug,
        now,
        "request_" + status,
        actor=request.principal,
        mirror=mirror,
        request_id=request.request_id,
        request_kind=request.intent.kind if request.intent is not None else "invalid",
        outcome=status,
        **({"reason": reason} if reason is not None else {}),
    )


def reconcile(
    connection: sqlite3.Connection,
    slug: str,
    bindings: list[Pending],
    now: int,
    *,
    mirror: bool,
) -> int | None:
    """Apply bind and clear requests in order, then reconcile `observed`.

    Runs after ``fence.check`` on rows read in this transaction: the fence covers neither this
    table nor CAO's launch rows. Returns the launch bound when the refresh began when the
    pass ends bound elsewhere or unbound, so the caller can close that launch's reservations.
    """
    row = binding_row(connection, slug)
    initial = row["launch_id"] if row is not None else None
    for request in bindings:
        intent = request.intent
        if isinstance(intent, BindConductor):
            if not launch_live(connection, intent.launch_id, intent.terminal_id):
                _outcome(connection, slug, request, now, "launch_not_live", mirror=mirror)
                continue
            if row is not None and row["launch_id"] == intent.launch_id:
                _outcome(connection, slug, request, now, None, mirror=mirror, unchanged=True)
                continue
            version = row["version"] + 1 if row is not None else 1
            connection.execute(
                """INSERT INTO backlog_conductors
                   (workplace,launch_id,terminal_id,request_id,bound_at,bound_by,trust,observed,
                    observed_at,version) VALUES (?,?,?,?,?,?,?,'live',?,?)
                   ON CONFLICT (workplace) DO UPDATE SET launch_id=excluded.launch_id,
                     terminal_id=excluded.terminal_id, request_id=excluded.request_id,
                     bound_at=excluded.bound_at, bound_by=excluded.bound_by, trust=excluded.trust,
                     observed=excluded.observed, observed_at=excluded.observed_at,
                     version=excluded.version""",
                (
                    slug,
                    intent.launch_id,
                    intent.terminal_id,
                    request.request_id,
                    now,
                    request.principal.identity,
                    request.principal.trust,
                    now,
                    version,
                ),
            )
            _outcome(connection, slug, request, now, None, mirror=mirror)
            history.record(
                connection,
                slug,
                now,
                "conductor_bound",
                actor=request.principal,
                mirror=mirror,
                request_id=request.request_id,
                conductor_launch_id=intent.launch_id,
            )
        elif isinstance(intent, ClearConductor):
            _outcome(connection, slug, request, now, None, mirror=mirror)
            if row is not None:
                connection.execute("DELETE FROM backlog_conductors WHERE workplace=?", (slug,))
                history.record(
                    connection,
                    slug,
                    now,
                    "conductor_cleared",
                    actor=request.principal,
                    mirror=mirror,
                    request_id=request.request_id,
                )
        else:
            _outcome(connection, slug, request, now, "invalid_intent", mirror=mirror)
        row = binding_row(connection, slug)
    if row is not None:
        observed = observe(connection, row["launch_id"], row["terminal_id"])
        if observed != row["observed"]:
            connection.execute(
                """UPDATE backlog_conductors SET observed=?, observed_at=?, version=version+1
                   WHERE workplace=?""",
                (observed, now, slug),
            )
            history.record(
                connection,
                slug,
                now,
                "conductor_observed",
                mirror=mirror,
                conductor_launch_id=row["launch_id"],
                observed=observed,
            )
    # Compare where the pass ended with where it began: A to B and back to A changed nothing.
    final = row["launch_id"] if row is not None else None
    return initial if initial is not None and final != initial else None


def ever_bound(connection: sqlite3.Connection, slug: str) -> set[int]:
    """Launches this workplace ever bound, from its own history rows."""
    found = set()
    for (payload,) in connection.execute(
        "SELECT payload FROM backlog_history WHERE workplace=? AND kind='backlog.conductor_bound'",
        (slug,),
    ):
        launch_id = json.loads(payload).get("conductor_launch_id")
        if isinstance(launch_id, int):
            found.add(launch_id)
    return found


def describe(connection: sqlite3.Connection, slug: str, root: str) -> dict[str, Any]:
    """The binding, its untagged workers and the conductor's orphan tasks."""
    row = binding_row(connection, slug)
    body: dict[str, Any] = {
        "workplace": slug,
        "conductor": binding_state(row),
        "binding": None,
        "untagged_workers": {"total": 0, "workers": []},
        "orphan_tasks": 0,
    }
    if row is None:
        return body
    launch = launch_row(connection, row["launch_id"])
    body["binding"] = {
        "terminal_id": row["terminal_id"],
        "launch_id": row["launch_id"],
        "session_name": launch["session_name"] if launch is not None else None,
        "started_at": iso(launch["created_at"]) if launch is not None else None,
        "observed": row["observed"],
        "observed_at": row["observed_at"],
        "bound_at": row["bound_at"],
        "bound_by": row["bound_by"],
        "trust": row["trust"],
        "request_id": row["request_id"],
    }
    named = {
        launch_id
        for (launch_id,) in connection.execute(
            """SELECT worker_launch_id FROM backlog_attempts
               WHERE workplace=? AND closed_at IS NULL AND worker_launch_id IS NOT NULL""",
            (slug,),
        )
    }
    excluded = named | ever_bound(connection, slug)
    workers = [
        {
            "launch_id": child["id"],
            "terminal_id": child["terminal_id"],
            "target_name": child["target_name"],
            "primitive": child["primitive"],
            "started_at": iso(child["created_at"]),
        }
        for child in connection.execute(
            """SELECT l.id, l.terminal_id, l.target_name, l.created_at, e.primitive
               FROM spawn_edges e JOIN launch_records l ON l.id = e.launch_id
               WHERE e.parent_launch_id=? AND l.ended_at IS NULL ORDER BY l.id DESC""",
            (row["launch_id"],),
        )
        if child["id"] not in excluded
    ]
    body["untagged_workers"] = {"total": len(workers), "workers": workers[:CANDIDATE_CAP]}
    (body["orphan_tasks"],) = connection.execute(
        """SELECT COUNT(*) FROM tasks t WHERE t.state IN ('draft','ready') AND t.owner=?
           AND t.working_directory=?
           AND NOT EXISTS (SELECT 1 FROM backlog_attempts a WHERE a.task_id=t.id)""",
        (row["terminal_id"], root),
    ).fetchone()
    return body
