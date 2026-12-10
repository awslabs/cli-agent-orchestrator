"""A recorded workflow step cannot create an unapproved ephemeral child."""

import json
from pathlib import Path
from test.services.test_ephemeral_service import CALLER, SPEC, create_store  # noqa: F401
from unittest.mock import AsyncMock, Mock

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.workflow_runtime import RunState, StepState
from cli_agent_orchestrator.services import script_runner, workflow_service
from cli_agent_orchestrator.services.workflow_service import RunRecord, StepRunState


def record_step(monkeypatch, state=StepState.RUNNING, tier="script", terminal_id=CALLER):
    step = StepRunState(step_id="step-one", state=state, terminal_id=terminal_id)
    if tier == "script":
        record = script_runner.ScriptRunRecord(
            run_id="run-one",
            workflow_name="example",
            state=RunState.RUNNING,
            cancelled=False,
            current_step_id="step-one",
            step_states={"step-one": step},
            process=None,
            generation="generation",
            started_at="",
            finished_at=None,
        )
    else:
        record = RunRecord(
            run_id="run-one",
            workflow_name="example",
            spec=Mock(),
            inputs={},
            step_states={"step-one": step},
        )
    monkeypatch.setattr(workflow_service, "run_registry", {"run-one": record})
    monkeypatch.setattr(script_runner, "run_registry", workflow_service.run_registry)
    return record


@pytest.mark.parametrize("tier", ["script", "yaml"])
def test_running_step_refused_before_store(create_store, monkeypatch, tier):
    service, factory, home, _, _ = create_store
    record_step(monkeypatch, tier=tier)
    lock = Mock(side_effect=AssertionError("must not lock"))
    monkeypatch.setattr(service, "_store_lock", lock)
    with pytest.raises(service.EphemeralPolicyError) as err:
        service.create_ephemeral_agent(SPEC, CALLER)
    assert err.value.rule == "runtime_ephemeral_disabled_in_workflows"
    assert err.value.status_code == 400
    lock.assert_not_called()
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0
    assert not (home / "ephemeral").exists()


def test_script_recorder_seeds_runtime_refusal(create_store, monkeypatch):
    service = create_store[0]
    record = record_step(monkeypatch, terminal_id=None)
    record.step_states.clear()
    monkeypatch.setattr(script_runner.workflow_journal, "begin_step", Mock())
    recorder = script_runner.make_step_terminal_recorder(
        {"CAO_WORKFLOW_RUN_ID": "run-one", "CAO_WORKFLOW_STEP_ID": "step-one"}
    )
    assert recorder is not None
    recorder(CALLER, "v2:" + "0" * 64)
    with pytest.raises(service.EphemeralPolicyError) as err:
        service.create_ephemeral_agent(SPEC, CALLER)
    assert err.value.rule == "runtime_ephemeral_disabled_in_workflows"


@pytest.mark.asyncio
async def test_yaml_recorder_seeds_runtime_refusal(create_store, monkeypatch):
    service = create_store[0]
    record = record_step(monkeypatch, tier="yaml", terminal_id=None)
    monkeypatch.setattr(workflow_service, "_record_step_terminal", AsyncMock())
    recorder = workflow_service._TerminalRecorder(record, Mock(id="step-one"), 1, emit_event=False)
    recorder(CALLER, "v2:" + "0" * 64)
    with pytest.raises(service.EphemeralPolicyError) as err:
        service.create_ephemeral_agent(SPEC, CALLER)
    assert err.value.rule == "runtime_ephemeral_disabled_in_workflows"
    await recorder.settle(CALLER)


@pytest.mark.parametrize("tier", ["script", "yaml"])
def test_explicit_opt_in_marks_archive(create_store, monkeypatch, tier):
    service, _, _, _, config = create_store
    record_step(monkeypatch, tier=tier)
    config["ephemeral"]["allow_runtime_in_workflows"] = True
    result = service.create_ephemeral_agent(SPEC, CALLER)
    archive = json.loads(
        Path(database.get_ephemeral_agent(result["name"])["audit_path"]).read_text()
    )
    assert archive["runtime_unapproved"] is True
    assert archive["workflow_run_id"] == "run-one"
    assert archive["workflow_step_id"] == "step-one"


def test_opt_in_does_not_mark_ordinary_create(create_store, monkeypatch):
    service, _, _, _, config = create_store
    record_step(monkeypatch, terminal_id="".join(("1234", "abcd")))
    config["ephemeral"]["allow_runtime_in_workflows"] = True
    result = service.create_ephemeral_agent(SPEC, CALLER)
    archive = json.loads(
        Path(database.get_ephemeral_agent(result["name"])["audit_path"]).read_text()
    )
    assert archive["runtime_unapproved"] is False
    assert "workflow_run_id" not in archive
    assert "workflow_step_id" not in archive


def test_delegated_child_env_is_not_evidence(create_store, monkeypatch):
    service, _, _, _, _ = create_store
    record_step(monkeypatch)
    child = "".join(("1234", "abcd"))
    database.create_terminal(
        child,
        "cao-session",
        "child",
        "claude_code",
        agent_profile="reviewer",
        allowed_tools=["@cao-mcp-server", "fs_read"],
        caller_id=CALLER,
    )
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "run-one")
    monkeypatch.setenv("CAO_WORKFLOW_STEP_ID", "step-one")
    result = service.create_ephemeral_agent(SPEC, child)
    archive = json.loads(
        Path(database.get_ephemeral_agent(result["name"])["audit_path"]).read_text()
    )
    assert archive["runtime_unapproved"] is False


@pytest.mark.parametrize(
    "state",
    [StepState.COMPLETED, StepState.FAILED, StepState.SKIPPED, StepState.COMPLETED_UNVALIDATED],
)
def test_settled_step_not_matched(create_store, monkeypatch, state):
    service = create_store[0]
    record_step(monkeypatch, state=state)
    assert service.create_ephemeral_agent(SPEC, CALLER)["name"]


@pytest.mark.parametrize("state", [RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED])
def test_settled_run_with_stale_running_step_not_matched(create_store, monkeypatch, state):
    service = create_store[0]
    record_step(monkeypatch).state = state
    assert script_runner.workflow_step_of_terminal(CALLER) is None
    assert service.create_ephemeral_agent(SPEC, CALLER)["name"]


def test_ephemeral_creator_depth_precedes_workflow_refusal(create_store, monkeypatch):
    service = create_store[0]
    record_step(monkeypatch)
    monkeypatch.setattr(database, "is_ephemeral_terminal", lambda _: True)
    with pytest.raises(service.EphemeralPolicyError) as err:
        service.create_ephemeral_agent(SPEC, CALLER)
    assert err.value.rule == "max_depth_exceeded"


def test_runtime_refusal_precedes_brief_scan(create_store, monkeypatch):
    service, _, _, _, config = create_store
    record_step(monkeypatch)
    config["ephemeral"]["max_brief_bytes"] = 1
    with pytest.raises(service.EphemeralPolicyError) as err:
        service.create_ephemeral_agent(SPEC, CALLER)
    assert err.value.rule == "runtime_ephemeral_disabled_in_workflows"


def test_missing_run_and_unrelated_terminal_not_matched(create_store, monkeypatch):
    service = create_store[0]
    record_step(monkeypatch, terminal_id="".join(("1234", "abcd")))
    assert script_runner.workflow_step_of_terminal(CALLER) is None
    workflow_service.run_registry.clear()
    assert service.create_ephemeral_agent(SPEC, CALLER)["name"]


def test_disabled_precedes_runtime_refusal(create_store, monkeypatch):
    service, _, _, _, config = create_store
    record_step(monkeypatch)
    config["ephemeral"]["enabled"] = False
    with pytest.raises(service.EphemeralPolicyError) as err:
        service.create_ephemeral_agent(SPEC, CALLER)
    assert err.value.rule == "ephemeral_disabled"


@pytest.mark.parametrize("value", [None, 1, "true", [], {}])
def test_invalid_runtime_flag_refuses_all_creates(create_store, value):
    service, _, _, _, config = create_store
    config["ephemeral"]["allow_runtime_in_workflows"] = value
    with pytest.raises(service.EphemeralPolicyError) as err:
        service.create_ephemeral_agent(SPEC, CALLER)
    assert err.value.rule == "policy_config_error:allow_runtime_in_workflows"
