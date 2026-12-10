"""Read-only schema diagnostics and explicit backup retention."""

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager

import pytest
from click.testing import CliRunner
from pytest import fixture

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.clients import schema_migrations as migrations

parametrize = pytest.mark.parametrize


@fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "db" / "cao.db"
    path.parent.mkdir()
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    return path


def invoke(*args):
    return CliRunner().invoke(cli, ["db", *args])


def record(path, version=1, state="applied", backup_path=None, name="baseline_2_5"):
    with sqlite3.connect(path) as connection:
        connection.execute(migrations.CREATE_RECORD)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (?, ?, ?, ?, ?, ?, ?)",
            (version, name, state, "2.5.4", "start", "end", backup_path),
        )


@parametrize(
    ("layout", "classification"),
    [
        ("fresh", "fresh"),
        ("legacy", "legacy"),
        ("versioned", "v1"),
        ("newer", "too new"),
        ("foreign", "foreign"),
        ("started", "interrupted (rerunnable: the next start re-runs it)"),
    ],
)
def test_status_classifies_without_changing_file_or_lock(
    db_path, monkeypatch, layout, classification
):
    with sqlite3.connect(db_path) as connection:
        if layout in ("legacy", "versioned", "newer", "started"):
            connection.execute("CREATE TABLE terminals (id INTEGER)")
        elif layout == "foreign":
            connection.execute("CREATE TABLE alien (id INTEGER)")
    if layout in ("versioned", "newer", "started"):
        record(
            db_path, 2 if layout == "newer" else 1, "started" if layout == "started" else "applied"
        )
    before = (hashlib.sha256(db_path.read_bytes()).hexdigest(), db_path.stat().st_mtime_ns)

    def no_lock(*args, **kwargs):
        pytest.fail("status acquired migration lock")

    monkeypatch.setattr(migrations, "_migration_lock", no_lock)
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["classification"] == classification
    assert data["path"] == str(db_path)
    assert data["head"] == 1
    assert isinstance(data["records"], list)
    assert isinstance(data["pending"], list)
    assert isinstance(data["backups"], list)
    assert (hashlib.sha256(db_path.read_bytes()).hexdigest(), db_path.stat().st_mtime_ns) == before
    assert not (db_path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME).exists()


def test_status_distinguishes_non_rerunnable_started_step(db_path, monkeypatch):
    step = migrations.Migration(2, "second", lambda connection: None, True, False)
    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
    monkeypatch.setattr(migrations, "HEAD", 2)
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE terminals (id INTEGER)")
    record(db_path, 2, "started", "backup.db", "second")
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["classification"] == (
        "interrupted (not rerunnable: restore from the backup)"
    )


def test_status_without_database(db_path):
    result = invoke("status")
    assert result.exit_code == 0
    assert "no database yet" in result.output
    assert not db_path.exists()


def test_status_opens_sqlite_read_only(db_path, monkeypatch):
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE terminals (id INTEGER)")
    original = sqlite3.connect

    def read_only_connect(database, *args, **kwargs):
        assert str(database).endswith("?mode=ro")
        assert kwargs.get("uri") is True
        return original(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only_connect)
    assert invoke("status", "--json").exit_code == 0


def test_backups_dry_run_and_apply_preserves_references(db_path, monkeypatch, tmp_path):
    record(db_path, state="started", backup_path=str(db_path.parent / "backups" / "old.db"))
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "CREATE TABLE cao_schema_migration_backups (target_version INTEGER, from_version INTEGER, "
            "backup_path TEXT, change_counter INTEGER)"
        )
        connection.execute(
            "INSERT INTO cao_schema_migration_backups VALUES (1, 0, ?, 0)",
            (str(db_path.parent / "backups" / "middle.db"),),
        )
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir()
    outside = tmp_path / "outside.db"
    outside.write_text("outside")
    for name in ("old.db", "middle.db", "new.db", "newest.db"):
        (backup_dir / name).write_text(name)
    (backup_dir / "link.db").symlink_to(outside)
    for index, name in enumerate(("old.db", "middle.db", "new.db", "newest.db")):
        os.utime(backup_dir / name, (index + 100, index + 100))
    dry = invoke("backups", "--keep", "1")
    assert dry.exit_code == 0, dry.output
    assert all(
        (backup_dir / name).exists() for name in ("old.db", "middle.db", "new.db", "newest.db")
    )
    assert "new.db" in dry.output
    original = migrations._migration_lock
    active = False

    @contextmanager
    def checked_lock(path):
        nonlocal active
        with original(path) as descriptor:
            active = True
            yield descriptor
            active = False

    original_unlink = os.unlink

    def checked_unlink(path, *args, **kwargs):
        assert active
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(migrations, "_migration_lock", checked_lock)
    monkeypatch.setattr(os, "unlink", checked_unlink)
    applied = invoke("backups", "--keep", "1", "--apply")
    assert applied.exit_code == 0, applied.output
    assert not (backup_dir / "new.db").exists()
    assert all((backup_dir / name).exists() for name in ("old.db", "middle.db", "newest.db"))
    assert (backup_dir / "link.db").is_symlink()
    assert outside.read_text() == "outside"


def test_backups_rejects_zero(db_path):
    result = invoke("backups", "--keep", "0", "--apply")
    assert result.exit_code != 0
