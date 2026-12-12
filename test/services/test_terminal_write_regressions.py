"""Terminal-state interleavings must preserve main's durable outcome."""

import asyncio
import threading
from test.services.test_script_runner import (  # noqa: F401 (autouse fixture import)
    _FakeProcess,
    _make_record,
    _noop_sweep,
    _patched_journal,
    _seed_script_run,
)

import pytest

from cli_agent_orchestrator.models.workflow_runtime import RunState
from cli_agent_orchestrator.services import script_runner, workflow_journal, workflow_service
from cli_agent_orchestrator.services.script_runner import (
    build_env,
    cancel_script_run,
    resume_script_run,
    run_script_workflow_prepared,
)
from cli_agent_orchestrator.services.workflow_service import ResumeNotAllowedError


@pytest.mark.asyncio
@pytest.mark.parametrize("prior", ["cancelled", "failed"])
async def test_lost_resume_reopen_finishes_and_refuses_second_resume(monkeypatch, prior):
    run_id = f"lost-reopen-{prior}"
    _seed_script_run(run_id, state=prior)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    spawns = []

    async def fake_exec(*args, **kwargs):
        spawns.append(1)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    original_update = workflow_journal.update_run_state

    def lost_reopen(updated_run_id, state, *args, **kwargs):
        if state == RunState.RUNNING.value:
            raise RuntimeError("database is locked")
        return original_update(updated_run_id, state, *args, **kwargs)

    monkeypatch.setattr(workflow_journal, "update_run_state", lost_reopen)
    result = await asyncio.wait_for(resume_script_run(run_id), 5)
    assert result.state == RunState.COMPLETED
    assert workflow_journal.get_run(run_id).state == "completed"
    with pytest.raises(ResumeNotAllowedError):
        await resume_script_run(run_id)
    assert len(spawns) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_finishes_last", [True, False])
async def test_deterministic_cancel_timeout_orderings_keep_live_and_durable_equal(
    monkeypatch, cancel_finishes_last
):
    """The unpaused two-settler race is a known pre-existing follow-up gap."""
    run_id = f"timeout-cancel-{cancel_finishes_last}"
    _seed_script_run(run_id)
    record = _make_record(run_id, process=None, generation="1")
    script_runner.run_registry[run_id] = record
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.3)
    entered = threading.Event()
    release = threading.Event()
    original_update = workflow_service.update_run_generation
    calls = []

    def paused_generation(updated_run_id, generation):
        calls.append(generation)
        if len(calls) == 1:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("cancel generation write not released")
        return original_update(updated_run_id, generation)

    monkeypatch.setattr(workflow_service, "update_run_generation", paused_generation)
    sweep_entered = asyncio.Event()
    sweep_release = asyncio.Event()
    drive = None

    async def sweep(*args):
        if not cancel_finishes_last and asyncio.current_task() is drive:
            sweep_entered.set()
            await sweep_release.wait()

    monkeypatch.setattr(script_runner, "_reconcile_orphans", sweep)

    async def fake_exec(*args, **kwargs):
        return _FakeProcess(exit_rc=0, hang=True)

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    drive = asyncio.create_task(
        run_script_workflow_prepared(record, source="print('x')\n", env=build_env(run_id, "1", {}))
    )
    await asyncio.sleep(0.05)
    cancel = asyncio.create_task(cancel_script_run(record))
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
    if cancel_finishes_last:
        result = await asyncio.wait_for(drive, 5)
        release.set()
        await asyncio.wait_for(cancel, 5)
    else:
        await asyncio.wait_for(sweep_entered.wait(), 5)
        release.set()
        await asyncio.wait_for(cancel, 5)
        sweep_release.set()
        result = await asyncio.wait_for(drive, 5)
    assert result.state == RunState.FAILED
    assert record.state.value == workflow_journal.get_run(run_id).state
