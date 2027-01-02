"""Content-free, failure-isolated SQLite event timeline."""

import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from cli_agent_orchestrator.constants import DATABASE_FILE
from cli_agent_orchestrator.models.event_store import validate_payload
from cli_agent_orchestrator.services.settings_service import get_event_settings
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

logger = logging.getLogger(__name__)
BUSY_TIMEOUT_MS = 2500
MAX_PAYLOAD_BYTES = 4096
_gap_lock = threading.Lock()
_session_end_lock = threading.Lock()
_gaps: dict[str, int] = {}
EVENT_FIELDS = frozenset(
    {"subject_type", "subject_id", "actor_type", "actor_id", "correlation_id", "traceparent"}
)


def count_gap() -> None:
    """Record a dropped lifecycle fact for the next successful append."""
    with _gap_lock:
        path = str(DATABASE_FILE)
        _gaps[path] = _gaps.get(path, 0) + 1


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DATABASE_FILE), timeout=BUSY_TIMEOUT_MS / 1000)
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.row_factory = sqlite3.Row
    return conn


def migrate(conn: Optional[sqlite3.Connection] = None) -> None:
    if conn is None:
        with closing_transaction(_connect()) as connection:
            migrate(connection)
        return
    if conn is not None:
        conn.execute("""CREATE TABLE IF NOT EXISTS cao_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE,
                ts TEXT NOT NULL,
                kind TEXT NOT NULL,
                kind_version INTEGER NOT NULL,
                subject_type TEXT,
                subject_id TEXT,
                actor_type TEXT,
                actor_id TEXT,
                correlation_id TEXT,
                traceparent TEXT,
                payload TEXT NOT NULL,
                tenant_id TEXT,
                owner_id TEXT
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cao_events_kind_seq ON cao_events(kind, seq)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cao_events_subject_seq ON cao_events(subject_type, subject_id, seq)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cao_events_correlation_seq ON cao_events(correlation_id, seq)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cao_events_ts_seq ON cao_events(ts, seq)")


def _insert(conn: sqlite3.Connection, kind: str, payload: dict, **fields: Any) -> int:
    cursor = conn.execute(
        """INSERT INTO cao_events
        (id, ts, kind, kind_version, subject_type, subject_id, actor_type, actor_id,
         correlation_id, traceparent, payload, tenant_id, owner_id)
        VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)""",
        (
            str(uuid.uuid4()),
            datetime.now(timezone.utc).isoformat(),
            kind,
            fields.get("subject_type"),
            fields.get("subject_id"),
            fields.get("actor_type"),
            fields.get("actor_id"),
            fields.get("correlation_id"),
            fields.get("traceparent"),
            json.dumps(payload, separators=(",", ":")),
        ),
    )
    if cursor.lastrowid is None:
        raise sqlite3.OperationalError("Event insert returned no sequence")
    return cursor.lastrowid


def _validated_payload(kind: str, payload: dict, fields: dict) -> dict:
    unknown = fields.keys() - EVENT_FIELDS
    if unknown:
        raise ValueError(f"Unknown event fields: {', '.join(sorted(unknown))}")
    clean = validate_payload(kind, payload)
    if len(json.dumps(clean).encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise ValueError("Event payload exceeds metadata size limit")
    return clean


def append_transactional(
    kind: str, *, payload: dict, conn: sqlite3.Connection, **fields: Any
) -> int:
    """Append using the caller's event-enable snapshot and transaction."""
    return _insert(conn, kind, _validated_payload(kind, payload, fields), **fields)


def append(
    kind: str, *, payload: dict, conn: Optional[sqlite3.Connection] = None, **fields: Any
) -> Optional[int]:
    """Join a caller's transaction, or append in a failure-isolated transaction."""
    clean = _validated_payload(kind, payload, fields)
    if not get_event_settings()["enabled"]:
        if conn is not None:
            raise RuntimeError("Event store is disabled")
        return None
    if conn is not None:
        return _insert(conn, kind, clean, **fields)
    path = str(DATABASE_FILE)
    try:
        with _gap_lock:
            pending = _gaps.get(path, 0)
            with closing_transaction(_connect()) as conn:
                migrate()
                if pending:
                    _insert(conn, "store.gap", {"dropped": pending})
                sequence = _insert(conn, kind, clean, **fields)
            if pending:
                _gaps[path] = 0
        return sequence
    except (OSError, sqlite3.Error):
        count_gap()
        logger.warning("Event append failed; queued store.gap", exc_info=True)
        return None


def emit(kind: str, *, payload: dict, **fields: Any) -> Optional[int]:
    """Never let event validation or database availability fail a user's operation."""
    try:
        return append(kind, payload=payload, **fields)
    except Exception:
        count_gap()
        logger.warning("Event metadata rejected: %s", kind, exc_info=True)
        return None


def maybe_emit_session_ended(session_name: str, *, existed: bool = False) -> None:
    """Record a real session's last removal once, including teardown retries."""
    from cli_agent_orchestrator.clients.database import list_terminals_by_session

    try:
        with _session_end_lock:
            if list_terminals_by_session(session_name):
                return
            migrate()
            with closing_transaction(_connect()) as conn:
                last = conn.execute(
                    "SELECT kind FROM cao_events WHERE subject_type = 'session' "
                    "AND subject_id = ? AND kind IN ('session.created', 'session.ended') "
                    "ORDER BY seq DESC LIMIT 1",
                    (session_name,),
                ).fetchone()
            if last is not None and last[0] == "session.ended":
                return
            if existed or (last is not None and last[0] == "session.created"):
                emit(
                    "session.ended",
                    subject_type="session",
                    subject_id=session_name,
                    payload={"reason": "deleted"},
                )
    except Exception:
        count_gap()
        logger.warning("Could not record session end", exc_info=True)


def read(
    *,
    after: int = 0,
    limit: int = 100,
    kinds: Optional[list[str]] = None,
    subject_type: Optional[str] = None,
    subject_id: Optional[str] = None,
    session_name: Optional[str] = None,
    correlation_id: Optional[str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
) -> dict:
    if after < 0 or after > 2**63 - 1:
        raise ValueError("Invalid after cursor")

    def normalize_time(value: Optional[str], field: str) -> Optional[str]:
        if value is None:
            return None
        try:
            timestamp = datetime.fromisoformat(value)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return timestamp.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid {field} timestamp") from exc

    since = normalize_time(since, "since")
    until = normalize_time(until, "until")
    migrate()
    filters = ["seq > ?"]
    params: list[Any] = [after]
    if kinds:
        clauses = []
        for kind in kinds:
            if kind.endswith(".*"):
                clauses.append("kind LIKE ? ESCAPE '\\'")
                params.append(
                    kind[:-1].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                )
            else:
                clauses.append("kind = ?")
                params.append(kind)
        filters.append("(" + " OR ".join(clauses) + ")")
    for column, value in (
        ("subject_type", subject_type),
        ("subject_id", subject_id),
        ("correlation_id", correlation_id),
        ("ts", since),
    ):
        if value is not None:
            filters.append(f"{column} {'>' if column == 'ts' else '='} ?")
            params.append(value)
    if session_name is not None:
        filters.append("subject_type = 'session' AND subject_id = ?")
        params.append(session_name)
    if until is not None:
        filters.append("ts <= ?")
        params.append(until)
    with closing_transaction(_connect()) as conn:
        oldest = conn.execute("SELECT MIN(seq) FROM cao_events").fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM cao_events WHERE " + " AND ".join(filters) + " ORDER BY seq LIMIT ?",
            (*params, limit),
        ).fetchall()
    events = [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]
    return {
        "events": events,
        "next_after": events[-1]["seq"] if events else after,
        "truncated": after > 0 and oldest is not None and after < oldest - 1,
    }


def read_newest(
    *,
    kinds: list[str],
    after_ts: str,
    before_ts: str,
    limit: int,
    before_seq: Optional[int] = None,
) -> list[dict]:
    """Rows of exactly these kinds with ``after_ts < ts < before_ts``, newest first.

    Both bounds are UTC ISO-8601 strings in the form this module writes (compared as text).
    ``before_seq`` continues from the last ``seq`` of an earlier page. Raises on an unreadable
    store or payload: the caller decides what that means.
    """
    if not kinds or limit <= 0:
        return []
    migrate()
    filters = ["ts > ?", "ts < ?", "kind IN (" + ", ".join("?" * len(kinds)) + ")"]
    params: list[Any] = [after_ts, before_ts, *kinds]
    if before_seq is not None:
        filters.append("seq < ?")
        params.append(before_seq)
    with closing_transaction(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM cao_events WHERE "
            + " AND ".join(filters)
            + " ORDER BY seq DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]


def read_queued(inbox_ids: list[int]) -> dict[int, dict]:
    """The ``message.queued`` payload of each of these inbox ids that still has a row."""
    found: dict[int, dict] = {}
    if not inbox_ids:
        return found
    migrate()
    with closing_transaction(_connect()) as conn:
        for start in range(0, len(inbox_ids), 500):
            chunk = [str(i) for i in inbox_ids[start : start + 500]]
            rows = conn.execute(
                "SELECT subject_id, payload FROM cao_events WHERE kind = 'message.queued' "
                "AND subject_type = 'message' AND subject_id IN ("
                + ", ".join("?" * len(chunk))
                + ")",
                chunk,
            ).fetchall()
            for row in rows:
                found[int(row["subject_id"])] = json.loads(row["payload"])
    return found


def sweep(*, retention_days: int, retention_max_rows: int) -> int:
    """Prune by both age and row count, retaining AUTOINCREMENT's high-water mark."""
    if not get_event_settings()["enabled"]:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=min(retention_days, 365000))).isoformat()
    try:
        migrate()
        with closing_transaction(_connect()) as conn:
            row = conn.execute(
                "SELECT seq FROM cao_events ORDER BY seq DESC LIMIT 1 OFFSET ?",
                (retention_max_rows - 1,),
            ).fetchone()
            floor = row["seq"] if row else 0
            removed = conn.execute(
                "SELECT COUNT(*), MIN(seq), MAX(seq) FROM cao_events WHERE ts < ? OR seq < ?",
                (cutoff, floor),
            ).fetchone()
            count = int(removed[0])
            if count:
                conn.execute("DELETE FROM cao_events WHERE ts < ? OR seq < ?", (cutoff, floor))
                _insert(
                    conn,
                    "store.pruned",
                    {"deleted": count, "first_seq": removed[1], "last_seq": removed[2]},
                )
            return count
    except (OSError, sqlite3.Error):
        logger.warning("Event retention sweep failed", exc_info=True)
        return 0
