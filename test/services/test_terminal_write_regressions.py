"""Terminal-state interleavings must preserve main's durable outcome."""

import asyncio
import threading
from test.services.test_script_runner import (  # noqa: F401 (autouse fixture import)
    _fail_initial_terminal_writes,
    _FakeProcess,
    _HeldPipesProcess,
    _make_record,
    _noop_sweep,
    _patched_journal,
    _seed_script_run,
)

import pytest
from fastapi import HTTPException

from cli_agent_orchestrator.api import main as api_main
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
    """The cancel fires before the bound, so the run is cancelled whichever settles last (#1659)."""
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
    _fail_initial_terminal_writes(monkeypatch)
    drive = asyncio.create_task(
        run_script_workflow_prepared(record, source="print('x')\n", env=build_env(run_id, "1", {}))
    )
    await asyncio.sleep(0.05)
    cancel = asyncio.create_task(cancel_script_run(record))
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 5), 6)
    if cancel_finishes_last:
        result = await asyncio.wait_for(drive, 5)
        with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
            await asyncio.wait_for(resume_script_run(run_id), 5)
        release.set()
        await asyncio.wait_for(cancel, 5)
    else:
        await asyncio.wait_for(sweep_entered.wait(), 5)
        # Repeating the cancel is still a no-op that succeeds, not a 409.
        assert (await api_main.cancel_workflow_run_endpoint(run_id, []))["success"]
        release.set()
        await asyncio.wait_for(cancel, 5)
        sweep_release.set()
        result = await asyncio.wait_for(drive, 5)
    _assert_settled(record, result, RunState.CANCELLED, "cancelled")
    assert workflow_journal.get_run(run_id).generation == "2"


def _assert_settled(record, result, state, kind):
    """The caller's result, the live record and the journal row all report ``state``."""
    journaled = RunState(workflow_journal.get_run(record.run_id).state)
    assert (result.state, record.state, journaled) == (state, state, state)
    assert result.kind == kind


def _start_drive(run_id):
    _seed_script_run(run_id)
    record = _make_record(run_id, process=None, generation="1")
    script_runner.run_registry[run_id] = record
    env = build_env(run_id, "1", {})
    return record, asyncio.create_task(
        run_script_workflow_prepared(record, source="print('x')\n", env=env)
    )


async def _assert_cancel_refused(record):
    with pytest.raises(HTTPException, match="409: .*finishing"):
        await asyncio.wait_for(api_main.cancel_workflow_run_endpoint(record.run_id, []), 5)
    await asyncio.wait_for(cancel_script_run(record), 5)
    assert not record.cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("end", "teardown_step"),
    [
        ("timeout", "_terminate"),
        ("timeout", "_reconcile_orphans"),
        ("timeout", "_persist_generation_best_effort"),
        ("crash", "_reconcile_orphans"),
        ("failed spawn", "_reconcile_orphans"),
    ],
)
async def test_cancel_during_teardown_cannot_change_how_the_run_ended(
    monkeypatch, end, teardown_step
):
    """Each wait between the end of a failed run and its settlement refuses a cancel (#1659)."""
    entered = asyncio.Event()
    release = asyncio.Event()
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.05)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    original = getattr(script_runner, teardown_step)

    async def paused(*args):
        if asyncio.current_task() is drive:
            entered.set()
            await release.wait()
        await original(*args)

    async def fake_exec(*args, **kwargs):
        if end == "failed spawn":
            raise FileNotFoundError("no such file: python3")
        return _FakeProcess(exit_rc=1, hang=end == "timeout")

    monkeypatch.setattr(script_runner, teardown_step, paused)
    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    _fail_initial_terminal_writes(monkeypatch)
    record, drive = _start_drive("cancel-during-teardown")
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await _assert_cancel_refused(record)
    finally:
        release.set()
    result = await asyncio.wait_for(drive, 5)
    _assert_settled(record, result, RunState.FAILED, "timeout" if end == "timeout" else "error")


@pytest.mark.asyncio
@pytest.mark.parametrize("draining", [False, True], ids=["exit-not-polled-yet", "draining"])
async def test_cancel_after_a_clean_exit_does_not_discard_the_output(monkeypatch, draining):
    """The script exited 0 before the cancel, whether or not the drive has noticed (#1659)."""
    waiting = asyncio.Event()
    noticed = asyncio.Event()
    process = _HeldPipesProcess(
        stdout=b"CAO_WORKFLOW_OUTPUT:7\n", wait_holds_for_pipes=True, exit_after=None
    )
    original = script_runner._await_exit_within_bound

    async def tracked(*args):
        waiting.set()
        await original(*args)
        noticed.set()

    async def fake_exec(*args, **kwargs):
        return process

    monkeypatch.setattr(script_runner, "_await_exit_within_bound", tracked)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.2)
    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    record, drive = _start_drive("cancel-after-exit")
    await asyncio.wait_for(waiting.wait(), 5)
    process._exit(0)  # The pipes stay open, so the drive sees this at its next poll.
    if draining:
        await asyncio.wait_for(noticed.wait(), 5)
    await _assert_cancel_refused(record)
    result = await asyncio.wait_for(drive, 5)
    assert result.output == 7
    _assert_settled(record, result, RunState.COMPLETED, None)


@pytest.mark.asyncio
async def test_cancel_before_a_failed_spawn_stays_cancelled(monkeypatch):
    """The accepted cancel came first, so the failed spawn does not overwrite it (#1659)."""
    spawning = asyncio.Event()
    fail = asyncio.Event()

    async def fake_exec(*args, **kwargs):
        spawning.set()
        await fail.wait()
        raise FileNotFoundError("no such file: python3")

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    record, drive = _start_drive("cancel-before-failed-spawn")
    await asyncio.wait_for(spawning.wait(), 5)
    assert (await api_main.cancel_workflow_run_endpoint(record.run_id, []))["success"]
    fail.set()
    result = await asyncio.wait_for(drive, 5)
    _assert_settled(record, result, RunState.CANCELLED, "cancelled")
