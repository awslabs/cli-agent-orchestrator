""":attr:`WorkflowStep.next` in the engine: where the run goes after each step.

Against a real temp journal, with a fake ``run_agent_step`` that answers per step through
the step output store, as a worker's ``workflow_return`` would (the harness of
``test_workflow_when``):

- a decision (a ``next`` case list) takes the first case whose ``when`` holds, else its
  ``else``; the steps on the path not taken settle SKIPPED with ``step.skipped`` reason
  ``not_on_path``, and the run still completes;
- an empty ``next``, written plain or as a case ``to:``, ends the run there: every step
  below is off the path, and the run completes;
- a step whose own ``when`` is false is skipped with reason ``condition_false`` but still
  passes the run on through its plain ``next``, wherever that points;
- a decision that cannot read the answer it compares (missing, ``completed_unvalidated``,
  or not matching the step's ``output_schema``) fails the DECIDING step with error kind
  ``condition`` and fails the run, with the remaining steps skipped: the engine never
  guesses a path;
- a whole-number case (``> 1``) routes on the number;
- two paths that rejoin both reach the step they join at;
- a decision whose answer was never produced, because the step was skipped, reads every
  case as false and takes its ``else``;
- resume recomputes a kept decision from its kept answer, so it takes the same path.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
from cli_agent_orchestrator.models.workflow import (
    NextCase,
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

_VERDICT = {
    "type": "object",
    "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]}},
    "required": ["verdict"],
}
_SENT = {
    "type": "object",
    "properties": {"sent": {"type": "boolean"}},
    "required": ["sent"],
}
_COUNT = {
    "type": "object",
    "properties": {"count": {"type": "integer"}},
    "required": ["count"],
}
_COUNT_AND_VERDICT = {
    "type": "object",
    "properties": {
        "count": {"type": "integer"},
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
    },
    "required": ["count", "verdict"],
}


@pytest.fixture(autouse=True)
def _journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db")
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    workflow_journal._event_migrated_paths.clear()
    ws.run_registry.clear()
    ws._active_drives.clear()
    ws.step_output_store._store.clear()
    yield
    workflow_journal._event_migrated_paths.clear()
    ws.run_registry.clear()
    ws._active_drives.clear()
    ws.step_output_store._store.clear()


def _step(sid: str, **fields: Any) -> WorkflowStep:
    fields.setdefault("retries", 0)
    fields.setdefault("prompt", f"do {sid}")
    fields.setdefault("next", None)
    return WorkflowStep(id=sid, provider="kiro_cli", agent="dev", **fields)


def _case(when: str, to: Optional[str]) -> NextCase:
    """One ``when``/``to`` case. ``to=None`` is ``to:`` written empty: it ends the run."""
    return NextCase(when=when, to=to)


def _else(target: Optional[str]) -> NextCase:
    """The closing ``else`` case. ``None`` is ``else:`` written empty: it ends the run."""
    return NextCase(**{"else": target})


def _spec(*steps: WorkflowStep, name: str = "nightly-check") -> WorkflowSpec:
    return WorkflowSpec(version=2, name=name, steps=list(steps))


class _Agent:
    """A fake ``run_agent_step``: each step answers from ``answers``, through the store.

    A step listed in ``invalid`` answers with an output that fails its schema, so the
    engine spends its one reprompt and settles it ``completed_unvalidated``. A step with
    no entry in ``answers`` answers nothing at all, which settles the same way. A step in
    ``crash`` raises ``StepExecutionError`` on every attempt.
    """

    def __init__(
        self,
        answers: Optional[Dict[str, Dict[str, Any]]] = None,
        *,
        invalid: tuple = (),
        crash: tuple = (),
    ) -> None:
        self.answers = answers or {}
        self.invalid = invalid
        self.crash = crash
        self.calls: List[str] = []
        self.prompts: Dict[str, str] = {}

    async def __call__(self, **kwargs: Any) -> AgentStepResult:
        step_id = kwargs["prompt"].split()[1]
        run_id = (kwargs.get("env_vars") or {})["CAO_WORKFLOW_RUN_ID"]
        self.calls.append(step_id)
        self.prompts[step_id] = kwargs["prompt"]
        if step_id in self.crash:
            raise StepExecutionError("the agent crashed", kind="error")
        answer = self.answers.get(step_id)
        if answer is not None:
            valid = step_id not in self.invalid
            ws.step_output_store.put(
                run_id,
                step_id,
                StepOutputRecord(
                    run_id=run_id,
                    step_id=step_id,
                    output=answer,
                    validated=valid,
                    errors=[] if valid else ["does not match the schema"],
                    state=StepState.COMPLETED if valid else StepState.COMPLETED_UNVALIDATED,
                ),
            )
        return AgentStepResult(
            terminal_id=f"{len(self.calls):08x}",
            last_message=f"done {step_id}",
            status=TerminalStatus.COMPLETED,
        )


def _states(run_id: str) -> Dict[str, str]:
    return {row.step_id: row.state for row in workflow_journal.get_steps(run_id)}


def _events(run_id: str, step_id: str) -> List[Any]:
    return [e for e in workflow_journal.read_events(run_id) if e.step_id == step_id]


def _types(run_id: str, step_id: str) -> List[str]:
    return [e.event_type for e in _events(run_id, step_id)]


def _assert_off_path(run_id: str, *step_ids: str) -> None:
    """Each named step was settled SKIPPED as ``not_on_path``, and never started."""
    for step_id in step_ids:
        assert _states(run_id)[step_id] == "skipped"
        assert _types(run_id, step_id) == ["step.skipped"]
        assert _events(run_id, step_id)[0].reason == "not_on_path"


# ---------------------------------------------------------------------------
# A decision picks a path, and the other path is off it
# ---------------------------------------------------------------------------
def _triage_spec() -> WorkflowSpec:
    """triage decides: a pass is patched, a fail is escalated. Both cases cover the enum,
    so the list needs no ``else``. Each path ends the run."""
    return _spec(
        _step(
            "triage",
            output_schema=_VERDICT,
            next=[
                _case("steps.triage.output.verdict == 'pass'", "patch"),
                _case("steps.triage.output.verdict == 'fail'", "escalate"),
            ],
        ),
        _step("patch"),
        _step("escalate"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict, taken, off_path",
    [("pass", "patch", "escalate"), ("fail", "escalate", "patch")],
)
async def test_a_decision_sends_the_run_down_the_path_its_answer_names(
    monkeypatch, verdict, taken, off_path
):
    agent = _Agent({"triage": {"verdict": verdict}})
    monkeypatch.setattr(ws, "run_agent_step", agent)
    run_id = f"run-triage-{verdict}"

    result = await ws.start_run(_triage_spec(), {}, run_id)

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["triage", taken]
    assert _states(run_id) == {"triage": "completed", taken: "completed", off_path: "skipped"}
    _assert_off_path(run_id, off_path)
    by_id = {s.id: s for s in result.steps}
    assert by_id[off_path].state == StepState.SKIPPED
    assert by_id[off_path].attempts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, taken, off_path",
    [
        ({"count": 5, "verdict": "pass"}, "fast", ("slow", "park")),
        ({"count": 0, "verdict": "pass"}, "slow", ("fast", "park")),
        ({"count": 0, "verdict": "fail"}, "park", ("fast", "slow")),
    ],
)
async def test_the_first_case_that_holds_wins_and_the_else_catches_the_rest(
    monkeypatch, answer, taken, off_path
):
    """Two cases hold for the first answer; the one written first decides."""
    spec = _spec(
        _step(
            "triage",
            output_schema=_COUNT_AND_VERDICT,
            next=[
                _case("steps.triage.output.count > 1", "fast"),
                _case("steps.triage.output.verdict == 'pass'", "slow"),
                _else("park"),
            ],
        ),
        _step("fast"),
        _step("slow"),
        _step("park"),
    )
    agent = _Agent({"triage": answer})
    monkeypatch.setattr(ws, "run_agent_step", agent)
    run_id = f"run-first-{taken}"

    result = await ws.start_run(spec, {}, run_id)

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["triage", taken]
    _assert_off_path(run_id, *off_path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "count, taken, off_path", [(5, "escalate", "archive"), (1, "archive", "escalate")]
)
async def test_a_whole_number_case_routes_on_the_number(monkeypatch, count, taken, off_path):
    """``> 1`` holds for 5 and not for 1, so the boundary value takes the ``else``."""
    spec = _spec(
        _step(
            "tally",
            output_schema=_COUNT,
            next=[_case("steps.tally.output.count > 1", "escalate"), _else("archive")],
        ),
        _step("escalate"),
        _step("archive"),
    )
    agent = _Agent({"tally": {"count": count}})
    monkeypatch.setattr(ws, "run_agent_step", agent)
    run_id = f"run-count-{count}"

    result = await ws.start_run(spec, {}, run_id)

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["tally", taken]
    _assert_off_path(run_id, off_path)


# ---------------------------------------------------------------------------
# An empty next ends the run there
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_plain_empty_next_ends_the_run_and_leaves_the_steps_below_off_the_path(
    monkeypatch,
):
    """audit ends the run, so build and ship never run even though they are below it."""
    spec = _spec(
        _step(
            "triage",
            output_schema=_VERDICT,
            next=[
                _case("steps.triage.output.verdict == 'pass'", "audit"),
                _case("steps.triage.output.verdict == 'fail'", "build"),
            ],
        ),
        _step("audit"),  # next: written empty
        _step("build", next="ship"),
        _step("ship"),
    )
    agent = _Agent({"triage": {"verdict": "pass"}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(spec, {}, "run-end-plain")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["triage", "audit"]
    assert _states("run-end-plain") == {
        "triage": "completed",
        "audit": "completed",
        "build": "skipped",
        "ship": "skipped",
    }
    _assert_off_path("run-end-plain", "build", "ship")


@pytest.mark.asyncio
async def test_a_case_whose_to_is_empty_ends_the_run_after_the_deciding_step(monkeypatch):
    agent = _Agent({"gate": {"verdict": "fail"}})
    monkeypatch.setattr(ws, "run_agent_step", agent)
    spec = _spec(
        _step(
            "gate",
            output_schema=_VERDICT,
            next=[_case("steps.gate.output.verdict == 'fail'", None), _else("build")],
        ),
        _step("build", next="ship"),
        _step("ship"),
    )

    result = await ws.start_run(spec, {}, "run-end-case")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["gate"]
    _assert_off_path("run-end-case", "build", "ship")


# ---------------------------------------------------------------------------
# A false when skips the step but still passes the run on
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_false_when_skips_the_step_and_the_run_goes_on_through_its_plain_next(monkeypatch):
    """notify's ``when`` is false, so it is skipped with reason ``condition_false``. The
    run follows its ``next`` to cleanup, over mid, which is on the path not taken."""
    spec = _spec(
        _step(
            "check",
            output_schema=_VERDICT,
            next=[
                _case("steps.check.output.verdict == 'fail'", "notify"),
                _else("mid"),
            ],
        ),
        _step("notify", when="steps.check.output.verdict == 'pass'", next="cleanup"),
        _step("mid", next="cleanup"),
        _step("cleanup"),
    )
    agent = _Agent({"check": {"verdict": "fail"}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(spec, {}, "run-guard")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check", "cleanup"]
    assert _states("run-guard") == {
        "check": "completed",
        "notify": "skipped",
        "mid": "skipped",
        "cleanup": "completed",
    }
    assert _types("run-guard", "notify") == ["step.skipped"]
    assert _events("run-guard", "notify")[0].reason == "condition_false"
    _assert_off_path("run-guard", "mid")


# ---------------------------------------------------------------------------
# A decision that cannot read its answer fails the deciding step and the run
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label, answers, invalid, calls",
    [
        ("missing", {}, (), ["triage", "triage"]),
        ("unvalidated", {"triage": {"verdict": "maybe"}}, ("triage",), ["triage", "triage"]),
    ],
)
async def test_a_decision_with_no_validated_answer_fails_the_step_and_the_run(
    monkeypatch, label, answers, invalid, calls
):
    """No answer and an answer that fails its schema both settle ``completed_unvalidated``,
    and neither can decide a path. The deciding step itself fails with error kind
    ``condition``, and the steps it would have chosen between are skipped."""
    agent = _Agent(answers, invalid=invalid)
    monkeypatch.setattr(ws, "run_agent_step", agent)
    run_id = f"run-undecided-{label}"

    result = await ws.start_run(_triage_spec(), {}, run_id)

    assert result.state == RunState.FAILED
    assert agent.calls == calls  # the answer, then the one reprompt
    assert _states(run_id) == {"triage": "failed", "patch": "skipped", "escalate": "skipped"}
    triage = workflow_journal.get_step(run_id, "triage")
    assert triage.error_kind == "condition"
    assert triage.error == (
        "step 'triage': next case 1 reads steps.triage.output.verdict, but step 'triage' "
        "has no validated answer (it settled completed_unvalidated)"
    )
    # The step ran, so it has its own history; the decision failure closes it.
    assert _types(run_id, "triage")[-1] == "step.failed"
    for off in ("patch", "escalate"):
        assert _events(run_id, off)[0].reason == "upstream_halt"


@pytest.mark.asyncio
async def test_an_answer_that_skipped_the_schema_check_cannot_decide_a_path(monkeypatch):
    """The output route checks only the schema the worker sends with its answer, and stores
    an answer sent without one as valid. The engine checks it against the step's own schema
    before a case reads it, so the decision fails rather than resting on it."""
    agent = _Agent({"triage": {"verdict": "maybe"}})  # stored as validated, as the route would
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_triage_spec(), {}, "run-unchecked")

    assert result.state == RunState.FAILED
    assert agent.calls == ["triage"]
    triage = workflow_journal.get_step("run-unchecked", "triage")
    assert (triage.state, triage.error_kind) == ("failed", "condition")
    assert triage.error == (
        "step 'triage': next case 1 reads steps.triage.output.verdict, but the answer of "
        "step 'triage' does not match its output_schema"
    )
    assert _states("run-unchecked")["patch"] == "skipped"


# ---------------------------------------------------------------------------
# Paths that rejoin
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict, taken, off_path", [("pass", "patch", "escalate"), ("fail", "escalate", "patch")]
)
async def test_both_paths_rejoin_at_the_step_they_point_to(monkeypatch, verdict, taken, off_path):
    spec = _spec(
        _step(
            "triage",
            output_schema=_VERDICT,
            next=[
                _case("steps.triage.output.verdict == 'pass'", "patch"),
                _case("steps.triage.output.verdict == 'fail'", "escalate"),
            ],
        ),
        _step("patch", next="notify"),
        _step("escalate", next="notify"),
        _step("notify"),
    )
    agent = _Agent({"triage": {"verdict": verdict}})
    monkeypatch.setattr(ws, "run_agent_step", agent)
    run_id = f"run-join-{verdict}"

    result = await ws.start_run(spec, {}, run_id)

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["triage", taken, "notify"]
    assert _states(run_id)["notify"] == "completed"
    _assert_off_path(run_id, off_path)


# ---------------------------------------------------------------------------
# A decision on another step's answer, and on an answer that was never produced
# ---------------------------------------------------------------------------
def _reads_spec() -> WorkflowSpec:
    """report runs on a pass. decide reads report's answer, in its prompt and its cases."""
    return _spec(
        _step("check", output_schema=_VERDICT, next="report"),
        _step(
            "report",
            when="steps.check.output.verdict == 'pass'",
            output_schema=_SENT,
            next="decide",
        ),
        _step(
            "decide",
            prompt="do decide with sent={{steps.report.output.sent}}",
            next=[_case("steps.report.output.sent == true", "notify"), _else("archive")],
        ),
        _step("notify"),
        _step("archive"),
    )


@pytest.mark.asyncio
async def test_a_decision_routes_on_another_steps_answer(monkeypatch):
    agent = _Agent({"check": {"verdict": "pass"}, "report": {"sent": True}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_reads_spec(), {}, "run-reads")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check", "report", "decide", "notify"]
    assert agent.prompts["decide"].startswith("do decide with sent=True")
    _assert_off_path("run-reads", "archive")


@pytest.mark.asyncio
async def test_a_decision_skipped_for_a_skipped_answer_reads_every_case_false_and_takes_the_else(
    monkeypatch,
):
    """report is skipped, so decide's prompt cannot be built and decide is skipped too. It
    still has to send the run somewhere: a case naming a skipped step is false, so the
    ``else`` is taken and the run completes."""
    agent = _Agent({"check": {"verdict": "fail"}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_reads_spec(), {}, "run-reads-skipped")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check", "archive"]
    assert _states("run-reads-skipped") == {
        "check": "completed",
        "report": "skipped",
        "decide": "skipped",
        "notify": "skipped",
        "archive": "completed",
    }
    assert _events("run-reads-skipped", "report")[0].reason == "condition_false"
    assert _events("run-reads-skipped", "decide")[0].reason == "upstream_skipped"
    _assert_off_path("run-reads-skipped", "notify")


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_resume_recomputes_a_kept_decision_and_takes_the_same_path(monkeypatch):
    """patch crashes, so the run halts and escalate is skipped by the halt. Resume keeps
    triage's answer, decides from it again, re-runs only patch, and this time escalate is
    skipped as off the path: the same path, recomputed without an agent call for triage."""
    first = _Agent({"triage": {"verdict": "pass"}}, crash=("patch",))
    monkeypatch.setattr(ws, "run_agent_step", first)
    result = await ws.start_run(_triage_spec(), {}, "run-resume")
    assert result.state == RunState.FAILED
    assert _events("run-resume", "escalate")[-1].reason == "upstream_halt"

    ws.run_registry.clear()
    second = _Agent()
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-resume")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["patch"]  # triage is kept, and its decision needs no agent
    assert _states("run-resume") == {
        "triage": "completed",
        "patch": "completed",
        "escalate": "skipped",
    }
    assert _events("run-resume", "escalate")[-1].reason == "not_on_path"


# ---------------------------------------------------------------------------
# A cancel while a deciding step runs
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_cancel_while_a_no_else_decision_runs_ends_the_run_cancelled(monkeypatch):
    """The interrupted step settles SKIPPED with no answer. Its case list has no else, so
    deciding it would find no case and fail the run. The engine never decides the next of
    a cancelled step: the run ends CANCELLED, with no ``step.failed``."""
    from cli_agent_orchestrator.services.agent_step import StepCancelledError

    async def _cancelled(**kwargs: Any) -> AgentStepResult:
        ws.cancel_run(kwargs["env_vars"]["CAO_WORKFLOW_RUN_ID"])
        await kwargs["cancel_event"].wait()
        raise StepCancelledError(terminal_id="c0ffee00")

    monkeypatch.setattr(ws, "run_agent_step", _cancelled)

    result = await ws.start_run(_triage_spec(), {}, "run-cancel-decide")

    assert result.state == RunState.CANCELLED
    by_id = {s.id: s for s in result.steps}
    assert by_id["triage"].state == StepState.SKIPPED
    assert by_id["triage"].error_kind is None
    assert "step.failed" not in _types("run-cancel-decide", "triage")
    assert _events("run-cancel-decide", "triage")[-1].reason == "cancelled"
    run_events = [e.event_type for e in workflow_journal.read_events("run-cancel-decide")]
    assert "run.failed" not in run_events
    for later in ("patch", "escalate"):
        assert _events("run-cancel-decide", later)[-1].reason == "cancelled"


# ---------------------------------------------------------------------------
# A format 1 when never ran, and still does not after the upgrade
# ---------------------------------------------------------------------------
_FORMAT_1_WITH_WHEN = {
    "name": "old-when",
    "steps": [
        {
            "id": "check",
            "provider": "kiro_cli",
            "agent": "dev",
            "prompt": "do check",
            "retries": 0,
            "output_schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
        },
        {
            "id": "notify",
            "provider": "kiro_cli",
            "agent": "dev",
            "prompt": "do notify",
            "retries": 0,
        },
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "when", ["steps.check.output.ok == false", "{{steps.check.output.ok}} is false"]
)
@pytest.mark.parametrize("source", ["file", "snapshot"])
async def test_an_upgraded_format_1_when_keeps_every_step_running(monkeypatch, when, source):
    """v2.5.5 ran notify whatever its when said. After the upgrade, from the file or from
    a run snapshot, notify still runs, and the when is listed as removed."""
    import yaml

    from cli_agent_orchestrator.models.workflow import spec_from_snapshot, validate_spec_text

    data = json.loads(json.dumps(_FORMAT_1_WITH_WHEN))
    data["steps"][1]["when"] = when
    if source == "file":
        result, spec = validate_spec_text(yaml.safe_dump(data, sort_keys=False))
        assert result.status == "upgrade_required"
        assert result.removed_keys == ["step 'notify': when"]
    else:
        spec = spec_from_snapshot(json.dumps(data))
    assert spec is not None
    agent = _Agent({"check": {"ok": True}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    run_id = f"run-old-when-{source}-{len(when)}"
    result = await ws.start_run(spec, {}, run_id)

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check", "notify"]
    assert _states(run_id) == {"check": "completed", "notify": "completed"}


@pytest.mark.asyncio
async def test_the_reprompt_sends_the_schema_once_as_json(monkeypatch):
    """The first prompt already ends with the answer instruction and the schema as JSON.
    The reprompt points back at it: no second copy, and no Python dict repr."""
    agent = _Agent()  # answers nothing, so the step is reprompted once
    seen: List[str] = []

    async def _record(**kwargs: Any) -> AgentStepResult:
        seen.append(kwargs["prompt"])
        return await agent(**kwargs)

    monkeypatch.setattr(ws, "run_agent_step", _record)
    spec = _spec(_step("check", output_schema=_VERDICT))

    await ws.start_run(spec, {}, "run-reprompt")

    assert len(seen) == 2
    first, reprompt = seen
    schema_json = json.dumps(_VERDICT, indent=2)
    assert first.count(schema_json) == 1
    assert reprompt.startswith(first + "\n\n")
    assert reprompt.count(schema_json) == 1, "the schema is sent once"
    assert "{'type'" not in reprompt, "no Python dict repr"
    tail = reprompt[len(first) :]
    assert "`workflow_return`" in tail
    assert "`output_schema`" in tail, "the correction asks for what the first block asks"


# ---------------------------------------------------------------------------
# A halt stamps the settling marker before it skips, so a cancel that lands in
# the teardown is refused (409 finishing) instead of being accepted and dropped.
# These pin the halt arms other than the plain step-failure one (which the API
# test_cancel_during_a_halt_teardown_is_refused covers).
# ---------------------------------------------------------------------------
def _gate_first_skip(monkeypatch: pytest.MonkeyPatch):
    """Park the first ``_skip_step`` off-loop and report when it is parked."""
    in_skip, release = threading.Event(), threading.Event()
    real_skip_step = ws._skip_step

    async def _gated_skip_step(record, step_id, reason):
        if not in_skip.is_set():
            in_skip.set()
            # Off-loop wait: the loop stays free for the caller, as it is for a cancel.
            await asyncio.to_thread(release.wait, 30)
        return await real_skip_step(record, step_id, reason)

    monkeypatch.setattr(ws, "_skip_step", _gated_skip_step)
    return in_skip, release


def _skipped(run_id: str):
    return [
        (e.step_id, e.reason)
        for e in workflow_journal.read_events(run_id)
        if e.event_type == "step.skipped"
    ]


@pytest.mark.asyncio
async def test_a_condition_halt_refuses_a_cancel_during_its_teardown(monkeypatch):
    """The ``when``-fail halt arm stamps ``finished_at`` before skipping.

    Without the stamp ``cancel_run`` accepts the cancel with a 200 the halt then
    discards, and the successor is skipped with reason ``cancelled``.
    """
    spec = _spec(
        _step("check", output_schema=_VERDICT, next="report"),
        _step("report", when="steps.check.output.verdict == 'pass'", next="cleanup"),
        _step("cleanup"),
    )
    agent = _Agent({"check": {"verdict": "maybe"}}, invalid=("check",))
    monkeypatch.setattr(ws, "run_agent_step", agent)
    in_skip, release = _gate_first_skip(monkeypatch)
    run_id = "run-halt-when-cancel"

    task = asyncio.create_task(ws.start_run(spec, {}, run_id))
    try:
        assert await asyncio.to_thread(in_skip.wait, 30), "the halt never skipped"
        with pytest.raises(ValueError, match="finishing"):
            ws.cancel_run(run_id)
    finally:
        release.set()
    result = await task

    assert result.state == RunState.FAILED
    assert _skipped(run_id) == [("cleanup", "upstream_halt")]


@pytest.mark.asyncio
async def test_a_decision_halt_refuses_a_cancel_during_its_teardown(monkeypatch):
    """The next-decision-fail halt arm stamps ``finished_at`` before skipping."""
    agent = _Agent({})  # triage answers nothing: it settles completed_unvalidated
    monkeypatch.setattr(ws, "run_agent_step", agent)
    in_skip, release = _gate_first_skip(monkeypatch)
    run_id = "run-halt-decision-cancel"

    task = asyncio.create_task(ws.start_run(_triage_spec(), {}, run_id))
    try:
        assert await asyncio.to_thread(in_skip.wait, 30), "the halt never skipped"
        with pytest.raises(ValueError, match="finishing"):
            ws.cancel_run(run_id)
    finally:
        release.set()
    result = await task

    assert result.state == RunState.FAILED
    assert _skipped(run_id) == [("patch", "upstream_halt"), ("escalate", "upstream_halt")]


# --- a worker that finished, and its answer could not be read -----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("on_failure", ["halt", "continue"])
async def test_an_unread_answer_fails_the_step_and_ends_the_run(monkeypatch, on_failure):
    """No second attempt: it would do the work again. A resume does, as after any failure."""
    unread, calls = OutputExtractionError("terminal abc12345: could not be read"), []
    unread.terminal_id = "abc12345"

    async def agent(**kwargs: Any) -> AgentStepResult:
        calls.append(kwargs["prompt"].split()[1])
        if calls == ["first"]:
            raise unread
        return AgentStepResult(
            terminal_id="t2", status=TerminalStatus.COMPLETED, last_message="done"
        )

    monkeypatch.setattr(ws, "run_agent_step", agent)
    spec = _spec(_step("first", retries=2, on_failure=on_failure, next="second"), _step("second"))
    run_id = f"unread-{on_failure}"
    result = await ws.start_run(spec, {}, run_id)
    halted = on_failure == "halt"
    assert calls == (["first"] if halted else ["first", "second"])
    state = RunState.FAILED if halted else RunState.COMPLETED
    assert (result.state, ws.run_registry[run_id].state) == (state, state)
    assert workflow_journal.get_run(run_id).state == state.value
    first = ws.run_registry[run_id].step_states["first"]
    assert (first.state, first.attempts) == (StepState.FAILED, 1)
    assert (first.error, first.error_kind) == (str(unread), "error")
    assert first.terminal_id == "abc12345"
    assert _types(run_id, "first")[-2:] == ["step.attempt.failed", "step.failed"]
    if halted:
        ws.run_registry.clear()
        assert (await ws.resume_from_last_completed(run_id)).state == RunState.COMPLETED
        assert calls == ["first", "first", "second"]
