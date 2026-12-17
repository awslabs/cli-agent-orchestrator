"""Task state, provenance, and deterministic completion contracts."""

import sqlite3

import pytest

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.services import task_service
from cli_agent_orchestrator.services.done_checks import (
    canonical_hash,
    evaluate_facts,
    validate_check,
)
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def task_db(tmp_path, monkeypatch):
    path = tmp_path / "tasks.db"
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    task_service.migrate()
    return path


def _draft(task_db, **kwargs):
    return task_service.create(
        "a task", "an output", actor="owner", working_directory=str(task_db.parent), **kwargs
    )


def _approve(task):
    return task_service.approve(
        task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "out.txt"}
    )


def test_transitions_and_done_latches(task_db):
    task = _draft(task_db)
    assert task["state"] == "draft"
    with pytest.raises(ValueError):
        task_service.assign(task["id"], actor="owner", assignee="worker")
    approved = _approve(task)
    assert approved["state"] == "ready"
    with pytest.raises(ValueError):
        task_service.approve(
            task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "other"}
        )
    assigned = task_service.assign(task["id"], actor="owner", assignee="worker")
    assert assigned["state"] == "assigned"
    with pytest.raises(PermissionError):
        task_service.report_status(task["id"], actor="owner", worker_status="reported_done")
    assert (
        task_service.report_status(task["id"], actor="worker", worker_status="reported_done")[
            "state"
        ]
        == "assigned"
    )
    assert task_service.get(task["id"])["check_result"] == "fail"
    (task_db.parent / "out.txt").write_text("output")
    assert task_service.evaluate(task["id"], actor="owner")["state"] == "done"
    with pytest.raises(ValueError):
        task_service.hold(task["id"], actor="owner")


def test_cycle_waiting_and_terminal_end_once(task_db):
    first = _draft(task_db)
    second = _draft(task_db, depends_on=[first["id"]])
    with pytest.raises(ValueError):
        task_service.change_dependencies(first["id"], actor="owner", depends_on=[second["id"]])
    assert _approve(second)["state"] == "waiting"
    _approve(first)
    task_service.assign(first["id"], actor="owner", assignee="worker")
    assert task_service.terminal_ended("worker") == 1
    assert task_service.terminal_ended("worker") == 0
    assert task_service.get(first["id"])["state"] == "ready"


def test_history_failure_rolls_back(task_db, monkeypatch):
    task = _draft(task_db)

    def broken(*args, **kwargs):
        raise RuntimeError("cannot write event")

    monkeypatch.setattr(task_service.task_events, "record", broken)
    with pytest.raises(RuntimeError):
        _approve(task)
    assert task_service.get(task["id"])["state"] == "draft"


def test_validation_and_unknown_fail_closed(task_db):
    for path in ("../escape", str(task_db.parent.parent / "escape")):
        with pytest.raises(ValueError):
            validate_check({"kind": "artifact_present@1", "path": path}, task_db.parent)
    (task_db.parent / "link").symlink_to(task_db.parent.parent)
    with pytest.raises(ValueError):
        validate_check({"kind": "artifact_present@1", "path": "link/escape"}, task_db.parent)
    spec = {
        "all": [
            {"kind": "artifact_present@1", "path": "out"},
            {"kind": "person_accepted@1", "who": "someone", "ask": "Accept?"},
        ]
    }
    validate_check(spec, task_db.parent)
    facts = [{"exists": True, "size": 1, "sha256": "a"}, None]
    assert evaluate_facts(spec, facts) == "unknown"
    assert evaluate_facts(spec, facts) == evaluate_facts(spec, facts)


def test_acceptance_cli_only_and_no_body_in_events(task_db):
    task = _draft(task_db)
    task_service.approve(
        task["id"],
        actor="owner",
        check={"kind": "person_accepted@1", "who": "person", "ask": "Accept?"},
    )
    task_service.assign(task["id"], actor="owner", assignee="worker")
    task_service.report_status(task["id"], actor="worker", worker_status="reported_done")
    with pytest.raises(PermissionError):
        task_service.accept(task["id"], actor="person", channel="mcp")
    assert task_service.accept(task["id"], actor="person", channel="cli")["trust"] == "advisory"
    with closing_transaction(sqlite3.connect(task_db)) as conn:
        history = str(conn.execute("SELECT payload FROM task_events").fetchall())
    assert "Accept?" not in history


def test_reader_exception_is_unknown_and_frozen_check_is_unchanged(task_db, monkeypatch):
    task = _draft(task_db)
    approved = _approve(task)
    original_hash = approved["check_hash"]
    original_check = approved["done_check"]
    requested = {"kind": "artifact_present@1", "path": "different"}
    changed = task_service.request_check_change(task["id"], actor="owner", check=requested)
    assert changed["done_check"] == original_check
    assert changed["check_hash"] == original_hash
    assert changed["approved_by"] == "owner"
    assert canonical_hash(original_check) == original_hash
    assert canonical_hash(dict(reversed(list(original_check.items())))) == original_hash
    task_service.assign(task["id"], actor="owner", assignee="worker")

    def unreadable(*args, **kwargs):
        raise OSError("source unavailable")

    monkeypatch.setattr(task_service, "read_facts", unreadable)
    result = task_service.report_status(task["id"], actor="worker", worker_status="reported_done")
    assert result["check_result"] == "unknown"
    assert result["state"] == "assigned"
    with closing_transaction(sqlite3.connect(task_db)) as conn:
        events = conn.execute(
            "SELECT kind FROM task_events WHERE task_id=?", (task["id"],)
        ).fetchall()
    assert ("task.check_change_requested",) in events
    assert ("task.check_evaluated",) in events
    assert ("task.done",) not in events


def test_indirect_cycle_and_dependency_release(task_db):
    first = _draft(task_db)
    second = _draft(task_db, depends_on=[first["id"]])
    third = _draft(task_db, depends_on=[second["id"]])
    with pytest.raises(ValueError, match="cycle"):
        task_service.change_dependencies(first["id"], actor="owner", depends_on=[third["id"]])
    _approve(second)
    _approve(third)
    _approve(first)
    task_service.assign(first["id"], actor="owner", assignee="worker")
    (task_db.parent / "out.txt").write_text("output")
    task_service.evaluate(first["id"], actor="owner")
    assert task_service.get(second["id"])["state"] == "ready"
    assert task_service.get(third["id"])["state"] == "waiting"


@pytest.mark.parametrize("state", ["draft", "waiting", "ready", "assigned", "held"])
def test_cancel_from_each_non_final_state(task_db, state):
    task = _draft(task_db, depends_on=[] if state != "waiting" else [_draft(task_db)["id"]])
    if state != "draft":
        _approve(task)
    if state == "assigned":
        task_service.assign(task["id"], actor="owner", assignee="worker")
    if state == "held":
        task_service.hold(task["id"], actor="owner")
    assert task_service.get(task["id"])["state"] == state
    assert task_service.cancel(task["id"], actor="owner")["state"] == "cancelled"
    with pytest.raises(ValueError):
        task_service.cancel(task["id"], actor="owner")


def test_migration_idempotent_and_bad_spec_refused(task_db):
    task_service.migrate()
    task = _draft(task_db)
    with pytest.raises(ValueError):
        task_service.approve(task["id"], actor="owner", check={"kind": "command_passes@1"})
    with pytest.raises(ValueError):
        task_service.approve(
            task["id"],
            actor="owner",
            check={"all": [{"kind": "artifact_present@1", "path": "out"}] * 17},
        )
    assert task_service.get(task["id"])["state"] == "draft"


def test_worker_evidence_and_history_never_store_message_body(task_db):
    task = _draft(task_db)
    _approve(task)
    task_service.assign(task["id"], actor="owner", assignee="worker")
    secret_body = "a worker message containing an untrusted secret"
    task_service.report_status(
        task["id"], actor="worker", worker_status="working", evidence=[secret_body]
    )
    with closing_transaction(sqlite3.connect(task_db)) as conn:
        row = str(conn.execute("SELECT evidence FROM tasks WHERE id=?", (task["id"],)).fetchone())
        history = str(
            conn.execute(
                "SELECT payload FROM task_events WHERE task_id=?", (task["id"],)
            ).fetchall()
        )
    assert secret_body not in row + history
    assert len(task_service.get(task["id"])["evidence"][0]["sha256"]) == 64
