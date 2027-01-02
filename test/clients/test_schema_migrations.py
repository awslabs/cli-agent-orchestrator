"""Schema record, refusal, backup, and transaction boundaries (#775)."""

import ast
import hashlib
import inspect
import multiprocessing
import os
import re
import signal
import sqlite3
import sys
import traceback
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from functools import wraps
from test.clients.test_schema_upgrade_from_releases import (
    SCHEMAS,
    assert_seeded,
    seed_all_tables,
    with_emptied_workflow_index,
)
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner
from sqlalchemy import Column, Integer, MetaData, Table, create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as database_module
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.clients.schema_manifest import SCHEMA_MANIFEST_V1
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

SWALLOWING_MIGRATORS = (
    "_migrate_project_aliases_schema",
    "_migrate_terminals_schema",
    "_migrate_add_access_count",
    "_migrate_add_last_compiled_at",
    "_migrate_add_related_keys",
    "_migrate_memory_source_kind",
    "_migrate_memory_indexes",
    "_migrate_workflow_index",
    "_migrate_workflow_run",
    "_migrate_workflow_run_indexes",
    "_migrate_workflow_run_step",
    "_migrate_workflow_outcome_indexes",
    "_migrate_workflow_run_event",
    "_migrate_workflow_run_seq",
    "_migrate_memory_relationships",
    "_migrate_workflow_plan_approval",
    "_migrate_vault_key_provenance",
    "_migrate_vault_exclusions",
    "_migrate_vault_migration_receipts",
    "_migrate_memory_scope_null_uniqueness",
    "_migrate_add_handoff_results",
    "_migrate_decision_records_target_kind",
    "_migrate_decision_records_provider_route",
    "_migrate_decision_records_match",
    "_migrate_workflow_plan_request",
    "_migrate_delivery_failure_columns",
    "_migrate_ephemeral_memory_family",
    "_migrate_add_spawn_edges",
    "_migrate_memory_receipts",
    "_migrate_needs_you_record",
)

# Legacy steps that raise on failure by themselves, so they need no runner branch.
RAISING_MIGRATORS = {"_migrate_tasks", "_migrate_event_store", "_migrate_memory_entities"}

MISSING_DDL_COLUMNS = {
    "_migrate_terminals_schema": "description",
    "_migrate_add_access_count": "access_count",
    "_migrate_add_last_compiled_at": "last_compiled_at",
    "_migrate_add_related_keys": "related_keys",
    "_migrate_decision_records_target_kind": "target_kind",
    "_migrate_decision_records_provider_route": "options",
    "_migrate_decision_records_match": "match_rule",
    "_migrate_delivery_failure_columns": "is_system_notice",
    "_migrate_ephemeral_memory_family": "memory_family",
    "_migrate_memory_receipts": "memory_written",
}

DIRECT_FAILURE_MIGRATORS = {
    "_migrate_memory_source_kind",
    "_migrate_vault_key_provenance",
    "_migrate_vault_exclusions",
    "_migrate_vault_migration_receipts",
    "_migrate_memory_scope_null_uniqueness",
}


def test_legacy_step_registry_is_covered():
    source = inspect.getsource(database_module._apply_legacy_schema)
    tree = ast.parse(source)
    steps = {
        node.args[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_step"
        and node.args
        and isinstance(node.args[0], ast.Name)
    }
    assert steps == set(SWALLOWING_MIGRATORS) | RAISING_MIGRATORS | {"_create_orm_tables"}


@pytest.mark.parametrize(
    "migrator_name",
    (
        "_migrate_workflow_plan_approval",
        "_migrate_workflow_index",
        "_migrate_workflow_run",
        "_migrate_workflow_run_step",
        "_migrate_workflow_outcome_indexes",
        "_migrate_workflow_run_event",
        "_migrate_workflow_run_seq",
        "_migrate_workflow_run_indexes",
    ),
)
def test_migrator_docstrings_distinguish_lazy_callers_from_runner(migrator_name):
    docstring = " ".join(getattr(database_module, migrator_name).__doc__.split())
    assert "lazy callers" in docstring
    assert "ordered runner" in docstring


@pytest.mark.parametrize("migrator_name", SWALLOWING_MIGRATORS)
def test_baseline_propagates_legacy_migrator_sql_failure(schema_db, monkeypatch, migrator_name):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")

    original_transaction = database_module.closing_transaction
    ddl_attempted = False

    @contextmanager
    def fail_inside_sql(connection):
        class FailingConnection:
            def execute(self, sql, *args, **kwargs):
                nonlocal ddl_attempted
                statement = sql.lstrip().upper()
                if statement.startswith(
                    (
                        "ALTER TABLE",
                        "CREATE TABLE",
                        "CREATE INDEX",
                        "CREATE UNIQUE INDEX",
                        "DROP TABLE",
                    )
                ):
                    ddl_attempted = True
                    error = sqlite3.OperationalError("injected legacy migrator DDL failure")
                    error.sqlite_errorcode = sqlite3.SQLITE_ERROR
                    raise error
                cursor = connection.execute(sql, *args, **kwargs)
                if statement.startswith("PRAGMA TABLE_INFO("):
                    rows = cursor.fetchall()
                    missing = MISSING_DDL_COLUMNS.get(migrator_name)
                    if missing:
                        rows = [row for row in rows if row[1] != missing]
                    if migrator_name == "_migrate_project_aliases_schema":
                        rows = [(*row[:5], 2) if row[1] == "project_id" else row for row in rows]

                    class FilteredCursor:
                        def fetchall(self):
                            return rows

                        def __iter__(self):
                            return iter(rows)

                    return FilteredCursor()
                return cursor

            def __getattr__(self, name):
                return getattr(connection, name)

        with original_transaction(connection):
            yield FailingConnection()

    original_migrator = getattr(database_module, migrator_name)

    @wraps(original_migrator)
    def failing_migrator():
        if migrator_name in DIRECT_FAILURE_MIGRATORS:
            error = sqlite3.OperationalError("injected legacy migrator DDL failure")
            error.sqlite_errorcode = sqlite3.SQLITE_ERROR
            raise error
        monkeypatch.setattr(database_module, "closing_transaction", fail_inside_sql)
        try:
            original_migrator()
        finally:
            monkeypatch.setattr(database_module, "closing_transaction", original_transaction)

    monkeypatch.setattr(database_module, migrator_name, failing_migrator)
    with pytest.raises(
        migrations.MigrationFailedError, match=rf"failed: {re.escape(migrator_name)}: "
    ):
        database_module.init_db()
    if migrator_name not in DIRECT_FAILURE_MIGRATORS:
        assert ddl_attempted
    assert records(schema_db)[0][1] == "started"
    assert records(schema_db)[0][-1] is not None


def test_create_all_failure_names_legacy_step(schema_db, monkeypatch):
    database_module.init_db()

    def fail_create_all(*args, **kwargs):
        raise sqlite3.OperationalError("injected create_all failure")

    monkeypatch.setattr(database_module.Base.metadata, "create_all", fail_create_all)
    with pytest.raises(migrations.SchemaRetryableError, match=r"legacy step: _create_orm_tables: "):
        database_module.init_db()


def test_terminal_multi_alter_rolls_back_on_second_ddl(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
        connection.execute("ALTER TABLE terminals DROP COLUMN description")
        connection.execute("ALTER TABLE terminals DROP COLUMN allowed_tools")

    original_connect = sqlite3.connect
    triggered = False

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal triggered
            if sql.startswith("ALTER TABLE terminals ADD COLUMN allowed_tools"):
                triggered = True
                error = sqlite3.OperationalError("injected second ALTER")
                error.sqlite_errorcode = sqlite3.SQLITE_ERROR
                raise error
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        if not triggered and str(args[0]) == str(schema_db):
            kwargs["factory"] = FailingConnection
        return original_connect(*args, **kwargs)

    original_migrator = database_module._migrate_terminals_schema

    def failing_migrator():
        monkeypatch.setattr(sqlite3, "connect", failing_connect)
        try:
            original_migrator()
        finally:
            monkeypatch.setattr(sqlite3, "connect", original_connect)

    monkeypatch.setattr(database_module, "_migrate_terminals_schema", failing_migrator)
    with pytest.raises(migrations.MigrationFailedError, match="injected second ALTER"):
        database_module.init_db()
    assert triggered
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(terminals)")}
    assert "description" not in columns
    assert "allowed_tools" not in columns
    assert records(schema_db)[0][1] == "started"


@pytest.mark.parametrize(
    ("migrator_name", "remove", "failing_sql"),
    [
        (
            "_migrate_memory_indexes",
            "DROP INDEX idx_memory_type",
            "CREATE INDEX IF NOT EXISTS idx_memory_type",
        ),
        (
            "_migrate_decision_records_match",
            "ALTER TABLE decision_records DROP COLUMN match_needs",
            "ALTER TABLE decision_records ADD COLUMN match_needs",
        ),
    ],
)
def test_restart_migrator_failure_does_not_advise_restore(
    schema_db, monkeypatch, migrator_name, remove, failing_sql
):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(remove)
    original_connect = sqlite3.connect

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith(failing_sql):
                sql = "ALTER TABLE __missing_table ADD COLUMN x TEXT"
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        if str(args[0]) == str(schema_db):
            kwargs["factory"] = FailingConnection
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", failing_connect)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY name"
        ).fetchall()
    with pytest.raises(migrations.SchemaError) as caught:
        database_module.init_db()
    message = str(caught.value).lower()
    assert "failed step may be partly applied" in message
    assert "earlier legacy steps" in message
    assert "database is unchanged" not in message
    assert "retry" in message
    assert "restore" not in message
    assert "manifest" not in message
    assert "the CAO 3.x release run before this one" in str(caught.value)
    assert "recorded cao_version" not in str(caught.value)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
            == before
        )
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1


def test_restart_failure_reports_earlier_committed_step(schema_db, monkeypatch):
    database_module.init_db()
    original_terminals = database_module._migrate_terminals_schema

    def committed_step():
        original_terminals()
        with closing_transaction(sqlite3.connect(schema_db)) as connection:
            connection.execute("CREATE TABLE earlier_legacy_step (id INTEGER)")

    def failed_step():
        error = sqlite3.OperationalError("later legacy step failed")
        error.sqlite_errorcode = sqlite3.SQLITE_ERROR
        raise error

    monkeypatch.setattr(database_module, "_migrate_terminals_schema", committed_step)
    monkeypatch.setattr(database_module, "_migrate_memory_indexes", failed_step)
    with pytest.raises(migrations.MigrationFailedError) as caught:
        database_module.init_db()
    assert "earlier legacy steps" in str(caught.value)
    assert "failed step may be partly applied" in str(caught.value)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name='earlier_legacy_step'"
        ).fetchone()


def test_restart_cao_version_is_baseline_writer_not_last_started(schema_db, monkeypatch):
    monkeypatch.setattr(migrations, "_writer_version", lambda: "baseline-writer")
    database_module.init_db()
    monkeypatch.setattr(migrations, "_writer_version", lambda: "later-start")
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert connection.execute("SELECT cao_version FROM cao_schema_migrations").fetchone() == (
            "baseline-writer",
        )
    monkeypatch.setattr(database_module, "_migrate_memory_indexes", lambda: 1 / 0)
    with pytest.raises(migrations.MigrationFailedError) as caught:
        database_module.init_db()
    assert "the CAO 3.x release run before this one" in str(caught.value)
    assert "if this release applied the baseline, do not downgrade" in str(caught.value)
    assert "recorded cao_version" not in str(caught.value)


def test_sqlalchemy_wrapped_busy_retries_on_restart(schema_db, monkeypatch):
    database_module.init_db()
    probe = Table("sqlalchemy_busy_probe", MetaData(), Column("id", Integer))
    engine = create_engine(f"sqlite:///{schema_db}", connect_args={"timeout": 0.05})
    monkeypatch.setattr(database_module, "_apply_legacy_schema", lambda: probe.create(bind=engine))
    holder = sqlite3.connect(schema_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(migrations.SchemaRetryableError, match="retry when SQLite is available"):
            database_module.init_db()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        engine.dispose()


def test_sqlalchemy_wrapped_busy_retries_on_upgrade(schema_db, monkeypatch):
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.executescript((SCHEMAS / "v2.4.1.sql").read_text())
    probe = Table("sqlalchemy_busy_upgrade", MetaData(), Column("id", Integer))
    engine = create_engine(f"sqlite:///{schema_db}", connect_args={"timeout": 0.05})

    def locked_create_all():
        holder = sqlite3.connect(schema_db, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            probe.create(bind=engine)
        finally:
            holder.execute("ROLLBACK")
            holder.close()

    monkeypatch.setattr(database_module, "_apply_legacy_schema", locked_create_all)
    try:
        with pytest.raises(
            migrations.SchemaRetryableError, match="retry when SQLite is available"
        ) as caught:
            database_module.init_db()
        assert "restore" not in str(caught.value).lower()
        assert [(version, state) for version, state, _ in records(schema_db)] == [(1, "started")]
        assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "migrator_name", ("_migrate_vault_exclusions", "_migrate_terminals_schema")
)
def test_upgrade_locked_migrator_retries_without_restoring(schema_db, monkeypatch, migrator_name):
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.executescript((SCHEMAS / "v2.5.5.sql").read_text())
        snapshots = seed_all_tables(connection)
    original_migrator = getattr(database_module, migrator_name)

    @wraps(original_migrator)
    def locked_migrator():
        holder = sqlite3.connect(schema_db, isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            original_migrator()
        finally:
            holder.execute("ROLLBACK")
            holder.close()

    monkeypatch.setattr(database_module, migrator_name, locked_migrator)
    with pytest.raises(
        migrations.SchemaRetryableError, match="retry when SQLite is available"
    ) as caught:
        database_module.init_db()
    assert f"legacy step: {migrator_name}: " in str(caught.value)
    assert "restore" not in str(caught.value).lower()
    assert [(version, state) for version, state, _ in records(schema_db)] == [(1, "started")]
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1
    monkeypatch.setattr(database_module, migrator_name, original_migrator)
    database_module.init_db()
    assert records(schema_db)[0][1] == "applied"
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert_seeded(connection, with_emptied_workflow_index(snapshots))


@pytest.mark.parametrize(
    ("migrator_name", "table", "missing_columns"),
    [
        ("_migrate_terminals_schema", "terminals", ("delegate_tools", "identity_verified")),
        ("_migrate_workflow_run", "workflow_run", ("kind", "caller_id")),
        ("_migrate_workflow_run_step", "workflow_run_step", ("error_kind", "result_json")),
        ("_migrate_add_access_count", "memory_metadata", ("access_count", "last_accessed_at")),
    ],
)
def test_late_column_probe_runs_both_alters_in_one_transaction(
    schema_db, monkeypatch, migrator_name, table, missing_columns
):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        for column in missing_columns:
            connection.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
        before = connection.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY name"
        ).fetchall()
    real_connect = sqlite3.connect
    attempts = 0

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal attempts
            if sql.startswith(f"ALTER TABLE {table} ADD COLUMN"):
                attempts += 1
                if attempts == 2:
                    sql = "ALTER TABLE __no_such_table ADD COLUMN x TEXT"
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        if str(args[0]) == str(schema_db):
            kwargs["factory"] = FailingConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", failing_connect)
    token = database_module._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            getattr(database_module, migrator_name)()
    finally:
        database_module._RUNNING_LEGACY_MIGRATION.reset(token)
        monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert attempts == 2
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name").fetchall()
            == before
        )


def test_dangling_related_key_remains_best_effort_without_insert(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO memory_metadata "
            "(id,key,memory_type,scope,scope_id,source_kind,file_path,tags,access_count,related_keys) "
            "VALUES ('dangling', 'source', 'project', 'global', NULL, 'native', '/source', '', 0, 'not-a-target')"
        )
    database_module._migrate_memory_relationships()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM memory_relationships WHERE origin='legacy_related_keys'"
            ).fetchone()
            is None
        )
    database_module._migrate_memory_relationships()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM memory_relationships WHERE origin='legacy_related_keys'"
            ).fetchone()
            is None
        )


@pytest.mark.parametrize(
    "migrator_name",
    [
        "_migrate_workflow_run",
        "_migrate_workflow_run_step",
        "_migrate_workflow_run_seq",
        "_migrate_workflow_run_indexes",
        "_migrate_workflow_plan_approval",
        "_migrate_memory_scope_null_uniqueness",
    ],
)
def test_lazy_migrator_keeps_connection_failure_soft(schema_db, monkeypatch, migrator_name):
    def fail_connect(*args, **kwargs):
        raise sqlite3.OperationalError("lazy connection failure")

    monkeypatch.setattr(sqlite3, "connect", fail_connect)
    getattr(database_module, migrator_name)()


def test_memory_uniqueness_nonduplicate_failure_propagates_in_runner(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
        connection.execute("DROP INDEX IF EXISTS uq_memory_key_scope_null")

    real_connect = sqlite3.connect

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_key_scope_null" in sql:
                return super().execute("CREATE INDEX bad ON __missing_table(x)")
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        if str(args[0]) == str(schema_db):
            kwargs["factory"] = FailingConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", failing_connect)
    with pytest.raises(migrations.MigrationFailedError, match="no such table"):
        database_module.init_db()


def test_noop_migrators_do_not_take_reserved_lock(schema_db, monkeypatch):
    database_module.init_db()
    holder = sqlite3.connect(schema_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    real_connect = sqlite3.connect

    def quick_connect(*args, **kwargs):
        kwargs["timeout"] = 0.05
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", quick_connect)
    try:
        for migrator_name in (
            "_migrate_terminals_schema",
            "_migrate_memory_indexes",
            "_migrate_workflow_run",
            "_migrate_workflow_run_step",
            "_migrate_workflow_run_indexes",
            "_migrate_decision_records_match",
            "_migrate_add_last_compiled_at",
            "_migrate_add_related_keys",
            "_migrate_decision_records_target_kind",
            "_migrate_decision_records_provider_route",
            "_migrate_add_access_count",
            "_migrate_memory_relationships",
            "_migrate_vault_key_provenance",
            "_migrate_workflow_index",
            "_migrate_workflow_outcome_indexes",
        ):
            token = database_module._RUNNING_LEGACY_MIGRATION.set(True)
            try:
                getattr(database_module, migrator_name)()
            finally:
                database_module._RUNNING_LEGACY_MIGRATION.reset(token)
    finally:
        holder.execute("ROLLBACK")
        holder.close()


@pytest.mark.parametrize("related_keys", ["source", "missing", "invalid key!"])
def test_unresolvable_related_keys_do_not_request_write_lock(schema_db, monkeypatch, related_keys):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO memory_metadata "
            "(id,key,memory_type,scope,scope_id,source_kind,file_path,tags,access_count,related_keys) "
            "VALUES (?,?,?,?,?,?,?,?,0,?)",
            ("source", "source", "project", "global", None, "native", "/source", "", related_keys),
        )
    holder = sqlite3.connect(schema_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    real_connect = sqlite3.connect

    def quick_connect(*args, **kwargs):
        kwargs["timeout"] = 0.05
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", quick_connect)
    token = database_module._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        database_module._migrate_memory_relationships()
    finally:
        database_module._RUNNING_LEGACY_MIGRATION.reset(token)
        holder.execute("ROLLBACK")
        holder.close()


def test_resolvable_related_keys_request_write_lock(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        for key, related_keys in (("source", "target"), ("target", None)):
            connection.execute(
                "INSERT INTO memory_metadata "
                "(id,key,memory_type,scope,scope_id,source_kind,file_path,tags,access_count,related_keys) "
                "VALUES (?,?,?,?,?,?,?,?,0,?)",
                (key, key, "project", "global", None, "native", f"/{key}", "", related_keys),
            )
    holder = sqlite3.connect(schema_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    real_connect = sqlite3.connect
    statements = []

    class TracedConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            statements.append(sql)
            return super().execute(sql, *args, **kwargs)

    def quick_connect(*args, **kwargs):
        kwargs["timeout"] = 0.05
        kwargs["factory"] = TracedConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", quick_connect)
    token = database_module._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            database_module._migrate_memory_relationships()
        assert "BEGIN IMMEDIATE" in statements
    finally:
        database_module._RUNNING_LEGACY_MIGRATION.reset(token)
        holder.execute("ROLLBACK")
        holder.close()


def test_backfill_probe_import_failure_fails_safe(schema_db, monkeypatch):
    database_module.init_db()
    monkeypatch.setitem(sys.modules, "cli_agent_orchestrator.services.memory_service", None)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert database_module._legacy_relationship_backfill_pending(connection) is True


def test_backfill_import_failure_rolls_back_runner_and_remains_lazy_safe(
    schema_db, monkeypatch, caplog
):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DROP TABLE memory_relationships")
        for item, related in (("source", "target"), ("target", "")):
            connection.execute(
                "INSERT INTO memory_metadata "
                "(id,key,memory_type,scope,scope_id,source_kind,file_path,tags,access_count,related_keys) "
                "VALUES (?,?,?,?,?,?,?,?,0,?)",
                (item, item, "project", "global", None, "native", f"/{item}", "", related),
            )
    monkeypatch.setitem(sys.modules, "cli_agent_orchestrator.services.memory_service", None)
    with pytest.raises(migrations.MigrationFailedError, match="_migrate_memory_relationships"):
        database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert not connection.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('uq_memory_rel', 'idx_memory_rel_lookup')"
        ).fetchall()
    assert records(schema_db)[0][1] == "applied"
    caplog.set_level("DEBUG", logger=database_module.__name__)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        database_module._backfill_legacy_related_keys(connection)
    assert "backfill skipped (memory_service import)" in caplog.text


@pytest.mark.parametrize("retryable", [True, False])
def test_legacy_refusal_names_failed_step(schema_db, monkeypatch, retryable):
    database_module.init_db()

    def failing_step():
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY if retryable else sqlite3.SQLITE_ERROR
        raise error

    failing_step.__name__ = "_migrate_memory_indexes"
    monkeypatch.setattr(database_module, "_migrate_memory_indexes", failing_step)
    expected = migrations.SchemaRetryableError if retryable else migrations.MigrationFailedError
    with pytest.raises(expected, match="_migrate_memory_indexes.*database is locked"):
        database_module.init_db()
    assert records(schema_db)[0][1] == "applied"


def test_memory_metadata_read_failure_propagates_under_runner(schema_db):
    database_module.init_db()

    class FailedRead:
        def execute(self, sql, *args):
            raise sqlite3.OperationalError("memory_metadata read failed")

    token = database_module._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="memory_metadata read failed"):
            database_module._backfill_legacy_related_keys(FailedRead())
    finally:
        database_module._RUNNING_LEGACY_MIGRATION.reset(token)


@pytest.mark.parametrize(
    "migrator_name",
    (
        "_migrate_terminals_schema",
        "_migrate_add_access_count",
        "_migrate_memory_indexes",
        "_migrate_workflow_index",
        "_migrate_workflow_run",
        "_migrate_workflow_run_step",
        "_migrate_workflow_run_indexes",
        "_migrate_workflow_outcome_indexes",
        "_migrate_memory_relationships",
        "_migrate_decision_records_provider_route",
        "_migrate_decision_records_match",
        "_migrate_vault_key_provenance",
    ),
)
def test_every_multi_ddl_migrator_rolls_back_second_statement(
    schema_db, monkeypatch, migrator_name
):
    database_module.init_db()
    prepare = {
        "_migrate_terminals_schema": (
            "ALTER TABLE terminals DROP COLUMN description",
            "ALTER TABLE terminals DROP COLUMN allowed_tools",
        ),
        "_migrate_add_access_count": (
            "ALTER TABLE memory_metadata DROP COLUMN access_count",
            "ALTER TABLE memory_metadata DROP COLUMN last_accessed_at",
        ),
        "_migrate_memory_indexes": ("DROP INDEX idx_memory_scope", "DROP INDEX idx_memory_updated"),
        "_migrate_workflow_index": (
            "DROP TABLE workflow_index",
            "CREATE TABLE workflow_index (name TEXT PRIMARY KEY, source_path TEXT NOT NULL, mode TEXT NOT NULL, step_count INTEGER NOT NULL, description TEXT NOT NULL DEFAULT '', indexed_at TEXT NOT NULL)",
        ),
        "_migrate_workflow_run": (
            "ALTER TABLE workflow_run DROP COLUMN kind",
            "ALTER TABLE workflow_run DROP COLUMN caller_id",
        ),
        "_migrate_workflow_run_step": (
            "ALTER TABLE workflow_run_step DROP COLUMN error_kind",
            "ALTER TABLE workflow_run_step DROP COLUMN result_json",
        ),
        "_migrate_workflow_run_indexes": (
            "DROP INDEX idx_workflow_run_started_at",
            "DROP INDEX idx_workflow_run_state",
        ),
        "_migrate_workflow_outcome_indexes": (
            "DROP INDEX idx_outcome_session",
            "DROP INDEX idx_outcome_agent",
        ),
        "_migrate_memory_relationships": (
            "DROP INDEX idx_memory_rel_lookup",
            "DROP TABLE memory_relationships",
        ),
        "_migrate_decision_records_provider_route": (
            "ALTER TABLE decision_records DROP COLUMN options",
            "ALTER TABLE decision_records DROP COLUMN fallback_enforcement",
        ),
        "_migrate_decision_records_match": (
            "ALTER TABLE decision_records DROP COLUMN match_rule",
            "ALTER TABLE decision_records DROP COLUMN match_needs",
        ),
        "_migrate_vault_key_provenance": (
            "ALTER TABLE vault_note DROP COLUMN key_source",
            "ALTER TABLE vault_note DROP COLUMN key_source_reason",
        ),
    }
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        for statement in prepare[migrator_name]:
            connection.execute(statement)
        if migrator_name == "_migrate_workflow_index":
            connection.execute("INSERT INTO workflow_index VALUES ('w', 'p', 'yaml', 1, '', 'now')")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        schema_before = connection.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY name"
        ).fetchall()
        table = (
            "workflow_index" if migrator_name == "_migrate_workflow_index" else "memory_metadata"
        )
        data_before = connection.execute(f"SELECT * FROM {table}").fetchall()
    real_connect = sqlite3.connect
    attempts = 0

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal attempts
            if sql.lstrip().upper().startswith(("ALTER", "CREATE", "DROP")):
                existing = False
                if "IF NOT EXISTS " in sql.upper():
                    name = sql.upper().split("IF NOT EXISTS ", 1)[1].split()[0]
                    existing = (
                        super()
                        .execute("SELECT 1 FROM sqlite_master WHERE name=?", (name.lower(),))
                        .fetchone()
                        is not None
                    )
                if not existing:
                    attempts += 1
                    if attempts == 2:
                        sql = "ALTER TABLE __no_such_table ADD COLUMN x TEXT"
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        if str(args[0]) == str(schema_db):
            kwargs["factory"] = FailingConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", failing_connect)
    token = database_module._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            getattr(database_module, migrator_name)()
    finally:
        database_module._RUNNING_LEGACY_MIGRATION.reset(token)
        monkeypatch.setattr(sqlite3, "connect", real_connect)
    assert attempts >= 2
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name").fetchall()
            == schema_before
        )
        assert connection.execute(f"SELECT * FROM {table}").fetchall() == data_before


def test_relationship_backfill_failure_rolls_back_ddl(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DROP TABLE memory_relationships")
        for item, related in (("source", "target"), ("target", "")):
            connection.execute(
                "INSERT INTO memory_metadata (id,key,memory_type,scope,scope_id,source_kind,file_path,tags,access_count,related_keys) "
                "VALUES (?,?,?,?,?,?,?,?,0,?)",
                (item, item, "project", "global", None, "native", f"/{item}", "", related),
            )
    real_connect = sqlite3.connect

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.lstrip().upper().startswith("INSERT INTO MEMORY_RELATIONSHIPS"):
                return super().execute("INSERT INTO __no_such_table VALUES (1)")
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        if str(args[0]) == str(schema_db):
            kwargs["factory"] = FailingConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", failing_connect)
    token = database_module._RUNNING_LEGACY_MIGRATION.set(True)
    try:
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            database_module._migrate_memory_relationships()
    finally:
        database_module._RUNNING_LEGACY_MIGRATION.reset(token)
        monkeypatch.setattr(sqlite3, "connect", real_connect)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='memory_relationships'"
            ).fetchone()
            is None
        )


def test_memory_uniqueness_duplicate_is_repairable_on_restart(schema_db, caplog):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DROP INDEX IF EXISTS uq_memory_key_scope_null")
        for item in ("duplicate1", "duplicate2"):
            connection.execute(
                "INSERT INTO memory_metadata (id,key,memory_type,scope,scope_id,source_kind,file_path,tags,access_count) "
                "VALUES (?,?,?,?,?,?,?,?,0)",
                (item, "duplicate", "project", "global", None, "native", f"/{item}", ""),
            )
    database_module.init_db()
    assert "cao memory repair" in caplog.text
    assert records(schema_db)[0][1] == "applied"


@pytest.fixture
def schema_db(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(database_module, "engine", engine)
    monkeypatch.setattr(database_module, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    yield path
    engine.dispose()


def records(path):
    with closing_transaction(sqlite3.connect(path)) as connection:
        return connection.execute(
            "SELECT version, state, backup_path FROM cao_schema_migrations ORDER BY version"
        ).fetchall()


@pytest.mark.parametrize("table", ["cao_events", "session_incarnations"])
def test_writer_blocks_a_competing_upgrade_during_shape_lookup(schema_db, monkeypatch, table):
    monkeypatch.setattr(event_store, "DATABASE_FILE", schema_db)
    database_module.init_db()
    lookup = migrations.has_column
    checked = []

    def check_locked(connection, name, column):
        with closing_transaction(sqlite3.connect(schema_db, timeout=0)) as contender:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                contender.execute("BEGIN IMMEDIATE")
        checked.append(name)
        return lookup(connection, name, column)

    if table == "cao_events":
        monkeypatch.setattr(event_store, "has_column", check_locked)
        monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": True})
        assert event_store.append(
            "store.pruned", payload={"deleted": 1, "first_seq": 1, "last_seq": 1}
        )
    else:
        monkeypatch.setattr(migrations, "has_column", check_locked)
        database_module.create_terminal(
            "abcdef01",
            "session",
            "0",
            "kiro_cli",
            new_session_incarnation=True,
            session_incarnation_id="initial",
        )
    assert checked == [table]


def _leave_hot_journal(path):
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA cache_size=2")
    connection.execute("BEGIN")
    connection.execute("UPDATE hot_probe SET value='uncommitted' || value")
    os.kill(os.getpid(), signal.SIGKILL)


def _sqlite_failure(code):
    error = sqlite3.OperationalError("temporary sqlite failure")
    error.sqlite_errorcode = code
    return error


def test_registry_contiguous_and_unique():
    assert [step.version for step in migrations.MIGRATIONS] == list(range(1, migrations.HEAD + 1))
    assert len({step.name for step in migrations.MIGRATIONS}) == len(migrations.MIGRATIONS)


def test_fresh_home_is_stamped_without_backup(schema_db):
    database_module.init_db()
    assert records(schema_db) == [(1, "applied", None)]
    assert not (schema_db.parent / "backups").exists()
    database_module.init_db()
    assert records(schema_db) == [(1, "applied", None)]


@pytest.mark.parametrize("journal", ["1", "0"], ids=["journal-on", "journal-off"])
def test_manifest_matches_fresh_baseline(schema_db, monkeypatch, journal):
    # With the event journal on, as by default, the needs_you step also creates the journal's
    # table (#2076). The manifest leaves it out: it is pre-baseline, and absent with the journal off.
    monkeypatch.setenv("CAO_EVENTS_ENABLED", journal)
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        actual = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name != 'cao_schema_migrations'"
            )
        }
        assert actual == set(SCHEMA_MANIFEST_V1) | ({"cao_events"} if journal == "1" else set())
        for table, (columns, indexes) in SCHEMA_MANIFEST_V1.items():
            assert {
                row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')
            } == columns
            present = {row[1] for row in connection.execute(f'PRAGMA index_list("{table}")')}
            assert indexes <= present


def test_newer_version_is_read_only(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (2, 'future', 'applied', "
            "'future-writer', 'now', 'now', NULL)"
        )
    before = hashlib.sha256(schema_db.read_bytes()).hexdigest()
    with pytest.raises(migrations.SchemaTooNewError, match="restore the backup"):
        database_module.init_db()
    assert hashlib.sha256(schema_db.read_bytes()).hexdigest() == before


def test_too_new_refusal_names_recorded_backup(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'future', 'applied', 'future-writer', 'now', 'now', '/local/older.db')"
        )
    with pytest.raises(migrations.SchemaTooNewError, match="/local/older.db"):
        database_module.init_db()


def test_foreign_schema_refused(schema_db):
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(migrations.UnrecognisedSchemaError):
        database_module.init_db()


def test_manifest_missing_column_refuses_stamp(schema_db, monkeypatch):
    baseline = migrations.MIGRATIONS[0]
    original_migrator = database_module._migrate_terminals_schema
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
        connection.execute("ALTER TABLE terminals DROP COLUMN runner_id")
    monkeypatch.setattr(database_module, "_migrate_terminals_schema", lambda: None)
    with pytest.raises(migrations.MigrationFailedError, match="terminals.runner_id"):
        database_module.init_db()
    assert records(schema_db)[0][1] == "started"
    monkeypatch.setattr(database_module, "_migrate_terminals_schema", original_migrator)
    database_module.init_db()
    assert records(schema_db)[0][1] == "applied"
    assert baseline.rerunnable


def test_missing_required_unique_index_refuses_start(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DROP INDEX uq_memory_rel")
    monkeypatch.setattr(database_module, "_migrate_memory_relationships", lambda: None)
    with pytest.raises(
        migrations.MigrationFailedError, match="memory_relationships.uq_memory_rel"
    ) as refusal:
        database_module.init_db()
    assert "restore" not in str(refusal.value).lower()
    assert "the CAO 3.x release run before this one" in str(refusal.value)


def test_missing_nonunique_index_only_warns(schema_db, monkeypatch, caplog):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DROP INDEX idx_memory_type")
    monkeypatch.setattr(database_module, "_migrate_memory_indexes", lambda: None)
    database_module.init_db()
    assert "Missing non-unique index idx_memory_type" in caplog.text


def test_duplicate_null_scope_memories_tolerate_unique_index(schema_db, caplog):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DROP INDEX uq_memory_key_scope_null")
        connection.executemany(
            "INSERT INTO memory_metadata "
            "(id, key, memory_type, scope, scope_id, file_path, tags, access_count) "
            "VALUES (?, 'duplicate', 'project', 'global', NULL, ?, '', 0)",
            (("fixture-one", "/note-one"), ("fixture-two", "/note-two")),
        )
    database_module.init_db()
    assert "cao memory repair --apply" in caplog.text


def test_failed_fresh_migration_names_recovery_without_none(schema_db, monkeypatch):
    broken = migrations.Migration(1, "baseline_2_5", lambda connection: 1 / 0, False, True)
    monkeypatch.setattr(migrations, "MIGRATIONS", (broken,))
    with pytest.raises(migrations.MigrationFailedError) as failure:
        database_module.init_db()
    assert "retry first; if it fails again, report this (see docs/updating.md)" in str(
        failure.value
    )
    assert "backup" not in str(failure.value)


def test_failed_later_step_on_fresh_database_names_no_backup(schema_db, monkeypatch):
    _install_numbered_step(monkeypatch, lambda connection: 1 / 0)
    with pytest.raises(migrations.MigrationFailedError) as failure:
        database_module.init_db(caller="server")
    assert "retry first; if it fails again, report this" in str(failure.value)
    assert "backup" not in str(failure.value)


@pytest.mark.parametrize("exists", [True, False])
def test_failed_baseline_checks_the_recorded_backup(schema_db, monkeypatch, exists):
    """A recorded backup without a date in its name, and one that is gone."""
    backup = schema_db.with_name("kept-copy.db")
    if exists:
        backup.touch()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
        connection.execute(migrations.CREATE_RECORD)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(1, 'baseline_2_5', 'started', 'test', 'now', NULL, ?)",
            (str(backup),),
        )
    broken = replace(migrations.MIGRATIONS[0], apply=lambda connection: 1 / 0)
    monkeypatch.setattr(migrations, "MIGRATIONS", (broken,))
    with pytest.raises(migrations.MigrationFailedError, match="retry first") as failure:
        database_module.init_db()
    message = str(failure.value)
    assert (f"restore {backup} to return to the previous release" in message) is exists
    assert ("the backup lacks everything written after it" in message) is exists
    assert (f"the recorded backup {backup} is missing" in message) is not exists


def test_started_nonrerunnable_step_is_refused(schema_db, monkeypatch):
    database_module.init_db()
    second = migrations.Migration(2, "unfinished", lambda connection: None, True, False)
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, second))
    monkeypatch.setattr(migrations, "HEAD", 2)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'unfinished', 'started', 'future', 'now', NULL, 'backup.db')"
        )
    with pytest.raises(migrations.MigrationInterruptedError, match="was interrupted") as refusal:
        database_module.init_db()
    assert "backup.db" in str(refusal.value)
    assert "migration in progress" not in str(refusal.value)


def test_unknown_registry_version_is_refused(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("UPDATE cao_schema_migrations SET version=0, cao_version='strange'")
    with pytest.raises(migrations.SchemaTooNewError, match="strange"):
        database_module.init_db()


def test_gap_in_applied_history_is_refused(schema_db, monkeypatch):
    database_module.init_db()
    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (
            *migrations.MIGRATIONS,
            migrations.Migration(3, "third", lambda connection: None, True, False),
        ),
    )
    monkeypatch.setattr(migrations, "HEAD", 3)
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (3, 'third', 'applied', 'test', 'now', 'now', NULL)"
        )
    with pytest.raises(migrations.SchemaTooNewError, match="gap"):
        database_module.init_db()


def test_renamed_baseline_is_refused(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("UPDATE cao_schema_migrations SET name='different'")
    with pytest.raises(migrations.SchemaTooNewError):
        database_module.init_db()


@pytest.mark.parametrize("dated", [True, False], ids=["dated", "undated"])
def test_started_baseline_reuses_backup(schema_db, monkeypatch, dated):
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
    original = migrations.MIGRATIONS[0]

    def fail(connection):
        raise RuntimeError("retry baseline")

    monkeypatch.setattr(migrations, "MIGRATIONS", (replace(original, apply=fail),))
    with pytest.raises(migrations.MigrationFailedError):
        database_module.init_db()
    (backup,) = (schema_db.parent / "backups").glob("*.db")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        if not dated:
            backup = backup.rename(backup.with_name("pre-upgrade.db"))
            connection.execute("UPDATE cao_schema_migrations SET backup_path=?", (str(backup),))
        rows = [(event_store._insert(connection, "store.gap", {"dropped": n}),) for n in (1, 2)]
    with closing_transaction(sqlite3.connect(backup)) as connection:
        assert connection.execute("SELECT seq FROM cao_events").fetchall() == []

    warning = "retry first; the backup lacks everything written after it"
    if dated:
        stamp = datetime.strptime(backup.stem.rsplit(".", 1)[-1], "%Y%m%dT%H%M%S%fZ")
        warning = f"retry first; the backup is from {stamp:%Y-%m-%d %H:%M:%S} UTC"
    with pytest.raises(migrations.MigrationFailedError, match=warning) as failure:
        database_module.init_db()
    assert "lacks everything written after it" in str(failure.value)
    assert (
        f"if it fails again, restore {backup} to return to the previous release "
        "(see docs/updating.md)"
    ) in str(failure.value)

    monkeypatch.setattr(migrations, "MIGRATIONS", (original,))
    database_module.init_db()
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert connection.execute("SELECT seq FROM cao_events ORDER BY seq").fetchall() == rows


@pytest.mark.parametrize("code", [sqlite3.SQLITE_READONLY_ROLLBACK, sqlite3.SQLITE_BUSY])
def test_check_retries_hot_journal_during_migration(schema_db, monkeypatch, code):
    database_module.init_db()
    original = migrations._classify_safe

    def transient_read(connection, path):
        raise _sqlite_failure(code)

    monkeypatch.setattr(migrations, "_classify_safe", transient_read)
    migrations.check()
    monkeypatch.setattr(migrations, "_classify_safe", original)
    database_module.init_db()


def test_real_hot_journal_is_deferred_until_migration(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("CREATE TABLE hot_probe (value TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO hot_probe VALUES (?)",
            [(f"committed-{index}" + "x" * 400,) for index in range(3000)],
        )
    child = multiprocessing.get_context("spawn").Process(
        target=_leave_hot_journal, args=(schema_db,)
    )
    child.start()
    child.join(timeout=30)
    assert child.exitcode == -signal.SIGKILL
    journal = schema_db.with_name(schema_db.name + "-journal")
    assert journal.exists()
    with pytest.raises(sqlite3.OperationalError) as refusal:
        with closing_transaction(
            sqlite3.connect(schema_db.resolve().as_uri() + "?mode=ro", uri=True)
        ) as connection:
            connection.execute("SELECT count(*) FROM hot_probe").fetchone()
    assert refusal.value.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK
    migrations.check()
    assert journal.exists()
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert connection.execute("SELECT count(*) FROM hot_probe").fetchone() == (3000,)
        assert connection.execute(
            "SELECT count(*) FROM hot_probe WHERE value LIKE 'uncommitted%'"
        ).fetchone() == (0,)
    assert not journal.exists()


@pytest.mark.parametrize(
    "code",
    [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR],
)
def test_stamped_baseline_transient_failure_never_advises_restore(schema_db, monkeypatch, code):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS cao_schema_migration_backups (target_version INTEGER PRIMARY KEY, from_version INTEGER NOT NULL, backup_path TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO cao_schema_migration_backups VALUES (1, 0, '/old/backup.db')"
        )
    monkeypatch.setattr(
        database_module,
        "_apply_legacy_schema",
        lambda: (_ for _ in ()).throw(_sqlite_failure(code)),
    )
    with pytest.raises(migrations.SchemaRetryableError, match="retry") as refusal:
        database_module.init_db()
    assert "restore" not in str(refusal.value).lower()
    assert "/old/backup.db" not in str(refusal.value)


def test_applied_upgrade_expires_backup_record(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert connection.execute(
            "SELECT count(*) FROM cao_schema_migration_backups"
        ).fetchone() == (0,)


def test_transactional_step_transient_failure_never_advises_restore(schema_db, monkeypatch):
    database_module.init_db()
    step = migrations.Migration(
        2,
        "second",
        lambda connection: (_ for _ in ()).throw(_sqlite_failure(sqlite3.SQLITE_IOERR)),
        True,
        False,
    )
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    monkeypatch.setattr(migrations, "HEAD", 2)
    with pytest.raises(migrations.SchemaRetryableError, match="retry") as refusal:
        database_module.init_db(caller="server")
    assert "restore" not in str(refusal.value).lower()


@pytest.mark.parametrize(
    "code",
    [sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM, sqlite3.SQLITE_FULL, sqlite3.SQLITE_NOMEM],
)
def test_open_failure_does_not_advise_restore(schema_db, monkeypatch, code):
    database_module.init_db()
    monkeypatch.setattr(
        migrations.sqlite3,
        "connect",
        lambda *args, **kwargs: (_ for _ in ()).throw(_sqlite_failure(code)),
    )
    with pytest.raises(migrations.SchemaRetryableError, match="retry") as refusal:
        migrations.check()
    assert "restore" not in str(refusal.value).lower()


def test_changed_database_does_not_reuse_old_backup(schema_db, monkeypatch):
    database_module.init_db()
    step = migrations.Migration(
        2,
        "second",
        lambda connection: (_ for _ in ()).throw(RuntimeError("retry later")),
        True,
        False,
    )
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    monkeypatch.setattr(migrations, "HEAD", 2)
    with pytest.raises(migrations.MigrationFailedError):
        database_module.init_db(caller="server")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO terminals (id, tmux_session, tmux_window, provider, agent_profile) VALUES ('new', 'session', 'window', 'codex', 'developer')"
        )
    with pytest.raises(migrations.MigrationFailedError):
        database_module.init_db(caller="server")
    backups = list((schema_db.parent / "backups").glob("*.db"))
    assert len(backups) == 2
    with closing_transaction(
        sqlite3.connect(max(backups, key=lambda path: path.stat().st_mtime_ns))
    ) as connection:
        assert connection.execute("SELECT count(*) FROM terminals WHERE id='new'").fetchone() == (
            1,
        )


def test_missing_recorded_backup_is_replaced(schema_db, monkeypatch):
    database_module.init_db()
    step = migrations.Migration(
        2,
        "second",
        lambda connection: (_ for _ in ()).throw(RuntimeError("retry later")),
        True,
        False,
    )
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    monkeypatch.setattr(migrations, "HEAD", 2)
    with pytest.raises(migrations.MigrationFailedError):
        database_module.init_db(caller="server")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        backup_path = connection.execute(
            "SELECT backup_path FROM cao_schema_migration_backups"
        ).fetchone()[0]
    os.unlink(backup_path)
    with pytest.raises(migrations.MigrationFailedError):
        database_module.init_db(caller="server")
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1


@pytest.mark.parametrize(
    "code",
    [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR],
)
def test_transient_schema_errors_do_not_advise_restore(schema_db, monkeypatch, code):
    def fail(connection):
        error = sqlite3.OperationalError("temporary sqlite failure")
        error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(migrations, "_classify", fail)
    with closing_transaction(sqlite3.connect(":memory:")) as connection:
        with pytest.raises(migrations.SchemaError, match="retry") as refusal:
            migrations._classify_safe(connection, schema_db)
    assert "restore" not in str(refusal.value).lower()


@pytest.mark.parametrize("suffix", ["%41", "#", "?"])
def test_check_handles_uri_special_characters(tmp_path, monkeypatch, suffix):
    path = tmp_path / f"special{suffix}.db"
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute(migrations.CREATE_RECORD)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (2, 'future', 'applied', 'future', 'now', 'now', NULL)"
        )
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    with pytest.raises(migrations.SchemaTooNewError, match="future"):
        migrations.check()


def test_transactional_retry_reuses_backup(schema_db, monkeypatch):
    database_module.init_db()

    def fail(connection):
        raise RuntimeError("retry later")

    step = migrations.Migration(2, "second", fail, True, False)
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    monkeypatch.setattr(migrations, "HEAD", 2)
    with pytest.raises(migrations.MigrationFailedError):
        database_module.init_db()
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1
    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (*migrations.MIGRATIONS[:1], replace(step, apply=lambda connection: None)),
    )
    database_module.init_db()
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1


def test_insufficient_backup_space_refuses_early(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    disk = migrations.shutil.disk_usage(schema_db.parent)
    monkeypatch.setattr(migrations.shutil, "disk_usage", lambda path: disk._replace(free=0))
    with pytest.raises(migrations.SchemaBackupError, match="Insufficient free space"):
        database_module.init_db()
    assert not (schema_db.parent / "backups").exists()


def test_backup_space_requires_twice_file_size(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    size = schema_db.stat().st_size
    disk = migrations.shutil.disk_usage(schema_db.parent)
    monkeypatch.setattr(
        migrations.shutil, "disk_usage", lambda path: disk._replace(free=2 * size - 1)
    )
    with pytest.raises(migrations.SchemaBackupError, match="Insufficient free space"):
        database_module.init_db()
    assert not (schema_db.parent / "backups").exists()
    monkeypatch.setattr(migrations.shutil, "disk_usage", lambda path: disk._replace(free=2 * size))
    database_module.init_db()
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1


def test_existing_backup_directory_is_restricted(schema_db):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    directory = schema_db.parent / "backups"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    database_module.init_db()
    assert directory.stat().st_mode & 0o777 == 0o700
    assert len(list(directory.glob("*.db"))) == 1


def test_failed_backup_removes_partial_copy(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    original = migrations.sqlite3.connect

    class BadCopy(sqlite3.Connection):
        def execute(self, statement, *args):
            if statement == "PRAGMA quick_check":
                return super().execute("SELECT 'corrupt'")
            return super().execute(statement, *args)

    def connect(path, *args, **kwargs):
        if path.parent.name == "backups":
            kwargs["factory"] = BadCopy
        return original(path, *args, **kwargs)

    monkeypatch.setattr(migrations.sqlite3, "connect", connect)
    for _ in range(2):
        with pytest.raises(migrations.SchemaBackupError, match="integrity"):
            database_module.init_db()
        assert list((schema_db.parent / "backups").glob("*.db")) == []


def test_unreadable_schema_raises_schema_error(schema_db):
    schema_db.write_bytes(b"not a sqlite database")
    with pytest.raises(migrations.UnrecognisedSchemaError, match="test.db"):
        database_module.init_db()


def test_invalid_record_shape_raises_schema_error(schema_db):
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("CREATE TABLE cao_schema_migrations (version INTEGER)")
    with pytest.raises(migrations.UnrecognisedSchemaError, match="test.db"):
        database_module.init_db()


def test_server_entry_refuses_before_uvicorn(schema_db, monkeypatch, capsys):
    from cli_agent_orchestrator.api import main

    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'future', 'applied', 'future-writer', 'now', 'now', NULL)"
        )
    monkeypatch.setattr("sys.argv", ["cao-server"])
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: pytest.fail("uvicorn started"))
    with pytest.raises(SystemExit) as refusal:
        main.main()
    assert refusal.value.code == 1
    output = capsys.readouterr().err
    assert "cao-server:" in output
    assert "Traceback" not in output


def test_schema_lock_timeout_names_active_upgrader(schema_db, monkeypatch):
    monkeypatch.setattr(migrations, "SCHEMA_MIGRATE_LOCK_TIMEOUT_S", 0)
    descriptor = migrations.os.open(
        schema_db.parent / ".schema-migrate.lock",
        migrations.os.O_CREAT | migrations.os.O_RDWR,
        0o600,
    )
    migrations._lock_phase(descriptor, "backing up")
    migrations.os.close(descriptor)
    monkeypatch.setattr(
        migrations.fcntl, "flock", lambda *args: (_ for _ in ()).throw(BlockingIOError())
    )
    with pytest.raises(migrations.MigrationLockTimeout, match=r"pid \d+, phase backing up"):
        database_module.init_db()


def test_large_upgrade_allows_concurrent_starter():
    from cli_agent_orchestrator import constants

    assert constants.SCHEMA_MIGRATE_LOCK_TIMEOUT_S >= 60


def test_server_probe_does_not_take_exclusive_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(migrations.server_lock, "SERVER_LOCK_FILE", tmp_path / "server.lock")
    calls = []
    monkeypatch.setattr(
        migrations.fcntl, "flock", lambda descriptor, operation: calls.append(operation)
    )
    migrations._check_server()
    assert calls == [migrations.fcntl.LOCK_SH | migrations.fcntl.LOCK_NB]


def test_migration_and_backup_connections_close(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    original = migrations.sqlite3.connect
    connections = []

    def connect(*args, **kwargs):
        connection = original(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(migrations.sqlite3, "connect", connect)
    database_module.init_db()
    assert len(connections) >= 2
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


def test_schedule_and_decision_mcp_surface_schema_error(schema_db, monkeypatch):
    from cli_agent_orchestrator.cli.commands.init import init as init_command
    from cli_agent_orchestrator.cli.commands.schedule import schedule
    from cli_agent_orchestrator.ops_mcp_server.decision_tools import _result

    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'future', 'applied', 'future-writer', 'now', 'now', NULL)"
        )
    result = CliRunner().invoke(schedule, ["list"])
    assert result.exit_code != 0
    assert "restart this process" in result.output
    assert "restore" not in result.output.lower()
    assert "Traceback" not in result.output
    init_result = CliRunner().invoke(init_command)
    assert init_result.exit_code != 0
    assert "restore the backup" in init_result.output
    assert "Traceback" not in init_result.output
    message = _result(database_module.init_db)
    assert message["success"] is False
    assert "restore the backup" in message["message"]


@pytest.mark.asyncio
async def test_server_lifespan_refuses_schema_error(monkeypatch, capsys):
    from cli_agent_orchestrator.api import main

    monkeypatch.setattr(main, "remote_auth_refusal", lambda: None)
    monkeypatch.setattr(main, "setup_logging", lambda: None)
    monkeypatch.setattr(main, "_prime_host_sampler_if_enabled", AsyncMock())
    monkeypatch.setattr(main.server_lock, "acquire_server_lock", lambda **kwargs: MagicMock())
    monkeypatch.setattr(main, "_runner_token_refusal", lambda: None)
    monkeypatch.setattr(
        main, "init_db", MagicMock(side_effect=migrations.SchemaTooNewError("restore the backup"))
    )
    with pytest.raises(SystemExit) as refusal:
        async with main.lifespan(main.app):
            pass
    assert refusal.value.code == 1
    assert "restore the backup" in capsys.readouterr().err


def test_transaction_rolls_back_failed_step(schema_db, monkeypatch):
    database_module.init_db()

    def second(connection):
        connection.execute("ALTER TABLE terminals ADD COLUMN test_v2 TEXT")

    def third(connection):
        connection.execute("ALTER TABLE terminals ADD COLUMN test_v3 TEXT")
        raise RuntimeError("broken step")

    steps = (
        migrations.MIGRATIONS[0],
        migrations.Migration(2, "test_v2", second, True, False),
        migrations.Migration(3, "test_v3", third, True, False),
    )
    monkeypatch.setattr(migrations, "MIGRATIONS", steps)
    monkeypatch.setattr(migrations, "HEAD", 3)
    with pytest.raises(migrations.MigrationFailedError, match="test_v3"):
        database_module.init_db()
    assert records(schema_db)[-1][0:2] == (2, "applied")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(terminals)")}
    assert "test_v2" in columns and "test_v3" not in columns
    monkeypatch.setattr(
        migrations, "MIGRATIONS", (*steps[:2], replace(steps[2], apply=lambda c: None))
    )
    database_module.init_db()
    assert records(schema_db)[-1][0:2] == (3, "applied")
    assert len(list((schema_db.parent / "backups").glob("*.db"))) == 2


def test_backup_error_prevents_upgrade(schema_db, monkeypatch):
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")

    def fail_backup(*args):
        raise OSError("backup failure")

    monkeypatch.setattr(migrations, "_backup", fail_backup)
    with pytest.raises(migrations.SchemaBackupError, match="backup failure"):
        database_module.init_db()
    assert records(schema_db) == []


@pytest.mark.parametrize("table", ["cao_events", "tasks", "backlog_items"])
def test_a_database_with_only_pre_baseline_tables_is_completed(schema_db, table):
    """The event journal, tasks and backlog can create their tables before init_db."""
    if table == "tasks":
        database_module._migrate_tasks()  # the real task DDL, as task_service.migrate runs it
    elif table == "cao_events":
        # The real journal DDL, as event_store.emit runs it: init_db adds to this table.
        with closing_transaction(sqlite3.connect(schema_db)) as connection:
            event_store.migrate(connection)
    else:
        with closing_transaction(sqlite3.connect(schema_db)) as connection:
            connection.execute(f"CREATE TABLE {table} (id INTEGER)")
    database_module.init_db()
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert {"terminals", migrations.RECORD_TABLE} <= names


def test_a_pre_baseline_table_beside_a_foreign_one_is_still_refused(schema_db):
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        connection.execute("CREATE TABLE cao_events (id INTEGER)")
        connection.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(migrations.UnrecognisedSchemaError):
        database_module.init_db()


@pytest.mark.parametrize(
    "code",
    [
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_IOERR_WRITE,
        sqlite3.SQLITE_NOMEM,
        sqlite3.SQLITE_INTERRUPT,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_PROTOCOL,
        sqlite3.SQLITE_SCHEMA,
        sqlite3.SQLITE_ABORT,
        sqlite3.SQLITE_CONSTRAINT_CHECK,
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_MISMATCH,
        0,
    ],
)
def test_numbered_upgrade_uses_safe_sqlite_code_from_rebuild(schema_db, monkeypatch, code):
    database_module.init_db()

    def setup_and_rebuild(connection):
        connection.execute("CREATE TABLE retry_probe (id TEXT PRIMARY KEY)")
        migrations.rebuild_table(connection, "retry_probe", "(id TEXT PRIMARY KEY)", {})

    def fail(*args):
        error = sqlite3.OperationalError("private row contents")
        error.sqlite_errorcode = code
        error.sqlite_errorname = "SQLITE_TEST_ERROR"
        raise error

    step = migrations.Migration(2, "retry_probe", setup_and_rebuild, True, False)
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    monkeypatch.setattr(migrations, "HEAD", 2)
    rebuild_shape = migrations._rebuild_shape
    monkeypatch.setattr(migrations, "_rebuild_shape", fail)
    retry = code not in (
        sqlite3.SQLITE_ABORT,
        sqlite3.SQLITE_CONSTRAINT_CHECK,
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_MISMATCH,
        0,
    )
    expected = migrations.SchemaRetryableError if retry else migrations.MigrationFailedError
    with pytest.raises(expected) as refusal:
        database_module.init_db(caller="server")
    message = str(refusal.value)
    assert "private row contents" not in message
    if code == sqlite3.SQLITE_FULL:
        assert "free space and retry" in message
    elif code in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM):
        assert "before retrying" in message
        assert "retry when SQLite is available" not in message
    elif code == sqlite3.SQLITE_NOMEM:
        assert "free memory and retry" in message
    elif retry:
        assert "retry when SQLite is available" in message
    else:
        assert "restore" in message and "backups" in message
    assert records(schema_db)[-1][:2] == (1, "applied")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute("SELECT 1 FROM sqlite_master WHERE name='retry_probe'").fetchone()
            is None
        )
    if code in (sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_SCHEMA):
        monkeypatch.setattr(migrations, "_rebuild_shape", rebuild_shape)
        database_module.init_db(caller="server")
        assert records(schema_db)[-1][:2] == (2, "applied")
        assert len(list((schema_db.parent / "backups").glob("*.db"))) == 1


def _install_numbered_step(monkeypatch, apply):
    step = migrations.Migration(2, "review_probe", apply, True, False)
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    monkeypatch.setattr(migrations, "HEAD", 2)


@pytest.mark.parametrize(
    ("readonly", "error_name", "advice"),
    [
        (True, "SQLITE_READONLY", "make the database writable before retrying"),
        (False, "SQLITE_CANTOPEN", "check access to the database and SQLite's temporary directory"),
    ],
)
def test_numbered_upgrade_names_access_errors(
    schema_db, monkeypatch, tmp_path, readonly, error_name, advice
):
    database_module.init_db()
    probe = tmp_path / "access-probe.db"
    with closing_transaction(sqlite3.connect(probe)):
        pass

    def fail(connection):
        if readonly:
            with closing_transaction(
                sqlite3.connect(f"{probe.as_uri()}?mode=ro", uri=True)
            ) as read_only:
                read_only.execute("CREATE TABLE migration_probe (id INTEGER)")
        else:
            sqlite3.connect(tmp_path / "missing-parent" / "unopenable.db").close()

    _install_numbered_step(monkeypatch, fail)
    with pytest.raises(migrations.SchemaRetryableError) as refusal:
        database_module.init_db(caller="server")
    message = str(refusal.value)
    assert error_name in message
    assert advice in message
    assert "restore" not in message
    assert "retry when SQLite is available" not in message


def test_numbered_upgrade_retries_real_memory_error(schema_db, monkeypatch):
    database_module.init_db()

    def fail(connection):
        connection.execute("CREATE TABLE memory_probe (id TEXT)")
        raise MemoryError

    _install_numbered_step(monkeypatch, fail)
    with pytest.raises(migrations.SchemaRetryableError, match="free memory and retry") as refusal:
        database_module.init_db(caller="server")
    assert "MemoryError" in str(refusal.value)
    assert "restore" not in str(refusal.value)
    assert records(schema_db)[-1][:2] == (1, "applied")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='memory_probe'"
            ).fetchone()
            is None
        )


def test_numbered_upgrade_preserves_sqlite_code_from_owner_columns(schema_db, monkeypatch):
    database_module.init_db()

    def add_columns(connection):
        migrations.create_tenant_tables(connection)
        migrations.seed_local_identity(connection)
        migrations.add_owner_columns(connection)

    def fail(*args, **kwargs):
        error = _sqlite_failure(sqlite3.SQLITE_BUSY)
        error.sqlite_errorname = "SQLITE_BUSY"
        raise error

    monkeypatch.setattr(migrations, "_verify_rebuild_rows", fail)
    _install_numbered_step(monkeypatch, add_columns)
    with pytest.raises(migrations.SchemaRetryableError, match="SQLITE_BUSY") as refusal:
        database_module.init_db(caller="server")
    assert "temporary sqlite failure" not in str(refusal.value)
    assert records(schema_db)[-1][:2] == (1, "applied")
    with closing_transaction(sqlite3.connect(schema_db)) as connection:
        assert "tenant_id" not in {
            column[1] for column in connection.execute("PRAGMA table_info(terminals)")
        }


def test_numbered_upgrade_reports_sqlalchemy_original_error(schema_db, monkeypatch):
    database_module.init_db()
    engine = create_engine("sqlite:///:memory:")
    statement = "SELECT marker FROM missing_probe WHERE key = ?"
    parameter = "private-numbered-step-value"

    def fail(connection):
        with engine.connect() as sql:
            sql.exec_driver_sql(statement, (parameter,))

    _install_numbered_step(monkeypatch, fail)
    try:
        with pytest.raises(migrations.MigrationFailedError) as refusal:
            database_module.init_db(caller="server")
    finally:
        engine.dispose()
    message = str(refusal.value)
    assert "no such table: missing_probe" in message
    assert "restore" in message
    chain = "".join(traceback.format_exception(refusal.value))
    assert statement not in chain
    assert parameter not in chain


@pytest.mark.parametrize("already_applied", [False, True], ids=["numbered", "restart"])
@pytest.mark.parametrize("retryable", [False, True], ids=["bad-statement", "busy"])
def test_baseline_reports_only_the_original_statement_error(
    schema_db, monkeypatch, already_applied, retryable
):
    from sqlalchemy.exc import OperationalError

    if already_applied:
        database_module.init_db()
    else:
        with closing_transaction(sqlite3.connect(schema_db)) as connection:
            connection.executescript((SCHEMAS / "v2.4.1.sql").read_text())

    statement = "UPDATE baseline_probe SET value=?"
    parameter = "private-legacy-step-value"
    original = sqlite3.OperationalError("safe driver explanation")
    original.sqlite_errorcode = sqlite3.SQLITE_BUSY if retryable else sqlite3.SQLITE_ERROR

    def fail_create_all(*args, **kwargs):
        raise OperationalError(statement, (parameter,), original) from original

    monkeypatch.setattr(database_module.Base.metadata, "create_all", fail_create_all)
    error_type = migrations.SchemaRetryableError if retryable else migrations.MigrationFailedError
    with pytest.raises(error_type) as refusal:
        database_module.init_db()
    message = str(refusal.value)
    assert "_create_orm_tables: safe driver explanation" in message
    if retryable:
        assert "retry when SQLite is available" in message
    elif already_applied:
        assert "earlier legacy steps of this start may already be committed" in message
    else:
        assert "retry first" in message
    chain = "".join(traceback.format_exception(refusal.value))
    assert statement not in chain
    assert parameter not in chain
