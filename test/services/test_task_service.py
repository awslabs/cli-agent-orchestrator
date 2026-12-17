"""Exhaustive state-machine refusals and transactional task history."""

import hashlib
import json
import sqlite3
from itertools import product

import pytest
from pydantic import ValidationError

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.models.task import TaskInput, WorkerReport
from cli_agent_orchestrator.services import task_service
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

CHECK = {"kind": "artifact_present@1", "path": "result.txt"}
OTHER_CHECK = {"kind": "artifact_present@1", "path": "different.txt"}
ALL_STATES = ("draft", "waiting", "ready", "assigned", "held", "done", "cancelled")
ALLOWED_ACTIONS = {
    "approve": {"draft"},
    "assign": {"ready"},
    "status": {"assigned"},
    "evaluate": {"assigned"},
    "hold": {"draft", "waiting", "ready", "assigned"},
    "cancel": {"draft", "waiting", "ready", "assigned", "held"},
    "change_dependencies": {"draft"},
    "request_check_change": {"waiting", "ready", "assigned", "held"},
}
ISSUE_EDGES = {
    ("draft", "waiting"),
    ("draft", "ready"),
    ("waiting", "ready"),
    ("ready", "assigned"),
    ("assigned", "ready"),
    ("assigned", "done"),
    *((state, "held") for state in ("draft", "waiting", "ready", "assigned")),
    *((state, "cancelled") for state in ("draft", "waiting", "ready", "assigned", "held")),
}


@pytest.fixture
def task_home(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    return tmp_path


def draft(task_home, depends_on=None):
    return task_service.create(
        "work", "result", actor="owner", working_directory=str(task_home), depends_on=depends_on
    )


def test_list_tasks_reads_once_and_preserves_serialised_rows(task_home, monkeypatch):
    first = draft(task_home)
    second = draft(task_home, [first["id"]])
    expected = [task_service.get(second["id"]), task_service.get(first["id"])]
    original_db = task_service._db
    statements = []

    from contextlib import contextmanager

    @contextmanager
    def tracing_db(*args, **kwargs):
        with original_db(*args, **kwargs) as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(task_service, "_db", tracing_db)
    assert task_service.list_tasks() == expected
    assert len([statement for statement in statements if statement.startswith("SELECT")]) == 1


def test_unknown_dependency_is_distinct_from_missing_task(task_home):
    with pytest.raises(ValueError, match="^unknown dependency$"):
        draft(task_home, ["missing"])
    existing = draft(task_home)
    with pytest.raises(ValueError, match="^unknown dependency$"):
        task_service.change_dependencies(existing["id"], actor="owner", depends_on=["missing"])


def task_in_state(task_home, state):
    parent = draft(task_home) if state == "waiting" else None
    task = draft(task_home, depends_on=[parent["id"]] if parent else None)
    if state != "draft":
        task_service.approve(task["id"], actor="owner", check=CHECK)
    if state in {"assigned", "done"}:
        task_service.assign(task["id"], actor="owner", assignee="worker")
    if state == "held":
        task_service.hold(task["id"], actor="owner")
    if state == "done":
        (task_home / "result.txt").write_text("result")
        task_service.evaluate(task["id"], actor="worker")
    if state == "cancelled":
        task_service.cancel(task["id"], actor="owner")
    assert task_service.get(task["id"])["state"] == state
    return task["id"]


@pytest.mark.parametrize(
    "correlation",
    [{"other": "run"}, {"run_id": "has space"}, {"session": "x" * 129}],
)
def test_task_input_refuses_invalid_correlation(task_home, correlation):
    with pytest.raises(ValidationError, match="correlation accepts only short"):
        TaskInput(
            title="work",
            expected_output="result",
            working_directory=str(task_home),
            correlation=correlation,
        )


def test_worker_report_refuses_more_than_sixteen_evidence_references():
    with pytest.raises(ValidationError):
        WorkerReport(worker_status="working", evidence=["ref"] * 17)


def test_worker_report_refuses_a_long_evidence_reference_without_changing_task(task_home):
    task_id = task_in_state(task_home, "assigned")
    before = task_service.get(task_id)
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        event_count = connection.execute(
            "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    with pytest.raises(ValueError, match="evidence references must be short"):
        task_service.report_status(
            task_id, actor="worker", worker_status="working", evidence=["r" * 201]
        )
    assert task_service.get(task_id) == before
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            == event_count
        )


@pytest.mark.parametrize("state", ["draft", "held", "done", "cancelled"])
def test_accept_refuses_closed_states_without_changing_row_or_history(task_home, state):
    task_id = task_in_state(task_home, state)
    before = task_service.get(task_id)
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        event_count = connection.execute(
            "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    with pytest.raises(ValueError, match="task not open for acceptance"):
        task_service.accept(task_id, actor="owner", channel="cli")
    assert task_service.get(task_id) == before
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            == event_count
        )


@pytest.mark.parametrize("from_state,to_state", list(product(ALL_STATES, repeat=2)))
def test_issue_state_pair_matrix_refuses_every_unlisted_edge(task_home, from_state, to_state):
    if (from_state, to_state) in ISSUE_EDGES:
        pytest.skip("allowed edge exercised through its public operation")
    task_id = task_in_state(task_home, from_state)
    original = task_service.get(task_id)
    with pytest.raises((ValueError, PermissionError)):
        task_service._finish(task_id, actor="owner", target=to_state)
    assert task_service.get(task_id) == original


@pytest.mark.parametrize("from_state", ALL_STATES)
@pytest.mark.parametrize(
    ("action", "allowed_state", "result_state"),
    [
        ("approve", "draft", "ready"),
        ("assign", "ready", "assigned"),
        ("terminal_ended", "assigned", "ready"),
        ("release_orphans", "assigned", "ready"),
        ("evaluate", "assigned", "done"),
    ],
)
def test_public_operations_preserve_disallowed_states_and_history(
    task_home, from_state, action, allowed_state, result_state
):
    task_id = task_in_state(task_home, from_state)
    before = task_service.get(task_id)
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        event_count = connection.execute(
            "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    if action == "evaluate" and from_state == "assigned":
        (task_home / "result.txt").write_text("ready")
    if action == "release_orphans":
        with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
            connection.execute("CREATE TABLE terminals (id TEXT PRIMARY KEY)")
    actions = {
        "approve": lambda: task_service.approve(task_id, actor="owner", check=CHECK),
        "assign": lambda: task_service.assign(task_id, actor="owner", assignee="worker"),
        "terminal_ended": lambda: task_service.terminal_ended("worker"),
        "release_orphans": task_service.release_orphans,
        "evaluate": lambda: task_service.evaluate(task_id, actor="owner"),
    }
    if from_state == allowed_state:
        actions[action]()
        assert task_service.get(task_id)["state"] == result_state
        return
    try:
        actions[action]()
    except (ValueError, PermissionError):
        pass
    assert task_service.get(task_id) == before
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            == event_count
        )


def test_even_assigned_cannot_force_done_outside_the_evaluator(task_home):
    task_id = task_in_state(task_home, "assigned")
    with pytest.raises(ValueError):
        task_service._finish(task_id, actor="owner", target="done")
    assert task_service.get(task_id)["state"] == "assigned"


@pytest.mark.parametrize("action", ["approve", "check-change"])
def test_depth_four_check_refused_at_both_entry_points(task_home, action):
    task_id = draft(task_home)["id"]
    if action == "check-change":
        task_service.approve(task_id, actor="owner", check=CHECK)
    before = task_service.get(task_id)
    nested = CHECK
    for _ in range(4):
        nested = {"all": [nested]}
    with pytest.raises(ValueError):
        if action == "approve":
            task_service.approve(task_id, actor="owner", check=nested)
        else:
            task_service.request_check_change(task_id, actor="owner", check=nested)
    assert task_service.get(task_id) == before


def test_repeated_cli_acceptance_records_one_acceptance(task_home):
    task_id = draft(task_home)["id"]
    person = {"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"}
    task_service.approve(task_id, actor="owner", check={"all": [person, CHECK]})
    task_service.assign(task_id, actor="owner", assignee="worker")
    task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    accepted_events = "SELECT count(*) FROM task_events WHERE task_id=? AND kind='task.accepted'"
    first = task_service.accept(task_id, actor="owner", channel="cli")
    assert first["check_result"] == "fail"
    assert task_service.accept(task_id, actor="owner", channel="cli") == first
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert connection.execute(accepted_events, (task_id,)).fetchone()[0] == 1


@pytest.mark.parametrize("combined", [False, True])
def test_person_acceptance_after_reported_done_runs_the_check(task_home, combined):
    check = {"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"}
    if combined:
        check = {"all": [check, CHECK]}
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check=check)
    task_service.assign(task_id, actor="owner", assignee="worker")
    if combined:
        (task_home / "result.txt").write_text("ready")

    before = task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    assert before["state"] == "assigned"
    assert before["check_result"] == "fail"

    acceptance = task_service.accept(task_id, actor="owner", channel="cli")
    assert acceptance["channel"] == "cli"
    assert acceptance["trust"] == "advisory"
    assert acceptance["state"] == "done"
    after = task_service.get(task_id)
    assert after["state"] == "done"
    assert after["check_result"] == "pass"


@pytest.mark.parametrize("final_state", ["done", "cancelled"])
def test_check_change_cannot_modify_final_task(task_home, final_state):
    task_id = task_in_state(task_home, final_state)
    before = task_service.get(task_id)
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        count = connection.execute(
            "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    with pytest.raises(ValueError):
        task_service.request_check_change(task_id, actor="owner", check=OTHER_CHECK)
    assert task_service.get(task_id) == before
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            == count
        )


@pytest.mark.parametrize(
    "state,action",
    [
        (state, action)
        for action, allowed_states in ALLOWED_ACTIONS.items()
        for state in ALL_STATES
        if state not in allowed_states
    ],
)
def test_every_disallowed_transition_preserves_row_and_history(task_home, state, action):
    task_id = task_in_state(task_home, state)
    before = task_service.get(task_id)
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        event_count = connection.execute(
            "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
        ).fetchone()[0]
    actions = {
        "approve": lambda: task_service.approve(task_id, actor="owner", check=CHECK),
        "assign": lambda: task_service.assign(task_id, actor="owner", assignee="worker"),
        "status": lambda: task_service.report_status(
            task_id, actor="worker", worker_status="reported_done"
        ),
        "evaluate": lambda: task_service.evaluate(task_id, actor="owner"),
        "hold": lambda: task_service.hold(task_id, actor="owner"),
        "cancel": lambda: task_service.cancel(task_id, actor="owner"),
        "change_dependencies": lambda: task_service.change_dependencies(
            task_id, actor="owner", depends_on=[]
        ),
        "request_check_change": lambda: task_service.request_check_change(
            task_id, actor="owner", check=OTHER_CHECK
        ),
    }
    with pytest.raises((ValueError, PermissionError)):
        actions[action]()
    assert task_service.get(task_id) == before
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM task_events WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            == event_count
        )


def test_indirect_dependency_cycle_does_not_mutate_graph(task_home):
    first = draft(task_home)
    second = draft(task_home, [first["id"]])
    third = draft(task_home, [second["id"]])
    with pytest.raises(ValueError, match="cycle"):
        task_service.change_dependencies(first["id"], actor="owner", depends_on=[third["id"]])
    assert task_service.get(first["id"])["depends_on"] == []


def test_approved_check_changes_only_by_request_event_and_never_mutates(task_home):
    task_id = draft(task_home)["id"]
    approved = task_service.approve(task_id, actor="owner", check=CHECK)
    with pytest.raises(ValueError):
        task_service.approve(task_id, actor="owner", check=OTHER_CHECK)
    requested = task_service.request_check_change(task_id, actor="owner", check=OTHER_CHECK)
    assert requested["done_check"] == approved["done_check"]
    assert requested["check_hash"] == approved["check_hash"]
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        events = connection.execute(
            "SELECT kind FROM task_events WHERE task_id=? ORDER BY rowid", (task_id,)
        ).fetchall()
    assert events[-1][0] == "task.check_change_requested"


def test_history_write_failure_rolls_back_row_and_version(task_home, monkeypatch):
    task_id = draft(task_home)["id"]
    before = task_service.get(task_id)

    def fail_history(*args, **kwargs):
        raise sqlite3.OperationalError("history unavailable")

    monkeypatch.setattr(task_service.task_events, "record", fail_history)
    with pytest.raises(sqlite3.OperationalError, match="history unavailable"):
        task_service.approve(task_id, actor="owner", check=CHECK)
    assert task_service.get(task_id) == before


def test_evaluation_reads_artifact_before_obtaining_write_lock(task_home, monkeypatch):
    task_id = task_in_state(task_home, "assigned")
    (task_home / "result.txt").write_text("complete")
    original_read = task_service.read_facts

    def read_while_writing(*args, **kwargs):
        with closing_transaction(sqlite3.connect(constants.DATABASE_FILE, timeout=0.1)) as writer:
            writer.execute("UPDATE tasks SET title=title WHERE id=?", (task_id,))
        return original_read(*args, **kwargs)

    monkeypatch.setattr(task_service, "read_facts", read_while_writing)
    result = task_service.evaluate(task_id, actor="worker")
    assert result["state"] == "done"
    assert result["check_result"] == "pass"


def test_evaluation_refuses_version_changed_during_fact_read(task_home, monkeypatch):
    task_id = task_in_state(task_home, "assigned")
    (task_home / "result.txt").write_text("complete")
    original_read = task_service.read_facts

    def change_version(*args, **kwargs):
        with closing_transaction(sqlite3.connect(constants.DATABASE_FILE, timeout=0.1)) as writer:
            writer.execute("UPDATE tasks SET version=version+1 WHERE id=?", (task_id,))
        return original_read(*args, **kwargs)

    monkeypatch.setattr(task_service, "read_facts", change_version)
    with pytest.raises(ValueError, match="stale task version"):
        task_service.evaluate(task_id, actor="worker")
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM task_events WHERE kind='task.check_evaluated'"
            ).fetchone()[0]
            == 0
        )


def test_terminal_end_releases_assigned_task_once(task_home):
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check=CHECK)
    task_service.assign(task_id, actor="owner", assignee="worker")
    assert task_service.terminal_ended("worker") == 1
    ready = task_service.get(task_id)
    assert ready["state"] == "ready"
    assert ready["assignee"] is None
    assert task_service.terminal_ended("worker") == 0
    assert task_service.get(task_id) == ready
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM task_events WHERE task_id=? AND kind='task.released'",
                (task_id,),
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("state", ["draft", "waiting", "ready", "assigned"])
def test_hold_is_allowed_from_every_non_held_non_final_state(task_home, state):
    task_id = task_in_state(task_home, state)
    assert task_service.hold(task_id, actor="owner")["state"] == "held"
    assert task_service.get(task_id)["state"] == "held"


@pytest.mark.parametrize("state", ["draft", "waiting", "ready", "assigned", "held"])
def test_cancel_is_allowed_from_every_non_final_state(task_home, state):
    task_id = task_in_state(task_home, state)
    assert task_service.cancel(task_id, actor="owner")["state"] == "cancelled"


def test_waiting_releases_only_after_dependency_done_and_done_latches(task_home):
    parent = draft(task_home)
    child = draft(task_home, [parent["id"]])
    assert task_service.approve(child["id"], actor="owner", check=CHECK)["state"] == "waiting"
    assert task_service.approve(parent["id"], actor="owner", check=CHECK)["state"] == "ready"
    task_service.assign(parent["id"], actor="owner", assignee="worker")
    assert task_service.get(child["id"])["state"] == "waiting"
    assert task_service.evaluate(parent["id"], actor="worker")["state"] == "assigned"
    (task_home / "result.txt").write_text("complete")
    completed = task_service.evaluate(parent["id"], actor="worker")
    assert completed["state"] == "done"
    assert completed["check_result"] == "pass"
    assert task_service.get(child["id"])["state"] == "ready"
    with pytest.raises((ValueError, PermissionError)):
        task_service.assign(parent["id"], actor="owner", assignee="worker-2")


def test_unchanged_preexisting_artifact_does_not_reach_done(task_home):
    """An artifact that existed before the first assignment must change to count."""
    (task_home / "result.txt").write_text("old result")
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check=CHECK)
    task_service.assign(task_id, actor="owner", assignee="worker")

    reported = task_service.report_status(task_id, actor="worker", worker_status="reported_done")

    assert reported["state"] == "assigned"
    assert reported["check_result"] == "fail"
    (task_home / "result.txt").write_text("new result")
    assert task_service.evaluate(task_id, actor="owner")["state"] == "done"


@pytest.mark.parametrize("early_state", ["waiting", "ready", "assigned"])
def test_acceptance_before_reported_done_is_refused(task_home, early_state):
    task_id = task_in_state(task_home, early_state)
    before = task_service.get(task_id)
    with pytest.raises(ValueError, match="^task not open for acceptance$"):
        task_service.accept(task_id, actor="owner", channel="cli")
    assert task_service.get(task_id) == before


def test_acceptance_does_not_carry_to_the_next_assignment(task_home):
    """An acceptance belongs to the assignment whose report it accepted."""
    person = {"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"}
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check={"all": [person, CHECK]})
    task_service.assign(task_id, actor="owner", assignee="first")
    task_service.report_status(task_id, actor="first", worker_status="reported_done")
    task_service.accept(task_id, actor="owner", channel="cli")
    assert task_service.get(task_id)["state"] == "assigned"
    assert task_service.terminal_ended("first") == 1
    task_service.assign(task_id, actor="owner", assignee="second")
    (task_home / "result.txt").write_text("second worker result")

    reported = task_service.report_status(task_id, actor="second", worker_status="reported_done")

    assert reported["state"] == "assigned"
    assert reported["check_result"] == "fail"
    assert task_service.accept(task_id, actor="owner", channel="cli")["state"] == "done"


def _history(task_id, kind):
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        return [
            json.loads(row[0])
            for row in connection.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY rowid",
                (task_id, kind),
            )
        ]


def test_baseline_is_taken_once_at_first_assignment_and_shown_in_history(task_home):
    (task_home / "result.txt").write_text("old result")
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check=CHECK)
    task_service.assign(task_id, actor="owner", assignee="first")
    task_service.terminal_ended("first")
    (task_home / "result.txt").write_text("first worker result")
    task_service.assign(task_id, actor="owner", assignee="second")

    [baseline] = _history(task_id, "task.baseline_recorded")
    assigned = task_service.get(task_id)
    assert baseline["artifacts"] == [
        {
            "path": "result.txt",
            "exists": True,
            "sha256": hashlib.sha256(b"old result").hexdigest(),
        }
    ]
    assert baseline["check_hash"] == assigned["check_hash"]
    assert "old result" not in json.dumps(baseline)
    # The first worker's change counts: the baseline is the first assignment, not the latest.
    assert task_service.evaluate(task_id, actor="owner")["state"] == "done"


def test_baseline_ignores_dependency_output_written_while_waiting(task_home):
    parent = draft(task_home)
    task_service.approve(parent["id"], actor="owner", check=OTHER_CHECK)
    task_id = draft(task_home, [parent["id"]])["id"]
    task_service.approve(task_id, actor="owner", check=CHECK)
    task_service.assign(parent["id"], actor="owner", assignee="parent-worker")
    (task_home / "different.txt").write_text("parent output")
    (task_home / "result.txt").write_text("parent wrote this too")
    task_service.evaluate(parent["id"], actor="owner")
    assert task_service.get(task_id)["state"] == "ready"
    task_service.assign(task_id, actor="owner", assignee="worker")

    reported = task_service.report_status(task_id, actor="worker", worker_status="reported_done")

    assert reported["state"] == "assigned"
    assert reported["check_result"] == "fail"


def test_unhashable_baseline_is_unknown_never_pass(task_home):
    (task_home / "result.txt").mkdir()
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check=CHECK)
    task_service.assign(task_id, actor="owner", assignee="worker")
    (task_home / "result.txt").rmdir()
    (task_home / "result.txt").write_text("now a file")

    evaluated = task_service.evaluate(task_id, actor="owner")

    assert evaluated["state"] == "assigned"
    assert evaluated["check_result"] == "unknown"


def test_task_without_baseline_row_evaluates_as_before(task_home):
    (task_home / "result.txt").write_text("old result")
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check=CHECK)
    task_service.assign(task_id, actor="owner", assignee="worker")
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        connection.execute("DELETE FROM task_baselines WHERE task_id=?", (task_id,))

    assert task_service.evaluate(task_id, actor="owner")["state"] == "done"


def test_person_only_check_records_no_baseline(task_home):
    task_id = draft(task_home)["id"]
    task_service.approve(
        task_id,
        actor="owner",
        check={"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"},
    )
    task_service.assign(task_id, actor="owner", assignee="worker")
    assert _history(task_id, "task.baseline_recorded") == []


def test_acceptance_refused_after_worker_reports_again(task_home):
    task_id = draft(task_home)["id"]
    task_service.approve(
        task_id,
        actor="owner",
        check={"all": [{"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"}, CHECK]},
    )
    task_service.assign(task_id, actor="owner", assignee="worker")
    task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    task_service.report_status(task_id, actor="worker", worker_status="working")
    with pytest.raises(ValueError, match="^task not open for acceptance$"):
        task_service.accept(task_id, actor="owner", channel="cli")
    assert _history(task_id, "task.accepted") == []


def test_acceptance_history_names_its_assignment(task_home):
    task_id = draft(task_home)["id"]
    task_service.approve(
        task_id,
        actor="owner",
        check={"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"},
    )
    task_service.assign(task_id, actor="owner", assignee="worker")
    task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    acceptance = task_service.accept(task_id, actor="owner", channel="cli")
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        [assigned_id] = connection.execute(
            "SELECT id FROM task_events WHERE task_id=? AND kind='task.assigned'", (task_id,)
        ).fetchone()
    assert acceptance["assignment_id"] == assigned_id
    assert _history(task_id, "task.accepted")[0]["assignment_id"] == assigned_id
    evaluated = _history(task_id, "task.check_evaluated")[-1]
    assert evaluated["result"] == "pass"


PERSON = {"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"}


def test_new_reported_done_needs_a_new_acceptance(task_home):
    """An acceptance covers the report it answered; a later report needs its own."""
    (task_home / "result.txt").write_text("old result")
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check={"all": [PERSON, CHECK]})
    task_service.assign(task_id, actor="owner", assignee="worker")
    first = task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    assert first["check_result"] == "fail"
    accepted = task_service.accept(task_id, actor="owner", channel="cli")
    assert accepted["state"] == "assigned"
    (task_home / "result.txt").write_text("second version")

    second = task_service.report_status(task_id, actor="worker", worker_status="reported_done")

    assert second["state"] == "assigned"
    assert second["check_result"] == "fail"
    assert task_service.accept(task_id, actor="owner", channel="cli")["state"] == "done"


def test_unchanged_re_report_still_needs_a_new_acceptance(task_home):
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check={"all": [PERSON, CHECK]})
    task_service.assign(task_id, actor="owner", assignee="worker")
    task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    task_service.accept(task_id, actor="owner", channel="cli")
    task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    (task_home / "result.txt").write_text("result")

    evaluated = task_service.evaluate(task_id, actor="owner")

    assert evaluated["state"] == "assigned"
    assert evaluated["check_result"] == "fail"
    assert task_service.accept(task_id, actor="owner", channel="cli")["state"] == "done"


def test_acceptance_history_names_the_report_it_answers(task_home):
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check={"all": [PERSON, CHECK]})
    task_service.assign(task_id, actor="owner", assignee="worker")
    task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    first = task_service.accept(task_id, actor="owner", channel="cli")
    (task_home / "result.txt").write_text("result")
    task_service.report_status(task_id, actor="worker", worker_status="reported_done")
    second = task_service.accept(task_id, actor="owner", channel="cli")
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        reports = [
            row[0]
            for row in connection.execute(
                "SELECT id FROM task_events WHERE task_id=? AND kind='task.status_reported' "
                "ORDER BY rowid",
                (task_id,),
            )
        ]
        kept = connection.execute(
            "SELECT count(*) FROM task_assignment_acceptances WHERE task_id=?", (task_id,)
        ).fetchone()[0]

    assert [first["report_id"], second["report_id"]] == reports
    assert [event["report_id"] for event in _history(task_id, "task.accepted")] == reports
    assert kept == 2
    assert second["state"] == "done"


def test_acceptance_does_not_carry_to_the_next_assignment_before_it_reports(task_home):
    """Reassigned with no new report: the old report's acceptance belongs to the old assignment."""
    task_id = draft(task_home)["id"]
    task_service.approve(task_id, actor="owner", check={"all": [PERSON, CHECK]})
    task_service.assign(task_id, actor="owner", assignee="first")
    task_service.report_status(task_id, actor="first", worker_status="reported_done")
    task_service.accept(task_id, actor="owner", channel="cli")
    assert task_service.terminal_ended("first") == 1
    task_service.assign(task_id, actor="owner", assignee="second")
    (task_home / "result.txt").write_text("second worker result")

    evaluated = task_service.evaluate(task_id, actor="owner")

    assert evaluated["state"] == "assigned"
    assert evaluated["check_result"] == "fail"
