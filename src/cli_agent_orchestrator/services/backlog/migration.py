"""Backlog-only SQLite schema and transaction boundary."""

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal

from cli_agent_orchestrator.clients.schema_migrations import (
    _CHILD_TENANT_COLUMN,
    BACKLOG_CHILD_TENANT_TABLES,
    BACKLOG_WORKPLACES_OWNER_DDL,
    applied_schema_version,
    connect_checked,
    local_owner,
    quote_owner_defaults,
    render_owner_defaults,
)
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

# Match the event journal's 2,500 ms busy budget on the shared database.
DB_BUSY_TIMEOUT_SECONDS = 2.5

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
        park_reason TEXT,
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
    """CREATE TABLE IF NOT EXISTS backlog_github_facts (
        workplace TEXT NOT NULL, source_key TEXT NOT NULL, facts_generation INTEGER NOT NULL,
        confirmed_generation INTEGER, facts TEXT NOT NULL,
        PRIMARY KEY (workplace, source_key),
        FOREIGN KEY (workplace, source_key) REFERENCES backlog_sources (workplace, source_key)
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


ATTEMPTS_COMPONENT = "attempts"
# This binary's own component version: 2a wrote 1, and 2b adds backlog_conductors at 2.
ATTEMPTS_VERSION = 2
ATTEMPTS_DDL = (
    """CREATE TABLE IF NOT EXISTS backlog_component_schema (
        component TEXT PRIMARY KEY, version INTEGER NOT NULL
    )""",
    # worker_launch_id and conductor_launch_id carry no FK: launch rows are not backlog-owned.
    """CREATE TABLE IF NOT EXISTS backlog_attempts (
        workplace TEXT NOT NULL, attempt_id TEXT NOT NULL, item_id TEXT NOT NULL,
        request_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('task','external')),
        status TEXT NOT NULL CHECK (status IN
            ('reserved','active','unverified','stale','delivered','closed')),
        opened_by TEXT NOT NULL CHECK (opened_by IN ('start','late_assignment','external')),
        weight TEXT NOT NULL, actor TEXT NOT NULL, trust TEXT NOT NULL,
        task_id TEXT, task_check_hash TEXT, assignment_id TEXT, assigned_at INTEGER,
        worker_launch_id INTEGER, verified_launch INTEGER NOT NULL DEFAULT 0,
        conductor_launch_id INTEGER, source_key TEXT, external_ref TEXT, source_generation INTEGER,
        opened_at INTEGER NOT NULL, reserved_until INTEGER, activated_at INTEGER,
        observed_at INTEGER, expires_at INTEGER, closed_at INTEGER, status_reason TEXT,
        close_reason TEXT, ready_since_at_open INTEGER, episode_id_at_open TEXT,
        version INTEGER NOT NULL,
        PRIMARY KEY (workplace, attempt_id),
        FOREIGN KEY (workplace,item_id) REFERENCES backlog_items(workplace,item_id),
        FOREIGN KEY (workplace,request_id) REFERENCES backlog_requests(workplace,request_id),
        CHECK ((status = 'closed') = (closed_at IS NOT NULL))
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS backlog_attempts_live_item
        ON backlog_attempts (workplace, item_id) WHERE closed_at IS NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS backlog_attempts_live_task
        ON backlog_attempts (workplace, task_id) WHERE closed_at IS NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS backlog_attempts_assignment
        ON backlog_attempts (workplace, task_id, assignment_id) WHERE assignment_id IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS backlog_attempts_live_ref
        ON backlog_attempts (workplace, source_key, external_ref) WHERE closed_at IS NULL""",
    """CREATE INDEX IF NOT EXISTS backlog_attempts_weight
        ON backlog_attempts (workplace, status, weight)""",
    # One binding per workplace. launch_id carries no FK: launch rows are not backlog-owned.
    # terminal_id is the id seen at binding, for display only.
    """CREATE TABLE IF NOT EXISTS backlog_conductors (
        workplace TEXT PRIMARY KEY REFERENCES backlog_workplaces(slug),
        launch_id INTEGER NOT NULL, terminal_id TEXT NOT NULL, request_id TEXT NOT NULL,
        bound_at INTEGER NOT NULL, bound_by TEXT NOT NULL, trust TEXT NOT NULL,
        observed TEXT NOT NULL CHECK (observed IN ('live','ended','missing')),
        observed_at INTEGER NOT NULL, version INTEGER NOT NULL,
        FOREIGN KEY (workplace,request_id) REFERENCES backlog_requests(workplace,request_id)
    )""",
    # The show form reads every launch a workplace ever bound; keep that off a history scan.
    """CREATE INDEX IF NOT EXISTS backlog_history_conductor_bound
        ON backlog_history (workplace) WHERE kind='backlog.conductor_bound'""",
)


@contextmanager
def connect(
    database: Path,
    transaction: Literal["read", "write"] | None = None,
    *,
    timeout: float = DB_BUSY_TIMEOUT_SECONDS,
) -> Iterator[sqlite3.Connection]:
    with closing_transaction(connect_checked(database, timeout=timeout)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if transaction is not None:
            connection.execute("BEGIN IMMEDIATE" if transaction == "write" else "BEGIN")
        yield connection


def _normalise_definition(sql: str) -> str:
    parts = re.split(r"('(?:''|[^'])*')", sql)
    parts[::2] = [re.sub(r"\s+", "", part).lower() for part in parts[::2]]
    # SQLite quotes the table name after ALTER TABLE .. RENAME TO.
    return re.sub(
        r'^createtable"([a-z0-9_]+)"(?=\()',
        r"createtable\1",
        "".join(parts),
    )


def _schema(connection: sqlite3.Connection) -> dict[str, str]:
    return {
        row["name"]: _normalise_definition(row["sql"])
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE name GLOB 'backlog_*' AND sql IS NOT NULL"
        )
    }


def _defaults(connection: sqlite3.Connection) -> tuple[str, str] | None:
    if applied_schema_version(connection) >= 2:
        return quote_owner_defaults(connection, local_owner(connection))
    return None


def _apply_ddl(
    connection: sqlite3.Connection, statements: tuple[str, ...], defaults: tuple[str, str] | None
) -> None:
    before = _schema(connection) if defaults else {}
    for statement in statements:
        if defaults and statement == DDL[0]:
            statement = render_owner_defaults(BACKLOG_WORKPLACES_OWNER_DDL, defaults)
        connection.execute(statement)
    if defaults:
        tenant_column = _CHILD_TENANT_COLUMN.format(tenant=defaults[0])
        # SQLite allows a referenced non-NULL default on a table that is still empty.
        added = _schema(connection).keys() - before.keys()
        for table in added & set(BACKLOG_CHILD_TENANT_TABLES):
            connection.execute(f"ALTER TABLE {table} ADD COLUMN tenant_id {tenant_column}")


def _expected(
    statements: tuple[str, ...], defaults: tuple[str, str] | None = None
) -> dict[str, str]:
    with closing_transaction(sqlite3.connect(":memory:")) as expected:
        expected.row_factory = sqlite3.Row
        expected.execute("PRAGMA foreign_keys = OFF")
        _apply_ddl(expected, (*DDL, *statements), defaults)
        return _schema(expected)


def _compatible(
    connection: sqlite3.Connection, names: set[str], defaults: tuple[str, str] | None
) -> bool:
    actual = _schema(connection)
    expected = _expected((*ATTEMPTS_DDL, *WAKES_DDL), defaults)
    if not all(actual.get(name) == expected[name] for name in names):
        return False
    if actual.get("backlog_workplaces") != expected["backlog_workplaces"]:
        return False
    # Disabled components can have newer schemas, but must agree on ownership.
    owners = {"tenant_id", "owner_id", "owner_principal_id"}
    tenant = [("tenant_id", "TEXT", 1, defaults[0], 0)] if defaults else []
    reference = (
        [("tenant", "tenant_id", "id", "NO ACTION", "NO ACTION", "NONE")] if defaults else []
    )
    for table in set(BACKLOG_CHILD_TENANT_TABLES) & (actual.keys() - names):
        columns = [
            tuple(row)[1:]
            for row in connection.execute(f"PRAGMA main.table_info({table})")
            if row[1].lower() in owners
        ]
        references = [
            tuple(row)[2:]
            for row in connection.execute(f"PRAGMA main.foreign_key_list({table})")
            if row[3].lower() in owners
        ]
        if columns != tenant or references != reference:
            return False
    return True


def migrate(database: Path) -> None:
    with connect(database, "write") as connection:
        defaults = _defaults(connection)
        _apply_ddl(connection, DDL, defaults)
        if not _compatible(connection, set(_expected(())), defaults):
            raise sqlite3.DatabaseError("incompatible backlog schema")
        connection.execute("INSERT OR IGNORE INTO backlog_schema VALUES (1, 1)")
        row = connection.execute("SELECT version FROM backlog_schema WHERE id=1").fetchone()
        if row[0] != 1:
            raise sqlite3.DatabaseError("unsupported backlog schema version")


def migrate_attempts(database: Path) -> None:
    """Create or check the attempts component. Run only when attempts are active."""
    names = set(_expected(ATTEMPTS_DDL)) - set(_expected(()))
    with connect(database, "write") as connection:
        defaults = _defaults(connection)
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='backlog_component_schema'"
        ).fetchone()
        stored = None
        if exists is not None:
            row = connection.execute(
                "SELECT version FROM backlog_component_schema WHERE component=?",
                (ATTEMPTS_COMPONENT,),
            ).fetchone()
            stored = row[0] if row is not None else None
        # A newer component version is a step down: check only this binary's own objects.
        if stored is None or stored <= ATTEMPTS_VERSION:
            try:
                _apply_ddl(connection, ATTEMPTS_DDL, defaults)
            except sqlite3.OperationalError as exc:
                # An index over a mismatched table fails here. Refuse it, never repair it.
                if "no such column" not in str(exc):
                    raise
                raise sqlite3.DatabaseError("incompatible backlog attempts schema") from None
        if not _compatible(connection, names, defaults):
            raise sqlite3.DatabaseError("incompatible backlog attempts schema")
        if stored is None or stored < ATTEMPTS_VERSION:
            connection.execute(
                """INSERT INTO backlog_component_schema VALUES (?, ?)
                   ON CONFLICT (component) DO UPDATE SET version=excluded.version""",
                (ATTEMPTS_COMPONENT, ATTEMPTS_VERSION),
            )


WAKES_COMPONENT = "wakes"
# Slice 3's one component version. Every column of every part is here, so no later part bumps it.
WAKES_VERSION = 1
WAKES_DDL = (
    # Times are INTEGER epoch ms and launch ids INTEGER, as the v1 and attempts columns are.
    """CREATE TABLE IF NOT EXISTS backlog_wake_episodes (
        workplace TEXT NOT NULL, item_id TEXT NOT NULL, episode_id TEXT NOT NULL,
        ready_since INTEGER NOT NULL,
        wake_count INTEGER NOT NULL DEFAULT 0,
        last_wake_at INTEGER, last_path TEXT,
        dry_run_count INTEGER NOT NULL DEFAULT 0, dry_run_last_at INTEGER,
        late_at INTEGER, late_reason TEXT,
        dry_run_late_at INTEGER, dry_run_late_reason TEXT,
        closed_at INTEGER,
        version INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (workplace, item_id, episode_id),
        FOREIGN KEY (workplace, item_id) REFERENCES backlog_items(workplace, item_id)
    )""",
    # The ledger, one row per wake. conductor_terminal_id is a delivery address, never an event.
    """CREATE TABLE IF NOT EXISTS backlog_wakes (
        workplace TEXT NOT NULL, wake_id TEXT NOT NULL,
        path TEXT NOT NULL,
        status TEXT NOT NULL,
        conductor_launch_id INTEGER,
        conductor_terminal_id TEXT,
        conductor_gate TEXT NOT NULL,
        idempotency_key TEXT,
        refresh_id TEXT,
        inbox_id INTEGER, created_at INTEGER NOT NULL,
        delivered_seen_at INTEGER,
        outcome_at INTEGER,
        server_instance_id TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (workplace, wake_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS backlog_wakes_outstanding
        ON backlog_wakes(workplace, conductor_launch_id)
        WHERE status IN ('enqueuing', 'queued')""",
    """CREATE UNIQUE INDEX IF NOT EXISTS backlog_wakes_claim_key
        ON backlog_wakes(workplace, idempotency_key) WHERE idempotency_key IS NOT NULL""",
    # One ledger row per pass and path, structurally.
    """CREATE UNIQUE INDEX IF NOT EXISTS backlog_wakes_pass
        ON backlog_wakes(workplace, refresh_id, path) WHERE refresh_id IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS backlog_wakes_created
        ON backlog_wakes(workplace, created_at)""",
    """CREATE TABLE IF NOT EXISTS backlog_wake_items (
        workplace TEXT NOT NULL, wake_id TEXT NOT NULL, item_id TEXT NOT NULL,
        episode_id TEXT NOT NULL, position INTEGER NOT NULL, weight TEXT NOT NULL,
        prior_last_wake_at INTEGER,
        PRIMARY KEY (workplace, wake_id, item_id),
        FOREIGN KEY (workplace, wake_id) REFERENCES backlog_wakes(workplace, wake_id)
    )""",
    """CREATE TABLE IF NOT EXISTS backlog_wake_workplace (
        workplace TEXT PRIMARY KEY REFERENCES backlog_workplaces(slug),
        unbound_since INTEGER,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        stale_withdrawals INTEGER NOT NULL DEFAULT 0,
        message_path TEXT NOT NULL DEFAULT 'ok',
        last_real_wake_at INTEGER,
        last_real_wake_launch_id INTEGER,
        dry_run_last_wake_at INTEGER,
        last_skip_reason TEXT, last_change_at INTEGER,
        version INTEGER NOT NULL DEFAULT 0
    )""",
)


def migrate_wakes(database: Path) -> None:
    """Create or check the wakes component, as `migrate_attempts` does. Run only when wakes are active.

    A newer stored version whose own objects match is served on; rows it may have written with a
    status or path this binary doesn't know are left alone and counted by nobody.
    """
    names = set(_expected(WAKES_DDL)) - set(_expected(()))
    with connect(database, "write") as connection:
        defaults = _defaults(connection)
        # The attempts component created this table already; wakes need effective attempts.
        connection.execute(ATTEMPTS_DDL[0])
        row = connection.execute(
            "SELECT version FROM backlog_component_schema WHERE component=?",
            (WAKES_COMPONENT,),
        ).fetchone()
        stored = row[0] if row is not None else None
        if stored is None or stored <= WAKES_VERSION:
            try:
                _apply_ddl(connection, WAKES_DDL, defaults)
            except sqlite3.OperationalError as exc:
                if "no such column" not in str(exc):
                    raise
                raise sqlite3.DatabaseError("incompatible backlog wakes schema") from None
        if not _compatible(connection, names, defaults):
            raise sqlite3.DatabaseError("incompatible backlog wakes schema")
        if stored is None or stored < WAKES_VERSION:
            connection.execute(
                """INSERT INTO backlog_component_schema VALUES (?, ?)
                   ON CONFLICT (component) DO UPDATE SET version=excluded.version""",
                (WAKES_COMPONENT, WAKES_VERSION),
            )
