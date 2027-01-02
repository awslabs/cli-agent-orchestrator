"""Exercise the production switch and the first restart on disposable files."""

import errno
import json
import multiprocessing
import os
import sqlite3
import traceback
from contextlib import closing
from pathlib import Path
from test.clients.test_journal_task_backlog_ownership import register_test_ownership
from test.clients.test_schema_upgrade_from_releases import release_db  # noqa: F401
from test.clients.test_schema_upgrade_from_releases import APPROVED_AT, PLAN_ID, SCHEMAS
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from sqlalchemy.exc import OperationalError

from cli_agent_orchestrator.cli.commands.db import db
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.backlog import migration as backlog
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


def _exit_during_backup(path):
    from cli_agent_orchestrator import constants

    constants.DATABASE_FILE = path
    connect = sqlite3.connect

    class InterruptedSource(sqlite3.Connection):
        def backup(self, copy):
            def stop(_status, remaining, total):
                if 0 < remaining < total:
                    os._exit(17)

            super().backup(copy, pages=1, progress=stop)

    def connect_with_interrupt(database_path, *args, **kwargs):
        if database_path == path:
            kwargs["factory"] = InterruptedSource
        return connect(database_path, *args, **kwargs)

    sqlite3.connect = connect_with_interrupt
    database.init_db(caller="server")


def test_process_exit_during_backup_keeps_snapshot_hidden(release_db, monkeypatch):
    database.init_db()
    process = multiprocessing.get_context("spawn").Process(
        target=_exit_during_backup, args=(release_db,)
    )
    process.start()
    try:
        process.join(timeout=30)
        assert process.exitcode == 17
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)

    backups = release_db.parent / "backups"
    runner = CliRunner()
    listed = runner.invoke(db, ["backups"])
    assert listed.exit_code == 0 and listed.output == "no backups\n"
    status = runner.invoke(db, ["status", "--json"])
    assert status.exit_code == 0 and json.loads(status.output)["backups"] == []
    assert list(backups.glob("*.partial"))

    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    (snapshot,) = backups.iterdir()
    assert ".v1-to-v2." in snapshot.name and snapshot.suffix == ".db"
    with closing(sqlite3.connect(snapshot)) as copy:
        assert copy.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert migrations.applied_schema_version(copy) == 1
    with closing(sqlite3.connect(release_db)) as live:
        assert migrations.applied_schema_version(live) == 2


def test_restart_skips_an_inaccessible_backup_directory(release_db, monkeypatch):
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    backups = release_db.parent / "backups"
    backups.mkdir()
    backups.chmod(0)
    try:
        database.init_db(caller="server")
    finally:
        backups.chmod(0o700)


def test_published_backup_is_synced_before_ownership_upgrade(release_db, monkeypatch):
    database.init_db()
    register_test_ownership(monkeypatch)
    backups = release_db.parent / "backups"
    fsync = os.fsync
    seed = migrations.seed_local_identity
    synced = []

    def track_directory(descriptor):
        if os.path.samestat(os.fstat(descriptor), backups.stat()):
            (snapshot,) = backups.iterdir()
            assert snapshot.suffix == ".db"
            synced.append(snapshot)
        fsync(descriptor)

    def require_synced_snapshot(connection):
        assert synced, "The published backup was not synced before the upgrade"
        seed(connection)

    monkeypatch.setattr(os, "fsync", track_directory)
    monkeypatch.setattr(migrations, "seed_local_identity", require_synced_snapshot)
    database.init_db(caller="server")


@pytest.mark.parametrize(
    ("failure", "code", "continues"),
    [
        ("sync backups", errno.EINVAL, True),
        ("sync backups", errno.ENOTSUP, True),
        ("open parent", errno.EACCES, True),
        ("open parent", errno.EPERM, True),
        ("sync backups", errno.EIO, False),
        ("sync backups", errno.ENOSPC, False),
    ],
)
def test_backup_directory_sync_errors(release_db, monkeypatch, caplog, failure, code, continues):
    database.init_db()
    register_test_ownership(monkeypatch)
    parent = release_db.parent
    backups = parent / "backups"
    real_open, real_fsync = os.open, os.fsync
    attempted = []

    def open_directory(path, flags, *args, **kwargs):
        if path == parent and flags & os.O_DIRECTORY:
            attempted.append(parent)
            if failure == "open parent":
                raise OSError(code, os.strerror(code))
        return real_open(path, flags, *args, **kwargs)

    def sync_directory(descriptor):
        if os.path.samestat(os.fstat(descriptor), backups.stat()):
            attempted.append(backups)
            if failure == "sync backups":
                raise OSError(code, os.strerror(code))
        real_fsync(descriptor)

    monkeypatch.setattr(os, "open", open_directory)
    monkeypatch.setattr(os, "fsync", sync_directory)
    if continues:
        database.init_db(caller="server")
        database.init_db(caller="server")
        assert attempted == [backups, parent]
        warned = [message for message in caplog.messages if "for schema backup" in message]
        directory = parent if failure == "open parent" else backups
        assert len(warned) == 1 and str(directory) in warned[0]
    else:
        with pytest.raises(migrations.SchemaBackupError) as refusal:
            database.init_db(caller="server")
        assert refusal.value.__cause__.errno == code
        assert attempted == [backups]

    (snapshot,) = backups.iterdir()
    assert snapshot.suffix == ".db"
    with closing(sqlite3.connect(snapshot)) as copy, closing(sqlite3.connect(release_db)) as live:
        assert copy.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert migrations.applied_schema_version(live) == (2 if continues else 1)


def _exit_after_ddl(path):
    from cli_agent_orchestrator import constants

    constants.DATABASE_FILE = path
    backfill = migrations.backfill_journal_task_backlog_ownership

    def stop(conn):
        backfill(conn)
        os._exit(17)

    migrations.backfill_journal_task_backlog_ownership = stop
    database.init_db(caller="server")


def test_process_exit_after_backfill_recovers_version_one(release_db, monkeypatch):
    database.init_db()
    process = multiprocessing.get_context("spawn").Process(
        target=_exit_after_ddl, args=(release_db,)
    )
    process.start()
    try:
        process.join(timeout=30)
        assert process.exitcode == 17
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
    with closing(sqlite3.connect(release_db)) as conn:
        assert migrations.applied_schema_version(conn) == 1
        assert not migrations.has_table(conn, "installation")
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_retry_checks_space_and_uses_a_current_backup(release_db, monkeypatch, journal):
    database.init_db()
    with closing(sqlite3.connect(release_db)) as conn:
        assert conn.execute(f"PRAGMA journal_mode={journal}").fetchone()[0] == journal
    register_test_ownership(monkeypatch)

    with monkeypatch.context() as fail:

        def refuse(_):
            raise RuntimeError("planted failure")

        fail.setattr(migrations, "seed_local_identity", refuse)
        with pytest.raises(migrations.MigrationFailedError, match="rolled back"):
            database.init_db(caller="server")
    with closing(sqlite3.connect(release_db)) as conn:
        assert migrations.applied_schema_version(conn) == 1
        assert not migrations.has_table(conn, "tenant")

    backups = release_db.parent / "backups"
    (first,) = backups.glob("*.db")
    with monkeypatch.context() as low_space:
        low_space.setattr(migrations.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
        with pytest.raises(migrations.SchemaBackupError, match="Free space there and retry"):
            database.init_db(caller="server")
    assert list(backups.glob("*.db")) == [first]

    if journal == "wal":
        with closing_transaction(sqlite3.connect(release_db)) as conn:
            conn.execute(
                "INSERT INTO cao_events(id,ts,kind,kind_version,payload) VALUES ('new','','x',1,'{}')"
            )

    database.init_db(caller="server")
    with closing(migrations.connect_checked(release_db)) as conn:
        assert migrations.applied_schema_version(conn) == 2
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        selected = Path(
            conn.execute(
                "SELECT backup_path FROM cao_schema_migrations WHERE version=2"
            ).fetchone()[0]
        )
        assert conn.execute("SELECT id FROM cao_events").fetchall() == (
            [("new",)] if journal == "wal" else []
        )
    assert (selected == first) == (journal == "delete")
    with closing(sqlite3.connect(selected)) as conn:
        assert migrations.applied_schema_version(conn) == 1
        assert conn.execute("SELECT id FROM cao_events").fetchall() == (
            [("new",)] if journal == "wal" else []
        )


def test_backup_includes_a_write_between_snapshot_and_upgrade(release_db, monkeypatch):
    database.init_db()
    register_test_ownership(monkeypatch)
    backup = migrations._backup
    snapshots = []

    def backup_with_writer(source, path, from_version, **options):
        snapshot = backup(source, path, from_version, **options)
        snapshots.append(snapshot)
        if len(snapshots) == 1:
            with closing_transaction(sqlite3.connect(path)) as writer:
                writer.execute(
                    "INSERT INTO cao_events (id,ts,kind,kind_version,payload) "
                    "VALUES ('in-between','','sample',1,'{}')"
                )
        return snapshot

    monkeypatch.setattr(migrations, "_backup", backup_with_writer)
    database.init_db(caller="server")
    assert len(snapshots) == 2
    with closing(sqlite3.connect(release_db)) as upgraded:
        assert upgraded.execute(
            "SELECT backup_path FROM cao_schema_migrations WHERE version=2"
        ).fetchone() == (str(snapshots[1]),)
    with closing(sqlite3.connect(snapshots[1])) as copy:
        assert copy.execute("SELECT id FROM cao_events").fetchall() == [("in-between",)]


@pytest.mark.parametrize("case", ["shared", "separate-backup", "low-before", "low-after"])
def test_upgrade_checks_space_with_credit_only_for_its_own_backup(release_db, monkeypatch, case):
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
    before = release_db.read_bytes()
    backup_dir = release_db.parent / "backups"
    backup_dir.mkdir()
    separate = case == "separate-backup"
    original_stat = Path.stat

    def stat(path, **kwargs):
        actual = original_stat(path, **kwargs)
        if separate and (path == backup_dir or path.parent == backup_dir):
            return SimpleNamespace(st_dev=-1, st_mode=actual.st_mode, st_blocks=actual.st_blocks)
        return actual

    def disk_usage(directory):
        allocations = sum(original_stat(path).st_blocks * 512 for path in backup_dir.glob("*.db"))
        size = release_db.stat().st_size
        if separate:
            budget = size - allocations if directory == backup_dir else 5 * size
        else:
            budget = 6 * size - allocations
        if (not allocations and case == "low-before") or (allocations and case == "low-after"):
            budget -= 1
        return SimpleNamespace(free=budget)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(migrations, "_sqlite_temp_directory", lambda: release_db.parent)
    monkeypatch.setattr(migrations.shutil, "disk_usage", disk_usage)
    register_test_ownership(monkeypatch)
    if case.startswith("low-"):
        error = (
            migrations.SchemaBackupError
            if case == "low-before"
            else migrations.MigrationFailedError
        )
        with pytest.raises(error, match="Insufficient free space"):
            database.init_db(caller="server")
        if case == "low-before":
            assert release_db.read_bytes() == before and not list(backup_dir.iterdir())
        else:
            with closing(sqlite3.connect(release_db)) as connection:
                assert migrations.applied_schema_version(connection) == 1
        return
    database.init_db(caller="server")
    assert len(list(backup_dir.glob("*.db"))) == 1
    with closing(sqlite3.connect(release_db)) as connection:
        assert migrations.applied_schema_version(connection) == 2


def test_upgrade_guide_uses_version_two_space_rule_for_both_steps():
    guide = (Path(__file__).parents[2] / "docs/updating.md").read_text()
    assert "applies to both migration steps and covers temporary files" in guide
    assert "version 1 upgrade requires twice" not in guide


def test_sqlite_temp_directory_uses_sqlite_order(tmp_path, monkeypatch):
    preferred = tmp_path / "sqlite"
    secondary = tmp_path / "tmp"
    preferred.mkdir()
    secondary.mkdir()
    monkeypatch.setenv("SQLITE_TMPDIR", str(preferred))
    monkeypatch.setenv("TMPDIR", str(secondary))
    assert migrations._sqlite_temp_directory() == preferred
    preferred.rmdir()
    assert migrations._sqlite_temp_directory() == secondary
    monkeypatch.setattr(os, "access", lambda *_: False)
    with pytest.raises(migrations.SchemaBackupError, match="Set SQLITE_TMPDIR"):
        migrations._sqlite_temp_directory()


def test_space_gate_names_the_temporary_volume(tmp_path, monkeypatch):
    temporary = tmp_path / "temp"
    temporary.mkdir()
    original = Path.stat
    monkeypatch.setattr(migrations, "_sqlite_temp_directory", lambda: temporary)
    monkeypatch.setattr(
        Path,
        "stat",
        lambda p, **kwargs: (
            SimpleNamespace(st_dev=-1) if p == temporary else original(p, **kwargs)
        ),
    )
    monkeypatch.setattr(
        migrations.shutil,
        "disk_usage",
        lambda p: SimpleNamespace(free=0 if p == temporary else 10**8),
    )
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE sample (id)")
        size = (
            conn.execute("PRAGMA page_count").fetchone()[0]
            * conn.execute("PRAGMA page_size").fetchone()[0]
        )
        with pytest.raises(
            migrations.SchemaBackupError, match=f"{temporary}. Need {4 * size} bytes"
        ):
            migrations._check_ownership_space(conn, tmp_path / "db")


def test_one_backed_up_baseline_pass_repairs_an_earlier_beta(release_db, monkeypatch):
    database.init_db()
    with closing_transaction(sqlite3.connect(release_db)) as conn:
        conn.execute("ALTER TABLE ephemeral_agents DROP COLUMN memory_family")
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    (backup,) = (release_db.parent / "backups").glob("*.db")
    with closing(sqlite3.connect(backup)) as conn:
        assert not migrations.has_column(conn, "ephemeral_agents", "memory_family")
    with closing(sqlite3.connect(release_db)) as conn:
        assert migrations.has_column(conn, "ephemeral_agents", "memory_family")
        assert migrations.applied_schema_version(conn) == 2


def test_preserves_old_orphans_and_rejects_new_ones(release_db, monkeypatch, caplog):
    database.init_db()
    backlog.migrate(release_db)
    with closing_transaction(sqlite3.connect(release_db)) as conn:
        conn.execute(
            "INSERT INTO backlog_requests (workplace,request_id,fingerprint,actor,trust,channel,intent,received_at) "
            "VALUES ('missing','request','','','','','',0)"
        )
    register_test_ownership(monkeypatch)
    connect = sqlite3.connect

    def foreign_keys_on(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", foreign_keys_on)
        database.init_db(caller="server")
    assert [message for message in caplog.messages if "foreign-key violations" in message] == [
        "Existing foreign-key violations before ownership upgrade: backlog_requests (1)"
    ]
    with closing(migrations.connect_checked(release_db)) as conn:
        assert len(conn.execute("PRAGMA foreign_key_check").fetchall()) == 1
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute("UPDATE backlog_requests SET tenant_id='missing'")
    database.guard_engine(database.engine)
    with database.engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


@pytest.mark.parametrize("journal", [False, True])
def test_needs_you_reconciles_on_restart_and_can_retry(release_db, monkeypatch, journal):
    settings_service.SETTINGS_FILE.write_text('{"events":{"enabled":' + str(journal).lower() + "}}")
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    # Seed through the existing release helper's column names on the version 2 shape.
    with closing_transaction(sqlite3.connect(release_db)) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_approval (plan_id,approved_at,approved_by) VALUES (?,?, 'operator')",
            (PLAN_ID, APPROVED_AT),
        )
        conn.execute(
            "INSERT INTO needs_you_record(kind,subject_id,raised_at) VALUES ('plan_approval',?,'earlier')",
            (PLAN_ID,),
        )
        if journal:
            conn.execute(
                "CREATE TRIGGER no_event BEFORE INSERT ON cao_events BEGIN SELECT RAISE(ABORT,'test'); END"
            )
    if journal:
        with pytest.raises(
            migrations.MigrationFailedError, match="Needs-you startup repair failed"
        ):
            database.init_db(caller="server")
        with closing_transaction(sqlite3.connect(release_db)) as conn:
            assert conn.execute("SELECT closed_at FROM needs_you_record").fetchone() == (None,)
            assert migrations.applied_schema_version(conn) == 2
            conn.execute("DROP TRIGGER no_event")
    for _ in range(2):
        database.init_db(caller="server")
    with closing_transaction(sqlite3.connect(release_db)) as conn:
        assert conn.execute("SELECT closed_at,outcome FROM needs_you_record").fetchall() == [
            (APPROVED_AT, "approved")
        ]
        if journal:
            assert conn.execute(
                "SELECT count(*) FROM cao_events WHERE kind='needs_you.closed'"
            ).fetchone() == (1,)
        else:
            assert not migrations.has_table(conn, "cao_events")
        conn.execute("UPDATE installation SET mode='shared'")
    with pytest.raises(migrations.MigrationFailedError, match="Shared use is unavailable"):
        database.init_db(caller="server")


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED])
def test_needs_you_startup_repair_preserves_retryable_sqlite_cause(release_db, monkeypatch, code):
    register_test_ownership(monkeypatch)
    database.init_db(caller="server")
    original = sqlite3.OperationalError("database is locked")
    original.sqlite_errorcode = code

    def blocked(_):
        raise OperationalError("probe statement", ("marker-value",), original)

    monkeypatch.setattr(database, "_repair_plan_records", blocked)
    with pytest.raises(
        migrations.SchemaRetryableError, match="Stop other database writers and retry"
    ) as refusal:
        database.init_db(caller="server")
    assert refusal.value.__cause__ is original
    rendered = "".join(traceback.format_exception(refusal.value))
    assert "probe statement" not in rendered and "marker-value" not in rendered
