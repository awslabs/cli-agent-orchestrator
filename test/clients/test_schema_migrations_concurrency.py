"""The schema lock serializes processes and prevents partial upgrades."""

import fcntl
import multiprocessing
import os
import sqlite3
import threading
import time
from pathlib import Path
from test.fixtures.database_file import legacy_schema  # noqa: F401

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as database_module
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

ORIGINAL_ENGINE = database_module.engine


@pytest.fixture(autouse=True)
def engine_is_restored_after_test(monkeypatch):
    original_engine = database_module.engine
    yield
    monkeypatch.undo()
    assert database_module.engine is original_engine


def _initialize(path):
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.clients import database

    constants.DATABASE_FILE = path
    database.engine = create_engine(f"sqlite:///{path}")
    database.init_db()


def _guarded_writer_after_upgrade(path, channel):
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.clients import database, schema_migrations
    from cli_agent_orchestrator.services import workflow_journal

    constants.DATABASE_FILE = path
    schema_migrations.MIGRATIONS = schema_migrations.MIGRATIONS[:1]
    schema_migrations.HEAD = 1
    engine = create_engine(f"sqlite:///{path}")
    database.guard_engine(engine)
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
    with workflow_journal._connect() as connection:
        connection.execute("SELECT 1")
    channel.send("ready")
    channel.recv()
    outcomes = []
    for operation in (engine.connect, workflow_journal._connect):
        try:
            connection = operation()
            connection.close()
            outcomes.append("allowed")
        except schema_migrations.SchemaTooNewError:
            outcomes.append("refused")
    channel.send(outcomes)
    engine.dispose()


def test_existing_process_refuses_later_upgrade(tmp_path):
    path = tmp_path / "upgrade.db"
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute(migrations.CREATE_RECORD)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(1, 'baseline_2_5', 'applied', '3.0', 'now', 'now', NULL)"
        )
    local, remote = multiprocessing.get_context("spawn").Pipe()
    process = multiprocessing.get_context("spawn").Process(
        target=_guarded_writer_after_upgrade, args=(path, remote)
    )
    process.start()
    try:
        assert local.poll(30) and local.recv() == "ready"
        with closing_transaction(sqlite3.connect(path)) as connection:
            connection.execute(
                "INSERT INTO cao_schema_migrations VALUES "
                "(2, ?, 'applied', 'new-writer', 'now', 'now', NULL)",
                (migrations.OWNERSHIP.name,),
            )
        local.send("continue")
        assert local.poll(30) and local.recv() == ["refused", "refused"]
    finally:
        process.join(timeout=30)
        if process.is_alive():
            process.terminate()
            process.join(timeout=30)
    assert process.exitcode == 0


@pytest.fixture
def isolated_database(monkeypatch, legacy_schema):
    engines = []

    def initialize(path):
        engine = create_engine(f"sqlite:///{path}")
        engines.append(engine)
        monkeypatch.setattr(database_module, "engine", engine)
        monkeypatch.setattr(database_module, "SessionLocal", sessionmaker(bind=engine))
        database_module.init_db()

    yield initialize
    for engine in engines:
        engine.dispose()


def test_eight_processes_take_one_backup(tmp_path, monkeypatch):
    path = tmp_path / "shared.db"
    with closing_transaction(sqlite3.connect(path)) as connection:
        fixture = Path(__file__).resolve().parents[1] / "fixtures/db_schemas/v2.5.5.sql"
        connection.executescript(fixture.read_text())
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    processes = [
        multiprocessing.get_context("spawn").Process(target=_initialize, args=(path,))
        for _ in range(8)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=90)
        assert process.exitcode == 0
    with closing_transaction(sqlite3.connect(path)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM cao_schema_migrations WHERE state='applied'"
            ).fetchone()[0]
            == 2
        )
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1


def test_lock_timeout_names_lock(tmp_path, monkeypatch, isolated_database):
    path = tmp_path / "shared.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    monkeypatch.setattr(migrations, "SCHEMA_MIGRATE_LOCK_TIMEOUT_S", 0.1)
    lock_path = tmp_path / ".schema-migrate.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(migrations.MigrationLockTimeout, match="schema-migrate.lock"):
            isolated_database(path)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
    isolated_database(path)


def test_server_lock_blocks_post_baseline_cli(tmp_path, monkeypatch, isolated_database):
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands import task as task_cli

    path = tmp_path / "shared.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    isolated_database(path)
    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (
            *migrations.MIGRATIONS,
            migrations.Migration(2, "test", lambda connection: None, True, False),
        ),
    )
    monkeypatch.setattr(migrations, "HEAD", 2)
    server_lock_path = tmp_path / "server.lock"
    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.server_lock.SERVER_LOCK_FILE", server_lock_path
    )
    descriptor = os.open(server_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(migrations.ServerRunningError, match="restart cao-server"):
            database_module.init_db()
        monkeypatch.setattr(task_cli, "is_tasks_enabled", lambda: True)
        result = CliRunner().invoke(task_cli.task, ["list"])
        assert result.exit_code == 1 and result.output.startswith("Error: restart cao-server")
        database_module.init_db(caller="server")
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_server_lock_does_not_block_baseline_cli(tmp_path, monkeypatch, isolated_database):
    path = tmp_path / "shared.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    isolated_database(path)
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute("DELETE FROM cao_schema_migrations")
    server_lock_path = tmp_path / "server.lock"
    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.server_lock.SERVER_LOCK_FILE", server_lock_path
    )
    descriptor = os.open(server_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        database_module.init_db()
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_transactional_step_never_loses_concurrent_writer(tmp_path, monkeypatch, isolated_database):
    path = tmp_path / "shared.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    isolated_database(path)
    writer_result = []
    writer = None

    def insert_writer():
        try:
            with closing_transaction(sqlite3.connect(path, timeout=0.1)) as connection:
                connection.execute(
                    "INSERT INTO terminals (id, tmux_session, tmux_window, provider, "
                    "agent_profile) VALUES ('writer', 'session', 'window', 'codex', 'developer')"
                )
            writer_result.append("committed")
        except sqlite3.OperationalError as error:
            writer_result.append(str(error))

    def second(connection):
        nonlocal writer
        connection.execute("ALTER TABLE terminals ADD COLUMN test_v2 TEXT")
        writer = threading.Thread(target=insert_writer)
        writer.start()
        time.sleep(0.2)

    monkeypatch.setattr(
        migrations,
        "MIGRATIONS",
        (*migrations.MIGRATIONS, migrations.Migration(2, "test", second, True, False)),
    )
    monkeypatch.setattr(migrations, "HEAD", 2)
    database_module.init_db()
    assert writer is not None
    writer.join(timeout=5)
    assert writer_result == ["committed"] or writer_result == ["database is locked"]
    with closing_transaction(sqlite3.connect(path)) as connection:
        ids = {row[0] for row in connection.execute("SELECT id FROM terminals")}
    assert ("writer" in ids) == (writer_result == ["committed"])


def test_in_process_initialization_does_not_leak_engine():
    assert database_module.engine is ORIGINAL_ENGINE
