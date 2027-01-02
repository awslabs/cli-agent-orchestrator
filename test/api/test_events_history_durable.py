"""``GET /events/history`` after a restart (issue #1770): the route serves the journal and the list."""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.services import event_log_service, event_store
from cli_agent_orchestrator.services.event_log_service import get_event_log
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

STARTED = datetime.now(timezone.utc) - timedelta(minutes=10)


@pytest.fixture(autouse=True)
def _surface(tmp_path, monkeypatch):
    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    monkeypatch.setenv("CAO_EVENTS_ENABLED", "true")
    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "journal.sqlite")
    monkeypatch.setattr(event_log_service, "STARTED_AT", STARTED)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'launch.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
    event_log_service.reset_event_log()
    event_store.migrate()
    yield
    event_log_service.reset_event_log()


def _old_session(name: str, minutes_before_start: float = 5) -> None:
    seq = event_store.append("session.created", subject_type="session", subject_id=name, payload={})
    at = STARTED - timedelta(minutes=minutes_before_start)
    with closing_transaction(sqlite3.connect(str(event_store.DATABASE_FILE))) as conn:
        conn.execute("UPDATE cao_events SET ts = ? WHERE seq = ?", (at.isoformat(), seq))


@pytest.mark.integration
def test_history_after_a_restart_has_the_journal_events_then_the_live_ones(client) -> None:
    _old_session("s-before")
    live = get_event_log().append("launch", None, "s-after", {"event_type": "post_create_session"})

    response = client.get("/events/history")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"events"}
    assert [e["session_name"] for e in body["events"]] == ["s-before", "s-after"]
    assert body["events"][-1]["id"] == live["id"]
    assert body["events"][0]["detail"]["source"] == "journal"


@pytest.mark.integration
def test_history_filters_and_limit_still_apply(client) -> None:
    _old_session("s-before")
    get_event_log().append("launch", None, "s-after", {"event_type": "post_create_session"})
    get_event_log().append("completion", None, "s-after", {"event_type": "post_kill_session"})

    assert [e["session_name"] for e in client.get("/events/history?limit=2").json()["events"]] == [
        "s-after",
        "s-after",
    ]
    launches = client.get("/events/history?kinds=launch").json()["events"]
    assert [e["session_name"] for e in launches] == ["s-before", "s-after"]
    assert client.get("/events/history?kinds=completion").json()["events"][0]["kind"] == (
        "completion"
    )
    assert client.get("/events/history?kinds=bogus").status_code == 400
    assert client.get("/events/history?limit=501").status_code == 422


@pytest.mark.integration
def test_history_with_the_journal_off_is_the_list(client, monkeypatch) -> None:
    _old_session("s-before")
    live = get_event_log().append("launch", None, "s-after", {"event_type": "post_create_session"})
    monkeypatch.setenv("CAO_EVENTS_ENABLED", "false")

    assert client.get("/events/history").json() == {"events": [live]}


@pytest.mark.integration
def test_an_unreadable_journal_is_200_with_the_list_and_a_sign(client, monkeypatch) -> None:
    _old_session("s-before")
    live = get_event_log().append("launch", None, "s-after", {"event_type": "post_create_session"})

    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(event_store, "_connect", locked)
    response = client.get("/events/history")

    assert response.status_code == 200
    assert response.json() == {"events": [live], "incomplete": "journal_unreadable"}


@pytest.mark.integration
def test_history_is_still_404_when_the_surface_is_off(client, monkeypatch) -> None:
    monkeypatch.delenv("CAO_MCP_APPS_ENABLED", raising=False)
    assert client.get("/events/history").status_code == 404
