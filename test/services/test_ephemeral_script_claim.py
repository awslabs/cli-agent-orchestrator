"""Script-owned claims are bounded and cannot bind without a live step."""

import inspect
import json
from pathlib import Path
from test.services.test_ephemeral_service import CALLER, SPEC, create_store  # noqa: F401
from test.services.test_ephemeral_workflow_boundary import record_step
from unittest.mock import Mock

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import script_runner, workflow_service

STEP = ("run-one", "step-one")


def _create(service, spec=SPEC, caller_id=None):
    assert "workflow_step" in inspect.signature(service.create_ephemeral_agent).parameters
    return service.create_ephemeral_agent(
        spec, caller_id, workflow_step=STEP, workflow_provider="claude_code"
    )


def test_script_create_claim_and_failed_launch_cleanup(create_store, monkeypatch):
    service, _, home, _, _ = create_store
    record_step(monkeypatch)
    created = _create(service)
    row = database.get_ephemeral_agent(created["name"])
    assert row["state"] == "claimed"
    assert row["owner_kind"] == "workflow_step"
    assert row["owner_id"] == "run-one/step-one"
    assert row["effective_tools"] == ["fs_read"]
    assert Path(home / "ephemeral" / "live" / (created["name"] + ".md")).exists()
    service.end_claim(created["name"], created["claim_id"])
    assert database.get_ephemeral_agent(created["name"])["state"] == "gc"
    assert not Path(home / "ephemeral" / "live" / (created["name"] + ".md")).exists()


def test_script_create_claim_bind_and_release(create_store, monkeypatch):
    service, _, home, _, _ = create_store
    record_step(monkeypatch)
    created = _create(service)
    child = "dead" + "beef"
    database.create_terminal(child, "cao-session", "child", "claude_code")
    service.bind_ephemeral_agent(
        created["name"],
        child,
        None,
        "claude_code",
        created["claim_id"],
        None,
        workflow_step=STEP,
    )
    assert database.get_ephemeral_agent(created["name"])["state"] == "launched"
    service.release(child, "completed")
    assert database.get_ephemeral_agent(created["name"])["state"] == "gc"
    assert not (home / "ephemeral" / "live" / (created["name"] + ".md")).exists()


def test_script_ceiling_rejects_unrequested_capability_before_row(create_store, monkeypatch):
    service, factory, home, _, _ = create_store
    record_step(monkeypatch)
    with pytest.raises(service.EphemeralPolicyError, match="tool_exceeds_creator"):
        _create(service, {**SPEC, "tools": ["execute_bash"]})
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0
    assert not (home / "ephemeral" / "live").exists()


def test_script_ceiling_intersects_recorded_caller_allowlist(create_store, monkeypatch):
    service, factory, _, _, _ = create_store
    record_step(monkeypatch)
    with factory() as db:
        db.get(database.TerminalModel, CALLER).allowed_tools = json.dumps(["fs_list"])
        db.commit()
    with pytest.raises(service.EphemeralPolicyError, match="tool_exceeds_creator"):
        _create(service, caller_id=CALLER)
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0
    created = _create(service, {**SPEC, "tools": ["fs_list"]}, caller_id=CALLER)
    assert database.get_ephemeral_agent(created["name"])["effective_tools"] == ["fs_list"]
    service.end_claim(created["name"], created["claim_id"])


def test_script_create_requires_live_run_before_row(create_store):
    service, factory, home, _, _ = create_store
    with pytest.raises(service.EphemeralPolicyError) as error:
        _create(service)
    assert error.value.rule == "agent_spec_requires_script_step"
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0
    assert not (home / "ephemeral" / "live").exists()


def test_script_claim_bind_requires_live_run_even_with_valid_token(create_store, monkeypatch):
    service, _, _, _, _ = create_store
    record_step(monkeypatch)
    created = _create(service)
    monkeypatch.setattr(workflow_service, "run_registry", {})
    monkeypatch.setattr(script_runner, "run_registry", workflow_service.run_registry)
    with pytest.raises(service.EphemeralPolicyError) as error:
        service.bind_ephemeral_agent(
            created["name"],
            "dead" + "beef",
            None,
            "claude_code",
            created["claim_id"],
            None,
            workflow_step=STEP,
        )
    assert error.value.rule == "agent_spec_requires_script_step"
    assert database.get_ephemeral_agent(created["name"])["state"] == "claimed"


def test_script_pending_row_is_not_collected_as_owner_gone(create_store, monkeypatch):
    service, _, _, _, _ = create_store
    record_step(monkeypatch)
    created = _create(service)
    with database.SessionLocal() as db:
        row = db.get(database.EphemeralAgentModel, created["name"])
        row.state = "pending"
        row.claim_id = None
        row.claim_expires_at = None
        db.commit()
    service.sweep(startup=True)
    assert database.get_ephemeral_agent(created["name"])["state"] == "pending"


def test_script_claimed_row_survives_owner_gone_until_lease(create_store, monkeypatch):
    service, _, _, _, _ = create_store
    record_step(monkeypatch)
    created = _create(service)
    service.sweep(startup=True)
    assert database.get_ephemeral_agent(created["name"])["state"] == "claimed"


@pytest.mark.asyncio
async def test_orphan_sweep_releases_script_owned_ephemeral(create_store, monkeypatch):
    service, _, home, _, _ = create_store
    record = record_step(monkeypatch)
    created = _create(service)
    child = "dead" + "beef"
    database.create_terminal(child, "cao-session", "child", "claude_code")
    service.bind_ephemeral_agent(
        created["name"],
        child,
        None,
        "claude_code",
        created["claim_id"],
        None,
        workflow_step=STEP,
    )
    record.step_states["step-one"].terminal_id = child
    delete = Mock(
        side_effect=lambda terminal_id, end_reason: service.release(terminal_id, end_reason)
    )
    monkeypatch.setattr(script_runner.terminal_service, "delete_terminal", delete)
    await script_runner._reconcile_orphans("run-one")
    delete.assert_called_once_with(child, end_reason="stale_cleanup")
    assert database.get_ephemeral_agent(created["name"])["state"] == "gc"
    assert not (home / "ephemeral" / "live" / (created["name"] + ".md")).exists()
