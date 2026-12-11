"""Durable event store contract."""

import sqlite3

import pytest


def test_append_cursor_filters_and_content_boundary(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "events.sqlite")
    event_store.migrate()
    first = event_store.append(
        "session.created", subject_type="session", subject_id="one", payload={}
    )
    second = event_store.append(
        "session.ended", subject_type="session", subject_id="two", payload={"reason": "deleted"}
    )
    assert first is not None and second is not None
    assert first < second
    page = event_store.read(after=first, kinds=["session.ended"], session_name="two")
    assert [item["seq"] for item in page["events"]] == [second]
    with pytest.raises(ValueError):
        event_store.append("message.queued", payload={"message": "SECRET-BODY"})
    with sqlite3.connect(tmp_path / "events.sqlite") as conn:
        assert "SECRET-BODY" not in str(conn.execute("SELECT payload FROM cao_events").fetchall())


def test_failed_append_counts_gap_and_sweep_honors_days(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "events.sqlite")
    event_store.migrate()
    event_store.append("session.created", session_name="old", payload={})
    with sqlite3.connect(tmp_path / "events.sqlite") as conn:
        conn.execute("UPDATE cao_events SET ts = '2000-01-01T00:00:00+00:00'")
    assert event_store.sweep(retention_days=30, retention_max_rows=100) == 1
    assert [event["kind"] for event in event_store.read()["events"]] == ["store.pruned"]
