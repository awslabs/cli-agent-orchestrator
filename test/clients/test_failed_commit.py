"""A ``COMMIT`` that SQLite refuses must end its transaction, and the change must be gone.

SQLite can refuse a commit ("database is locked" while another process reads) and keep the
transaction open. SQLAlchemy treats it as over, so its pool sends no rollback: the write
lock stays held, and a later commit on that connection saves the refused change.

Each scenario runs in its own interpreter, on a private CAO home, with the production
``database.engine``.
"""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.utils.sqlite_connection import RollbackOnFailedCommitConnection

PROBE = """
import json
import sqlite3
import subprocess
import sys
from contextlib import closing

from sqlalchemy import text

from cli_agent_orchestrator.clients import database

path = database.engine.url.database
result = {}
with closing(sqlite3.connect(path)) as setup:
    setup.execute("CREATE TABLE t (v TEXT)")
    setup.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    setup.execute(
        "CREATE TABLE child (p INTEGER REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)"
    )
    setup.commit()


def hold_read_lock():
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM t").fetchall()
    return reader


def insert(target, value):
    target.execute(text("PRAGMA busy_timeout=50"))
    target.execute(text("INSERT INTO t VALUES (:v)"), {"v": value})


def refused(exc):
    result["error"] = f"{type(exc).__name__}: {exc.orig}"


def another_process_writes():
    code = (
        "import sqlite3, sys\\n"
        "other = sqlite3.connect(sys.argv[1], timeout=0.05)\\n"
        "other.execute(\\"INSERT INTO t VALUES ('other')\\")\\n"
        "other.commit()\\n"
    )
    return subprocess.run([sys.executable, "-c", code, path], capture_output=True).returncode == 0


def next_write():
    with database.SessionLocal() as db:
        insert(db, "next")
        db.commit()


def session():
    reader = hold_read_lock()
    try:
        with database.SessionLocal() as db:
            insert(db, "failed")
            db.commit()
    except Exception as exc:
        refused(exc)
    reader.close()
    result["other_process_wrote"] = another_process_writes()
    next_write()


def held_connection():
    reader = hold_read_lock()
    with database.engine.connect() as conn:
        insert(conn, "failed")
        try:
            conn.commit()
        except Exception as exc:
            refused(exc)
        reader.close()
        result["other_process_wrote"] = another_process_writes()
        conn.rollback()
        insert(conn, "next")
        conn.commit()


def error_handler():
    reader = hold_read_lock()
    with database.SessionLocal() as db:
        insert(db, "failed")
        try:
            db.commit()
        except Exception as exc:
            refused(exc)
            reader.close()
            try:
                with database.SessionLocal() as second:
                    insert(second, "error-record")
                    second.commit()
            except Exception as second_exc:
                result["second_session"] = str(second_exc.orig)
    result["other_process_wrote"] = another_process_writes()


def savepoint():
    reader = hold_read_lock()
    try:
        with database.SessionLocal() as db:
            insert(db, "outer")
            with db.begin_nested():
                insert(db, "inner")
            db.commit()
    except Exception as exc:
        refused(exc)
    reader.close()
    result["other_process_wrote"] = another_process_writes()
    next_write()


def deferred_constraint():
    try:
        with database.SessionLocal() as db:
            db.execute(text("PRAGMA foreign_keys=ON"))
            insert(db, "failed")
            db.execute(text("INSERT INTO child VALUES (1)"))
            db.commit()
    except Exception as exc:
        refused(exc)
    result["other_process_wrote"] = another_process_writes()
    next_write()


globals()[sys.argv[1]]()
database.engine.dispose()
with closing(sqlite3.connect(path)) as check:
    result["rows"] = sorted(value for (value,) in check.execute("SELECT v FROM t"))
print(json.dumps(result))
"""

LOCKED = "OperationalError: database is locked"


@pytest.mark.parametrize(
    "scenario, error, rows",
    [
        ("session", LOCKED, ["next", "other"]),
        ("held_connection", LOCKED, ["next", "other"]),
        ("error_handler", LOCKED, ["error-record", "other"]),
        ("savepoint", LOCKED, ["next", "other"]),
        ("deferred_constraint", "IntegrityError: FOREIGN KEY constraint failed", ["next", "other"]),
    ],
)
def test_refused_commit_is_rolled_back(tmp_path, scenario, error, rows):
    """The caller gets the error, others can write at once, and the change never lands."""
    completed = subprocess.run(
        [sys.executable, "-c", PROBE, scenario],
        env={
            "HOME": str(tmp_path),
            "CAO_HOME_DIR": str(tmp_path / "cao"),
            "CAO_TUI_AUTOBUILD": "0",
            "CAO_API_PORT": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        },
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {
        "error": error,
        "other_process_wrote": True,
        "rows": rows,
    }


def test_the_production_engine_uses_the_connection_class():
    """``create_delegation_edge(once=True)`` relies on it when a commit is refused."""
    with closing(database.engine.raw_connection()) as connection:
        assert isinstance(connection.driver_connection, RollbackOnFailedCommitConnection)


def test_refused_commit_leaves_no_transaction_on_the_connection(tmp_path):
    """The connection class itself: the error is raised and nothing stays pending."""
    path = tmp_path / "t.db"
    with closing(sqlite3.connect(path)) as setup:
        setup.execute("CREATE TABLE t (v TEXT)")
    with (
        closing(
            sqlite3.connect(path, timeout=0.05, factory=RollbackOnFailedCommitConnection)
        ) as writer,
        closing(sqlite3.connect(path, isolation_level=None)) as reader,
    ):
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM t").fetchall()
        writer.execute("INSERT INTO t VALUES ('failed')")

        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            writer.commit()

        assert not writer.in_transaction
        reader.execute("COMMIT")
        writer.execute("INSERT INTO t VALUES ('next')")
        writer.commit()
        assert reader.execute("SELECT v FROM t").fetchall() == [("next",)]
