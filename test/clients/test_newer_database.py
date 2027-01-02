"""CAO 2.x must not change a database that CAO 3.0 upgraded to schema version 2."""

import hashlib
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database as db_mod

VERSION_2 = Path(__file__).parents[1] / "fixtures" / "db_schemas" / "3.0-version2.sql"


@pytest.fixture
def db_file(tmp_path, monkeypatch):
    path = tmp_path / "db" / "cao.db"
    path.parent.mkdir()
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(db_mod, "engine", engine)
    yield path
    engine.dispose()


@pytest.fixture
def newer(db_file):
    """A version 2 file. The test fails if anything in its folder changed."""
    run_sql(db_file, VERSION_2.read_text())
    before = snapshot(db_file)
    yield db_file
    assert snapshot(db_file) == before


def run_sql(path, script):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)


def snapshot(path):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in path.parent.iterdir()}


def test_init_db_refuses_version_2(newer):
    with pytest.raises(db_mod.NewerDatabaseError, match="upgraded by a newer CAO"):
        db_mod.init_db()


def test_memory_entities_refuse_version_2(newer):
    from cli_agent_orchestrator.services.memory_entities import ensure_tables

    with pytest.raises(db_mod.NewerDatabaseError), db_mod.engine.begin() as connection:
        ensure_tables(connection)


def test_command_prints_one_sentence(newer):
    from cli_agent_orchestrator.cli.commands.schedule import schedule

    result = CliRunner().invoke(schedule, ["list"])
    assert result.exit_code == 1
    assert result.output.startswith("Error: This database was upgraded by a newer CAO")
    assert result.output.count("\n") == 1


def test_server_stops_before_it_listens(newer, monkeypatch, capsys):
    from cli_agent_orchestrator.api import main as api_main

    monkeypatch.setattr("sys.argv", ["cao-server"])
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: pytest.fail("server started"))
    with pytest.raises(SystemExit) as stopped:
        api_main.main()
    assert stopped.value.code == 1
    assert capsys.readouterr().err.startswith("cao-server: This database was upgraded")


def make_version_1(path):
    """A normal 2.x file with the version record that CAO 3.0 betas add."""
    db_mod.init_db()
    record = VERSION_2.read_text().split('CREATE TABLE "project_aliases"')[0]
    run_sql(
        path,
        f"{record} DELETE FROM cao_schema_migrations WHERE version = 2;"
        "INSERT INTO project_aliases (alias, project_id, kind) VALUES ('a', 'p', 'k');",
    )


def aliases(path):
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT alias FROM project_aliases")]


def leave_crash_journal(path, tmp_path):
    """Make ``path`` look as if CAO was killed during a write: only a writer can open it."""
    source = tmp_path / "crashed.db"
    shutil.copy(path, source)
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA cache_size = 1")
        conn.execute("CREATE TABLE unfinished (x)")
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("INSERT INTO unfinished VALUES (?)", [("x" * 3000,)] * 100)
        shutil.copy(source, path)
        shutil.copy(f"{source}-journal", f"{path}-journal")
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("SELECT * FROM sqlite_master")


def test_new_normal_and_version_1_files_still_start(db_file):
    db_mod.init_db()  # no file yet
    db_mod.init_db()  # a normal file
    make_version_1(db_file)
    db_mod.init_db()
    assert aliases(db_file) == ["a"]


def test_version_1_still_starts_after_a_crash(db_file, tmp_path):
    make_version_1(db_file)
    leave_crash_journal(db_file, tmp_path)
    db_mod.init_db()
    assert aliases(db_file) == ["a"]


def test_version_2_is_refused_after_a_crash(db_file, tmp_path):
    run_sql(db_file, VERSION_2.read_text())
    leave_crash_journal(db_file, tmp_path)
    with pytest.raises(db_mod.NewerDatabaseError):
        db_mod.init_db()
    assert aliases(db_file) == ["alias1"]


def test_version_2_is_refused_while_another_process_writes(newer):
    with closing(sqlite3.connect(newer, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(db_mod.NewerDatabaseError):
            db_mod.init_db()


def test_a_lock_that_ends_after_the_check_changes_nothing(newer, monkeypatch):
    connect, opened = sqlite3.connect, []
    with closing(connect(newer, isolation_level=None)) as writer:
        writer.execute("BEGIN EXCLUSIVE")

        def no_wait(*args, **kwargs):
            opened.append(args)
            if len(opened) == 2:  # the check has failed, the next step opens the file
                writer.execute("ROLLBACK")
            return connect(*args, **{"timeout": 0, **kwargs})

        monkeypatch.setattr(sqlite3, "connect", no_wait)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            db_mod.init_db()


@pytest.mark.parametrize(
    "step", [db_mod._migrate_project_aliases_schema, db_mod._migrate_memory_source_kind]
)
def test_an_upgrade_after_the_start_check_is_refused(db_file, monkeypatch, step):
    run_sql(
        db_file,
        "CREATE TABLE project_aliases (project_id, alias, PRIMARY KEY (project_id, alias));"
        "CREATE TABLE memory_metadata (id);",
    )
    upgrade = ["DROP TABLE project_aliases; DROP TABLE memory_metadata;" + VERSION_2.read_text()]

    class UpgradedBeforeFirstChange(sqlite3.Connection):
        def execute(self, sql, *args):
            if upgrade and sql.startswith(("BEGIN", "DROP")):
                run_sql(db_file, upgrade.pop())
            return super().execute(sql, *args)

    connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *args: connect(*args, factory=UpgradedBeforeFirstChange)
    )
    with pytest.raises(db_mod.NewerDatabaseError):
        step()
    assert not upgrade
    assert aliases(db_file) == ["alias1"]
    with closing(connect(db_file)) as conn:
        assert conn.execute("SELECT count(owner_principal_id) FROM memory_metadata").fetchone()[0]


def test_refusal_leaves_no_wal_files(db_file):
    run_sql(db_file, VERSION_2.read_text() + "PRAGMA journal_mode = wal;")
    before = snapshot(db_file)
    assert list(before) == [db_file.name]
    with pytest.raises(db_mod.NewerDatabaseError):
        db_mod.init_db()
    assert snapshot(db_file) == before


def test_entity_tables_check_the_given_connection(newer, tmp_path):
    from cli_agent_orchestrator.services.memory_entities import ensure_tables

    other = create_engine(f"sqlite:///{tmp_path / 'other.db'}")
    with other.begin() as connection:
        ensure_tables(connection)
    other.dispose()


def test_unreadable_file_stops_and_an_empty_record_passes(db_file):
    db_file.write_text("not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        db_mod.init_db()
    db_file.unlink()
    run_sql(db_file, "CREATE TABLE cao_schema_migrations (version INTEGER PRIMARY KEY)")
    db_mod.refuse_newer_database()
