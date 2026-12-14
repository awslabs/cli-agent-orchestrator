"""``when:`` on a YAML step: the engine runs, skips or fails the step before it starts.

Against a real temp journal, with a fake ``run_agent_step`` that answers per step through
the step output store, as a worker's ``workflow_return`` would:

- a true condition runs the step, and a false one skips it with reason
  ``condition_false``: no ``step.started``, no agent call, and the run completes;
- a condition that names a skipped step is false, so a branch can follow a branch;
- a step whose prompt reads a skipped step's answer is skipped too, with reason
  ``upstream_skipped``, even when its own condition holds;
- a condition that names a step with no validated answer (``completed_unvalidated``,
  or ``failed`` under ``on_failure: continue``) fails the step with error kind
  ``condition`` and no attempt. Its own ``on_failure`` then halts or continues the run;
- the ``step.skipped`` event names the reason only, never the answer;
- resume makes the same decisions: a kept answer decides again. When a step failed on a
  comparison because the kept answer it reads cannot be used, the step that gave that
  answer runs again, and so does every kept step built on it;
- ``cao workflow step`` (``replay_single_step``) runs a conditional step regardless;
- a loop field is refused at start and on resume (it validates but does not run).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
from cli_agent_orchestrator.models.workflow import (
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


def _chain(*steps: WorkflowStep) -> List[WorkflowStep]:
    """Point each step at the one below it, and the last at nothing (YAML format 2).

    This is the declaration order the engine walked before ``next`` existed, so every
    test below keeps the sequencing, and the skipping, it was written against. A step
    that already carries a case list is a decision and is left alone.
    """
    for step, below in zip(steps, steps[1:]):
        if not isinstance(step.next, list):
            step.next = below.id
    return list(steps)


def _branch_spec(**report: Any) -> WorkflowSpec:
    """check answers pass or fail; report runs on pass, escalate on fail."""
    return WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=_chain(
            _step("check", output_schema=_VERDICT),
            _step("report", when="steps.check.output.verdict == 'pass'", **report),
            _step("escalate", when="steps.check.output.verdict == 'fail'"),
        ),
    )


class _Agent:
    """A fake ``run_agent_step``: each step answers from ``answers``, through the store.

    A step listed in ``invalid`` answers with an output that fails its schema, so the
    engine spends its one reprompt and settles it ``completed_unvalidated``. A step in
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


# ---------------------------------------------------------------------------
# Run or skip
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict, ran, skipped",
    [("pass", "report", "escalate"), ("fail", "escalate", "report")],
)
async def test_a_true_condition_runs_the_step_and_a_false_one_skips_it(
    monkeypatch, verdict, ran, skipped
):
    agent = _Agent({"check": {"verdict": verdict}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_branch_spec(), {}, f"run-{verdict}")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check", ran]
    assert _states(f"run-{verdict}") == {"check": "completed", ran: "completed", skipped: "skipped"}
    # The skipped step never started: one event, the skip, with its reason.
    assert _types(f"run-{verdict}", skipped) == ["step.skipped"]
    assert _events(f"run-{verdict}", skipped)[0].reason == "condition_false"
    by_id = {s.id: s for s in result.steps}
    assert by_id[skipped].state == StepState.SKIPPED
    assert by_id[skipped].attempts == 0


@pytest.mark.asyncio
async def test_not_equal_and_a_branch_after_a_branch(monkeypatch):
    """``!=`` holds when the value differs, and a step skipped by its condition reads false."""
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=_chain(
            _step("check", output_schema=_VERDICT),
            _step("report", output_schema=_SENT, when="steps.check.output.verdict != 'fail'"),
            _step("notify", when="steps.report.output.sent == true"),
            _step("archive", when="steps.report.output.sent != true"),
        ),
    )
    agent = _Agent({"check": {"verdict": "fail"}, "report": {"sent": True}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(spec, {}, "run-chain")

    # report is skipped, so both conditions on its answer are false, == and != alike.
    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check"]
    assert _states("run-chain") == {
        "check": "completed",
        "report": "skipped",
        "notify": "skipped",
        "archive": "skipped",
    }


def _reads_spec(*extra: WorkflowStep) -> WorkflowSpec:
    """report runs on pass. notify reads report's answer, and archive reads notify's."""
    return WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=_chain(
            _step("check", output_schema=_VERDICT),
            _step("report", output_schema=_SENT, when="steps.check.output.verdict == 'pass'"),
            _step(
                "notify",
                output_schema=_SENT,
                prompt="do notify with sent={{steps.report.output.sent}}",
            ),
            _step("archive", prompt="do archive with notified={{ steps.notify.output.sent }}"),
            *extra,
        ),
    )


@pytest.mark.asyncio
async def test_a_step_that_reads_a_skipped_steps_answer_is_skipped_too(monkeypatch):
    """A prompt that reads a skipped step's answer cannot be built, so its step is skipped.

    notify and archive have no ``when``. The skip follows the reads, and the run completes
    instead of stopping with an engine error.
    """
    agent = _Agent({"check": {"verdict": "fail"}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_reads_spec(), {}, "run-reads")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check"]
    assert _states("run-reads") == {
        "check": "completed",
        "report": "skipped",
        "notify": "skipped",
        "archive": "skipped",
    }
    for sid in ("notify", "archive"):
        assert _types("run-reads", sid) == ["step.skipped"]
        assert _events("run-reads", sid)[0].reason == "upstream_skipped"
    assert _events("run-reads", "report")[0].reason == "condition_false"


@pytest.mark.asyncio
async def test_a_step_that_reads_a_completed_steps_answer_runs_with_it(monkeypatch):
    agent = _Agent(
        {"check": {"verdict": "pass"}, "report": {"sent": True}, "notify": {"sent": False}}
    )
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_reads_spec(), {}, "run-reads-pass")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check", "report", "notify", "archive"]
    assert agent.prompts["notify"].startswith("do notify with sent=True")
    assert agent.prompts["archive"].startswith("do archive with notified=False")


@pytest.mark.asyncio
async def test_a_true_condition_still_skips_a_step_whose_prompt_reads_a_skipped_step(monkeypatch):
    """The condition is decided first. When it holds, the prompt still needs the answer."""
    escalate = _step(
        "escalate",
        when="steps.check.output.verdict == 'fail'",
        prompt="do escalate after report sent={{steps.report.output.sent}}",
    )
    agent = _Agent({"check": {"verdict": "fail"}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_reads_spec(escalate), {}, "run-reads-when")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check"]
    assert _events("run-reads-when", "escalate")[0].reason == "upstream_skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response, ran, skipped",
    [
        ("3 orders are STUCK in processing", "escalate", "archive"),
        ("All orders shipped.", "archive", "escalate"),
    ],
)
async def test_contains_branches_on_free_text_and_ignores_case(monkeypatch, response, ran, skipped):
    schema = {
        "type": "object",
        "properties": {"response": {"type": "string"}},
        "required": ["response"],
    }
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=_chain(
            _step("collect", output_schema=schema),
            _step("escalate", when="steps.collect.output.response contains 'stuck'"),
            _step("archive", when="steps.collect.output.response !contains 'stuck'"),
        ),
    )
    agent = _Agent({"collect": {"response": response}})
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(spec, {}, "run-contains")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["collect", ran]
    assert _states("run-contains")[skipped] == "skipped"
    assert _events("run-contains", skipped)[0].reason == "condition_false"


@pytest.mark.asyncio
async def test_the_skip_event_holds_no_answer_text(monkeypatch):
    schema = {
        "type": "object",
        "properties": {"verdict": {"type": "string"}},
        "required": ["verdict"],
    }
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=_chain(
            _step("check", output_schema=schema),
            _step("report", when="steps.check.output.verdict == 'pass'"),
        ),
    )
    monkeypatch.setattr(ws, "run_agent_step", _Agent({"check": {"verdict": "ANSWER-TEXT-7f3a"}}))

    await ws.start_run(spec, {}, "run-private")

    events = workflow_journal.read_events("run-private")
    assert [e.reason for e in events if e.event_type == "step.skipped"] == ["condition_false"]
    assert not any("ANSWER-TEXT-7f3a" in repr(e) for e in events)


# ---------------------------------------------------------------------------
# A condition that cannot be decided fails the step
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_unvalidated_answer_fails_the_conditional_step_and_halts(monkeypatch):
    agent = _Agent({"check": {"verdict": "maybe"}}, invalid=("check",))
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_branch_spec(), {}, "run-unvalidated")

    assert result.state == RunState.FAILED
    assert agent.calls == ["check", "check"]  # the answer, then the one reprompt
    assert _states("run-unvalidated") == {
        "check": "completed_unvalidated",
        "report": "failed",
        "escalate": "skipped",
    }
    report = workflow_journal.get_step("run-unvalidated", "report")
    assert report.error_kind == "condition"
    assert report.error == (
        "step 'report': when reads steps.check.output.verdict, but step 'check' has no "
        "validated answer (it settled completed_unvalidated)"
    )
    assert report.attempts == 0
    assert _types("run-unvalidated", "report") == ["step.failed"]
    assert _events("run-unvalidated", "escalate")[0].reason == "upstream_halt"


@pytest.mark.asyncio
async def test_an_answer_that_skipped_the_schema_check_still_fails_the_condition(monkeypatch):
    """The output route checks only the schema the worker sends with its answer, and
    stores an answer sent without one as valid. The engine checks it against the
    step's own schema before a condition reads it."""
    agent = _Agent({"check": {"verdict": "maybe"}})  # stored as validated, as the route would
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(_branch_spec(), {}, "run-unchecked")

    assert result.state == RunState.FAILED
    assert agent.calls == ["check"]
    report = workflow_journal.get_step("run-unchecked", "report")
    assert (report.state, report.error_kind) == ("failed", "condition")
    assert report.error == (
        "step 'report': when reads steps.check.output.verdict, but the answer of step "
        "'check' does not match its output_schema"
    )


@pytest.mark.asyncio
async def test_a_failed_named_step_fails_the_conditional_step_and_continue_goes_on(monkeypatch):
    """check fails under ``continue``. report cannot decide, fails, and continues too."""
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=_chain(
            _step("check", output_schema=_VERDICT, on_failure="continue"),
            _step("report", when="steps.check.output.verdict == 'pass'", on_failure="continue"),
            _step("cleanup"),
        ),
    )
    agent = _Agent(crash=("check",))
    monkeypatch.setattr(ws, "run_agent_step", agent)

    result = await ws.start_run(spec, {}, "run-continue")

    assert result.state == RunState.COMPLETED
    assert agent.calls == ["check", "cleanup"]
    assert _states("run-continue") == {
        "check": "failed",
        "report": "failed",
        "cleanup": "completed",
    }
    assert workflow_journal.get_step("run-continue", "report").error_kind == "condition"
    assert "it settled failed" in workflow_journal.get_step("run-continue", "report").error


# ---------------------------------------------------------------------------
# Resume and replay
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_resume_decides_again_against_the_kept_answer(monkeypatch):
    """report runs and crashes, so the run halts. Resume keeps check's answer, re-runs
    report, and skips escalate again: by its condition this time, not by the halt."""
    first = _Agent({"check": {"verdict": "pass"}}, crash=("report",))
    monkeypatch.setattr(ws, "run_agent_step", first)
    result = await ws.start_run(_branch_spec(), {}, "run-resume")
    assert result.state == RunState.FAILED
    assert _events("run-resume", "escalate")[-1].reason == "upstream_halt"

    ws.run_registry.clear()
    second = _Agent()
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-resume")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["report"]  # check is kept, escalate decided without an agent
    assert _states("run-resume") == {
        "check": "completed",
        "report": "completed",
        "escalate": "skipped",
    }
    assert _events("run-resume", "escalate")[-1].reason == "condition_false"


@pytest.mark.asyncio
async def test_resume_runs_again_a_kept_answer_a_condition_cannot_use(monkeypatch):
    """A kept answer that was never validated fails every ``when`` that reads it, the
    same way on every resume. So resume runs the answering step again, and the run
    can finish once the answer is valid."""
    monkeypatch.setattr(
        ws, "run_agent_step", _Agent({"check": {"verdict": "maybe"}}, invalid=("check",))
    )
    assert (await ws.start_run(_branch_spec(), {}, "run-kept")).state == RunState.FAILED
    assert _states("run-kept")["check"] == "completed_unvalidated"

    ws.run_registry.clear()
    second = _Agent({"check": {"verdict": "pass"}})
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-kept")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["check", "report"], "the answering step runs again, first"
    assert _states("run-kept") == {
        "check": "completed",
        "report": "completed",
        "escalate": "skipped",
    }


@pytest.mark.asyncio
async def test_resume_keeps_a_valid_answer_the_failed_step_reads(monkeypatch):
    """Only an answer a condition cannot use runs again. A valid one stays kept.

    This pins what resume already did before it could run a kept answer again."""
    monkeypatch.setattr(
        ws, "run_agent_step", _Agent({"check": {"verdict": "pass"}}, crash=("report",))
    )
    assert (await ws.start_run(_branch_spec(), {}, "run-keep")).state == RunState.FAILED

    ws.run_registry.clear()
    second = _Agent()
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-keep")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["report"], "check's valid answer is reused, not asked again"


@pytest.mark.asyncio
async def test_resume_runs_again_a_kept_answer_another_steps_decision_reads(monkeypatch):
    """The same holds for a ``next`` case that reads an earlier step's answer."""
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=[
            _step("check", output_schema=_VERDICT, next="gate"),
            _step(
                "gate",
                next=[
                    {"when": "steps.check.output.verdict == 'pass'", "to": "report"},
                    {"else": "escalate"},
                ],
            ),
            _step("report", next=None),
            _step("escalate", next=None),
        ],
    )
    monkeypatch.setattr(
        ws, "run_agent_step", _Agent({"check": {"verdict": "maybe"}}, invalid=("check",))
    )
    assert (await ws.start_run(spec, {}, "run-gate")).state == RunState.FAILED
    assert _states("run-gate")["gate"] == "failed"

    ws.run_registry.clear()
    second = _Agent({"check": {"verdict": "pass"}})
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-gate")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["check", "gate", "report"]


@pytest.mark.asyncio
async def test_replay_runs_a_conditional_step_whatever_its_condition(monkeypatch):
    monkeypatch.setattr(ws, "run_agent_step", _Agent({"check": {"verdict": "fail"}}))
    await ws.start_run(_branch_spec(), {}, "run-replay")
    assert _states("run-replay")["report"] == "skipped"

    agent = _Agent()
    monkeypatch.setattr(ws, "run_agent_step", agent)
    await ws.replay_single_step("run-replay", "report")

    assert agent.calls == ["report"]
    assert _states("run-replay")["report"] == "skipped"  # the source run is untouched


# ---------------------------------------------------------------------------
# The loop fields stay reserved: refused at start and on resume
# ---------------------------------------------------------------------------
_GUARDS = {"max_iterations": 3, "on_stall": "halt", "on_no_progress": "halt"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields, named",
    [({"until": "done", **_GUARDS}, "until"), (dict(_GUARDS), "max_iterations")],
)
async def test_a_loop_field_is_refused_before_any_terminal_or_journal_row(
    monkeypatch, fields, named
):
    agent = _Agent()
    monkeypatch.setattr(ws, "run_agent_step", agent)
    spec = WorkflowSpec(version=2, name="looping", steps=_chain(_step("s1"), _step("s2", **fields)))

    with pytest.raises(NotBuiltYetError) as excinfo:
        await ws.start_run(spec, {}, "run-loop")

    assert str(excinfo.value) == f"step 's2' uses '{named}', which is reserved (not built yet)"
    assert agent.calls == []
    assert workflow_journal.get_run("run-loop") is None
    assert ws.run_registry == {}


@pytest.mark.asyncio
async def test_resume_refuses_a_snapshot_with_a_loop_field(monkeypatch):
    """A run journaled before the refusal existed can carry a loop field."""
    spec = WorkflowSpec(
        version=2, name="looping", steps=_chain(_step("s1", until="done", **_GUARDS))
    )
    workflow_journal.insert_run_with_steps(
        "run-old-loop",
        "looping",
        spec.model_dump_json(),
        "{}",
        RunState.FAILED.value,
        "2026-11-01T00:00:00Z",
        [("s1", StepState.FAILED.value)],
        "2026-11-01T00:00:01Z",
    )
    agent = _Agent()
    monkeypatch.setattr(ws, "run_agent_step", agent)

    with pytest.raises(NotBuiltYetError, match="^step 's1' uses 'until'"):
        await ws.resume_from_last_completed("run-old-loop")

    assert agent.calls == []
    assert workflow_journal.get_run("run-old-loop").state == RunState.FAILED.value


_ROUTE = {
    "type": "object",
    "properties": {"route": {"type": "string", "enum": ["x", "y"]}},
    "required": ["route"],
}


@pytest.mark.asyncio
async def test_resume_does_not_rerun_an_answer_only_a_step_off_the_path_reads(monkeypatch):
    """``x`` reads ``b``'s bad answer, but the decision sent the run to ``y``, so ``x``
    never ran. Resume re-runs only ``y``: running ``b`` again would repeat its side
    effects for nothing. This pins what resume already did; it guards the rerun rule
    from widening to steps the run never reached."""
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=[
            _step("b", output_schema=_VERDICT, next="a"),
            _step(
                "a",
                output_schema=_ROUTE,
                next=[{"when": "steps.a.output.route == 'x'", "to": "x"}, {"else": "y"}],
            ),
            _step("x", when="steps.b.output.verdict == 'pass'", next=None),
            _step("y", next=None),
        ],
    )
    answers = {"b": {"verdict": "maybe"}, "a": {"route": "y"}}
    monkeypatch.setattr(ws, "run_agent_step", _Agent(answers, invalid=("b",), crash=("y",)))
    assert (await ws.start_run(spec, {}, "run-off")).state == RunState.FAILED
    assert _states("run-off")["x"] == "skipped"

    ws.run_registry.clear()
    second = _Agent({"a": {"route": "y"}})
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-off")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["y"]


@pytest.mark.asyncio
async def test_a_rerun_that_returns_nothing_never_reads_the_previous_answer(monkeypatch):
    """The step output store is keyed by step. Resume clears it for every step it runs
    again, so a rerun that returns nothing cannot report the old answer as its own."""
    monkeypatch.setattr(
        ws, "run_agent_step", _Agent({"check": {"verdict": "maybe"}}, invalid=("check",))
    )
    assert (await ws.start_run(_branch_spec(), {}, "run-empty")).state == RunState.FAILED

    ws.run_registry.clear()
    second = _Agent()  # answers nothing
    monkeypatch.setattr(ws, "run_agent_step", second)
    await ws.resume_from_last_completed("run-empty")

    assert second.calls[0] == "check"
    output_json = workflow_journal.get_step("run-empty", "check").output_json
    assert "maybe" not in (output_json or ""), "the previous attempt's answer came back"


@pytest.mark.asyncio
async def test_resume_runs_again_a_kept_step_built_on_the_discarded_answer(monkeypatch):
    """``summarize`` used ``check``'s bad answer in its prompt. When ``check`` runs
    again, ``summarize`` runs again too, so the run never mixes the old answer with the
    new one. ``note`` reads nothing of ``check`` and stays kept."""
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=_chain(
            _step("check", output_schema=_VERDICT),
            _step("note"),
            _step("summarize", prompt="do summarize {{steps.check.output.verdict}}"),
            _step("report", when="steps.check.output.verdict == 'pass'"),
        ),
    )
    monkeypatch.setattr(
        ws, "run_agent_step", _Agent({"check": {"verdict": "maybe"}}, invalid=("check",))
    )
    assert (await ws.start_run(spec, {}, "run-built")).state == RunState.FAILED
    assert _states("run-built")["summarize"] == "completed"

    ws.run_registry.clear()
    second = _Agent({"check": {"verdict": "pass"}})
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-built")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["check", "summarize", "report"]
    assert "pass" in second.prompts["summarize"]


@pytest.mark.asyncio
async def test_resume_runs_again_only_the_answer_the_first_failing_case_read(monkeypatch):
    """``gate`` stopped at its first case, on ``a``'s bad answer. Its second case reads
    ``b``'s bad answer too, but never stopped the decision, so ``b`` stays kept."""
    spec = WorkflowSpec(
        version=2,
        name="nightly-check",
        steps=[
            _step("a", output_schema=_VERDICT, next="b"),
            _step("b", output_schema=_VERDICT, next="gate"),
            _step(
                "gate",
                next=[
                    {"when": "steps.a.output.verdict == 'pass'", "to": "x"},
                    {"when": "steps.b.output.verdict == 'pass'", "to": "y"},
                    {"else": "z"},
                ],
            ),
            _step("x", next=None),
            _step("y", next=None),
            _step("z", next=None),
        ],
    )
    bad = {"a": {"verdict": "maybe"}, "b": {"verdict": "maybe"}}
    monkeypatch.setattr(ws, "run_agent_step", _Agent(bad, invalid=("a", "b")))
    assert (await ws.start_run(spec, {}, "run-cases")).state == RunState.FAILED

    ws.run_registry.clear()
    second = _Agent({"a": {"verdict": "pass"}})
    monkeypatch.setattr(ws, "run_agent_step", second)
    resumed = await ws.resume_from_last_completed("run-cases")

    assert resumed.state == RunState.COMPLETED
    assert second.calls == ["a", "gate", "x"]
