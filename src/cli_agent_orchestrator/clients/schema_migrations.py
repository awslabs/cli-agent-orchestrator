"""Ordered schema upgrades with a recorded, verified 2.5 baseline.

While HEAD is 1, the legacy chain runs on every start; when v2 lands it freezes.
New schema changes merged from main then need numbered, idempotent migrations,
and legacy changes made before v2 require a corresponding manifest update.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Collection, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from itertools import groupby
from pathlib import Path
from typing import Callable, Iterator
from uuid import uuid4

from sqlalchemy.exc import StatementError

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients.schema_manifest import (
    NONUNIQUE_INDEXES_V1,
    SCHEMA_MANIFEST_V1,
    TOLERATED_UNIQUE_INDEXES,
    is_pre_baseline_table,
)
from cli_agent_orchestrator.utils import server_lock

logger = logging.getLogger(__name__)
SCHEMA_MIGRATE_LOCK_TIMEOUT_S = constants.SCHEMA_MIGRATE_LOCK_TIMEOUT_S
_BACKUP_TIMESTAMP = "%Y%m%dT%H%M%S%fZ"
RECORD_TABLE = "cao_schema_migrations"
_RUNNING_SCHEMA_MIGRATION: ContextVar[bool] = ContextVar("running_schema_migration", default=False)
_MIGRATION_ACTIVE: tuple[int, int] | None = None
CREATE_RECORD = """CREATE TABLE IF NOT EXISTS cao_schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('started','applied')),
    cao_version TEXT NOT NULL,
    started_at TEXT NOT NULL,
    applied_at TEXT,
    backup_path TEXT
)"""


class SchemaError(RuntimeError):
    """A database cannot safely be opened by this binary."""


class SchemaTooNewError(SchemaError):
    """The recorded version is not understood by this binary."""


class SchemaHistoryGapError(SchemaTooNewError):
    """Applied schema history has a missing migration."""


class UnrecognisedSchemaError(SchemaError):
    """The database does not have a recognised CAO layout."""


class SchemaRetryableError(SchemaError):
    """A transient SQLite failure prevents checking the database."""


class MigrationInterruptedError(SchemaError):
    """An unfinished non-rerunnable migration needs manual recovery."""


def schema_refusal_detail(error: SchemaError) -> str:
    """Return fixed HTTP advice without exposing the database path or writer version."""
    if isinstance(error, SchemaRetryableError):
        return "Database schema could not be checked; retry when SQLite is available (see docs/updating.md)."
    if isinstance(error, MigrationInterruptedError):
        return "Database migration is incomplete; retry after it finishes or restore a known-good backup (see docs/updating.md)."
    if isinstance(error, SchemaTooNewError):
        return "Database schema is newer or unknown; restart this process with the installed CAO (upgrade CAO if necessary); see docs/updating.md."
    return "Database schema is unrecognised; restore a known-good backup (see docs/updating.md)."


class MigrationFailedError(SchemaError):
    """A migration failed before its version was stamped."""


class _MigrationSQLiteError(MigrationFailedError):
    """Preserve SQLite's numeric error code across a redacted migration failure."""

    def __init__(self, message: str, error: sqlite3.Error) -> None:
        super().__init__(message)
        self.sqlite_errorcode = getattr(error, "sqlite_errorcode", 0)


class LegacyMigratorError(SchemaError):
    """A legacy schema step failed independently of manifest verification."""

    def __init__(self, message: str, *, step: str | None = None) -> None:
        super().__init__(message)
        self.step = step


class SchemaBackupError(SchemaError):
    """A consistent snapshot could not be made."""


class MigrationLockTimeout(SchemaError):
    """Another process is still upgrading the database."""


class ServerRunningError(SchemaError):
    """A running server must upgrade the database itself."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]
    transactional: bool
    rerunnable: bool


def _apply_baseline(connection: sqlite3.Connection) -> None:
    from cli_agent_orchestrator.clients import database

    token = database._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        try:
            database._apply_legacy_schema()
        except Exception as error:
            if isinstance(error, LegacyMigratorError):
                raise
            raise LegacyMigratorError(str(error)) from error
    finally:
        database._RUNNING_LEGACY_MIGRATION.reset(token)
    _verify_manifest(connection)


def _check_local_installation(connection: sqlite3.Connection) -> None:
    if not connection.execute(
        "SELECT 1 FROM installation AS i "
        "JOIN tenant AS t ON t.id=i.local_tenant_id "
        "JOIN principal AS p ON p.id=i.local_principal_id "
        "JOIN membership AS m ON m.tenant_id=t.id AND m.principal_id=p.id "
        "WHERE i.mode='local' AND t.kind='local' AND t.status='active' "
        "AND p.status='active' AND m.role='admin' AND m.status='active' "
        "AND (SELECT count(*) FROM principal)=1"
    ).fetchone():
        raise MigrationFailedError(
            "CAO requires one active local owner. Shared use is unavailable."
        )


def _check_mapped_owners(connection: sqlite3.Connection, path: Path) -> None:
    from cli_agent_orchestrator.clients.database import _OWNERSHIP_COLUMNS, Base

    missing: list[str] = []
    for table in Base.metadata.sorted_tables:
        expected = _OWNERSHIP_COLUMNS.intersection(table.c.keys())
        if expected:
            actual = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM pragma_table_info(?, 'main')", (table.name,)
                )
            }
            if not actual:
                missing.append(f"the {table.name} table")
            else:
                missing.extend(f"{table.name}.{name}" for name in sorted(expected - actual))
    if missing:
        raise MigrationFailedError(
            f"Cannot start with version 2 database {path}. Missing {', '.join(missing)}. "
            "An older CAO may have changed the file. CAO stopped before startup repairs. "
            "Keep this file to preserve writes made after the upgrade backup. "
            "Do not restore the backup over it. "
            "See docs/updating.md#version-2-database-changed-by-an-older-cao."
        )


def _apply_ownership(connection: sqlite3.Connection) -> None:
    before = _foreign_key_violations(connection)
    create_tenant_tables(connection)
    seed_local_identity(connection)
    add_owner_columns(connection)
    rebuild_owner_keys(connection)
    backfill_journal_task_backlog_ownership(connection)
    _check_local_installation(connection)
    _check_new_foreign_key_violations(connection, before, "apply ownership")
    if before:
        counts: Counter[str] = Counter()
        for (table, *_), count in before.items():
            counts[table] += count
        logger.warning(
            "Existing foreign-key violations before ownership upgrade: %s",
            ", ".join(f"{table} ({count})" for table, count in sorted(counts.items())),
        )


OWNERSHIP = Migration(2, "local_ownership", _apply_ownership, True, False)
MIGRATIONS = (Migration(1, "baseline_2_5", _apply_baseline, False, True), OWNERSHIP)
HEAD = MIGRATIONS[-1].version


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_tenant_tables(connection: sqlite3.Connection) -> None:
    """Create the identity tables in the caller's transaction.

    Keep foreign-key enforcement off on the migration connection and run
    ``PRAGMA foreign_key_check`` before committing. Enable enforcement on normal write connections.
    The ``*_by`` columns hold ``principal:<id>`` or ``operator:<name>``, with NULL for CAO itself.
    """
    for statement in (
        """CREATE TABLE IF NOT EXISTS tenant (
            id TEXT NOT NULL PRIMARY KEY CHECK (id <> ''),
            slug TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('local', 'standard')),
            status TEXT NOT NULL CHECK (status IN ('active', 'suspended')),
            settings_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            created_by TEXT
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_tenant_local ON tenant (kind) WHERE kind = 'local'",
        """CREATE TABLE IF NOT EXISTS principal (
            id TEXT NOT NULL PRIMARY KEY CHECK (id <> ''),
            kind TEXT NOT NULL CHECK (kind = 'user'),
            display_name TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('active', 'disabled')),
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS installation (
            id TEXT NOT NULL PRIMARY KEY,
            mode TEXT NOT NULL CHECK (mode IN ('local', 'shared')),
            local_tenant_id TEXT NOT NULL REFERENCES tenant (id),
            local_principal_id TEXT NOT NULL REFERENCES principal (id),
            shared_enabled_at TEXT,
            shared_enabled_by TEXT
        )""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_installation_singleton ON installation ((1))",
        """CREATE TABLE IF NOT EXISTS membership (
            id TEXT NOT NULL PRIMARY KEY,
            tenant_id TEXT NOT NULL REFERENCES tenant (id),
            principal_id TEXT NOT NULL REFERENCES principal (id),
            role TEXT NOT NULL CHECK (role IN ('admin', 'member')),
            status TEXT NOT NULL CHECK (status IN ('active', 'removed')),
            authz_version INTEGER NOT NULL DEFAULT 1 CHECK (typeof(authz_version) = 'integer'),
            created_at TEXT NOT NULL,
            created_by TEXT,
            removed_at TEXT,
            removed_by TEXT,
            UNIQUE (tenant_id, principal_id)
        )""",
    ):
        connection.execute(statement)


def seed_local_identity(connection: sqlite3.Connection) -> None:
    """Seed the local identity and check its tables' references in the caller's transaction.

    Keep foreign-key enforcement off on the migration connection and run
    ``PRAGMA foreign_key_check`` before committing. Enable enforcement on normal write connections.
    """
    if connection.execute("SELECT 1 FROM installation").fetchone() is None:
        installation_id, tenant_id, principal_id, membership_id = (str(uuid4()) for _ in range(4))
        created_at = _now()
        connection.execute(
            "INSERT INTO tenant (id, slug, display_name, kind, status, created_at) "
            "VALUES (?, 'local', 'Local', 'local', 'active', ?)",
            (tenant_id, created_at),
        )
        connection.execute(
            "INSERT INTO principal (id, kind, display_name, status, created_at) "
            "VALUES (?, 'user', 'Local owner', 'active', ?)",
            (principal_id, created_at),
        )
        connection.execute(
            "INSERT INTO installation (id, mode, local_tenant_id, local_principal_id) "
            "VALUES (?, 'local', ?, ?)",
            (installation_id, tenant_id, principal_id),
        )
        connection.execute(
            "INSERT INTO membership (id, tenant_id, principal_id, role, status, created_at) "
            "VALUES (?, ?, ?, 'admin', 'active', ?)",
            (membership_id, tenant_id, principal_id, created_at),
        )

    for table in ("installation", "membership"):
        if connection.execute(f"PRAGMA foreign_key_check({table})").fetchone() is not None:
            raise sqlite3.IntegrityError(f"Foreign-key check failed for {table}")


_OWNER_ROOT_TABLES = (
    "decision_records",
    "delegation_edges",
    "ephemeral_agents",
    "handoff_results",
    "inbox",
    "launch_records",
    "launch_status_events",
    "memory_briefing_records",
    "memory_usage_events",
    "memory_write_events",
    "terminals",
    "workflow_outcomes",
    "workflow_run",
)
_OWNER_CHILD_TABLES = (
    "kept_terminals",
    "memory_usage_notes",
    "spawn_edges",
    "workflow_run_event",
    "workflow_run_seq",
    "workflow_run_step",
)


_CHILD_TENANT_COLUMN = "TEXT NOT NULL DEFAULT {tenant} REFERENCES tenant(id)"
_OWNER_SNAPSHOT = "temp._cao_owner_snapshot"


def quote_owner_defaults(
    connection: sqlite3.Connection, identity: tuple[str, str]
) -> tuple[str, str]:
    """Render this database's IDs as SQLite literals for DEFAULT clauses."""
    tenant, principal = connection.execute("SELECT quote(?), quote(?)", identity).fetchone()
    return tenant, principal


def render_owner_defaults(definition: str, defaults: tuple[str, str], **values: str) -> str:
    # The templates already have delimiters. Preserve the escapes from SQLite's quote().
    tenant, principal = defaults
    return definition.format(tenant=tenant[1:-1], principal=principal[1:-1], **values)


def _snapshot_owner_rows(
    connection: sqlite3.Connection, source: str, columns: tuple[str, ...]
) -> None:
    # A unary + removes affinity so the snapshot keeps the original storage classes.
    values = ", ".join(f"+{column} AS {column}" for column in columns)
    connection.execute(f"CREATE TEMP TABLE {_OWNER_SNAPSHOT} AS SELECT {values} FROM {source}")


def add_owner_columns(connection: sqlite3.Connection) -> None:
    """Assign legacy rows to the seeded local identity in the caller's transaction.

    Children, including orphans, take the local tenant, with NULL reserved for
    notes of a present lost-receipts event.
    Keep foreign keys off during the migration and roll back on any error.
    """
    if not connection.in_transaction:
        raise MigrationFailedError("Cannot assign ownership: an active transaction is required")
    if connection.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise MigrationFailedError("Cannot assign ownership: turn foreign keys off before BEGIN")

    table, operation = "installation", "read local identity"
    try:
        identity = connection.execute(
            "SELECT local_tenant_id, local_principal_id FROM main.installation"
        ).fetchone()
        if not identity or not all(identity):
            raise MigrationFailedError("Cannot assign ownership to installation: no local identity")
        parameters = {"tenant": identity[0], "principal": identity[1]}
        tenant_default, principal_default = quote_owner_defaults(connection, tuple(identity))
        table, operation = "database", "list existing tables"
        present = {
            row[0]
            for row in connection.execute("SELECT name FROM main.sqlite_master WHERE type='table'")
        }
        for table in (*_OWNER_ROOT_TABLES, *_OWNER_CHILD_TABLES):
            if table not in present:
                continue
            source = "main." + _quoted_identifier(table)
            operation = "inspect columns"
            old_names = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM pragma_table_xinfo(?, 'main') ORDER BY cid", (table,)
                )
            ]
            nullable = table in ("memory_usage_events", "memory_usage_notes")
            required = "TEXT" if nullable else "TEXT NOT NULL"
            tenant, principal = ":tenant", ":principal"
            if table == "memory_usage_events":
                lost = "target.kind = 'gap' AND target.outcome = 'write_failed'"
                tenant = f"CASE WHEN {lost} THEN NULL ELSE :tenant END"
                principal = f"CASE WHEN {lost} THEN NULL ELSE :principal END"
            if table == "memory_usage_notes" and "memory_usage_events" in present:
                tenant = (
                    "CASE WHEN EXISTS (SELECT 1 FROM main.memory_usage_events AS event "
                    "WHERE event.id = target.event_id AND event.tenant_id IS NULL) "
                    "THEN NULL ELSE :tenant END"
                )
            additions = {
                "tenant_id": (f"{required} DEFAULT {tenant_default} REFERENCES tenant(id)", tenant)
            }
            if table in _OWNER_ROOT_TABLES:
                additions["owner_principal_id"] = (
                    f"{required} DEFAULT {principal_default} REFERENCES principal(id)",
                    principal,
                )
            if table == "workflow_run":
                additions["run_name"] = ("TEXT", "target.run_id")
            for column in additions.keys() & {name.lower() for name in old_names}:
                raise MigrationFailedError(
                    f"Cannot assign ownership to {table}: column {column} already exists"
                )

            operation = "snapshot old rows"
            compared = ("_rowid_", *map(_quoted_identifier, old_names))
            _snapshot_owner_rows(connection, source, compared)
            for column, (definition, _) in additions.items():
                operation = f"add column {column}"
                connection.execute(f"ALTER TABLE {source} ADD COLUMN {column} {definition}")
            operation = "backfill ownership"
            assignments = ", ".join(f"{name} = {value}" for name, (_, value) in additions.items())
            connection.execute(f"UPDATE {source} AS target SET {assignments}", parameters)
            if table == "workflow_run":
                operation = "create run name index"
                connection.execute(
                    "CREATE UNIQUE INDEX main.ux_workflow_run_owner_name "
                    "ON workflow_run (tenant_id, owner_principal_id, run_name)"
                )

            operation = "verify old rows"
            _verify_rebuild_rows(
                connection, table, _OWNER_SNAPSHOT, source, compared, action="assign ownership to"
            )
            operation = "check foreign keys"
            if connection.execute(
                f"PRAGMA main.foreign_key_check({_quoted_identifier(table)})"
            ).fetchone():
                raise MigrationFailedError(
                    f"Cannot assign ownership to {table}: foreign key check failed"
                )
            operation = "verify ownership"
            wrong = " OR ".join(
                f"{name} IS NOT ({value})" for name, (_, value) in additions.items()
            )
            if connection.execute(
                f"SELECT 1 FROM {source} AS target WHERE {wrong} LIMIT 1", parameters
            ).fetchone():
                raise MigrationFailedError(
                    f"Cannot assign ownership to {table}: backfill is incomplete"
                )
            operation = "drop snapshot"
            connection.execute(f"DROP TABLE {_OWNER_SNAPSHOT}")
    except sqlite3.Error as error:
        error_name = getattr(error, "sqlite_errorname", "unknown")
        raise _MigrationSQLiteError(
            f"Cannot assign ownership to {table}: {operation} failed ({error_name})", error
        ) from None


_REBUILD_TABLE = "_cao_rebuild_table"
# The schema SQL is the only metadata that distinguishes AUTOINCREMENT from a rowid alias.
_AUTOINCREMENT_TOKEN = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^]]*\]|(\bAUTOINCREMENT\b)""",
    re.IGNORECASE | re.DOTALL,
)
_Key = tuple[tuple[str, str, int], ...]
_ColumnRules = tuple[str, int, str | None]
_ForeignKey = tuple[tuple[str, ...], str, tuple[str | None, ...], str, str, str]
_VIRTUAL_TABLE_DDL = re.compile(r"^CREATE\s+VIRTUAL\s+TABLE\b", re.IGNORECASE)


def _quoted_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class _RebuildShape:
    columns: dict[str, _ColumnRules]
    rowid: str | None
    foreign_keys: Counter[_ForeignKey]
    autoincrement: bool
    primary_key: _Key
    unique_keys: frozenset[_Key]
    index_terms: dict[str, _Key]


def _rebuild_shape(connection: sqlite3.Connection, table: str, name: str) -> _RebuildShape:
    metadata = connection.execute(
        "SELECT type, sql FROM main.sqlite_master "
        "WHERE type IN ('table', 'view') AND name = ? COLLATE NOCASE",
        (name,),
    ).fetchone()
    if metadata is None:
        raise MigrationFailedError(f"Cannot rebuild {table}: table does not exist in main")
    kind, ddl = metadata
    if kind != "table" or name.lower().startswith("sqlite_"):
        raise MigrationFailedError(f"Cannot rebuild {table}: unsupported {kind} object")
    # Older SQLite versions do not expose shadow-table metadata. Reserve the virtual
    # table's shadow-name prefix so a rebuild cannot replace one of its backing tables.
    possible_virtual_tables = connection.execute(
        "SELECT sql FROM main.sqlite_master WHERE type = 'table' "
        "AND (name = ? COLLATE NOCASE OR instr(lower(?), lower(name) || '_') = 1)",
        (name, name),
    )
    if any(_VIRTUAL_TABLE_DDL.match(sql) for (sql,) in possible_virtual_tables if sql):
        raise MigrationFailedError(
            f"Cannot rebuild {table}: virtual tables and their shadows are unsupported"
        )
    columns: dict[str, _ColumnRules] = {}
    rowid_alias: str | None = None
    for column, declared_type, not_null, default, pk, hidden in connection.execute(
        """SELECT name, type, "notnull", dflt_value, pk, hidden
           FROM pragma_table_xinfo(?, 'main') ORDER BY cid""",
        (name,),
    ):
        if hidden:
            raise MigrationFailedError(f"Cannot rebuild {table}: generated columns are unsupported")
        columns[column] = declared_type, not_null, default
        if pk == 1:
            rowid_alias = column

    references = connection.execute(
        """SELECT id, "table", "from", "to", on_update, on_delete, match
           FROM pragma_foreign_key_list(?, 'main') ORDER BY id, seq""",
        (name,),
    )
    foreign_keys: Counter[_ForeignKey] = Counter()
    for _, reference in groupby(references, key=lambda row: row[0]):
        parts = list(reference)
        _, parent, _, _, on_update, on_delete, match = parts[0]
        if parent.lower() in (table.lower(), name.lower()):
            raise MigrationFailedError(
                f"Cannot rebuild {table}: foreign-key self-reference is unsupported"
            )
        key = (
            tuple(part[2] for part in parts),
            parent,
            tuple(part[3] for part in parts),
            on_update,
            on_delete,
            match,
        )
        foreign_keys[key] += 1

    # A rowid alias appears in table_xinfo without a corresponding primary-key index.
    primary_key: _Key = ((rowid_alias, "ROWID", 0),) if rowid_alias is not None else ()
    unique_keys = set()
    index_terms = {}
    for index, origin in connection.execute(
        "SELECT name, origin FROM pragma_index_list(?, 'main')", (name,)
    ):
        entries = connection.execute(
            """SELECT cid, name, upper(coll), "desc", key
               FROM pragma_index_xinfo(?, 'main') ORDER BY seqno""",
            (index,),
        ).fetchall()
        terms = tuple((column, coll, desc) for _, column, coll, desc, is_key in entries if is_key)
        if any(column is None for column, _, _ in terms):
            raise MigrationFailedError(
                f"Cannot rebuild {table}: expression indexes are unsupported"
            )
        if origin == "pk":
            if all(cid != -1 for cid, *_ in entries):
                raise MigrationFailedError(f"Cannot rebuild {table}: WITHOUT ROWID is unsupported")
            rowid_alias = None
            primary_key = terms
        elif origin == "u":
            unique_keys.add(terms)
        else:
            index_terms[index] = terms
    shadowed = {column.lower() for column in columns}
    rowid = next(
        (alias for alias in ("rowid", "_rowid_", "oid") if alias not in shadowed), rowid_alias
    )
    return _RebuildShape(
        columns,
        rowid,
        foreign_keys,
        any(match[1] for match in _AUTOINCREMENT_TOKEN.finditer(ddl)),
        primary_key,
        frozenset(unique_keys),
        index_terms,
    )


def _rebuild_index_sql(connection: sqlite3.Connection, table: str) -> dict[str, str]:
    return dict(
        connection.execute(
            "SELECT name, sql FROM main.sqlite_master "
            "WHERE tbl_name = ? COLLATE NOCASE AND type = 'index' AND sql IS NOT NULL ORDER BY name",
            (table,),
        )
    )


def _rebuild_sequence(connection: sqlite3.Connection, table: str) -> int | None:
    row = connection.execute(
        "SELECT seq FROM main.sqlite_sequence WHERE name = ? COLLATE NOCASE", (table,)
    ).fetchone()
    return row[0] if row else None


def _verify_rebuild_rows(
    connection: sqlite3.Connection,
    table: str,
    source: str,
    replacement: str,
    columns: tuple[str, ...],
    *,
    action: str = "rebuild",
) -> None:
    counts = connection.execute(
        f"SELECT (SELECT count(*) FROM {source}), (SELECT count(*) FROM {replacement})"
    ).fetchone()
    if counts[0] != counts[1]:
        raise MigrationFailedError(f"Cannot {action} {table}: row count changed")
    # Give each full row a signed count, including duplicate rows. Use binary collation and
    # the storage class so case-insensitive text and numerically equal INTEGER/REAL stay distinct.
    aliases = [f"c{number}" for number in range(len(columns))]
    groups = ", ".join(f"typeof({alias}), {alias} COLLATE BINARY" for alias in aliases)
    values = ", ".join(columns)
    changed = connection.execute(
        f"WITH copies(delta, {', '.join(aliases)}) AS ("
        f"SELECT 1, {values} FROM {source} UNION ALL SELECT -1, {values} FROM {replacement}) "
        f"SELECT 1 FROM copies GROUP BY {groups} HAVING sum(delta) <> 0 LIMIT 1"
    ).fetchone()
    if changed:
        raise MigrationFailedError(f"Cannot {action} {table}: old column content changed")


def rebuild_table(
    connection: sqlite3.Connection,
    table: str,
    definition: str,
    new_columns: Mapping[str, str],
    *,
    parameters: Mapping[str, object] | None = None,
    change_primary_key: bool = False,
    change_columns: Collection[str] = (),
    change_foreign_keys: Collection[tuple[str, ...]] = (),
    change_unique_keys: Collection[tuple[str, ...]] = (),
    index_changes: Mapping[str, str | None] | None = None,
) -> None:
    """Rebuild an ordinary table in the caller's transaction with foreign keys off.

    Backfill existing columns with an UPDATE before calling, in the same transaction.
    The backlog workplace rebuild scopes names by tenant and owner using these values (#775).

    Pass the SQL table definition starting with ``(`` and one SQL expression per new column.
    Expressions may refer to the old row and use named parameters. Explicit indexes are kept
    unless supplied with replacement CREATE INDEX SQL or None in index_changes. Name any inline
    unique keys and foreign keys to change by their ordered source column names, and existing
    columns whose declared type, NOT NULL, or DEFAULT may change in change_columns.
    The caller checks CHECK, column COLLATE, ON CONFLICT, STRICT, and foreign-key deferral
    in the table definition.
    The main and temp schemas must be free of views and triggers.
    Check foreign keys before committing and roll back the transaction if any step fails.
    """
    if not connection.in_transaction:
        raise MigrationFailedError(f"Cannot rebuild {table}: an active transaction is required")
    if not definition.lstrip().startswith("("):
        raise MigrationFailedError(
            f"Cannot rebuild {table}: expected a parenthesized table definition"
        )
    for argument, collection in (
        ("change_columns", change_columns),
        ("change_foreign_keys", change_foreign_keys),
        ("change_unique_keys", change_unique_keys),
    ):
        if isinstance(collection, (str, bytes)):
            raise MigrationFailedError(f"Cannot rebuild {table}: pass a collection for {argument}")
    source = "main." + _quoted_identifier(table)
    replacement = "main." + _quoted_identifier(_REBUILD_TABLE)
    operation = "inspect original"
    try:
        if connection.execute("PRAGMA foreign_keys").fetchone()[0]:
            raise MigrationFailedError(
                f"Cannot rebuild {table}: turn foreign keys off before BEGIN"
            )
        old = _rebuild_shape(connection, table, table)
        if old.rowid is None:
            raise MigrationFailedError(f"Cannot rebuild {table}: all rowid aliases are shadowed")
        dependent = connection.execute(
            "SELECT type FROM main.sqlite_master WHERE type IN ('view', 'trigger') UNION ALL "
            "SELECT type FROM temp.sqlite_master WHERE type IN ('view', 'trigger') LIMIT 1"
        ).fetchone()
        if dependent:
            raise MigrationFailedError(
                f"Cannot rebuild {table}: {dependent[0]} objects are unsupported"
            )
        indexes = _rebuild_index_sql(connection, table)
        high_water = _rebuild_sequence(connection, table) if old.autoincrement else None
        changes = index_changes or {}
        if any(sql is None and name not in indexes for name, sql in changes.items()):
            raise MigrationFailedError(f"Cannot rebuild {table}: unknown index to remove")
        old_unique_columns = {tuple(column for column, _, _ in key) for key in old.unique_keys}
        if set(change_unique_keys) - old_unique_columns:
            raise MigrationFailedError(f"Cannot rebuild {table}: unknown unique key to change")
        preserved_indexes = {name: sql for name, sql in indexes.items() if name not in changes}

        operation = "create replacement"
        connection.execute(f"CREATE TABLE {replacement} {definition}")
        new = _rebuild_shape(connection, table, _REBUILD_TABLE)
        if set(old.columns) - set(new.columns):
            raise MigrationFailedError(
                f"Cannot rebuild {table}: replacement is missing old columns"
            )
        if set(new_columns) != set(new.columns) - set(old.columns):
            raise MigrationFailedError(
                f"Cannot rebuild {table}: supply expressions for exactly the new columns"
            )
        if old.autoincrement and not new.autoincrement:
            raise MigrationFailedError(f"Cannot rebuild {table}: AUTOINCREMENT was removed")
        for column, before in old.columns.items():
            if column in change_columns:
                continue
            for rule, previous, current in zip(
                ("declared type", "NOT NULL", "DEFAULT"), before, new.columns[column]
            ):
                if previous != current:
                    raise MigrationFailedError(
                        f"Cannot rebuild {table}: {rule} changed for column {column}"
                    )
        if any(key[0] not in change_foreign_keys for key in old.foreign_keys - new.foreign_keys):
            raise MigrationFailedError(f"Cannot rebuild {table}: foreign key changed")
        if change_primary_key and not new.primary_key:
            raise MigrationFailedError(
                f"Cannot rebuild {table}: replacement must have a primary key"
            )
        if not change_primary_key and old.primary_key != new.primary_key:
            raise MigrationFailedError(f"Cannot rebuild {table}: primary key changed")
        for key in old.unique_keys - new.unique_keys:
            if tuple(column for column, _, _ in key) not in change_unique_keys:
                raise MigrationFailedError(f"Cannot rebuild {table}: unique key changed")

        old_columns = tuple(map(_quoted_identifier, old.columns))
        destinations = (*old_columns, *map(_quoted_identifier, new_columns))
        values = (*old_columns, *(f"({expression})" for expression in new_columns.values()))
        operation = "copy rows"
        connection.execute(
            f"INSERT OR ABORT INTO {replacement} ({', '.join(destinations)}) "
            f"SELECT {', '.join(values)} FROM {source} ORDER BY {_quoted_identifier(old.rowid)}",
            dict(parameters or {}),
        )
        operation = "verify rows"
        _verify_rebuild_rows(connection, table, source, replacement, old_columns)

        operation = "drop original"
        connection.execute(f"DROP TABLE {source}")
        operation = "rename replacement"
        connection.execute(f"ALTER TABLE {replacement} RENAME TO {_quoted_identifier(table)}")
        operation = "recreate indexes"
        for sql in preserved_indexes.values():
            connection.execute(sql)
        replacements = {name: sql for name, sql in changes.items() if sql is not None}
        for sql in replacements.values():
            if not re.match(r"\s*CREATE\s+(UNIQUE\s+)?INDEX\s+", sql, re.IGNORECASE):
                raise MigrationFailedError(
                    f"Cannot rebuild {table}: expected CREATE INDEX for an index change"
                )
            connection.execute(sql)
        final_indexes = _rebuild_index_sql(connection, table)
        final = _rebuild_shape(connection, table, table)
        if final_indexes.keys() != preserved_indexes.keys() | replacements.keys() or any(
            final_indexes[name] != sql or final.index_terms[name] != old.index_terms[name]
            for name, sql in preserved_indexes.items()
        ):
            raise MigrationFailedError(f"Cannot rebuild {table}: indexes changed")

        if high_water is not None:
            operation = "restore running number"
            current = _rebuild_sequence(connection, table)
            if current is None:
                connection.execute(
                    "INSERT INTO main.sqlite_sequence (name, seq) VALUES (?, ?)",
                    (table, high_water),
                )
            elif current < high_water:
                connection.execute(
                    "UPDATE main.sqlite_sequence SET seq = ? WHERE name = ?", (high_water, table)
                )
            restored = _rebuild_sequence(connection, table)
            if restored is None or restored < high_water:
                raise MigrationFailedError(f"Cannot rebuild {table}: running number decreased")
    except sqlite3.Error as error:
        # SQLite may include computed CHECK or UNIQUE values in its error text.
        error_name = getattr(error, "sqlite_errorname", "unknown")
        raise _MigrationSQLiteError(
            f"Cannot rebuild {table}: {operation} failed ({error_name})", error
        ) from None


_OWNER_KEY = "tenant_id, owner_principal_id"
_OWNER_KEY_COLUMNS = """
    tenant_id TEXT NOT NULL DEFAULT '{tenant}' REFERENCES tenant(id),
    owner_principal_id TEXT NOT NULL DEFAULT '{principal}' REFERENCES principal(id)
"""
# Legacy SQLite TEXT PRIMARY KEY columns can contain NULL. The copied name can too.
BACKLOG_WORKPLACES_OWNER_DDL = f"""CREATE TABLE IF NOT EXISTS backlog_workplaces (
    slug TEXT PRIMARY KEY, root TEXT NOT NULL, root_device INTEGER NOT NULL,
    root_inode INTEGER NOT NULL, created_by TEXT NOT NULL, created_at INTEGER NOT NULL,
    input_revision INTEGER NOT NULL DEFAULT 0, refresh_id TEXT, computed_at INTEGER,
    duration_ms INTEGER, heartbeat_at INTEGER,
    {_OWNER_KEY_COLUMNS},
    name TEXT, UNIQUE (tenant_id, owner_principal_id, name),
    CHECK (name IS NOT NULL OR slug IS NULL)
)"""
_MEMORY_MENTIONS_OWNER_DDL = f"""CREATE TABLE IF NOT EXISTS memory_mentions (
    scope TEXT NOT NULL, scope_id TEXT NOT NULL, key TEXT NOT NULL, entity_id TEXT NOT NULL,
    origin TEXT NOT NULL, status TEXT NOT NULL, {_OWNER_KEY_COLUMNS},
    PRIMARY KEY ({_OWNER_KEY}, scope, scope_id, key, entity_id)
)"""
_MEMORY_LENGTH_CHECK = (
    "CONSTRAINT ck_related_keys_length CHECK (related_keys IS NULL OR length(related_keys) < 1024)"
)
_OWNER_KEY_DEFINITIONS = {
    "workflow_index": f"""(
        name TEXT, source_path TEXT NOT NULL, mode TEXT NOT NULL, step_count INTEGER,
        description TEXT NOT NULL DEFAULT '', indexed_at TEXT NOT NULL, format_version INTEGER,
        {_OWNER_KEY_COLUMNS}, PRIMARY KEY ({_OWNER_KEY}, name)
    )""",
    "flows": f"""(
        name VARCHAR NOT NULL, file_path VARCHAR NOT NULL, schedule VARCHAR NOT NULL,
        agent_profile VARCHAR NOT NULL, provider VARCHAR NOT NULL, script VARCHAR, last_run DATETIME,
        next_run DATETIME, enabled BOOLEAN, {_OWNER_KEY_COLUMNS}, PRIMARY KEY ({_OWNER_KEY}, name)
    )""",
    "project_aliases": f"""(
        alias VARCHAR NOT NULL, project_id VARCHAR NOT NULL, kind VARCHAR NOT NULL,
        created_at DATETIME, {_OWNER_KEY_COLUMNS}, PRIMARY KEY ({_OWNER_KEY}, alias)
    )""",
    "idempotency_keys": f"""(
        "key" VARCHAR NOT NULL, terminal_id VARCHAR NOT NULL, request_fingerprint VARCHAR NOT NULL,
        created_at DATETIME, {_OWNER_KEY_COLUMNS}, PRIMARY KEY ({_OWNER_KEY}, "key")
    )""",
    "session_incarnations": f"""(
        session_name VARCHAR NOT NULL, incarnation_id VARCHAR NOT NULL, {_OWNER_KEY_COLUMNS},
        physical_name TEXT NOT NULL, PRIMARY KEY ({_OWNER_KEY}, session_name)
    )""",
    "workflow_plan_approval": f"""(
        plan_id TEXT, approved_at TEXT NOT NULL, approved_by TEXT NOT NULL, {_OWNER_KEY_COLUMNS},
        approver_principal_id TEXT REFERENCES principal(id), PRIMARY KEY ({_OWNER_KEY}, plan_id)
    )""",
    "workflow_plan_request": f"""(
        plan_id TEXT, workflow_name TEXT NOT NULL, first_requested_at TEXT NOT NULL,
        last_requested_at TEXT NOT NULL, {_OWNER_KEY_COLUMNS}, PRIMARY KEY ({_OWNER_KEY}, plan_id)
    )""",
    "memory_metadata": f"""(
        id VARCHAR NOT NULL, "key" VARCHAR NOT NULL, memory_type VARCHAR NOT NULL,
        scope VARCHAR NOT NULL, scope_id VARCHAR, source_kind VARCHAR DEFAULT 'native' NOT NULL,
        file_path VARCHAR NOT NULL, tags VARCHAR NOT NULL, source_provider VARCHAR,
        source_terminal_id VARCHAR, token_estimate INTEGER, created_at DATETIME, updated_at DATETIME,
        access_count INTEGER DEFAULT '0' NOT NULL, last_accessed_at DATETIME,
        last_compiled_at DATETIME, related_keys TEXT, {_OWNER_KEY_COLUMNS}, PRIMARY KEY (id),
        CONSTRAINT uq_memory_key_scope UNIQUE ({_OWNER_KEY}, "key", scope, scope_id, source_kind)
        {{length_check}}
    )""",
    "memory_mentions": _MEMORY_MENTIONS_OWNER_DDL[_MEMORY_MENTIONS_OWNER_DDL.index("(") :],
    "memory_relationships": f"""(
        id VARCHAR NOT NULL, scope VARCHAR NOT NULL, scope_id VARCHAR NOT NULL,
        source_key VARCHAR NOT NULL, target_key VARCHAR NOT NULL, type VARCHAR NOT NULL,
        origin VARCHAR NOT NULL, status VARCHAR NOT NULL, confidence FLOAT, rank INTEGER,
        attributes_json TEXT, source_updated_at DATETIME, created_at DATETIME, updated_at DATETIME,
        {_OWNER_KEY_COLUMNS}, PRIMARY KEY (id),
        CONSTRAINT uq_memory_rel UNIQUE ({_OWNER_KEY}, scope, scope_id, source_key, target_key, type, origin),
        CONSTRAINT ck_memory_rel_confidence_range CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
        CONSTRAINT ck_memory_rel_attributes_size CHECK (attributes_json IS NULL OR length(attributes_json) <= 2048)
    )""",
    "needs_you_record": f"""(
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, subject_id TEXT NOT NULL,
        launch_id INTEGER NULL, raised_at TEXT NOT NULL, closed_at TEXT NULL, outcome TEXT NULL,
        closed_via TEXT NULL, closed_by TEXT NULL, {_OWNER_KEY_COLUMNS},
        CHECK ((closed_at IS NULL) = (outcome IS NULL)),
        CHECK (closed_at IS NOT NULL OR (closed_via IS NULL AND closed_by IS NULL))
    )""",
    "backlog_workplaces": BACKLOG_WORKPLACES_OWNER_DDL[BACKLOG_WORKPLACES_OWNER_DDL.index("(") :],
}
_OWNER_KEY_EXTRAS = {
    "session_incarnations": {"physical_name": "session_name"},
    "workflow_plan_approval": {"approver_principal_id": "NULL"},
    "backlog_workplaces": {"name": "slug"},
}
_MEMORY_RELATIONSHIP_KEY = ("scope", "scope_id", "source_key", "target_key", "type", "origin")


def owned_memory_mentions_ddl(connection: sqlite3.Connection) -> str:
    defaults = quote_owner_defaults(connection, local_owner(connection))
    return render_owner_defaults(_MEMORY_MENTIONS_OWNER_DDL, defaults)


_FKViolation = tuple[str, int | None, str, tuple[tuple[str, str | None], ...]]


def _foreign_key_violations(connection: sqlite3.Connection) -> Counter[_FKViolation]:
    """Identify violations by row and column mapping. ALTER can renumber FK IDs."""
    result: Counter[_FKViolation] = Counter()
    mappings: dict[str, dict[int, tuple[tuple[str, str | None], ...]]] = {}
    for table, rowid, parent, constraint in connection.execute("PRAGMA main.foreign_key_check"):
        if table not in mappings:
            columns = connection.execute(
                """SELECT id, "from", "to" FROM pragma_foreign_key_list(?, 'main') ORDER BY id, seq""",
                (table,),
            ).fetchall()
            mappings[table] = {
                number: tuple((source, target) for _, source, target in entries)
                for number, entries in groupby(columns, key=lambda row: row[0])
            }
        result[table, rowid, parent, mappings[table][constraint]] += 1
    return result


def _check_new_foreign_key_violations(
    connection: sqlite3.Connection, before: Counter[_FKViolation], action: str
) -> None:
    added = _foreign_key_violations(connection) - before
    if added:
        table = next(iter(added))[0]
        raise MigrationFailedError(f"Cannot {action}: foreign key check failed in {table}")


def rebuild_owner_keys(connection: sqlite3.Connection) -> None:
    """Scope legacy names to the local identity using the migration's transaction.

    Update the workplace INSERT in services/backlog/refresh.py when schema
    version 2 activates this rebuild (#775).
    """
    if not connection.in_transaction:
        raise MigrationFailedError("Cannot rebuild owner keys: an active transaction is required")
    if connection.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise MigrationFailedError("Cannot rebuild owner keys: turn foreign keys off before BEGIN")

    table, operation = "installation", "read local identity"
    try:
        identity = connection.execute(
            "SELECT local_tenant_id, local_principal_id FROM main.installation"
        ).fetchone()
        if not identity or not all(identity):
            raise MigrationFailedError("Cannot rebuild owner keys: no local identity")
        parameters = {"tenant": identity[0], "principal": identity[1]}
        defaults = quote_owner_defaults(connection, tuple(identity))
        definitions = dict(
            connection.execute("SELECT name, sql FROM main.sqlite_master WHERE type = 'table'")
        )
        operation = "list existing foreign key violations"
        old_violations = _foreign_key_violations(connection)
        for table, definition in _OWNER_KEY_DEFINITIONS.items():
            if table not in definitions:
                continue
            operation = "inspect columns"
            source = "main." + _quoted_identifier(table)
            extras = _OWNER_KEY_EXTRAS.get(table, {})
            new_columns = {"tenant_id": ":tenant", "owner_principal_id": ":principal", **extras}
            old_columns = {
                row[0].lower()
                for row in connection.execute(
                    "SELECT name FROM pragma_table_xinfo(?, 'main')", (table,)
                )
            }
            already_present = (
                new_columns.keys() - {"tenant_id"}
                if table == "backlog_workplaces"
                else new_columns.keys()
            ) & old_columns
            if already_present:
                names = ", ".join(sorted(already_present))
                raise MigrationFailedError(
                    f"Cannot rebuild {table}: new columns already exist ({names})"
                )

            change_columns: tuple[str, ...] = ()
            change_unique: tuple[tuple[str, ...], ...] = ()
            indexes: dict[str, str | None] = {}
            check = ""
            if table == "memory_metadata":
                check = (
                    ", " + _MEMORY_LENGTH_CHECK
                    if "ck_related_keys_length" in definitions[table]
                    else ""
                )
                change_columns = ("access_count",)
                change_unique = (("key", "scope", "scope_id", "source_kind"),)
                operation = "check NULL-scope note keys"
                duplicates = connection.execute(
                    """SELECT 1 FROM main.memory_metadata WHERE scope_id IS NULL
                       GROUP BY "key", scope, source_kind HAVING count(*) > 1 LIMIT 1"""
                ).fetchone()
                null_index = "uq_memory_key_scope_null"
                if duplicates:
                    logger.warning("Missing %s; run cao memory repair --apply", null_index)
                    if null_index in _rebuild_index_sql(connection, table):
                        indexes[null_index] = None
                else:
                    indexes[null_index] = (
                        f"CREATE UNIQUE INDEX main.{null_index} ON memory_metadata "
                        f'({_OWNER_KEY}, "key", scope, source_kind) WHERE scope_id IS NULL'
                    )
            elif table == "memory_relationships":
                change_unique = (_MEMORY_RELATIONSHIP_KEY,)
                indexes["uq_memory_rel"] = (
                    "CREATE UNIQUE INDEX main.uq_memory_rel ON memory_relationships "
                    f"({_OWNER_KEY}, {', '.join(_MEMORY_RELATIONSHIP_KEY)})"
                )
            elif table == "session_incarnations":
                indexes["ux_session_incarnations_physical_name"] = (
                    "CREATE UNIQUE INDEX main.ux_session_incarnations_physical_name "
                    "ON session_incarnations (physical_name)"
                )
            elif table == "needs_you_record":
                indexes["uq_needs_you_record_open"] = (
                    "CREATE UNIQUE INDEX main.uq_needs_you_record_open ON needs_you_record "
                    f"({_OWNER_KEY}, kind, subject_id) WHERE closed_at IS NULL"
                )
            elif table == "backlog_workplaces":
                operation = "backfill existing ownership"
                connection.execute(
                    f"UPDATE {source} SET tenant_id = :tenant, owner_id = :principal", parameters
                )
                operation = "rename owner_id"
                connection.execute(
                    f"ALTER TABLE {source} RENAME COLUMN owner_id TO owner_principal_id"
                )
                new_columns = extras
                change_columns = ("tenant_id", "owner_principal_id")

            operation = "rebuild"
            rebuild_table(
                connection,
                table,
                render_owner_defaults(definition, defaults, length_check=check),
                new_columns,
                parameters=parameters,
                change_primary_key=table
                not in (
                    "memory_metadata",
                    "memory_relationships",
                    "needs_you_record",
                    "backlog_workplaces",
                ),
                change_columns=change_columns,
                change_unique_keys=change_unique,
                index_changes=indexes,
            )
            operation = "verify ownership"
            expected = {
                "tenant_id": ":tenant",
                "owner_principal_id": ":principal",
                **extras,
            }
            wrong = " OR ".join(f"{name} IS NOT ({value})" for name, value in expected.items())
            if connection.execute(
                f"SELECT 1 FROM {source} WHERE {wrong} LIMIT 1", parameters
            ).fetchone():
                raise MigrationFailedError(f"Cannot rebuild {table}: backfill is incomplete")

        operation = "check foreign keys"
        _check_new_foreign_key_violations(connection, old_violations, "rebuild owner keys")
    except sqlite3.Error as error:
        error_name = getattr(error, "sqlite_errorname", "unknown")
        raise _MigrationSQLiteError(
            f"Cannot rebuild {table}: {operation} failed ({error_name})", error
        ) from None


_JOURNAL_TASK_ROOT_TABLES = ("cao_events", "tasks")
_TASK_CHILD_TABLES = ("task_assignment_acceptances", "task_baselines", "task_events")
BACKLOG_CHILD_TENANT_TABLES = (
    "backlog_acceptances",
    "backlog_attempts",
    "backlog_conductors",
    "backlog_dependencies",
    "backlog_github_facts",
    "backlog_group_approvals",
    "backlog_history",
    "backlog_holds",
    "backlog_projection",
    "backlog_request_outcomes",
    "backlog_requests",
    "backlog_sources",
    "backlog_wake_episodes",
    "backlog_wake_items",
    "backlog_wake_workplace",
    "backlog_wakes",
)


def backfill_journal_task_backlog_ownership(connection: sqlite3.Connection) -> None:
    """Assign legacy journal, task and backlog rows in the caller's transaction.

    Installation-wide journal rows stay unowned. Backlog ownership comes from
    the workplace, and unlinked rows fall back to the local tenant.
    """
    if not connection.in_transaction:
        raise MigrationFailedError("Cannot backfill ownership: an active transaction is required")
    if connection.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise MigrationFailedError("Cannot backfill ownership: turn foreign keys off before BEGIN")

    table, operation = "installation", "read local identity"
    try:
        identity = connection.execute(
            "SELECT local_tenant_id, local_principal_id FROM main.installation"
        ).fetchone()
        if not identity or not all(identity):
            raise MigrationFailedError("Cannot backfill ownership: no local identity")
        parameters = {"tenant": identity[0], "principal": identity[1]}
        tenant_default, _ = quote_owner_defaults(connection, tuple(identity))
        tenant_column = _CHILD_TENANT_COLUMN.format(tenant=tenant_default)
        table, operation = "database", "list existing tables"
        present = {
            row[0]
            for row in connection.execute("SELECT name FROM main.sqlite_master WHERE type='table'")
        }
        operation = "list existing foreign key violations"
        old_violations = _foreign_key_violations(connection)
        for table in (
            *_JOURNAL_TASK_ROOT_TABLES,
            *_TASK_CHILD_TABLES,
            "backlog_items",
            *BACKLOG_CHILD_TENANT_TABLES,
        ):
            if table not in present:
                continue
            source = "main." + _quoted_identifier(table)
            operation = "inspect columns"
            root = table in _JOURNAL_TASK_ROOT_TABLES
            add_tenant = not root and table != "backlog_items"
            new_name = "owner_principal_id" if root else "tenant_id"
            old_names = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM pragma_table_xinfo(?, 'main') ORDER BY cid", (table,)
                )
            ]
            if (root or add_tenant) and new_name in {name.lower() for name in old_names}:
                raise MigrationFailedError(f"Cannot backfill {table}: {new_name} already exists")

            operation = "snapshot old rows"
            replaced = {"tenant_id", "owner_id"} if root else {"tenant_id"}
            compared = (
                "_rowid_",
                *(_quoted_identifier(name) for name in old_names if name not in replaced),
            )
            _snapshot_owner_rows(connection, source, compared)
            if root:
                operation = "rename owner_id"
                connection.execute(
                    f"ALTER TABLE {source} RENAME COLUMN owner_id TO owner_principal_id"
                )
            elif add_tenant:
                operation = "add tenant_id"
                connection.execute(f"ALTER TABLE {source} ADD COLUMN tenant_id {tenant_column}")

            tenant, owner = ":tenant", ":principal"
            if table == "cao_events":
                installation_event = "target.kind IN ('store.gap', 'store.pruned')"
                tenant = f"CASE WHEN {installation_event} THEN NULL ELSE :tenant END"
                owner = f"CASE WHEN {installation_event} THEN NULL ELSE :principal END"
            elif not root and table not in _TASK_CHILD_TABLES and "backlog_workplaces" in present:
                tenant = (
                    "COALESCE((SELECT parent.tenant_id FROM main.backlog_workplaces AS parent "
                    "WHERE parent.slug=target.workplace), :tenant)"
                )

            changes = {"tenant_id": tenant}
            if root:
                changes["owner_principal_id"] = owner
            operation = "backfill ownership"
            assignments = ", ".join(f"{column} = {value}" for column, value in changes.items())
            connection.execute(f"UPDATE {source} AS target SET {assignments}", parameters)
            operation = "verify ownership"
            wrong = " OR ".join(
                f"target.{column} IS NOT ({value})" for column, value in changes.items()
            )
            if connection.execute(
                f"SELECT 1 FROM {source} AS target WHERE {wrong} LIMIT 1", parameters
            ).fetchone():
                raise MigrationFailedError(f"Cannot backfill {table}: backfill is incomplete")
            operation = "verify old rows"
            _verify_rebuild_rows(
                connection, table, _OWNER_SNAPSHOT, source, compared, action="backfill"
            )
            operation = "drop snapshot"
            connection.execute(f"DROP TABLE {_OWNER_SNAPSHOT}")

        operation = "check foreign keys"
        _check_new_foreign_key_violations(connection, old_violations, "backfill ownership")
    except sqlite3.Error as error:
        error_name = getattr(error, "sqlite_errorname", "unknown")
        raise _MigrationSQLiteError(
            f"Cannot backfill {table}: {operation} failed ({error_name})", error
        ) from None


def _writer_version() -> str:
    try:
        return version("cli-agent-orchestrator")
    except PackageNotFoundError:
        return "unknown"


def _exception_causes(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def _sqlite_cause(error: BaseException) -> sqlite3.DatabaseError | None:
    for current in _exception_causes(error):
        if isinstance(current, sqlite3.DatabaseError):
            return current
        if isinstance(current, StatementError) and isinstance(current.orig, sqlite3.DatabaseError):
            return current.orig
    return None


def _reported_failure(error: Exception) -> tuple[str, BaseException | None]:
    # A legacy step can wrap SQLAlchemy's statement and bound parameters.
    for current in _exception_causes(error):
        if isinstance(current, StatementError):
            original = current.orig
            detail = str(original) if original is not None else type(current).__name__
            if isinstance(error, LegacyMigratorError) and error.step:
                detail = f"{error.step}: {detail}"
            return detail, original
    return str(error), error


# A new connection can clear a WAL locking race (PROTOCOL) or stale schema (SCHEMA).
# Plain ABORT can be an application-requested cancellation. Restarting need not clear it.
_RETRYABLE_UPGRADE_CODES = frozenset(
    {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_NOMEM,
        sqlite3.SQLITE_INTERRUPT,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_PROTOCOL,
        sqlite3.SQLITE_SCHEMA,
    }
)


_UPGRADE_RETRY_ADVICE = {
    sqlite3.SQLITE_BUSY: "stop other database writers before retrying",
    sqlite3.SQLITE_LOCKED: "stop other database writers before retrying",
    sqlite3.SQLITE_FULL: "SQLite ran out of space, free space and retry",
    sqlite3.SQLITE_NOMEM: "free memory and retry",
    sqlite3.SQLITE_PERM: "correct the database and directory permissions before retrying",
    sqlite3.SQLITE_READONLY: "make the database writable before retrying",
    sqlite3.SQLITE_CANTOPEN: "check access to the database and SQLite's temporary directory before retrying",
}


def _numbered_upgrade_retry(
    error: Exception, path: Path, reported_detail: str, *, redacted: bool
) -> SchemaRetryableError | None:
    detail: str | None
    diagnostic = error if isinstance(error, _MigrationSQLiteError) else _sqlite_cause(error)
    if isinstance(error, MemoryError) or isinstance(error.__cause__, MemoryError):
        # Python translates SQLite's out-of-memory error to MemoryError without a code.
        code, detail = sqlite3.SQLITE_NOMEM, "MemoryError"
    else:
        code = getattr(diagnostic, "sqlite_errorcode", 0) & 0xFF
        detail = (
            str(error)
            if isinstance(error, _MigrationSQLiteError)
            else getattr(diagnostic, "sqlite_errorname", None)
        )
    if code not in _RETRYABLE_UPGRADE_CODES:
        return None

    advice = _UPGRADE_RETRY_ADVICE.get(code, "retry when SQLite is available")
    diagnostic_text = f" ({detail})" if detail else ""
    message = (
        f"Cannot migrate CAO schema in {path}{diagnostic_text}; {advice} (see docs/updating.md)"
    )
    if isinstance(error, LegacyMigratorError):
        message += f"; legacy step: {reported_detail}"
    elif redacted:
        message += f"; {reported_detail}"
    return SchemaRetryableError(message)


@contextmanager
def _migration_lock(path: Path) -> Iterator[int]:
    lock = path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + SCHEMA_MIGRATE_LOCK_TIMEOUT_S
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    holder = os.read(descriptor, 128).decode("ascii", errors="replace").strip()
                    raise MigrationLockTimeout(
                        f"Another CAO process ({holder or 'holder unknown'}) is upgrading "
                        f"the database under schema lock {lock}; retry when it finishes"
                    ) from error
                time.sleep(0.05)
        _lock_phase(descriptor, "checking")
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _migration_lock_holder(path: Path) -> Iterator[str | None]:
    lock = path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        yield None
        return
    except OSError as error:
        raise SchemaRetryableError(f"Cannot check schema migration lock {lock}: {error}") from error
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                os.lseek(descriptor, 0, os.SEEK_SET)
                holder = os.read(descriptor, 128).decode("ascii", errors="replace").strip()
            except OSError as error:
                raise SchemaRetryableError(
                    f"Cannot read schema migration lock {lock}: {error}"
                ) from error
            yield holder or "holder unknown"
            return
        except OSError as error:
            raise SchemaRetryableError(
                f"Cannot check schema migration lock {lock}: {error}"
            ) from error
        yield None
    finally:
        os.close(descriptor)


def _lock_phase(descriptor: int, phase: str) -> None:
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.write(descriptor, f"pid {os.getpid()}, phase {phase}".encode("ascii"))
    os.ftruncate(descriptor, os.lseek(descriptor, 0, os.SEEK_CUR))


def _verify_manifest(connection: sqlite3.Connection) -> None:
    problems = []
    for table, (columns, indexes) in SCHEMA_MANIFEST_V1.items():
        if (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            is None
        ):
            problems.append(table)
            continue
        existing = {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
        problems.extend(f"{table}.{column}" for column in columns if column not in existing)
        unique = {row[1] for row in connection.execute(f'PRAGMA index_list("{table}")') if row[2]}
        for name in indexes:
            if name not in unique:
                if name in TOLERATED_UNIQUE_INDEXES:
                    logger.warning("Missing %s; run cao memory repair --apply", name)
                else:
                    problems.append(f"{table}.{name}")
        for name in NONUNIQUE_INDEXES_V1.get(table, ()):
            if name not in {row[1] for row in connection.execute(f'PRAGMA index_list("{table}")')}:
                logger.warning("Missing non-unique index %s; queries may scan", name)
    if problems:
        raise ValueError("Missing schema: " + ", ".join(problems))


def _baseline_retry_advice(backup_path: str | None) -> str:
    if backup_path is None:
        return "retry first"
    try:
        stamp = datetime.strptime(Path(backup_path).stem.rsplit(".", 1)[-1], _BACKUP_TIMESTAMP)
    except ValueError:
        return "retry first; the backup lacks everything written after it"
    return f"retry first; the backup is from {stamp:%Y-%m-%d %H:%M:%S} UTC and lacks everything written after it"


def _sqlite_temp_directory() -> Path:
    candidates = (
        os.getenv("SQLITE_TMPDIR"),
        os.getenv("TMPDIR"),
        "/var/tmp",
        "/usr/tmp",
        "/tmp",
        ".",
    )
    for candidate in candidates:
        try:
            if candidate and Path(candidate).is_dir() and os.access(candidate, os.W_OK | os.X_OK):
                return Path(candidate).resolve()
        except OSError:
            continue
    raise SchemaBackupError("No usable SQLite temporary directory. Set SQLITE_TMPDIR and retry.")


def _check_ownership_space(
    connection: sqlite3.Connection,
    path: Path,
    *,
    backup_space_paid: Mapping[int, int] | None = None,
) -> None:
    size = (
        connection.execute("PRAGMA page_count").fetchone()[0]
        * connection.execute("PRAGMA page_size").fetchone()[0]
    )
    temporary = _sqlite_temp_directory()
    backup_dir = path.parent / "backups"
    if backup_dir.is_symlink() or not backup_dir.is_dir():
        backup_dir = path.parent
    shared_temp = path.parent.stat().st_dev == temporary.stat().st_dev
    requirements = [(path.parent, 5 if shared_temp else 2), (backup_dir, 1)]
    if not shared_temp:
        requirements.append((temporary, 4))
    volumes: dict[int, tuple[Path, int]] = {}
    for directory, multiplier in requirements:
        device = directory.stat().st_dev
        volume, total = volumes.get(device, (directory, 0))
        volumes[device] = (volume, total + multiplier * size)
    for device, (directory, total) in volumes.items():
        needed = max(0, total - (backup_space_paid or {}).get(device, 0))
        if shutil.disk_usage(directory).free < needed:
            raise SchemaBackupError(
                f"Insufficient free space for schema version 2 in {directory}. "
                f"Need {needed} bytes free. Free space there and retry."
            )


def _backup_is_readable(path: str) -> bool:
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as copy:
            return bool(copy.execute("PRAGMA quick_check").fetchone() == ("ok",))
    except (OSError, sqlite3.Error):
        return False


def backup_staging_paths(path: Path) -> tuple[Path, ...]:
    directory = path.parent / "backups"
    return tuple(
        directory / (path.name + ".partial" + suffix) for suffix in ("", "-journal", "-wal", "-shm")
    )


def _discard_staged_backup(path: Path) -> None:
    staged = backup_staging_paths(path)
    if staged[0].parent.is_symlink():
        return
    try:
        for file in staged:
            file.unlink(missing_ok=True)
    except OSError as error:
        raise SchemaBackupError(f"Cannot remove interrupted backup of {path}: {error}") from error


def _backup(
    source: sqlite3.Connection,
    path: Path,
    from_version: int,
    *,
    check_space: bool = True,
    backup_space_paid: dict[int, int] | None = None,
) -> Path:
    backup_dir = path.parent / "backups"
    destination = backup_dir / (
        f"{path.stem}.v{from_version}-to-v{HEAD}."
        f"{datetime.now(timezone.utc):{_BACKUP_TIMESTAMP}}.db"
    )
    partial = backup_staging_paths(path)[0]
    try:
        size = path.stat().st_size
        if check_space and shutil.disk_usage(path.parent).free < 2 * size:
            raise SchemaBackupError(
                f"Insufficient free space for schema backup of {path}: need at least "
                f"{2 * size} bytes; clear space, including old backups in {backup_dir}, and retry"
            )
        if backup_dir.is_symlink():
            raise SchemaBackupError(
                f"Backup directory is a symbolic link: {backup_dir}. "
                "Replace the link with a real folder, then start again."
            )
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(backup_dir, 0o700)
        descriptor = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        try:
            with closing(sqlite3.connect(partial)) as copy:
                with copy:
                    source.backup(copy)
                    if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise SchemaBackupError(
                            f"Source database {path} failed backup integrity check; "
                            "restore a known-good copy or recover with sqlite3 .recover "
                            "(see docs/updating.md)"
                        )
            if destination.exists() or destination.is_symlink():
                raise SchemaBackupError(f"Schema backup already exists at {destination}")
            partial.rename(destination)
            if backup_space_paid is not None:
                allocation = destination.stat()
                backup_space_paid[allocation.st_dev] = allocation.st_blocks * 512
            # Persist the published name and the backup directory if it was just created.
            for directory in (backup_dir, path.parent):
                try:
                    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                except OSError as error:
                    if error.errno not in (
                        errno.EINVAL,
                        errno.ENOTSUP,
                        errno.EOPNOTSUPP,
                        errno.EACCES,
                        errno.EPERM,
                    ):
                        raise
                    logger.warning(
                        "Cannot sync directory %s for schema backup: %s", directory, error
                    )
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return destination
    except (OSError, sqlite3.Error) as error:
        raise SchemaBackupError(f"Cannot back up database before upgrade: {error}") from error


def _check_server() -> None:
    lock_path = server_lock.SERVER_LOCK_FILE
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error:
            holder = server_lock.read_holder(lock_path)
            detail = f" (held by pid {holder.pid}, version {holder.version})" if holder else ""
            raise ServerRunningError(f"restart cao-server to finish the upgrade{detail}") from error
    finally:
        os.close(descriptor)


def _change_counter(path: Path) -> int:
    with path.open("rb") as database_file:
        database_file.seek(24)
        return int.from_bytes(database_file.read(4), "big")


def _check_record_rows(rows: list[tuple]) -> int:
    known = {step.version: step for step in MIGRATIONS}
    for step_version, name, state, writer, backup_path in rows:
        if step_version not in known or step_version > HEAD or name != known[step_version].name:
            raise SchemaTooNewError(
                f"Schema version {step_version} written by CAO {writer} exceeds or is unknown "
                f"to this binary (HEAD {HEAD}); upgrade CAO, or restore the backup made "
                f"before that upgrade ({backup_path or 'no recorded backup'}); see docs/updating.md"
            )
        if state == "started" and not known[step_version].rerunnable:
            raise MigrationInterruptedError(
                f"Migration {step_version} was interrupted; restore "
                f"{backup_path or 'a known-good backup'} (see docs/updating.md)"
            )
    applied = max((row[0] for row in rows if row[2] == "applied"), default=0)
    if any(
        step not in {row[0] for row in rows if row[2] == "applied"}
        for step in range(1, applied + 1)
    ):
        raise SchemaHistoryGapError(
            "Unknown gap in schema history; restore a matching backup (see docs/updating.md)"
        )
    return applied


def _migration_skip_active() -> bool:
    return _RUNNING_SCHEMA_MIGRATION.get() and _MIGRATION_ACTIVE == (
        os.getpid(),
        threading.get_ident(),
    )


def require_writable(connection: sqlite3.Connection, path: Path) -> int:
    try:
        applied = _require_writable(connection, path)
        if applied >= OWNERSHIP.version and OWNERSHIP in MIGRATIONS:
            connection.execute("PRAGMA foreign_keys = ON")
            if not connection.execute("PRAGMA foreign_keys").fetchone()[0]:
                raise MigrationFailedError(
                    "Cannot enable SQLite foreign keys on a runtime connection"
                )
        return applied
    except sqlite3.DatabaseError as error:
        raise _schema_read_error(error, path) from error


def _require_writable(connection: sqlite3.Connection, path: Path) -> int:
    if _migration_skip_active():
        return 0
    record = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (RECORD_TABLE,)
    ).fetchone()
    if record is None:
        return 0
    rows = connection.execute(
        "SELECT version, name, state, cao_version, backup_path "
        "FROM cao_schema_migrations ORDER BY version"
    ).fetchall()
    try:
        return _check_record_rows(rows)
    except SchemaError as error:
        if isinstance(error, MigrationInterruptedError):
            with _migration_lock_holder(path) as holder:
                if holder is not None:
                    nonrerunnable = {step.version for step in MIGRATIONS if not step.rerunnable}
                    version = next(
                        row[0] for row in rows if row[2] == "started" and row[0] in nonrerunnable
                    )
                    raise MigrationInterruptedError(
                        f"{path}: migration {version} in progress ({holder}); "
                        "retry when it finishes"
                    ) from error
                rows = connection.execute(
                    "SELECT version, name, state, cao_version, backup_path "
                    "FROM cao_schema_migrations ORDER BY version"
                ).fetchall()
                try:
                    return _check_record_rows(rows)
                except SchemaError as updated_error:
                    error = updated_error
        if isinstance(error, SchemaTooNewError) and not isinstance(error, SchemaHistoryGapError):
            recorded = max((row[0] for row in rows), default=0)
            writer = next((row[3] for row in rows if row[0] == recorded), "unknown")
            raise SchemaTooNewError(
                f"{path}: schema version {recorded} written by CAO {writer} is unknown "
                "to this process; restart this process with the installed CAO "
                "(upgrade CAO if necessary); see docs/updating.md"
            ) from error
        raise type(error)(f"{path}: {error}") from error


def require_writable_path(path: Path | None = None) -> int:
    if _migration_skip_active():
        return 0
    path = Path(path if path is not None else constants.DATABASE_FILE)
    if not path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)) as connection:
            return require_writable(connection, path)
    except sqlite3.DatabaseError as error:
        raise _schema_read_error(error, path) from error


def has_column(connection: sqlite3.Connection, table: str, column: str) -> bool:
    """Check the table on the writing connection, including during the old upgrade chain."""
    return (
        connection.execute(
            "SELECT 1 FROM pragma_table_info(?, 'main') WHERE name=?", (table, column)
        ).fetchone()
        is not None
    )


def has_table(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def applied_schema_version(connection: sqlite3.Connection) -> int:
    if has_table(connection, RECORD_TABLE):
        rows = connection.execute(
            "SELECT version, name, state, cao_version, backup_path "
            "FROM main.cao_schema_migrations ORDER BY version"
        ).fetchall()
        if not rows and HEAD >= 2:
            raise sqlite3.DatabaseError(
                "Cannot read applied schema version: empty migration history"
            )
        if any(row[2] not in ("started", "applied") for row in rows):
            raise sqlite3.DatabaseError(
                "Cannot read applied schema version: invalid migration state"
            )
        applied = _check_record_rows(rows)
    else:
        applied = 1  # Legacy and scratch databases may have no migration history.
    if applied < 2 and has_table(connection, "installation"):
        raise sqlite3.DatabaseError("Cannot read applied schema version for an owned database")
    return applied


@contextmanager
def late_table_version(connection: sqlite3.Connection, table: str) -> Iterator[int | None]:
    """Yield the applied version for a missing table, holding it stable through creation."""
    if has_table(connection, table):
        yield None
    elif HEAD < 2 or connection.in_transaction:
        yield applied_schema_version(connection)
    else:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            yield applied_schema_version(connection)


def local_owner(connection: sqlite3.Connection) -> tuple[str, str]:
    row = connection.execute(
        "SELECT local_tenant_id, local_principal_id FROM main.installation WHERE mode='local'"
    ).fetchone()
    if not row or not all(row):
        raise sqlite3.IntegrityError("Local ownership requires a local installation identity")
    return row[0], row[1]


def legacy_public_row(row: sqlite3.Row, fields: list[str]) -> dict:
    """Keep the legacy response fields and hide the stored local identity."""
    keys = row.keys()
    public = {key: row[key] if key in keys else None for key in fields}
    if "owner_principal_id" in keys:
        public["tenant_id"] = None
    return public


def connect_checked(
    path: Path | str | None = None, *, mode: str | None = None, **kwargs
) -> sqlite3.Connection:
    """Open ``path`` (default: the CAO database) after checking its schema is writable.

    ``mode`` opens it through a ``file:`` URI with that SQLite mode (``rw`` never
    creates the file); other keyword arguments go to ``sqlite3.connect``.
    """
    path = Path(path if path is not None else constants.DATABASE_FILE)
    # Annotated: with **kwargs, mypy cannot pick a sqlite3.connect overload.
    connection: sqlite3.Connection
    if mode is not None:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, **kwargs)
    else:
        connection = sqlite3.connect(path, **kwargs)
    try:
        require_writable(connection, path)
    except BaseException:
        connection.close()
        raise
    return connection


def _classify(connection: sqlite3.Connection) -> tuple[int, bool, str | None]:
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not tables:
        return 0, True, None
    if RECORD_TABLE not in tables:
        if "terminals" not in tables and not all(is_pre_baseline_table(t) for t in tables):
            raise UnrecognisedSchemaError(
                "Unrecognised database schema; restore a CAO backup (see docs/updating.md)"
            )
        return 0, False, None
    rows = connection.execute(
        "SELECT version, name, state, cao_version, backup_path "
        "FROM cao_schema_migrations ORDER BY version"
    ).fetchall()
    applied = _check_record_rows(rows)
    pending_backup = next((row[4] for row in rows if row[2] == "started"), None)
    if applied < HEAD and pending_backup is None and "cao_schema_migration_backups" in tables:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(cao_schema_migration_backups)")
        }
        if "change_counter" in columns:
            backup = connection.execute(
                "SELECT backup_path, change_counter FROM cao_schema_migration_backups "
                "WHERE target_version=? AND from_version<=?",
                (HEAD, applied),
            ).fetchone()
            if (
                backup
                and Path(backup[0]).is_file()
                and backup[1] == _change_counter(constants.DATABASE_FILE)
                and (
                    OWNERSHIP not in MIGRATIONS
                    or connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal"
                )
            ):
                pending_backup = backup[0]
    return applied, False, pending_backup


def _schema_read_error(error: sqlite3.DatabaseError, path: Path) -> SchemaError:
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if code in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_ERROR):
        return UnrecognisedSchemaError(
            f"Cannot read CAO schema in {path}: {error}; restore a known-good "
            "backup (see docs/updating.md)"
        )
    return SchemaRetryableError(
        f"Cannot read CAO schema in {path}: {error}; retry when SQLite is available "
        "(see docs/updating.md)"
    )


def _classify_safe(connection: sqlite3.Connection, path: Path) -> tuple[int, bool, str | None]:
    try:
        return _classify(connection)
    except sqlite3.DatabaseError as error:
        raise _schema_read_error(error, path) from error
    except SchemaError as error:
        raise type(error)(f"{path}: {error}") from error


def check() -> None:
    """Read-only compatibility check before uvicorn owns the startup lifecycle."""
    path = constants.DATABASE_FILE
    if not path.exists():
        return
    with _migration_lock(path):
        try:
            with closing(
                sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as connection:
                _classify_safe(connection, path)
        except SchemaRetryableError as error:
            if (
                getattr(error.__cause__, "sqlite_errorcode", 0) == sqlite3.SQLITE_READONLY_ROLLBACK
                or (getattr(error.__cause__, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY
            ):
                return
            raise
        except sqlite3.DatabaseError as error:
            if (
                getattr(error, "sqlite_errorcode", 0) == sqlite3.SQLITE_READONLY_ROLLBACK
                or (getattr(error, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY
            ):
                return
            raise _schema_read_error(error, path) from error


def migrate(*, caller: str = "cli") -> None:
    """Refuse incompatible files before running any legacy schema operation."""
    global _MIGRATION_ACTIVE
    path = constants.DATABASE_FILE
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _migration_lock(path) as lock_descriptor:
        try:
            connection = sqlite3.connect(path, isolation_level=None)
        except sqlite3.DatabaseError as error:
            raise _schema_read_error(error, path) from error
        with closing(connection), connection:
            try:
                connection.execute("PRAGMA foreign_keys = OFF")
                data_version = connection.execute("PRAGMA data_version").fetchone()[0]
            except sqlite3.DatabaseError as error:
                raise _schema_read_error(error, path) from error
            current, fresh, pending_backup = _classify_safe(connection, path)
            if pending_backup and pending_backup.endswith(".partial"):
                pending_backup = None
            steps = [step for step in MIGRATIONS if step.version > current]
            if caller != "server" and any(step.version > 1 for step in steps):
                _check_server()
            # A started legacy baseline can have committed writes since its snapshot.
            if (
                OWNERSHIP in steps
                and pending_backup
                and (current == 0 or not _backup_is_readable(pending_backup))
            ):
                pending_backup = None
            backup_path = pending_backup
            backup_space_paid: dict[int, int] = {}
            make_backup = not fresh and bool(steps) and backup_path is None
            if make_backup:
                _discard_staged_backup(path)
            if OWNERSHIP in steps:
                _check_ownership_space(connection, path)
            if make_backup:
                _lock_phase(lock_descriptor, "backing up")
                try:
                    backup_path = str(
                        _backup(
                            connection,
                            path,
                            current,
                            check_space=False,
                            backup_space_paid=backup_space_paid,
                        )
                        if OWNERSHIP in steps
                        else _backup(connection, path, current)
                    )
                except SchemaBackupError:
                    raise
                except Exception as error:
                    raise SchemaBackupError(f"Cannot back up database: {error}") from error
                counter: int | None = _change_counter(path)
                if OWNERSHIP in steps and (
                    connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                    or connection.execute("PRAGMA data_version").fetchone()[0] != data_version
                ):
                    # This snapshot is useful for recovery but cannot be matched by the file header.
                    counter = None
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS cao_schema_migration_backups ("
                        "target_version INTEGER PRIMARY KEY, from_version INTEGER NOT NULL, "
                        "backup_path TEXT NOT NULL, change_counter INTEGER)"
                    )
                    columns = {
                        row[1]
                        for row in connection.execute(
                            "PRAGMA table_info(cao_schema_migration_backups)"
                        )
                    }
                    if "change_counter" not in columns:
                        connection.execute(
                            "ALTER TABLE cao_schema_migration_backups ADD COLUMN change_counter INTEGER"
                        )
                    connection.execute(
                        "INSERT OR REPLACE INTO cao_schema_migration_backups "
                        "(target_version, from_version, backup_path, change_counter) "
                        "VALUES (?, ?, ?, ?)",
                        (HEAD, current, backup_path, None if counter is None else counter + 1),
                    )
                    connection.execute("COMMIT")
                except BaseException as error:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    if isinstance(error, sqlite3.DatabaseError):
                        backup_refusal = _numbered_upgrade_retry(
                            error, path, str(error), redacted=False
                        )
                        raise (backup_refusal or _schema_read_error(error, path)) from error
                    raise
            connection.execute(CREATE_RECORD)
            for step in steps:
                _lock_phase(lock_descriptor, f"applying v{step.version}")
                try:
                    repair_baseline = False
                    if step == OWNERSHIP and current == 1:
                        try:
                            _verify_manifest(connection)
                        except ValueError:
                            repair_baseline = True
                            try:
                                _apply_baseline(connection)
                            except ValueError as error:
                                raise LegacyMigratorError(
                                    str(error), step="verify version 1"
                                ) from error
                    if step == OWNERSHIP and (current != 1 or repair_baseline):
                        _check_ownership_space(
                            connection, path, backup_space_paid=backup_space_paid
                        )
                    if step.transactional:
                        connection.execute("BEGIN IMMEDIATE")
                    if (
                        step == OWNERSHIP
                        and current == 1
                        and not repair_baseline
                        and connection.execute("PRAGMA data_version").fetchone()[0] != data_version
                    ):
                        # A writer slipped in after the snapshot. Copy again with writers excluded.
                        _discard_staged_backup(path)
                        _check_ownership_space(connection, path)
                        with closing(
                            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
                        ) as source:
                            backup_path = str(_backup(source, path, current, check_space=False))
                    connection.execute(
                        "INSERT OR REPLACE INTO cao_schema_migrations "
                        "(version, name, state, cao_version, started_at, applied_at, backup_path) "
                        "VALUES (?, ?, 'started', ?, ?, NULL, ?)",
                        (step.version, step.name, _writer_version(), _now(), backup_path),
                    )
                    token = _RUNNING_SCHEMA_MIGRATION.set(True)
                    previous_owner = _MIGRATION_ACTIVE
                    _MIGRATION_ACTIVE = (os.getpid(), threading.get_ident())
                    try:
                        step.apply(connection)
                    finally:
                        _MIGRATION_ACTIVE = previous_owner
                        _RUNNING_SCHEMA_MIGRATION.reset(token)
                    connection.execute(
                        "UPDATE cao_schema_migrations SET state='applied', applied_at=? "
                        "WHERE version=?",
                        (_now(), step.version),
                    )
                    if (
                        step.version == HEAD
                        and backup_path is not None
                        and connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='cao_schema_migration_backups'"
                        ).fetchone()
                    ):
                        connection.execute(
                            "DELETE FROM cao_schema_migration_backups WHERE target_version=?",
                            (HEAD,),
                        )
                    if step.transactional:
                        connection.execute("COMMIT")
                except Exception as error:
                    if step.transactional and connection.in_transaction:
                        connection.execute("ROLLBACK")
                    detail, failure = _reported_failure(error)
                    retry_refusal = _numbered_upgrade_retry(
                        error, path, detail, redacted=failure is not error
                    )
                    if retry_refusal is not None:
                        if (
                            step == OWNERSHIP
                            and getattr(_sqlite_cause(error), "sqlite_errorcode", 0) & 0xFF
                            == sqlite3.SQLITE_FULL
                        ):
                            try:
                                temporary = _sqlite_temp_directory()
                            except SchemaBackupError:
                                temporary = None
                            if temporary is not None:
                                retry_refusal.args = (
                                    f"{retry_refusal}. SQLite temporary files use {temporary}",
                                )
                        raise retry_refusal from failure
                    advice = f"restore {backup_path or 'a known-good backup'}"
                    if step.version == 1 or (
                        repair_baseline and isinstance(error, LegacyMigratorError)
                    ):
                        advice = _baseline_retry_advice(backup_path)
                    elif step == OWNERSHIP:
                        advice = "the version 2 transaction was rolled back. Correct the problem and retry"
                    raise MigrationFailedError(
                        f"Migration {step.version} ({step.name}) failed: {detail}; {advice} "
                        f"(see docs/updating.md); database: {path}"
                    ) from failure
            if HEAD == 1 and current == 1:
                try:
                    _apply_baseline(connection)
                except LegacyMigratorError as error:
                    detail, failure = _reported_failure(error)
                    cause = _sqlite_cause(error)
                    if cause is not None:
                        refusal = _schema_read_error(cause, path)
                        if isinstance(refusal, SchemaRetryableError):
                            raise SchemaRetryableError(
                                f"{refusal}; legacy step: {detail}"
                            ) from cause
                    raise MigrationFailedError(
                        f"Legacy schema step failed: {detail}; the failed step may be partly applied, "
                        "and earlier legacy steps of this start may already be committed. Retry; "
                        "if it fails again, reinstall the CAO 3.x release run before this one; "
                        "if this release applied the baseline, do not downgrade. Report this "
                        "(see docs/updating.md); "
                        f"database: {path}"
                    ) from failure
                except Exception as error:
                    detail, failure = _reported_failure(error)
                    cause = _sqlite_cause(error)
                    if cause is not None:
                        refusal = _schema_read_error(cause, path)
                        if isinstance(refusal, SchemaRetryableError):
                            raise refusal from cause
                    raise MigrationFailedError(
                        f"Baseline verification failed: {detail}; do not replace the current "
                        "database with an older backup. Retry, or reinstall the CAO 3.x release "
                        "run before this one; if this release applied the baseline, do not downgrade. "
                        f"Report this (see docs/updating.md); database: {path}"
                    ) from failure
            from cli_agent_orchestrator.clients.database import (
                _repair_needs_you_after_upgrade,
                _restrict_db_file_permissions,
            )

            if OWNERSHIP in MIGRATIONS and (current >= OWNERSHIP.version or OWNERSHIP in steps):
                _check_local_installation(connection)
                _check_mapped_owners(connection, path)
                _repair_needs_you_after_upgrade(path)

            _restrict_db_file_permissions()
