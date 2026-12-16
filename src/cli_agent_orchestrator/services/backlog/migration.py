"""Backlog-only SQLite schema and transaction boundary."""

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

# Match the event journal's 2,500 ms busy budget on the shared database.
DB_BUSY_TIMEOUT_SECONDS = 2.5

# Original schema, before the version 2 parking column.
DDL = (
    """CREATE TABLE IF NOT EXISTS backlog_workplaces (
        slug TEXT PRIMARY KEY, root TEXT NOT NULL, root_device INTEGER NOT NULL,
        root_inode INTEGER NOT NULL, created_by TEXT NOT NULL, created_at INTEGER NOT NULL,
        input_revision INTEGER NOT NULL DEFAULT 0, refresh_id TEXT, computed_at INTEGER,
        duration_ms INTEGER, heartbeat_at INTEGER, tenant_id TEXT, owner_id TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS backlog_items (
        workplace TEXT NOT NULL REFERENCES backlog_workplaces(slug), item_id TEXT NOT NULL,
        item_key TEXT NOT NULL, title TEXT NOT NULL, group_name TEXT, priority INTEGER NOT NULL,
        weight TEXT NOT NULL, check_spec TEXT, check_hash TEXT, source_key TEXT,
        created_by TEXT NOT NULL, created_at INTEGER NOT NULL, version INTEGER NOT NULL,
        approved_at INTEGER, approved_by TEXT, approval_trust TEXT, tenant_id TEXT, owner_id TEXT,
        PRIMARY KEY (workplace, item_id), UNIQUE (workplace, item_key)
    )""",
    """CREATE INDEX IF NOT EXISTS backlog_items_group
        ON backlog_items (workplace, group_name, item_key)""",
    """CREATE INDEX IF NOT EXISTS backlog_items_source ON backlog_items (workplace, source_key)""",
    """CREATE TABLE IF NOT EXISTS backlog_requests (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        workplace TEXT NOT NULL REFERENCES backlog_workplaces(slug), request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, actor TEXT NOT NULL, trust TEXT NOT NULL, channel TEXT NOT NULL,
        intent TEXT NOT NULL, received_at INTEGER NOT NULL, UNIQUE (workplace, request_id)
    )""",
    """CREATE INDEX IF NOT EXISTS backlog_requests_order ON backlog_requests (workplace, sequence)""",
    """CREATE TABLE IF NOT EXISTS backlog_request_outcomes (
        workplace TEXT NOT NULL, request_id TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
        item_id TEXT, applied_at INTEGER NOT NULL,
        PRIMARY KEY (workplace, request_id),
        FOREIGN KEY (workplace,request_id) REFERENCES backlog_requests(workplace,request_id),
        FOREIGN KEY (workplace,item_id) REFERENCES backlog_items(workplace,item_id)
    )""",
    """CREATE TABLE IF NOT EXISTS backlog_group_approvals (
        workplace TEXT NOT NULL, group_name TEXT NOT NULL, request_id TEXT NOT NULL,
        approved_at INTEGER NOT NULL, actor TEXT NOT NULL, trust TEXT NOT NULL,
        PRIMARY KEY (workplace, group_name),
        FOREIGN KEY (workplace,request_id) REFERENCES backlog_requests(workplace,request_id)
    )""",
    """CREATE TABLE IF NOT EXISTS backlog_dependencies (
        workplace TEXT NOT NULL, item_id TEXT NOT NULL, prerequisite_id TEXT NOT NULL,
        PRIMARY KEY (workplace,item_id,prerequisite_id),
        FOREIGN KEY (workplace,item_id) REFERENCES backlog_items(workplace,item_id),
        FOREIGN KEY (workplace,prerequisite_id) REFERENCES backlog_items(workplace,item_id)
    )""",
    """CREATE INDEX IF NOT EXISTS backlog_dependencies_reverse
        ON backlog_dependencies (workplace, prerequisite_id, item_id)""",
    """CREATE TABLE IF NOT EXISTS backlog_holds (
        workplace TEXT NOT NULL, hold_id TEXT NOT NULL, item_id TEXT NOT NULL, who TEXT NOT NULL,
        ask TEXT NOT NULL, referenced_item_id TEXT, created_by TEXT NOT NULL,
        created_at INTEGER NOT NULL, returns_at INTEGER, closed_at INTEGER,
        PRIMARY KEY (workplace, hold_id),
        FOREIGN KEY (workplace,hold_id) REFERENCES backlog_requests(workplace,request_id),
        FOREIGN KEY (workplace,item_id) REFERENCES backlog_items(workplace,item_id),
        FOREIGN KEY (workplace,referenced_item_id) REFERENCES backlog_items(workplace,item_id)
    )""",
    """CREATE INDEX IF NOT EXISTS backlog_holds_active
        ON backlog_holds (workplace, item_id, closed_at, created_at)""",
    """CREATE INDEX IF NOT EXISTS backlog_holds_ref ON backlog_holds (workplace, referenced_item_id)""",
    """CREATE TABLE IF NOT EXISTS backlog_sources (
        workplace TEXT NOT NULL REFERENCES backlog_workplaces(slug), source_key TEXT NOT NULL,
        generation INTEGER NOT NULL, health TEXT NOT NULL, observed_at INTEGER NOT NULL,
        PRIMARY KEY (workplace, source_key)
    )""",
    """CREATE TABLE IF NOT EXISTS backlog_acceptances (
        workplace TEXT NOT NULL, item_id TEXT NOT NULL, check_hash TEXT NOT NULL, who TEXT NOT NULL,
        channel TEXT NOT NULL, trust TEXT NOT NULL, accepted_at INTEGER NOT NULL,
        PRIMARY KEY (workplace,item_id,check_hash,who),
        FOREIGN KEY (workplace,item_id) REFERENCES backlog_items(workplace,item_id)
    )""",
    """CREATE TABLE IF NOT EXISTS backlog_projection (
        workplace TEXT NOT NULL, item_id TEXT NOT NULL, state TEXT NOT NULL, rule TEXT NOT NULL,
        priority INTEGER NOT NULL, ready_since INTEGER, episode_id TEXT, suspended_at INTEGER,
        done_at INTEGER, cancelled_at INTEGER, check_result TEXT, check_event_id TEXT,
        dependency_ids TEXT NOT NULL, hold_ids TEXT NOT NULL, recheck_hold_id TEXT,
        computed_at INTEGER NOT NULL, PRIMARY KEY (workplace,item_id),
        FOREIGN KEY (workplace,item_id) REFERENCES backlog_items(workplace,item_id)
    )""",
    """CREATE INDEX IF NOT EXISTS backlog_projection_ready
        ON backlog_projection (workplace, state, priority DESC, ready_since, item_id)""",
    """CREATE TABLE IF NOT EXISTS backlog_history (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
        workplace TEXT NOT NULL REFERENCES backlog_workplaces(slug), item_id TEXT, kind TEXT NOT NULL,
        actor TEXT NOT NULL, actor_trust TEXT NOT NULL, created_at INTEGER NOT NULL,
        payload TEXT NOT NULL,
        FOREIGN KEY (workplace,item_id) REFERENCES backlog_items(workplace,item_id)
    )""",
    """CREATE INDEX IF NOT EXISTS backlog_history_workplace ON backlog_history (workplace, sequence)""",
    """CREATE INDEX IF NOT EXISTS backlog_history_item ON backlog_history (workplace, item_id, sequence)""",
    """CREATE TABLE IF NOT EXISTS backlog_schema (
        id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL
    )""",
)


ADD_PARK_REASON = "ALTER TABLE backlog_items ADD COLUMN park_reason TEXT"


@contextmanager
def connect(
    database: Path, transaction: Literal["read", "write"] | None = None
) -> Iterator[sqlite3.Connection]:
    with closing_transaction(
        sqlite3.connect(database, timeout=DB_BUSY_TIMEOUT_SECONDS)
    ) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if transaction is not None:
            connection.execute("BEGIN IMMEDIATE" if transaction == "write" else "BEGIN")
        yield connection


def _schema(connection: sqlite3.Connection) -> dict[str, str]:
    return {
        row["name"]: re.sub(r"\s+", "", row["sql"]).lower()
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE name GLOB 'backlog_*' AND sql IS NOT NULL"
        )
    }


def migrate(database: Path) -> None:
    with connect(database, "write") as connection:
        for statement in DDL:
            connection.execute(statement)
        row = connection.execute("SELECT version FROM backlog_schema WHERE id=1").fetchone()
        if row is not None and row[0] not in (1, 2):
            raise sqlite3.DatabaseError("unsupported backlog schema version")
        with closing_transaction(sqlite3.connect(":memory:")) as expected:
            expected.row_factory = sqlite3.Row
            for statement in DDL:
                expected.execute(statement)
            actual = _schema(connection)
            if actual["backlog_items"] == _schema(expected)["backlog_items"]:
                connection.execute(ADD_PARK_REASON)
                actual = _schema(connection)
            expected.execute(ADD_PARK_REASON)
            if any(actual.get(name) != sql for name, sql in _schema(expected).items()):
                raise sqlite3.DatabaseError("incompatible backlog schema")
        connection.execute("""INSERT INTO backlog_schema VALUES (1, 2)
               ON CONFLICT (id) DO UPDATE SET version=excluded.version WHERE version<>2""")


def activate(database: Path, *, effective: bool) -> None:
    if effective:
        migrate(database)
