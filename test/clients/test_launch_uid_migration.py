"""``launch_uid`` on databases that predate it, and on one an older CAO wrote to again.

Old rows read ``None`` in both tables. No id is invented for them, on any start.
"""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

NEW_COLUMNS = {
    "launch_records": ("launch_uid", "start_confirmed_at", "identity_at_launch"),
    "terminals": ("launch_uid",),
}
OLD_LAUNCH = (
    "INSERT INTO launch_records (terminal_id, session_name, provider, created_at) "
    "VALUES (?, 'cao-s', 'codex', '2026-10-01 12:00:00.000000')"
)
OLD_TERMINAL = (
    "INSERT INTO terminals (id, tmux_session, tmux_window, provider) "
    "VALUES (?, 'cao-s', 'w', 'codex')"
)


def _make_old(path):
    """A database file without the new columns, with one open launch in it."""
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    db_mod.Base.metadata.create_all(engine)
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        conn.execute("DROP INDEX ux_launch_records_launch_uid")
        for table, columns in NEW_COLUMNS.items():
            for column in columns:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute(OLD_TERMINAL, ("old00001",))
        conn.execute(OLD_LAUNCH, ("old00001",))
    return engine


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    engine = _make_old(path)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path, raising=False)
    yield path
    engine.dispose()


def _uids(terminal_id):
    record = db_mod.get_launch_record(terminal_id)
    return db_mod.get_terminal_metadata(terminal_id)["launch_uid"], record["launch_uid"]


def test_an_old_database_gains_the_columns_and_keeps_its_rows(old_db):
    db_mod.init_db()
    db_mod.init_db()  # a restart changes nothing

    assert _uids("old00001") == (None, None)
    assert db_mod.get_launch_record("old00001")["ended_at"] is None


def test_a_new_launch_in_an_upgraded_database_gets_its_id_and_it_is_unique(old_db):
    db_mod.init_db()

    db_mod.create_terminal(
        "new00002", "cao-s", "w", "codex", launch=db_mod.LaunchInput(launch_uid="uid-1")
    )

    assert _uids("new00002") == ("uid-1", "uid-1")
    with pytest.raises(sqlite3.IntegrityError):
        with closing_transaction(sqlite3.connect(str(old_db))) as conn:
            conn.execute(
                "INSERT INTO launch_records (terminal_id, session_name, provider, created_at, "
                "launch_uid) VALUES ('x', 's', 'codex', '2026-10-01', 'uid-1')"
            )


def test_an_older_version_can_still_write_and_its_launch_reads_as_unknown(old_db):
    """Going back: the old statements name neither column, and work. Then upgrading again."""
    db_mod.init_db()
    with closing_transaction(sqlite3.connect(str(old_db))) as conn:
        for terminal_id in ("old00003", "old00004"):  # more than one NULL fits the unique index
            conn.execute(OLD_TERMINAL, (terminal_id,))
            conn.execute(OLD_LAUNCH, (terminal_id,))

    db_mod.init_db()

    assert _uids("old00003") == _uids("old00004") == (None, None)


def test_snapshot_upgrade_of_a_launch_id_database(tmp_path, monkeypatch):
    path = tmp_path / "ids.db"
    engine = create_engine(f"sqlite:///{path}")
    db_mod.Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE launch_records DROP COLUMN identity_at_launch")
        conn.exec_driver_sql(
            "INSERT INTO launch_records (terminal_id, session_name, provider, created_at, launch_uid)"
            " VALUES ('old00001', 'cao-s', 'codex', '2026-10-01', 'uid-old')"
        )

    db_mod._migrate_launch_uid()
    with engine.begin() as conn:  # The previous writer uses an explicit column list.
        conn.exec_driver_sql(OLD_LAUNCH, ("old00002",))
    db_mod._migrate_launch_uid()
    with engine.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT launch_uid, identity_at_launch FROM launch_records ORDER BY id"
        ).all() == [("uid-old", None), (None, None)]
    engine.dispose()


def test_a_failed_record_leaves_no_terminal_row_behind(old_db, monkeypatch):
    db_mod.init_db()

    def fail(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db_mod, "_add_launch_record", fail)
    with pytest.raises(RuntimeError, match="disk full"):
        db_mod.create_terminal(
            "new00005", "cao-s", "w", "codex", launch=db_mod.LaunchInput(launch_uid="uid-5")
        )

    assert db_mod.get_terminal_metadata("new00005") is None


#: One real process that starts CAO's database and reports the resulting schema.
STARTER = """
import json, pathlib, sqlite3, sys, time
from contextlib import closing

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.constants import DATABASE_FILE

here, me, other = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
read_schema = database._missing_launch_uid_ddl
plans = []

def read_together(connection):
    if plans:
        # The connection must own the write lock when it rechecks the plan.
        assert connection.connection.driver_connection.in_transaction
        with closing(sqlite3.connect(DATABASE_FILE, timeout=0)) as probe:
            try:
                probe.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY, exc
            else:
                raise AssertionError("Rechecked the schema without a write lock")
    plan = read_schema(connection)
    if not plans:
        # The first read has consumed every cursor. Earlier migrations have finished,
        # and neither starter has begun the write transaction.
        assert not connection.connection.driver_connection.in_transaction
        (here / me).touch()
        deadline = time.monotonic() + 20
        while not (here / other).exists():
            assert time.monotonic() < deadline, "Peer did not read the old schema"
            time.sleep(0.01)
    plans.append(len(plan))
    return plan

database._missing_launch_uid_ddl = read_together
database.init_db()
with closing(sqlite3.connect(DATABASE_FILE)) as conn:
    print(json.dumps({
        "plans": plans,
        "launch_records": [r[1] for r in conn.execute("PRAGMA table_info(launch_records)")],
        "terminals": [r[1] for r in conn.execute("PRAGMA table_info(terminals)")],
        "unique": [r[1] for r in conn.execute("PRAGMA index_list(launch_records)") if r[2]],
    }))
"""


def test_two_starters_at_once_both_end_with_the_whole_schema(tmp_path):
    home = tmp_path / "home"
    env = {**os.environ, "CAO_HOME_DIR": str(home)}
    where = "from cli_agent_orchestrator.constants import DATABASE_FILE as f; print(f)"
    found = subprocess.run(
        [sys.executable, "-c", where], env=env, capture_output=True, text=True, check=True
    )
    path = Path(found.stdout.strip())
    assert path.is_relative_to(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    _make_old(path).dispose()

    with ThreadPoolExecutor(max_workers=2) as pool:
        starters = [
            pool.submit(
                subprocess.run,
                [sys.executable, "-c", STARTER, str(tmp_path), me, other],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            for me, other in (("one", "two"), ("two", "one"))
        ]
    plans = []
    for starter in starters:
        result = starter.result()
        assert result.returncode == 0, result.stderr
        schema = json.loads(result.stdout.splitlines()[-1])
        plans.append(schema["plans"])
        for table, columns in NEW_COLUMNS.items():
            assert set(columns) <= set(schema[table]), result.stderr
        assert "ux_launch_records_launch_uid" in schema["unique"], result.stderr
    statements = sum(map(len, NEW_COLUMNS.values())) + 1  # columns and unique index
    assert sorted(plans) == [[statements, 0], [statements, statements]]


def test_an_index_that_cannot_be_made_stops_the_start_and_changes_nothing(old_db):
    def columns(table):
        with closing_transaction(sqlite3.connect(str(old_db))) as conn:
            return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]

    before = {table: columns(table) for table in NEW_COLUMNS}
    with closing_transaction(sqlite3.connect(str(old_db))) as conn:
        conn.execute("CREATE VIEW ux_launch_records_launch_uid AS SELECT 1")  # takes the name

    with pytest.raises(RuntimeError, match="start CAO again") as failure:
        db_mod.init_db()

    assert str(old_db) in str(failure.value)
    assert {table: columns(table) for table in NEW_COLUMNS} == before
    with closing_transaction(sqlite3.connect(str(old_db))) as conn:
        assert conn.execute("SELECT id, ended_at FROM launch_records").fetchall() == [(1, None)]
        conn.execute("DROP VIEW ux_launch_records_launch_uid")

    db_mod.init_db()  # the cause is gone: the next start completes it
    assert _uids("old00001") == (None, None)


def test_a_complete_schema_needs_no_write_lock(old_db):
    """A `cao` command that starts while the server writes does not wait or fail."""
    db_mod.init_db()
    with closing_transaction(sqlite3.connect(str(old_db), isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        db_mod._migrate_launch_uid()
