import asyncio
import hashlib
import sqlite3

import pytest
from sqlalchemy import create_engine, text

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database, schema_migrations
from cli_agent_orchestrator.services import approval_store, workflow_journal
from cli_agent_orchestrator.services.memory_service import MemoryService


@pytest.fixture
def versioned_db(tmp_path, monkeypatch):
    path = tmp_path / "versioned.db"
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(approval_store, "DATABASE_FILE", path)
    with sqlite3.connect(path) as connection:
        connection.execute(schema_migrations.CREATE_RECORD)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (1, 'baseline_2_5', 'applied', "
            "'3.0', 'now', 'now', NULL)"
        )
    return path


def _stamp_future(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (2, 'future', 'applied', "
            "'future-writer', 'now', 'now', NULL)"
        )


@pytest.mark.parametrize("writer", [workflow_journal._connect, workflow_journal._connect_event, approval_store._connect])
def test_lazy_writers_refuse_before_migration(versioned_db, writer):
    _stamp_future(versioned_db)
    before = hashlib.sha256(versioned_db.read_bytes()).digest()
    with pytest.raises(schema_migrations.SchemaTooNewError, match="upgrade CAO"):
        writer()
    assert hashlib.sha256(versioned_db.read_bytes()).digest() == before
    with sqlite3.connect(versioned_db) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name='workflow_run'"
        ).fetchone() is None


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


def test_guard_allows_missing_and_lazy_only_database(tmp_path):
    path = tmp_path / "lazy.db"
    schema_migrations.require_writable_path(path)
    assert not path.exists()
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE workflow_run (run_id TEXT)")
    schema_migrations.require_writable_path(path)
