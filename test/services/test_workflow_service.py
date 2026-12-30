"""Unit tests for the workflow run engine (issue #312, Bolt 3 / N5).

Covers the load-bearing algorithm from ``functional-design/business-logic-model.md``:
the two nested recovery loops (Traces A–E, §2a), determinism, input-validation
before any terminal is created, ``retries: 0``, ``_substitute`` (happy + unknown-ref
+ no-eval), cancel (boundary skip / 409 / 404), ``get_run_status`` (snapshot / 404 /
no-secret-leak), and the reserved seams raising ``NotBuiltYetError``.

``run_agent_step`` and ``step_output_store`` are mocked — no real terminals.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import List
from unittest.mock import AsyncMock, MagicMock

import pytest

from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
from cli_agent_orchestrator.models.workflow import (
    InputDecl,
    NotBuiltYetError,
    RunState,
    StepState,
    WorkflowSpec,
    WorkflowStep,
)
from cli_agent_orchestrator.models.workflow_runtime import StepOutputRecord
from cli_agent_orchestrator.services import workflow_journal
from cli_agent_orchestrator.services import workflow_service as ws
from cli_agent_orchestrator.services.agent_step import StepExecutionError

_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


def _flaky_terminal_write(monkeypatch):
    attempts = []
    original_update = workflow_journal.update_run_state

    def flaky(writer):
        def write(run_id, state, finished_at, *args):
            attempts.append(threading.get_ident())
            if len(attempts) <= 2:
                raise sqlite3.OperationalError("transient journal failure")
            return writer(run_id, state, finished_at, *args)

        return write

    monkeypatch.setattr(workflow_journal, "update_run_state", flaky(original_update))
    return attempts


@pytest.mark.asyncio
async def test_yaml_completion_retries_terminal_write(monkeypatch):
    from cli_agent_orchestrator.api.main import get_workflow_run_endpoint

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    loop_thread = threading.get_ident()
    attempts = _flaky_terminal_write(monkeypatch)

    result = await ws.start_run(_spec(), {}, "retry-yaml-complete")

    assert result.state == RunState.COMPLETED
    assert len(attempts) == 3
    assert all(thread != loop_thread for thread in attempts)
    assert workflow_journal.get_run("retry-yaml-complete").state == "completed"
    assert ws.get_run_status("retry-yaml-complete").state == RunState.COMPLETED
    assert (await get_workflow_run_endpoint("retry-yaml-complete", [])).state == "completed"


@pytest.mark.asyncio
async def test_yaml_engine_error_retries_terminal_write(monkeypatch):
    from cli_agent_orchestrator.api.main import get_workflow_run_endpoint

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    step = WorkflowStep(
        id="s1", provider="claude_code", agent="dev", prompt="{{steps.ghost.output.x}}", next=None
    )
    loop_thread = threading.get_ident()
    attempts = _flaky_terminal_write(monkeypatch)

    with pytest.raises(ws.WorkflowEngineError):
        await ws.start_run(_spec(steps=[step]), {}, "retry-yaml-error")

    assert len(attempts) == 3
    assert all(thread != loop_thread for thread in attempts)
    assert workflow_journal.get_run("retry-yaml-error").state == "failed"
    assert ws.get_run_status("retry-yaml-error").state == RunState.FAILED
    assert (await get_workflow_run_endpoint("retry-yaml-error", [])).state == "failed"


@pytest.fixture(autouse=True)
def _clean_registry(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Each test starts with an empty run registry + output store.

    ``DATABASE_FILE`` is pointed at an empty temp path so the engine's
    best-effort journal write-through (and start_run's journal dup-check)
    never touches — or reads — the developer's real database.
    """
    monkeypatch.setattr(
        "cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db", raising=True
    )
    ws.run_registry.clear()
    ws._active_drives.clear()
    ws.step_output_store._store.clear()
    yield
    ws.run_registry.clear()
    ws._active_drives.clear()
    ws.step_output_store._store.clear()


def _ok(terminal_id: str = "t1") -> AgentStepResult:
    return AgentStepResult(
        terminal_id=terminal_id, last_message="done", status=TerminalStatus.COMPLETED
    )


def _chain(steps):
    """Point each step at the one below it, and the last at nothing (YAML format 2).

    Every caller below builds a linear workflow, and this is the declaration order the
    engine walked before ``next`` existed, so the sequencing the tests assert on is
    unchanged. A step that already names a target, or carries a case list, is left alone.
    """
    for step, below in zip(steps, steps[1:]):
        if step.next is None:
            step.next = below.id
    return steps


def _spec(
    *,
    name: str = "wf",
    schema=None,
    retries=None,
    on_failure=None,
    mode: str = "sequential",
    steps=None,
) -> WorkflowSpec:
    if steps is None:
        steps = [
            WorkflowStep(
                id="s1",
                provider="claude_code",
                agent="dev",
                prompt="go",
                output_schema=schema,
                retries=retries,
                on_failure=on_failure,
                next=None,
            )
        ]
    return WorkflowSpec(version=2, name=name, mode=mode, steps=_chain(steps))


def _put_valid(run_id: str, step_id: str = "s1") -> None:
    ws.step_output_store.put(
        run_id,
        step_id,
        StepOutputRecord(
            run_id=run_id,
            step_id=step_id,
            output={"answer": "42"},
            validated=True,
            errors=[],
            state=StepState.COMPLETED,
        ),
    )


def _put_invalid(run_id: str, step_id: str = "s1") -> None:
    ws.step_output_store.put(
        run_id,
        step_id,
        StepOutputRecord(
            run_id=run_id,
            step_id=step_id,
            output={"wrong": 1},
            validated=False,
            errors=["bad"],
            state=StepState.COMPLETED_UNVALIDATED,
        ),
    )


# ---------------------------------------------------------------------------
# §2a — Worked traces of the two nested loops
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_trace_a_clean_run(monkeypatch):
    """Trace A: attempt 1 COMPLETED + validated output -> COMPLETED, attempts=1."""
    mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", mock)

    # First call records a valid output so _collect_structured_output validates.
    async def _side(*a, **kw):
        _put_valid(kw["env_vars"]["CAO_WORKFLOW_RUN_ID"], kw["env_vars"]["CAO_WORKFLOW_STEP_ID"])
        return _ok()

    mock.side_effect = _side

    res = await ws.start_run(_spec(schema=_SCHEMA), {}, "runA")
    assert res.state == RunState.COMPLETED
    assert res.steps[0].state == StepState.COMPLETED
    assert res.steps[0].attempts == 1
    assert res.steps[0].output == {"answer": "42"}
    assert mock.await_count == 1


@pytest.mark.asyncio
async def test_workflow_step_forwards_explicit_engine(monkeypatch):
    mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", mock)
    spec = _spec(
        steps=[
            WorkflowStep(
                id="s1",
                provider="kiro_cli",
                agent="dev",
                prompt="go",
                engine="kas",
                next=None,
            )
        ]
    )

    await ws.start_run(spec, {}, "engine-run")

    assert mock.await_args.kwargs["engine"] is KiroEngine.V3


@pytest.mark.asyncio
async def test_trace_b_worker_crashes_twice_then_succeeds(monkeypatch):
    """Trace B: two StepExecutionErrors, third attempt COMPLETED -> attempts=3."""
    calls = {"n": 0}

    async def _side(*a, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise StepExecutionError("boom", kind="error", terminal_id="tx")
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))

    res = await ws.start_run(_spec(), {}, "runB")  # no schema -> free-form COMPLETED
    assert res.state == RunState.COMPLETED
    assert res.steps[0].state == StepState.COMPLETED
    assert res.steps[0].attempts == 3
    # The attempt-1 failure kind is cleared when a retry settles successfully.
    assert res.steps[0].error_kind is None


@pytest.mark.asyncio
async def test_trace_c_reprompt_then_crash_consumes_attempt(monkeypatch):
    """Trace C: attempt1 COMPLETED+invalid -> reprompt RAISES -> consumes attempt;
    attempt2 COMPLETED, reprompted already -> COMPLETED_UNVALIDATED."""
    calls = {"n": 0}

    async def _side(*a, **kw):
        calls["n"] += 1
        run_id = kw["env_vars"]["CAO_WORKFLOW_RUN_ID"]
        step_id = kw["env_vars"]["CAO_WORKFLOW_STEP_ID"]
        if calls["n"] == 1:
            _put_invalid(run_id, step_id)  # primary run lands an invalid record
            return _ok()
        if calls["n"] == 2:
            raise StepExecutionError("reprompt crash", kind="error", terminal_id="tr")
        # attempt 2's primary run
        _put_invalid(run_id, step_id)
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))

    res = await ws.start_run(_spec(schema=_SCHEMA), {}, "runC")
    assert res.state == RunState.COMPLETED
    assert res.steps[0].state == StepState.COMPLETED_UNVALIDATED
    assert res.steps[0].attempts == 2  # reprompt crash consumed an attempt


@pytest.mark.asyncio
async def test_trace_d_schema_never_met(monkeypatch):
    """Trace D: COMPLETED+invalid, reprompt OK but still invalid -> UNVALIDATED,
    one attempt (the reprompt is the inner loop, not a retry)."""

    async def _side(*a, **kw):
        run_id = kw["env_vars"]["CAO_WORKFLOW_RUN_ID"]
        step_id = kw["env_vars"]["CAO_WORKFLOW_STEP_ID"]
        _put_invalid(run_id, step_id)
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))

    res = await ws.start_run(_spec(schema=_SCHEMA), {}, "runD")
    assert res.state == RunState.COMPLETED
    assert res.steps[0].state == StepState.COMPLETED_UNVALIDATED
    assert res.steps[0].attempts == 1


@pytest.mark.asyncio
async def test_trace_d_missing_after_reprompt_is_unvalidated_not_failure(monkeypatch):
    """Decision note D1: a MISSING return after the reprompt is == invalid ->
    COMPLETED_UNVALIDATED, NOT a failure (never raises through B3-BR-4)."""
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    # Never put anything into the store -> record stays missing.
    res = await ws.start_run(_spec(schema=_SCHEMA), {}, "runDm")
    assert res.state == RunState.COMPLETED
    assert res.steps[0].state == StepState.COMPLETED_UNVALIDATED
    assert res.steps[0].attempts == 1


@pytest.mark.asyncio
async def test_trace_e_all_attempts_crash_halt(monkeypatch):
    """Trace E: attempts 1..4 all crash -> FAILED; on_failure=halt -> run FAILED."""
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(side_effect=StepExecutionError("dead", kind="timeout", terminal_id="td")),
    )
    res = await ws.start_run(_spec(on_failure="halt"), {}, "runE")
    assert res.state == RunState.FAILED
    assert res.steps[0].state == StepState.FAILED
    assert res.steps[0].attempts == 4  # default 3 retries -> 4 attempts
    assert res.steps[0].error is not None


# ---------------------------------------------------------------------------
# on_failure halt / continue + _skip_remaining
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_on_failure_halt_skips_successors(monkeypatch):
    """A halted step stays FAILED; its un-run successors -> SKIPPED."""

    async def _side(*a, **kw):
        step_id = kw["env_vars"]["CAO_WORKFLOW_STEP_ID"]
        if step_id == "s1":
            raise StepExecutionError("dead", kind="error", terminal_id="t")
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))
    steps = [
        WorkflowStep(
            id="s1", provider="p", agent="g", prompt="a", on_failure="halt", retries=0, next=None
        ),
        WorkflowStep(id="s2", provider="p", agent="g", prompt="b", next=None),
    ]
    res = await ws.start_run(_spec(steps=steps), {}, "runHalt")
    assert res.state == RunState.FAILED
    states = {s.id: s.state for s in res.steps}
    assert states["s1"] == StepState.FAILED
    assert states["s2"] == StepState.SKIPPED


@pytest.mark.asyncio
async def test_on_failure_continue_run_completes(monkeypatch):
    """on_failure=continue: failed step recorded FAILED, run still COMPLETED."""

    async def _side(*a, **kw):
        step_id = kw["env_vars"]["CAO_WORKFLOW_STEP_ID"]
        if step_id == "s1":
            raise StepExecutionError("dead", kind="error", terminal_id="t")
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))
    steps = [
        WorkflowStep(
            id="s1",
            provider="p",
            agent="g",
            prompt="a",
            on_failure="continue",
            retries=0,
            next=None,
        ),
        WorkflowStep(id="s2", provider="p", agent="g", prompt="b", next=None),
    ]
    res = await ws.start_run(_spec(steps=steps), {}, "runCont")
    assert res.state == RunState.COMPLETED
    states = {s.id: s.state for s in res.steps}
    assert states["s1"] == StepState.FAILED
    assert states["s2"] == StepState.COMPLETED


@pytest.mark.asyncio
async def test_retries_zero_one_attempt(monkeypatch):
    """retries:0 -> exactly one attempt, no retry."""
    mock = AsyncMock(side_effect=StepExecutionError("x", kind="error", terminal_id="t"))
    monkeypatch.setattr(ws, "run_agent_step", mock)
    res = await ws.start_run(_spec(retries=0, on_failure="halt"), {}, "runR0")
    assert res.steps[0].attempts == 1
    assert mock.await_count == 1


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_determinism_same_spec_same_order(monkeypatch):
    """Same spec -> identical step order, repeated (B3-RD-1)."""
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    steps = [
        WorkflowStep(id="alpha", provider="p", agent="g", prompt="a", next=None),
        WorkflowStep(id="beta", provider="p", agent="g", prompt="b", next=None),
        WorkflowStep(id="gamma", provider="p", agent="g", prompt="c", next=None),
    ]
    order1 = [s.id for s in ws._topological_order(_spec(steps=steps))]
    order2 = [s.id for s in ws._topological_order(_spec(steps=steps))]
    assert order1 == order2 == ["alpha", "beta", "gamma"]


# ---------------------------------------------------------------------------
# Input validation BEFORE any terminal
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_missing_required_input_no_terminal(monkeypatch):
    from cli_agent_orchestrator.models.workflow import InputDecl

    mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", mock)
    spec = _spec()
    spec.inputs = {"topic": InputDecl(type="string", required=True)}
    with pytest.raises(ValueError, match="missing required input 'topic'"):
        await ws.start_run(spec, {}, "runMiss")
    assert mock.await_count == 0  # NO terminal created


@pytest.mark.asyncio
async def test_type_mismatch_input_no_terminal(monkeypatch):
    from cli_agent_orchestrator.models.workflow import InputDecl

    mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", mock)
    spec = _spec()
    spec.inputs = {"count": InputDecl(type="int", required=True)}
    with pytest.raises(ValueError, match="must be an int"):
        await ws.start_run(spec, {"count": "not-an-int"}, "runType")
    assert mock.await_count == 0


@pytest.mark.asyncio
async def test_unknown_input_rejected(monkeypatch):
    mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", mock)
    with pytest.raises(ValueError, match="unknown input 'bogus'"):
        await ws.start_run(_spec(), {"bogus": 1}, "runUnk")
    assert mock.await_count == 0


@pytest.mark.asyncio
async def test_mid_run_engine_error_finalizes_record_failed(monkeypatch):
    """B2: a WorkflowEngineError raised by _substitute mid-run (a bad template
    reference, raised OUTSIDE _run_step's StepExecutionError guard) must propagate
    to the boundary AND leave the registered record in a terminal FAILED state with
    finished_at set — never stranded in RUNNING (domain-entities lifecycle / RD-3)."""
    mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", mock)

    # Step prompt references an upstream step that never ran -> _substitute raises
    # WorkflowEngineError. This passes input validation (no inputs declared), so the
    # record IS registered before _run_step calls _substitute.
    step = WorkflowStep(
        id="s1",
        provider="claude_code",
        agent="dev",
        prompt="use {{steps.ghost.output.x}}",
        next=None,
    )
    with pytest.raises(ws.WorkflowEngineError, match="produced no output"):
        await ws.start_run(_spec(steps=[step]), {}, "runEngineErr")

    # The worker was never reached (the error is raised before run_agent_step).
    assert mock.await_count == 0
    # The registered record settled to a terminal FAILED state, not RUNNING.
    rec = ws.run_registry["runEngineErr"]
    assert rec.state == RunState.FAILED
    assert rec.finished_at is not None
    assert rec.current_step_id is None
    assert rec.step_states["s1"].state == StepState.FAILED


# ---------------------------------------------------------------------------
# _substitute
# ---------------------------------------------------------------------------
def _record_with(inputs=None, outputs=None) -> ws.RunRecord:
    spec = _spec()
    rec = ws.RunRecord(
        run_id="r",
        workflow_name="wf",
        spec=spec,
        inputs=inputs or {},
        step_states={"s1": ws.StepRunState(step_id="s1")},
    )
    if outputs:
        for sid, out in outputs.items():
            st = ws.StepRunState(step_id=sid)
            st.output = StepOutputRecord(
                run_id="r", step_id=sid, output=out, validated=True, state=StepState.COMPLETED
            )
            rec.step_states[sid] = st
    return rec


def test_substitute_resolves_input_and_step_output():
    rec = _record_with(inputs={"topic": "cats"}, outputs={"prior": {"summary": "purr"}})
    out = ws._substitute(
        "topic={{workflow.inputs.topic}} prior={{steps.prior.output.summary}}", rec
    )
    assert out == "topic=cats prior=purr"


def test_substitute_unknown_input_raises_engine_error():
    rec = _record_with(inputs={})
    with pytest.raises(ws.WorkflowEngineError, match="unknown input"):
        ws._substitute("{{workflow.inputs.nope}}", rec)


def test_substitute_missing_upstream_output_raises_engine_error():
    rec = _record_with()
    with pytest.raises(ws.WorkflowEngineError, match="produced no output"):
        ws._substitute("{{steps.unrun.output.field}}", rec)


def test_substitute_unsupported_reference_raises():
    rec = _record_with()
    with pytest.raises(ws.WorkflowEngineError, match="unsupported template reference"):
        ws._substitute("{{os.environ.SECRET}}", rec)


def test_substitute_no_eval_of_input_value():
    """A {...}-bearing input VALUE is substituted literally, never interpreted."""
    rec = _record_with(inputs={"x": "{evil.format} {{nested}}"})
    # The placeholder resolves to the raw value; the value's own braces are NOT
    # re-evaluated (no recursive .format / eval).
    out = ws._substitute("v={{workflow.inputs.x}}", rec)
    assert out == "v={evil.format} {{nested}}"


# ---------------------------------------------------------------------------
# cancel_run
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_at_boundary_skips_remaining(monkeypatch):
    """Cancel observed at a step boundary -> CANCELLED + remaining PENDING SKIPPED."""

    async def _side(*a, **kw):
        # Cancel the run while step s1 is "in flight" so the flag is seen at the
        # NEXT boundary.
        ws.cancel_run("runCancel")
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))
    steps = [
        WorkflowStep(id="s1", provider="p", agent="g", prompt="a", next=None),
        WorkflowStep(id="s2", provider="p", agent="g", prompt="b", next=None),
    ]
    res = await ws.start_run(_spec(steps=steps), {}, "runCancel")
    assert res.state == RunState.CANCELLED
    states = {s.id: s.state for s in res.steps}
    assert states["s1"] == StepState.COMPLETED  # in-flight step ran to completion
    assert states["s2"] == StepState.SKIPPED


def test_cancel_unknown_run_404():
    with pytest.raises(KeyError):
        ws.cancel_run("does-not-exist")


@pytest.mark.asyncio
async def test_cancel_terminal_run_conflict(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    await ws.start_run(_spec(), {}, "runDone")
    with pytest.raises(ValueError, match="already completed"):
        ws.cancel_run("runDone")


@pytest.mark.asyncio
async def test_cancel_interrupts_in_flight_wait_converges_cancelled(monkeypatch):
    """#409b: a run blocked inside an in-flight (hung) step wait converges to
    CANCELLED when cancelled — not observed only at the next boundary.

    The mocked run_agent_step blocks on the run's cancel_event exactly as the
    real _wait_for_completion does, then raises StepCancelledError. The engine
    must settle the run CANCELLED (not FAILED, not COMPLETED) and NOT consume the
    retry budget (attempts stays 1)."""
    from cli_agent_orchestrator.services.agent_step import StepCancelledError

    async def _hang_until_cancelled(*a, **kw):
        run_id = kw["env_vars"]["CAO_WORKFLOW_RUN_ID"]
        cancel_event = kw["cancel_event"]
        # Fire the cancel from "outside" once the step is in-flight, then honor it
        # exactly as the real substrate would (interrupt the wait, raise).
        ws.cancel_run(run_id)
        await cancel_event.wait()
        raise StepCancelledError(terminal_id="term-hung")

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_hang_until_cancelled))
    steps = [
        WorkflowStep(id="s1", provider="p", agent="g", prompt="a", retries=3, next=None),
        WorkflowStep(id="s2", provider="p", agent="g", prompt="b", next=None),
    ]
    res = await ws.start_run(_spec(steps=steps), {}, "runHang")

    assert res.state == RunState.CANCELLED
    states = {s.id: s.state for s in res.steps}
    # Interrupted step is SKIPPED (not FAILED, not stuck RUNNING) and its retry
    # budget was NOT consumed — a cancel is not a run-failure.
    assert states["s1"] == StepState.SKIPPED
    assert states["s2"] == StepState.SKIPPED
    assert res.steps[0].attempts == 1


@pytest.mark.asyncio
async def test_cancel_clears_a_prior_retry_error_kind(monkeypatch):
    """Cancellation settles SKIPPED and must not retain the failed attempt's kind."""
    from cli_agent_orchestrator.services.agent_step import StepCancelledError

    calls = {"n": 0}

    async def _side(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise StepExecutionError("provider refused", kind="provider_error", terminal_id="tp")
        ws.cancel_run(kwargs["env_vars"]["CAO_WORKFLOW_RUN_ID"])
        await kwargs["cancel_event"].wait()
        raise StepCancelledError(terminal_id="tc")

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))
    res = await ws.start_run(
        _spec(steps=[WorkflowStep(id="s1", provider="p", agent="g", prompt="a", next=None)]),
        {},
        "runCancelKind",
    )

    assert res.state == RunState.CANCELLED
    assert res.steps[0].state == StepState.SKIPPED
    assert res.steps[0].attempts == 2
    assert res.steps[0].error_kind is None


@pytest.mark.asyncio
async def test_cancel_sets_event_on_record(monkeypatch):
    """cancel_run fires the record's cancel_event (the interrupt seam) in addition
    to flagging cancelled — so an in-flight wait can observe it immediately."""

    async def _side(*a, **kw):
        run_id = kw["env_vars"]["CAO_WORKFLOW_RUN_ID"]
        rec = ws.run_registry[run_id]
        assert not rec.cancel_event.is_set()
        ws.cancel_run(run_id)
        assert rec.cancelled is True
        assert rec.cancel_event.is_set()  # the interrupt seam fired
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))
    res = await ws.start_run(_spec(), {}, "runEvt")
    assert res.state == RunState.CANCELLED


@pytest.mark.asyncio
async def test_double_cancel_is_idempotent(monkeypatch):
    """Cancelling twice while a step is in flight must not raise (setting an
    already-set Event is a no-op) and still converges CANCELLED."""

    async def _side(*a, **kw):
        run_id = kw["env_vars"]["CAO_WORKFLOW_RUN_ID"]
        ws.cancel_run(run_id)
        ws.cancel_run(run_id)  # second cancel — must be a no-op, never raise
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))
    steps = [
        WorkflowStep(id="s1", provider="p", agent="g", prompt="a", next=None),
        WorkflowStep(id="s2", provider="p", agent="g", prompt="b", next=None),
    ]
    res = await ws.start_run(_spec(steps=steps), {}, "runDbl")
    assert res.state == RunState.CANCELLED


# ---------------------------------------------------------------------------
# get_run_status
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_run_status_snapshot_shape(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    await ws.start_run(_spec(), {}, "runStat")
    status = ws.get_run_status("runStat")
    assert status.run_id == "runStat"
    assert status.state == RunState.COMPLETED
    assert [s.id for s in status.steps] == ["s1"]
    assert status.steps[0].state == StepState.COMPLETED


def test_get_run_status_unknown_404():
    with pytest.raises(KeyError):
        ws.get_run_status("nope")


@pytest.mark.asyncio
async def test_get_run_status_carries_no_output_or_prompt(monkeypatch):
    """B3-SD-3: the snapshot DTO carries no per-step output/prompt fields."""

    async def _side(*a, **kw):
        _put_valid("runLeak", "s1")
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))
    await ws.start_run(_spec(schema=_SCHEMA), {}, "runLeak")
    status = ws.get_run_status("runLeak")
    step_fields = set(status.steps[0].model_dump().keys())
    assert step_fields == {"id", "state", "attempts"}
    assert "output" not in status.model_dump()


# ---------------------------------------------------------------------------
# Reserved seams
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_reserved_mode_raises_not_built_yet(monkeypatch):
    """A mode: parallel spec -> NotBuiltYetError, NOT a silent sequential run."""
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    spec = _spec(mode="parallel")
    with pytest.raises(NotBuiltYetError):
        await ws.start_run(spec, {}, "runPar")


@pytest.mark.asyncio
async def test_reserved_loop_mode_raises(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    spec = _spec(mode="loop")
    with pytest.raises(NotBuiltYetError):
        await ws.start_run(spec, {}, "runLoop")


def test_reserved_seam_methods_raise():
    # ``resume_from_last_completed`` is NO LONGER reserved as of Bolt 4 / N6 — it is
    # un-reserved here and exercised by test_workflow_journal_resume.py. The
    # remaining parallel/loop/guard seams stay reserved (N7/N8).
    with pytest.raises(NotBuiltYetError):
        ws._run_parallel(None, None)
    with pytest.raises(NotBuiltYetError):
        ws._run_loop(None, None)
    with pytest.raises(NotBuiltYetError):
        ws._eval_on_stall(None, None)
    with pytest.raises(NotBuiltYetError):
        ws._eval_on_no_progress(None, None, None)


@pytest.mark.asyncio
async def test_duplicate_run_id_conflict(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    await ws.start_run(_spec(), {}, "dup")
    with pytest.raises(KeyError, match="already exists"):
        await ws.start_run(_spec(), {}, "dup")


@pytest.mark.asyncio
async def test_bad_run_id_rejected(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    with pytest.raises(ValueError):
        await ws.start_run(_spec(), {}, "../escape")


# ---------------------------------------------------------------------------
# Unit A — _validate_inputs generalized over both spec tiers (ADR-1, BR-A8)
# ---------------------------------------------------------------------------
class _FakeScriptSpecInputs:
    """Minimal duck-typed spec exposing only ``.inputs`` (the Protocol surface)."""

    def __init__(self, inputs):
        self.inputs = inputs


def test_validate_inputs_scriptspec_fills_defaults_and_types():
    from cli_agent_orchestrator.models.workflow import InputDecl

    spec = _FakeScriptSpecInputs(
        {
            "topic": InputDecl(type="string", required=True),
            "count": InputDecl(type="int", default=5),
        }
    )
    resolved = ws._validate_inputs(spec, {"topic": "birds"})
    # Default filled for the omitted, non-required input; provided value kept.
    assert resolved == {"topic": "birds", "count": 5}


def test_validate_inputs_scriptspec_rejects_undeclared():
    from cli_agent_orchestrator.models.workflow import InputDecl

    spec = _FakeScriptSpecInputs({"topic": InputDecl(type="string")})
    with pytest.raises(ValueError, match="unknown input 'bogus'"):
        ws._validate_inputs(spec, {"topic": "x", "bogus": 1})


def test_validate_inputs_scriptspec_type_mismatch_rejected():
    from cli_agent_orchestrator.models.workflow import InputDecl

    spec = _FakeScriptSpecInputs({"count": InputDecl(type="int", required=True)})
    with pytest.raises(ValueError, match="must be an int"):
        ws._validate_inputs(spec, {"count": "not-an-int"})


@pytest.mark.parametrize(
    "type_, text, expected",
    [
        ("int", "7", 7),
        ("int", "-3", -3),
        ("int", "+5", 5),
        ("int", " 5 ", 5),
        ("bool", "true", True),
        ("bool", "false", False),
        ("bool", "True", True),
        ("bool", " FALSE ", False),
        ("string", " 02139 ", " 02139 "),
        ("string", "True", "True"),
    ],
)
def test_validate_inputs_converts_strings_by_declared_type(type_, text, expected):
    from cli_agent_orchestrator.models.workflow import InputDecl

    spec = _FakeScriptSpecInputs({"v": InputDecl(type=type_, required=True)})
    got = ws._validate_inputs(spec, {"v": text})["v"]
    assert got == expected
    assert type(got) is type(expected)


@pytest.mark.parametrize(
    "type_, text",
    [
        ("int", "3.5"),
        ("int", "1_000"),
        ("int", ""),
        ("int", "true"),
        ("bool", "yes"),
        ("bool", "1"),
    ],
)
def test_validate_inputs_rejects_other_strings(type_, text):
    from cli_agent_orchestrator.models.workflow import InputDecl

    spec = _FakeScriptSpecInputs({"v": InputDecl(type=type_, required=True)})
    with pytest.raises(ValueError, match=f"must be an? {type_}"):
        ws._validate_inputs(spec, {"v": text})


def test_validate_inputs_scriptspec_missing_required_rejected():
    from cli_agent_orchestrator.models.workflow import InputDecl

    spec = _FakeScriptSpecInputs({"topic": InputDecl(type="string", required=True)})
    with pytest.raises(ValueError, match="missing required input 'topic'"):
        ws._validate_inputs(spec, {})


def test_validate_inputs_yaml_behavior_unchanged_regression():
    """BR-A8/REL-A4: generalizing the signature must not change WorkflowSpec
    (YAML) validation — a real WorkflowSpec resolves exactly as before."""
    from cli_agent_orchestrator.models.workflow import InputDecl

    spec = _spec()
    spec.inputs = {
        "topic": InputDecl(type="string", required=True),
        "count": InputDecl(type="int", default=7),
        "flag": InputDecl(type="bool", default=True),
    }
    resolved = ws._validate_inputs(spec, {"topic": "t"})
    assert resolved == {"topic": "t", "count": 7, "flag": True}
    # And the same rejection semantics hold for the YAML tier.
    with pytest.raises(ValueError, match="unknown input"):
        ws._validate_inputs(spec, {"topic": "t", "extra": 1})


# ---------------------------------------------------------------------------
# U2 (issue #505) — start_run_prepared: the drive-only YAML async entry (ADR-3)
# ---------------------------------------------------------------------------
def _prepared_record(run_id: str, spec=None) -> "ws.RunRecord":
    """Build a RunRecord exactly as the async submit handler (C1) does at step 6."""
    spec = spec or _spec()
    return ws.RunRecord(
        run_id=run_id,
        workflow_name=spec.name,
        spec=spec,
        inputs={},
        state=RunState.RUNNING,
        current_step_id=None,
        cancelled=False,
        step_states={step.id: ws.StepRunState(step_id=step.id) for step in spec.steps},
        started_at=ws._now(),
    )


@pytest.mark.asyncio
async def test_start_run_prepared_drives_to_terminal(monkeypatch):
    """CR-2/FR-2.6: the prepared entry drives an already-registered record to a
    terminal state via the SAME shared drive loop as a blocking run."""

    async def _side(*a, **kw):
        _put_valid(kw["env_vars"]["CAO_WORKFLOW_RUN_ID"], kw["env_vars"]["CAO_WORKFLOW_STEP_ID"])
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))

    record = _prepared_record("run-prep", _spec(schema=_SCHEMA))
    # C1 registered the record BEFORE scheduling the drive; the prepared entry
    # does NOT register it.
    ws.run_registry["run-prep"] = record

    res = await ws.start_run_prepared(record)
    assert res.state == RunState.COMPLETED
    assert res.steps[0].state == StepState.COMPLETED
    # DR-2: liveness mark cleared on exit (finally discard).
    assert "run-prep" not in ws._active_drives


@pytest.mark.asyncio
async def test_start_run_prepared_does_not_readmit_or_reinsert(monkeypatch):
    """DR-1/DR-2 (the double-admission regression): the prepared entry must NOT call
    ``_check_run_id_available`` (which would 409 on the already-registered id) nor
    ``_journal_insert_run`` (which would IntegrityError on the already-journaled
    id). Contrast: re-entering blocking ``start_run`` WOULD 409 here."""

    async def _side(*a, **kw):
        _put_valid(kw["env_vars"]["CAO_WORKFLOW_RUN_ID"], kw["env_vars"]["CAO_WORKFLOW_STEP_ID"])
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))

    def _fail_admission(run_id):
        raise AssertionError("start_run_prepared must not call _check_run_id_available")

    def _fail_insert(record):
        raise AssertionError("start_run_prepared must not re-insert the run row")

    monkeypatch.setattr(ws, "_check_run_id_available", _fail_admission)
    monkeypatch.setattr(ws, "_journal_insert_run", _fail_insert)

    record = _prepared_record("run-prep-2", _spec(schema=_SCHEMA))
    ws.run_registry["run-prep-2"] = record  # already registered by C1

    res = await ws.start_run_prepared(record)
    assert res.state == RunState.COMPLETED

    # Control: restore the real admission and prove that re-entering the blocking
    # path on the same already-registered id WOULD raise KeyError (-> 409). This is
    # exactly the double-admission the prepared entry avoids by skipping the check.
    monkeypatch.undo()
    with pytest.raises(KeyError):
        ws._check_run_id_available("run-prep-2")


@pytest.mark.asyncio
async def test_start_run_prepared_marks_then_clears_active_drive(monkeypatch):
    """The run is present in ``_active_drives`` WHILE driving and absent after —
    the liveness truth the crash-remnant / resume logic relies on."""
    observed = {"live_during_drive": False}

    async def _side(*a, **kw):
        observed["live_during_drive"] = kw["env_vars"]["CAO_WORKFLOW_RUN_ID"] in ws._active_drives
        _put_valid(kw["env_vars"]["CAO_WORKFLOW_RUN_ID"], kw["env_vars"]["CAO_WORKFLOW_STEP_ID"])
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side))

    record = _prepared_record("run-prep-3", _spec(schema=_SCHEMA))
    ws.run_registry["run-prep-3"] = record
    await ws.start_run_prepared(record)
    assert observed["live_during_drive"] is True
    assert "run-prep-3" not in ws._active_drives


# ---------------------------------------------------------------------------
# U9 (issue #505): the drive's journal write-through supplies the substrate that
# ``_resolve_error_kind`` infers over on the journal-only path (JP-1). These tests
# drive a real run to a terminal FAILED/CANCELLED state, then resolve the kind from
# get_run + get_steps alone (empty-registry read) — proving the service drive and
# U9's read-surface resolver agree end to end.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_drive_failure_journals_error_that_resolver_infers_timeout(monkeypatch):
    """U9 (RP-3 / JP-1): a run whose step fails with a timeout-flavored error journals
    that error text; ``_resolve_error_kind`` over the journal rows infers 'timeout'."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind
    from cli_agent_orchestrator.services import workflow_journal

    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(
            side_effect=StepExecutionError(
                "step Timeout after 60s", kind="timeout", terminal_id="td"
            )
        ),
    )
    res = await ws.start_run(_spec(on_failure="halt", retries=0), {}, "u9-timeout")
    assert res.state == RunState.FAILED

    # Resolve from the DURABLE journal rows alone (the detached-path substrate), not
    # the live result object — the empty-registry read U9's result route performs.
    row = workflow_journal.get_run("u9-timeout")
    steps = workflow_journal.get_steps("u9-timeout")
    assert any(s.error and "Timeout" in s.error for s in steps)
    assert _resolve_error_kind(row, steps) == "timeout"


@pytest.mark.asyncio
async def test_drive_failure_journals_generic_error_resolver_infers_error(monkeypatch):
    """U9 (RP-3 / JP-1): a non-timeout step failure journals its error; the resolver
    infers the generic 'error' kind from the journal rows."""
    from cli_agent_orchestrator.api.main import _resolve_error_kind
    from cli_agent_orchestrator.services import workflow_journal

    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(
            side_effect=StepExecutionError("provider returned 500", kind="error", terminal_id="te")
        ),
    )
    res = await ws.start_run(_spec(on_failure="halt", retries=0), {}, "u9-error")
    assert res.state == RunState.FAILED

    row = workflow_journal.get_run("u9-error")
    steps = workflow_journal.get_steps("u9-error")
    assert _resolve_error_kind(row, steps) == "error"


# ---------------------------------------------------------------------------
# issue #638 — an in-band provider error is a step FAILURE, never a replayable
# COMPLETED row. The engine classifies, journals honestly, and halts.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_provider_error_step_fails_and_journals_no_replayable_output(monkeypatch):
    """The load-bearing half of #638 is what is NOT written.

    A ``completed`` journal row is what a replay-safe resume serves WITHOUT launching
    a terminal, so persisting a provider refusal as one would make the fault permanent
    and free. The row must read ``failed`` with NO output, which forces re-execution.
    """
    from cli_agent_orchestrator.services import workflow_journal

    refusal = "API Error (openai.gpt-5.6-terra): 400 Invocation of model ID is not supported."
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(
            side_effect=StepExecutionError(
                f"provider error (model_not_available) from codex: {refusal}",
                kind="provider_error",
                terminal_id="t-provider",
            )
        ),
    )

    res = await ws.start_run(_spec(retries=0, on_failure="halt"), {}, "runProviderErr")

    assert res.state == RunState.FAILED
    step = res.steps[0]
    # Criterion 5: the RESULT distinguishes a provider refusal from a worker crash
    # (``error``) and a timeout (``timeout``) without scraping text; criterion 2
    # keeps the raw provider text retrievable.
    assert (step.state, step.error_kind) == (StepState.FAILED, "provider_error")
    assert refusal in (step.error or "")

    row = workflow_journal.get_step("runProviderErr", "s1")
    assert row is not None
    assert (row.state, row.error_kind, row.output_json) == ("failed", "provider_error", None)


# ---------------------------------------------------------------------------
# issue #638 second review (fanhongy P2-2) — the provider_error failure path
# must reclaim the terminal it created, or every retry leaks a live/idle CLI.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_provider_error_retries_do_not_leak_terminals(monkeypatch):
    """Drive the REAL ``run_agent_step`` (only its terminal layer is mocked) through
    the YAML retry loop and assert every attempt's terminal is reclaimed.

    A step with default retries calls ``run_agent_step(teardown=True)`` once per
    attempt with a FRESH terminal, and the drive loop overwrites ``st.terminal_id``
    each time -- so any attempt whose terminal is not torn down becomes an
    unreferenced live CLI (fanhongy P2-2). Before the fix the created and deleted
    counts were 3 and 0; now both must be 3.
    """
    import cli_agent_orchestrator.services.agent_step as agent_step
    from cli_agent_orchestrator.services import terminal_service as ts

    refusal = (
        "API Error: 400 invalid params, messages.4.content.1.tool_use.input: "
        "Input should be a valid dictionary (2013)"
    )
    context = f"⏺ {refusal}\n❯"

    created: List[str] = []
    deleted: List[str] = []
    exited: List[str] = []

    async def _create_terminal(*args, **kwargs):
        terminal = MagicMock()
        terminal.id = f"t{len(created) + 1}"
        created.append(terminal.id)
        return terminal

    monkeypatch.setattr(ts, "create_terminal", AsyncMock(side_effect=_create_terminal))
    monkeypatch.setattr(ts, "send_input", MagicMock(return_value=True))
    monkeypatch.setattr(ts, "get_output", MagicMock(return_value=refusal))
    monkeypatch.setattr(ts, "get_output_context", MagicMock(return_value=context))
    monkeypatch.setattr(
        ts, "exit_terminal_cli", MagicMock(side_effect=lambda tid: exited.append(tid))
    )
    monkeypatch.setattr(
        ts,
        "delete_terminal",
        MagicMock(side_effect=lambda tid, registry=None, end_reason=None: deleted.append(tid)),
    )
    monkeypatch.setattr(agent_step, "wait_until_status", AsyncMock(return_value=True))
    monkeypatch.setattr(
        agent_step.status_monitor, "get_status", MagicMock(return_value=TerminalStatus.COMPLETED)
    )

    res = await ws.start_run(_spec(retries=2, on_failure="halt"), {}, "runProviderLeak")

    assert res.state == RunState.FAILED
    # retries=2 -> 3 attempts, each on its own fresh terminal.
    assert len(created) == 3
    # Every one was reclaimed (exit-then-delete), not just the last.
    assert sorted(deleted) == sorted(created)
    assert sorted(exited) == sorted(created)


@pytest.mark.asyncio
async def test_reprompt_keeps_the_rendered_attempt_prompt(monkeypatch):
    prompts = []

    async def execute(**kwargs):
        prompts.append(kwargs["prompt"])
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", execute)
    spec = _spec(schema=_SCHEMA)
    spec.inputs = {"pr_number": InputDecl(type="int", required=True)}
    spec.steps[0].prompt = "Review PR {{workflow.inputs.pr_number}}"

    result = await ws.start_run(spec, {"pr_number": 869}, "rendered-reprompt")

    assert result.steps[0].state == StepState.COMPLETED_UNVALIDATED
    assert len(prompts) == 2
    # A structured step's first prompt already asks for the answer through workflow_return.
    assert prompts[0] == "Review PR 869\n\n" + ws._answer_instruction(spec.steps[0])
    assert prompts[1].startswith(prompts[0] + "\n\n")
    assert "workflow_return" in prompts[1]
    assert "{{" not in prompts[1]


# ---------------------------------------------------------------------------
# Step params and call type (the workflow builder's step fields)
# ---------------------------------------------------------------------------
_BLOCK = "\n\nParameters for this step:\n"


def _params_step(params=None, *, step_id="s1", call=None, prompt="go", **extra) -> WorkflowStep:
    extra.setdefault("next", None)
    return WorkflowStep(
        id=step_id,
        provider="claude_code",
        agent="dev",
        prompt=prompt,
        params=params,
        call=call,
        **extra,
    )


def test_build_step_prompt_without_params_is_the_substituted_prompt():
    rec = _record_with(inputs={"topic": "cats"})
    step = _params_step(prompt="about {{workflow.inputs.topic}}")

    assert ws._build_step_prompt(step, rec) == ws._substitute(step.prompt, rec) == "about cats"


def test_build_step_prompt_with_empty_params_adds_no_block():
    rec = _record_with(inputs={"topic": "cats"})
    step = _params_step({}, prompt="about {{workflow.inputs.topic}}")

    assert ws._build_step_prompt(step, rec) == "about cats"


def test_build_step_prompt_appends_params_in_declaration_order():
    rec = _record_with(inputs={"topic": "cats"})
    step = _params_step(
        {"table-name": "example-table", "aws-profile-name": "beta"},
        prompt="Check {{workflow.inputs.topic}}.",
    )

    assert ws._build_step_prompt(step, rec) == (
        "Check cats.\n"
        "\n"
        "Parameters for this step:\n"
        "- table-name: example-table\n"
        "- aws-profile-name: beta"
    )


def test_param_values_are_literal_and_never_substituted():
    """A value that looks like a placeholder is sent as text. Substituting it would raise here."""
    rec = _record_with(inputs={"topic": "cats"})
    step = _params_step({"note": "{{workflow.inputs.missing}}"})

    assert ws._build_step_prompt(step, rec) == "go" + _BLOCK + "- note: {{workflow.inputs.missing}}"


def test_build_step_prompt_template_override_keeps_the_params_block():
    rec = _record_with(inputs={"topic": "cats"})
    step = _params_step({"k": "v"})

    assert ws._build_step_prompt(step, rec, "redo {{workflow.inputs.topic}}") == (
        "redo cats" + _BLOCK + "- k: v"
    )


def test_build_step_prompt_still_raises_for_an_unresolvable_template():
    rec = _record_with()
    with pytest.raises(ws.WorkflowEngineError):
        ws._build_step_prompt(_params_step({"k": "v"}, prompt="{{workflow.inputs.nope}}"), rec)


@pytest.mark.asyncio
async def test_a_spec_without_params_sends_the_unchanged_prompt(monkeypatch):
    prompts: List[str] = []

    async def execute(**kwargs):
        prompts.append(kwargs["prompt"])
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", execute)
    result = await ws.start_run(_spec(), {}, "no-params")

    assert result.state == RunState.COMPLETED
    assert prompts == ["go"]


@pytest.mark.asyncio
async def test_every_attempt_sends_the_params_block(monkeypatch):
    """A retry rebuilds the prompt through the same helper, so it carries the same params."""
    prompts: List[str] = []

    async def execute(**kwargs):
        prompts.append(kwargs["prompt"])
        if len(prompts) == 1:
            raise StepExecutionError("boom", kind="error", terminal_id="tx")
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", execute)
    spec = _spec(steps=[_params_step({"aws-profile-name": "beta"}, retries=1)])

    result = await ws.start_run(spec, {}, "params-retry")

    assert result.steps[0].attempts == 2
    assert prompts == ["go" + _BLOCK + "- aws-profile-name: beta"] * 2


@pytest.mark.asyncio
async def test_the_reprompt_repeats_the_params_block(monkeypatch):
    prompts: List[str] = []

    async def execute(**kwargs):
        prompts.append(kwargs["prompt"])
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", execute)
    spec = _spec(steps=[_params_step({"table-name": "t1"}, output_schema=_SCHEMA)])

    result = await ws.start_run(spec, {}, "params-reprompt")

    assert result.steps[0].state == StepState.COMPLETED_UNVALIDATED
    # The params block, then the answer instruction, on every prompt the step sends.
    first = "go" + _BLOCK + "- table-name: t1\n\n" + ws._answer_instruction(spec.steps[0])
    assert prompts[0] == first
    assert prompts[1].startswith(first + "\n\n")
    assert "workflow_return" in prompts[1]


def test_a_structured_step_prompt_ends_with_the_answer_instruction():
    """The worker is told, on its first attempt, to return the answer through
    workflow_return, with the schema as JSON. A step without a schema gets none."""
    step = WorkflowStep(
        id="s1", provider="p", agent="a", prompt="go", output_schema=_SCHEMA, next=None
    )
    rec = _record_with(inputs={})
    prompt = ws._build_step_prompt(step, rec)
    assert prompt.startswith("go\n\nWhen you finish, return your answer for this workflow step")
    assert "`workflow_return`" in prompt and "`output_schema`" in prompt
    assert prompt.endswith(json.dumps(_SCHEMA, indent=2))
    plain = WorkflowStep(id="s1", provider="p", agent="a", prompt="go", next=None)
    assert ws._build_step_prompt(plain, rec) == "go"


@pytest.mark.asyncio
async def test_handoff_and_no_call_both_run(monkeypatch):
    mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", mock)
    spec = _spec(steps=[_params_step(step_id="s1", call="handoff"), _params_step(step_id="s2")])

    result = await ws.start_run(spec, {}, "handoff-run")

    assert result.state == RunState.COMPLETED
    assert mock.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["assign", "send_message"])
async def test_a_reserved_call_is_refused_before_any_terminal_or_journal_row(monkeypatch, call):
    """Never run as a handoff (B3-BR-10), and refused before the run record exists."""
    mock = AsyncMock(return_value=_ok())
    inserted = MagicMock()
    monkeypatch.setattr(ws, "run_agent_step", mock)
    monkeypatch.setattr(ws, "_journal_insert_run", inserted)
    spec = _spec(
        steps=[_params_step(step_id="s1", call="handoff"), _params_step(step_id="s2", call=call)]
    )

    with pytest.raises(NotBuiltYetError) as excinfo:
        await ws.start_run(spec, {}, f"run-{call.replace('_', '-')}")

    assert str(excinfo.value) == f"step 's2' uses call '{call}', which is reserved (not built yet)"
    mock.assert_not_awaited()
    inserted.assert_not_called()
    assert ws.run_registry == {}
    assert ws._active_drives == set()


def test_refuse_reserved_calls_names_the_first_reserved_step():
    spec = _spec(
        steps=[
            _params_step(step_id="a"),
            _params_step(step_id="b", call="send_message"),
            _params_step(step_id="c", call="assign"),
        ]
    )
    with pytest.raises(NotBuiltYetError, match="^step 'b' uses call 'send_message'"):
        ws._refuse_reserved_calls(spec)
    ws._refuse_reserved_calls(
        _spec(steps=[_params_step(call="handoff"), _params_step(step_id="s2")])
    )
