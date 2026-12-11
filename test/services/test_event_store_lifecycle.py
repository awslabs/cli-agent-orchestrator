"""Committed inbox and assignment facts are metadata-only and idempotent."""

import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.delegation import EdgeSource, EdgeState
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def lifecycle_db(tmp_path, monkeypatch):
    path = tmp_path / "lifecycle.sqlite"
    engine = create_engine(f"sqlite:///{path}")
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    event_store.migrate()
    with database.SessionLocal() as session:
        for terminal_id in ("caller", "worker"):
            session.add(
                database.TerminalModel(
                    id=terminal_id,
                    tmux_session="cao-test",
                    tmux_window=terminal_id,
                    provider="mock_cli",
                )
            )
        session.commit()
    yield path
    engine.dispose()


def test_queue_open_close_once_and_no_message_body(lifecycle_db):
    secret = "PRIVATE-PROMPT-BODY"
    message = database.create_inbox_message("caller", "worker", secret)
    edge = database.create_delegation_edge(
        "caller", "worker", EdgeSource.SEND_MESSAGE, message_id=message.id
    )
    assert database.close_delegation_edge(edge.id, EdgeState.REPLIED)
    assert not database.close_delegation_edge(edge.id, EdgeState.REPLIED)
    events = event_store.read()["events"]
    assert [row["kind"] for row in events] == [
        "message.queued",
        "assignment.opened",
        "assignment.closed",
    ]
    assert events[0]["payload"]["size_bytes"] == len(secret.encode())
    with closing_transaction(sqlite3.connect(lifecycle_db)) as conn:
        assert secret not in str(conn.execute("SELECT payload FROM cao_events").fetchall())


def test_event_write_failure_does_not_fail_queue(lifecycle_db, monkeypatch):
    def unavailable():
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(event_store, "_connect", unavailable)
        message = database.create_inbox_message("caller", "worker", "not in events")
    assert message.id is not None
    event_store.append("session.created", payload={}, subject_type="session", subject_id="cao-test")
    event_store.append("session.ended", payload={}, subject_type="session", subject_id="cao-test")
    assert [row["kind"] for row in event_store.read()["events"]].count("store.gap") == 1
