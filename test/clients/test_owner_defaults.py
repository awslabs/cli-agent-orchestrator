"""Exercise ownership defaults through the numbered upgrade and late creators."""

import sqlite3
from contextlib import closing
from test.clients.test_journal_task_backlog_ownership import register_test_ownership
from test.clients.test_schema_upgrade_from_releases import release_db  # noqa: F401
from test.clients.test_schema_upgrade_from_releases import BACKLOG_MIGRATORS, SCHEMAS
from test.fixtures.database_file import use_database_file

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.services import event_store, memory_entities
from cli_agent_orchestrator.services.backlog import migration as backlog
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


def _defaults(connection, table):
    return {
        row[1]: row[4]
        for row in connection.execute(f"PRAGMA table_info({table})")
        if row[1] in ("tenant_id", "owner_principal_id", "owner_id")
    }


def _installed(path):
    with closing(sqlite3.connect(path)) as connection:
        identity = migrations.local_owner(connection)
        tenant, principal = map(repr, identity)
        expected = {"tenant_id": tenant, "owner_principal_id": principal}
        for (table,) in connection.execute(
            "SELECT name FROM main.sqlite_master WHERE type='table'"
        ):
            current = _defaults(connection, table)
            if table == "membership":
                assert current == {"tenant_id": None}
            elif table in {"cao_events", "tasks", "backlog_items"}:
                assert set(current) == {
                    "tenant_id",
                    "owner_id" if table == "backlog_items" else "owner_principal_id",
                }
                assert not any(current.values()), table
            else:
                if table == "ephemeral_agents":
                    assert current.pop("owner_id") is None  # Legacy registry owner.
                assert current == {name: expected[name] for name in current}, table
        assert _defaults(connection, "memory_metadata") == expected
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        return identity


@pytest.mark.parametrize("release", [None, "v2.7.0", "3.0-beta1"], ids=["fresh", "2.7", "beta"])
def test_upgrade_and_restart_keep_matching_defaults(release_db, release, monkeypatch):
    if release:
        with closing(sqlite3.connect(release_db)) as connection:
            connection.executescript((SCHEMAS / f"{release}.sql").read_text())
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    identity = _installed(release_db)
    database.init_db(caller="server")
    assert _installed(release_db) == identity


def test_orm_creates_and_reads_rows_before_and_after_the_upgrade(release_db, monkeypatch):
    def add_alias(name):
        with database.SessionLocal.begin() as session:
            session.add(database.ProjectAliasModel(alias=name, project_id="project", kind="manual"))
        with database.SessionLocal() as session:
            row = session.get(database.ProjectAliasModel, name)
            assert row.project_id == "project"

    database.init_db()
    with closing(sqlite3.connect(release_db)) as connection:
        assert migrations.has_column(connection, "tasks", "owner_id")
        assert not migrations.has_column(connection, "project_aliases", "tenant_id")
    add_alias("before")
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    add_alias("after")
    identity = _installed(release_db)
    with database.SessionLocal() as session:
        for name in ("before", "after"):
            row = session.get(database.ProjectAliasModel, name)
            assert (row.tenant_id, row.owner_principal_id) == identity


def test_restart_refuses_an_owned_table_with_a_missing_owner_column(release_db, monkeypatch):
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        connection.execute("ALTER TABLE terminals DROP COLUMN owner_principal_id")
    with pytest.raises(
        migrations.MigrationFailedError, match=r"terminals\.owner_principal_id"
    ) as refusal:
        database.init_db(caller="server")
    message = str(refusal.value)
    assert str(release_db) in message
    assert "Do not restore the backup over it" in message
    assert "docs/updating.md#version-2-database-changed-by-an-older-cao" in message


def test_fresh_database_has_every_mapped_column(tmp_path, monkeypatch, request):
    path = tmp_path / "fresh.db"
    request.addfinalizer(use_database_file(monkeypatch, path).dispose)
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    database.init_db(caller="server")
    with closing(sqlite3.connect(path)) as connection:
        for table in database.Base.metadata.sorted_tables:
            columns = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM pragma_table_info(?, 'main')", (table.name,)
                )
            }
            missing = set(table.c.keys()) - columns
            assert not missing, f"{table.name} is missing mapped columns {sorted(missing)}"


def test_copy_keeps_defaults_and_reupgraded_backup_gets_new_ones(release_db, tmp_path, monkeypatch):
    database.init_db()
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    identity = _installed(release_db)
    with closing(sqlite3.connect(release_db)) as source:
        backup = source.execute(
            "SELECT backup_path FROM cao_schema_migrations WHERE version=2"
        ).fetchone()[0]
        copied = tmp_path / "copied.db"
        with closing(sqlite3.connect(copied)) as target:
            source.backup(target)
    assert _installed(copied) == identity

    restored = tmp_path / "restored.db"
    with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(restored)) as target:
        source.backup(target)
    engine = use_database_file(monkeypatch, restored)
    try:
        database.init_db(caller="server")
        assert all(new != old for new, old in zip(_installed(restored), identity, strict=True))
    finally:
        engine.dispose()


@pytest.mark.parametrize("owned", [False, True], ids=["legacy", "owned"])
@pytest.mark.parametrize("foreign_keys", [0, 1], ids=["fk-off", "fk-on"])
def test_late_tables_and_index_match_applied_version(release_db, owned, foreign_keys, monkeypatch):
    if owned:
        register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        connection.execute(f"PRAGMA foreign_keys={foreign_keys}")
        connection.execute("DROP TABLE cao_events")
        event_store.migrate(connection)
        assert _defaults(connection, "cao_events") == {
            "tenant_id": None,
            "owner_principal_id" if owned else "owner_id": None,
        }
        assert connection.execute("PRAGMA index_list(cao_events)").fetchall()
        connection.execute("DROP INDEX uq_memory_key_scope_null")
    for migrate in BACKLOG_MIGRATORS:
        migrate(release_db)
    with database.engine.begin() as connection:
        connection.exec_driver_sql(f"PRAGMA foreign_keys={foreign_keys}")
        memory_entities.ensure_tables(connection)
        connection.exec_driver_sql(
            "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
            "VALUES ('global', '', 'note', 'host:test', 'tag', 'active')"
        )

    database._migrate_memory_scope_null_uniqueness(
        database.engine if foreign_keys else None, strict=True
    )
    with closing(sqlite3.connect(release_db)) as connection:
        key = [row[2] for row in connection.execute("PRAGMA index_info(uq_memory_key_scope_null)")]
        assert key == (["tenant_id", "owner_principal_id"] if owned else []) + [
            "key",
            "scope",
            "source_kind",
        ]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert bool(_defaults(connection, "memory_mentions")) is owned
    if owned:
        _installed(release_db)


def test_scratch_database_without_history_creates_legacy_mentions(release_db, monkeypatch):
    register_test_ownership(monkeypatch)
    with database.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE scratch_notes (id INTEGER PRIMARY KEY)")
        memory_entities.ensure_tables(connection)
        connection.exec_driver_sql(
            "INSERT INTO memory_mentions VALUES ('global', '', 'note', 'host:test', 'tag', 'active')"
        )
    with closing(sqlite3.connect(release_db)) as connection:
        assert migrations.applied_schema_version(connection) == 1
        assert not _defaults(connection, "memory_mentions")
        assert connection.execute("SELECT entity_id FROM memory_mentions").fetchall() == [
            ("host:test",)
        ]


@pytest.mark.parametrize("damaged", ["missing", "unreadable"])
@pytest.mark.parametrize("table", ["cao_events", "memory_mentions", "backlog_workplaces"])
def test_late_creation_refuses_when_applied_version_is_unknown(
    release_db, table, damaged, monkeypatch
):
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        connection.execute(f"DROP TABLE IF EXISTS {table}")
        connection.execute("DROP TABLE cao_schema_migrations")
        if damaged == "unreadable":
            connection.execute("CREATE TABLE cao_schema_migrations (unknown TEXT)")

    reason = "for an owned database" if damaged == "missing" else "version"
    with pytest.raises((sqlite3.DatabaseError, migrations.SchemaError), match=reason):
        if table == "memory_mentions":
            with database.engine.begin() as connection:
                memory_entities.ensure_tables(connection)
        elif table == "cao_events":
            event_store.migrate()
        else:
            backlog.migrate(release_db)
    with closing(sqlite3.connect(release_db)) as connection:
        assert not migrations.has_table(connection, table)
