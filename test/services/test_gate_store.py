"""Tests for the workflow-gate record (issue #641, ``gate_store``)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from cli_agent_orchestrator.services import gate_store, workflow_journal


@pytest.fixture(autouse=True)
def _temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db")


def _run(run_id: str, state: str = "awaiting_approval") -> None:
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state=state,
        started_at="2026-12-30T00:00:00Z",
        tier="script",
    )


def test_an_approval_records_who_and_when_and_is_written_once(monkeypatch):
    monkeypatch.setattr(gate_store, "local_account", lambda: "alice")
    _run("run-1")
    gate_store.record_reached("run-1", "plan", "first look", ["a.md"])
    assert gate_store.approve("run-1", "plan") is True
    first = gate_store.get_gates("run-1")[0]
    assert first.approved_by == "alice" and first.approved_at >= first.reached_at

    # Neither a second approver nor a second stop at the gate changes it.
    monkeypatch.setattr(gate_store, "local_account", lambda: "mallory")
    assert gate_store.approve("run-1", "plan") is True
    gate_store.record_reached("run-1", "plan", "second look", ["b.md"])

    again = gate_store.get_gates("run-1")[0]
    assert (again.summary, again.artifacts) == ("second look", ["b.md"])
    assert (again.approved_at, again.approved_by) == (first.approved_at, "alice")


def test_deleting_a_run_deletes_only_its_gates():
    for run_id in ("run-1", "run-2"):
        _run(run_id)
        gate_store.record_reached(run_id, "plan", None, [])

    workflow_journal.delete_run("run-1")

    assert gate_store.get_gates("run-1") == []
    assert len(gate_store.get_gates("run-2")) == 1


@given(
    ops=st.lists(
        st.tuples(
            st.sampled_from(["reach", "approve", "awaiting_approval", "running", "cancelled"]),
            st.sampled_from(["a", "b"]),
        ),
        max_size=12,
    )
)
# A gate that an earlier attempt stopped at, and the run waits at another one now.
@example(ops=[("reach", "a"), ("reach", "b"), ("approve", "a"), ("approve", "b")])
@example(ops=[("reach", "a"), ("reach", "b"), ("reach", "a"), ("approve", "a")])
@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_only_the_gate_a_run_waits_at_can_be_approved(ops) -> None:
    """Invariant: a gate becomes approved only by an approval given while the run waits and
    this is the gate it stopped at last, whatever stops, resumes and cancels come around it.
    It then stays approved, and no other run gets the approval."""
    run_id, other = str(uuid4()), str(uuid4())
    _run(run_id)
    _run(other)
    for gate in ("a", "b"):
        gate_store.record_reached(other, gate, None, [])
    state, stopped_at, approved = "awaiting_approval", None, set()
    for op, gate in ops:
        if op == "reach":
            gate_store.record_reached(run_id, gate, None, [])
            stopped_at = gate
        elif op == "approve":
            if gate == stopped_at and state == "awaiting_approval":
                approved.add(gate)
            assert gate_store.approve(run_id, gate) is (gate in approved)
        else:
            state = op
            workflow_journal.update_run_state(run_id, state, None)
        assert set(gate_store.approved_gates(run_id)) == approved
    assert gate_store.approved_gates(other) == []
