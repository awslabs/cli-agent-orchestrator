"""Tests for single-step re-execution against a recorded run (issue #640).

Covers ``workflow_service.replay_single_step``:

- happy path: the step's prompt resolves from the journaled inputs + the recorded
  predecessor's output, and the step runs once
- the replayed step's structured output is read back from the DERIVED key, whose
  40-char prefix + ``-replay-`` + 16-hex nonce exactly fills the 64-char name cap
- each replay is INDEPENDENT, in all three senses the derived key has to deliver:
  sequentially (a later replay emitting nothing reports ``None``), CONCURRENTLY
  (two replays of the same step never read each other's output), and against a
  REAL run whose id happens to be ``<source>-replay``
- the derived slot is RELEASED after the read-back, so a replay leaves the store
  no larger than it found it
- the SOURCE run is untouched: its journal rows and its own store entry are
  byte-identical after a replay
- ``prompt_override`` replaces the TEMPLATE, and ``{{...}}`` inside the override
  still resolves against the recorded run; an empty override is rejected
- error taxonomy: unknown run / unknown step (KeyError), script tier + unresolvable
  predecessor (ValueError), corrupt snapshot (ResumeCorruptError)
- a step that fails is reported in the payload, never raised

``run_agent_step`` is mocked — no real terminals. The journal points at a temp
SQLite DB via the patched DATABASE_FILE; the two migrators create the tables in a
fixture. Runs are seeded through the journal DAL directly (not by driving the
engine), so each test states exactly the recorded state it replays against.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock

import pytest

from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
from cli_agent_orchestrator.models.workflow import (
    InputDecl,
    RunState,
    StepState,
    WorkflowSpec,
    WorkflowStep,
)
from cli_agent_orchestrator.models.workflow_runtime import StepOutputRecord
from cli_agent_orchestrator.providers.base import OutputExtractionError
from cli_agent_orchestrator.services import workflow_journal
from cli_agent_orchestrator.services import workflow_service as ws
from cli_agent_orchestrator.services.agent_step import StepExecutionError
from cli_agent_orchestrator.services.step_output_store import record_step_output

_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
_RUN_ID = "runReplay"
# The derived store key carries a per-call nonce, so no test may hard-code it: each
# one reads the key the service actually handed the step out of the mock's kwargs.
_DERIVED_KEY_RE = re.compile(rf"^{_RUN_ID}-replay-[0-9a-f]{{16}}$")


def _derived_key(step_mock: AsyncMock) -> str:
    """The ``CAO_WORKFLOW_RUN_ID`` the service handed the (mocked) step."""
    return step_mock.await_args.kwargs["env_vars"]["CAO_WORKFLOW_RUN_ID"]


@pytest.fixture(autouse=True)
def _patched_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the journal at a temp DB, create the tables, clean the registry/store."""
    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    ws.run_registry.clear()
    ws._active_drives.clear()
    ws.step_output_store._store.clear()
    yield db_path
    ws.run_registry.clear()
    ws._active_drives.clear()
    ws.step_output_store._store.clear()


def _ok(terminal_id: str = "t1") -> AgentStepResult:
    return AgentStepResult(
        terminal_id=terminal_id, last_message="done", status=TerminalStatus.COMPLETED
    )


def _spec() -> WorkflowSpec:
    """A two-step spec whose second step templates off the first step's output."""
    return WorkflowSpec(
        version=2,
        name="wf",
        mode="sequential",
        inputs={"topic": InputDecl(type="string", required=True)},
        steps=[
            WorkflowStep(
                id="s1",
                provider="claude_code",
                agent="dev",
                prompt="research {{workflow.inputs.topic}}",
                output_schema=_SCHEMA,
                next="s2",
            ),
            WorkflowStep(
                id="s2",
                provider="claude_code",
                agent="reviewer",
                prompt="write about {{steps.s1.output.answer}} for {{workflow.inputs.topic}}",
                next=None,
            ),
        ],
    )


def _seed_run(
    run_id: str = _RUN_ID,
    *,
    spec: Optional[WorkflowSpec] = None,
    spec_snapshot: Optional[str] = None,
    inputs: Optional[Dict[str, Any]] = None,
    outputs: Optional[Dict[str, Dict[str, Any]]] = None,
    tier: str = "yaml",
) -> None:
    """Journal a finished run: spec snapshot, resolved inputs, one row per step.

    ``spec_snapshot`` overrides the serialized spec (used to seed a corrupt one).
    A step named in ``outputs`` is journaled COMPLETED with that output; every other
    step is journaled COMPLETED with no output.
    """
    spec = spec if spec is not None else _spec()
    outputs = outputs if outputs is not None else {"s1": {"answer": "42"}}
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name=spec.name,
        spec_snapshot=spec.model_dump_json() if spec_snapshot is None else spec_snapshot,
        inputs_json=json.dumps(inputs if inputs is not None else {"topic": "cats"}),
        state=RunState.COMPLETED.value,
        started_at="2026-01-01T00:00:00Z",
        tier=tier,
    )
    workflow_journal.insert_steps(
        run_id,
        [(step.id, StepState.PENDING.value) for step in spec.steps],
        "2026-01-01T00:00:00Z",
    )
    for step in spec.steps:
        out = outputs.get(step.id)
        workflow_journal.update_step(
            run_id=run_id,
            step_id=step.id,
            state=StepState.COMPLETED.value,
            attempts=1,
            updated_at="2026-01-01T00:00:01Z",
            output_json=None if out is None else json.dumps(out),
        )


def _emitting_step(output: Dict[str, Any], *, step_id: str = "s2"):
    """An AsyncMock side effect standing in for a worker that calls ``workflow_return``.

    The real worker POSTs its structured return, which lands in ``step_output_store``
    under the ``CAO_WORKFLOW_RUN_ID`` it was HANDED — so the fake reads that key out
    of its own kwargs rather than being told it. That is not just convenience now that
    the key carries a nonce: a fake writing a key the service did not choose would
    pass even if the service read back a different slot than it handed out.
    """

    async def _side_effect(*_args, **kwargs):
        run_key = kwargs["env_vars"]["CAO_WORKFLOW_RUN_ID"]
        ws.step_output_store.put(
            run_key,
            step_id,
            StepOutputRecord(
                run_id=run_key,
                step_id=step_id,
                output=output,
                validated=True,
                errors=[],
                state=StepState.COMPLETED,
            ),
        )
        return _ok()

    return _side_effect


def _journal_snapshot(run_id: str = _RUN_ID):
    """Everything the journal holds for a run, as comparable plain data."""
    row = workflow_journal.get_run(run_id)
    steps = workflow_journal.get_steps(run_id)
    return row, sorted((s.step_id, s.state, s.attempts, s.output_json) for s in steps)


# ---------------------------------------------------------------------------
# happy path
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_replay_resolves_prompt_from_journaled_predecessor(monkeypatch):
    """The replayed prompt is resolved from the RECORDED run, and the step runs once."""
    _seed_run()
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["prompt"] == "write about 42 for cats"
    assert payload["run_id"] == _RUN_ID
    assert payload["step_id"] == "s2"
    assert payload["provider"] == "claude_code"
    assert payload["agent"] == "reviewer"
    assert payload["terminal_id"] == "t1"
    assert payload["last_message"] == "done"
    assert payload["error"] is None

    assert step_mock.await_count == 1
    kwargs = step_mock.await_args.kwargs
    assert kwargs["prompt"] == "write about 42 for cats"
    assert kwargs["agent"] == "reviewer"
    # The step is handed the DERIVED run key, never the source run's id.
    assert set(kwargs["env_vars"]) == {"CAO_WORKFLOW_RUN_ID", "CAO_WORKFLOW_STEP_ID"}
    assert kwargs["env_vars"]["CAO_WORKFLOW_STEP_ID"] == "s2"
    derived = kwargs["env_vars"]["CAO_WORKFLOW_RUN_ID"]
    assert derived != _RUN_ID
    assert _DERIVED_KEY_RE.match(derived), derived
    # The internal key is NOT leaked to the caller: it names nothing they can act on.
    assert "replay_run_id" not in payload
    # Lineage (spawn_edges) joins the SOURCE run, not the private output key.
    assert kwargs["lineage_run_id"] == _RUN_ID


@pytest.mark.asyncio
async def test_replay_returns_the_structured_output_it_emitted(monkeypatch):
    """A schema'd replay reads its output back from the derived store key."""
    _seed_run()
    monkeypatch.setattr(
        ws, "run_agent_step", AsyncMock(side_effect=_emitting_step({"answer": "fresh"}))
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["output"] == {"answer": "fresh"}
    assert payload["validated"] is True


@pytest.mark.asyncio
async def test_replay_with_no_emitted_output_reports_none(monkeypatch):
    """A step that returns nothing structured is not an error — output is just None."""
    _seed_run()
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["output"] is None
    assert payload["validated"] is None
    assert payload["error"] is None


@pytest.mark.asyncio
async def test_a_replay_never_reports_the_previous_replays_output(monkeypatch):
    """Every replay is independent of the ones before it.

    Two mechanisms make that true and this test would pass on either alone, which is
    why the two below pin them separately: each call derives a FRESH nonced key, and
    the slot is released after the read-back. An author who edits the prompt to STOP
    emitting structured output must see ``None`` — never the earlier replay's
    leftover.
    """
    _seed_run()
    first_mock = AsyncMock(side_effect=_emitting_step({"answer": "first"}))
    monkeypatch.setattr(ws, "run_agent_step", first_mock)
    first = await ws.replay_single_step(_RUN_ID, "s2")
    assert first["output"] == {"answer": "first"}

    # Same run, same step, prompt now edited to produce no structured return.
    second_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", second_mock)
    second = await ws.replay_single_step(_RUN_ID, "s2")

    assert second["output"] is None
    assert second["validated"] is None
    # ...and the two replays did not even share a slot to go stale in.
    assert _derived_key(first_mock) != _derived_key(second_mock)


@pytest.mark.asyncio
async def test_the_derived_slot_is_released_after_the_read_back(monkeypatch):
    """A replay leaves the store exactly as large as it found it.

    The nonced key is private to one call, so an entry left behind is unreachable
    forever — it would just pin a slot and bring ``WORKFLOW_OUTPUT_STORE_MAX_ENTRIES``
    eviction closer for the live runs sharing this process-wide store.
    """
    _seed_run()
    step_mock = AsyncMock(side_effect=_emitting_step({"answer": "fresh"}))
    monkeypatch.setattr(ws, "run_agent_step", step_mock)
    before = len(ws.step_output_store)

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["output"] == {"answer": "fresh"}  # read back BEFORE the release
    assert ws.step_output_store.get(_derived_key(step_mock), "s2") is None
    assert len(ws.step_output_store) == before


@pytest.mark.asyncio
async def test_concurrent_replays_of_one_step_do_not_cross_read(monkeypatch):
    """Two replays of the SAME (run_id, step_id) each report their OWN output.

    The regression test for the review finding on PR #673. A fixed ``<prefix>-replay``
    key put both calls in one store slot, so the interleaving forced below —
    both steps in flight at once, then both emitting, then both reading — let the
    last writer's output be reported to both callers. The nonce is what makes the
    slots disjoint; ``asyncio.Event`` is what guarantees the overlap rather than
    hoping for it.
    """
    _seed_run()
    both_in_flight = asyncio.Event()
    started = 0

    async def _side_effect(*_args, **kwargs):
        nonlocal started
        run_key = kwargs["env_vars"]["CAO_WORKFLOW_RUN_ID"]
        # The override IS the prompt here, so it doubles as the caller's identity.
        mine = kwargs["prompt"]
        started += 1
        if started == 2:
            both_in_flight.set()
        await both_in_flight.wait()
        ws.step_output_store.put(
            run_key,
            "s2",
            StepOutputRecord(
                run_id=run_key,
                step_id="s2",
                output={"answer": mine},
                validated=True,
                errors=[],
                state=StepState.COMPLETED,
            ),
        )
        return _ok()

    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(side_effect=_side_effect))

    first, second = await asyncio.gather(
        ws.replay_single_step(_RUN_ID, "s2", prompt_override="A"),
        ws.replay_single_step(_RUN_ID, "s2", prompt_override="B"),
    )

    # Each caller gets back what ITS OWN step emitted, not the other's.
    assert first["prompt"] == "A" and first["output"] == {"answer": "A"}
    assert second["prompt"] == "B" and second["output"] == {"answer": "B"}
    # Both slots released, so nothing lingers from either.
    assert len(ws.step_output_store) == 0


@pytest.mark.asyncio
async def test_replay_does_not_touch_a_real_run_named_like_the_derived_key(monkeypatch):
    """A REAL run whose id is ``<source>-replay`` keeps its own store entry.

    The second half of the review finding: ``<prefix>-replay`` is itself a valid run
    id, so with a fixed derived key, replaying a step of ``foo`` deleted and then
    clobbered run ``foo-replay``'s in-memory output — a live run's data destroyed by
    an operation documented as never destructive to any run.
    """
    _seed_run()
    sibling = f"{_RUN_ID}-replay"
    ws.step_output_store.put(
        sibling,
        "s2",
        StepOutputRecord(
            run_id=sibling,
            step_id="s2",
            output={"answer": "the sibling run's own output"},
            validated=True,
            errors=[],
            state=StepState.COMPLETED,
        ),
    )
    monkeypatch.setattr(
        ws, "run_agent_step", AsyncMock(side_effect=_emitting_step({"answer": "fresh"}))
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["output"] == {"answer": "fresh"}
    survivor = ws.step_output_store.get(sibling, "s2")
    assert survivor is not None, "the sibling run's store entry was deleted"
    assert survivor.output == {"answer": "the sibling run's own output"}


@pytest.mark.asyncio
async def test_derived_replay_key_fills_the_64_char_name_cap(monkeypatch):
    """A max-length run_id truncates to 40 chars: 40 + '-replay-' (8) + 16 = 64.

    64 is WORKFLOW_NAME_RE's cap, and ``record_step_output`` re-validates the key when
    the worker emits — so an over-long key would 400 the worker's own return. The
    budget is spent on the nonce first (it carries the isolation) and on the run_id
    prefix second (it only makes the key legible in a log line).
    """
    long_run_id = "r" * 64
    _seed_run(long_run_id)
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    await ws.replay_single_step(long_run_id, "s2")

    derived = _derived_key(step_mock)
    assert len(derived) == 64
    assert re.fullmatch(r"r{40}-replay-[0-9a-f]{16}", derived), derived
    # The boundary the worker's ``workflow_return`` crosses accepts it.
    assert record_step_output(derived, "s2", {"answer": "ok"}).run_id == derived


# ---------------------------------------------------------------------------
# the source run is never mutated (the load-bearing guarantee)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_replay_does_not_mutate_the_source_run(monkeypatch):
    """Journal rows, the source store entry and the registry all survive a replay."""
    _seed_run()
    # The source run's own recorded output for s2, as the engine would have left it.
    ws.step_output_store.put(
        _RUN_ID,
        "s2",
        StepOutputRecord(
            run_id=_RUN_ID,
            step_id="s2",
            output={"answer": "original"},
            validated=True,
            errors=[],
            state=StepState.COMPLETED,
        ),
    )
    before = _journal_snapshot()
    monkeypatch.setattr(
        ws, "run_agent_step", AsyncMock(side_effect=_emitting_step({"answer": "fresh"}))
    )

    await ws.replay_single_step(_RUN_ID, "s2")

    assert _journal_snapshot() == before
    # The recorded step's own store slot is NOT overwritten by the replay's emit.
    source_record = ws.step_output_store.get(_RUN_ID, "s2")
    assert source_record is not None
    assert source_record.output == {"answer": "original"}
    # And no live run record was fabricated for the source run.
    assert _RUN_ID not in ws.run_registry
    assert _RUN_ID not in ws._active_drives


@pytest.mark.asyncio
async def test_failed_replay_does_not_mutate_the_source_run(monkeypatch):
    """A crashed replay writes no failure back onto the recorded run either."""
    _seed_run()
    before = _journal_snapshot()
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(side_effect=StepExecutionError("boom", kind="error", terminal_id="t9")),
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["error_kind"] == "error"
    assert _journal_snapshot() == before


# ---------------------------------------------------------------------------
# prompt override
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_prompt_override_replaces_the_template_and_still_resolves(monkeypatch):
    """The override wins over the snapshotted prompt; its ``{{...}}`` still resolve."""
    _seed_run()
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    payload = await ws.replay_single_step(
        _RUN_ID, "s2", prompt_override="be terse about {{steps.s1.output.answer}}"
    )

    assert payload["prompt"] == "be terse about 42"
    assert step_mock.await_args.kwargs["prompt"] == "be terse about 42"


@pytest.mark.asyncio
async def test_prompt_override_with_a_bad_reference_is_rejected_before_running(monkeypatch):
    """An override naming an unknown step fails with the reference named — no step runs."""
    _seed_run()
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    with pytest.raises(ValueError, match="nope"):
        await ws.replay_single_step(_RUN_ID, "s2", prompt_override="{{steps.nope.output.x}}")
    assert step_mock.await_count == 0


@pytest.mark.parametrize("blank", ["", " ", "\n", "  \t\n "])
@pytest.mark.asyncio
async def test_an_empty_prompt_override_is_rejected_before_running(blank, monkeypatch):
    """A blank override is a mistake, not a request to run the step with no prompt.

    ``None`` already means "use the recorded template", so an override that is present
    but empty cannot be expressing anything else — and an empty string is not ``None``,
    which is exactly how it used to reach the agent as a blank prompt. Whitespace-only
    is the same mistake with an invisible character in it (an empty ``--prompt-file``
    is usually a trailing newline).
    """
    _seed_run()
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    with pytest.raises(ValueError, match="empty"):
        await ws.replay_single_step(_RUN_ID, "s2", prompt_override=blank)
    assert step_mock.await_count == 0


# ---------------------------------------------------------------------------
# error taxonomy
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_unknown_run_raises_keyerror(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    with pytest.raises(KeyError, match="unknown run"):
        await ws.replay_single_step("noSuchRun", "s2")


@pytest.mark.asyncio
async def test_unknown_step_raises_keyerror_naming_the_step(monkeypatch):
    _seed_run()
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)
    with pytest.raises(KeyError, match="has no step 's99'"):
        await ws.replay_single_step(_RUN_ID, "s99")
    assert step_mock.await_count == 0


@pytest.mark.asyncio
async def test_script_tier_run_is_rejected(monkeypatch):
    """Script-tier runs have no spec snapshot to resolve a step from (out of scope)."""
    _seed_run(tier="script")
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    with pytest.raises(ValueError, match="script-tier"):
        await ws.replay_single_step(_RUN_ID, "s2")


@pytest.mark.asyncio
async def test_corrupt_spec_snapshot_raises_resume_corrupt(monkeypatch):
    _seed_run(spec_snapshot="{not-json")
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    with pytest.raises(ws.ResumeCorruptError, match="no usable spec snapshot"):
        await ws.replay_single_step(_RUN_ID, "s2")


@pytest.mark.asyncio
async def test_missing_predecessor_output_is_an_actionable_value_error(monkeypatch):
    """A step whose predecessor never produced output cannot be replayed — say so."""
    _seed_run(outputs={})  # s1 journaled with no output
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    with pytest.raises(ValueError) as exc:
        await ws.replay_single_step(_RUN_ID, "s2")

    message = str(exc.value)
    assert "s2" in message and "s1" in message
    assert "no output" in message
    assert step_mock.await_count == 0


@pytest.mark.asyncio
async def test_malformed_run_id_is_rejected(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))
    with pytest.raises(ValueError, match="run_id"):
        await ws.replay_single_step("../etc", "s2")


# ---------------------------------------------------------------------------
# a failed step is data, not an exception
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_step_failure_is_reported_not_raised(monkeypatch):
    _seed_run()
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(
            side_effect=StepExecutionError("timed out waiting", kind="timeout", terminal_id="t7")
        ),
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert "timed out waiting" in payload["error"]
    assert payload["error_kind"] == "timeout"
    assert payload["terminal_id"] == "t7"
    assert payload["output"] is None


# ---------------------------------------------------------------------------
# the replay-owned worker is stopped before its slot is released
#
# ``run_agent_step`` does NOT delete the terminal when it raises
# ``StepExecutionError`` — it hands the live terminal to its caller. The drive loop
# wants that (the run's registry entry, journal row and ``cao workflow cancel`` all
# still reach the worker); a replay has none of those, so for a replay it means the
# request ends and the worker does not.
# ---------------------------------------------------------------------------
@pytest.fixture
def _teardown_and_release_order(monkeypatch):
    """Record teardown + slot-release calls in the order they actually happen."""
    events: list[Any] = []

    async def _record_teardown(terminal_id, registry):
        events.append(("teardown", terminal_id, registry))

    real_delete = ws.step_output_store.delete

    def _record_delete(run_id, step_id):
        events.append(("release", run_id, step_id))
        return real_delete(run_id, step_id)

    monkeypatch.setattr(ws, "_best_effort_teardown", _record_teardown)
    monkeypatch.setattr(ws.step_output_store, "delete", _record_delete)
    return events


@pytest.mark.asyncio
async def test_a_timed_out_replay_stops_its_worker(monkeypatch, _teardown_and_release_order):
    """The failure payload is returned AND the replay-owned terminal is deleted."""
    _seed_run()
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(side_effect=StepExecutionError("timed out", kind="timeout", terminal_id="t7")),
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["error_kind"] == "timeout"
    assert payload["terminal_id"] == "t7"
    assert ("teardown", "t7", None) in _teardown_and_release_order


@pytest.mark.asyncio
async def test_the_worker_is_dead_before_the_slot_is_released(
    monkeypatch, _teardown_and_release_order
):
    """ORDER, not just presence: no window where a live worker can write a freed key.

    Releasing first is what made a late ``workflow_return`` from the still-running
    worker land in — and re-create — the private store entry.
    """
    _seed_run()
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(side_effect=StepExecutionError("timed out", kind="timeout", terminal_id="t7")),
    )

    await ws.replay_single_step(_RUN_ID, "s2")

    kinds = [event[0] for event in _teardown_and_release_order]
    assert kinds == ["teardown", "release"], kinds


@pytest.mark.asyncio
async def test_a_failure_with_no_terminal_tears_nothing_down(
    monkeypatch, _teardown_and_release_order
):
    """``terminal_id=None`` means no worker was ever handed over — nothing to stop."""
    _seed_run()
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(side_effect=StepExecutionError("never started", kind="error", terminal_id=None)),
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["error_kind"] == "error"
    assert [event[0] for event in _teardown_and_release_order] == ["release"]


@pytest.mark.asyncio
async def test_a_successful_replay_tears_nothing_down(monkeypatch, _teardown_and_release_order):
    """``run_agent_step`` already tore its own terminal down on the success path."""
    _seed_run()
    monkeypatch.setattr(ws, "run_agent_step", AsyncMock(return_value=_ok()))

    await ws.replay_single_step(_RUN_ID, "s2")

    assert [event[0] for event in _teardown_and_release_order] == ["release"]


# ---------------------------------------------------------------------------
# known terminal-layer failures are normalised into the payload
#
# ``run_agent_step`` propagates these two verbatim rather than wrapping them, so
# before this they escaped the HTTP-200 failure-as-data contract: the timeout as a
# 500, and the extraction failure as a 400 about a step that had already RUN.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_provider_init_timeout_is_reported_not_raised(monkeypatch):
    _seed_run()
    monkeypatch.setattr(
        ws, "run_agent_step", AsyncMock(side_effect=TimeoutError("provider never came up"))
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert "provider never came up" in payload["error"]
    assert payload["error_kind"] == "timeout"
    assert payload["output"] is None
    # The resolved prompt is the half of the payload the CLI promises even on failure.
    assert payload["prompt"] == "write about 42 for cats"


@pytest.mark.asyncio
async def test_output_extraction_failure_is_reported_not_raised(monkeypatch):
    """A ``ValueError`` subclass — so it used to reach the route's 400 arm."""
    _seed_run()
    monkeypatch.setattr(
        ws,
        "run_agent_step",
        AsyncMock(side_effect=OutputExtractionError("No message marker found")),
    )

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert "No message marker found" in payload["error"]
    assert payload["error_kind"] == "error"
    assert payload["prompt"] == "write about 42 for cats"


@pytest.mark.asyncio
async def test_normalisation_does_not_swallow_an_unrelated_error(monkeypatch):
    """The closed list is the point: anything else still propagates.

    A bare ``except Exception`` would have turned a programming error inside this
    function into a reported step failure, which is worse than a 500.
    """
    _seed_run()
    monkeypatch.setattr(
        ws, "run_agent_step", AsyncMock(side_effect=RuntimeError("engine bug, not a step failure"))
    )

    with pytest.raises(RuntimeError, match="engine bug"):
        await ws.replay_single_step(_RUN_ID, "s2")


@pytest.mark.asyncio
async def test_a_normalised_failure_still_releases_its_slot(monkeypatch):
    """The ``finally`` covers the new arms too — no entry pinned for the process life."""
    _seed_run()
    monkeypatch.setattr(
        ws, "run_agent_step", AsyncMock(side_effect=TimeoutError("provider never came up"))
    )

    await ws.replay_single_step(_RUN_ID, "s2")

    assert ws.step_output_store._store == {}


# ---------------------------------------------------------------------------
# Step params on replay: the same prompt builder as the drive
# ---------------------------------------------------------------------------
def _spec_with_params() -> WorkflowSpec:
    spec = _spec()
    spec.steps[1].params = {"table-name": "example-table", "aws-profile-name": "beta"}
    return spec


@pytest.mark.asyncio
async def test_replay_sends_the_params_block(monkeypatch):
    _seed_run(spec=_spec_with_params())
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    expected = (
        "write about 42 for cats\n"
        "\n"
        "Parameters for this step:\n"
        "- table-name: example-table\n"
        "- aws-profile-name: beta"
    )
    assert payload["prompt"] == expected
    assert step_mock.await_args.kwargs["prompt"] == expected


@pytest.mark.asyncio
async def test_replay_override_replaces_the_template_and_keeps_the_params(monkeypatch):
    _seed_run(spec=_spec_with_params())
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    payload = await ws.replay_single_step(
        _RUN_ID, "s2", prompt_override="redo {{steps.s1.output.answer}}"
    )

    assert payload["prompt"] == (
        "redo 42\n\nParameters for this step:\n- table-name: example-table\n- aws-profile-name: beta"
    )


@pytest.mark.asyncio
async def test_replay_of_a_step_without_params_is_unchanged(monkeypatch):
    _seed_run()
    step_mock = AsyncMock(return_value=_ok())
    monkeypatch.setattr(ws, "run_agent_step", step_mock)

    payload = await ws.replay_single_step(_RUN_ID, "s2")

    assert payload["prompt"] == "write about 42 for cats"
