"""Committed inbox and assignment facts are metadata-only and idempotent."""

import sqlite3

import pytest
from sqlalchemy import create_engine, event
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


def test_failed_attempts_distinguish_retry_and_final(lifecycle_db):
    message = database.create_inbox_message("caller", "worker", "private")
    database.record_delivery_failure(message.id, "private error", final=False)
    database.record_delivery_failure(message.id, "private error", final=True)
    failures = [
        event
        for event in event_store.read()["events"]
        if event["kind"] == "message.failed" and event["subject_id"] == str(message.id)
    ]
    assert [event["payload"]["final"] for event in failures] == [False, True]
    assert all("private error" not in str(event) for event in failures)


def test_session_bulk_delete_emits_ended_events(lifecycle_db):
    assert database.delete_terminals_by_session("cao-test", end_reason="session_teardown") == 2
    assert database.delete_terminals_by_session("cao-test", end_reason="session_teardown") == 0
    events = event_store.read()["events"]
    ended = [event for event in events if event["kind"] == "terminal.ended"]
    assert sorted((event["subject_id"], event["payload"]["reason"]) for event in ended) == [
        ("caller", "session_teardown"),
        ("worker", "session_teardown"),
    ]
    assert [event["kind"] for event in events].count("session.ended") == 1


@pytest.mark.parametrize(
    "delete",
    [
        lambda: database.delete_terminal("worker", end_reason="deleted"),
        lambda: database.delete_terminals_by_session("cao-test", end_reason="deleted"),
        lambda: database.delete_terminals_by_ids(["caller", "worker"], end_reason="deleted"),
    ],
    ids=["one", "session", "ids"],
)
def test_ended_names_the_launch_of_the_deleted_row(lifecycle_db, delete):
    """Also when a later launch has taken the terminal id before the event is written."""
    with database.SessionLocal() as session:
        session.query(database.TerminalModel).filter_by(id="worker").update(
            {"launch_uid": "launch-deleted"}
        )
        session.commit()

    def reuse_the_id(_session):
        with closing_transaction(sqlite3.connect(lifecycle_db)) as conn:
            conn.execute(
                "INSERT INTO terminals (id, tmux_session, tmux_window, provider, launch_uid) "
                "VALUES ('worker', 'cao-test', 'worker', 'mock_cli', 'launch-later')"
            )

    event.listen(database.SessionLocal, "after_commit", reuse_the_id, once=True)
    assert delete()

    assert database.get_terminal_metadata("worker")["launch_uid"] == "launch-later"
    ended = {
        row["subject_id"]: row["payload"]
        for row in event_store.read(kinds=["terminal.ended"])["events"]
    }
    assert ended["worker"] == {"reason": "deleted", "launch_uid": "launch-deleted"}
    # ``caller`` is a row from before launches had an ID.
    assert ended.get("caller", {"reason": "deleted", "launch_uid": None}) == {
        "reason": "deleted",
        "launch_uid": None,
    }


def test_delivery_failure_bookkeeping_error_counts_gap(lifecycle_db, monkeypatch):
    from cli_agent_orchestrator.services import inbox_service

    def fail_write(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(inbox_service, "record_delivery_failure", fail_write)
    message = database.create_inbox_message("caller", "worker", "task")
    assert (
        inbox_service._record_failure(message.id, "failed")
        == inbox_service.INBOX_MAX_DELIVERY_ATTEMPTS
    )
    event_store.emit("session.created", subject_type="session", subject_id="next", payload={})
    assert [event["kind"] for event in event_store.read()["events"]][-2:] == [
        "store.gap",
        "session.created",
    ]


@pytest.mark.parametrize("reported", [False, True])
def test_delivery_retry_and_final_flags(lifecycle_db, monkeypatch, reported):
    from cli_agent_orchestrator.backends.base import InputNotSentError
    from cli_agent_orchestrator.models.terminal import TerminalStatus
    from cli_agent_orchestrator.services import inbox_service

    monkeypatch.setattr(inbox_service, "INBOX_SUBMIT_CONFIRMATION", False)
    monkeypatch.setattr(
        inbox_service.status_monitor, "get_status", lambda _terminal: TerminalStatus.IDLE
    )

    def fail_dispatch(*_args, **_kwargs):
        raise InputNotSentError("missing pane")

    monkeypatch.setattr(inbox_service.terminal_service, "dispatch_input", fail_dispatch)
    message = database.create_inbox_message("caller", "worker", "task")
    service = inbox_service.InboxService()
    if reported:
        service.deliver_pending("worker", report_to_sender=message.id)
        expected = [True]
    else:
        for _attempt in range(inbox_service.INBOX_MAX_DELIVERY_ATTEMPTS):
            service.deliver_pending("worker")
        expected = [False] * (inbox_service.INBOX_MAX_DELIVERY_ATTEMPTS - 1) + [True]
    failures = [
        event
        for event in event_store.read()["events"]
        if event["kind"] == "message.failed" and event["subject_id"] == str(message.id)
    ]
    assert [event["payload"]["final"] for event in failures] == expected


def test_orphaned_pending_message_has_final_failure(lifecycle_db):
    from datetime import datetime, timedelta, timezone

    message = database.create_inbox_message("caller", "worker", "private")
    assert database.delete_terminal("worker", end_reason="pane_closed")
    with database.SessionLocal() as session:
        session.query(database.InboxModel).filter_by(id=message.id).update(
            {"created_at": datetime.now(timezone.utc) - timedelta(days=1)}
        )
        session.commit()
    assert str(message.id) in database.fail_orphaned_pending_messages(min_age_seconds=60)
    failures = [
        event for event in event_store.read()["events"] if event["kind"] == "message.failed"
    ]
    assert failures[0]["payload"]["final"] is True


def test_single_terminal_delete_emits_once(lifecycle_db):
    assert database.delete_terminal("worker", end_reason="pane_closed")
    assert not database.delete_terminal("worker", end_reason="pane_closed")
    ended = [event for event in event_store.read()["events"] if event["kind"] == "terminal.ended"]
    assert [(event["subject_id"], event["payload"]["reason"]) for event in ended] == [
        ("worker", "pane_closed")
    ]


def test_closed_event_preread_failure_counts_gap(lifecycle_db, monkeypatch):
    edge = database.create_delegation_edge("caller", "worker", EdgeSource.ASSIGN)
    original = database.SessionLocal

    def unavailable():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(database, "SessionLocal", unavailable)
    database._closed_event(edge.id, EdgeState.REPLIED)
    monkeypatch.setattr(database, "SessionLocal", original)
    event_store.append("session.created", payload={})
    assert "store.gap" in [event["kind"] for event in event_store.read()["events"]]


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


def test_delivered_reply_closes_assignment_once(lifecycle_db):
    edge = database.create_delegation_edge("caller", "worker", EdgeSource.SEND_MESSAGE)
    reply = database.create_inbox_message("worker", "caller", "reply")
    assert database.mark_reply_in_flight(edge.id, reply.id)
    assert database.close_edges_replied_by([reply.id]) == 1
    assert database.close_edges_replied_by([reply.id]) == 0
    closed = [row for row in event_store.read()["events"] if row["kind"] == "assignment.closed"]
    assert [row["subject_id"] for row in closed] == [str(edge.id)]


def test_sweep_closes_delivered_reply_once(lifecycle_db):
    edge = database.create_delegation_edge("caller", "worker", EdgeSource.SEND_MESSAGE)
    reply = database.create_inbox_message("worker", "caller", "reply")
    assert database.mark_reply_in_flight(edge.id, reply.id)
    with database.SessionLocal() as session:
        session.query(database.InboxModel).filter(database.InboxModel.id == reply.id).update(
            {database.InboxModel.status: "delivered"}
        )
        session.commit()
    assert database.close_edges_with_delivered_reply("caller", reply.id) == 1
    assert database.close_edges_with_delivered_reply("caller", reply.id) == 0
    closed = [row for row in event_store.read()["events"] if row["kind"] == "assignment.closed"]
    assert [row["subject_id"] for row in closed] == [str(edge.id)]


def test_bulk_teardown_closes_assignment_once(lifecycle_db):
    edge = database.create_delegation_edge("caller", "worker", EdgeSource.ASSIGN)
    assert database.delete_terminals_by_ids(["worker"], end_reason="deleted") == 1
    assert database.delete_terminals_by_ids(["worker"], end_reason="deleted") == 0
    closed = [row for row in event_store.read()["events"] if row["kind"] == "assignment.closed"]
    assert [row["subject_id"] for row in closed] == [str(edge.id)]
    ended = [row for row in event_store.read()["events"] if row["kind"] == "terminal.ended"]
    assert [(row["subject_id"], row["payload"]["reason"]) for row in ended] == [
        ("worker", "deleted")
    ]


def test_queued_orchestration_type_is_recorded_when_supplied(lifecycle_db):
    message = database.create_inbox_message(
        "caller", "worker", "private body", orchestration_type="assign"
    )
    events = [row for row in event_store.read()["events"] if row["kind"] == "message.queued"]
    assert events[-1]["subject_id"] == str(message.id)
    assert events[-1]["payload"]["orchestration_type"] == "assign"


def test_assign_deliver_close_reads_back_in_order(lifecycle_db, monkeypatch):
    from cli_agent_orchestrator.models.terminal import TerminalStatus
    from cli_agent_orchestrator.services import inbox_service

    monkeypatch.setattr(inbox_service, "INBOX_SUBMIT_CONFIRMATION", False)
    monkeypatch.setattr(
        inbox_service.status_monitor, "get_status", lambda _terminal: TerminalStatus.IDLE
    )
    monkeypatch.setattr(
        inbox_service.terminal_service, "dispatch_input", lambda *_args, **_kw: None
    )
    message = database.create_inbox_message("caller", "worker", "task")
    edge = database.create_delegation_edge(
        "caller", "worker", EdgeSource.ASSIGN, message_id=message.id
    )
    assert inbox_service.InboxService().deliver_pending("worker") == 1
    assert database.close_delegation_edge(edge.id, EdgeState.REPLIED)
    events = event_store.read()["events"]
    assert [row["kind"] for row in events] == [
        "message.queued",
        "assignment.opened",
        "message.delivered",
        "assignment.closed",
    ]
    assert events[2]["payload"]["attempts"] == 1


def test_dispatch_failure_never_records_delivery(lifecycle_db, monkeypatch):
    from cli_agent_orchestrator.backends.base import InputNotSentError
    from cli_agent_orchestrator.models.terminal import TerminalStatus
    from cli_agent_orchestrator.services import inbox_service

    monkeypatch.setattr(inbox_service, "INBOX_SUBMIT_CONFIRMATION", False)
    monkeypatch.setattr(
        inbox_service.status_monitor, "get_status", lambda _terminal: TerminalStatus.IDLE
    )

    def missing_pane(*_args, **_kwargs):
        raise InputNotSentError("missing pane")

    monkeypatch.setattr(inbox_service.terminal_service, "dispatch_input", missing_pane)
    database.create_inbox_message("caller", "worker", "task")
    assert inbox_service.InboxService().deliver_pending("worker") == -1
    events = event_store.read()["events"]
    assert "message.delivered" not in [row["kind"] for row in events]
    assert [row["payload"]["final"] for row in events if row["kind"] == "message.failed"] == [False]


def test_close_with_message_emits_once(lifecycle_db):
    edge = database.create_delegation_edge("caller", "worker", EdgeSource.ASSIGN)
    assert database.close_delegation_edge_with_message(
        edge.id, EdgeState.REPLIED, "worker", "caller", "done"
    )
    assert not database.close_delegation_edge_with_message(
        edge.id, EdgeState.REPLIED, "worker", "caller", "done"
    )
    closed = [row for row in event_store.read()["events"] if row["kind"] == "assignment.closed"]
    assert [row["subject_id"] for row in closed] == [str(edge.id)]


def test_close_with_message_emits_once_for_each_covered_edge(lifecycle_db):
    first, covered = [
        database.create_delegation_edge("caller", "worker", EdgeSource.ASSIGN) for _ in range(2)
    ]
    assert database.close_delegation_edge_with_message(
        first.id, EdgeState.REPLIED, "worker", "caller", "done", also_close=[covered.id]
    )
    closed = [row for row in event_store.read()["events"] if row["kind"] == "assignment.closed"]
    assert sorted(row["subject_id"] for row in closed) == [str(first.id), str(covered.id)]
