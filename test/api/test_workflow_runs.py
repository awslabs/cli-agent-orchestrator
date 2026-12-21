"""Tests for the Bolt-3 run-engine endpoints (issue #312, N5).

Covers the three run endpoints (POST /workflows/runs, GET .../{run_id}, POST
.../{run_id}/cancel) and their error mapping (C5 / B3-BR-14): 200 happy run, 404
unknown run/spec, 400 invalid inputs, 409 cancel-of-finished, 501 reserved mode,
500 on WorkflowEngineError. The engine service is mocked — no real terminals.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from types import SimpleNamespace

import pytest

from cli_agent_orchestrator.models.workflow import (
    NotBuiltYetError,
    RunState,
    StepState,
    WorkflowSpec,
    WorkflowStep,
)
from cli_agent_orchestrator.models.workflow_runtime import (
    RunStatus,
    StepResult,
    StepStatus,
    WorkflowRunResult,
)
from cli_agent_orchestrator.services import workflow_service
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

_SPEC = WorkflowSpec(
    version=2,
    name="wf",
    steps=[WorkflowStep(id="s1", provider="claude_code", agent="dev", prompt="go", next=None)],
)


def _result(state=RunState.COMPLETED) -> WorkflowRunResult:
    return WorkflowRunResult(
        run_id="run1",
        workflow_name="wf",
        state=state,
        steps=[StepResult(id="s1", state=StepState.COMPLETED, attempts=1, output={"a": 1})],
        started_at="2026-01-01T00:00:00Z",
        finished_at="2026-01-01T00:00:01Z",
    )


@pytest.fixture
def patch_engine(monkeypatch):
    """Patch the spec resolver + engine so the endpoint runs without terminals."""
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: _SPEC,
    )
    return monkeypatch


def test_run_happy_200(client, patch_engine):
    async def _fake_start(spec, inputs, run_id):
        return _result()

    patch_engine.setattr(workflow_service, "start_run", _fake_start)
    resp = client.post("/workflows/runs", json={"name_or_path": "wf", "inputs": {}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "completed"
    assert body["steps"][0]["id"] == "s1"


def test_run_unknown_spec_404(client, monkeypatch):
    def _raise(name_or_path, scan_dir=None):
        raise KeyError("nope")

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow", _raise
    )
    resp = client.post("/workflows/runs", json={"name_or_path": "ghost", "inputs": {}})
    assert resp.status_code == 404


def test_run_invalid_inputs_400(client, patch_engine):
    async def _fake_start(spec, inputs, run_id):
        raise ValueError("missing required input 'topic'")

    patch_engine.setattr(workflow_service, "start_run", _fake_start)
    resp = client.post("/workflows/runs", json={"name_or_path": "wf", "inputs": {}})
    assert resp.status_code == 400
    assert "topic" in resp.json()["detail"]


def test_run_reserved_mode_501(client, patch_engine):
    async def _fake_start(spec, inputs, run_id):
        raise NotBuiltYetError("workflow mode 'parallel' is reserved (not built yet)")

    patch_engine.setattr(workflow_service, "start_run", _fake_start)
    resp = client.post("/workflows/runs", json={"name_or_path": "wf", "inputs": {}})
    assert resp.status_code == 501
    assert "reserved" in resp.json()["detail"]


def test_run_duplicate_run_id_409(client, patch_engine):
    async def _fake_start(spec, inputs, run_id):
        raise KeyError("run_id 'dup' already exists")

    patch_engine.setattr(workflow_service, "start_run", _fake_start)
    resp = client.post(
        "/workflows/runs", json={"name_or_path": "wf", "inputs": {}, "run_id": "dup"}
    )
    assert resp.status_code == 409


def test_run_engine_error_500(client, patch_engine):
    async def _fake_start(spec, inputs, run_id):
        raise workflow_service.WorkflowEngineError("unsupported template reference")

    patch_engine.setattr(workflow_service, "start_run", _fake_start)
    resp = client.post("/workflows/runs", json={"name_or_path": "wf", "inputs": {}})
    assert resp.status_code == 500


def test_get_run_status_200(client, monkeypatch):
    snapshot = RunStatus(
        run_id="run1",
        state=RunState.RUNNING,
        current_step_id="s1",
        steps=[StepStatus(id="s1", state=StepState.RUNNING, attempts=1)],
    )
    monkeypatch.setattr(workflow_service, "get_run_status", lambda rid: snapshot)
    resp = client.get("/workflows/runs/run1")
    assert resp.status_code == 200
    assert resp.json()["state"] == "running"
    assert resp.json()["current_step_id"] == "s1"


def test_get_run_status_unknown_404(client, monkeypatch):
    def _raise(rid):
        raise KeyError(rid)

    monkeypatch.setattr(workflow_service, "get_run_status", _raise)
    resp = client.get("/workflows/runs/ghost")
    assert resp.status_code == 404


def _seed_yaml_record(monkeypatch, run_id="run1"):
    """Seed a live YAML-tier record so U5's cancel dispatch (BR-15, registry-first)
    routes into the (mocked) base ``cancel_run`` — the same call the pre-U5 route
    made unconditionally. Without a live record, U5 dispatches through the
    journal-fallback arm (BR-16) instead of the live-registry arm."""
    import types

    monkeypatch.setattr(
        workflow_service, "run_registry", {run_id: types.SimpleNamespace(tier="yaml")}
    )


def test_cancel_run_200(client, monkeypatch):
    _seed_yaml_record(monkeypatch, "run1")
    monkeypatch.setattr(workflow_service, "cancel_run", lambda rid: None)
    resp = client.post("/workflows/runs/run1/cancel")
    assert resp.status_code == 200
    assert resp.json()["success"] is True


def test_cancel_run_unknown_404(client, monkeypatch):
    def _raise(rid):
        raise KeyError(rid)

    # "ghost" has no live record AND no journal row -> the journal-fallback
    # arm (BR-16) raises 404 before ever calling cancel_run.
    monkeypatch.setattr(workflow_service, "cancel_run", _raise)
    resp = client.post("/workflows/runs/ghost/cancel")
    assert resp.status_code == 404


def test_cancel_finished_run_409(client, monkeypatch):
    _seed_yaml_record(monkeypatch, "run1")

    def _raise(rid):
        raise ValueError("run 'run1' is already completed; cannot cancel")

    monkeypatch.setattr(workflow_service, "cancel_run", _raise)
    resp = client.post("/workflows/runs/run1/cancel")
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Unit A — script-run input validation + cap, BEFORE any journal row (BR-A3)
# ---------------------------------------------------------------------------
@pytest.fixture
def script_run_env(client, monkeypatch, tmp_path):
    """A ScriptSpec-returning resolver + a fresh journal DB.

    ``run_script_workflow`` is patched to a spy that would ONLY be reached if
    validation/cap passed — the tests assert it is NOT called on rejection AND
    that no ``workflow_run`` row was written (the run route validates + caps the
    inputs BEFORE any journal write or registry entry, BR-A3 / ADR-6)."""
    from cli_agent_orchestrator.clients.database import _migrate_workflow_run
    from cli_agent_orchestrator.models.workflow import InputDecl, ScriptSpec
    from cli_agent_orchestrator.services import script_runner, workflow_journal

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()

    spec = ScriptSpec(
        name="scr",
        path="/tmp/scr.py",
        source="print('x')\n",
        content_hash="deadbeef",
        inputs={
            "topic": InputDecl(type="string", required=True),
            "note": InputDecl(type="string", required=False),
        },
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )

    spy = {"called": False, "inputs": None, "working_directory": None}

    async def _fake_run(spec_arg, inputs, run_id, *, working_directory=None):
        spy["called"] = True
        spy["inputs"] = inputs
        spy["working_directory"] = working_directory
        return _result(state=RunState.COMPLETED)

    monkeypatch.setattr(script_runner, "run_script_workflow", _fake_run)
    return {"spy": spy, "journal": workflow_journal}


def test_script_run_undeclared_input_400_no_journal_row(client, script_run_env):
    resp = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {"topic": "t", "bogus": 1}, "run_id": "runA"},
    )
    assert resp.status_code == 400
    assert "bogus" in resp.json()["detail"]
    assert script_run_env["spy"]["called"] is False
    assert script_run_env["journal"].get_run("runA") is None  # BR-A3: no orphan row


def test_script_run_missing_required_400_no_journal_row(client, script_run_env):
    resp = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {}, "run_id": "runB"},
    )
    assert resp.status_code == 400
    assert "topic" in resp.json()["detail"]
    assert script_run_env["spy"]["called"] is False
    assert script_run_env["journal"].get_run("runB") is None


def test_script_run_wrong_type_400_no_journal_row(client, script_run_env):
    resp = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {"topic": 123}, "run_id": "runC"},
    )
    assert resp.status_code == 400
    assert script_run_env["spy"]["called"] is False
    assert script_run_env["journal"].get_run("runC") is None


def test_script_run_oversized_inputs_400_pre_journal(client, script_run_env):
    # A value pushing the compact-JSON payload past 32768 bytes is rejected at
    # the route BEFORE any journal write (ADR-5 cap, pre-journal).
    big = "x" * 40000
    resp = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {"topic": "t", "note": big}, "run_id": "runD"},
    )
    assert resp.status_code == 400
    assert "exceed" in resp.json()["detail"]
    assert script_run_env["spy"]["called"] is False
    assert script_run_env["journal"].get_run("runD") is None


def test_script_run_resolved_inputs_passed_to_runner(client, script_run_env, tmp_path):
    # A valid run reaches the runner with the RESOLVED map (defaults filled),
    # not the raw request body.
    resp = client.post(
        "/workflows/runs",
        json={
            "name_or_path": "scr",
            "inputs": {"topic": "birds"},
            "run_id": "runE",
            "working_directory": str(tmp_path),
        },
    )
    assert resp.status_code == 200
    assert script_run_env["spy"]["called"] is True
    # ``note`` is optional with no default -> omitted; ``topic`` kept.
    assert script_run_env["spy"]["inputs"] == {"topic": "birds"}
    assert script_run_env["spy"]["working_directory"] == str(tmp_path.resolve())


@pytest.mark.parametrize("working_directory", ("", "\x00bad", "relative/path", "~/project"))
def test_workflow_run_request_rejects_invalid_supplied_root(working_directory):
    from pydantic import ValidationError

    from cli_agent_orchestrator.api.main import WorkflowRunRequest

    with pytest.raises(ValidationError):
        WorkflowRunRequest(name_or_path="scr", working_directory=working_directory)


@pytest.mark.parametrize("kind", ("file", "missing"))
def test_script_request_rejects_non_directory_root(client, script_run_env, tmp_path, kind):
    root = tmp_path / kind
    if kind == "file":
        root.write_text("not a directory")

    response = client.post(
        "/workflows/runs",
        json={
            "name_or_path": "scr",
            "inputs": {"topic": "birds"},
            "working_directory": str(root),
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "working_directory must name an existing directory"
    assert str(root) not in response.text


@pytest.mark.parametrize("root", ("/", "/etc"))
def test_script_request_refuses_blocked_root_before_runner(client, script_run_env, root):
    response = client.post(
        "/workflows/runs",
        json={
            "name_or_path": "scr",
            "inputs": {"topic": "birds"},
            "working_directory": root,
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "working_directory must not be a blocked system directory"
    assert script_run_env["spy"]["called"] is False


def test_script_request_accepts_normal_temp_subdirectory(client, script_run_env, tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    response = client.post(
        "/workflows/runs",
        json={
            "name_or_path": "scr",
            "inputs": {"topic": "birds"},
            "working_directory": str(root),
        },
    )

    assert response.status_code == 200
    assert script_run_env["spy"]["called"] is True
    assert script_run_env["spy"]["working_directory"] == os.path.realpath(root)


def test_script_request_canonicalizes_root_before_runner(client, script_run_env, tmp_path):
    real_root = tmp_path / "real"
    real_root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real_root, target_is_directory=True)

    response = client.post(
        "/workflows/runs",
        json={
            "name_or_path": "scr",
            "inputs": {"topic": "birds"},
            "working_directory": str(alias),
        },
    )

    assert response.status_code == 200
    assert script_run_env["spy"]["working_directory"] == os.path.realpath(alias)


def test_omitted_script_root_uses_server_working_directory(
    client, script_run_env, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)

    response = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {"topic": "birds"}},
    )

    assert response.status_code == 200
    assert script_run_env["spy"]["working_directory"] == os.path.realpath(tmp_path)


def test_blocking_script_start_returns_approval_refusal(client, monkeypatch):
    """A script approval refusal is actionable rather than an internal error."""
    from cli_agent_orchestrator.models.workflow import ScriptSpec
    from cli_agent_orchestrator.services import approval_gate, script_runner

    spec = ScriptSpec(
        name="scr",
        path="/tmp/scr.py",
        source="def main():\n    pass\n",
        content_hash="deadbeef",
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )

    async def _refuse(spec_arg, inputs, run_id, *, working_directory=None):
        raise approval_gate.PlanApprovalRequiredError(
            "Plan 'plan-v1:blocked' has not been approved.",
            plan_id="plan-v1:blocked",
        )

    monkeypatch.setattr(script_runner, "run_script_workflow", _refuse)

    response = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {}, "run_id": "approval-refusal"},
    )

    assert response.status_code == 403
    detail = response.json()["detail"]

    # REWRITTEN at issue #583 Bolt 3 (``authoring-sequence``). This asserted
    # ``"plan-v1:blocked" in response.json()["detail"]``, which read the identifier out of a PROSE
    # sentence. FR-10's sequence needs it as a FIELD: a refused start writes no run row, so
    # ``workflow_plan_approval(run_id)`` -- the only structured carrier -- has nothing to read on the
    # first run of a new plan, which by design is every newly authored workflow.
    assert detail["kind"] == "approval_required"
    # BYTE-IDENTICAL round trip, not a substring match. The caller's next act is to pass this to
    # ``cao workflow approve``, and that command records why a normalisation is dangerous: "a
    # normalisation is how two distinct plans could share one approval."
    assert detail["plan_id"] == "plan-v1:blocked"
    assert "plan-v1:blocked" in detail["message"], "the prose is kept verbatim alongside the field"
    # An EXACT set (not a subset check): extend it when a field is added deliberately, because an
    # exact set is what makes an UNINTENTIONAL field -- the manifest, the inputs, the spec path --
    # show up as a failure. Relaxing this is the tempting move precisely because it never fails again.
    assert set(detail) == {"kind", "plan_id", "message"}


def test_script_start_returns_503_when_the_plan_identity_is_unavailable(client, monkeypatch):
    """Issue #583 Bolt 3: a failed freeze is a CAO fault, not a permission problem.

    The status is the deliverable. Enforcement now defaults on, so this path is reachable in a default
    installation, and an operator or agent that reads 403 here will go looking for an approval to
    grant when the identifier they would approve was never readable.
    """
    from cli_agent_orchestrator.models.workflow import ScriptSpec
    from cli_agent_orchestrator.services import approval_gate, script_runner

    spec = ScriptSpec(
        name="scr",
        path="/tmp/scr.py",
        source="def main():\n    pass\n",
        content_hash="deadbeef",
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )

    async def _refuse(spec_arg, inputs, run_id, *, working_directory=None):
        raise approval_gate.PlanIdentityUnavailableError(
            "This script-tier run has no readable plan identifier in its frozen execution manifest."
        )

    monkeypatch.setattr(script_runner, "run_script_workflow", _refuse)

    response = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {}, "run_id": "identity-unavailable"},
    )

    assert response.status_code == 503, (
        f"expected 503, got {response.status_code}: 403 would assert the caller lacked permission "
        "for a freeze that CAO itself failed to complete"
    )
    # REWRITTEN at issue #583 Bolt 3 (``authoring-sequence``), and the history matters because the
    # original was deliberate. It asserted ``isinstance(response.json()["detail"], str)`` with the
    # reason: "this unit deliberately does not change the response shape, so the CLI's
    # _extract_detail and any external client keep working unmodified."
    #
    # That PURPOSE is honoured and is what the replacement pins; only the WORDING changed. Both
    # ``detail`` readers were updated in the same change (``_extract_detail`` and
    # ``_extract_error_detail``), so neither degrades -- the CLI still prints one clean sentence and
    # the MCP surface still returns a real message rather than "status 503". An external client that
    # reads ``detail`` as a string on these three routes DOES break; that is a documented,
    # human-approved break, and it is not novel -- this same route already returns
    # ``detail={"findings": [...]}`` on a 422 lint failure.
    #
    # A shape check would have been the weak replacement: ``isinstance(detail, dict)`` passes for
    # ``{}``. This asserts CONTENT.
    detail = response.json()["detail"]
    assert detail["kind"] == "plan_identity_unavailable", (
        "the freeze failed, so the caller did nothing wrong -- an agent branching on this field must "
        "retry rather than hunt for an approval to grant"
    )
    assert (
        "plan_id" in detail
    ), "present-and-null, never absent, so one reader handles both statuses"
    assert detail["plan_id"] is None, "there is no identifier to approve; that IS the condition"
    assert detail["message"], "the prose survives verbatim as the human-readable half"


@pytest.mark.asyncio
async def test_blocking_script_manifest_freeze_is_offloaded_from_event_loop(monkeypatch):
    """The blocking script start leaves the event loop schedulable while freezing."""
    from cli_agent_orchestrator.models.workflow import ScriptSpec
    from cli_agent_orchestrator.services import manifest_freeze, script_runner

    probe_started = threading.Event()
    same_loop_sentinel = threading.Event()
    release_probe = threading.Event()
    observed = {}
    event_loop_thread_id = threading.get_ident()

    def blocking_manifest(*, source_hash, inputs, cwd=None):
        observed["manifest_thread_id"] = threading.get_ident()
        probe_started.set()
        observed["sentinel_ran_while_blocked"] = same_loop_sentinel.wait(timeout=1)
        assert release_probe.wait(timeout=1)
        return '{"plan_id":"plan-v1:offloaded"}'

    async def advance_same_loop() -> None:
        while not probe_started.is_set():
            await asyncio.sleep(0)
        same_loop_sentinel.set()

    async def _drive(record, path, env, *, working_directory=None):
        return _result()

    spec = ScriptSpec(
        name="scr",
        path="/tmp/scr.py",
        source="def main():\n    pass\n",
        content_hash="deadbeef",
    )
    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: manifest_freeze.FrozenManifest((blocking_manifest)(**kwargs)),
    )
    monkeypatch.setattr(
        script_runner, "lint_script", lambda source, path: SimpleNamespace(status="pass")
    )
    monkeypatch.setattr(script_runner.approval_gate, "ensure_plan_approved", lambda **kwargs: None)
    monkeypatch.setattr(script_runner.workflow_journal, "insert_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(script_runner, "_drive_process", _drive)

    run_task = asyncio.create_task(script_runner.run_script_workflow(spec, {}, "manifest-blocking"))
    sentinel_task = asyncio.create_task(advance_same_loop())
    while not probe_started.is_set():
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    release_probe.set()

    await run_task
    await sentinel_task

    assert observed["manifest_thread_id"] != event_loop_thread_id
    assert observed["sentinel_ran_while_blocked"] is True


# ---------------------------------------------------------------------------
# U2 (issue #505) — the async submission spine: POST /workflows/runs:submit
# ---------------------------------------------------------------------------
import sqlite3  # noqa: E402

from cli_agent_orchestrator.services import workflow_journal  # noqa: E402


@pytest.fixture
def async_yaml_env(client, monkeypatch, tmp_path):
    """A YAML-spec resolver + a real temp journal DB + a mocked prepared drive.

    The background drive is mocked at ``start_run_prepared`` so no real terminals
    spawn; it settles the journal to COMPLETED so the poll-to-terminal test can
    observe convergence. The durable insert (``insert_run_with_steps``) is REAL, so
    the durable-before-ack invariant is exercised against a real DB.
    """
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()

    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: _SPEC,
    )

    drove = {"run_id": None}

    async def _fake_prepared(record):
        drove["run_id"] = record.run_id
        record.state = RunState.COMPLETED
        record.finished_at = workflow_service._now()
        workflow_journal.update_run_state(
            record.run_id, RunState.COMPLETED.value, record.finished_at
        )
        return _result(state=RunState.COMPLETED)

    monkeypatch.setattr(workflow_service, "start_run_prepared", _fake_prepared)
    yield {"drove": drove, "journal": workflow_journal, "db": db_path}
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()


def test_submit_202_shape_and_unconditional_links(client, async_yaml_env):
    """RR-1 + RR-2: a successful submit returns 202 with ``{run_id, state, links}``,
    state == "running", and the four ALWAYS-PRESENT relative-URL link roles.

    ``events`` is deliberately EXCLUDED from this set: it is conditional on the
    build actually serving the route (CD-1) and is covered by the two tests below.
    Previously it was advertised unconditionally, so every accepted-run response
    carried a link that 404s on this branch (the route ships with issue #504).
    """
    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "wf", "inputs": {}, "run_id": "async-1"}
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["run_id"] == "async-1"
    assert body["state"] == "running"
    links = body["links"]
    assert {"self", "status", "result", "cancel"} <= set(links)
    for role, url in links.items():
        assert url.startswith("/workflows/runs/"), f"{role} must be a relative path"
    assert links["cancel"] == "/workflows/runs/async-1/cancel"
    assert links["result"] == "/workflows/runs/async-1/result"
    assert links["self"] == "/workflows/runs/async-1"
    assert links["status"] == "/workflows/runs/async-1"


def test_submit_omits_events_link_when_route_absent(client, async_yaml_env, monkeypatch):
    """CD-1: when the events route is NOT served, the 202 body carries NO ``events``
    role — a ``links`` map is a capability advertisement, and an advertised role that
    404s is worse than an absent one.

    POST-#504-MERGE: this branch now DOES serve ``/workflows/runs/{run_id}/events``,
    so the absent-route direction can no longer be observed by asserting on the real
    route table (its precondition ``not _events_route_registered()`` was true only
    pre-merge). The absent direction still has to be covered — it is the behaviour
    that fires on any build where the route is missing — so the predicate is forced
    False here.

    This is the ONE place stubbing the predicate is correct: the paired test below
    proves ``_EVENTS_ROUTE_PATH`` really matches a route #504 declares, which is the
    thing a stub would otherwise hide. Here we exercise ``_run_links``' branch, not
    the predicate.

    MUTATION PROOF: make ``_run_links`` add ``events`` unconditionally and this goes
    RED.
    """
    from cli_agent_orchestrator.api import main as api_main

    monkeypatch.setattr(api_main, "_events_route_registered", lambda: False)
    assert not api_main._events_route_registered()

    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "wf", "inputs": {}, "run_id": "async-noev"}
    )
    assert resp.status_code == 202
    assert "events" not in resp.json()["links"]


def test_submit_includes_events_link_when_route_registered(client, async_yaml_env):
    """CD-1, the other direction: now that the route IS served (post-#504-merge), the
    link reappears with NO code change — the check reads the live route table.

    That is what made the conditional self-healing rather than a hard-coded omission
    needing a follow-up edit at the rebase, and this run is the proof: the ``events``
    role below is produced by the SHIPPED predicate seeing #504's REAL route.

    Pre-merge this test had to register a stand-in route, because the real one did not
    exist yet; the stand-in was declared with a hard-coded literal path (never via
    ``_EVENTS_ROUTE_PATH``) so that corrupting the constant could not leave it GREEN.
    The stand-in is now DELETED rather than kept: asserting against the genuine route
    is strictly stronger, and re-registering a duplicate path would shadow #504's real
    handler for anything reached through the shared app. The constant-correctness check
    survives below as the explicit route-table assertion — corrupting
    ``_EVENTS_ROUTE_PATH`` to an unmatchable string still turns this RED.
    """
    from cli_agent_orchestrator.api import main as api_main

    # #504's real route must be present in the live table at exactly the path the
    # constant names. This is the assertion the stand-in used to stand in for.
    assert api_main._EVENTS_ROUTE_PATH == "/workflows/runs/{run_id}/events"
    assert any(
        getattr(r, "path", None) == "/workflows/runs/{run_id}/events" for r in api_main.app.routes
    ), "#504's events route is missing from the live route table"
    assert api_main._events_route_registered(), (
        "the shipped predicate must SEE a route registered at _EVENTS_ROUTE_PATH "
        "— if this fails, the path constant does not match a real route shape"
    )

    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "wf", "inputs": {}, "run_id": "async-ev"},
    )
    assert resp.status_code == 202
    assert resp.json()["links"]["events"] == "/workflows/runs/async-ev/events"


def test_submit_run_id_allocated_before_ack(client, async_yaml_env):
    """INV-1/RR-1: the instant the 202 returns, the run is durably readable —
    the awaited insert (step 5) is complete before the ack (step 8)."""
    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "wf", "inputs": {}, "run_id": "async-dur"}
    )
    assert resp.status_code == 202
    # Durable the instant the ack returned (not after the background drive).
    row = async_yaml_env["journal"].get_run("async-dur")
    assert row is not None
    assert row.tier == "yaml"
    # The seeded step row is durable too (atomic with the run row).
    steps = async_yaml_env["journal"].get_steps("async-dur")
    assert {s.step_id for s in steps} == {"s1"}


def test_submit_insert_failure_returns_5xx_and_no_row(client, async_yaml_env, monkeypatch):
    """INV-1/T3: when the atomic insert raises ``sqlite3.Error``, the submit returns
    5xx, emits NO 202, and NO row exists (the insert is a hard precondition)."""

    def _boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(workflow_journal, "insert_run_with_steps", _boom)
    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "wf", "inputs": {}, "run_id": "async-fail"}
    )
    assert resp.status_code == 500
    assert resp.status_code != 202
    assert async_yaml_env["journal"].get_run("async-fail") is None
    # No orphan record was registered either.
    assert "async-fail" not in workflow_service.run_registry


def test_submit_integrity_error_is_409_not_500(client, async_yaml_env, monkeypatch):
    """TOCTOU (PR #525 review): the loser of a same-run-id submit race gets 409, not 500.

    Step 0's uniqueness check and step 5's insert are not one atomic operation, so two
    concurrent submits carrying the SAME caller-supplied run_id can both pass step 0.
    The loser's PRIMARY KEY violation is the same collision step 0 reports as 409 when
    it sees it serially, so the status must agree — a 500 tells the caller the server
    broke when in fact their run id was simply taken, which sends them to the logs
    instead of to a new id.

    MUTATION PROOF: delete the ``except sqlite3.IntegrityError`` arm (or move it BELOW
    the generic ``sqlite3.Error`` arm, which shadows it since IntegrityError is a
    subclass) and this fails with 500.
    """

    def _collide(*a, **k):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: workflow_run.run_id")

    monkeypatch.setattr(workflow_journal, "insert_run_with_steps", _collide)
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "wf", "inputs": {}, "run_id": "async-race"},
    )
    assert resp.status_code == 409, resp.text
    assert async_yaml_env["journal"].get_run("async-race") is None


def test_submit_script_tier_integrity_error_is_409_not_500(client, async_script_env, monkeypatch):
    """The same TOCTOU -> 409 mapping on the SCRIPT arm (it has its own insert call,
    so a fix applied to only one arm would leave the other returning 500)."""

    def _collide(*a, **k):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: workflow_run.run_id")

    monkeypatch.setattr(workflow_journal, "insert_run", _collide)
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "script-wf", "inputs": {}, "run_id": "async-race-script"},
    )
    assert resp.status_code == 409, resp.text


def test_submit_reaches_terminal_in_journal(client, async_yaml_env):
    """CR-2/BR-3: a submitted run's background drive settles the journal to a
    terminal state without the client waiting for it at ack time."""
    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "wf", "inputs": {}, "run_id": "async-term"}
    )
    assert resp.status_code == 202
    # Poll get_run to terminal; GET pumps the TestClient event loop so the
    # background task advances between polls.
    final = None
    for _ in range(100):
        client.get("/workflows/runs/async-term")
        row = async_yaml_env["journal"].get_run("async-term")
        if row is not None and row.state in ("completed", "failed", "cancelled"):
            final = row.state
            break
    assert final == "completed"
    assert async_yaml_env["drove"]["run_id"] == "async-term"


def test_submit_double_admission_own_id_does_not_409(client, async_yaml_env):
    """DR-1: an async-submitted run does NOT 409 on its OWN id — the background
    task drives via the prepared entry (which skips ``_check_run_id_available``),
    not the blocking path that would re-admit the just-registered id."""
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "wf", "inputs": {}, "run_id": "async-once"},
    )
    assert resp.status_code == 202
    # Drive to terminal — a double-admission would surface as the run being marked
    # FAILED by the background backstop instead of COMPLETED.
    final = None
    for _ in range(100):
        client.get("/workflows/runs/async-once")
        row = async_yaml_env["journal"].get_run("async-once")
        if row is not None and row.state in ("completed", "failed", "cancelled"):
            final = row.state
            break
    assert final == "completed"


def test_submit_colliding_caller_id_with_missing_spec_is_409_not_404(client, monkeypatch):
    """OR-4 (the pinning test): a caller-supplied run_id that collides AND a
    name_or_path naming a NONEXISTENT spec returns 409, not 404 — the duplicate-id
    admission gate runs BEFORE spec resolve, so a collision is never masked."""
    # The id is already claimed (live registry entry).
    import types

    monkeypatch.setattr(
        workflow_service, "run_registry", {"dup-id": types.SimpleNamespace(tier="yaml")}
    )

    def _missing(name_or_path, scan_dir=None):
        raise KeyError("nope")

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow", _missing
    )
    resp = client.post("/workflows/runs:submit", json={"name_or_path": "ghost", "run_id": "dup-id"})
    assert resp.status_code == 409


@pytest.mark.parametrize(
    "bad_run_id",
    [
        "../escape",
        "..",
        ".",
        "has space",
        "has/slash",
        "semi;colon",
        "a" * 65,
    ],
)
def test_submit_malformed_run_id_400_matches_blocking_twin(client, async_yaml_env, bad_run_id):
    """TWIN PARITY (issue #505 review, must-fix): a malformed ``run_id`` is rejected
    400 by ``POST /workflows/runs:submit`` — the SAME status its blocking twin
    returns — and leaves NO durable row and NO registry entry.

    The bug: step 0 ran only the UNIQUENESS gate (``_check_run_id_available``) and
    never the FORMAT gate (``_validate_key_part``, ``^[A-Za-z0-9_-]{1,64}$``). The
    async path's engine entry ``start_run_prepared`` is the drive-only tail of
    ``start_run`` and deliberately re-runs NO admission, so the format check was
    reached NOWHERE on this route. Identical input therefore returned 400 on
    ``POST /workflows/runs`` and 202 here, and a durable journal row committed for a
    run that could never execute while the caller got a run_id plus a ``links`` block
    that would never resolve.

    MUTATION PROOF: delete the ``_validate_key_part`` call at step 0 of
    ``submit_workflow_run_endpoint`` and this test goes RED (202, plus a durable row).
    """
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "wf", "inputs": {}, "run_id": bad_run_id},
    )
    assert (
        resp.status_code == 400
    ), f"expected 400 for run_id {bad_run_id!r}, got {resp.status_code}"
    # No durable row and no registry entry for a rejected id (no orphan RUNNING).
    assert async_yaml_env["journal"].get_run(bad_run_id) is None
    assert bad_run_id not in workflow_service.run_registry


def test_submit_and_blocking_agree_on_malformed_run_id(client, async_yaml_env):
    """The split-contract test proper: both entrypoints return the SAME status for the
    SAME malformed id. Asserts AGREEMENT rather than a hard-coded pair, so the twins
    cannot drift apart in either direction.

    Note ``start_run`` is deliberately NOT mocked here: it is the real
    ``_validate_key_part`` inside it that produces the blocking route's 400, so
    stubbing the engine would remove the very behavior under comparison.
    """
    body = {"name_or_path": "wf", "inputs": {}, "run_id": "bad id/../x"}
    blocking = client.post("/workflows/runs", json=body)
    submit = client.post("/workflows/runs:submit", json=body)
    assert blocking.status_code == submit.status_code == 400
    assert async_yaml_env["journal"].get_run("bad id/../x") is None


def test_submit_empty_run_id_mints_one_like_the_blocking_twin(client, async_yaml_env):
    """Boundary: ``run_id: ""`` is FALSY, so both routes treat it as absent and MINT an
    id rather than rejecting it — the twins agree, which is the property under test.
    Pinned explicitly so the new format gate is never "fixed" into rejecting it (that
    would itself re-split the contract, in the other direction).
    """
    body = {"name_or_path": "wf", "inputs": {}, "run_id": ""}
    submit = client.post("/workflows/runs:submit", json=body)
    assert submit.status_code == 202
    assert submit.json()["run_id"].startswith("run-")


def test_submit_format_gate_precedes_uniqueness_gate(client, async_yaml_env, monkeypatch):
    """Ordering: FORMAT (400) is checked BEFORE UNIQUENESS (409), matching the order
    the blocking twin runs them in ``start_run`` (``_validate_key_part`` then
    ``_check_run_id_available``). An id that is both malformed and already claimed
    must report the malformation — the permanent, caller-fixable fault — not the
    collision.
    """
    import types

    monkeypatch.setattr(
        workflow_service, "run_registry", {"bad id": types.SimpleNamespace(tier="yaml")}
    )
    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "wf", "inputs": {}, "run_id": "bad id"}
    )
    assert resp.status_code == 400


def test_submit_wellformed_run_id_still_accepted(client, async_yaml_env):
    """The new format gate must not over-reject: the full legal alphabet
    (``^[A-Za-z0-9_-]{1,64}$``) still submits 202. Guards against a regex that
    accidentally excludes ``-``/``_`` or a boundary length.
    """
    ok_id = "Run_id-With.MIXED".replace(".", "-") + "-" + "9" * 8
    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "wf", "inputs": {}, "run_id": ok_id}
    )
    assert resp.status_code == 202, resp.text
    assert resp.json()["run_id"] == ok_id


def test_submit_invalid_inputs_400_no_orphan_row(client, async_yaml_env):
    """OR-1: bad inputs -> 400 and NO run row (no orphan RUNNING) and NO record."""
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "wf", "inputs": {"bogus": 1}, "run_id": "async-bad"},
    )
    assert resp.status_code == 400
    assert async_yaml_env["journal"].get_run("async-bad") is None
    assert "async-bad" not in workflow_service.run_registry


def test_submit_oversized_inputs_400_pre_journal(client, monkeypatch, tmp_path):
    """OR-1/NFR-4: inputs over the 32KiB cap -> 400 before any journal write."""
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.models.workflow import InputDecl, WorkflowSpec, WorkflowStep

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()

    spec = WorkflowSpec(
        version=2,
        name="wf",
        inputs={"note": InputDecl(type="string", required=False)},
        steps=[WorkflowStep(id="s1", provider="claude_code", agent="dev", prompt="go", next=None)],
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )
    big = "x" * 40000
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "wf", "inputs": {"note": big}, "run_id": "async-big"},
    )
    assert resp.status_code == 400
    assert "exceed" in resp.json()["detail"]
    assert workflow_journal.get_run("async-big") is None


@pytest.fixture
def async_script_env(client, monkeypatch, tmp_path):
    """A ScriptSpec resolver + real journal DB + mocked script prepared drive."""
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.models.workflow import ScriptSpec
    from cli_agent_orchestrator.services import script_runner

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()

    # issue #583 Bolt 3 (``approval-enforcement-default``): approval enforcement now defaults ON, so
    # a script-tier submit is refused with 403 unless the plan is approved. Every test on this fixture
    # exercises SUBMIT MECHANICS -- 202-and-drives, a 409 integrity error, manifest freezing, a 422
    # lint failure -- and none of them is about approval. Turned off through the REAL setting rather
    # than by patching ``ensure_plan_approved`` out, so the gate's disabled path is still genuinely
    # exercised here and a regression in it would surface rather than be hidden.
    from cli_agent_orchestrator.services import settings_service

    gate_off = tmp_path / "settings.json"
    gate_off.write_text(json.dumps({"workflow": {"require_approval": False}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", gate_off)
    monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)

    spec = ScriptSpec(
        name="scr",
        path="/tmp/scr.py",
        source="def main():\n    pass\n",
        content_hash="deadbeef",
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )

    prepared = {"called": False}

    async def _fake_prepared(record, *, source, env, working_directory=None):
        prepared["called"] = True
        prepared["working_directory"] = working_directory
        workflow_journal.update_run_state(
            record.run_id, RunState.COMPLETED.value, workflow_service._now()
        )
        return _result(state=RunState.COMPLETED)

    monkeypatch.setattr(script_runner, "run_script_workflow_prepared", _fake_prepared)
    yield {
        "prepared": prepared,
        "spec": spec,
        "script_runner": script_runner,
        "root": str(tmp_path),
    }
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()


def test_submit_manifest_freeze_failure_runs_when_approval_is_disabled(
    client, async_script_env, monkeypatch
):
    """The explicit approval opt-out preserves manifest freeze's best-effort contract."""
    from cli_agent_orchestrator.services import manifest_freeze

    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: manifest_freeze.FrozenManifest((lambda **kwargs: None)(**kwargs)),
    )

    response = client.post(
        "/workflows/runs:submit",
        json={
            "name_or_path": "scr",
            "inputs": {},
            "run_id": "async-without-manifest",
            "working_directory": async_script_env["root"],
        },
    )

    assert response.status_code == 202
    row = workflow_journal.get_run("async-without-manifest")
    assert row is not None
    assert row.manifest_json is None


def test_submit_script_records_admission_digest_and_holds_block(
    client, async_script_env, monkeypatch
):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import frozen_run_memory

    content = "<cao-memory>admitted</cao-memory>"
    monkeypatch.setattr(frozen_run_memory, "resolve_at_admission", lambda root: content)
    monkeypatch.setattr(api_main, "_schedule_background_drive", lambda *args, **kwargs: None)

    response = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "scr", "inputs": {}, "run_id": "async-admission-digest"},
    )

    assert response.status_code == 202
    assert workflow_journal.get_run(
        "async-admission-digest"
    ).memory_digest == frozen_run_memory.digest(content)
    assert frozen_run_memory._admission_blocks["async-admission-digest"] == content
    frozen_run_memory.clear_admission("async-admission-digest")


def test_submit_manifest_freeze_failure_is_503_when_approval_is_required(
    client, async_script_env, monkeypatch, tmp_path
):
    """A missing identity remains fail-closed under the default approval posture."""
    from cli_agent_orchestrator.services import manifest_freeze, settings_service

    gate_on = tmp_path / "gate-on.json"
    gate_on.write_text(json.dumps({"workflow": {"require_approval": True}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", gate_on)
    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: manifest_freeze.FrozenManifest((lambda **kwargs: None)(**kwargs)),
    )

    response = client.post(
        "/workflows/runs:submit",
        json={
            "name_or_path": "scr",
            "inputs": {},
            "run_id": "async-missing-identity",
            "working_directory": async_script_env["root"],
        },
    )

    assert response.status_code == 503
    assert response.json()["detail"]["kind"] == "plan_identity_unavailable"
    assert workflow_journal.get_run("async-missing-identity") is None


def test_submit_script_tier_202_and_drives(client, async_script_env, monkeypatch):
    """CR-2: a script spec is submittable async, journals tier=script, and reaches
    its prepared entry."""
    from cli_agent_orchestrator.services import manifest_freeze

    manifest_cwds = []
    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: manifest_freeze.FrozenManifest(
            (lambda **kwargs: manifest_cwds.append(kwargs["cwd"]) or None)(**kwargs)
        ),
    )
    resp = client.post(
        "/workflows/runs:submit", json={"name_or_path": "scr", "inputs": {}, "run_id": "async-scr"}
    )
    assert resp.status_code == 202
    row = workflow_journal.get_run("async-scr")
    assert row is not None and row.tier == "script"
    snapshot = json.loads(row.spec_snapshot)
    expected_root = os.path.realpath(os.getcwd())
    assert manifest_cwds == [expected_root]
    assert snapshot["working_directory"] == expected_root
    assert workflow_service.run_registry["async-scr"].working_directory == expected_root
    assert async_script_env["prepared"]["working_directory"] == expected_root
    final = None
    for _ in range(100):
        client.get("/workflows/runs/async-scr")
        r = workflow_journal.get_run("async-scr")
        if r is not None and r.state in ("completed", "failed", "cancelled"):
            final = r.state
            break
    assert final == "completed"
    assert async_script_env["prepared"]["called"] is True


def test_submit_persists_launch_guard(client, async_script_env, monkeypatch):
    from cli_agent_orchestrator.services import approval_gate, launch_guard

    monkeypatch.setattr(approval_gate, "ensure_plan_approved", lambda **kwargs: None)
    monkeypatch.setattr(
        launch_guard.settings_service,
        "is_workflow_approval_required",
        lambda: True,
    )
    monkeypatch.setattr(
        launch_guard.agent_profiles,
        "list_agent_profiles",
        lambda: [{"name": "developer"}],
    )
    monkeypatch.setattr(
        launch_guard.agent_profiles,
        "_read_agent_profile_source",
        lambda name: "profile source",
    )
    monkeypatch.setattr(launch_guard.settings_service, "is_memory_enabled", lambda: False)

    response = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "scr", "inputs": {}, "run_id": "async-guard"},
    )

    assert response.status_code == 202
    snapshot = json.loads(workflow_journal.get_run("async-guard").spec_snapshot)
    assert snapshot["launch_guard"]["memory_enabled"] is False
    assert set(snapshot["launch_guard"]["profiles"]) == {"developer"}


def test_submit_script_manifest_freezes_resolved_inputs(client, async_script_env, monkeypatch):
    """The async script manifest, journal, and drive share resolved inputs."""
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.models.workflow import InputDecl
    from cli_agent_orchestrator.services import manifest_freeze, workflow_spec_service

    resolved_inputs = {"topic": "default topic"}
    spec = async_script_env["spec"].model_copy(
        update={"inputs": {"topic": InputDecl(type="string", default="default topic")}}
    )
    captured = {}

    monkeypatch.setattr(
        workflow_spec_service, "get_workflow", lambda name_or_path, scan_dir=None: spec
    )

    def _capture_manifest(*, source_hash, inputs, cwd=None):
        captured["manifest_inputs"] = inputs
        return '{"plan_id":"plan-v1:resolved-inputs"}'

    def _capture_schedule(record, spec_arg, run_id, tier, inputs, **kwargs):
        captured["scheduled_inputs"] = inputs

    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: manifest_freeze.FrozenManifest((_capture_manifest)(**kwargs)),
    )
    monkeypatch.setattr(api_main, "_schedule_background_drive", _capture_schedule)

    response = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "scr", "inputs": {}, "run_id": "async-resolved-inputs"},
    )

    assert response.status_code == 202
    assert captured["manifest_inputs"] == resolved_inputs
    assert (
        json.loads(workflow_journal.get_run("async-resolved-inputs").inputs_json) == resolved_inputs
    )
    assert captured["scheduled_inputs"] == resolved_inputs


@pytest.mark.asyncio
async def test_submit_script_manifest_freeze_is_offloaded_from_event_loop(monkeypatch):
    """The submit script start leaves the event loop schedulable while freezing."""
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.models.workflow import ScriptSpec
    from cli_agent_orchestrator.services import (
        manifest_freeze,
        script_runner,
        workflow_spec_service,
    )

    probe_started = threading.Event()
    same_loop_sentinel = threading.Event()
    release_probe = threading.Event()
    observed = {}
    event_loop_thread_id = threading.get_ident()

    def blocking_manifest(*, source_hash, inputs, cwd=None):
        observed["manifest_thread_id"] = threading.get_ident()
        probe_started.set()
        observed["sentinel_ran_while_blocked"] = same_loop_sentinel.wait(timeout=1)
        assert release_probe.wait(timeout=1)
        return '{"plan_id":"plan-v1:offloaded"}'

    async def advance_same_loop() -> None:
        while not probe_started.is_set():
            await asyncio.sleep(0)
        same_loop_sentinel.set()

    spec = ScriptSpec(
        name="scr",
        path="/tmp/scr.py",
        source="def main():\n    pass\n",
        content_hash="deadbeef",
    )
    monkeypatch.setattr(workflow_spec_service, "get_workflow", lambda name_or_path: spec)
    monkeypatch.setattr(workflow_service, "_validate_inputs", lambda spec, inputs: inputs)
    monkeypatch.setattr(workflow_service, "_now", lambda: "2026-01-01T00:00:00Z")
    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: manifest_freeze.FrozenManifest((blocking_manifest)(**kwargs)),
    )
    monkeypatch.setattr(
        script_runner, "lint_script", lambda source, path: SimpleNamespace(status="pass")
    )
    monkeypatch.setattr(api_main.approval_gate, "ensure_plan_approved", lambda **kwargs: None)
    monkeypatch.setattr(workflow_journal, "insert_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_main, "_schedule_background_drive", lambda *args, **kwargs: None)

    body = api_main.WorkflowRunRequest(name_or_path="scr", inputs={}, run_id="manifest-submit")
    submit_task = asyncio.create_task(api_main.submit_workflow_run_endpoint(body, []))
    sentinel_task = asyncio.create_task(advance_same_loop())
    while not probe_started.is_set():
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    release_probe.set()

    response = await submit_task
    await sentinel_task

    assert response["state"] == "running"
    assert observed["manifest_thread_id"] != event_loop_thread_id
    assert observed["sentinel_ran_while_blocked"] is True


def test_submit_script_lint_fail_422_no_row(client, async_script_env):
    """OR-2: a lint-failing script -> 422 with a findings body, NO row, NO 202."""
    bad = async_script_env["spec"].model_copy(update={"source": "def main(:\n"})
    # Re-point the resolver at the lint-failing spec.
    from cli_agent_orchestrator.services import workflow_spec_service

    workflow_spec_service.get_workflow = lambda name_or_path, scan_dir=None: bad  # type: ignore[assignment]
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "scr", "inputs": {}, "run_id": "async-lint"},
    )
    assert resp.status_code == 422
    assert "findings" in resp.json()["detail"]
    assert workflow_journal.get_run("async-lint") is None
    assert async_script_env["prepared"]["called"] is False


def test_submit_reserved_mode_501_no_row(client, monkeypatch, tmp_path):
    """OR-3: a reserved (non-sequential) YAML mode -> 501 pre-journal, NO row."""
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.models.workflow import WorkflowSpec, WorkflowStep

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()

    spec = WorkflowSpec(
        version=2,
        name="wf",
        mode="parallel",
        steps=[WorkflowStep(id="s1", provider="claude_code", agent="dev", prompt="go", next=None)],
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )
    resp = client.post(
        "/workflows/runs:submit",
        json={"name_or_path": "wf", "inputs": {}, "run_id": "async-parallel"},
    )
    assert resp.status_code == 501
    assert workflow_journal.get_run("async-parallel") is None


@pytest.mark.asyncio
async def test_run_in_background_never_reraises_and_marks_failed(monkeypatch, tmp_path):
    """BR-1/BR-2: if the prepared drive raises BEFORE settling the row,
    ``_run_in_background`` does NOT propagate (never re-raises into the loop) and
    best-effort marks the run FAILED so no run is left stuck RUNNING."""
    from cli_agent_orchestrator.api.main import _run_in_background
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    # Seed the run row as RUNNING (as the submit handler would have).
    workflow_journal.insert_run(
        run_id="bg-fail",
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state=RunState.RUNNING.value,
        started_at="2026-07-27T00:00:00Z",
    )

    async def _boom(record):
        raise RuntimeError("scheduling bug escaped before settle")

    monkeypatch.setattr(workflow_service, "start_run_prepared", _boom)

    record = workflow_service.RunRecord(
        run_id="bg-fail",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.RUNNING,
        step_states={},
        started_at="2026-07-27T00:00:00Z",
    )
    # Must NOT raise (BR-1).
    await _run_in_background(record, _SPEC, "bg-fail", "yaml", {})
    # BR-2: best-effort FAILED backstop settled the run.
    row = workflow_journal.get_run("bg-fail")
    assert row is not None and row.state == "failed"


@pytest.mark.asyncio
async def test_run_in_background_backstop_write_failure_swallowed(monkeypatch, tmp_path):
    """BR-2: even the FAILED backstop write is best-effort — a failure there is
    logged and swallowed, never re-raised.

    Patches ``settle_run_state_if_running`` — the function the backstop actually calls
    since the BR-2b state guard landed. It previously patched ``update_run_state``,
    which the backstop no longer reaches, so nothing raised and this test asserted
    "did not re-raise" about a path where no exception was ever thrown: green, and
    proving nothing. Patching the real callee restores the failure it is here to catch.
    """
    from cli_agent_orchestrator.api.main import _run_in_background

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)

    async def _boom(record):
        raise RuntimeError("drive failed")

    def _boom_update(*a, **k):
        raise sqlite3.OperationalError("journal down")

    monkeypatch.setattr(workflow_service, "start_run_prepared", _boom)
    monkeypatch.setattr(workflow_journal, "settle_run_state_if_running", _boom_update)

    record = workflow_service.RunRecord(
        run_id="bg-fail-2",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.RUNNING,
        step_states={},
        started_at="2026-07-27T00:00:00Z",
    )
    # Must NOT raise despite BOTH the drive and the backstop write failing.
    await _run_in_background(record, _SPEC, "bg-fail-2", "yaml", {})


# ---------------------------------------------------------------------------
# issue #505 review — background-drive lifecycle: strong task reference (BG-1),
# cancellation-aware FAILED backstop (BR-2a), admission bound (AB-1).
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_background_drive_task_is_strongly_referenced(monkeypatch, tmp_path):
    """BG-1: the scheduled drive Task is held in a module-level STRONG reference.

    ``asyncio`` keeps only a WEAK reference to a task, so a bare
    ``asyncio.create_task(...)`` whose Task is discarded can be garbage collected
    while suspended on a future it alone roots — the drive stops silently and the
    journal row stays RUNNING forever. Asserts the task is registered while running
    AND discarded by the done-callback afterwards (so the set cannot grow unbounded).

    MUTATION PROOF: replace ``_schedule_background_drive``'s body with a bare
    ``asyncio.create_task(...)`` (no set add) and this goes RED.
    """
    import asyncio as _asyncio

    from cli_agent_orchestrator.api import main as api_main

    started = _asyncio.Event()
    release = _asyncio.Event()

    async def _slow(record):
        started.set()
        await release.wait()
        return _result()

    monkeypatch.setattr(workflow_service, "start_run_prepared", _slow)

    record = workflow_service.RunRecord(
        run_id="bg-ref",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.RUNNING,
        step_states={},
        started_at="2026-07-27T00:00:00Z",
    )
    task = api_main._schedule_background_drive(record, _SPEC, "bg-ref", "yaml", {})
    await started.wait()
    # In flight: the registry holds a strong ref to this exact task.
    assert task in api_main._background_drives
    release.set()
    await task
    # Settled: the done-callback discarded it (no unbounded growth).
    assert task not in api_main._background_drives


@pytest.mark.asyncio
async def test_background_drive_cancellation_marks_failed_and_reraises(monkeypatch, tmp_path):
    """BR-2a: a CANCELLED drive still settles the durable row FAILED, then re-raises.

    ``CancelledError`` derives from ``BaseException``, not ``Exception``, so the
    original ``except Exception`` backstop never saw it: on shutdown the cancellation
    propagated straight out and left the journal row stuck in RUNNING forever —
    precisely the durable record this feature exists to provide. The re-raise is part
    of the contract (swallowing a cancellation breaks cooperative cancellation).

    MUTATION PROOF: delete the ``except asyncio.CancelledError`` arm and this goes RED
    (the row stays ``running``).
    """
    import asyncio as _asyncio

    from cli_agent_orchestrator.api.main import _run_in_background
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_journal.insert_run(
        run_id="bg-cancel",
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state=RunState.RUNNING.value,
        started_at="2026-07-27T00:00:00Z",
    )

    entered = _asyncio.Event()

    async def _hang(record):
        entered.set()
        await _asyncio.Event().wait()  # never completes; only cancellation ends this

    monkeypatch.setattr(workflow_service, "start_run_prepared", _hang)

    record = workflow_service.RunRecord(
        run_id="bg-cancel",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.RUNNING,
        step_states={},
        started_at="2026-07-27T00:00:00Z",
    )
    task = _asyncio.create_task(_run_in_background(record, _SPEC, "bg-cancel", "yaml", {}))
    await entered.wait()
    task.cancel()
    with pytest.raises(_asyncio.CancelledError):
        await task

    # The whole point: the durable row is NOT left in RUNNING.
    row = workflow_journal.get_run("bg-cancel")
    assert row is not None and row.state == "failed"


@pytest.mark.asyncio
async def test_backstop_does_not_overwrite_a_settled_completed_row(monkeypatch, tmp_path):
    """BR-2b (PR #525 review): a drive that raises AFTER the engine settled the row
    must NOT downgrade a true COMPLETED to a false FAILED.

    This is the complement of ``test_run_in_background_never_reraises_and_marks_failed``
    (which covers raise-BEFORE-settle). The failure it guards is the worse of the two:
    an orphaned RUNNING row is visibly stuck, whereas a wrong terminal state is
    indistinguishable from a real one, so the durable record silently lies about what
    the system did.

    MUTATION PROOF: point ``_failed_backstop`` back at the unconditional
    ``workflow_journal.update_run_state`` and this fails with ``state == 'failed'``.
    """
    from cli_agent_orchestrator.api.main import _run_in_background
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_journal.insert_run(
        run_id="bg-settled",
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state=RunState.RUNNING.value,
        started_at="2026-08-01T00:00:00Z",
    )

    async def _settle_then_raise(record):
        # Exactly what the prepared entries do: settle the terminal state through the
        # engine's write-through FIRST...
        workflow_journal.update_run_state(
            "bg-settled", RunState.COMPLETED.value, "2026-08-01T00:01:00Z"
        )
        # ...then fail during post-settlement bookkeeping (registry eviction, a
        # metrics emit, an event append — anything after the row is already true).
        raise RuntimeError("raised AFTER the row was settled")

    monkeypatch.setattr(workflow_service, "start_run_prepared", _settle_then_raise)

    record = workflow_service.RunRecord(
        run_id="bg-settled",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.RUNNING,
        step_states={},
        started_at="2026-08-01T00:00:00Z",
    )
    await _run_in_background(record, _SPEC, "bg-settled", "yaml", {})

    row = workflow_journal.get_run("bg-settled")
    assert row is not None
    assert row.state == "completed", "the FAILED backstop overwrote a settled terminal state"
    assert row.finished_at == "2026-08-01T00:01:00Z"


@pytest.mark.asyncio
async def test_backstop_does_not_overwrite_a_journalled_cancelled_row(monkeypatch, tmp_path):
    """BR-2a + BR-2b together: the CANCELLED-arm case.

    A cooperative cancel journals CANCELLED, and then interpreter shutdown cancels the
    drive task. The ``CancelledError`` arm fires its backstop — which must NOT turn the
    user's CANCELLED into FAILED — and must still RE-RAISE so cooperative-cancellation
    semantics are preserved for the caller (FR-1.5).
    """
    import asyncio as _asyncio

    from cli_agent_orchestrator.api.main import _run_in_background
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_journal.insert_run(
        run_id="bg-cancel-settled",
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state=RunState.RUNNING.value,
        started_at="2026-08-01T00:00:00Z",
    )

    entered = _asyncio.Event()

    async def _settle_cancelled_then_hang(record):
        workflow_journal.update_run_state(
            "bg-cancel-settled", RunState.CANCELLED.value, "2026-08-01T00:01:00Z"
        )
        entered.set()
        await _asyncio.sleep(3600)

    monkeypatch.setattr(workflow_service, "start_run_prepared", _settle_cancelled_then_hang)

    record = workflow_service.RunRecord(
        run_id="bg-cancel-settled",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.RUNNING,
        step_states={},
        started_at="2026-08-01T00:00:00Z",
    )
    task = _asyncio.create_task(_run_in_background(record, _SPEC, "bg-cancel-settled", "yaml", {}))
    await entered.wait()
    task.cancel()
    # FR-1.5: the cancellation still propagates — the guard must not swallow it.
    with pytest.raises(_asyncio.CancelledError):
        await task

    row = workflow_journal.get_run("bg-cancel-settled")
    assert row is not None
    assert row.state == "cancelled", "the cancel-arm backstop overwrote a journalled CANCELLED"


@pytest.mark.asyncio
async def test_background_drives_are_admission_bounded(monkeypatch, tmp_path):
    """AB-1: concurrent background drives are capped by a semaphore.

    The blocking route was self-throttling because the caller held the socket for the
    whole run — the property the async route deliberately removes. Without a bound, N
    submits mean N concurrent drives. Drives past the cap must QUEUE (not fail), and
    the bound is applied INSIDE the task so a queued run keeps its durable row and its
    already-returned 202.

    MUTATION PROOF: remove the ``async with _get_drive_semaphore()`` wrapper and
    ``peak`` reaches 5, failing the assertion.
    """
    import asyncio as _asyncio

    from cli_agent_orchestrator.api import main as api_main

    # Cap of 2 so the test does not depend on the shipped constant's value.
    monkeypatch.setattr(api_main, "_drive_semaphore", _asyncio.Semaphore(2), raising=False)

    live = 0
    peak = 0
    release = _asyncio.Event()

    async def _occupy(record):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await release.wait()
        live -= 1
        return _result()

    monkeypatch.setattr(workflow_service, "start_run_prepared", _occupy)

    tasks = []
    for i in range(5):
        record = workflow_service.RunRecord(
            run_id=f"bg-cap-{i}",
            workflow_name="wf",
            spec=_SPEC,
            inputs={},
            state=RunState.RUNNING,
            step_states={},
            started_at="2026-07-27T00:00:00Z",
        )
        tasks.append(api_main._schedule_background_drive(record, _SPEC, f"bg-cap-{i}", "yaml", {}))

    # Let the admitted drives reach the semaphore and settle at the ceiling.
    for _ in range(20):
        await _asyncio.sleep(0)
    assert peak <= 2, f"admission bound breached: {peak} concurrent drives"
    assert live == 2, "the cap should be saturated, not under-used"

    # All five still COMPLETE — the bound queues, it never drops a run.
    release.set()
    await _asyncio.gather(*tasks)
    assert live == 0


# ---------------------------------------------------------------------------
# U4 (issue #505) — journal-authoritative REST read surface:
#   GET /workflows/runs          (list, declared BEFORE the /workflows/{name}
#                                 catch-all — the RO-1 route-ordering hazard)
#   GET /workflows/runs/{id}/result  (full retained WorkflowRunResult)
# Real temp journal DB; run_registry EMPTY (reads never touch it).
# ---------------------------------------------------------------------------
@pytest.fixture
def read_surface_db(client, monkeypatch, tmp_path):
    """A real temp journal DB for the U4 read routes, with an EMPTY run_registry
    so every assertion proves the read is answerable from the journal alone."""
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_service.run_registry.clear()
    yield workflow_journal
    workflow_service.run_registry.clear()


def _seed_run(
    run_id,
    state,
    started_at,
    *,
    workflow_name="wf",
    finished_at=None,
    tier="yaml",
    steps=None,
):
    """Seed a durable run (+ optional step rows) directly in the journal.

    ``steps`` is a list of dicts: ``{"id", "state", "attempts", "output_json",
    "error"}`` — everything is written straight into the durable tables so the
    read route assembles from real rows, not a mock.
    """
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name=workflow_name,
        spec_snapshot="{}",
        inputs_json="{}",
        state=RunState.RUNNING.value,
        started_at=started_at,
        tier=tier,
    )
    for s in steps or []:
        workflow_journal.insert_steps(run_id, [(s["id"], StepState.PENDING.value)], started_at)
        workflow_journal.update_step(
            run_id=run_id,
            step_id=s["id"],
            state=s.get("state", StepState.COMPLETED.value),
            attempts=s.get("attempts", 1),
            updated_at=started_at,
            output_json=s.get("output_json"),
            error=s.get("error"),
            error_kind=s.get("error_kind"),
        )
    if state != RunState.RUNNING.value or finished_at is not None:
        workflow_journal.update_run_state(run_id, state, finished_at)


def test_list_runs_route_resolves_to_list_handler_not_name_runs(client, read_surface_db):
    """T1 (RO-1 / NFR-2a — THE load-bearing route-resolution guard): ``GET
    /workflows/runs`` MUST resolve to the LIST handler, NOT be captured by the
    ``GET /workflows/{name}`` catch-all as ``name="runs"``. Mirrors the #510
    ``/agents/profiles/search`` precedent: a future reorder that moves this route
    below the catch-all makes this test fail (the catch-all would try to resolve a
    workflow spec named 'runs' and return a dict/404, not a JSON array)."""
    _seed_run("r-only", RunState.COMPLETED.value, "2026-07-27T00:00:00Z")
    resp = client.get("/workflows/runs")
    assert resp.status_code == 200
    body = resp.json()
    # The discriminator: the list handler returns a JSON ARRAY; the {name}
    # catch-all would return a spec object (a dict) or a 404 for name="runs".
    assert isinstance(body, list)
    assert [row["run_id"] for row in body] == ["r-only"]


def test_list_runs_newest_first(client, read_surface_db):
    """List returns runs newest-first (started_at DESC, run_id DESC)."""
    _seed_run("old", RunState.COMPLETED.value, "2026-07-27T00:00:00Z")
    _seed_run("new", RunState.RUNNING.value, "2026-07-27T00:00:05Z")
    _seed_run("mid", RunState.FAILED.value, "2026-07-27T00:00:03Z")
    resp = client.get("/workflows/runs")
    assert resp.status_code == 200
    assert [row["run_id"] for row in resp.json()] == ["new", "mid", "old"]


def test_list_runs_state_filter_and_illegal_state_400(client, read_surface_db):
    """T2 (LR-1): a legal ``state`` filters the list; an illegal value is a 400."""
    _seed_run("run-run", RunState.RUNNING.value, "2026-07-27T00:00:00Z")
    _seed_run("done-run", RunState.COMPLETED.value, "2026-07-27T00:00:01Z")
    ok = client.get("/workflows/runs", params={"state": "running"})
    assert ok.status_code == 200
    assert [row["run_id"] for row in ok.json()] == ["run-run"]
    bad = client.get("/workflows/runs", params={"state": "bogus"})
    assert bad.status_code == 400
    assert "bogus" in bad.json()["detail"]


def test_list_runs_limit_clamped_at_boundary(client, read_surface_db):
    """T3 (LR-2): ``limit`` out of [1, 500] is rejected by FastAPI (422); an
    in-range ``limit`` caps the number of rows returned."""
    for i in range(3):
        _seed_run(f"r{i}", RunState.COMPLETED.value, f"2026-07-27T00:00:0{i}Z")
    assert client.get("/workflows/runs", params={"limit": 0}).status_code == 422
    assert client.get("/workflows/runs", params={"limit": 501}).status_code == 422
    capped = client.get("/workflows/runs", params={"limit": 2})
    assert capped.status_code == 200
    assert len(capped.json()) == 2


def test_list_runs_empty_is_200(client, read_surface_db):
    """T4 (LR-3): listing an empty table is a 200 with ``[]``, never a 404/error."""
    resp = client.get("/workflows/runs")
    assert resp.status_code == 200
    assert resp.json() == []


def test_list_runs_db_error_500(client, read_surface_db, monkeypatch):
    """T5 (LR-4): a ``sqlite3.Error`` from the DAL maps to 500, NOT a silent []."""

    def _boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(workflow_journal, "list_runs", _boom)
    resp = client.get("/workflows/runs")
    assert resp.status_code == 500


def test_list_runs_no_id_most_recent_floor(client, read_surface_db):
    """T10 (SR-1 / FR-4.8): ``?limit=1`` returns the most-recently-started run —
    the no-id ``status`` floor U5/U6 consume."""
    _seed_run("older", RunState.COMPLETED.value, "2026-07-27T00:00:00Z")
    _seed_run("newest", RunState.RUNNING.value, "2026-07-27T00:00:09Z")
    resp = client.get("/workflows/runs", params={"limit": 1})
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["run_id"] == "newest"


def test_result_absent_run_404(client, read_surface_db):
    """T6 (RR-1): a result request for an unknown id is a 404."""
    resp = client.get("/workflows/runs/ghost/result")
    assert resp.status_code == 404


def test_result_answerable_from_journal_with_empty_registry(client, read_surface_db):
    """T7 (RR-2 / FR-6.2 / FR-7.2 — the detached path): with run_registry EMPTY,
    the full retained result (state, every step's state/attempts/output) is
    assembled purely from get_run + get_steps."""
    assert workflow_service.run_registry == {}
    _seed_run(
        "detached",
        RunState.COMPLETED.value,
        "2026-07-27T00:00:00Z",
        finished_at="2026-07-27T00:00:10Z",
        steps=[
            {
                "id": "s1",
                "state": StepState.COMPLETED.value,
                "attempts": 2,
                "output_json": '{"answer": 42}',
            }
        ],
    )
    resp = client.get("/workflows/runs/detached/result")
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == "detached"
    assert body["workflow_name"] == "wf"
    assert body["state"] == "completed"
    assert body["finished_at"] == "2026-07-27T00:00:10Z"
    assert len(body["steps"]) == 1
    step = body["steps"][0]
    assert step["id"] == "s1"
    assert step["state"] == "completed"
    assert step["attempts"] == 2
    assert step["output"] == {"answer": 42}
    assert body["kind"] is None


def test_completed_script_result_ignores_caught_step_failure_kind(client, read_surface_db):
    """A caught script step failure does not turn the completed run into a failure."""
    _seed_run(
        "script-caught",
        RunState.COMPLETED.value,
        "2026-10-01T00:00:00Z",
        finished_at="2026-10-01T00:00:01Z",
        tier="script",
        steps=[
            {
                "id": "s1",
                "state": StepState.FAILED.value,
                "error": "provider error (api_error)",
                "error_kind": "provider_error",
            }
        ],
    )
    body = client.get("/workflows/runs/script-caught/result").json()
    assert body["state"] == "completed"
    assert body["kind"] is None
    assert "failure_envelope" not in body
    # The per-step diagnostic remains available on the same response.
    assert body["steps"][0]["error_kind"] == "provider_error"


def test_result_body_has_no_run_level_output_key(client, read_surface_db):
    """PR #525 review: the ``/result`` body must NOT carry a run-level ``output`` key.

    It was advertised in three docstrings but STRUCTURALLY always None here — there is
    no run-level output column on ``workflow_run`` and ``RunRow`` has no such field, so
    a journal-assembled result has nothing to populate it from. Advertising a field
    that can never carry a value is worse than omitting it: a client feature-detecting
    on key presence wires up a code path that can never fire.

    The assertion is ``"output" not in body`` and NOT ``body["output"] is None``. The
    latter would be VACUOUS — Pydantic's ``model_dump`` emits defaulted fields, so the
    key was present as ``null`` before this fix and ``body["output"] is None`` passes
    identically on both sides of it.

    MUTATION PROOF: remove the ``body.pop("output", None)`` line and this fails.
    """
    _seed_run(
        "no-output",
        RunState.COMPLETED.value,
        "2026-08-01T00:00:00Z",
        finished_at="2026-08-01T00:00:10Z",
        steps=[
            {
                "id": "s1",
                "state": StepState.COMPLETED.value,
                "output_json": '{"per_step": "kept"}',
            }
        ],
    )
    resp = client.get("/workflows/runs/no-output/result")
    assert resp.status_code == 200
    body = resp.json()
    assert "output" not in body, "the async read surface still advertises a run-level output"
    # PER-STEP output is untouched — only the run-level key was dropped.
    assert body["steps"][0]["output"] == {"per_step": "kept"}


def test_workflow_run_result_model_still_carries_output(client):
    """FR-4.4: the field stays ON THE MODEL — only the async READ surface drops it.

    The live script-tier path (``script_runner._finalize``) populates ``output`` from
    the run's sentinel scan and the BLOCKING route returns it, so removing the model
    field would break a working contract. This guards against "fixing" the finding by
    deleting the field outright.
    """
    from cli_agent_orchestrator.models.workflow_runtime import WorkflowRunResult

    result = WorkflowRunResult(
        run_id="live",
        workflow_name="wf",
        state=RunState.COMPLETED,
        started_at="2026-08-01T00:00:00Z",
        output={"sentinel": "value"},
    )
    assert result.output == {"sentinel": "value"}
    assert result.model_dump()["output"] == {"sentinel": "value"}


def test_result_per_row_corruption_degrades_not_fails(client, read_surface_db):
    """T8 (RR-3): a step with an unparseable OR non-object ``output_json`` degrades
    to ``output=None`` for that step — a full 200 result, not a 500. The non-object
    case is load-bearing: ``StepResult.output`` is an ``Optional[Dict]``, so a
    well-formed JSON array (e.g. ``[1, 2]``) would 500 the whole result under
    pydantic validation if it were not degraded to None first."""
    _seed_run(
        "corrupt",
        RunState.COMPLETED.value,
        "2026-07-27T00:00:00Z",
        steps=[
            {"id": "good", "state": StepState.COMPLETED.value, "output_json": '{"ok": true}'},
            {"id": "bad", "state": StepState.COMPLETED.value, "output_json": "{not json"},
            {"id": "nonobj", "state": StepState.COMPLETED.value, "output_json": "[1, 2, 3]"},
        ],
    )
    resp = client.get("/workflows/runs/corrupt/result")
    assert resp.status_code == 200
    by_id = {s["id"]: s for s in resp.json()["steps"]}
    assert by_id["good"]["output"] == {"ok": True}
    assert by_id["bad"]["output"] is None
    assert by_id["nonobj"]["output"] is None


def test_result_kind_inference_floor_via_seam(client, read_surface_db):
    """T9 (RR-4 + ADR-5 floor): the assembled ``kind`` is resolved through the
    single ``_resolve_error_kind`` seam. CANCELLED -> 'cancelled'; FAILED with a
    /timeout/i step error -> 'timeout'; FAILED otherwise -> 'error'; COMPLETED ->
    None. (U9 later adds column-first precedence in the same function.)"""
    _seed_run("c", RunState.CANCELLED.value, "2026-07-27T00:00:00Z", finished_at="t")
    assert client.get("/workflows/runs/c/result").json()["kind"] == "cancelled"

    _seed_run(
        "t",
        RunState.FAILED.value,
        "2026-07-27T00:00:01Z",
        finished_at="t",
        steps=[{"id": "s1", "state": StepState.FAILED.value, "error": "step Timeout after 60s"}],
    )
    assert client.get("/workflows/runs/t/result").json()["kind"] == "timeout"

    _seed_run(
        "e",
        RunState.FAILED.value,
        "2026-07-27T00:00:02Z",
        finished_at="t",
        steps=[{"id": "s1", "state": StepState.FAILED.value, "error": "provider returned 500"}],
    )
    assert client.get("/workflows/runs/e/result").json()["kind"] == "error"

    _seed_run("ok", RunState.COMPLETED.value, "2026-07-27T00:00:03Z", finished_at="t")
    assert client.get("/workflows/runs/ok/result").json()["kind"] is None


# ===========================================================================
# U9 (issue #505): _resolve_error_kind (column-first + inference floor) and the
# failure envelope assembled from journal-only state. The resolver is a pure
# unit (no client); the envelope is exercised through the result route so the
# journal-alone (empty registry) path is proven.
# ===========================================================================
_UNSET = object()  # sentinel: distinguishes "no error_kind attribute" from None


class _FakeRow:
    """A minimal ``RunRow`` stand-in for the resolver unit tests (state only)."""

    def __init__(self, state, current_step_id=None):
        self.state = state
        self.current_step_id = current_step_id


class _FakeStep:
    """A minimal step stand-in. ``error_kind`` is set ONLY when simulating #504's
    post-rebase durable column via monkeypatch; otherwise it is absent (getattr
    yields None), matching today's ``StepRow`` which has no such attribute."""

    def __init__(self, step_id="s1", state="failed", attempts=1, error=None, error_kind=_UNSET):
        self.step_id = step_id
        self.state = state
        self.attempts = attempts
        self.error = error
        if error_kind is not _UNSET:
            self.error_kind = error_kind


def test_resolve_error_kind_cancelled_branch():
    """U9-T1 (RP-3): a CANCELLED run resolves to 'cancelled'."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    assert _resolve_error_kind(_FakeRow(RunState.CANCELLED.value), []) == "cancelled"


def test_resolve_error_kind_timeout_branch_case_insensitive():
    """U9-T1 (RP-3/RP-4): a FAILED run with a /timeout/i step error -> 'timeout'
    (case-insensitive substring, not a parse)."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    steps = [_FakeStep(state="failed", error="step TIMEOUT after 60s")]
    assert _resolve_error_kind(_FakeRow(RunState.FAILED.value), steps) == "timeout"


def test_resolve_error_kind_error_branch():
    """U9-T1 (RP-3): a FAILED run with a non-timeout error -> 'error'."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    steps = [_FakeStep(state="failed", error="provider returned 500")]
    assert _resolve_error_kind(_FakeRow(RunState.FAILED.value), steps) == "error"


def test_resolve_error_kind_ignores_empty_run_kind():
    """Legacy/empty run kinds fall through to the step kind instead of winning."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    row = _FakeRow(RunState.FAILED.value)
    row.kind = ""
    steps = [_FakeStep(state="failed", error_kind="provider_error")]
    assert _resolve_error_kind(row, steps) == "provider_error"


def test_resolve_error_kind_completed_is_none():
    """U9-T1 (RP-3): a COMPLETED run resolves to None (no kind)."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    assert _resolve_error_kind(_FakeRow(RunState.COMPLETED.value), []) is None


def test_resolve_error_kind_never_fabricates_on_completed_with_stray_error():
    """U9-T2 (RP-4, conservative): a COMPLETED run with a stray step error string
    still resolves to None — the resolver never fabricates a kind for a
    completed/non-terminal run."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    steps = [_FakeStep(state="completed", error="timeout mentioned but run is done")]
    assert _resolve_error_kind(_FakeRow(RunState.COMPLETED.value), steps) is None
    # A non-terminal (unknown) state is also None.
    assert _resolve_error_kind(_FakeRow(RunState.RUNNING.value), steps) is None


def test_resolve_error_kind_completed_ignores_durable_failure_kind():
    """RP-4 has precedence over a retained failed step on a successful run.

    A Python workflow may catch a step failure and still exit successfully. The
    failed step keeps its per-step ``error_kind`` for diagnostics, but the RUN is
    completed and must not acquire a run-level failure kind from that row.
    """
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    steps = [_FakeStep(state="failed", error_kind="provider_error")]
    assert _resolve_error_kind(_FakeRow(RunState.COMPLETED.value), steps) is None


def test_resolve_error_kind_cancelled_ignores_durable_failure_kind():
    """Cancellation is the run-level verdict even when an earlier step failed."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    steps = [_FakeStep(state="failed", error_kind="provider_error")]
    assert _resolve_error_kind(_FakeRow(RunState.CANCELLED.value), steps) == "cancelled"


def test_resolve_error_kind_column_first_precedence_when_present():
    """U9-T3 (RP-1/RP-2): when a durable ``error_kind`` is present on a step, the
    resolver returns it VERBATIM and does NOT consult the inference. Simulates
    #504's post-rebase column via a step object carrying ``error_kind``; without it
    the resolver falls back to inference (proving the swap is confined to the one
    function). Activates automatically once ``StepRow`` surfaces ``error_kind``."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind

    # A FAILED run whose step carries a durable kind that DISAGREES with what the
    # inference would produce — the durable value must win (RP-1).
    durable_steps = [_FakeStep(state="failed", error="provider returned 500", error_kind="timeout")]
    assert _resolve_error_kind(_FakeRow(RunState.FAILED.value), durable_steps) == "timeout"

    # Same run WITHOUT the durable column -> the inference floor produces 'error'
    # (RP-2), proving the durable value above was authoritative, not the inference.
    inferred_steps = [_FakeStep(state="failed", error="provider returned 500")]
    assert _resolve_error_kind(_FakeRow(RunState.FAILED.value), inferred_steps) == "error"


def test_durable_error_kind_is_column_first_after_504_merge():
    """U9 (RP-1/RP-5), FLIPPED at the #504 merge as its own docstring predicted.

    Pre-merge this test pinned the inert direction: ``StepRow`` had no
    ``error_kind`` attribute, so ``_durable_error_kind`` returned None and the
    inference floor was in force. Issue #504 landed the durable
    ``workflow_run_step.error_kind`` column AND surfaced it on ``StepRow``, so the
    ``getattr`` in ``_durable_error_kind`` now activates — exactly the "no call-site
    change" swap RP-5 designed for. Both directions are asserted so the helper
    cannot silently regress to inert:

    - a row carrying a durable kind resolves to THAT kind (column-first), and
    - a row whose durable column is NULL still yields None, leaving the inference
      floor in force for pre-U1 rows (RP-2).
    """
    from cli_agent_orchestrator.api.main import _durable_error_kind
    from cli_agent_orchestrator.services.workflow_journal import StepRow

    def _row(**kw):
        return StepRow(
            run_id="r",
            step_id="s1",
            state="failed",
            attempts=1,
            output_json=None,
            error="boom",
            updated_at="t",
            **kw,
        )

    # The field now EXISTS — this is the post-#504 half of the flip.
    assert hasattr(_row(), "error_kind")

    # Column-first: a durable kind is authoritative.
    assert _durable_error_kind([_row(error_kind="provider_error")]) == "provider_error"

    # NULL column -> still None, so inference remains the floor (RP-2).
    assert _durable_error_kind([_row(error_kind=None)]) is None


def test_failure_envelope_assembled_for_failed_run_from_journal(client, read_surface_db):
    """U9-T5/T6/T9 (EF-1..EF-4, JP-1): a FAILED run's result carries a failure
    envelope assembled from journal rows alone (empty registry). failing_step = the
    first FAILED step; attempt = its attempts; terminal_reference = run_id;
    next_command references the run id."""
    assert workflow_service.run_registry == {}
    _seed_run(
        "failrun",
        RunState.FAILED.value,
        "2026-07-27T00:00:00Z",
        finished_at="2026-07-27T00:00:09Z",
        steps=[
            {"id": "a", "state": StepState.COMPLETED.value, "attempts": 1},
            {"id": "b", "state": StepState.FAILED.value, "attempts": 3, "error": "boom"},
        ],
    )
    body = client.get("/workflows/runs/failrun/result").json()
    env = body["failure_envelope"]
    assert env["failing_step"] == "b"
    assert env["attempt"] == 3
    assert env["error_kind"] == "error"
    assert env["terminal_reference"] == "failrun"
    assert env["next_command"] == "cao workflow result failrun"


def test_retained_result_surfaces_durable_run_error_as_warning(client, monkeypatch):
    """Issue #753: the detached result must retain a failed script's diagnostic."""
    row = SimpleNamespace(
        run_id="script-fail",
        workflow_name="wf",
        state=RunState.FAILED.value,
        current_step_id=None,
        started_at="2026-09-09T00:00:00Z",
        finished_at="2026-09-09T00:00:01Z",
        error="Traceback: script failed",
    )
    monkeypatch.setattr(workflow_journal, "get_run", lambda run_id: row)
    monkeypatch.setattr(workflow_journal, "get_steps", lambda run_id: [])

    body = client.get("/workflows/runs/script-fail/result").json()

    assert body["state"] == "failed"
    assert body["warnings"] == ["Traceback: script failed"]


def test_failure_envelope_timeout_kind_and_hint(client, read_surface_db):
    """U9-T6 (EF-4): a timeout failure surfaces error_kind='timeout' and a stable
    next_command hint keyed on the run id."""
    _seed_run(
        "torun",
        RunState.FAILED.value,
        "2026-07-27T00:00:00Z",
        finished_at="t",
        steps=[{"id": "s1", "state": StepState.FAILED.value, "attempts": 2, "error": "Timeout!"}],
    )
    env = client.get("/workflows/runs/torun/result").json()["failure_envelope"]
    assert env["error_kind"] == "timeout"
    assert env["failing_step"] == "s1"
    assert env["attempt"] == 2
    assert env["next_command"] == "cao workflow result torun"


def test_failure_envelope_cancelled_falls_back_to_current_step(client, read_surface_db):
    """U9-T5 (EF-1): a CANCELLED run with NO failed step falls back to the run's
    current_step_id for failing_step, reading that step's attempts (EF-2)."""
    _seed_run(
        "canrun",
        RunState.CANCELLED.value,
        "2026-07-27T00:00:00Z",
        finished_at="t",
        steps=[{"id": "s1", "state": StepState.COMPLETED.value, "attempts": 1}],
    )
    workflow_journal.update_run_current_step("canrun", "s1")
    env = client.get("/workflows/runs/canrun/result").json()["failure_envelope"]
    assert env["error_kind"] == "cancelled"
    assert env["failing_step"] == "s1"
    assert env["attempt"] == 1
    assert env["terminal_reference"] == "canrun"


def test_completed_run_result_has_no_failure_envelope(client, read_surface_db):
    """U9-T8 (EF-5 / NFR-3): a COMPLETED run's result body omits ``failure_envelope``
    entirely — the successful-run shape is byte-identical (no drift)."""
    _seed_run("okrun", RunState.COMPLETED.value, "2026-07-27T00:00:00Z", finished_at="t")
    body = client.get("/workflows/runs/okrun/result").json()
    assert "failure_envelope" not in body


def test_failure_envelope_adds_no_persisted_column(client, read_surface_db):
    """U9-T7 (EF-5): the envelope is a presentation projection — U9 introduces NO
    migration. The ``workflow_run_step`` column set is unchanged after a failed run's
    result is assembled (the envelope never writes a column).

    The expected set below gained ``terminal_id``/``reprompted``/``error_kind`` from
    #504's U1 additive columns and ``result_json`` from #583's ``result-envelope`` —
    all four created by ``_migrate_workflow_run_step`` at init_db time, NOT by envelope
    assembly. The assertion still carries its full force, because what it guards is
    that assembling an envelope adds no column: the set is captured AFTER the result
    call and must equal the migrated schema exactly, so an envelope-driven write would
    still fail it.

    NB the FAILURE envelope of U9 (a presentation projection, no column) is a different
    thing from the #583 step RESULT envelope, which is persisted and did add exactly one
    column, ``result_json``. This test's teeth are unchanged — assembling the U9 failure
    envelope must still add nothing of its own.
    """
    _seed_run(
        "nocol",
        RunState.FAILED.value,
        "2026-07-27T00:00:00Z",
        finished_at="t",
        steps=[{"id": "s1", "state": StepState.FAILED.value, "attempts": 1, "error": "x"}],
    )
    client.get("/workflows/runs/nocol/result")  # assembles the envelope
    from cli_agent_orchestrator.constants import DATABASE_FILE

    with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workflow_run_step)")}
    assert cols == {
        "run_id",
        "step_id",
        "state",
        "attempts",
        "output_json",
        "error",
        "updated_at",
        "call_fingerprint",
        # #504 U1 additive columns (from the migration, not from the envelope).
        "terminal_id",
        "reprompted",
        "error_kind",
        "result_json",  # issue #583, result-envelope (BR-7) — not U9's
    }


def test_failure_envelope_json_shape_stable_across_surfaces(client, read_surface_db):
    """U9-T8 (ST-1 / NFR-3): the ``--json`` (REST body) envelope has the fixed field
    set and a next_command hint whose shape does not drift — the same shape the CLI
    and MCP surfaces spread verbatim.

    ``classification`` was added by issue #583 Bolt 3 (``failure-classification``), FR-10's second Pass
    criterion. THE EXACT-SET ASSERTION IS KEPT DELIBERATELY: relaxing it to a subset check would remove
    this test's teeth for the sake of one intentional addition, and an exact set is what makes an
    UNintentional field appear as a failure. Extend the set when a field is added on purpose.
    """
    _seed_run(
        "shape",
        RunState.FAILED.value,
        "2026-07-27T00:00:00Z",
        finished_at="t",
        steps=[{"id": "s1", "state": StepState.FAILED.value, "attempts": 1, "error": "x"}],
    )
    env = client.get("/workflows/runs/shape/result").json()["failure_envelope"]
    assert set(env) == {
        "failing_step",
        "attempt",
        "error_kind",
        "classification",
        "terminal_reference",
        "next_command",
    }
    assert env["next_command"] == "cao workflow result shape"


_ROOT_POLICY_CASES = ("root", "etc", "private-etc", "usr-lib", "subtree", "symlink")


def _root_policy_path(tmp_path, case):
    if case == "normal":
        path = tmp_path / "normal-project"
        path.mkdir(exist_ok=True)
        return str(path)
    if case == "symlink":
        path = tmp_path / "system-alias"
        path.symlink_to("/etc", target_is_directory=True)
        return str(path)
    path = {
        "root": "/",
        "etc": "/etc",
        "private-etc": "/private/etc",
        "usr-lib": "/usr/lib",
        "subtree": "/etc/ssh",
    }[case]
    if not os.path.isdir(path):
        pytest.skip(f"policy test directory is absent: {path}")
    return path


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
@pytest.mark.parametrize("case", _ROOT_POLICY_CASES)
def test_script_root_shared_policy_refuses_before_drive_and_journal(
    client, request, tmp_path, endpoint, case
):
    is_submit = endpoint.endswith(":submit")
    env = request.getfixturevalue("async_script_env" if is_submit else "script_run_env")
    root = _root_policy_path(tmp_path, case)
    run_id = f"root-policy-{case}"
    response = client.post(
        endpoint,
        json={
            "name_or_path": "scr",
            "inputs": {} if is_submit else {"topic": "birds"},
            "run_id": run_id,
            "working_directory": root,
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "working_directory must not be a blocked system directory"
    assert root not in response.text
    assert env["prepared" if is_submit else "spy"]["called"] is False
    assert workflow_journal.get_run(run_id) is None


@pytest.mark.parametrize("case", (*_ROOT_POLICY_CASES, "normal"))
def test_script_root_policy_matches_shared_validator(tmp_path, case):
    from fastapi import HTTPException

    from cli_agent_orchestrator.api.main import _script_root
    from cli_agent_orchestrator.utils.path_validation import resolve_and_validate_path

    root = _root_policy_path(tmp_path, case)
    try:
        expected = resolve_and_validate_path(root, description="working_directory")
    except ValueError:
        with pytest.raises(HTTPException) as refused:
            _script_root(root)
        assert refused.value.status_code == 422
        assert refused.value.detail == "working_directory must not be a blocked system directory"
        assert root not in refused.value.detail
    else:
        assert _script_root(root) == expected


def test_script_root_any_validator_valueerror_is_path_free(
    client, script_run_env, tmp_path, monkeypatch
):
    import cli_agent_orchestrator.api.main as api_main

    root = tmp_path / "normal"
    root.mkdir()

    def refuse(path, **kwargs):
        assert path == os.path.realpath(root)
        assert kwargs == {"description": "working_directory"}
        raise ValueError(f"sensitive validator reason for {path}")

    monkeypatch.setattr(api_main, "resolve_and_validate_path", refuse, raising=False)
    response = client.post(
        "/workflows/runs",
        json={
            "name_or_path": "scr",
            "inputs": {"topic": "birds"},
            "run_id": "validator-valueerror",
            "working_directory": str(root),
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "working_directory must not be a blocked system directory"
    assert str(root) not in response.text
    assert "sensitive validator reason" not in response.text
    assert script_run_env["spy"]["called"] is False
    assert workflow_journal.get_run("validator-valueerror") is None


def test_omitted_script_root_checks_shared_policy(client, script_run_env, monkeypatch):
    monkeypatch.chdir("/etc")
    response = client.post(
        "/workflows/runs",
        json={"name_or_path": "scr", "inputs": {"topic": "birds"}, "run_id": "blocked-default"},
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "working_directory must not be a blocked system directory"
    assert "/etc" not in response.text
    assert script_run_env["spy"]["called"] is False
    assert workflow_journal.get_run("blocked-default") is None


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_shared_policy_accepts_normal_temp_subdirectory(client, request, tmp_path, endpoint):
    is_submit = endpoint.endswith(":submit")
    env = request.getfixturevalue("async_script_env" if is_submit else "script_run_env")
    root = _root_policy_path(tmp_path, "normal")
    response = client.post(
        endpoint,
        json={
            "name_or_path": "scr",
            "inputs": {} if is_submit else {"topic": "birds"},
            "run_id": "normal-root-policy",
            "working_directory": root,
        },
    )
    assert response.status_code == (202 if is_submit else 200), response.text
    assert env["prepared" if is_submit else "spy"]["working_directory"] == os.path.realpath(root)


def _register_completed_run_for_status(monkeypatch, tmp_path, row_state, row_step):
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.services import workflow_journal

    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "status.db")
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    if row_state is not None:
        workflow_journal.insert_run(
            run_id="status-terminal",
            workflow_name="wf",
            spec_snapshot="{}",
            inputs_json="{}",
            state=row_state,
            started_at="2026-07-27T00:00:00Z",
        )
        workflow_journal.update_run_current_step("status-terminal", row_step)
    record = workflow_service.RunRecord(
        run_id="status-terminal",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.COMPLETED,
        step_states={},
        started_at="2026-07-27T00:00:00Z",
    )
    record.current_step_id = None
    record.finished_at = "2026-07-27T00:00:09Z"
    workflow_service.run_registry.clear()
    workflow_service.run_registry[record.run_id] = record


@pytest.mark.asyncio
async def test_status_uses_journal_step_while_terminal_write_is_pending(monkeypatch, tmp_path):
    import httpx

    from cli_agent_orchestrator.api import main as api_main

    _register_completed_run_for_status(monkeypatch, tmp_path, "running", "a")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.app), base_url="http://localhost"
        ) as client:
            response = await client.get("/workflows/runs/status-terminal")
        assert response.status_code == 200
        body = response.json()
        assert (body["state"], body["current_step_id"], body["finished_at"]) == (
            "running",
            "a",
            None,
        )
    finally:
        workflow_service.run_registry.clear()


@pytest.mark.asyncio
async def test_status_keeps_live_terminal_state_when_journal_row_is_missing(monkeypatch, tmp_path):
    import httpx

    from cli_agent_orchestrator.api import main as api_main

    _register_completed_run_for_status(monkeypatch, tmp_path, None, None)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.app), base_url="http://localhost"
        ) as client:
            response = await client.get("/workflows/runs/status-terminal")
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "completed"
    finally:
        workflow_service.run_registry.clear()


@pytest.mark.parametrize("terminal_state", [RunState.COMPLETED, RunState.CANCELLED])
@pytest.mark.asyncio
async def test_status_and_result_agree_while_the_terminal_write_is_in_flight(
    monkeypatch, tmp_path, terminal_state
):
    import httpx

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_index,
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.services import (
        approval_store,
        launch_guard,
        script_runner,
        workflow_journal,
        workflow_spec_service,
    )

    database = tmp_path / "terminal.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", database)
    monkeypatch.setattr(approval_store, "DATABASE_FILE", database)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    _migrate_workflow_index()
    monkeypatch.setattr(launch_guard.agent_profiles, "list_agent_profiles", lambda: [])
    monkeypatch.setattr(launch_guard.settings_service, "is_memory_enabled", lambda: False)
    specs = tmp_path / "specs"
    specs.mkdir()
    monkeypatch.setattr(workflow_spec_service, "WORKFLOW_SPEC_DIR", specs)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", tmp_path / "scratch")
    spec = workflow_spec_service.create_workflow("terminal", "print('done')\n")
    gate = threading.Event()
    entered = threading.Event()
    update_run_state = workflow_journal.update_run_state

    def slow_update(run_id, state, *args, **kwargs):
        if state == terminal_state.value:
            entered.set()
            gate.wait(10)
        return update_run_state(run_id, state, *args, **kwargs)

    monkeypatch.setattr(workflow_journal, "update_run_state", slow_update)

    async def drive(record, path, env, *, working_directory=None):
        if terminal_state == RunState.CANCELLED:
            await script_runner.cancel_script_run(record)
            return None
        return await script_runner._finalize(record, state=terminal_state, kind=None)

    async def reconcile(run_id):
        return None

    monkeypatch.setattr(script_runner, "_reconcile_orphans", reconcile)
    monkeypatch.setattr(script_runner, "_drive_process", drive)
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()
    body = {
        "name_or_path": spec.name,
        "inputs": {},
        "run_id": "terminal-1",
        "working_directory": str(tmp_path),
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.app), base_url="http://localhost"
        ) as client:
            response = await client.post("/workflows/runs:submit", json=body)
            if response.status_code == 403:
                approval_store.grant(response.json()["detail"]["plan_id"], "test-operator")
                response = await client.post("/workflows/runs:submit", json=body)
            assert response.status_code == 202, response.text
            await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
            assert entered.is_set()
            status_state = (await client.get("/workflows/runs/terminal-1")).json()["state"]
            result_state = (await client.get("/workflows/runs/terminal-1/result")).json()["state"]
            assert (status_state, result_state) == ("running", "running")
            gate.set()
            tasks = [
                task
                for task in api_main._background_drives
                if task.get_name() == "workflow-drive-terminal-1"
            ]
            assert len(tasks) == 1
            await asyncio.wait_for(tasks[0], 5)
            status_state = (await client.get("/workflows/runs/terminal-1")).json()["state"]
            result_state = (await client.get("/workflows/runs/terminal-1/result")).json()["state"]
            assert (status_state, result_state) == (terminal_state.value, terminal_state.value)
    finally:
        gate.set()
        for task in list(api_main._background_drives):
            if task.get_name() == "workflow-drive-terminal-1":
                await asyncio.wait_for(task, 5)
        workflow_service.run_registry.clear()
        workflow_service._active_drives.clear()


@pytest.mark.asyncio
async def test_yaml_status_and_result_agree_while_the_terminal_write_is_in_flight(
    monkeypatch, tmp_path
):
    import httpx

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.services import workflow_journal

    database = tmp_path / "yaml.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", database)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_journal.insert_run(
        run_id="yaml-terminal",
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state="running",
        started_at="2026-07-27T00:00:00Z",
    )
    record = workflow_service.RunRecord(
        run_id="yaml-terminal",
        workflow_name="wf",
        spec=_SPEC,
        inputs={},
        state=RunState.RUNNING,
        step_states={},
        started_at="2026-07-27T00:00:00Z",
    )
    workflow_service.run_registry[record.run_id] = record
    entered = threading.Event()
    gate = threading.Event()
    update_run_state = workflow_journal.update_run_state

    def slow_update(run_id, state, *args, **kwargs):
        if state == "completed":
            entered.set()
            gate.wait(10)
        return update_run_state(run_id, state, *args, **kwargs)

    monkeypatch.setattr(workflow_journal, "update_run_state", slow_update)
    task = asyncio.create_task(workflow_service._drive(record, []))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.app), base_url="http://localhost"
        ) as client:
            await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
            assert entered.is_set()
            status_state = (await client.get("/workflows/runs/yaml-terminal")).json()["state"]
            result_state = (await client.get("/workflows/runs/yaml-terminal/result")).json()[
                "state"
            ]
            assert (status_state, result_state) == ("running", "running")
            gate.set()
            await asyncio.wait_for(task, 5)
            status_state = (await client.get("/workflows/runs/yaml-terminal")).json()["state"]
            result_state = (await client.get("/workflows/runs/yaml-terminal/result")).json()[
                "state"
            ]
            assert (status_state, result_state) == ("completed", "completed")
    finally:
        gate.set()
        await asyncio.wait_for(task, 5)
        workflow_service.run_registry.clear()


async def _settle_with_every_terminal_write_failing(monkeypatch, tmp_path, settle):
    """Run a record to terminal while every ``update_run_state`` attempt raises."""
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.services import script_runner, workflow_journal

    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "x.db")
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    run_id = f"exhausted-{settle}"
    script = settle.startswith("script")
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state="running",
        started_at="2026-07-27T00:00:00Z",
        tier="script" if script else "yaml",
    )
    workflow_journal.update_run_current_step(run_id, "a")
    if script:
        record = script_runner.ScriptRunRecord(
            run_id=run_id,
            workflow_name="wf",
            state=RunState.RUNNING,
            cancelled=False,
            current_step_id="a",
            step_states={},
            process=None,
            generation="1",
            started_at="2026-07-27T00:00:00Z",
            finished_at=None,
        )
    else:
        record = workflow_service.RunRecord(
            run_id=run_id,
            workflow_name="wf",
            spec=_SPEC,
            inputs={},
            state=RunState.RUNNING,
            step_states={},
            started_at="2026-07-27T00:00:00Z",
        )
        record.current_step_id = "a"
    workflow_service.run_registry.clear()
    workflow_service.run_registry[run_id] = record
    attempts = []

    def always_fails(updated_run_id, state, *args, **kwargs):
        attempts.append(state)
        raise RuntimeError("database is locked")

    async def reconcile(_run_id):
        return None

    monkeypatch.setattr(workflow_journal, "update_run_state", always_fails)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", reconcile)
    if settle == "script-finish":
        await script_runner._finalize(record, state=RunState.COMPLETED, kind=None)
        expected = "completed"
    elif settle == "script-cancel":
        await script_runner.cancel_script_run(record)
        expected = "cancelled"
    else:
        await workflow_service._drive(record, [])
        expected = "completed"
    assert attempts.count(expected) == 3
    assert record.state.value == expected
    assert workflow_journal.get_run(run_id).state == "running"
    return run_id, expected, record


@pytest.mark.parametrize("settle", ["script-finish", "script-cancel", "yaml-finish"])
@pytest.mark.asyncio
async def test_exhausted_terminal_write_reports_the_live_terminal_state(
    monkeypatch, tmp_path, settle
):
    """Every terminal write attempt failed: the status route reports the live state.

    The journal row stays ``running`` because no attempt landed, but the record was
    settled after the writer gave up, so the route reports the record's terminal
    state and step instead of the row's (issue #1625). Cancel keeps answering 409.
    """
    import httpx

    from cli_agent_orchestrator.api import main as api_main

    run_id, expected, record = await _settle_with_every_terminal_write_failing(
        monkeypatch, tmp_path, settle
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.app), base_url="http://localhost"
        ) as client:
            response = await client.get(f"/workflows/runs/{run_id}")
            assert response.status_code == 200, response.text
            body = response.json()
            # The live step: the finish paths clear it; script cancel leaves it as is.
            assert (body["state"], body["current_step_id"]) == (expected, record.current_step_id)
            assert body["current_step_id"] == (None if settle.endswith("finish") else "a")
            cancel = await client.post(f"/workflows/runs/{run_id}/cancel")
            assert cancel.status_code == 409, cancel.text
    finally:
        workflow_service.run_registry.clear()


@pytest.mark.parametrize("settle", ["script-finish", "script-cancel", "yaml-finish"])
@pytest.mark.asyncio
async def test_exhausted_terminal_write_lets_cao_workflow_wait_return(
    monkeypatch, tmp_path, settle
):
    """``cao workflow wait`` polls the real status route and returns the terminal state."""
    import httpx

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.cli.commands import workflow as workflow_cli

    run_id, expected, _record = await _settle_with_every_terminal_write_failing(
        monkeypatch, tmp_path, settle
    )
    loop = asyncio.get_running_loop()
    polls = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.app), base_url="http://localhost"
        ) as client:

            def poll(url, timeout):
                polls.append(url)
                if len(polls) > 5:
                    raise AssertionError("cao workflow wait is still polling a finished run")
                path = url.removeprefix(workflow_cli.API_BASE_URL)
                return asyncio.run_coroutine_threadsafe(client.get(path), loop).result(5)

            monkeypatch.setattr(workflow_cli.api_http, "get", poll)
            monkeypatch.setattr(workflow_cli, "WORKFLOW_POLL_INTERVAL_SECONDS", 0)
            waited = await asyncio.to_thread(workflow_cli._poll_to_terminal, run_id, True)
        assert waited == expected
        assert len(polls) == 1
    finally:
        workflow_service.run_registry.clear()


@pytest.mark.asyncio
async def test_submit_queued_run_executes_admitted_bytes(monkeypatch, tmp_path):
    """A spec update while submit waits for a permit cannot change admitted bytes."""
    import hashlib
    from pathlib import Path

    import httpx

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_index,
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )
    from cli_agent_orchestrator.services import (
        approval_store,
        launch_guard,
        script_runner,
        settings_service,
        workflow_journal,
        workflow_spec_service,
    )

    db = tmp_path / "queued.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db)
    monkeypatch.setattr(approval_store, "DATABASE_FILE", db)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    _migrate_workflow_index()
    settings_service.SETTINGS_FILE.write_text('{"workflow": {"require_approval": true}}')
    monkeypatch.setattr(launch_guard.agent_profiles, "list_agent_profiles", lambda: [])
    monkeypatch.setattr(launch_guard.settings_service, "is_memory_enabled", lambda: False)
    specs = tmp_path / "specs"
    specs.mkdir()
    monkeypatch.setattr(workflow_spec_service, "WORKFLOW_SPEC_DIR", specs)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", tmp_path / "scratch")
    source_a = 'print(\'CAO_WORKFLOW_OUTPUT:{"ran": "A"}\')\n'
    source_b = 'print(\'CAO_WORKFLOW_OUTPUT:{"ran": "B"}\')\n'
    spec = workflow_spec_service.create_workflow("queued", source_a)
    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    observed = {}

    async def drive(record, path, env, *, working_directory=None):
        observed["bytes"] = Path(path).read_bytes()
        observed["path"] = path
        return await script_runner._finalize(record, state=RunState.COMPLETED, kind=None)

    monkeypatch.setattr(script_runner, "_drive_process", drive)
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()
    body = {
        "name_or_path": spec.name,
        "inputs": {},
        "run_id": "queued-approved",
        "working_directory": str(tmp_path),
    }
    tasks = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_main.app), base_url="http://localhost"
        ) as client:
            refusal = await client.post("/workflows/runs:submit", json=body)
            assert refusal.status_code == 403
            plan_id = refusal.json()["detail"]["plan_id"]
            approval_store.grant(plan_id, "test-operator")
            response = await client.post("/workflows/runs:submit", json=body)
            assert response.status_code == 202
            tasks = [
                task
                for task in api_main._background_drives
                if task.get_name() == "workflow-drive-queued-approved"
            ]
            assert len(tasks) == 1
            await asyncio.sleep(0)  # let the scheduled drive reach the held semaphore
            assert not tasks[0].done()
            assert not observed
            update = await client.put(
                f"/workflows/{spec.name}",
                json={"source": source_b, "expected_hash": spec.content_hash},
            )
            assert update.status_code == 200
            assert Path(spec.path).read_text() == source_b
            semaphore.release()
            await asyncio.wait_for(tasks[0], timeout=5)
        assert observed["bytes"] == source_a.encode("utf-8")
        row = workflow_journal.get_run(body["run_id"])
        manifest = json.loads(row.manifest_json)
        snapshot = json.loads(row.spec_snapshot)
        assert (
            hashlib.sha256(observed["bytes"]).hexdigest()
            == manifest["source_hash"]
            == snapshot["content_hash"]
            == spec.content_hash
        )
        assert manifest["plan_id"] == plan_id
        assert row.state == "completed"
        assert not Path(observed["path"]).exists()
    finally:
        if semaphore.locked():
            semaphore.release()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        workflow_service.run_registry.clear()
        workflow_service._active_drives.clear()


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_non_git_approval_cannot_transfer_to_another_root(
    client, async_script_env, tmp_path, monkeypatch, endpoint
):
    from cli_agent_orchestrator.services import (
        approval_gate,
        approval_store,
        launch_guard,
        manifest_freeze,
        script_runner,
    )

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    spec = async_script_env["spec"]
    manifest = manifest_freeze.build_manifest_json(
        source_hash=spec.content_hash, inputs={}, cwd=str(a)
    )
    approved = json.loads(manifest)["plan_id"]
    monkeypatch.setattr(approval_gate, "is_workflow_approval_required", lambda: True)
    monkeypatch.setattr(
        approval_store,
        "approval_state",
        lambda plan: approval_store.APPROVED if plan == approved else approval_store.ABSENT,
    )
    monkeypatch.setattr(
        launch_guard,
        "capture",
        lambda profile_set=None, root_identity=None: {
            "profiles": {},
            "memory_enabled": False,
        },
    )

    async def drive(record, source, env, *, working_directory=None):
        return _result(state=RunState.COMPLETED)

    monkeypatch.setattr(script_runner, "_drive_frozen", drive)
    ok = client.post(
        endpoint,
        json={"name_or_path": "scr", "inputs": {}, "run_id": "root-a", "working_directory": str(a)},
    )
    assert ok.status_code == (202 if endpoint.endswith(":submit") else 200), ok.text
    row = workflow_journal.get_run("root-a")
    frozen = json.loads(row.manifest_json)
    snapshot = json.loads(row.spec_snapshot)
    refused = client.post(
        endpoint,
        json={"name_or_path": "scr", "inputs": {}, "run_id": "root-b", "working_directory": str(b)},
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["plan_id"] != approved
    assert workflow_journal.get_run("root-b") is None
    assert (
        frozen["repo_baseline"]["root"]
        == snapshot["working_directory"]
        == workflow_service.run_registry["root-a"].working_directory
        == os.path.realpath(a)
    )


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_non_git_approval_cannot_transfer_to_a_replacement_at_the_same_path(
    client, async_script_env, tmp_path, monkeypatch, endpoint
):
    """Issue #827 criterion 2, end to end through the real start paths.

    The sibling above covers the MOVE case -- a different path is a different plan because the path is
    in the baseline. This is the case that path alone cannot answer: the directory is moved away and a
    different one is put at the same path, so every value the baseline carried before this fix is
    byte-identical and the replacement inherits the approval. The run must be refused with a 403
    carrying a plan_id the operator has not approved.
    """
    from cli_agent_orchestrator.services import (
        approval_gate,
        approval_store,
        launch_guard,
        manifest_freeze,
        script_runner,
    )

    root = tmp_path / "work"
    root.mkdir()
    spec = async_script_env["spec"]
    manifest = manifest_freeze.build_manifest_json(
        source_hash=spec.content_hash, inputs={}, cwd=str(root)
    )
    approved = json.loads(manifest)["plan_id"]
    assert json.loads(manifest)["repo_baseline"]["root_identity"]["bound"] is True, (
        "fixture assumption broken: this root must be outside Git and on a filesystem with usable "
        "inodes for the replacement case to be the one under test"
    )
    monkeypatch.setattr(approval_gate, "is_workflow_approval_required", lambda: True)
    monkeypatch.setattr(
        approval_store,
        "approval_state",
        lambda plan: approval_store.APPROVED if plan == approved else approval_store.ABSENT,
    )
    monkeypatch.setattr(
        launch_guard,
        "capture",
        lambda profile_set=None, root_identity=None: {
            "profiles": {},
            "memory_enabled": False,
        },
    )

    async def drive(record, source, env, *, working_directory=None):
        return _result(state=RunState.COMPLETED)

    monkeypatch.setattr(script_runner, "_drive_frozen", drive)
    body = {"name_or_path": "scr", "inputs": {}, "working_directory": str(root)}
    ok = client.post(endpoint, json={**body, "run_id": "root-original"})
    assert ok.status_code == (202 if endpoint.endswith(":submit") else 200), ok.text

    root.rename(tmp_path / "moved-away")
    (tmp_path / "work").mkdir()

    refused = client.post(endpoint, json={**body, "run_id": "root-replacement"})
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["plan_id"] != approved
    assert workflow_journal.get_run("root-replacement") is None
    # The path really is unchanged: the refusal came from the root's identity, not from the string.
    assert json.loads(workflow_journal.get_run("root-original").manifest_json)["repo_baseline"][
        "root"
    ] == os.path.realpath(tmp_path / "work")


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
@pytest.mark.parametrize("size", [2048, 65 * 1024 * 1024], ids=["small-test-budget", "real-65MiB"])
def test_untracked_budget_503_has_no_retry_or_path(
    client, async_script_env, tmp_path, monkeypatch, endpoint, size
):
    import subprocess

    from cli_agent_orchestrator.services import approval_gate
    from cli_agent_orchestrator.utils import git_baseline

    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "--no-gpg-sign",
            "-qm",
            "init",
        ],
        cwd=root,
        check=True,
    )
    path = root / "large-untracked.bin"
    path.touch()
    os.truncate(path, size)
    if size == 2048:
        monkeypatch.setattr(git_baseline, "_UNTRACKED_HASH_BUDGET_BYTES", 1024)
    monkeypatch.setattr(approval_gate, "is_workflow_approval_required", lambda: True)
    response = client.post(
        endpoint,
        json={
            "name_or_path": "scr",
            "inputs": {},
            "run_id": "budget-refused",
            "working_directory": str(root),
        },
    )
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert set(detail) == {"kind", "plan_id", "message"}
    assert detail["kind"] == "plan_identity_unavailable" and detail["plan_id"] is None
    assert "64 MiB" in detail["message"]
    assert "gitignore" in detail["message"].lower()
    assert "Retry" not in detail["message"]
    assert str(tmp_path) not in response.text and str(path) not in response.text
    assert workflow_journal.get_run("budget-refused") is None


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
@pytest.mark.parametrize(
    "reason",
    [
        "untracked_too_large",
        "untracked_unsupported",
        "repository_unreadable",
        "git_unavailable",
        "git_timeout",
        "changed_during_snapshot",
        "internal",
        "no_recorded_identity",
        "profiles_unreadable",
    ],
)
def test_each_freeze_reason_has_fixed_path_free_503(
    client, async_script_env, tmp_path, monkeypatch, endpoint, reason
):
    from cli_agent_orchestrator.services import approval_gate, manifest_freeze

    monkeypatch.setattr(approval_gate, "is_workflow_approval_required", lambda: True)
    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: manifest_freeze.FrozenManifest(None, reason),
    )
    response = client.post(
        endpoint,
        json={
            "name_or_path": "scr",
            "inputs": {},
            "run_id": "reason-refused",
            "working_directory": str(tmp_path),
        },
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == {
        "kind": "plan_identity_unavailable",
        "plan_id": None,
        "message": approval_gate._identity_message(reason),
    }
    assert "retry-after" not in response.headers
    assert str(tmp_path) not in response.text
    assert workflow_journal.get_run("reason-refused") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read chmod 000 files")
@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_unreadable_untracked_file_is_deterministic_path_free_503(
    client, async_script_env, tmp_path, monkeypatch, endpoint
):
    import subprocess

    from cli_agent_orchestrator.services import approval_gate
    from cli_agent_orchestrator.utils import git_baseline

    root = tmp_path / "permission-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "--no-gpg-sign",
            "-qm",
            "init",
        ],
        cwd=root,
        check=True,
    )
    path = root / "unreadable-private-marker.bin"
    path.write_bytes(b"build output")
    path.chmod(0)
    monkeypatch.setattr(approval_gate, "is_workflow_approval_required", lambda: True)
    try:
        response = client.post(
            endpoint,
            json={
                "name_or_path": "scr",
                "inputs": {},
                "run_id": "permission-refused",
                "working_directory": str(root),
            },
        )
        assert response.status_code == 503, response.text
        detail = response.json()["detail"]
        assert set(detail) == {"kind", "plan_id", "message"}
        assert detail["kind"] == "plan_identity_unavailable" and detail["plan_id"] is None
        assert "Retry" not in detail["message"]
        assert "unreadable" in detail["message"]
        assert str(root) not in response.text and str(path) not in response.text
        assert git_baseline.derive_baseline(str(root))["reason"] == "untracked_unsupported"
        assert workflow_journal.get_run("permission-refused") is None
    finally:
        path.chmod(0o600)


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
@pytest.mark.parametrize(
    "value",
    ["relative/PRIVATE_ROOT_MARKER", "~PRIVATE_ROOT_MARKER", "/PRIVATE_ROOT_MARKER\x00", ""],
)
def test_working_directory_field_422_drops_input_and_context(client, endpoint, value):
    response = client.post(endpoint, json={"name_or_path": "scr", "working_directory": value})
    assert response.status_code == 422
    errors = response.json()["detail"]
    assert errors
    for error in errors:
        assert error["loc"] == ["body", "working_directory"]
        assert "input" not in error and "ctx" not in error
    assert "PRIVATE_ROOT_MARKER" not in response.text


def test_working_directory_sanitizer_leaves_other_fields_stock(client):
    invalid = {"not_a_string": True}
    response = client.post("/workflows/runs", json={"name_or_path": invalid})
    assert response.status_code == 422
    error = response.json()["detail"][0]
    assert error["loc"] == ["body", "name_or_path"]
    assert error["input"] == invalid


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_admission_guard_refuses_profile_edited_during_gate(
    client, async_script_env, monkeypatch, tmp_path, endpoint
):
    """Both starts must retain the profile state from before the gate returns."""
    from unittest.mock import AsyncMock

    from cli_agent_orchestrator.constants import TERMINALS_RUN_STEP_ROUTE
    from cli_agent_orchestrator.services import (
        agent_step,
        approval_gate,
        launch_guard,
        script_runner,
        settings_service,
    )

    settings_service.SETTINGS_FILE.write_text('{"workflow":{"require_approval":true}}')
    profile = tmp_path / "worker.md"
    profile.write_text("admitted profile")
    monkeypatch.setattr(
        launch_guard.agent_profiles, "list_agent_profiles", lambda: [{"name": "developer"}]
    )
    monkeypatch.setattr(
        launch_guard.agent_profiles, "_read_agent_profile_source", lambda name: profile.read_text()
    )
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: False)
    real_gate = approval_gate.ensure_plan_approved
    monkeypatch.setattr(
        approval_gate.approval_store,
        "approval_state",
        lambda plan: approval_gate.approval_store.APPROVED,
    )
    gates = []

    def gate_then_edit(**kwargs):
        real_gate(**kwargs)
        gates.append("approved")
        profile.write_text("edited after approval")

    monkeypatch.setattr(approval_gate, "ensure_plan_approved", gate_then_edit)

    # Admission and durable INSERT are real; stop the script drive to launch the
    # agent explicitly through the real run-step route after admission.
    async def hold_run(record, *args, **kwargs):
        return _result(state=RunState.RUNNING)

    monkeypatch.setattr(script_runner, "_drive_frozen", hold_run)
    monkeypatch.setattr(script_runner, "run_script_workflow_prepared", hold_run)
    create = AsyncMock(side_effect=ValueError("terminal creation reached"))
    monkeypatch.setattr(agent_step.terminal_service, "create_terminal", create)
    response = client.post(
        endpoint,
        json={
            "name_or_path": "scr",
            "run_id": "admission-edit",
            "working_directory": str(tmp_path),
        },
    )
    assert response.status_code == (202 if endpoint.endswith(":submit") else 200), response.text
    assert gates == ["approved"]
    assert workflow_journal.get_run("admission-edit") is not None
    response = client.post(
        TERMINALS_RUN_STEP_ROUTE,
        json={
            "provider": "kiro_cli",
            "agent": "developer",
            "prompt": "work",
            "env_vars": {"CAO_WORKFLOW_RUN_ID": "admission-edit", "CAO_WORKFLOW_GENERATION": "1"},
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["kind"] == "plan_inputs_changed"
    assert response.json()["detail"]["message"].startswith(
        "Agent profile 'developer' changed after"
    )
    create.assert_not_called()


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
@pytest.mark.parametrize("approved", [False, True])
def test_admission_capture_failure_preserves_gate_precedence(
    client, async_script_env, monkeypatch, tmp_path, endpoint, approved
):
    """An unreadable profile store refuses admission as 503 ``plan_identity_unavailable`` in BOTH arms.

    #1014 wrote this test when the profile set was outside plan identity, so an unreadable store
    only failed ``launch_guard.capture`` and the unapproved arm could still answer 403 with a plan_id to
    approve. Since plan-v2 (#827) the profile set IS part of the ``plan_id``: when it cannot be read no
    identifier exists, so there is nothing a 403 could name, and the freeze refuses first under the closed
    ``profiles_unreadable`` reason (PR #1000, P2-1). The ``approved`` axis is kept to show the answer no
    longer depends on approval state. The refusal still writes no run row and leaks no path.
    """
    from cli_agent_orchestrator.services import approval_gate, launch_guard, settings_service

    settings_service.SETTINGS_FILE.write_text('{"workflow":{"require_approval":true}}')
    monkeypatch.setattr(
        approval_gate.approval_store,
        "approval_state",
        lambda plan: (
            approval_gate.approval_store.APPROVED
            if approved
            else approval_gate.approval_store.ABSENT
        ),
    )

    def unreadable():
        raise OSError(str(tmp_path / "private-profile-path"))

    monkeypatch.setattr(launch_guard.agent_profiles, "list_agent_profiles", unreadable)
    response = client.post(
        endpoint,
        json={
            "name_or_path": "scr",
            "run_id": "capture-failed",
            "working_directory": str(tmp_path),
        },
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["kind"] == "plan_identity_unavailable"
    assert "agent profile set" in response.json()["detail"]["message"]
    assert str(tmp_path) not in response.text
    assert workflow_journal.get_run("capture-failed") is None
    assert "capture-failed" not in workflow_service.run_registry


# ---------------------------------------------------------------------------
# Reserved step call types: 501 on both run routes, before any journal row
# ---------------------------------------------------------------------------
def _reserved_call_spec(call: str) -> WorkflowSpec:
    return WorkflowSpec(
        version=2,
        name="wf",
        steps=[
            WorkflowStep(
                id="s1",
                provider="claude_code",
                agent="dev",
                prompt="go",
                call="handoff",
                next="s2",
            ),
            WorkflowStep(
                id="s2", provider="claude_code", agent="dev", prompt="go", call=call, next=None
            ),
        ],
    )


@pytest.fixture
def reserved_call_env(monkeypatch, tmp_path):
    """A real journal and the REAL engine entry, with terminals and the background drive stubbed."""
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()

    reached = {"step": 0, "prepared": 0}

    async def _no_terminal(**kwargs):
        reached["step"] += 1
        raise AssertionError("a reserved call must be refused before any step runs")

    async def _no_drive(record):
        reached["prepared"] += 1

    monkeypatch.setattr(workflow_service, "run_agent_step", _no_terminal)
    monkeypatch.setattr(workflow_service, "start_run_prepared", _no_drive)

    def _use(call: str) -> None:
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
            lambda name_or_path, scan_dir=None: _reserved_call_spec(call),
        )

    yield SimpleNamespace(use=_use, reached=reached)
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()


@pytest.mark.parametrize("route", ["/workflows/runs", "/workflows/runs:submit"])
@pytest.mark.parametrize("call", ["assign", "send_message"])
def test_a_reserved_call_is_501_before_any_journal_row(client, reserved_call_env, route, call):
    reserved_call_env.use(call)
    run_id = f"reserved-{call.replace('_', '-')}"

    resp = client.post(route, json={"name_or_path": "wf", "inputs": {}, "run_id": run_id})

    assert resp.status_code == 501, resp.text
    assert resp.json()["detail"] == (
        f"step 's2' uses call '{call}', which is reserved (not built yet)"
    )
    assert workflow_journal.get_run(run_id) is None, "no durable row for a refused run"
    assert run_id not in workflow_service.run_registry
    assert reserved_call_env.reached == {"step": 0, "prepared": 0}


@pytest.mark.parametrize("route", ["/workflows/runs", "/workflows/runs:submit"])
def test_a_handoff_call_still_reaches_the_drive(client, reserved_call_env, route, monkeypatch):
    """The guard refuses only reserved calls: an explicit handoff spec is admitted."""
    spec = WorkflowSpec(
        version=2,
        name="wf",
        steps=[
            WorkflowStep(
                id="s1",
                provider="claude_code",
                agent="dev",
                prompt="go",
                call="handoff",
                next=None,
            )
        ],
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )

    async def _fake_start(spec, inputs, run_id):
        return _result()

    monkeypatch.setattr(workflow_service, "start_run", _fake_start)

    resp = client.post(route, json={"name_or_path": "wf", "inputs": {}, "run_id": "handoff-ok"})

    assert resp.status_code in (200, 202), resp.text


# ---------------------------------------------------------------------------
# Reserved step fields (the loop fields): 501 on both run routes and on resume,
# before anything runs. ``when`` is not reserved: a spec that uses it is admitted.
# ---------------------------------------------------------------------------
_LOOP_FIELDS = {"until": "done", "max_iterations": 3, "on_stall": "halt", "on_no_progress": "halt"}


def _loop_spec() -> WorkflowSpec:
    return WorkflowSpec(
        version=2,
        name="wf",
        steps=[
            WorkflowStep(id="s1", provider="claude_code", agent="dev", prompt="go", next="s2"),
            WorkflowStep(
                id="s2",
                provider="claude_code",
                agent="dev",
                prompt="go",
                next=None,
                **_LOOP_FIELDS,
            ),
        ],
    )


@pytest.mark.parametrize("route", ["/workflows/runs", "/workflows/runs:submit"])
def test_a_loop_field_is_501_before_any_journal_row(client, reserved_call_env, route, monkeypatch):
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: _loop_spec(),
    )
    run_id = "reserved-loop"

    resp = client.post(route, json={"name_or_path": "wf", "inputs": {}, "run_id": run_id})

    assert resp.status_code == 501, resp.text
    assert resp.json()["detail"] == "step 's2' uses 'until', which is reserved (not built yet)"
    assert workflow_journal.get_run(run_id) is None, "no durable row for a refused run"
    assert run_id not in workflow_service.run_registry
    assert reserved_call_env.reached == {"step": 0, "prepared": 0}


def test_resume_of_a_snapshot_with_a_loop_field_is_501(client, reserved_call_env):
    """A run journaled before the refusal existed can carry a loop field."""
    workflow_journal.insert_run_with_steps(
        "old-loop",
        "wf",
        _loop_spec().model_dump_json(),
        "{}",
        RunState.FAILED.value,
        "2026-11-01T00:00:00Z",
        [("s1", StepState.COMPLETED.value), ("s2", StepState.FAILED.value)],
        "2026-11-01T00:00:01Z",
    )

    resp = client.post("/workflows/runs/old-loop/resume")

    assert resp.status_code == 501, resp.text
    assert resp.json()["detail"] == "step 's2' uses 'until', which is reserved (not built yet)"
    assert workflow_journal.get_run("old-loop").state == RunState.FAILED.value
    assert reserved_call_env.reached == {"step": 0, "prepared": 0}


@pytest.mark.parametrize("route", ["/workflows/runs", "/workflows/runs:submit"])
def test_a_spec_that_uses_when_is_admitted(client, reserved_call_env, route, monkeypatch):
    spec = WorkflowSpec(
        version=2,
        name="wf",
        steps=[
            WorkflowStep(
                id="check",
                provider="claude_code",
                agent="dev",
                prompt="go",
                output_schema={
                    "type": "object",
                    "properties": {"verdict": {"type": "string"}},
                    "required": ["verdict"],
                },
                next="report",
            ),
            WorkflowStep(
                id="report",
                provider="claude_code",
                agent="dev",
                prompt="go",
                when="steps.check.output.verdict == 'pass'",
                next=None,
            ),
        ],
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_spec_service.get_workflow",
        lambda name_or_path, scan_dir=None: spec,
    )

    async def _fake_start(spec, inputs, run_id):
        return _result()

    monkeypatch.setattr(workflow_service, "start_run", _fake_start)

    resp = client.post(route, json={"name_or_path": "wf", "inputs": {}, "run_id": "when-ok"})

    assert resp.status_code in (200, 202), resp.text
