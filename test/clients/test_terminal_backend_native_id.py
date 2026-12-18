"""Stored backend-native terminal ids used by exact cleanup (#1565)."""

import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def native_id_home(tmp_path, monkeypatch):
    path = tmp_path / "native.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path, raising=False)
    try:
        db_mod.init_db()
        yield path
    finally:
        engine.dispose()


def test_create_stores_a_backend_native_id_and_get_reads_it(native_id_home):
    created = db_mod.create_terminal(
        "abcd1234",
        "cao-s",
        "developer-0",
        "claude_code",
        backend_native_id="term_66175f330cb691",
    )

    assert created["backend_native_id"] == "term_66175f330cb691"
    assert db_mod.get_terminal_backend_native_id("abcd1234") == "term_66175f330cb691"


def test_omitted_or_blank_native_id_is_absent(native_id_home):
    db_mod.create_terminal("omit0001", "cao-s", "w-1", "claude_code")
    blank = db_mod.create_terminal(
        "blank002", "cao-s", "w-2", "claude_code", backend_native_id="  "
    )

    assert blank["backend_native_id"] is None
    assert db_mod.get_terminal_backend_native_id("omit0001") is None
    assert db_mod.get_terminal_backend_native_id("blank002") is None
    assert db_mod.get_terminal_backend_native_id("missing3") is None
    assert db_mod.get_terminal_backend_native_id("") is None


def test_existing_rows_read_none_after_the_column_is_added(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        conn.execute(
            "CREATE TABLE terminals ("
            "id TEXT PRIMARY KEY, tmux_session TEXT NOT NULL, "
            "tmux_window TEXT NOT NULL, provider TEXT NOT NULL, agent_profile TEXT)"
        )
        conn.execute(
            "INSERT INTO terminals (id, tmux_session, tmux_window, provider, agent_profile) "
            "VALUES ('legacy01', 'cao-s', 'developer-0', 'claude_code', 'developer')"
        )

    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path, raising=False)
    try:
        db_mod.init_db()
        with closing_transaction(sqlite3.connect(str(path))) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(terminals)").fetchall()}
        assert "backend_native_id" in columns
        assert db_mod.get_terminal_backend_native_id("legacy01") is None
    finally:
        engine.dispose()
