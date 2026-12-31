"""The inactive owner-column migration preserves the legacy rows and their keys."""

import json
import sqlite3
from contextlib import closing
from test.api.test_lifespan_inbox import _patched_lifespan
from test.clients.test_schema_upgrade_from_releases import release_db  # noqa: F401 - pytest fixture
from test.clients.test_schema_upgrade_from_releases import (
    BACKLOG_MIGRATORS,
    FEATURES_ON,
    RELEASES,
    SCHEMAS,
    columns,
    index_layout,
    schema_objects,
    seed_all_tables,
    sequences,
    table_names,
    table_rows,
)
from test.test_data_store_list import _read_list
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.clients import database, schema_migrations
from cli_agent_orchestrator.services import settings_service

ROOTS = {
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
}
CHILD_PARENTS = {
    "kept_terminals": "terminals",
    "memory_usage_notes": "memory_usage_events",
    "spawn_edges": "launch_records",
    "workflow_run_event": "workflow_run",
    "workflow_run_seq": "workflow_run",
    "workflow_run_step": "workflow_run",
}
# Tables covered by other parts of the ownership migration in #775.
EXCEPTIONS = {
    "membership": "Identity setup defines the tenant reference. Membership has no resource owner.",
    "backlog_history": "Backlog child rows inherit ownership from their workplace.",
    "cao_events": "Journal backfill preserves installation-wide events without a resource owner.",
    "tasks": "Task backfill fills the existing tenant and owner columns.",
    "task_assignment_acceptances": "Assignment acceptances inherit ownership from their task.",
    "task_baselines": "Task baselines inherit ownership from their task.",
    "task_events": "Task events inherit ownership from their task.",
}
RUN_NAME_INDEX = "ux_workflow_run_owner_name"


def migrate(connection):
    schema_migrations.create_tenant_tables(connection)
    schema_migrations.seed_local_identity(connection)
    schema_migrations.add_owner_columns(connection)
    assert connection.in_transaction
    return connection.execute(
        "SELECT local_tenant_id, local_principal_id FROM installation"
    ).fetchone()


@pytest.mark.parametrize("release", RELEASES)
def test_filled_releases_preserve_rows_and_add_references(release, release_db):
    with closing(sqlite3.connect(release_db)) as connection, connection:
        connection.executescript((SCHEMAS / f"{release}.sql").read_text())
        connection.execute("PRAGMA foreign_keys=ON")
        seed_all_tables(connection)
    if release in FEATURES_ON:
        settings_service.SETTINGS_FILE.write_text(
            json.dumps({"memory": {"entities": {"enabled": True}}}), encoding="utf-8"
        )
    database.init_db()
    if release in FEATURES_ON:
        for apply in BACKLOG_MIGRATORS:
            apply(release_db)

    with closing(sqlite3.connect(release_db)) as connection, connection:
        tables = table_names(connection)
        touched = (ROOTS | CHILD_PARENTS.keys()) & tables
        untouched = tables - touched
        old_columns = {table: columns(connection, table) for table in tables}
        names = {
            table: [column[1] for column in table_columns]
            for table, table_columns in old_columns.items()
        }
        old_rows = {table: table_rows(connection, table, names[table]) for table in tables}
        old_indexes = {table: index_layout(connection, table) for table in tables}
        old_schema = schema_objects(connection)
        old_sequences = sequences(connection)
        connection.execute("BEGIN IMMEDIATE")
        tenant, principal = migrate(connection)

        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert sequences(connection) == old_sequences
        new_schema = schema_objects(connection)
        assert all(new_schema["table", t] == old_schema["table", t] for t in untouched)
        for table in tables:
            assert table_rows(connection, table, names[table]) == old_rows[table], table
            added = []
            if table in touched:
                added.append("tenant_id")
                if table in ROOTS:
                    added.append("owner_principal_id")
                if table == "workflow_run":
                    added.append("run_name")
                for name in added:
                    if name != "run_name":
                        assert connection.execute(
                            f'SELECT DISTINCT "{name}" FROM "{table}"'
                        ).fetchall() in ([], [(tenant if name == "tenant_id" else principal,)])
                references = {
                    (row[3], row[2], row[4])
                    for row in connection.execute(f'PRAGMA foreign_key_list("{table}")')
                }
                expected = {("tenant_id", "tenant", "id")}
                if table in ROOTS:
                    expected.add(("owner_principal_id", "principal", "id"))
                assert references == expected, table
            found = columns(connection, table)
            assert found[: len(names[table])] == old_columns[table], table
            assert [col[1] for col in found[len(names[table]) :]] == added, table
            for _, name, declared, not_null, default, pk in found[len(names[table]) :]:
                assert declared == "TEXT" and pk == 0
                if name == "run_name" or table in {"memory_usage_events", "memory_usage_notes"}:
                    assert (not_null, default) == (0, None)
                else:
                    assert (not_null, default) == (1, "''")
            new_indexes = index_layout(connection, table)
            if table == "workflow_run":
                (key,) = [key for key in new_indexes if key[0] == RUN_NAME_INDEX]
                assert key[1] == 1
                assert tuple(column for column, _, _, part in key[2] if part) == (
                    "tenant_id",
                    "owner_principal_id",
                    "run_name",
                )
                del new_indexes[key]
            assert new_indexes == old_indexes[table], table


def test_inventory_requires_a_decision_for_new_eligible_tables():
    roots = set(schema_migrations._OWNER_ROOT_TABLES)
    children = set(schema_migrations._OWNER_CHILD_TABLES)
    inventory = {line.store: line for line in _read_list("Tables")}
    eligible = {
        line.store
        for line in inventory.values()
        if line.organisation == "yes" and line.key_changes == "no"
    }
    assert roots == ROOTS
    assert children == CHILD_PARENTS.keys()
    remaining = eligible - roots - children
    assert remaining == EXCEPTIONS.keys(), (
        "For #775, classify tables in _OWNER_ROOT_TABLES, _OWNER_CHILD_TABLES or EXCEPTIONS. "
        f"Unclassified tables {sorted(remaining - EXCEPTIONS.keys())}. "
        f"Stale exceptions {sorted(EXCEPTIONS.keys() - remaining)}."
    )
    for table in sorted(roots):
        assert inventory[table].owner == "own", table
    for table, parent in CHILD_PARENTS.items():
        assert inventory[table].owner == f"from {parent}", table
    # run_id becomes internal, so the run and its children keep their stored keys.
    assert (roots | children) - eligible == {
        "workflow_run",
        "workflow_run_event",
        "workflow_run_seq",
        "workflow_run_step",
    }


# The workplace rebuild keeps the slug as an internal ID for child keys.
# The backlog ownership backfill covers these children together (#775).
DEFERRED_WORKPLACE_CHILDREN = {
    "backlog_acceptances",
    "backlog_attempts",
    "backlog_conductors",
    "backlog_dependencies",
    "backlog_github_facts",
    "backlog_group_approvals",
    "backlog_holds",
    "backlog_items",
    "backlog_projection",
    "backlog_request_outcomes",
    "backlog_requests",
    "backlog_sources",
    "backlog_wake_episodes",
    "backlog_wake_items",
    "backlog_wake_workplace",
    "backlog_wakes",
}


def test_inventory_requires_a_migration_for_each_named_key():
    inventory = {line.store: line for line in _read_list("Tables") if line.key_changes == "yes"}
    rebuilt = schema_migrations._OWNER_KEY_DEFINITIONS.keys()
    workflow_tables = {
        table for table in ROOTS | CHILD_PARENTS.keys() if table.startswith("workflow_run")
    }
    assert inventory.keys() - workflow_tables - rebuilt == DEFERRED_WORKPLACE_CHILDREN
    assert rebuilt <= inventory.keys()
    for table in rebuilt:
        expected = "from memory_metadata" if table == "memory_mentions" else "own"
        assert inventory[table].owner == expected, table


@pytest.fixture
def migration_db():
    with closing(sqlite3.connect(":memory:")) as connection:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.create_tenant_tables(connection)
            schema_migrations.seed_local_identity(connection)
        yield connection


def test_children_take_local_tenant_and_lost_receipt_notes_keep_null(migration_db):
    connection = migration_db
    connection.executescript("""
        CREATE TABLE terminals (id TEXT PRIMARY KEY, marker TEXT);
        CREATE TABLE kept_terminals (terminal_id TEXT PRIMARY KEY, marker TEXT);
        CREATE TABLE launch_records (id INTEGER PRIMARY KEY);
        CREATE TABLE spawn_edges (id INTEGER PRIMARY KEY, launch_id INTEGER UNIQUE);
        CREATE TABLE workflow_run (run_id TEXT PRIMARY KEY);
        CREATE TABLE workflow_run_step (run_id TEXT, step_id TEXT, PRIMARY KEY (run_id, step_id));
        CREATE TABLE workflow_run_event (run_id TEXT, seq INTEGER, PRIMARY KEY (run_id, seq));
        CREATE TABLE workflow_run_seq (run_id TEXT PRIMARY KEY, high_water INTEGER);
        CREATE TABLE memory_usage_events (
            id INTEGER PRIMARY KEY, kind TEXT, outcome TEXT, terminal_id TEXT
        );
        CREATE TABLE memory_usage_notes (
            event_id INTEGER, position INTEGER, PRIMARY KEY (event_id, position)
        );
        INSERT INTO terminals VALUES ('z', 'first'), ('a', 'second');
        INSERT INTO kept_terminals VALUES ('z', 'still here'), ('orphan', 'keep me too');
        INSERT INTO launch_records VALUES (1);
        INSERT INTO spawn_edges VALUES (1, 1), (2, 99);
        INSERT INTO workflow_run VALUES ('kept-run');
        INSERT INTO workflow_run_step VALUES ('kept-run', 'a'), ('orphan-run', 'b');
        INSERT INTO workflow_run_event VALUES ('kept-run', 1), ('orphan-run', 5);
        INSERT INTO workflow_run_seq VALUES ('kept-run', 1), ('orphan-run', 5);
        INSERT INTO memory_usage_events VALUES
            (1, 'gap', 'write_failed', NULL), (2, 'gap', 'over_limit', NULL),
            (3, 'recall', 'ok', NULL), (4, 'recall', 'ok', 'z');
        INSERT INTO memory_usage_notes VALUES (1, 0), (2, 0), (3, 0), (4, 0), (99, 0);
    """)
    kept = connection.execute("SELECT * FROM kept_terminals").fetchall()
    terminals = connection.execute("SELECT rowid, id, marker FROM terminals").fetchall()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        tenant, principal = migrate(connection)

    assert connection.execute("SELECT rowid, id, marker FROM terminals").fetchall() == terminals
    assert connection.execute("SELECT * FROM kept_terminals").fetchall() == [
        (*old, tenant) for old in kept
    ]
    for table in ("spawn_edges", "workflow_run_step", "workflow_run_event", "workflow_run_seq"):
        assert connection.execute(f"SELECT tenant_id FROM {table}").fetchall() == [(tenant,)] * 2
    assert connection.execute(
        "SELECT id, tenant_id, owner_principal_id FROM memory_usage_events ORDER BY id"
    ).fetchall() == [(1, None, None), *((i, tenant, principal) for i in (2, 3, 4))]
    assert connection.execute(
        "SELECT event_id, tenant_id FROM memory_usage_notes ORDER BY event_id"
    ).fetchall() == [(1, None), *((i, tenant) for i in (2, 3, 4, 99))]
    assert connection.execute("SELECT * FROM workflow_run").fetchall() == [
        ("kept-run", tenant, principal, "kept-run")
    ]
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        with connection:
            connection.execute(
                "INSERT INTO workflow_run VALUES ('other', ?, ?, 'kept-run')", (tenant, principal)
            )
    with connection:
        connection.execute(
            "INSERT INTO workflow_run VALUES "
            "('other-owner', ?, 'another-principal', 'kept-run'),"
            "('other-tenant', 'another-tenant', ?, 'kept-run')",
            (tenant, principal),
        )


def test_missing_tables_are_skipped_and_an_absent_parent_still_has_a_fallback(migration_db):
    connection = migration_db
    connection.executescript("""
        CREATE TABLE memory_usage_notes (event_id INTEGER, position INTEGER);
        INSERT INTO memory_usage_notes VALUES (7, 2);
    """)
    existing = table_names(connection)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        tenant, _ = migrate(connection)
    assert table_names(connection) == existing
    assert connection.execute("SELECT * FROM memory_usage_notes").fetchall() == [(7, 2, tenant)]


def test_snapshot_columns_have_no_affinity():
    class SnapshotConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            result = super().execute(sql, parameters)
            if sql.startswith("CREATE TEMP TABLE"):
                self.snapshot_types = (
                    super()
                    .execute(
                        "SELECT name, type FROM pragma_table_info('_cao_owner_snapshot', 'temp') "
                        "ORDER BY cid"
                    )
                    .fetchall()
                )
            return result

    with closing(sqlite3.connect(":memory:", factory=SnapshotConnection)) as connection, connection:
        connection.execute("CREATE TABLE terminals (id TEXT PRIMARY KEY, start_time REAL)")
        connection.execute("INSERT INTO terminals VALUES ('001', 0.5)")
        migrate(connection)
        assert connection.snapshot_types == [("_rowid_", ""), ("id", ""), ("start_time", "")]


@pytest.mark.parametrize("name", ["tenant_id", "owner_principal_id", "run_name"])
def test_existing_column_is_named_and_caller_can_undo_earlier_tables(migration_db, name):
    connection = migration_db
    connection.executescript(f"""
        CREATE TABLE terminals (id TEXT PRIMARY KEY);
        INSERT INTO terminals VALUES ('earlier');
        CREATE TABLE workflow_run (run_id TEXT PRIMARY KEY, "{name.upper()}" TEXT);
    """)
    before = schema_objects(connection)
    with pytest.raises(schema_migrations.MigrationFailedError, match=f"workflow_run.*{name}"):
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.add_owner_columns(connection)
    assert schema_objects(connection) == before
    assert connection.execute("SELECT * FROM terminals").fetchall() == [("earlier",)]


def test_refuses_foreign_keys_on_and_requires_callers_transaction(migration_db):
    connection = migration_db
    with pytest.raises(schema_migrations.MigrationFailedError, match="active transaction"):
        schema_migrations.add_owner_columns(connection)
    connection.execute("PRAGMA foreign_keys=ON")
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(schema_migrations.MigrationFailedError, match="foreign keys off"):
            schema_migrations.add_owner_columns(connection)
        assert connection.in_transaction
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)


@pytest.mark.parametrize(
    ("needle", "operation"),
    [
        ("SELECT local_tenant_id", "read local identity"),
        ("FROM main.sqlite_master", "list existing tables"),
        ("FROM pragma_table_xinfo", "inspect columns"),
        ("CREATE TEMP TABLE", "snapshot old rows"),
        ("ADD COLUMN tenant_id", "add column tenant_id"),
        ("ADD COLUMN owner_principal_id", "add column owner_principal_id"),
        ("ADD COLUMN run_name", "add column run_name"),
        ("UPDATE main.", "backfill ownership"),
        ("CREATE UNIQUE INDEX", "create run name index"),
        ("SELECT (SELECT count(*)", "verify old rows"),
        ("WITH copies(", "verify old rows"),
        ("PRAGMA main.foreign_key_check", "check foreign keys"),
        ("WHERE tenant_id IS NOT", "verify ownership"),
        ("DROP TABLE temp.", "drop snapshot"),
    ],
)
def test_injected_step_failure_leaves_rollback_to_the_caller(needle, operation):
    class FailingConnection(sqlite3.Connection):
        failure = None

        def execute(self, sql, parameters=()):
            if self.failure and self.failure in sql:
                raise sqlite3.OperationalError("sensitive old value")
            return super().execute(sql, parameters)

    with closing(sqlite3.connect(":memory:", factory=FailingConnection)) as connection:
        connection.executescript("""
            CREATE TABLE workflow_run (run_id TEXT PRIMARY KEY);
            INSERT INTO workflow_run VALUES ('original');
        """)
        before = schema_objects(connection)
        connection.execute("BEGIN IMMEDIATE")
        schema_migrations.create_tenant_tables(connection)
        schema_migrations.seed_local_identity(connection)
        connection.failure = needle
        with pytest.raises(schema_migrations.MigrationFailedError, match=operation) as error:
            schema_migrations.add_owner_columns(connection)
        assert "sensitive old value" not in str(error.value)
        assert connection.in_transaction
        connection.failure = None
        connection.rollback()
        assert schema_objects(connection) == before
        assert connection.execute("SELECT * FROM workflow_run").fetchall() == [("original",)]
        assert connection.execute("SELECT name FROM temp.sqlite_schema").fetchall() == []


@pytest.mark.parametrize(
    ("mutation", "failure"),
    [
        ("DELETE FROM memory_usage_events", "row count changed"),
        ("UPDATE memory_usage_events SET old_text = upper(old_text)", "old column content changed"),
        ("UPDATE memory_usage_events SET old_value = 2.0", "old column content changed"),
        ("UPDATE memory_usage_events SET rowid = rowid + 30", "old column content changed"),
        ("UPDATE memory_usage_events SET tenant_id = 'missing'", "foreign key check failed"),
        ("UPDATE memory_usage_events SET tenant_id = ''", "foreign key check failed"),
        ("UPDATE memory_usage_events SET owner_principal_id = NULL", "backfill is incomplete"),
    ],
)
def test_validation_refuses_damage_to_rows_and_ownership(migration_db, mutation, failure):
    connection = migration_db
    connection.executescript(f"""
        CREATE TABLE memory_usage_events (
            kind TEXT, outcome TEXT, old_text TEXT COLLATE NOCASE, old_value
        );
        INSERT INTO memory_usage_events VALUES ('recall', 'ok', 'original', 2);
        CREATE TRIGGER change_row AFTER UPDATE OF tenant_id ON memory_usage_events
        BEGIN
            {mutation};
        END;
    """)
    before = schema_objects(connection)
    with pytest.raises(
        schema_migrations.MigrationFailedError, match=f"memory_usage_events.*{failure}"
    ):
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.add_owner_columns(connection)
    assert schema_objects(connection) == before
    assert connection.execute("SELECT * FROM memory_usage_events").fetchall() == [
        ("recall", "ok", "original", 2)
    ]


@pytest.mark.asyncio
async def test_start_leaves_owner_columns_unregistered(release_db):
    with (
        patch.object(schema_migrations, "add_owner_columns") as add_columns,
        _patched_lifespan(MagicMock(), []),
        patch.object(api_main, "init_db", database.init_db),
    ):
        async with api_main.lifespan(api_main.app):
            pass
    add_columns.assert_not_called()
    assert schema_migrations.HEAD == 1
    with closing(sqlite3.connect(release_db)) as connection:
        assert "tenant_id" not in {column[1] for column in columns(connection, "terminals")}
        assert connection.execute(
            "SELECT version, state FROM cao_schema_migrations"
        ).fetchall() == [(1, "applied")]
