"""Exercise the staged journal, task and backlog ownership migration."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from test.api.test_lifespan_inbox import _patched_lifespan
from test.clients.test_owner_columns import migrate as add_owners
from test.clients.test_owner_keys import _baseline_db, _ddl_rules
from test.clients.test_schema_upgrade_from_releases import release_db  # noqa: F401
from test.clients.test_schema_upgrade_from_releases import (
    BACKLOG_MIGRATORS,
    RELEASES,
    SCHEMAS,
    columns,
    schema_objects,
    seed_all_tables,
    sequences,
    table_names,
    table_rows,
)
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main as api
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.services import event_store, settings_service
from cli_agent_orchestrator.services.backlog import migration as backlog

ROOTS = {"cao_events", "tasks"}
TASK_CHILDREN = {"task_events", "task_baselines", "task_assignment_acceptances"}
BACKLOG_CHILDREN = {
    "backlog_acceptances",
    "backlog_attempts",
    "backlog_conductors",
    "backlog_dependencies",
    "backlog_github_facts",
    "backlog_group_approvals",
    "backlog_history",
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
TABLES = ROOTS | TASK_CHILDREN | BACKLOG_CHILDREN


def _apply(connection):
    tenant, owner = add_owners(connection)
    migrations.rebuild_owner_keys(connection)
    migrations.backfill_journal_task_backlog_ownership(connection)
    return tenant, owner


def register_test_ownership(monkeypatch, apply=None):
    step = migrations.OWNERSHIP if apply is None else replace(migrations.OWNERSHIP, apply=apply)
    monkeypatch.setattr(migrations, "MIGRATIONS", (migrations.MIGRATIONS[0], step))
    monkeypatch.setattr(migrations, "HEAD", 2)


@pytest.fixture
def legacy():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
        connection.execute("PRAGMA foreign_keys=ON")
        with connection:
            seed_all_tables(connection)
        connection.execute("PRAGMA foreign_keys=OFF")
        yield connection


def _unchanged_columns(connection, table):
    names = [col[1] for col in columns(connection, table)]
    changed = {"tenant_id", "owner_id"} if table in ROOTS else {"tenant_id"}
    return ["_rowid_", *(name for name in names if name not in changed)]


@pytest.mark.parametrize("release", RELEASES)
def test_filled_releases_preserve_rows_and_add_ownership(release, release_db):
    _baseline_db(release_db, release)
    with closing(sqlite3.connect(release_db)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        tenant, owner = add_owners(connection)
        migrations.rebuild_owner_keys(connection)
        tables = table_names(connection) & TABLES
        shapes = schema_objects(connection)
        counters = sequences(connection)
        names = {table: _unchanged_columns(connection, table) for table in tables}
        rows = {table: table_rows(connection, table, names[table]) for table in tables}
        migrations.backfill_journal_task_backlog_ownership(connection)
        assert connection.in_transaction
        assert sequences(connection) == counters
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        after = schema_objects(connection)
        for table in tables:
            assert table_rows(connection, table, names[table]) == rows[table], table
            assert _ddl_rules(after["table", table]) == _ddl_rules(shapes["table", table]), table
            assert {name: sql for (kind, name), sql in after.items() if kind == "index"} == {
                name: sql for (kind, name), sql in shapes.items() if kind == "index"
            }
            fields = {col[1]: col[2:] for col in columns(connection, table)}
            assert "tenant_id" in fields, table
            references = {
                row[2:5] for row in connection.execute(f'PRAGMA foreign_key_list("{table}")')
            }
            owns_tenant_column = table in (TASK_CHILDREN | (BACKLOG_CHILDREN - {"backlog_items"}))
            tenant_fk = {("tenant", "tenant_id", "id")} if owns_tenant_column else set()
            assert {
                ref for ref in references if ref[1] in ("tenant_id", "owner_principal_id")
            } == tenant_fk, table
            if owns_tenant_column:
                assert fields["tenant_id"] == ("TEXT", 1, repr(tenant), 0)
            if table in ROOTS:
                assert "owner_id" not in fields
                assert "owner_principal_id" in fields
                assert connection.execute(
                    f'SELECT DISTINCT tenant_id, owner_principal_id FROM "{table}"'
                ).fetchall() in ([], [(tenant, owner)])
            else:
                assert "owner_principal_id" not in fields
                assert connection.execute(
                    f'SELECT DISTINCT tenant_id FROM "{table}"'
                ).fetchall() in ([], [(tenant,)])
                if table == "backlog_items":
                    assert "owner_id" in fields


def test_journal_installation_rows_and_deleted_high_water(legacy):
    for kind in ("store.gap", "store.pruned", "store.gap", "ordinary"):
        event_store._insert(legacy, kind, {})
    high_water = legacy.execute("SELECT max(seq) FROM cao_events").fetchone()[0]
    legacy.execute("DELETE FROM cao_events WHERE seq=?", (high_water,))
    legacy.commit()
    with legacy:
        legacy.execute("BEGIN IMMEDIATE")
        tenant, owner = _apply(legacy)
    stamped = legacy.execute(
        "SELECT DISTINCT tenant_id, owner_principal_id FROM cao_events WHERE kind='terminal.ended'"
    ).fetchall()
    assert stamped == [(tenant, owner)]
    assert legacy.execute(
        "SELECT DISTINCT tenant_id, owner_principal_id FROM cao_events "
        "WHERE kind IN ('store.gap', 'store.pruned')"
    ).fetchall() == [(None, None)]
    assert (
        legacy.execute(
            "INSERT INTO cao_events (id, ts, kind, kind_version, payload) VALUES ('next', '', '', 1, '{}')"
        ).lastrowid
        == high_water + 1
    )


def test_items_follow_workplace_and_keep_empty_owner_id(legacy):
    legacy.execute("UPDATE backlog_items SET owner_id = '' WHERE item_id = 'item-b'")
    legacy.commit()
    with legacy:
        legacy.execute("BEGIN IMMEDIATE")
        local, _ = add_owners(legacy)
        migrations.rebuild_owner_keys(legacy)
        legacy.execute(
            "INSERT INTO tenant (id, slug, display_name, kind, status, created_at) VALUES ('other', 'other', 'Other', 'standard', 'active', '')"
        )
        legacy.execute("UPDATE backlog_workplaces SET tenant_id='other'")
        migrations.backfill_journal_task_backlog_ownership(legacy)
    assert legacy.execute(
        "SELECT DISTINCT tenant_id, owner_id FROM backlog_items ORDER BY owner_id"
    ).fetchall() == [("other", None), ("other", ""), ("other", "owner")]
    assert legacy.execute("SELECT DISTINCT tenant_id FROM backlog_history").fetchall() == [
        ("other",)
    ]
    assert legacy.execute("SELECT DISTINCT tenant_id FROM task_events").fetchall() == [(local,)]


def test_old_broken_backlog_reference_survives_both_steps(legacy):
    legacy.execute(
        "UPDATE backlog_requests SET workplace='orphan' WHERE sequence=(SELECT min(sequence) FROM backlog_requests)"
    )
    legacy.commit()
    assert legacy.execute("PRAGMA foreign_key_check").fetchall()
    with legacy:
        legacy.execute("BEGIN IMMEDIATE")
        tenant, _ = _apply(legacy)
    assert legacy.execute(
        "SELECT tenant_id FROM backlog_requests WHERE workplace='orphan'"
    ).fetchall() == [(tenant,)]
    assert legacy.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("replace", [False, True], ids=["tenant", "different-column-same-parent"])
def test_new_backlog_reference_violation_refuses_and_rolls_back(legacy, monkeypatch, replace):
    table = "backlog_dependencies" if replace else "backlog_history"
    if replace:
        legacy.execute("UPDATE backlog_dependencies SET prerequisite_id='old-missing'")
        legacy.commit()
    before = schema_objects(legacy)
    violations = legacy.execute("PRAGMA foreign_key_check").fetchall()
    verify = migrations._verify_rebuild_rows

    def break_reference(connection, verified_table, *args, **kwargs):
        verify(connection, verified_table, *args, **kwargs)
        if verified_table == table:
            if replace:
                # Same child row and parent table, but a different pair of referencing columns.
                connection.execute(
                    "UPDATE backlog_dependencies SET prerequisite_id='item-b', item_id='new-missing'"
                )
            else:
                connection.execute("UPDATE backlog_history SET tenant_id='absent'")

    monkeypatch.setattr(migrations, "_verify_rebuild_rows", break_reference)
    with pytest.raises(
        migrations.MigrationFailedError, match=f"foreign key check failed in {table}"
    ):
        with legacy:
            legacy.execute("BEGIN IMMEDIATE")
            _apply(legacy)
    assert schema_objects(legacy) == before
    assert legacy.execute("PRAGMA foreign_key_check").fetchall() == violations


@pytest.mark.parametrize("missing", sorted(TABLES))
def test_each_missing_table_is_skipped(legacy, missing):
    legacy.execute(f'DROP TABLE "{missing}"')
    legacy.commit()
    with legacy:
        legacy.execute("BEGIN IMMEDIATE")
        _apply(legacy)
        assert missing not in table_names(legacy)


def test_transaction_and_second_run_guards(legacy):
    step = migrations.backfill_journal_task_backlog_ownership
    with pytest.raises(migrations.MigrationFailedError, match="active transaction"):
        step(legacy)
    legacy.execute("PRAGMA foreign_keys=ON")
    with legacy:
        legacy.execute("BEGIN")
        with pytest.raises(migrations.MigrationFailedError, match="foreign keys off"):
            step(legacy)
    legacy.execute("PRAGMA foreign_keys=OFF")
    with legacy:
        legacy.execute("BEGIN IMMEDIATE")
        _apply(legacy)
    before = schema_objects(legacy)
    with legacy:
        legacy.execute("BEGIN")
        with pytest.raises(
            migrations.MigrationFailedError, match="cao_events.*owner_principal_id already exists"
        ):
            step(legacy)
        assert schema_objects(legacy) == before


@pytest.mark.parametrize(
    ("needle", "operation"),
    [
        ("SELECT local_tenant_id", "read local identity"),
        ("SELECT name FROM main.sqlite_master", "list existing tables"),
        ("foreign_key_check", "list existing foreign key violations"),
        ("FROM pragma_table_xinfo", "inspect columns"),
        ("CREATE TEMP TABLE", "snapshot old rows"),
        ("RENAME COLUMN owner_id", "rename owner_id"),
        ("ADD COLUMN tenant_id", "add tenant_id"),
        (" AS target SET tenant_id", "backfill ownership"),
        (" AS target WHERE target.tenant_id IS NOT", "verify ownership"),
        ("WITH copies(", "verify old rows"),
        ("DROP TABLE temp.", "drop snapshot"),
        ("foreign_key_check", "check foreign keys"),
    ],
)
def test_phase_failure_leaves_rollback_to_the_caller(legacy, needle, operation):
    class FailingConnection(sqlite3.Connection):
        remaining = 0

        def execute(self, sql, parameters=()):
            if self.remaining and needle in sql:
                self.remaining -= 1
                if not self.remaining:
                    error = sqlite3.OperationalError("private row data")
                    error.sqlite_errorcode = sqlite3.SQLITE_FULL
                    error.sqlite_errorname = "SQLITE_FULL"
                    raise error
            return super().execute(sql, parameters)

    with closing(sqlite3.connect(":memory:", factory=FailingConnection)) as connection:
        legacy.backup(connection)
        schemas = schema_objects(connection)
        counters = sequences(connection)
        names = {table: [col[1] for col in columns(connection, table)] for table in TABLES}
        rows = {table: table_rows(connection, table, names[table]) for table in TABLES}
        connection.execute("BEGIN IMMEDIATE")
        add_owners(connection)
        migrations.rebuild_owner_keys(connection)
        connection.remaining = 2 if operation == "check foreign keys" else 1
        with pytest.raises(migrations.MigrationFailedError, match=operation) as error:
            migrations.backfill_journal_task_backlog_ownership(connection)
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_FULL
        assert "private row data" not in str(error.value)
        assert connection.in_transaction
        connection.rollback()
        assert schema_objects(connection) == schemas
        assert sequences(connection) == counters
        assert {table: table_rows(connection, table, names[table]) for table in TABLES} == rows
        assert connection.execute("SELECT name FROM temp.sqlite_master").fetchall() == []


def test_backlog_rejects_mixed_shapes_even_if_optional_components_are_disabled(
    legacy, release_db, monkeypatch
):
    def workplaces_only(connection):
        add_owners(connection)
        migrations.rebuild_owner_keys(connection)

    with closing(sqlite3.connect(release_db)) as connection:
        legacy.backup(connection)
    register_test_ownership(monkeypatch, workplaces_only)
    database.init_db(caller="server")
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog schema"):
        backlog.migrate(release_db)


@pytest.mark.parametrize("damaged", ["table", "column", "default"])
def test_owned_backlog_refuses_wrong_inactive_component(release_db, monkeypatch, damaged):
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    for migrate in BACKLOG_MIGRATORS:
        migrate(release_db)

    with closing(sqlite3.connect(release_db)) as connection, connection:
        if damaged == "table":
            connection.execute("DROP TABLE backlog_wake_workplace")
            connection.execute(
                next(
                    sql
                    for sql in backlog.WAKES_DDL
                    if "IF NOT EXISTS backlog_wake_workplace" in sql
                )
            )
        elif damaged == "column":
            connection.execute("ALTER TABLE backlog_wake_workplace ADD COLUMN owner_id TEXT")
        else:
            connection.execute("ALTER TABLE backlog_wake_workplace DROP COLUMN tenant_id")
            connection.execute(
                "ALTER TABLE backlog_wake_workplace ADD COLUMN tenant_id "
                "TEXT NOT NULL DEFAULT 'wrong' REFERENCES tenant(id)"
            )
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog schema"):
        backlog.migrate(release_db)


@pytest.mark.parametrize("part", ["attempts", "wakes"])
@pytest.mark.parametrize("changed", ["table", "index"])
def test_disabled_component_keeps_its_own_schema_check(release_db, part, changed):
    for migrate in BACKLOG_MIGRATORS:
        migrate(release_db)
    table, index = {
        "attempts": ("backlog_attempts", "backlog_attempts_live_item"),
        "wakes": ("backlog_wakes", "backlog_wakes_pass"),
    }[part]
    with closing(sqlite3.connect(release_db)) as connection, connection:
        if changed == "table":
            connection.execute(f"ALTER TABLE {table} ADD COLUMN later_release TEXT")
        else:
            connection.execute(f"DROP INDEX {index}")
            connection.execute(f"CREATE INDEX {index} ON {table}(workplace)")

    backlog.migrate(release_db)
    migrate_component = {"attempts": backlog.migrate_attempts, "wakes": backlog.migrate_wakes}[part]
    with pytest.raises(sqlite3.DatabaseError, match=f"incompatible backlog {part} schema"):
        migrate_component(release_db)


def test_missing_optional_components_are_created_in_the_upgraded_shape(release_db, monkeypatch):
    database.init_db()
    backlog.migrate(release_db)
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    backlog.migrate_attempts(release_db)
    backlog.migrate_wakes(release_db)
    with closing(sqlite3.connect(release_db)) as connection:
        for table in ("backlog_attempts", "backlog_wakes"):
            assert "tenant_id" in {col[1] for col in columns(connection, table)}


@pytest.mark.asyncio
async def test_server_starts_and_reads_before_and_after_upgrade(legacy, release_db, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    with closing(sqlite3.connect(release_db)) as connection, connection:
        legacy.backup(connection)
        connection.execute(
            "UPDATE tasks SET done_check=NULL, depends_on='[]', evidence='[]', correlation='{}', "
            "tenant_id=NULL, owner_id=NULL"
        )
        connection.execute("UPDATE cao_events SET tenant_id=NULL, owner_id=NULL")
    settings_service.SETTINGS_FILE.write_text(
        json.dumps(
            {
                "backlog": {
                    "enabled": True,
                    "attempts": {"enabled": True},
                    "mcp": {"enabled": True},
                    "wake": {"mode": "on"},
                },
                "tasks": {"enabled": True},
                "events": {"enabled": True},
                "memory": {"entities": {"enabled": True}},
            }
        ),
        encoding="utf-8",
    )

    mode, attempts, numbers = settings_service.get_backlog_activation_settings(True)
    assert (mode, attempts, numbers["wake_mode"]) == ("effective", "effective", "on")

    async def read():
        paths = (
            "/journal",
            "/tasks",
            "/tasks/seed-1-tasks-id",
            "/backlog/workplaces/sample",
            "/backlog/workplaces/sample/items",
            "/backlog/workplaces/sample/wakes",
        )
        async with (
            api.lifespan(api.app),
            AsyncClient(
                transport=ASGITransport(app=api.app), base_url="http://127.0.0.1:1"
            ) as client,
        ):
            results = [(await client.get(path)) for path in paths]
        assert [response.status_code for response in results] == [200] * len(paths), [
            (path, response.text) for path, response in zip(paths, results, strict=True)
        ]
        return [response.content for response in results]

    with (
        _patched_lifespan(MagicMock(), []),
        patch.object(api, "init_db", database.init_db),
        patch.object(migrations, "backfill_journal_task_backlog_ownership") as dormant,
    ):
        before = await read()
    dormant.assert_not_called()
    assert migrations.HEAD == 1

    register_test_ownership(monkeypatch)
    with _patched_lifespan(MagicMock(), []), patch.object(api, "init_db", database.init_db):
        after = await read()

    with closing(sqlite3.connect(release_db)) as connection:
        assert connection.execute(
            "SELECT version, state FROM cao_schema_migrations ORDER BY version"
        ).fetchall() == [(1, "applied"), (2, "applied")]

    assert after == before


def _assert_damaged_backfill_rolls_back(legacy, table, field, value, reason):
    class DamagingConnection(sqlite3.Connection):
        damage = False

        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if self.damage and sql.startswith(f'UPDATE main."{table}" AS target SET tenant_id'):
                super().execute(
                    f'UPDATE "{table}" SET "{field}"=? WHERE rowid=(SELECT min(rowid) FROM "{table}")',
                    (value,),
                )
            return cursor

    with closing(sqlite3.connect(":memory:", factory=DamagingConnection)) as connection:
        legacy.backup(connection)
        select = f'SELECT rowid, "{field}" FROM "{table}" ORDER BY rowid'
        before = connection.execute(select).fetchall()
        with pytest.raises(migrations.MigrationFailedError, match=f"{table}.*{reason}"):
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.damage = True
                _apply(connection)
        assert connection.execute(select).fetchall() == before


@pytest.mark.parametrize(
    ("table", "field"),
    [("tasks", "title"), ("cao_events", "payload"), ("backlog_history", "payload")],
)
def test_content_validation_catches_unexpected_changes(legacy, table, field):
    _assert_damaged_backfill_rolls_back(
        legacy, table, field, "changed", "old column content changed"
    )


def test_validation_refuses_an_incomplete_backfill_without_a_foreign_key(legacy):
    _assert_damaged_backfill_rolls_back(
        legacy, "tasks", "tenant_id", None, "backfill is incomplete"
    )
