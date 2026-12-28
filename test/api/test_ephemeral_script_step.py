"""The request boundary and replay contract for declared ephemeral workflow steps."""

import copy
import hashlib
import itertools
import json
from test.api.test_run_step_replay_branch import (
    _env,
    _guarded_snapshot,
    _patch_terminal_layer,
    _register_run,
)
from test.decisions.test_provider_route_engine import route  # noqa: F401
from test.fixtures.app_state import app_state_items
from test.services.test_ephemeral_service import CALLER, create_store  # noqa: F401
from unittest.mock import AsyncMock, patch

import pytest

import cao_workflow
from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.api.main import app, run_agent_step
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.constants import TERMINALS_RUN_STEP_ROUTE
from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
from cli_agent_orchestrator.models.workflow_runtime import StepState
from cli_agent_orchestrator.services import (
    ephemeral_service,
    step_replay,
    workflow_journal,
    workflow_service,
)
from cli_agent_orchestrator.services.ephemeral_service import canonical_spec_bytes, validate_shape
from cli_agent_orchestrator.services.step_fingerprint import StepCallFields, compute
from cli_agent_orchestrator.services.workflow_service import StepRunState

SPEC = {"purpose": "log_triage", "brief": "Inspect the build log.", "tools": ["fs_read"]}
BODY = {"provider": "claude_code", "prompt": "Triage the failure", "agent_spec": SPEC}


@pytest.fixture
def live_step(tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db")
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    before = dict(workflow_service.run_registry)
    _register_run("ephemeral-run", spec_snapshot=_guarded_snapshot())
    # A deep copy, so a test that edits its body (agent_spec included) cannot
    # change the module-level SPEC that later tests read.
    yield {**copy.deepcopy(BODY), "env_vars": _env("ephemeral-run")}
    workflow_service.run_registry.clear()
    workflow_service.run_registry.update(before)


def _terminal_stubs():
    return _patch_terminal_layer(created_id="abcd" + "1234")


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({"agent": "developer"}, "agent"),
        ({"reuse_terminal_id": "abc" + "12345"}, "reuse_terminal_id"),
        ({"allowed_tools": ["fs_read"]}, "allowed_tools"),
        ({"claim_id": "0123456789abcdef0123456789abcdef"}, "claim_id"),
    ],
)
def test_agent_spec_exclusive_request_shape(client, extra, expected):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json={**BODY, **extra})
    assert response.status_code == 422, (expected, response.text)
    assert expected in " ".join(error["msg"] for error in response.json()["detail"])
    launch.assert_not_awaited()


def test_missing_both_agent_forms_is_422(client):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json={"provider": "claude_code", "prompt": "hi"}
        )
    assert response.status_code == 422, response.text
    launch.assert_not_awaited()


def test_declared_spec_requires_a_live_script_step(client):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=BODY)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["rule"] == "agent_spec_requires_script_step"
    launch.assert_not_awaited()


def test_declared_spec_rejects_per_call_model(client):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json={**BODY, "model": "some-model"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["rule"] == "model_override_not_allowed"
    launch.assert_not_awaited()


def test_policy_refusal_precedes_row_and_terminal(client, live_step, create_store):
    _, factory, home, _, _ = create_store
    body = {**live_step, "agent_spec": {**live_step["agent_spec"], "tools": ["execute_bash"]}}
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert response.status_code == 400, response.text
    assert set(response.json()["detail"]) == {"kind", "rule", "message"}
    assert response.json()["detail"]["kind"] == "ephemeral_policy"
    assert response.json()["detail"]["rule"] == "tool_exceeds_creator"
    launch.assert_not_awaited()
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0
    assert not (home / "ephemeral" / "live").exists()


@pytest.mark.parametrize("source", ["caller", "step_terminal", "run_owner"])
def test_route_refuses_ephemeral_ancestor(client, live_step, create_store, monkeypatch, source):
    _, factory, home, _, _ = create_store
    record = workflow_service.run_registry["ephemeral-run"]
    if source == "run_owner":
        record.caller_id = CALLER
    if source == "step_terminal":
        record.step_states["s1"] = StepRunState(
            step_id="s1", state=StepState.RUNNING, terminal_id=CALLER
        )
    monkeypatch.setattr(
        database, "is_ephemeral_terminal", lambda terminal_id: terminal_id == CALLER
    )
    body = {**live_step, **({"caller_id": CALLER} if source == "caller" else {})}
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["rule"] == "max_depth_exceeded"
    launch.assert_not_awaited()
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0
    assert not (home / "ephemeral" / "live").exists()


def test_sdk_spec_is_accepted_on_agent_spec_route(client, live_step, create_store):
    _, _, home, _, _ = create_store
    helper = getattr(cao_workflow, "ephemeral", None)
    assert callable(helper), "cao_workflow.ephemeral must be exported"
    body = {
        **live_step,
        "agent_spec": helper(
            "log_triage", brief="Inspect the build log.", tools=["fs_read"]
        ).as_spec(),
    }
    create, send, delete, out, exit_cli, wait, status_p, get_wd = _terminal_stubs()
    with create as terminal_create, send, delete, out, exit_cli, wait, status_p, get_wd:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert response.status_code == 200, response.text
    claim = database.get_ephemeral_agent(terminal_create.await_args.args[1])
    assert claim["owner_kind"] == "workflow_step"
    prompt = (home / "ephemeral" / "live" / (claim["name"] + ".md")).read_text()
    assert "created by workflow step ephemeral-run/s1" in prompt
    assert "Return the result as your final response." in prompt
    assert "Report results using send_message" not in prompt
    ephemeral_service.end_claim(claim["name"], claim["claim_id"])


def test_run_owner_ceiling_refuses_via_route_before_staging(client, live_step, create_store):
    _, factory, home, _, config = create_store
    workflow_service.run_registry["ephemeral-run"].caller_id = CALLER
    config["ephemeral"]["workflow_tool_ceiling"] = ["fs_read", "execute_bash"]
    with factory() as db:
        db.get(database.TerminalModel, CALLER).delegate_tools = json.dumps(["fs_read"])
        db.commit()
    body = {**live_step, "agent_spec": {**SPEC, "tools": ["execute_bash"]}}
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["kind"] == "ephemeral_policy"
    assert response.json()["detail"]["rule"] == "tool_exceeds_creator"
    launch.assert_not_awaited()
    with factory() as db:
        assert db.query(database.EphemeralAgentModel).count() == 0
    assert not (home / "ephemeral" / "live").exists()
    assert not (home / "ephemeral" / "audit").exists()


def test_live_step_body_is_not_shared_with_module_spec(live_step):
    """Regression for #1825: editing the fixture's spec must leave SPEC alone.

    ``test_change_in_brief_diverges_but_line_endings_replay`` sets the brief on
    ``live_step["agent_spec"]``. When that dict was SPEC itself, every later test
    saw the new brief, and the nightly shuffled run failed
    ``test_agent_key_is_canonical_over_newlines`` whenever it came second.
    """
    live_step["agent_spec"]["brief"] = "Inspect\nthe build log."
    live_step["agent_spec"]["tools"].append("execute_bash")
    assert SPEC == {
        "purpose": "log_triage",
        "brief": "Inspect the build log.",
        "tools": ["fs_read"],
    }
    assert BODY["agent_spec"] is SPEC


def test_agent_key_is_canonical_over_newlines():
    spec = validate_shape(SPEC)
    crlf_spec = validate_shape({**SPEC, "brief": "Inspect\r\nthe build log."})
    lf_spec = validate_shape({**SPEC, "brief": "Inspect\nthe build log."})
    key = "ephemeral:" + hashlib.sha256(canonical_spec_bytes(spec)).hexdigest()
    assert key.startswith("ephemeral:")
    assert canonical_spec_bytes(crlf_spec) == canonical_spec_bytes(lf_spec)
    assert canonical_spec_bytes(spec) != canonical_spec_bytes(lf_spec)


def test_execute_persists_the_gate_fingerprint_and_skips_delegation(
    client, live_step, create_store, monkeypatch
):
    create, send, delete, out, exit_cli, wait, status_p, get_wd = _terminal_stubs()
    with (
        create as m_create,
        send,
        delete,
        out,
        exit_cli,
        wait,
        status_p,
        get_wd,
        patch(
            "cli_agent_orchestrator.api.main._prepare_delegation", new_callable=AsyncMock
        ) as decide,
        patch("cli_agent_orchestrator.api.main.prepare_launch", new_callable=AsyncMock) as ask,
        patch("cli_agent_orchestrator.api.main.run_agent_step", wraps=run_agent_step) as launch,
    ):
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=live_step)
    assert response.status_code == 200, response.text
    decide.assert_not_awaited()
    ask.assert_not_awaited()
    m_create.assert_awaited_once()
    row = workflow_journal.get_step("ephemeral-run", "s1")
    assert row is not None
    expected_agent = (
        "ephemeral:"
        + hashlib.sha256(canonical_spec_bytes(validate_shape(live_step["agent_spec"]))).hexdigest()
    )
    assert launch.await_args.kwargs["fingerprint_agent"] == expected_agent
    expected = compute(
        StepCallFields(
            provider="claude_code",
            agent=expected_agent,
            prompt=live_step["prompt"],
            effective_working_directory=None,
        )
    )
    assert row.call_fingerprint == expected
    claim = database.get_ephemeral_agent(m_create.await_args.args[1])
    assert claim["owner_kind"] == "workflow_step"
    ephemeral_service.end_claim(claim["name"], claim["claim_id"])


def test_route_launch_failure_releases_claim_and_live_files(client, live_step, create_store):
    _, factory, home, _, _ = create_store
    with patch(
        "cli_agent_orchestrator.api.main.run_agent_step",
        new_callable=AsyncMock,
        side_effect=RuntimeError("launch refused"),
    ) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=live_step)
    assert response.status_code == 500
    launch.assert_awaited_once()
    with factory() as db:
        rows = db.query(database.EphemeralAgentModel).all()
        assert len(rows) == 1
        assert rows[0].state == "gc"
        assert not (home / "ephemeral" / "live" / (rows[0].name + ".md")).exists()
        assert not (home / "ephemeral" / "live" / (rows[0].name + ".spec.json")).exists()


def test_replay_skips_policy_and_files_after_policy_tightens(
    client, live_step, create_store, monkeypatch
):
    _, _, home, _, config = create_store
    create, send, delete, out, exit_cli, wait, status_p, get_wd = _terminal_stubs()
    with create as m_create, send, delete, out, exit_cli, wait, status_p, get_wd:
        first = client.post(TERMINALS_RUN_STEP_ROUTE, json=live_step)
    assert first.status_code == 200, first.text
    claim = database.get_ephemeral_agent(m_create.await_args.args[1])
    ephemeral_service.end_claim(claim["name"], claim["claim_id"])
    assert not (home / "ephemeral" / "live" / (claim["name"] + ".md")).exists()
    config["ephemeral"]["enabled"] = False
    with patch.object(
        ephemeral_service, "create_ephemeral_agent", wraps=ephemeral_service.create_ephemeral_agent
    ) as policy:
        replay = client.post(TERMINALS_RUN_STEP_ROUTE, json=live_step)
    assert replay.status_code == 200, replay.text
    assert replay.json()["replayed"] is True
    policy.assert_not_called()


def test_running_declared_step_reexecutes_without_treating_its_child_as_creator(
    client, live_step, create_store, monkeypatch
):
    serial = itertools.count(1)
    monkeypatch.setattr(
        ephemeral_service.secrets, "token_hex", lambda size: f"{next(serial):0{size * 2}x}"
    )
    body = {**live_step, "recovery": "idempotent"}
    create, send, delete, out, exit_cli, wait, status_p, get_wd = _terminal_stubs()
    with create as terminal_create, send, delete, out, exit_cli, wait, status_p, get_wd:
        first = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert first.status_code == 200, first.text
    terminal_id = first.json()["terminal_id"]
    first_claim = database.get_ephemeral_agent(terminal_create.await_args.args[1])
    assert first_claim["owner_kind"] == "workflow_step"
    assert first_claim["owner_id"] == "ephemeral-run/s1"
    _, factory, _, _, _ = create_store
    with factory() as db:
        db.query(database.EphemeralAgentModel).filter_by(name=first_claim["name"]).update(
            {"launched_terminal_id": terminal_id}
        )
        db.commit()
    assert database.is_ephemeral_terminal(terminal_id)
    record = workflow_service.run_registry["ephemeral-run"].step_states["s1"]
    assert record.terminal_id == terminal_id
    workflow_journal.begin_step(
        "ephemeral-run", "s1", "2026-08-17T00:00:00Z", record.call_fingerprint, terminal_id
    )
    assert workflow_journal.get_step("ephemeral-run", "s1").state == "running"

    with (
        patch.object(step_replay, "decide", wraps=step_replay.decide) as replay_gate,
        patch(
            "cli_agent_orchestrator.api.main.run_agent_step",
            new_callable=AsyncMock,
            return_value=AgentStepResult(
                terminal_id="deadbeef", last_message="retry done", status=TerminalStatus.COMPLETED
            ),
        ) as launch,
    ):
        second = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert replay_gate.call_count == 1
    assert replay_gate.call_args.args[:2] == ("ephemeral-run", "s1")
    assert second.status_code == 200, second.text
    launch.assert_awaited_once()
    with pytest.raises(ephemeral_service.EphemeralPolicyError) as refusal:
        ephemeral_service.create_ephemeral_agent(
            SPEC,
            terminal_id,
            workflow_step=("ephemeral-run", "s1"),
            workflow_provider="claude_code",
        )
    assert refusal.value.rule == "max_depth_exceeded"


def test_recorded_ephemeral_helper_from_another_owner_cannot_create_declared_step(
    client, live_step, create_store
):
    _, factory, _, _, _ = create_store
    helper = ephemeral_service.create_ephemeral_agent(SPEC, CALLER)
    with factory() as db:
        db.query(database.EphemeralAgentModel).filter_by(name=helper["name"]).update(
            {"launched_terminal_id": "decafbad"}
        )
        db.commit()
    workflow_service.run_registry["ephemeral-run"].step_states["s1"] = StepRunState(
        step_id="s1", state=StepState.RUNNING, terminal_id="decafbad"
    )
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=live_step)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["rule"] == "max_depth_exceeded"
    launch.assert_not_awaited()


def test_change_in_brief_diverges_but_line_endings_replay(client, live_step, create_store):
    create, send, delete, out, exit_cli, wait, status_p, get_wd = _terminal_stubs()
    live_step["agent_spec"]["brief"] = "Inspect\nthe build log."
    with create as m_create, send, delete, out, exit_cli, wait, status_p, get_wd:
        first = client.post(TERMINALS_RUN_STEP_ROUTE, json=live_step)
    assert first.status_code == 200, first.text
    claim = database.get_ephemeral_agent(m_create.await_args.args[1])
    ephemeral_service.end_claim(claim["name"], claim["claim_id"])
    crlf = client.post(
        TERMINALS_RUN_STEP_ROUTE,
        json={
            **live_step,
            "agent_spec": {**live_step["agent_spec"], "brief": "Inspect\r\nthe build log."},
        },
    )
    changed = client.post(
        TERMINALS_RUN_STEP_ROUTE,
        json={
            **live_step,
            "agent_spec": {**live_step["agent_spec"], "brief": "Inspect\nthe build log!"},
        },
    )
    assert crlf.status_code == 200 and crlf.json()["replayed"] is True
    assert changed.status_code == 409 and changed.json()["detail"]["kind"] == "diverged"


def test_installed_step_uses_delegation_site_so_spec_skip_is_not_vacuous(client, live_step):
    body = {**live_step, "agent": "developer"}
    body.pop("agent_spec")
    result = AgentStepResult(
        terminal_id="abcd" + "1234", last_message="done", status=TerminalStatus.COMPLETED
    )
    with (
        patch(
            "cli_agent_orchestrator.api.main._prepare_delegation",
            wraps=api_main._prepare_delegation,
        ) as decision,
        patch("cli_agent_orchestrator.api.main.prepare_launch", new_callable=AsyncMock) as ask,
        patch(
            "cli_agent_orchestrator.api.main.run_agent_step",
            new_callable=AsyncMock,
            return_value=result,
        ),
    ):
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert response.status_code == 200, response.text
    decision.assert_awaited_once()
    ask.assert_awaited_once()


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_auto_step_records_out_of_scope_and_never_asks_a_decider(
    client, live_step, create_store, route, monkeypatch, mode
):
    _, _, _, _, config = create_store
    config["ephemeral"].update(min_tier="small", default_tier="medium", max_tier="large")
    config["model_tiers"] = {
        "claude_code": {tier: f"claude-code-{tier}" for tier in ("small", "medium", "large")}
    }
    route.engine.settings_loader = lambda: route.settings(state=mode)
    monkeypatch.setitem(app_state_items(app), "decision_engine", route.engine)
    monkeypatch.setattr(
        "cli_agent_orchestrator.api.main.prepare_launch", route.engine.prepare_launch
    )
    body = {**live_step, "agent_spec": {**SPEC, "model_tier": "auto"}}
    create, send, delete, out, exit_cli, wait, status_p, get_wd = _terminal_stubs()
    with create as m_create, send, delete, out, exit_cli, wait, status_p, get_wd:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
    assert response.status_code == 200, response.text
    assert route.decider.requests == []
    records = route.store.list()
    assert [(row["point"], row["reason"]) for row in records] == [("model.route", "out_of_scope")]
    claim = database.get_ephemeral_agent(m_create.await_args.args[1])
    assert claim["model_tier"] == "medium"
    ephemeral_service.end_claim(claim["name"], claim["claim_id"])
