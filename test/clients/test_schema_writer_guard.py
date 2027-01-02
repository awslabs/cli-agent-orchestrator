import asyncio
import contextvars
import fcntl
import hashlib
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from test.fixtures.database_file import use_database_file
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine, text

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.commands.decisions import decisions
from cli_agent_orchestrator.cli.commands.schedule import schedule
from cli_agent_orchestrator.clients import database, schema_migrations
from cli_agent_orchestrator.decisions import operator
from cli_agent_orchestrator.services import (
    approval_store,
    memory_gateway,
    workflow_journal,
    workflow_service,
    workflow_spec_service,
)
from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.mark.parametrize("database_shape", ["not-sqlite", "missing-columns"])
def test_corrupt_schema_refuses_schedule_decisions_and_operator(
    tmp_path, monkeypatch, database_shape
):
    home = tmp_path / "cao"
    path = home / "db" / "cli-agent-orchestrator.db"
    path.parent.mkdir(parents=True)
    monkeypatch.setenv("CAO_HOME_DIR", str(home))
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    if database_shape == "not-sqlite":
        path.write_bytes(b"not a sqlite database")
    else:
        with closing_transaction(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE cao_schema_migrations (version INTEGER)")

    runner = CliRunner()
    for command, args in (
        (schedule, ["list"]),
        (decisions, ["list"]),
        (decisions, ["purge", "--all"]),
    ):
        result = runner.invoke(command, args)
        assert result.exit_code != 0
        assert "restore a known-good backup (see docs/updating.md)" in result.output
        assert "Traceback" not in result.output

    for operation in (operator.records, lambda: operator.purge(all_records=True)):
        with pytest.raises(
            schema_migrations.UnrecognisedSchemaError, match="restore a known-good backup"
        ):
            operation()


def test_unopenable_database_maps_connection_failure_to_retry(tmp_path, monkeypatch):
    path = tmp_path / "unopenable.db"
    path.write_bytes(b"SQLite format 3\0")
    path.chmod(0)
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    try:
        with pytest.raises(sqlite3.OperationalError) as failure:
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)
        assert failure.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_CANTOPEN
        result = CliRunner().invoke(schedule, ["list"])
        assert result.exit_code != 0
        assert "retry when SQLite is available (see docs/updating.md)" in result.output
        assert "Traceback" not in result.output
    finally:
        path.chmod(0o600)


@pytest.fixture
def versioned_db(tmp_path, monkeypatch):
    path = tmp_path / "versioned.db"
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(approval_store, "DATABASE_FILE", path)
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute(schema_migrations.CREATE_RECORD)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (1, 'baseline_2_5', 'applied', "
            "'3.0', 'now', 'now', NULL)"
        )
    return path


def _stamp_future(path):
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (2, 'future', 'applied', "
            "'future-writer', 'now', 'now', NULL)"
        )


def test_production_engine_checks_current_and_future_schema(tmp_path):
    script = """
import sqlite3
from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database, schema_migrations
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
    connection.execute(schema_migrations.CREATE_RECORD)
    connection.execute(
        "INSERT INTO cao_schema_migrations VALUES "
        "(1, 'baseline_2_5', 'applied', '3.0', 'now', 'now', NULL)"
    )
with database.engine.connect() as connection:
    connection.exec_driver_sql("SELECT 1")
with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
    connection.execute(
        "INSERT INTO cao_schema_migrations VALUES "
        "(2, 'future', 'applied', 'future-writer', 'now', 'now', NULL)"
    )
try:
    with database.engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
except schema_migrations.SchemaTooNewError:
    pass
else:
    raise AssertionError("production engine accepted a future schema")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "CAO_HOME_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "tool_name,options", [("decisions_list", {}), ("decisions_purge", {"all_records": True})]
)
def test_ops_decisions_refuse_stale_schema_without_backup_advice(versioned_db, tool_name, options):
    from cli_agent_orchestrator.ops_mcp_server.decision_tools import register_decision_tools

    tools = {}
    register_decision_tools(SimpleNamespace(tool=lambda fn: tools.setdefault(fn.__name__, fn)))
    _stamp_future(versioned_db)
    result = tools[tool_name](**options)
    assert result["success"] is False
    assert "restart this process" in result["message"]
    assert "restore" not in result["message"].lower()


def test_schedule_list_refuses_stale_schema_without_backup_advice(versioned_db):
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.schedule import schedule

    _stamp_future(versioned_db)
    result = CliRunner().invoke(schedule, ["list"])
    assert result.exit_code == 1
    assert "restart this process" in result.output
    assert "restore" not in result.output.lower()


def test_http_schema_refusal_reports_restart_advice(versioned_db):
    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api.main import app

    _stamp_future(versioned_db)
    client = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
    response = client.get("/workflows/runs/nope/plan")
    assert response.status_code == 503
    assert "restart this process" in response.json()["detail"]
    assert str(versioned_db) not in response.json()["detail"]
    assert "future-writer" not in response.json()["detail"]


def test_cold_run_status_refuses_future_schema(versioned_db):
    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api.main import app

    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute("CREATE TABLE workflow_run (run_id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO workflow_run (run_id) VALUES ('cold-future')")
    _stamp_future(versioned_db)
    workflow_service.run_registry.pop("cold-future", None)
    client = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
    response = client.get("/workflows/runs/cold-future")
    assert response.status_code == 503
    assert "restart this process" in response.json()["detail"]


def test_cold_run_status_rebuild_refuses_future_schema(monkeypatch):
    calls = 0

    def read_run(_run_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("transient failure")
        raise schema_migrations.SchemaTooNewError("future schema")

    monkeypatch.setattr(workflow_journal, "get_run", read_run)
    workflow_service.run_registry.pop("cold-rebuild", None)
    with pytest.raises(schema_migrations.SchemaTooNewError):
        workflow_service.get_run_status("cold-rebuild")
    assert calls == 2


def test_cold_run_status_refuses_before_rebuild(monkeypatch):
    def refuse(_run_id):
        raise schema_migrations.SchemaTooNewError("future schema")

    def absent(_run_id):
        return None

    monkeypatch.setattr(workflow_journal, "get_run", refuse)
    monkeypatch.setattr(workflow_service, "_rebuild_record_from_journal", absent)
    workflow_service.run_registry.pop("cold-first-read", None)
    with pytest.raises(schema_migrations.SchemaTooNewError):
        workflow_service.get_run_status("cold-first-read")


@pytest.mark.parametrize(
    "reader",
    [
        workflow_journal._is_terminal_run,
        workflow_journal.persisted_high_water,
        workflow_journal.max_event_seq,
    ],
)
def test_best_effort_journal_read_degrades_retryable_but_refuses_too_new(monkeypatch, reader):
    def fail_retryable():
        raise schema_migrations.SchemaRetryableError("private.db: pid 42 phase migrate")

    monkeypatch.setattr(workflow_journal, "_connect_event", fail_retryable)
    assert reader("guard-test") in (0, False)

    def fail_too_new():
        raise schema_migrations.SchemaTooNewError("private.db: future-writer")

    monkeypatch.setattr(workflow_journal, "_connect_event", fail_too_new)
    with pytest.raises(schema_migrations.SchemaTooNewError):
        reader("guard-test")


@pytest.mark.parametrize(
    "error,advice",
    [
        (schema_migrations.SchemaTooNewError, "restart this process"),
        (schema_migrations.SchemaRetryableError, "retry"),
    ],
)
def test_http_schema_refusal_hides_path_and_lock_holder(tmp_path, error, advice):
    import asyncio

    from fastapi import Request

    from cli_agent_orchestrator.api.main import _schema_refused

    request = Request(
        {"type": "http", "method": "GET", "path": "/workflows/runs/guard-test", "headers": []}
    )
    database_path = tmp_path / "private.db"
    response = asyncio.run(
        _schema_refused(request, error(f"{database_path}: pid 42 phase migrate"))
    )
    detail = response.body.decode()
    assert response.status_code == 503
    assert advice in detail
    assert str(database_path) not in detail
    assert "pid 42" not in detail
    assert "phase migrate" not in detail


def test_memory_cli_maps_unreadable_database_to_click_error(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory

    path = tmp_path / "corrupt.db"
    path.write_bytes(b"not a sqlite database")
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    result = CliRunner().invoke(memory, ["list"])
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "not a database" in result.output


@pytest.mark.parametrize(
    "writer", [workflow_journal._connect, workflow_journal._connect_event, approval_store._connect]
)
def test_lazy_writers_refuse_before_migration(versioned_db, writer):
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
        writer()
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='workflow_run'"
            ).fetchone()
            is None
        )


def test_engine_refuses_reused_connection_after_upgrade(versioned_db):
    engine = create_engine(f"sqlite:///{versioned_db}")
    database.guard_engine(engine)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        _stamp_future(versioned_db)
        before = hashlib.sha256(versioned_db.read_bytes()).digest()
        with pytest.raises(schema_migrations.SchemaTooNewError, match="restart"):
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    finally:
        engine.dispose()


def test_memory_store_refuses_before_creating_file(versioned_db, tmp_path):
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    memory_dir = tmp_path / "wiki"
    service = MemoryService(base_dir=memory_dir)
    with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
        asyncio.run(service.store("Important note", scope="global", key="important-note"))
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    assert not list(memory_dir.rglob("*.md")) if memory_dir.exists() else True


def test_memory_store_checks_injected_engine_path(versioned_db, tmp_path, monkeypatch):
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "other.db")
    engine = create_engine(f"sqlite:///{versioned_db}")
    memory_dir = tmp_path / "wiki"
    try:
        service = MemoryService(base_dir=memory_dir, db_engine=engine)
        with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
            asyncio.run(service.store("Important note", scope="global", key="important-note"))
        assert not list(memory_dir.rglob("*.md")) if memory_dir.exists() else True
        assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    finally:
        engine.dispose()


def test_in_memory_engine_ignores_unrelated_file_version(versioned_db, tmp_path):
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    engine = create_engine("sqlite://")
    database.guard_engine(engine)
    service = MemoryService(base_dir=tmp_path / "wiki", db_engine=engine)
    wiki_path = service.get_wiki_path("global", None, "preserved")
    wiki_path.parent.mkdir(parents=True, exist_ok=True)
    wiki_path.write_text("Important note")
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        result = asyncio.run(service.forget("preserved", scope="global", target="native"))
        assert bool(result)
        assert not wiki_path.exists()
        assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    finally:
        engine.dispose()


def test_local_gateway_refuses_before_creating_file(versioned_db, tmp_path, monkeypatch):
    monkeypatch.delenv("CAO_MEMORY_API_URL", raising=False)
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    memory_dir = tmp_path / "wiki"
    monkeypatch.setattr(memory_gateway, "MemoryService", lambda: MemoryService(base_dir=memory_dir))
    with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
        asyncio.run(
            memory_gateway.store_memory(
                content="Important note",
                scope="global",
                memory_type="project",
                key="important-note",
                tags="",
                terminal_context=None,
            )
        )
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    assert not list(memory_dir.rglob("*.md")) if memory_dir.exists() else True


@pytest.mark.parametrize("through_gateway", [False, True])
def test_forget_refuses_without_deleting_wiki_file(
    versioned_db, tmp_path, monkeypatch, through_gateway
):
    monkeypatch.delenv("CAO_MEMORY_API_URL", raising=False)
    service = MemoryService(base_dir=tmp_path / "wiki")
    wiki_path = service.get_wiki_path("global", None, "preserved")
    wiki_path.parent.mkdir(parents=True, exist_ok=True)
    wiki_path.write_text("Important note")
    monkeypatch.setattr(memory_gateway, "MemoryService", lambda: service)
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
        if through_gateway:
            asyncio.run(
                memory_gateway.forget_memory(key="preserved", scope="global", terminal_context=None)
            )
        else:
            asyncio.run(service.forget("preserved", scope="global"))
    assert wiki_path.read_text() == "Important note"
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before


def test_guard_allows_missing_and_lazy_only_database(tmp_path):
    path = tmp_path / "lazy.db"
    schema_migrations.require_writable_path(path)
    assert not path.exists()
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE workflow_run (run_id TEXT)")
    schema_migrations.require_writable_path(path)


@pytest.mark.parametrize(
    "writer",
    [
        lambda: workflow_journal.delete_run("unknown"),
        lambda: approval_store.grant("plan-v1:test", "tester"),
        lambda: workflow_service.update_run_generation("unknown", "new"),
        workflow_spec_service._connect,
    ],
)
def test_remaining_raw_writers_refuse_without_changes(versioned_db, writer):
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
        writer()
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before


def test_reconciliation_refuses_before_index_migration(versioned_db):
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    service = MemoryReconciliationService()
    service._strict_index = True
    with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
        service._ensure_null_scope_unique_index()
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before


def test_guard_refuses_future_schema_and_maps_sqlite_errors(versioned_db, monkeypatch):
    _stamp_future(versioned_db)
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        with pytest.raises(schema_migrations.SchemaTooNewError):
            schema_migrations._classify(connection)
        with pytest.raises(schema_migrations.SchemaTooNewError) as guard:
            schema_migrations.require_writable(connection, versioned_db)
        assert "future-writer" in str(guard.value)
        assert "restart this process with the installed CAO" in str(guard.value)
        assert "restore" not in str(guard.value).lower()
        monkeypatch.setattr(
            schema_migrations,
            "_check_record_rows",
            lambda rows: (_ for _ in ()).throw(sqlite3.OperationalError("test read failure")),
        )
        with pytest.raises(schema_migrations.SchemaRetryableError, match="test read failure"):
            schema_migrations.require_writable(connection, versioned_db)


def test_checked_raw_connection_closes_on_refusal(versioned_db, monkeypatch):
    _stamp_future(versioned_db)
    real_connect = sqlite3.connect
    opened = []

    def recording_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(schema_migrations.sqlite3, "connect", recording_connect)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    with pytest.raises(schema_migrations.SchemaTooNewError):
        schema_migrations.connect_checked(versioned_db)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before


def test_rerunnable_started_is_allowed(versioned_db):
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute("UPDATE cao_schema_migrations SET state='started', applied_at=NULL")
        schema_migrations.require_writable(connection, versioned_db)


def test_interrupted_nonrerunnable_is_refused(versioned_db, monkeypatch):
    second = schema_migrations.Migration(2, "unfinished", lambda connection: None, True, False)
    monkeypatch.setattr(schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, second))
    monkeypatch.setattr(schema_migrations, "HEAD", 2)
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'unfinished', 'started', 'future', 'now', NULL, 'backup.db')"
        )
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    with pytest.raises(schema_migrations.MigrationInterruptedError, match="backup.db") as refusal:
        schema_migrations.require_writable_path(versioned_db)
    assert "Migration 2 was interrupted; restore backup.db" in str(refusal.value)
    assert "retry" not in str(refusal.value).lower()
    assert "must be restarted" not in str(refusal.value)
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before


def test_nonrerunnable_migration_held_lock_advises_retry_not_restore(versioned_db, monkeypatch):
    second = schema_migrations.Migration(2, "unfinished", lambda connection: None, True, False)
    monkeypatch.setattr(schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, second))
    monkeypatch.setattr(schema_migrations, "HEAD", 2)
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'unfinished', 'started', 'future', 'now', NULL, 'backup.db')"
        )
    lock_path = versioned_db.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.write(descriptor, b"migration applying")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(schema_migrations.MigrationInterruptedError) as refusal:
            schema_migrations.require_writable_path(versioned_db)
        assert "migration 2 in progress" in str(refusal.value).lower()
        assert "migration applying" in str(refusal.value)
        assert "retry when it finishes" in str(refusal.value)
        assert "restore" not in str(refusal.value).lower()
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_completed_migration_between_read_and_probe_is_allowed(versioned_db, monkeypatch):
    second = schema_migrations.Migration(2, "unfinished", lambda connection: None, False, False)
    monkeypatch.setattr(schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, second))
    monkeypatch.setattr(schema_migrations, "HEAD", 2)
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'unfinished', 'started', 'future', 'now', NULL, 'backup.db')"
        )
    lock_path = versioned_db.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    real_flock = fcntl.flock
    real_connect = sqlite3.connect
    real_check = schema_migrations._check_record_rows
    checks = 0
    reads = 0
    completed = False

    class CheckingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal reads
            if sql.startswith("SELECT version, name, state, cao_version, backup_path"):
                reads += 1
                if reads == 2:
                    with pytest.raises(BlockingIOError):
                        real_flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return super().execute(sql, *args, **kwargs)

    def checking_connect(*args, **kwargs):
        return real_connect(*args, factory=CheckingConnection, **kwargs)

    def finish_before_probe(probed_descriptor, operation):
        nonlocal completed
        if operation == fcntl.LOCK_SH | fcntl.LOCK_NB and not completed:
            completed = True
            with real_connect(versioned_db) as connection:
                connection.execute(
                    "UPDATE cao_schema_migrations SET state='applied', applied_at='now' "
                    "WHERE version=2"
                )
        return real_flock(probed_descriptor, operation)

    def check_while_locked(rows):
        nonlocal checks
        checks += 1
        if checks == 2:
            with pytest.raises(BlockingIOError):
                real_flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return real_check(rows)

    monkeypatch.setattr(schema_migrations.fcntl, "flock", finish_before_probe)
    monkeypatch.setattr(schema_migrations.sqlite3, "connect", checking_connect)
    monkeypatch.setattr(schema_migrations, "_check_record_rows", check_while_locked)
    try:
        schema_migrations.require_writable_path(versioned_db)
    finally:
        os.close(descriptor)
    assert completed
    assert reads == 2
    assert checks == 2


def test_interrupted_migration_without_lock_file_is_schema_refusal(versioned_db, monkeypatch):
    second = schema_migrations.Migration(2, "unfinished", lambda connection: None, False, False)
    monkeypatch.setattr(schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, second))
    monkeypatch.setattr(schema_migrations, "HEAD", 2)
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'unfinished', 'started', 'future', 'now', NULL, 'backup.db')"
        )
    lock_path = versioned_db.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    real_open = os.open

    def readonly_lock_open(path, flags, *args, **kwargs):
        if path == lock_path and flags & (os.O_CREAT | os.O_RDWR):
            raise PermissionError("database directory is read-only")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(schema_migrations.os, "open", readonly_lock_open)
    with pytest.raises(schema_migrations.MigrationInterruptedError, match="restore backup.db"):
        schema_migrations.require_writable_path(versioned_db)
    assert not lock_path.exists()


def test_history_gap_does_not_advise_restart(versioned_db, monkeypatch):
    second = schema_migrations.Migration(2, "second", lambda connection: None, True, False)
    third = schema_migrations.Migration(3, "third", lambda connection: None, True, False)
    monkeypatch.setattr(
        schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, second, third)
    )
    monkeypatch.setattr(schema_migrations, "HEAD", 3)
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (3, 'third', 'applied', 'test', 'now', 'now', NULL)"
        )
    with pytest.raises(schema_migrations.SchemaTooNewError, match="gap") as refusal:
        schema_migrations.require_writable_path(versioned_db)
    assert "must be restarted" not in str(refusal.value)


@pytest.fixture
def current_db(tmp_path, monkeypatch):
    path = tmp_path / "current.db"
    engine = use_database_file(monkeypatch, path)
    try:
        database.guard_engine(engine)
        schema_migrations.migrate(caller="server")
        yield path, engine
    finally:
        engine.dispose()


def test_nonrerunnable_migration_can_use_guarded_engine(current_db, monkeypatch):
    path, engine = current_db

    def apply_step(connection):
        with ThreadPoolExecutor(max_workers=1) as worker:
            with pytest.raises(schema_migrations.MigrationInterruptedError):
                worker.submit(schema_migrations.require_writable_path, path).result()
        with engine.connect() as checked_out:
            checked_out.execute(text("SELECT 1"))
        with schema_migrations.connect_checked(path) as checked:
            checked.execute("SELECT 1")
        schema_migrations.require_writable_path(path)
        connection.execute("CREATE TABLE migration_probe (id INTEGER)")

    version = schema_migrations.HEAD + 1
    step = schema_migrations.Migration(version, "orm_step", apply_step, False, False)
    monkeypatch.setattr(schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, step))
    monkeypatch.setattr(schema_migrations, "HEAD", version)
    schema_migrations.migrate()
    with closing_transaction(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT state FROM cao_schema_migrations WHERE version=?", (version,)
        ).fetchone() == ("applied",)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(?, 'future', 'applied', 'future-writer', 'now', 'now', NULL)",
            (version + 1,),
        )
    with pytest.raises(schema_migrations.SchemaTooNewError):
        with engine.connect() as checked_out:
            checked_out.execute(text("SELECT 1"))


def test_migration_skip_does_not_escape_to_task_or_thread(current_db, monkeypatch):
    path, _ = current_db
    proceed = threading.Event()
    created = []

    async def check_later():
        schema_migrations.require_writable_path(path)

    def check_inherited_context():
        assert proceed.wait(timeout=10)
        schema_migrations.require_writable_path(path)

    async def run_migration():
        with ThreadPoolExecutor(max_workers=1) as worker:

            def apply_step(connection):
                created.append(asyncio.create_task(check_later()))
                created.append(
                    worker.submit(contextvars.copy_context().run, check_inherited_context)
                )
                connection.execute("CREATE TABLE context_probe (id INTEGER)")

            version = schema_migrations.HEAD + 1
            step = schema_migrations.Migration(version, "context_step", apply_step, False, False)
            monkeypatch.setattr(
                schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, step)
            )
            monkeypatch.setattr(schema_migrations, "HEAD", version)
            try:
                schema_migrations.migrate()
                with closing_transaction(sqlite3.connect(path)) as connection:
                    connection.execute(
                        "INSERT INTO cao_schema_migrations VALUES "
                        "(?, 'future', 'applied', 'future-writer', 'now', 'now', NULL)",
                        (version + 1,),
                    )
                proceed.set()
                with pytest.raises(schema_migrations.SchemaTooNewError):
                    await created[0]
                with pytest.raises(schema_migrations.SchemaTooNewError):
                    created[1].result(timeout=10)
            finally:
                proceed.set()

    asyncio.run(run_migration())


def test_cli_refuses_all_subcommands_but_allows_help(versioned_db):
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory

    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    commands = [
        ["repair"],
        ["list"],
        ["show", "note"],
        ["delete", "note"],
        ["clear", "--scope", "global"],
        ["lint"],
        ["compact"],
        ["heal"],
        ["export", "--scope", "global", "-o", "output.json"],
        ["import", "missing.json", "--scope", "global"],
        ["promote", "test-agent"],
        ["vault", "status"],
        ["vault", "scan"],
        ["vault", "reconcile"],
        ["vault", "rebuild"],
        ["vault", "migrate", "--scope", "global"],
        ["relationships", "list"],
        ["relationships", "inspect", "example"],
        ["relationships", "promote", "example"],
        ["relationships", "reject", "example"],
    ]
    for command in commands:
        result = CliRunner().invoke(memory, command)
        assert result.exit_code != 0, (command, result.output)
        assert "upgrade CAO" in result.output, (command, result.output)
        assert "Traceback" not in result.output
        assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    assert CliRunner().invoke(memory, ["list", "--help"]).exit_code == 0


def test_cli_maps_interrupted_migration_to_click_exception(versioned_db, monkeypatch):
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory

    second = schema_migrations.Migration(2, "unfinished", lambda connection: None, True, False)
    monkeypatch.setattr(schema_migrations, "MIGRATIONS", (*schema_migrations.MIGRATIONS, second))
    monkeypatch.setattr(schema_migrations, "HEAD", 2)
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'unfinished', 'started', 'future', 'now', NULL, 'backup.db')"
        )
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    result = CliRunner().invoke(memory, ["list"])
    assert result.exit_code == 1
    assert "Migration 2 was interrupted; restore backup.db" in result.output
    assert "retry" not in result.output.lower()
    assert "Traceback" not in result.output
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
