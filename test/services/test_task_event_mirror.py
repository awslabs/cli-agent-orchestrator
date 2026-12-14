"""Task-local history and the durable event timeline commit together."""

import json
import sqlite3
from importlib import reload

import pytest

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.models.event_store import EXTENSION_KINDS, TaskEvent, validate_payload
from cli_agent_orchestrator.services import event_store, task_events, task_service


@pytest.fixture
def task_db(tmp_path, monkeypatch):
    path = tmp_path / "tasks.db"
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    task_service.migrate()
    return path


def _rows(path, table):
    with sqlite3.connect(path) as conn:
        return conn.execute(f"SELECT * FROM {table}").fetchall()


def test_namespace_registration_survives_reimport():
    reload(task_events)
    assert EXTENSION_KINDS["task"] is TaskEvent


@pytest.mark.parametrize("kind", sorted(task_events.EVENT_KINDS))
def test_every_task_kind_mirrors_with_subject_and_actor(task_db, monkeypatch, kind):
    monkeypatch.setattr(task_events, "get_event_settings", lambda: {"enabled": True}, raising=False)
    monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": True})
    task = task_service.create("work", "out", actor="owner", working_directory=str(task_db.parent))
    with sqlite3.connect(task_db) as conn:
        task_events.record(conn, kind, task["id"], "owner", {})
    with sqlite3.connect(task_db) as conn:
        row = conn.execute(
            "SELECT kind, subject_type, subject_id, actor_id, payload FROM cao_events "
            "WHERE kind=?",
            (kind,),
        ).fetchone()
    assert row[:4] == (kind, "task", task["id"], "owner")
    assert json.loads(row[4])["task_id"] == task["id"]
    assert json.loads(row[4])["state"] == "draft"


def test_disabled_store_preserves_task_writes(task_db, monkeypatch):
    monkeypatch.setattr(
        task_events, "get_event_settings", lambda: {"enabled": False}, raising=False
    )
    monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": False})
    task = task_service.create("work", "out", actor="owner", working_directory=str(task_db.parent))
    assert task_service.get(task["id"])["state"] == "draft"
    assert len(_rows(task_db, "task_events")) == 1
    assert _rows(task_db, "cao_events") == []


def test_mirror_failure_rolls_back_task_and_local_history(task_db, monkeypatch):
    monkeypatch.setattr(task_events, "get_event_settings", lambda: {"enabled": True})
    monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": True})

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("mirror unavailable")

    monkeypatch.setattr(event_store, "append", broken)
    with pytest.raises(sqlite3.OperationalError, match="mirror unavailable"):
        task_service.create("work", "out", actor="owner", working_directory=str(task_db.parent))
    assert _rows(task_db, "tasks") == []
    assert _rows(task_db, "task_events") == []


def test_worst_case_check_payload_stays_within_cap(task_db, monkeypatch):
    monkeypatch.setattr(task_events, "get_event_settings", lambda: {"enabled": True}, raising=False)
    monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": True})
    task = task_service.create("work", "out", actor="owner", working_directory=str(task_db.parent))
    facts = [{"value": "🦊" * 10_000}] * 16
    with sqlite3.connect(task_db) as conn:
        task_events.record(
            conn, "task.check_evaluated", task["id"], "owner", {"facts": facts, "result": "unknown"}
        )
    with sqlite3.connect(task_db) as conn:
        payload = json.loads(
            conn.execute(
                "SELECT payload FROM cao_events WHERE kind='task.check_evaluated'"
            ).fetchone()[0]
        )
    assert validate_payload("task.check_evaluated", payload) == payload
    assert len(json.dumps(payload).encode("utf-8")) <= event_store.MAX_PAYLOAD_BYTES
    assert payload["facts_summary"]


def test_assigned_event_joins_spawn_edge_by_launch_not_terminal(task_db, monkeypatch):
    monkeypatch.setattr(task_events, "get_event_settings", lambda: {"enabled": True}, raising=False)
    monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": True})
    task = task_service.create("work", "out", actor="owner", working_directory=str(task_db.parent))
    task_service.approve(
        task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "out"}
    )
    with sqlite3.connect(task_db) as conn:
        conn.execute("CREATE TABLE spawn_edges (launch_id INTEGER, terminal_id TEXT)")
        conn.execute("INSERT INTO spawn_edges VALUES (123, 'worker')")
        conn.execute("INSERT INTO spawn_edges VALUES (456, 'worker')")
    task_service.assign(task["id"], actor="owner", assignee="worker", worker_launch_id=456)
    with sqlite3.connect(task_db) as conn:
        row = conn.execute(
            "SELECT spawn_edges.launch_id FROM cao_events JOIN spawn_edges ON "
            "spawn_edges.launch_id=json_extract(cao_events.payload, '$.worker_launch_id') "
            "WHERE cao_events.kind='task.assigned' AND spawn_edges.terminal_id='worker'"
        ).fetchone()
    assert row == (456,)
