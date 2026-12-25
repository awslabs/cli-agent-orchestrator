"""Read-only schema diagnostics and explicit backup retention."""

import hashlib
import json
import os
import sqlite3
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from pytest import fixture

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.commands import db as db_commands
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.utils import server_lock
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

parametrize = pytest.mark.parametrize


def snapshot(path, index):
    return path.parent / "backups" / f"{path.stem}.v0-to-v1.20261201T0000{index:08d}Z.db"


@fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "db" / "cao.db"
    path.parent.mkdir()
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    return path


def invoke(*args):
    return CliRunner().invoke(cli, ["db", *args])


def record(path, version=1, state="applied", backup_path=None, name="baseline_2_5"):
    with closing_transaction(sqlite3.connect(path)) as connection:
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
    with closing_transaction(sqlite3.connect(db_path)) as connection:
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
    if layout in ("newer", "foreign"):
        assert data["pending"] == []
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
    with closing_transaction(sqlite3.connect(db_path)) as connection:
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
    assert json.loads(invoke("status", "--json").output)["pending"] == [
        {"version": 1, "name": "baseline_2_5"}
    ]


def test_status_does_not_create_database_directory(tmp_path, monkeypatch):
    directory = tmp_path / "absent" / "db"
    monkeypatch.setattr(constants, "DATABASE_FILE", directory / "cao.db")
    for args in (("status",), ("status", "--json")):
        result = invoke(*args)
        assert result.exit_code == 0, result.output
        assert not directory.exists()


@parametrize(
    ("contents", "classification"),
    [(b"not a sqlite database", "foreign"), (None, "foreign")],
)
def test_status_reports_unreadable_or_malformed_database(db_path, contents, classification):
    if contents is None:
        with closing_transaction(sqlite3.connect(db_path)) as connection:
            connection.execute("CREATE TABLE cao_schema_migrations (version INTEGER)")
    else:
        db_path.write_bytes(contents)
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["classification"] == classification
    assert data["error"]
    assert "restore a known-good backup" in data["error"]
    assert data["pending"] == []
    assert data["path"] == str(db_path)


def test_status_keeps_retryable_sqlite_failure_unreadable(db_path, monkeypatch):
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE terminals (id INTEGER)")
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY

    def classify(connection, path):
        raise migrations._schema_read_error(busy, path)

    def records(connection):
        raise busy

    monkeypatch.setattr(migrations, "_classify_safe", classify)
    monkeypatch.setattr(db_commands, "_records", records)
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["classification"] == "unreadable"
    assert "retry when SQLite is available" in data["error"]


def test_status_keeps_too_new_when_migration_records_are_malformed(db_path):
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "CREATE TABLE cao_schema_migrations (version INTEGER, name TEXT, state TEXT, "
            "cao_version TEXT, backup_path TEXT)"
        )
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES (99, 'future', 'applied', 'future', NULL)"
        )
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["classification"] == "too new"
    assert data["pending"] == []


def test_status_records_busy_after_classification_is_unreadable(db_path, monkeypatch):
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE terminals (id INTEGER)")
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY

    def busy_records(connection):
        raise busy

    monkeypatch.setattr(db_commands, "_records", busy_records)
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["classification"] == "unreadable"
    assert "retry when SQLite is available" in data["error"]


def test_status_preserves_backup_listing_and_schema_errors(db_path, monkeypatch):
    db_path.write_text("not sqlite")

    def unreadable_backups(path):
        raise PermissionError("backups directory inaccessible")

    monkeypatch.setattr(db_commands, "_backups", unreadable_backups)
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["classification"] == "foreign"
    assert data["backups"] == []
    assert "backups directory inaccessible" in data["error"]
    assert "restore a known-good backup" in data["error"]


def test_status_real_sqlite_write_lock_is_unreadable(db_path):
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE terminals (id INTEGER)")
    with closing_transaction(sqlite3.connect(db_path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("INSERT INTO terminals VALUES (1)")
        result = invoke("status", "--json")
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["classification"] == "unreadable"
        assert "retry when SQLite is available" in data["error"]
        writer.rollback()


def test_status_json_documentation_lists_fields_and_classifications(db_path):
    docs = (Path(__file__).parents[2] / "docs" / "updating.md").read_text()
    for field in json.loads(invoke("status", "--json").output):
        assert f"| `{field}` |" in docs
    for classification in (
        "no database yet",
        "fresh",
        "legacy",
        "vN",
        "too new",
        "foreign",
        "unreadable",
        "interrupted (rerunnable: the next start re-runs it)",
        "interrupted (not rerunnable: restore from the backup)",
    ):
        assert f"- `{classification}`" in docs
    assert "not a SQLite database" in docs
    assert "unknown step name" in docs
    assert "retryable SQLite errors" in docs


def test_status_labels_stale_lock_records(db_path, monkeypatch):
    lock = db_path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    lock.write_text("pid 999999999, phase applying v1")
    holder = server_lock.ServerLockHolder(
        pid=999999999, port=9889, started_at="today", version="v1"
    )
    monkeypatch.setattr(server_lock, "read_holder", lambda path: holder)
    result = invoke("status")
    assert result.exit_code == 0, result.output
    assert "last recorded" in result.output.lower()
    assert "pid 999999999" in result.output
    json_result = invoke("status", "--json")
    data = json.loads(json_result.output)
    assert data["migration_lock_alive"] is False
    assert data["server_lock_alive"] is False


def test_status_ignores_deeply_nested_server_lock_json(db_path, monkeypatch):
    lock = db_path.parent / "server.lock"
    lock.write_text("[" * 200000 + "]" * 200000)
    monkeypatch.setattr(server_lock, "SERVER_LOCK_FILE", lock)
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["server_lock_holder"] is None
    assert data["server_lock_alive"] is None


def test_status_reports_living_recorded_pid(db_path, monkeypatch):
    lock = db_path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    lock.write_text(f"pid {os.getpid()}, phase checking")
    monkeypatch.setattr(
        server_lock,
        "read_holder",
        lambda path: server_lock.ServerLockHolder(
            pid=os.getpid(), port=9889, started_at="today", version="v1"
        ),
    )
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["migration_lock_alive"] is True
    assert data["server_lock_alive"] is True


def test_out_of_range_lock_pids_do_not_refuse_status(db_path, monkeypatch):
    huge_pid = 10**30
    lock = db_path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    lock.write_text(f"pid {huge_pid}, phase checking")
    monkeypatch.setattr(
        server_lock,
        "read_holder",
        lambda path: server_lock.ServerLockHolder(
            pid=huge_pid, port=9889, started_at="today", version="v1"
        ),
    )
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["migration_lock_alive"] is None
    assert data["server_lock_alive"] is None


def test_extremely_long_lock_pid_does_not_refuse_status(db_path):
    lock = db_path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    lock.write_text(f"pid {'9' * 4400}, phase checking")
    result = invoke("status", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["migration_lock_alive"] is None


def test_lock_pid_respects_lower_python_integer_digit_limit(db_path):
    lock = db_path.parent / constants.SCHEMA_MIGRATE_LOCK_NAME
    lock.write_text(f"pid {'9' * 1000}, phase checking")
    original_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        result = invoke("status", "--json")
    finally:
        sys.set_int_max_str_digits(original_limit)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["migration_lock_alive"] is None


def test_status_opens_sqlite_read_only(db_path, monkeypatch):
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE terminals (id INTEGER)")
    original = sqlite3.connect

    def read_only_connect(database, *args, **kwargs):
        assert str(database).endswith("?mode=ro")
        assert kwargs.get("uri") is True
        return original(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only_connect)
    assert invoke("status", "--json").exit_code == 0


def test_backups_dry_run_and_apply_preserves_references(db_path, monkeypatch, tmp_path):
    old, middle, new, newest = [snapshot(db_path, index) for index in range(1, 5)]
    record(db_path, state="started", backup_path=str(old))
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "CREATE TABLE cao_schema_migration_backups (target_version INTEGER, from_version INTEGER, "
            "backup_path TEXT, change_counter INTEGER)"
        )
        connection.execute(
            "INSERT INTO cao_schema_migration_backups VALUES (1, 0, ?, 0)",
            (str(middle),),
        )
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir()
    outside = tmp_path / newest.name
    outside.write_text("outside")
    for index, candidate in enumerate((old, middle, new, newest)):
        candidate.write_text(str(index))
        os.utime(candidate, (index + 100, index + 100))
    link = snapshot(db_path, 0)
    link.symlink_to(outside)
    os.utime(link, (50, 50), follow_symlinks=False)
    dry = invoke("backups", "--keep", "1")
    assert dry.exit_code == 0, dry.output
    assert all(candidate.exists() for candidate in (old, middle, new, newest))
    assert f"would delete: {new} " in dry.output
    assert f"keep: {old} " in dry.output
    assert f"keep: {middle} " in dry.output
    assert f"keep: {newest} " in dry.output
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
    assert not new.exists()
    assert all(candidate.exists() for candidate in (old, middle, newest))
    assert link.is_symlink()
    assert outside.read_text() == "outside"


def test_moved_home_preserves_started_and_backup_table_references(db_path):
    first, second, newest = [snapshot(db_path, index) for index in range(3)]
    first.parent.mkdir()
    for candidate in (first, second, newest):
        candidate.write_text("snapshot")
    previous_directory = db_path.parent.parent / "previous-db" / "backups"
    record(
        db_path,
        state="started",
        backup_path=str(previous_directory / first.name),
    )
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE cao_schema_migration_backups (backup_path TEXT)")
        connection.execute(
            "INSERT INTO cao_schema_migration_backups VALUES (?)",
            (str(previous_directory / second.name),),
        )
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code == 0, result.output
    assert all(candidate.exists() for candidate in (first, second, newest))


def test_handmade_file_does_not_take_snapshot_slot(db_path):
    record(db_path)
    first, newest = snapshot(db_path, 1), snapshot(db_path, 2)
    first.parent.mkdir()
    first.write_text("first")
    newest.write_text("newest")
    handmade = first.parent / "notes.txt"
    handmade.write_text("not a backup")
    os.utime(handmade, (9999999999, 9999999999))
    os.utime(first, (500, 500))
    os.utime(newest, (100, 100))
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code == 0, result.output
    assert not first.exists()
    assert newest.exists()
    assert handmade.read_text() == "not a backup"
    assert f"not a snapshot): {handmade}" in result.output


def test_invalid_snapshot_timestamp_does_not_take_retention_slot(db_path):
    record(db_path)
    valid = snapshot(db_path, 1)
    valid.parent.mkdir()
    valid.write_text("valid")
    invalid = valid.parent / f"{db_path.stem}.v0-to-v1.20269999T999999999999Z.db"
    invalid.write_text("invalid")
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code == 0, result.output
    assert valid.exists()
    assert invalid.exists()
    assert f"not a snapshot): {invalid}" in result.output


def test_backups_apply_without_database_directory(tmp_path, monkeypatch):
    directory = tmp_path / "absent" / "db"
    monkeypatch.setattr(constants, "DATABASE_FILE", directory / "cao.db")
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "database" in result.output.lower()
    assert not directory.exists()


def test_backups_refuses_apply_without_database_even_if_snapshots_exist(db_path):
    first, second = snapshot(db_path, 1), snapshot(db_path, 2)
    first.parent.mkdir()
    first.write_text("first")
    second.write_text("second")
    assert invoke("backups").exit_code == 0
    preview = invoke("backups", "--keep", "1")
    assert preview.exit_code != 0
    assert "Database missing" in preview.output
    assert "would delete" not in preview.output
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "database" in result.output.lower()
    assert first.exists() and second.exists()


def test_listing_backups_works_with_corrupt_database(db_path):
    db_path.write_text("not sqlite")
    candidate = snapshot(db_path, 1)
    candidate.parent.mkdir()
    candidate.write_text("snapshot")
    result = invoke("backups")
    assert result.exit_code == 0, result.output
    assert str(candidate) in result.output


def test_backups_apply_fails_closed_for_corrupt_database(db_path):
    db_path.write_text("not sqlite")
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "Cannot inspect backup references" in result.output
    assert older.read_text() == "older"
    assert newer.read_text() == "newer"


@parametrize("layout", ["zero-byte", "empty-sqlite", "legacy"])
def test_backups_apply_refuses_database_without_migration_records(db_path, layout):
    if layout == "zero-byte":
        db_path.write_bytes(b"")
    else:
        with closing_transaction(sqlite3.connect(db_path)) as connection:
            if layout == "legacy":
                connection.execute("CREATE TABLE terminals (id INTEGER)")
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    preview = invoke("backups", "--keep", "1")
    assert preview.exit_code != 0
    assert "migration records" in preview.output.lower()
    assert "would delete" not in preview.output
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "migration records" in result.output.lower()
    assert older.read_text() == "older"
    assert newer.read_text() == "newer"


def test_backups_apply_refuses_empty_migration_record_table(db_path):
    with closing_transaction(sqlite3.connect(db_path)) as connection:
        connection.execute(migrations.CREATE_RECORD)
    first, middle, newest = [snapshot(db_path, index) for index in range(1, 4)]
    first.parent.mkdir()
    for candidate in (first, middle, newest):
        candidate.write_text("snapshot")
    preview = invoke("backups", "--keep", "1")
    assert preview.exit_code != 0
    assert "migration records" in preview.output.lower()
    assert "would delete" not in preview.output
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "migration records" in result.output.lower()
    assert all(candidate.read_text() == "snapshot" for candidate in (first, middle, newest))


def test_backups_apply_refuses_database_moved_during_lock_wait(db_path, monkeypatch):
    referenced, middle, newest = [snapshot(db_path, index) for index in range(1, 4)]
    referenced.parent.mkdir()
    for candidate in (referenced, middle, newest):
        candidate.write_text("snapshot")
    record(db_path, state="started", backup_path=str(referenced))
    waiting = Event()
    original = migrations._migration_lock

    @contextmanager
    def signalled_lock(path):
        waiting.set()
        with original(path) as descriptor:
            yield descriptor

    monkeypatch.setattr(migrations, "_migration_lock", signalled_lock)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with original(db_path):
            future = executor.submit(invoke, "backups", "--keep", "1", "--apply")
            assert waiting.wait(timeout=5)
            assert not future.done()
            db_path.rename(db_path.with_suffix(".moved"))
        result = future.result(timeout=5)
    assert result.exit_code != 0
    assert "Database missing" in result.output
    assert all(candidate.exists() for candidate in (referenced, middle, newest))


def test_backups_apply_refuses_database_moved_after_listing(db_path, monkeypatch):
    referenced, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    referenced.parent.mkdir()
    referenced.write_text("referenced")
    newer.write_text("newer")
    record(db_path, state="started", backup_path=str(referenced))
    original = db_commands._backups

    def move_after_listing(path):
        entries = original(path)
        path.rename(path.with_suffix(".moved"))
        return entries

    monkeypatch.setattr(db_commands, "_backups", move_after_listing)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert referenced.read_text() == "referenced"
    assert newer.read_text() == "newer"


def test_backups_apply_refuses_changed_snapshot(db_path, monkeypatch):
    record(db_path)
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    original = db_commands._backups

    def change_after_listing(path):
        entries = original(path)
        older.write_text("modified after inspection")
        return entries

    monkeypatch.setattr(db_commands, "_backups", change_after_listing)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "Backup changed during inspection" in result.output
    assert older.read_text() == "modified after inspection"
    assert newer.read_text() == "newer"


def test_backups_apply_refuses_same_size_mtime_replacement(db_path, monkeypatch, tmp_path):
    record(db_path)
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    status_data = json.loads(invoke("status", "--json").output)
    assert all("_identity" not in entry for entry in status_data["backups"])
    original = db_commands._backups

    def replace_after_listing(path):
        entries = original(path)
        replacement = tmp_path / "replacement"
        replacement.write_text("other")
        original_mtime = older.stat().st_mtime_ns
        os.utime(replacement, ns=(original_mtime, original_mtime))
        os.replace(replacement, older)
        return entries

    monkeypatch.setattr(db_commands, "_backups", replace_after_listing)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "Backup changed during inspection" in result.output
    assert older.read_text() == "other"
    assert newer.read_text() == "newer"


@parametrize("change", ["mtime", "size"])
def test_backups_apply_checks_each_snapshot_stat(db_path, monkeypatch, change):
    record(db_path)
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    original = db_commands._backups

    def change_after_listing(path):
        entries = original(path)
        original_mtime = older.stat().st_mtime_ns
        if change == "mtime":
            os.utime(older, ns=(original_mtime + 1000000000, original_mtime + 1000000000))
        else:
            older.write_text("longer than older")
            os.utime(older, ns=(original_mtime, original_mtime))
        return entries

    monkeypatch.setattr(db_commands, "_backups", change_after_listing)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "Backup changed during inspection" in result.output
    assert older.exists() and newer.exists()


def test_backups_apply_opens_candidate_without_following_symlink(db_path, monkeypatch, tmp_path):
    record(db_path)
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    outside = tmp_path / "outside"
    outside.write_text("outside")
    original_backups = db_commands._backups
    original_open = os.open
    candidate_flags = []

    def swap_after_listing(path):
        entries = original_backups(path)
        older.unlink()
        older.symlink_to(outside)
        return entries

    def observe_open(path, flags, *args, **kwargs):
        if path == older.name and "dir_fd" in kwargs:
            candidate_flags.append(flags)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(db_commands, "_backups", swap_after_listing)
    monkeypatch.setattr(os, "open", observe_open)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert candidate_flags and all(flags & os.O_NOFOLLOW for flags in candidate_flags)
    assert older.is_symlink()
    assert outside.read_text() == "outside"


def test_backups_apply_keeps_checked_file_open_until_unlink(db_path, monkeypatch):
    record(db_path)
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    original_open = os.open
    original_close = os.close
    original_unlink = os.unlink
    opened = set()

    def observe_open(path, flags, *args, **kwargs):
        descriptor = original_open(path, flags, *args, **kwargs)
        if path == older.name and "dir_fd" in kwargs:
            opened.add(descriptor)
        return descriptor

    def observe_close(descriptor):
        opened.discard(descriptor)
        return original_close(descriptor)

    def checked_unlink(path, *args, **kwargs):
        if path == older.name and "dir_fd" in kwargs:
            assert opened
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", observe_open)
    monkeypatch.setattr(os, "close", observe_close)
    monkeypatch.setattr(os, "unlink", checked_unlink)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code == 0, result.output
    assert not older.exists() and newer.exists()


def test_backups_apply_checks_path_inode_after_open(db_path, monkeypatch, tmp_path):
    record(db_path)
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    replacement = tmp_path / "replacement"
    replacement.write_text("other")
    listed_mtime = older.stat().st_mtime_ns
    os.utime(replacement, ns=(listed_mtime, listed_mtime))
    original_stat = os.stat

    def replace_before_stat(path, *args, **kwargs):
        if path == older.name and "dir_fd" in kwargs:
            os.replace(replacement, older)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", replace_before_stat)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "Backup changed during inspection" in result.output
    assert older.read_text() == "other"
    assert newer.read_text() == "newer"


def test_backups_apply_rejects_nonregular_path_stat(db_path, monkeypatch):
    record(db_path)
    older, newer = snapshot(db_path, 1), snapshot(db_path, 2)
    older.parent.mkdir()
    older.write_text("older")
    newer.write_text("newer")
    original_stat = os.stat

    def nonregular_path_stat(path, *args, **kwargs):
        current = original_stat(path, *args, **kwargs)
        if path == older.name and "dir_fd" in kwargs:
            return SimpleNamespace(
                st_mode=stat.S_IFIFO,
                st_dev=current.st_dev,
                st_ino=current.st_ino,
            )
        return current

    monkeypatch.setattr(os, "stat", nonregular_path_stat)
    result = invoke("backups", "--keep", "1", "--apply")
    assert result.exit_code != 0
    assert "Backup changed during inspection" in result.output
    assert older.read_text() == "older"
    assert newer.read_text() == "newer"


def test_backups_apply_requires_keep(db_path):
    result = invoke("backups", "--apply")
    assert result.exit_code != 0
    assert "--apply requires --keep N" in result.output


def test_backups_scandir_error_is_clean(db_path, monkeypatch):
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir()

    def denied(path):
        raise PermissionError("backups unreadable")

    monkeypatch.setattr(os, "scandir", denied)
    result = invoke("backups")
    assert result.exit_code != 0
    assert "backups unreadable" in result.output
    assert "Traceback" not in result.output


def test_backups_rejects_zero(db_path):
    result = invoke("backups", "--keep", "0", "--apply")
    assert result.exit_code != 0
