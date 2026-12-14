"""Durable event store contract."""

import sqlite3

import pytest

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


def test_payload_cap(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "limits.sqlite")
    with pytest.raises(ValueError, match="size limit"):
        event_store.append("session.ended", payload={"reason": "x" * 4096})


def test_namespace_refusals():
    from cli_agent_orchestrator.models.event_store import EventPayload, register_namespace

    for name in ("store", "message", "audit", "not-valid"):
        with pytest.raises(ValueError):
            register_namespace(name, EventPayload)
    with pytest.raises(ValueError):
        register_namespace("valid", dict)


def test_session_end_preread_failure_counts_gap(tmp_path, monkeypatch):
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "session.sqlite")
    monkeypatch.setattr(database, "list_terminals_by_session", lambda name: [])
    event_store.migrate()

    def unavailable():
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(event_store, "_connect", unavailable)
        event_store.maybe_emit_session_ended("test", existed=True)
    event_store.append("session.created", payload={})
    assert "store.gap" in [event["kind"] for event in event_store.read()["events"]]


def test_sweep_extreme_retention_still_enforces_row_limit(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "retention.sqlite")
    for _ in range(3):
        event_store.append("session.created", payload={})
    assert event_store.sweep(retention_days=10**12, retention_max_rows=2) >= 1


def test_retention_row_setting_fits_sqlite_integer(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store, settings_service

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "overflow.sqlite")
    monkeypatch.setattr(
        settings_service, "_load", lambda: {"events": {"retention_max_rows": 2**64}}
    )
    monkeypatch.delenv("CAO_EVENTS_RETENTION_MAX_ROWS", raising=False)
    settings = settings_service.get_event_settings()
    assert settings["retention_max_rows"] == 2**63 - 1
    event_store.append("session.created", payload={})
    assert (
        event_store.sweep(
            retention_days=settings["retention_days"],
            retention_max_rows=settings["retention_max_rows"],
        )
        == 0
    )


def test_event_settings_precedence_and_invalid_overrides(monkeypatch, caplog):
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(
        settings_service,
        "_load",
        lambda: {"events": {"enabled": False, "retention_days": 7, "retention_max_rows": 12}},
    )
    for name in settings_service.EVENT_ENV_VARS.values():
        monkeypatch.delenv(name, raising=False)
    assert settings_service.get_event_settings() == {
        "enabled": False,
        "retention_days": 7,
        "retention_max_rows": 12,
    }
    monkeypatch.setenv("CAO_EVENTS_ENABLED", "1")
    monkeypatch.setenv("CAO_EVENTS_RETENTION_DAYS", "9")
    monkeypatch.setenv("CAO_EVENTS_RETENTION_MAX_ROWS", "24")
    assert settings_service.get_event_settings() == {
        "enabled": True,
        "retention_days": 9,
        "retention_max_rows": 24,
    }
    monkeypatch.setenv("CAO_EVENTS_ENABLED", "")
    monkeypatch.setenv("CAO_EVENTS_RETENTION_DAYS", "invalid")
    monkeypatch.setenv("CAO_EVENTS_RETENTION_MAX_ROWS", "")
    assert settings_service.get_event_settings() == {
        "enabled": False,
        "retention_days": 7,
        "retention_max_rows": 12,
    }
    assert "CAO_EVENTS_RETENTION_DAYS" in caplog.text
    monkeypatch.setattr(settings_service, "_load", lambda: {})
    for name in settings_service.EVENT_ENV_VARS.values():
        monkeypatch.delenv(name, raising=False)
    assert settings_service.get_event_settings() == settings_service.EVENT_DEFAULTS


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
    with closing_transaction(sqlite3.connect(tmp_path / "events.sqlite")) as conn:
        assert "SECRET-BODY" not in str(conn.execute("SELECT payload FROM cao_events").fetchall())


def test_sweep_honors_days(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "events.sqlite")
    event_store.migrate()
    event_store.append("session.created", subject_type="session", subject_id="old", payload={})
    with closing_transaction(sqlite3.connect(tmp_path / "events.sqlite")) as conn:
        conn.execute("UPDATE cao_events SET ts = '2000-01-01T00:00:00+00:00'")
    assert event_store.sweep(retention_days=30, retention_max_rows=100) == 1
    assert [event["kind"] for event in event_store.read()["events"]] == ["store.pruned"]


def test_append_with_connection_joins_caller_transaction_and_raises_on_failure(
    tmp_path, monkeypatch
):
    from cli_agent_orchestrator.services import event_store

    path = tmp_path / "atomic.sqlite"
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    event_store.migrate()
    with closing_transaction(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE task_state (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO task_state VALUES ('rolled-back')")
        event_store.append("session.created", payload={}, conn=conn)
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM task_state").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM cao_events").fetchone()[0] == 0

        conn.execute("INSERT INTO task_state VALUES ('committed')")
        event_store.append("session.created", payload={}, conn=conn)
        conn.commit()
        assert conn.execute("SELECT count(*) FROM task_state").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM cao_events").fetchone()[0] == 1

        conn.execute("PRAGMA query_only=ON")
        with pytest.raises(sqlite3.OperationalError):
            event_store.append("session.created", payload={}, conn=conn)
        conn.rollback()
        with monkeypatch.context() as patch:
            patch.setattr(event_store, "get_event_settings", lambda: {"enabled": False})
            with pytest.raises(RuntimeError, match="disabled"):
                event_store.append("session.created", payload={}, conn=conn)
    event_store.append("session.ended", payload={})
    assert "store.gap" not in [row["kind"] for row in event_store.read()["events"]]


def test_append_without_connection_isolated_and_recovers_gap(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    path = tmp_path / "best-effort.sqlite"
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    event_store.migrate()

    def unavailable():
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(event_store, "_connect", unavailable)
        assert event_store.append("session.created", payload={}) is None
    assert event_store.append("session.created", payload={}) is not None
    assert [row["kind"] for row in event_store.read()["events"]] == ["store.gap", "session.created"]


def test_retention_preserves_recent_events_and_enforces_row_cap(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    path = tmp_path / "retention.sqlite"
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    first = event_store.append("session.created", payload={})
    second = event_store.append("session.created", payload={})
    third = event_store.append("session.created", payload={})
    assert first is not None and second is not None and third is not None
    with closing_transaction(sqlite3.connect(path)) as conn:
        conn.execute(
            "UPDATE cao_events SET ts = '2000-01-01T00:00:00+00:00' WHERE seq = ?", (first,)
        )
    assert event_store.sweep(retention_days=30, retention_max_rows=2) == 1
    assert [row["seq"] for row in event_store.read()["events"][:2]] == [second, third]
    assert event_store.read(after=first)["truncated"] is False
    assert event_store.read(after=0)["truncated"] is False
    assert event_store.sweep(retention_days=30, retention_max_rows=1) == 2
    assert event_store.read(after=first)["truncated"] is True


def test_unknown_event_field_is_rejected(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "events.sqlite")
    with pytest.raises(ValueError, match="session_name"):
        event_store.append("session.created", session_name="typo", payload={})


def test_time_filters_accept_z_and_reject_invalid_values(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "events.sqlite")
    seq = event_store.append("session.created", payload={})
    assert seq is not None
    timestamp = event_store.read()["events"][0]["ts"]
    boundary = timestamp[:19] + "Z"
    assert [row["seq"] for row in event_store.read(since=boundary)["events"]] == [seq]
    assert [row["seq"] for row in event_store.read(until=boundary)["events"]] == []
    with pytest.raises(ValueError, match="since"):
        event_store.read(since="not-a-timestamp")


def test_sweep_migration_failure_is_best_effort(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "events.sqlite")

    def unavailable():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(event_store, "migrate", unavailable)
    assert event_store.sweep(retention_days=30, retention_max_rows=10) == 0


def test_emit_isolates_unexpected_settings_failure(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import event_store

    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "events.sqlite")

    def unreadable():
        raise RecursionError("corrupt settings")

    with monkeypatch.context() as patch:
        patch.setattr(event_store, "get_event_settings", unreadable)
        assert event_store.emit("session.created", payload={}) is None
    assert event_store.append("session.created", payload={}) is not None
    assert [row["kind"] for row in event_store.read()["events"]] == [
        "store.gap",
        "session.created",
    ]
