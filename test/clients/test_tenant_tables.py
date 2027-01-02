"""Atomic identity table setup and local identity at startup."""

import sqlite3
from contextlib import closing
from test.api.test_lifespan_inbox import _patched_lifespan
from test.clients.test_schema_upgrade_from_releases import SCHEMAS, seed_all_tables, snapshot
from test.fixtures.database_file import use_database_file
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.clients import database, schema_migrations
from cli_agent_orchestrator.services import event_store

TABLES = {"installation", "tenant", "principal", "membership"}


def catalog(connection, *, exclude=()):
    return {
        row
        for row in connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema")
        if row[2] not in exclude
    }


@pytest.fixture(params=["empty", "v2.7.0"])
def database_before(request):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
        old_rows = {}
        if request.param == "v2.7.0":
            connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
            with connection:
                old_rows = seed_all_tables(connection)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        yield connection, catalog(connection), old_rows


def test_create_seed_and_repeat(database_before):
    connection, old_catalog, old_rows = database_before
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        schema_migrations.create_tenant_tables(connection)
        schema_migrations.seed_local_identity(connection)
        assert connection.in_transaction

    assert catalog(connection, exclude=TABLES) == old_catalog
    assert snapshot(connection, old_rows) == old_rows
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert {name for kind, name, _, _ in catalog(connection) - old_catalog if kind == "table"} == (
        TABLES
    )

    installed = snapshot(connection, TABLES)
    assert all(sum(rows.values()) == 1 for _, rows in installed.values())
    installation_id, mode, tenant_id, principal_id, shared_at, shared_by = connection.execute(
        "SELECT id, mode, local_tenant_id, local_principal_id, shared_enabled_at, shared_enabled_by "
        "FROM installation"
    ).fetchone()
    assert (mode, shared_at, shared_by) == ("local", None, None)
    assert connection.execute("SELECT id, kind, status FROM tenant").fetchone() == (
        tenant_id,
        "local",
        "active",
    )
    assert connection.execute("SELECT id, kind, status FROM principal").fetchone() == (
        principal_id,
        "user",
        "active",
    )
    member_id, tenant, principal, role, status, authz_version = connection.execute(
        "SELECT id, tenant_id, principal_id, role, status, authz_version FROM membership"
    ).fetchone()
    assert (tenant, principal, role, status, authz_version) == (
        tenant_id,
        principal_id,
        "admin",
        "active",
        1,
    )
    ids = {installation_id, tenant_id, principal_id, member_id}
    assert len(ids) == 4
    assert all(UUID(value).version == 4 for value in ids)

    with connection:
        connection.execute("UPDATE tenant SET display_name = 'Renamed tenant'")
        connection.execute("UPDATE principal SET display_name = 'Renamed owner'")
    edited = snapshot(connection, TABLES)
    before_repeat = catalog(connection)
    changes = connection.total_changes
    with (
        connection,
        patch.object(
            schema_migrations, "uuid4", side_effect=AssertionError("seed regenerated IDs")
        ),
    ):
        connection.execute("BEGIN IMMEDIATE")
        schema_migrations.create_tenant_tables(connection)
        schema_migrations.seed_local_identity(connection)
        assert connection.in_transaction
    assert catalog(connection) == before_repeat
    assert snapshot(connection, TABLES) == edited
    assert connection.total_changes == changes
    assert snapshot(connection, old_rows) == old_rows


def test_uuid_seeds_differ_between_installations():
    seeded_ids = []
    for _ in range(2):
        with closing(sqlite3.connect(":memory:")) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.create_tenant_tables(connection)
            schema_migrations.seed_local_identity(connection)
            seeded_ids.append(
                {connection.execute(f"SELECT id FROM {table}").fetchone()[0] for table in TABLES}
            )
    assert seeded_ids[0].isdisjoint(seeded_ids[1])


def test_seed_failure_rolls_back_tables_and_rows(database_before):
    connection, old_catalog, old_rows = database_before
    with pytest.raises(sqlite3.IntegrityError, match="stop at membership"):
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.create_tenant_tables(connection)
            connection.execute(
                "CREATE TEMP TRIGGER refuse_membership BEFORE INSERT ON membership "
                "BEGIN SELECT RAISE(ABORT, 'stop at membership'); END"
            )
            schema_migrations.seed_local_identity(connection)
    assert catalog(connection) == old_catalog
    assert snapshot(connection, old_rows) == old_rows


@pytest.fixture
def seeded_connection():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.create_tenant_tables(connection)
            schema_migrations.seed_local_identity(connection)
        yield connection


@pytest.mark.parametrize(
    ("table", "required", "nullable", "references"),
    [
        (
            "installation",
            "id mode local_tenant_id local_principal_id",
            "shared_enabled_at shared_enabled_by",
            {("local_tenant_id", "tenant", "id"), ("local_principal_id", "principal", "id")},
        ),
        (
            "tenant",
            "id slug display_name kind status settings_json created_at",
            "created_by",
            set(),
        ),
        ("principal", "id kind display_name status created_at", "", set()),
        (
            "membership",
            "id tenant_id principal_id role status authz_version created_at",
            "created_by removed_at removed_by",
            {("tenant_id", "tenant", "id"), ("principal_id", "principal", "id")},
        ),
    ],
    ids=["installation", "tenant", "principal", "membership"],
)
def test_paper_columns_and_primary_keys(seeded_connection, table, required, nullable, references):
    info = seeded_connection.execute(f"PRAGMA table_info({table})").fetchall()
    assert {row[1] for row in info if row[3]} == set(required.split())
    assert {row[1] for row in info if not row[3]} == set(nullable.split())
    assert [(row[1], row[2], row[3]) for row in info if row[5]] == [("id", "TEXT", 1)]
    keys = seeded_connection.execute(f"PRAGMA foreign_key_list({table})")
    assert {(row[3], row[2], row[4]) for row in keys} == references


def test_seed_refuses_existing_local_tenant_without_installation(seeded_connection):
    connection = seeded_connection
    with connection:
        connection.execute("DELETE FROM installation")
    before = snapshot(connection, TABLES - {"installation"})
    with pytest.raises(
        sqlite3.IntegrityError, match=r"UNIQUE constraint failed: tenant\."
    ) as error:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.create_tenant_tables(connection)
            schema_migrations.seed_local_identity(connection)
    assert error.value.sqlite_errorname == "SQLITE_CONSTRAINT_UNIQUE"
    assert connection.execute("SELECT 1 FROM installation").fetchone() is None
    assert snapshot(connection, TABLES - {"installation"}) == before


@pytest.mark.parametrize(
    ("sql", "constraint"),
    [
        pytest.param(
            "INSERT INTO installation (id, mode, local_tenant_id, local_principal_id) "
            "SELECT 'second', mode, local_tenant_id, local_principal_id FROM installation",
            "UNIQUE",
            id="second-installation",
        ),
        pytest.param(
            "INSERT INTO tenant (id, slug, display_name, kind, status, created_at) "
            "VALUES ('second', 'second', 'Second', 'local', 'active', '2026-12-30')",
            "UNIQUE",
            id="second-local-tenant",
        ),
        pytest.param(
            "INSERT INTO tenant (id, slug, display_name, kind, status, created_at) "
            "SELECT 'second', slug, display_name, 'standard', status, created_at FROM tenant",
            "UNIQUE",
            id="duplicate-slug",
        ),
        pytest.param(
            "INSERT INTO tenant (id, slug, display_name, kind, status, created_at) "
            "SELECT '', 'empty-id', display_name, 'standard', status, created_at FROM tenant",
            "CHECK",
            id="empty-tenant-id",
        ),
        pytest.param(
            "INSERT INTO principal (id, kind, display_name, status, created_at) "
            "SELECT '', kind, display_name, status, created_at FROM principal",
            "CHECK",
            id="empty-principal-id",
        ),
        pytest.param("UPDATE installation SET mode = 'invalid'", "CHECK", id="installation-mode"),
        pytest.param("UPDATE tenant SET kind = 'invalid'", "CHECK", id="tenant-kind"),
        pytest.param("UPDATE tenant SET status = 'invalid'", "CHECK", id="tenant-status"),
        pytest.param("UPDATE principal SET kind = 'service'", "CHECK", id="principal-kind"),
        pytest.param("UPDATE principal SET status = 'invalid'", "CHECK", id="principal-status"),
        pytest.param("UPDATE membership SET role = 'invalid'", "CHECK", id="membership-role"),
        pytest.param("UPDATE membership SET status = 'invalid'", "CHECK", id="membership-status"),
        pytest.param(
            "UPDATE membership SET authz_version = 1.5", "CHECK", id="membership-authz-version"
        ),
        pytest.param(
            "UPDATE installation SET local_tenant_id = 'absent'", "FOREIGNKEY", id="local-tenant-fk"
        ),
        pytest.param(
            "UPDATE installation SET local_principal_id = 'absent'",
            "FOREIGNKEY",
            id="local-principal-fk",
        ),
        pytest.param(
            "UPDATE membership SET tenant_id = 'absent'", "FOREIGNKEY", id="membership-tenant-fk"
        ),
        pytest.param(
            "UPDATE membership SET principal_id = 'absent'",
            "FOREIGNKEY",
            id="membership-principal-fk",
        ),
        pytest.param(
            "INSERT INTO membership (id, tenant_id, principal_id, role, status, created_at) "
            "SELECT 'second', tenant_id, principal_id, 'member', 'removed', created_at "
            "FROM membership",
            "UNIQUE",
            id="duplicate-membership",
        ),
    ],
)
def test_database_refuses_invalid_rows(seeded_connection, sql, constraint):
    with pytest.raises(sqlite3.IntegrityError) as error:
        with seeded_connection:
            seeded_connection.execute("BEGIN IMMEDIATE")
            seeded_connection.execute(sql)
    assert error.value.sqlite_errorname == f"SQLITE_CONSTRAINT_{constraint}"


def test_a_principal_can_belong_to_multiple_tenants(seeded_connection):
    connection = seeded_connection
    with connection:
        connection.execute("UPDATE installation SET mode = 'shared'")
        connection.execute("UPDATE tenant SET status = 'suspended'")
        connection.execute("UPDATE principal SET status = 'disabled'")
        connection.execute("UPDATE membership SET status = 'removed'")
        for number in range(2):
            tenant_id = f"standard-{number}"
            connection.execute(
                "INSERT INTO tenant (id, slug, display_name, kind, status, created_at) "
                "VALUES (?, ?, 'Standard', 'standard', 'active', '2026-12-30')",
                (tenant_id, tenant_id),
            )
            connection.execute(
                "INSERT INTO membership (id, tenant_id, principal_id, role, status, created_at) "
                "SELECT ?, ?, id, 'member', 'active', created_at FROM principal",
                (f"membership-{number}", tenant_id),
            )
    assert connection.execute("SELECT COUNT(*) FROM membership").fetchone() == (3,)


@pytest.mark.parametrize(
    ("table", "column"), [("installation", "local_tenant_id"), ("membership", "principal_id")]
)
def test_seed_checks_foreign_keys_with_enforcement_off(table, column):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (0,)
        with pytest.raises(sqlite3.IntegrityError, match=table):
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                schema_migrations.create_tenant_tables(connection)
                connection.execute(
                    f"CREATE TEMP TRIGGER break_reference AFTER INSERT ON {table} "
                    f"BEGIN UPDATE {table} SET {column} = 'absent'; END"
                )
                schema_migrations.seed_local_identity(connection)
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (0,)
        assert catalog(connection) == set()


def test_seed_rechecks_existing_references(seeded_connection):
    connection = seeded_connection
    connection.execute("PRAGMA foreign_keys = OFF")
    with connection:
        connection.execute("UPDATE membership SET tenant_id = 'absent'")
    with pytest.raises(sqlite3.IntegrityError, match="membership"):
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            schema_migrations.seed_local_identity(connection)


def test_helpers_leave_connection_settings_to_the_caller():
    with closing(sqlite3.connect(":memory:")) as connection, connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        statements = []
        connection.set_trace_callback(statements.append)
        schema_migrations.create_tenant_tables(connection)
        schema_migrations.seed_local_identity(connection)
        connection.set_trace_callback(None)
        assert connection.in_transaction
        assert not any(
            sql.upper().startswith(("PRAGMA FOREIGN_KEYS", "BEGIN", "COMMIT", "ROLLBACK"))
            for sql in statements
        )


@pytest.mark.asyncio
async def test_server_start_seeds_local_identity(tmp_path, monkeypatch):
    path = tmp_path / "startup.db"
    engine = use_database_file(monkeypatch, path)
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    try:
        with (
            _patched_lifespan(MagicMock(), []),
            patch.object(api_main, "init_db", database.init_db),
        ):
            async with api_main.lifespan(api_main.app):
                with closing(sqlite3.connect(path)) as connection:
                    names = {name for kind, name, _, _ in catalog(connection) if kind == "table"}
                    assert TABLES <= names
                    tenant, principal = schema_migrations.local_owner(connection)
                    assert connection.execute(
                        "SELECT tenant_id, principal_id, role, status FROM membership"
                    ).fetchall() == [(tenant, principal, "admin", "active")]
    finally:
        engine.dispose()
