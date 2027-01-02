"""Unit tests for cao_workflow.gate (issue #641): stop for a person, or pass once approved."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

import cao_workflow
from cli_agent_orchestrator.constants import WORKFLOW_SCRIPT_LOG_CAP
from cli_agent_orchestrator.services import script_runner


@pytest.fixture(autouse=True)
def _fresh_process(monkeypatch):
    monkeypatch.delenv("CAO_WORKFLOW_APPROVED_GATES", raising=False)
    monkeypatch.setattr(cao_workflow, "_passed_gates", set())


def test_an_unapproved_gate_prints_its_line_and_exits(monkeypatch, capsys):
    monkeypatch.setenv("CAO_WORKFLOW_APPROVED_GATES", '["another-gate"]')
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "run-1")
    monkeypatch.setenv("CAO_WORKFLOW_GENERATION", "2")
    print("no newline yet", end="")
    with pytest.raises(SystemExit) as stop:
        cao_workflow.gate("plan-approved", summary="3 files change", artifacts=["plan.md"])

    assert stop.value.code == script_runner._GATE_EXIT_CODE
    line = capsys.readouterr().out.splitlines()[-1]
    assert line.startswith("CAO_WORKFLOW_GATE:run-1:2:")
    assert json.loads(line[len("CAO_WORKFLOW_GATE:run-1:2:") :]) == {
        "gate": "plan-approved",
        "summary": "3 files change",
        "artifacts": ["plan.md"],
    }


def test_an_approved_gate_returns_once(monkeypatch, capsys):
    """An approval is for the name, so a loop that reuses it must not pass on one approval."""
    monkeypatch.setenv("CAO_WORKFLOW_APPROVED_GATES", '["plan-approved"]')

    cao_workflow.gate("plan-approved")
    with pytest.raises(RuntimeError, match="already passed"):
        cao_workflow.gate("plan-approved")
    assert capsys.readouterr().out == ""


def test_an_oversized_gate_raises_and_prints_nothing(capsys):
    assert cao_workflow._GATE_LINE_MAX < WORKFLOW_SCRIPT_LOG_CAP
    with pytest.raises(RuntimeError, match="too large"):
        cao_workflow.gate("g", summary="x" * (64 * 1024))
    assert capsys.readouterr().out == ""


def test_a_fan_out_unit_that_survives_failed_steps_cannot_skip_a_gate(capsys):
    """In a worker thread SystemExit would end only the thread. The error must also get past the
    ``except ShimError`` that the guide recommends for each unit."""

    def _unit():
        try:
            cao_workflow.gate("g")
        except cao_workflow.ShimError:
            return None

    with ThreadPoolExecutor() as pool:
        with pytest.raises(RuntimeError, match="main thread"):
            pool.submit(_unit).result()
    assert capsys.readouterr().out == ""
