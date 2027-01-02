"""Tests for the run-step replay branch (issue #583, unit ``run-step-replay-branch``).

This is the unit where replay becomes USER-VISIBLE: it closes FR-1 and surfaces
FR-3 and FR-7 over HTTP. The route acts on ``step_replay.decide``'s verdict and
decides nothing itself, so these tests drive the gate through REAL journal rows
in an isolated temp database wherever the verdict is the thing under test, and
mock ``decide`` only where the assertion is about the route's call INTO it.

One test group per rule from
``construction/run-step-replay-branch/functional-design/business-rules.md``:

- BR-1  — the branch sits AFTER the generation fence and BEFORE ``run_agent_step``.
  Both directions: a stale-generation zombie whose step would otherwise REPLAY
  gets the fence's 409, and a REPLAY creates no terminal.
- BR-2/SR-5 — the branch engages for SCRIPT-TIER calls only; a YAML-tier caller,
  a handoff caller and a run-row-level call each reach ``run_agent_step`` with
  ``decide`` never invoked.
- BR-4  — a REPLAY creates NOTHING. Four assertions, in four tests: no terminal,
  no ``begin_step``, no ``settle_step``, and the journal row byte-identical
  afterwards. The response flag proves none of them, which is why it is not one
  of the four.
- BR-5/SR-4 — the replayed ``terminal_id`` is the ENVELOPE's (``StepRow`` has no
  such column), and ``replayed=True`` is what stops a consumer treating that
  dead id as live.
- BR-6/TD-4 — DIVERGED and DECISION_REQUIRED map to 409 in TWO SEPARATE arms.
  Two tests, one per verdict, asserting different ``kind`` values: a single
  parametrised test over both verdicts would pass with one shared arm.
- BR-7  — the halt detail carries ``rule``; the divergence detail has no ``rule``
  key at all. SIX assertions, one per halting condition surfacing its SPECIFIC
  value — "a rule is present" passes with all six returning the same one.
- PR #628 review — three findings land in this file:
  ``TestTheSixHaltingRules::test_rule_outcome_failed`` (F1, a ``failed`` row answered 200),
  ``::test_rule_envelope_lossy`` (F5, a truncated/redacted envelope served as the step's
  output with no field able to say so), and
  :class:`TestAReplayedStepIsVisibleInTheRunResult` (F4, the early return left the replayed
  step out of ``WorkflowRunResult.steps``). The F4 class carries its own BR-4 re-assertion,
  because the fix adds a callback to the replay path and BR-4 is what bounds it: in memory
  only, no terminal, no durable write.
- BR-9/SR-8 — a database failure inside ``decide`` produces 500 AND
  ``run_agent_step`` is not called. The second half is the one that matters:
  asserting the 500 alone passes even if execution already happened.
- BR-10 — the fingerprint is computed from the EFFECTIVE working directory. The
  hoist test varies only that (posted ``None``, two different ``caller_id``
  CWDs); a test varying the POSTED directory would prove nothing, because the
  route would then agree with the stored value either way.
- BR-11/SR-6 — an unknown ``recovery`` is rejected, an absent one behaves as
  undeclared, and each valid value reaches ``decide`` unchanged.
- SR-2  — neither 409 body carries a fingerprint. Digest-shaped fixtures are
  planted on both sides of the comparison and must appear nowhere.
- SR-3  — the replayed ``last_message`` is byte-identical to ``parse_envelope``'s
  output, and the route re-sanitises nothing.

THE JOURNAL IS ISOLATED PER TEST (the ``_isolated_journal`` fixture). Without it
these tests would read and write the developer's real database, and a settled row
from one run would change the verdict of the next.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import inspect
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import cao_workflow
from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.constants import TERMINALS_RUN_STEP_ROUTE
from cli_agent_orchestrator.models.terminal import (
    AgentStepResult,
    TerminalLimitError,
    TerminalStatus,
)
from cli_agent_orchestrator.models.workflow import RecoveryPolicy, StepResultEnvelope
from cli_agent_orchestrator.models.workflow_runtime import RunState, WorkflowRunResult
from cli_agent_orchestrator.providers.base import OutputExtractionError
from cli_agent_orchestrator.services import (
    launch_guard,
    script_runner,
    settings_service,
    step_effects,
    step_replay,
    workflow_journal,
    workflow_service,
)
from cli_agent_orchestrator.services.script_runner import ScriptRunRecord
from cli_agent_orchestrator.services.step_fingerprint import StepCallFields, compute
from cli_agent_orchestrator.services.step_replay import ReplayDecision, ReplayVerdict
from cli_agent_orchestrator.services.step_result import parse_envelope, serialise_envelope
from cli_agent_orchestrator.services.workflow_errors import HaltRule
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

_AGENT_STEP = "cli_agent_orchestrator.services.agent_step"
_RUN_STEP = "cli_agent_orchestrator.api.main.run_agent_step"
_DECIDE = "cli_agent_orchestrator.services.step_replay.decide"
_GET_STEP = "cli_agent_orchestrator.services.step_replay.get_step"
_GET_WD = f"{_AGENT_STEP}.terminal_service.get_working_directory"

TS = "2026-08-17T00:00:00Z"

# A legacy (pre-``v2``) fingerprint: 64 hex with no scheme prefix. Digest-shaped on
# purpose — the SR-2 tests assert it never reaches a response body.
LEGACY_FP = "a" * 64
# A well-formed current-scheme value that is NOT what any test body hashes to, so
# it forces rule 6 (divergence). Also digest-shaped, for the same reason.
FOREIGN_FP = "v2:" + "b" * 64


# ---------------------------------------------------------------------------
# Fixtures + helpers
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point the journal at a temp DB and create both #583-era tables.

    Mirrors ``test_journal_step_lifecycle.py``'s fixture. Isolation is not
    hygiene here, it is correctness: the replay verdict IS a function of the
    journal's contents, so a shared database would make every test in this file
    depend on which ones ran before it.
    """
    monkeypatch.setattr(
        "cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db", raising=True
    )
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    return tmp_path / "wf.db"


def _body(**overrides) -> dict:
    base = {"provider": "kiro_cli", "agent": "developer", "prompt": "do it"}
    base.update(overrides)
    return base


def _env(run_id: str, step_id: Optional[str] = "s1", generation: str = "1") -> dict:
    env = {"CAO_WORKFLOW_RUN_ID": run_id, "CAO_WORKFLOW_GENERATION": generation}
    if step_id is not None:
        env["CAO_WORKFLOW_STEP_ID"] = step_id
    return env


def _register_run(
    run_id: str,
    *,
    generation: str = "1",
    script_tier: bool = True,
    spec_snapshot: str = '{"source":"","launch_guard":null}',
    working_directory: Optional[str] = None,
) -> Optional[ScriptRunRecord]:
    """Journal a ``workflow_run`` row and (optionally) register a live script record.

    The journal row is what ``check_generation`` reads, so the fence passes (or
    fails) for the real reason rather than a mocked one. ``script_tier=False``
    registers NO record, which is how a YAML-tier run looks to the run-step
    route's guard: the env vars are present, the live ``ScriptRunRecord`` is not.
    """
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=spec_snapshot,
        inputs_json="{}",
        state="running",
        started_at=TS,
        tier="script" if script_tier else "yaml",
        generation=generation,
    )
    if not script_tier:
        return None
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation=generation,
        started_at=TS,
        finished_at=None,
        tier="script",
        working_directory=working_directory,
    )
    workflow_service.run_registry[run_id] = record
    return record


def _guarded_snapshot(agent: str = "developer") -> str:
    return json.dumps(
        {
            "source": "",
            "launch_guard": {
                "scheme": launch_guard.GUARD_SCHEME,
                "profiles": {agent: launch_guard._profile_digest(agent)},
                "memory_enabled": settings_service.is_memory_enabled(),
            },
        }
    )


@pytest.fixture(autouse=True)
def _clean_registry():
    """Drop anything this file registered, so no record leaks into another test."""
    before = dict(workflow_service.run_registry)
    yield
    workflow_service.run_registry.clear()
    workflow_service.run_registry.update(before)


def _envelope(
    last_message: str = "the stored answer",
    status: str = "completed",
    terminal_id: Optional[str] = "original-terminal",
) -> StepResultEnvelope:
    return StepResultEnvelope(last_message=last_message, status=status, terminal_id=terminal_id)


def _seed_step(
    run_id: str,
    step_id: str = "s1",
    *,
    fingerprint: Optional[str] = None,
    envelope: Optional[StepResultEnvelope] = None,
    state: str = "completed",
) -> None:
    """Write one journal row through the REAL writers the production path uses.

    ``fingerprint`` goes in via ``begin_step`` (the only writer of that column,
    exactly as ``settlement-rewire``'s terminal-ready hook does); ``state`` and
    the envelope go in via ``settle_step``. Passing ``state="running"`` stops
    after ``begin_step``, which is how a crashed-mid-execution row looks.
    """
    if fingerprint is not None:
        workflow_journal.begin_step(run_id, step_id, TS, fingerprint)
    if state == "running":
        return
    workflow_journal.settle_step(
        run_id=run_id,
        step_id=step_id,
        state=state,
        updated_at=TS,
        result_json=None if envelope is None else serialise_envelope(envelope),
        output_json=None,
        error=None,
    )


def _route_fingerprint(body: dict, *, effective_working_directory: Optional[str] = None) -> str:
    """The fingerprint the route must compute for ``body``.

    Assembled here from the request rather than read out of the route, so a change
    to the route's field list breaks the REPLAY tests loudly instead of silently
    agreeing with itself. ``TestTheHoist`` additionally pins the route's value
    against the one ``run_agent_step`` publishes, which is the drift guard for the
    other direction.
    """
    return compute(
        StepCallFields(
            provider=body["provider"],
            agent=body["agent"],
            prompt=body["prompt"],
            model=body.get("model"),
            engine=body.get("engine"),
            allowed_tools=(
                None if body.get("allowed_tools") is None else tuple(body["allowed_tools"])
            ),
            effective_working_directory=effective_working_directory,
            use_worktree=body.get("use_worktree", False),
            reused_terminal=body.get("reuse_terminal_id") is not None,
            timeout=body.get("timeout", 600.0),
            timeout_excludes_waiting=body.get("timeout_excludes_waiting", False),
            max_waiting=body.get("max_waiting"),
            produces=tuple(body.get("produces") or ()),
        )
    )


def _patch_terminal_layer(*, created_id: str = "fresh-terminal", get_wd_return=None):
    """Patch the terminal layer so the REAL ``run_agent_step`` can run end to end.

    Used by the BR-4 tests: with ``run_agent_step`` mocked out, "no terminal was
    created" is vacuously true. Patching one level lower means a route that
    wrongly fell through WOULD reach ``create_terminal``, so the assertion has
    teeth.
    """
    terminal = MagicMock()
    terminal.id = created_id
    return (
        patch(
            f"{_AGENT_STEP}.terminal_service.create_terminal",
            new=AsyncMock(return_value=terminal),
        ),
        patch(f"{_AGENT_STEP}.terminal_service.send_input", return_value=True),
        patch(f"{_AGENT_STEP}.terminal_service.delete_terminal", return_value=True),
        patch(f"{_AGENT_STEP}.terminal_service.get_output", return_value="fresh output"),
        patch(f"{_AGENT_STEP}.terminal_service.exit_terminal_cli", return_value=None),
        patch(f"{_AGENT_STEP}.wait_until_status", new=AsyncMock(return_value=True)),
        patch(
            f"{_AGENT_STEP}.status_monitor.get_status",
            return_value=TerminalStatus.COMPLETED,
        ),
        patch(_GET_WD, return_value=get_wd_return),
    )


def _ok_result(terminal_id: str = "fresh-terminal") -> AgentStepResult:
    return AgentStepResult(
        terminal_id=terminal_id, last_message="fresh answer", status=TerminalStatus.COMPLETED
    )


def _raw_row(run_id: str, step_id: str = "s1") -> Optional[tuple]:
    """Read the row as stored bytes — the byte-identical comparison for BR-4.

    Every column, so a write to any of them (``terminal_id`` included) fails the
    comparison, and a column added later is covered without a change here."""
    from cli_agent_orchestrator.constants import DATABASE_FILE

    conn = sqlite3.connect(str(DATABASE_FILE))
    try:
        return conn.execute(
            "SELECT * FROM workflow_run_step WHERE run_id = ? AND step_id = ?",
            (run_id, step_id),
        ).fetchone()
    finally:
        conn.close()


def _seed_replayable(run_id: str, body: dict, envelope: StepResultEnvelope) -> None:
    """Journal a run + a settled step whose fingerprint matches ``body`` exactly."""
    _register_run(run_id)
    _seed_step(run_id, fingerprint=_route_fingerprint(body), envelope=envelope)


# ---------------------------------------------------------------------------
# BR-4 — a REPLAY creates NOTHING. Four assertions, four tests.
# ---------------------------------------------------------------------------
class TestReplayCreatesNothing:
    """The response flag proves none of these, which is why none of them is it."""

    def test_replay_creates_no_terminal(self, client):
        body = _body(env_vars=_env("run-replay-a"))
        _seed_replayable("run-replay-a", body, _envelope())

        create, send, delete, out, exit_cli, wait, status_p, get_wd = _patch_terminal_layer()
        with create as m_create, send, delete, out, exit_cli, wait, status_p, get_wd:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert resp.json()["replayed"] is True
        # Asserted on the TERMINAL SERVICE, not on the response: ``run_agent_step``
        # is real here, so a fall-through would have created one.
        m_create.assert_not_awaited()

    def test_replay_does_not_call_begin_step(self, client, monkeypatch):
        body = _body(env_vars=_env("run-replay-b"))
        _seed_replayable("run-replay-b", body, _envelope())

        calls: list = []
        real_begin = workflow_journal.begin_step
        monkeypatch.setattr(
            workflow_journal,
            "begin_step",
            lambda *a, **k: (calls.append(a), real_begin(*a, **k))[1],
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert calls == []

    def test_replay_does_not_call_settle_step(self, client, monkeypatch):
        body = _body(env_vars=_env("run-replay-c"))
        _seed_replayable("run-replay-c", body, _envelope())

        calls: list = []
        monkeypatch.setattr(
            workflow_journal, "settle_step", lambda *a, **k: calls.append(k) or True
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert calls == []

    def test_replay_leaves_the_journal_row_byte_identical(self, client):
        body = _body(env_vars=_env("run-replay-d"))
        _seed_replayable("run-replay-d", body, _envelope())

        before = _raw_row("run-replay-d")
        assert before is not None  # the seed is real, not assumed
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert _raw_row("run-replay-d") == before


# ---------------------------------------------------------------------------
# BR-9/SR-8 — an unreadable journal produces 500 and NEVER execution.
# ---------------------------------------------------------------------------
class TestUnreadableJournalNeverExecutes:
    def test_journal_read_failure_is_500(self, client):
        body = _body(env_vars=_env("run-dberr-a"))
        _register_run("run-dberr-a")
        with (
            patch(_GET_STEP, side_effect=sqlite3.OperationalError("database is locked")),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 500

    def test_journal_read_failure_never_reaches_run_agent_step(self, client):
        """THE HALF THAT MATTERS. A 500 assertion alone passes even when the step
        already executed — an unreadable journal degrading to "just run it" is the
        exact re-execution FR-1 exists to prevent."""
        body = _body(env_vars=_env("run-dberr-b"))
        _register_run("run-dberr-b")
        with (
            patch(_GET_STEP, side_effect=sqlite3.OperationalError("database is locked")),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 500
        m_run.assert_not_awaited()


# ---------------------------------------------------------------------------
# BR-1 — the branch sits AFTER the generation fence.
# ---------------------------------------------------------------------------
class TestFenceOrdering:
    """A fenced-out subprocess must not be handed a cached success (INV-2)."""

    def test_stale_generation_wins_over_a_replayable_step(self, client):
        # The row REPLAYS for generation "1"; this call carries the stale "1"
        # while the run has moved to "2", so the fence must fire first.
        body = _body(env_vars=_env("run-fence-a", generation="1"))
        _register_run("run-fence-a", generation="2")
        _seed_step("run-fence-a", fingerprint=_route_fingerprint(body), envelope=_envelope())

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        # The FENCE's 409, not a replayed 200 and not one of the two new arms.
        assert "current generation is '2'" in resp.text
        assert resp.json()["detail"] != {}
        m_run.assert_not_awaited()

    def test_stale_generation_never_reaches_the_gate(self, client):
        body = _body(env_vars=_env("run-fence-b", generation="1"))
        _register_run("run-fence-b", generation="7")
        _seed_step("run-fence-b", fingerprint=_route_fingerprint(body), envelope=_envelope())

        # ``run_agent_step`` is patched even though the fence should stop the call
        # before it: without the patch a regression here would reach the REAL
        # terminal layer and HANG on tmux instead of failing.
        with (
            patch(_DECIDE) as m_decide,
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        m_decide.assert_not_called()
        m_run.assert_not_awaited()


# ---------------------------------------------------------------------------
# BR-6/TD-4 — TWO separate arms. Two tests, never one parametrised over both.
# ---------------------------------------------------------------------------
class TestDivergedArm:
    def test_diverged_is_409_kind_diverged(self, client):
        body = _body(env_vars=_env("run-div"))
        _register_run("run-div")
        # Settled, current-scheme, but a DIFFERENT digest -> rule 6.
        _seed_step("run-div", fingerprint=FOREIGN_FP, envelope=_envelope())

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["kind"] == "diverged"
        assert detail["step_id"] == "s1"
        assert "(diverged)" in str(cao_workflow.ShimHTTPError(resp.status_code, resp.text))
        # BR-7: no ``rule`` key AT ALL — divergence is always the same condition,
        # and a constant attribute is the inert-field trap.
        assert "rule" not in detail
        m_run.assert_not_awaited()


class TestDecisionRequiredArm:
    def test_decision_required_is_409_kind_decision_required(self, client):
        body = _body(env_vars=_env("run-halt"))
        _register_run("run-halt")
        # Dispatched, outcome unknown, no policy -> rule 2.
        _seed_step("run-halt", fingerprint=_route_fingerprint(body), state="running")

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["kind"] == "decision_required"
        assert detail["step_id"] == "s1"
        assert detail["rule"] == HaltRule.INTERRUPTED_NO_POLICY.value
        assert "(decision_required)" in str(cao_workflow.ShimHTTPError(resp.status_code, resp.text))
        m_run.assert_not_awaited()

    def test_the_two_kinds_are_distinguishable_from_the_fence_and_each_other(self, client):
        """BR-8: three 409s are reachable from this route and ``kind`` is what a
        consumer branches on, so all three must stay distinct."""
        div = _body(env_vars=_env("run-kinds-div"))
        _register_run("run-kinds-div")
        _seed_step("run-kinds-div", fingerprint=FOREIGN_FP, envelope=_envelope())

        halt = _body(env_vars=_env("run-kinds-halt"))
        _register_run("run-kinds-halt")
        _seed_step("run-kinds-halt", fingerprint=_route_fingerprint(halt), state="running")

        fence = _body(env_vars=_env("run-kinds-fence", generation="1"))
        _register_run("run-kinds-fence", generation="9")

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            r_div = client.post(TERMINALS_RUN_STEP_ROUTE, json=div)
            r_halt = client.post(TERMINALS_RUN_STEP_ROUTE, json=halt)
            r_fence = client.post(TERMINALS_RUN_STEP_ROUTE, json=fence)

        assert r_div.status_code == r_halt.status_code == r_fence.status_code == 409
        assert r_div.json()["detail"]["kind"] == "diverged"
        assert r_halt.json()["detail"]["kind"] == "decision_required"
        # The fence's detail is a plain string, so it can never be mistaken for
        # either structured kind.
        assert isinstance(r_fence.json()["detail"], str)
        assert (
            str(cao_workflow.ShimHTTPError(r_fence.status_code, r_fence.text))
            == "run-step returned HTTP 409"
        )


# ---------------------------------------------------------------------------
# BR-7 — each of the six halting conditions surfaces its SPECIFIC rule.
# ---------------------------------------------------------------------------
class TestTheSixHaltingRules:
    """Six assertions, not one "a rule is present": with all six returning the
    same value, the weaker test would still pass.

    The last two arrived with PR #628's review and are asserted THROUGH THE ROUTE, not only at
    the gate, because the route is where an operator reads the code — and both rules exist to
    stop this route answering HTTP 200 for a result that is not a faithful substitute for the
    original call.
    """

    def test_rule_interrupted_no_policy(self, client):
        body = _body(env_vars=_env("run-r2"))
        _register_run("run-r2")
        _seed_step("run-r2", fingerprint=_route_fingerprint(body), state="running")
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 409
        assert resp.json()["detail"]["rule"] == "interrupted_no_policy"

    def test_rule_envelope_absent(self, client):
        body = _body(env_vars=_env("run-r3"))
        _register_run("run-r3")
        # Settled with a matching current-scheme fingerprint but NO envelope.
        _seed_step("run-r3", fingerprint=_route_fingerprint(body), envelope=None)
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 409
        assert resp.json()["detail"]["rule"] == "envelope_absent"

    def test_rule_provenance_unverifiable(self, client):
        body = _body(env_vars=_env("run-r5"))
        _register_run("run-r5")
        _seed_step("run-r5", fingerprint=LEGACY_FP, envelope=_envelope())
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 409
        assert resp.json()["detail"]["rule"] == "provenance_unverifiable"

    def test_rule_policy_manual(self, client):
        body = _body(env_vars=_env("run-r7"), recovery="manual")
        _register_run("run-r7")
        # A VERIFIED match that halts anyway, because a human asked to see it.
        _seed_step("run-r7", fingerprint=_route_fingerprint(body), envelope=_envelope())
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 409
        assert resp.json()["detail"]["rule"] == "policy_manual"

    def test_rule_outcome_failed(self, client):
        """PR #628 review (Copilot F1). A ``failed`` row previously REPLAYED: this route
        answered 200 with a ``StepHandle`` for a call that raised on the original drive, so the
        script continued past a failure that had been silently deleted from the replayed run.
        """
        body = _body(env_vars=_env("run-r8"))
        _register_run("run-r8")
        # Exactly the row the production settler writes for a failed step: state ``failed``,
        # a matching current-scheme fingerprint, and an envelope (``result-envelope`` BR-1
        # writes one unconditionally).
        _seed_step(
            "run-r8",
            fingerprint=_route_fingerprint(body),
            envelope=_envelope(last_message="", status="failed"),
            state="failed",
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 409
        assert resp.json()["detail"]["kind"] == "decision_required"
        assert resp.json()["detail"]["rule"] == "outcome_failed"
        # Fail-CLOSED, not fail-open: halting must not become silent re-execution.
        m_run.assert_not_awaited()

    def test_rule_envelope_lossy(self, client):
        """PR #628 review (Copilot F5). ``build_envelope`` redacts then bounds the text before
        storage, while the SUCCESS arm of this route answers with ``run_agent_step``'s raw
        ``last_message`` — and ``RunStepResponse`` has no ``truncated``/``redacted`` field, so a
        replayed response cannot even say that what it served is abridged.
        """
        body = _body(env_vars=_env("run-r9"))
        _register_run("run-r9")
        lossy = StepResultEnvelope(
            last_message="[REDACTED:aws-secret-key] tail",
            status="completed",
            terminal_id="original-terminal",
            truncated=True,
            redacted=True,
        )
        _seed_step("run-r9", fingerprint=_route_fingerprint(body), envelope=lossy)
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.status_code == 409
        assert resp.json()["detail"]["kind"] == "decision_required"
        assert resp.json()["detail"]["rule"] == "envelope_lossy"
        m_run.assert_not_awaited()

    def test_the_rule_values_are_all_different(self, client):
        """The forcing function for the six tests above: if a later edit made two
        conditions report the same code, each individual assertion could still be
        "corrected" to match, but this one could not."""
        assert len({r.value for r in HaltRule}) == 10


# ---------------------------------------------------------------------------
# SR-2 — neither 409 detail carries a fingerprint. Ever.
# ---------------------------------------------------------------------------
class TestNoDigestInEitherBody:
    def test_diverged_body_carries_neither_digest(self, client):
        body = _body(env_vars=_env("run-nodig-a"))
        _register_run("run-nodig-a")
        stored = FOREIGN_FP
        _seed_step("run-nodig-a", fingerprint=stored, envelope=_envelope())
        computed = _route_fingerprint(body)

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        text = resp.text
        for digest in (stored, computed, stored.removeprefix("v2:"), computed.removeprefix("v2:")):
            assert digest not in text
            # Not even truncated: a 16-char prefix is still a digest.
            assert digest[:16] not in text

    def test_decision_required_body_carries_neither_digest(self, client):
        body = _body(env_vars=_env("run-nodig-b"))
        _register_run("run-nodig-b")
        stored = LEGACY_FP
        _seed_step("run-nodig-b", fingerprint=stored, envelope=_envelope())
        computed = _route_fingerprint(body)

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        text = resp.text
        for digest in (stored, computed, computed.removeprefix("v2:")):
            assert digest not in text
            assert digest[:16] not in text


# ---------------------------------------------------------------------------
# BR-10 — the fingerprint comes from the EFFECTIVE working directory.
# ---------------------------------------------------------------------------
class TestTheHoist:
    """VARYING THE POSTED DIRECTORY WOULD PROVE NOTHING. These vary only the
    EFFECTIVE one: the posted value is ``None`` in every call and the difference
    is the caller terminal's CWD."""

    def test_script_step_defaults_to_run_root_for_execution_and_fingerprint(self, client):
        run_id = "run-root-default"
        root = "/run/root"
        body = _body(env_vars=_env(run_id))
        _register_run(run_id, working_directory=root)
        fingerprints = []

        def _decide(r_id, s_id, fingerprint, policy):
            fingerprints.append(fingerprint)
            return ReplayDecision(
                verdict=ReplayVerdict.EXECUTE,
                envelope=None,
                reason=None,
                rule=None,
            )

        async def _run(*args, **kwargs):
            kwargs["on_step_terminal_ready"]("fresh-terminal", fingerprints[-1])
            return _ok_result()

        with (
            patch(_DECIDE, side_effect=_decide),
            patch(_RUN_STEP, new=AsyncMock(side_effect=_run)) as m_run,
        ):
            response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert response.status_code == 200, response.text
        assert m_run.await_args.kwargs["working_directory"] == root
        assert fingerprints == [_route_fingerprint(body, effective_working_directory=root)]

    def test_explicit_step_root_overrides_run_root_without_conflict(self, client):
        run_id = "run-root-explicit"
        body = _body(env_vars=_env(run_id), working_directory="/step/root")
        _register_run(run_id, working_directory="/run/root")

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert response.status_code == 200
        assert m_run.await_args.kwargs["working_directory"] == "/step/root"

    def test_two_effective_directories_do_not_replay_each_other(self, client):
        run_id = "run-hoist-a"
        body_one = _body(env_vars=_env(run_id), caller_id="sup-one")
        body_two = _body(env_vars=_env(run_id), caller_id="sup-two")
        # Both post working_directory=None; only the inherited CWD differs.
        assert "working_directory" not in body_one

        _register_run(run_id)
        _seed_step(
            run_id,
            fingerprint=_route_fingerprint(body_one, effective_working_directory="/cwd/one"),
            envelope=_envelope(),
        )

        with (
            patch(_GET_WD, return_value="/cwd/one"),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())),
        ):
            replayed = client.post(TERMINALS_RUN_STEP_ROUTE, json=body_one)
        assert replayed.status_code == 200
        assert replayed.json()["replayed"] is True

        with (
            patch(_GET_WD, return_value="/cwd/two"),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            other = client.post(TERMINALS_RUN_STEP_ROUTE, json=body_two)
        # A different effective directory is a different call: it must NOT be
        # served the first one's stored result.
        assert other.status_code == 409
        assert other.json()["detail"]["kind"] == "diverged"
        m_run.assert_not_awaited()

    def test_a_row_keyed_on_the_posted_directory_never_replays(self, client):
        """The direct FALSE-REPLAY detector, and the one that fails ONLY under the
        wrong implementation. The seeded row's fingerprint was computed from the
        POSTED value (``None``): a route that hashed the posted directory would
        match it and serve a stored result for a call that ran somewhere else. A
        route that hashes the EFFECTIVE directory must report divergence."""
        run_id = "run-hoist-d"
        body = _body(env_vars=_env(run_id), caller_id="sup-one")
        _register_run(run_id)
        _seed_step(
            run_id,
            fingerprint=_route_fingerprint(body, effective_working_directory=None),
            envelope=_envelope(),
        )

        with (
            patch(_GET_WD, return_value="/cwd/elsewhere"),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        assert resp.json()["detail"]["kind"] == "diverged"
        assert m_run.await_count == 0

    def test_the_resolution_runs_once(self, client):
        """The route resolved, so ``run_agent_step``'s own inheritance guard must
        not fire — no flag, no second lookup.

        This deliberately keeps the pre-guard approval-off snapshot shape. It
        caught the regression where a null guard was rejected before the current
        approval posture was consulted.
        """
        run_id = "run-hoist-b"
        body = _body(env_vars=_env(run_id), caller_id="sup-one")
        _register_run(run_id)  # launch_guard=null is a pre-upgrade approval-off run

        create, send, delete, out, exit_cli, wait, status_p, _unused = _patch_terminal_layer()
        with (
            create,
            send,
            delete,
            out,
            exit_cli,
            wait,
            status_p,
            patch(_GET_WD, return_value="/cwd/one") as m_get_wd,
            patch(
                "cli_agent_orchestrator.services.launch_guard.settings_service."
                "resolve_workflow_approval_posture",
                return_value=settings_service.WorkflowApprovalPosture(
                    False, settings_service.GATE_SOURCE_FILE
                ),
            ),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert m_get_wd.call_count == 1

    def test_the_route_and_run_agent_step_compute_the_same_fingerprint(self, client):
        """The drift guard for the two call sites of ``compute`` (TD-2). If either
        field list changes without the other, the value the gate compares stops
        matching the value ``begin_step`` stores and replay silently dies as a
        permanent false DIVERGED."""
        run_id = "run-hoist-c"
        body = _body(env_vars=_env(run_id), caller_id="sup-one", model="fable-5")
        _register_run(
            run_id,
            spec_snapshot=_guarded_snapshot(),
        )

        gate_fingerprints: list = []
        stored_fingerprints: list = []

        # Both spies bind the REAL callable before the patch is installed —
        # resolving ``step_replay.decide`` inside the spy would resolve the patch
        # and recurse forever.
        real_decide = step_replay.decide

        def _spy_decide(r_id, s_id, fingerprint, policy):
            gate_fingerprints.append(fingerprint)
            return real_decide(r_id, s_id, fingerprint, policy)

        real_begin = workflow_journal.begin_step

        def _spy_begin(r_id, s_id, updated_at, call_fingerprint, **kwargs):
            stored_fingerprints.append(call_fingerprint)
            return real_begin(r_id, s_id, updated_at, call_fingerprint, **kwargs)

        create, send, delete, out, exit_cli, wait, status_p, _unused = _patch_terminal_layer()
        with (
            create,
            send,
            delete,
            out,
            exit_cli,
            wait,
            status_p,
            patch(_GET_WD, return_value="/cwd/one"),
            patch(_DECIDE, side_effect=_spy_decide),
            patch.object(workflow_journal, "begin_step", _spy_begin),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert len(gate_fingerprints) == 1
        assert len(stored_fingerprints) == 1
        assert gate_fingerprints[0] == stored_fingerprints[0]


# ---------------------------------------------------------------------------
# BR-5/SR-4 — the replayed terminal_id and the flag that makes it safe.
# ---------------------------------------------------------------------------
class TestReplayedTerminalId:
    def test_replayed_terminal_id_is_the_envelopes(self, client):
        body = _body(env_vars=_env("run-tid-a"))
        envelope = _envelope(terminal_id="dead-terminal-42")
        _seed_replayable("run-tid-a", body, envelope)

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result("live-terminal"))):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        data = resp.json()
        # ``StepRow`` has no ``terminal_id`` column: the envelope is the only source.
        assert data["terminal_id"] == "dead-terminal-42"
        assert data["terminal_id"] != "live-terminal"

    def test_replayed_is_true_whenever_the_terminal_is_not_live(self, client):
        body = _body(env_vars=_env("run-tid-b"))
        _seed_replayable("run-tid-b", body, _envelope(terminal_id="dead-terminal-43"))

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        data = resp.json()
        # The two must never diverge: the flag is the dead id's only mitigation.
        assert data["terminal_id"] == "dead-terminal-43"
        assert data["replayed"] is True
        assert data["status"] == "completed"


# ---------------------------------------------------------------------------
# BR-2/SR-5 — the branch engages for script-tier calls ONLY.
# ---------------------------------------------------------------------------
class TestTheScriptTierGuard:
    def test_resumed_run_keeps_launch_guard_for_its_next_agent_step(self, client, monkeypatch):
        run_id = "run-resume-guard-drift"
        frozen_guard = {
            "profiles": {"developer": "sha256:frozen"},
            "memory_enabled": False,
        }
        workflow_journal.insert_run(
            run_id=run_id,
            workflow_name="wf",
            spec_snapshot=json.dumps(
                {
                    "source": "print('resume')\n",
                    "launch_guard": frozen_guard,
                }
            ),
            inputs_json="{}",
            state="failed",
            started_at=TS,
            tier="script",
            generation="1",
        )
        monkeypatch.setattr(
            script_runner.approval_gate,
            "ensure_plan_approved",
            lambda **kwargs: None,
        )
        monkeypatch.setattr(
            launch_guard.settings_service,
            "resolve_workflow_approval_posture",
            lambda: settings_service.WorkflowApprovalPosture(
                True, settings_service.GATE_SOURCE_FILE
            ),
        )
        monkeypatch.setattr(
            launch_guard.settings_service,
            "is_memory_enabled",
            lambda: False,
        )
        observed = {}
        create, send, delete, out, exit_cli, wait, status_p, get_wd = _patch_terminal_layer()

        async def _drive_resumed_step(record, script_path, env):
            observed["response"] = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run_id, "s1", record.generation)),
            )
            return WorkflowRunResult(
                run_id=run_id,
                workflow_name="wf",
                state=RunState.FAILED,
                started_at=record.started_at,
            )

        monkeypatch.setattr(script_runner, "_drive_process", _drive_resumed_step)

        # The profile changes before resume admission. Resume must keep the
        # frozen guard rather than recapturing the changed launch inputs.
        monkeypatch.setattr(
            launch_guard.agent_profiles,
            "list_agent_profiles",
            lambda: [{"name": "developer"}],
        )
        monkeypatch.setattr(
            launch_guard,
            "_profile_digest",
            lambda agent: "sha256:changed",
        )
        with (
            create as create_terminal,
            send,
            delete,
            out,
            exit_cli,
            wait,
            status_p,
            get_wd,
        ):
            asyncio.run(script_runner.resume_script_run(run_id))

        response = observed["response"]
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["kind"] == "plan_inputs_changed"
        assert str(cao_workflow.ShimHTTPError(response.status_code, response.text)) == (
            "run-step returned HTTP 409 (plan_inputs_changed): "
            + response.json()["detail"]["message"]
        )
        assert "profile 'developer' changed" in response.json()["detail"]["message"].lower()
        assert _raw_row(run_id, "s1") is None
        create_terminal.assert_not_awaited()

    def test_approval_off_allows_two_agent_steps_and_creates_both_terminals(self, client):
        run_id = "run-guard-disabled-two-steps"
        _register_run(run_id)  # launch_guard=null: shape journaled before this fix
        first = _body(env_vars=_env(run_id, "s1"), prompt="first")
        second = _body(env_vars=_env(run_id, "s2"), prompt="second")
        create, send, delete, out, exit_cli, wait, status_p, get_wd = _patch_terminal_layer()

        with (
            patch(
                "cli_agent_orchestrator.services.launch_guard.settings_service."
                "resolve_workflow_approval_posture",
                return_value=settings_service.WorkflowApprovalPosture(
                    False, settings_service.GATE_SOURCE_FILE
                ),
            ),
            create as m_create,
            send,
            delete,
            out,
            exit_cli,
            wait,
            status_p,
            get_wd,
        ):
            first_response = client.post(TERMINALS_RUN_STEP_ROUTE, json=first)
            second_response = client.post(TERMINALS_RUN_STEP_ROUTE, json=second)

        assert first_response.status_code == 200, first_response.text
        assert second_response.status_code == 200, second_response.text
        assert m_create.await_count == 2
        assert _raw_row(run_id, "s1") is not None
        assert _raw_row(run_id, "s2") is not None

    @pytest.mark.parametrize(
        ("suffix", "snapshot", "message"),
        [
            (
                "disabled-marker",
                json.dumps({"source": "", "launch_guard": {"approval_required": False}}),
                "approval enforcement was turned on after this run started",
            ),
            (
                "legacy-missing",
                json.dumps({"source": ""}),
                "recorded launch state is unreadable",
            ),
        ],
    )
    def test_approval_on_rejects_unbound_run_before_step_settlement(
        self, client, suffix, snapshot, message
    ):
        run_id = f"run-guard-{suffix}"
        _register_run(run_id, spec_snapshot=snapshot)
        body = _body(env_vars=_env(run_id))
        create, send, delete, out, exit_cli, wait, status_p, get_wd = _patch_terminal_layer()

        with (
            patch(
                "cli_agent_orchestrator.services.launch_guard.settings_service."
                "resolve_workflow_approval_posture",
                return_value=settings_service.WorkflowApprovalPosture(
                    True, settings_service.GATE_SOURCE_FILE
                ),
            ),
            create as m_create,
            send,
            delete,
            out,
            exit_cli,
            wait,
            status_p,
            get_wd,
        ):
            response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert response.status_code == 409, response.text
        assert response.json()["detail"]["kind"] == "plan_inputs_changed"
        assert str(cao_workflow.ShimHTTPError(response.status_code, response.text)) == (
            "run-step returned HTTP 409 (plan_inputs_changed): "
            + response.json()["detail"]["message"]
        )
        assert message in response.json()["detail"]["message"]
        assert _raw_row(run_id) is None
        m_create.assert_not_awaited()

    @pytest.mark.parametrize("drift", ["profile", "memory"])
    def test_approved_launch_input_drift_fails_closed_before_step_settlement(self, client, drift):
        run_id = f"run-guard-{drift}"
        guard = {
            "profiles": {"developer": "sha256:frozen"},
            "memory_enabled": False,
        }
        _register_run(
            run_id,
            spec_snapshot=json.dumps({"source": "", "launch_guard": guard}),
        )
        job_id = "a" * 32 if drift == "profile" else "b" * 32
        body = _body(env_vars=_env(run_id), job_id=job_id)
        create, send, delete, out, exit_cli, wait, status_p, get_wd = _patch_terminal_layer()
        current_digest = "sha256:changed" if drift == "profile" else "sha256:frozen"
        current_memory = drift == "memory"

        with (
            patch(
                "cli_agent_orchestrator.services.launch_guard._profile_digest",
                return_value=current_digest,
            ),
            patch(
                "cli_agent_orchestrator.services.launch_guard.settings_service.is_memory_enabled",
                return_value=current_memory,
            ),
            patch(
                "cli_agent_orchestrator.api.main._record_job_state",
                new=AsyncMock(),
            ) as record_job,
            create as m_create,
            send,
            delete,
            out,
            exit_cli,
            wait,
            status_p,
            get_wd,
        ):
            response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert response.status_code == 409, response.text
        assert response.json()["detail"]["kind"] == "plan_inputs_changed"
        assert str(cao_workflow.ShimHTTPError(response.status_code, response.text)) == (
            "run-step returned HTTP 409 (plan_inputs_changed): "
            + response.json()["detail"]["message"]
        )
        assert _raw_row(run_id) is None
        m_create.assert_not_awaited()
        assert record_job.await_args_list[-1].args[:2] == (job_id, "error")

    def test_yaml_tier_call_reaches_run_agent_step_with_no_gate_call(self, client):
        """Both env vars present, but no live ``ScriptRunRecord`` — which is what a
        YAML-tier run looks like to this guard."""
        run_id = "run-yaml"
        _register_run(run_id, script_tier=False)
        body = _body(env_vars=_env(run_id))
        # A row that WOULD replay if the gate were consulted.
        _seed_step(run_id, fingerprint=_route_fingerprint(body), envelope=_envelope())

        with (
            patch(_DECIDE) as m_decide,
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert resp.json()["replayed"] is False
        m_decide.assert_not_called()
        m_run.assert_awaited_once()

    def test_handoff_call_reaches_run_agent_step_with_no_gate_call(self, client):
        with (
            patch(_DECIDE) as m_decide,
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(caller_id="sup-1"))

        assert resp.status_code == 200
        m_decide.assert_not_called()
        m_run.assert_awaited_once()
        # A handoff caller's directory still resolves inside ``run_agent_step``.
        assert m_run.await_args.kwargs["working_directory"] is None
        assert m_run.await_args.kwargs["caller_id"] == "sup-1"

    def test_run_row_level_call_without_step_id_never_reaches_the_gate(self, client):
        """RUN_ID + GENERATION with no STEP_ID is a legal run-row-level call, and
        there is no step key to decide about."""
        run_id = "run-nostep"
        _register_run(run_id)
        with (
            patch(_DECIDE) as m_decide,
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            resp = client.post(
                TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=_env(run_id, step_id=None))
            )

        assert resp.status_code == 200
        m_decide.assert_not_called()
        m_run.assert_awaited_once()


# ---------------------------------------------------------------------------
# BR-11/SR-6 — the declared policy.
# ---------------------------------------------------------------------------
class TestRecoveryField:
    def test_unknown_recovery_value_is_rejected(self, client):
        """Rejected, NEVER coerced to undeclared: the two differ at the gate's
        rule 2 and at its catch-all, so conflating them would change the verdict."""
        with (
            patch(_DECIDE) as m_decide,
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run,
        ):
            resp = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env("run-rec-bad"), recovery="idempotant"),
            )

        assert resp.status_code == 422
        m_decide.assert_not_called()
        m_run.assert_not_awaited()

    def test_the_lint_message_names_the_real_gap_and_the_route_agrees(self, client):
        """PR #628 review (Copilot F3) — the two halves of one claim, asserted together.

        The ``unenforced-recovery-policy`` finding used to say a ``recovery=`` on ``run_step``
        was "never validated". This test binds the corrected message to the behaviour it
        describes, IN ONE PLACE, because that is the only way the two stop drifting: the
        message claims a 422, so the route is driven with a bad value and must produce one; the
        message claims the gap is client-side, so a VALID value must be accepted and honoured.

        Two assertions about the same fact from opposite directions. The message alone could be
        re-worded to match a broken route; the route alone could be correct while the message
        lied about it, which is exactly what shipped.
        """
        from cli_agent_orchestrator.services.script_lint import lint_script

        source = (
            "from cao_workflow import run_step\n"
            "run_step('kiro_cli', 'developer', 'x', recovery='idempotant')\n"
        )
        findings = [
            f
            for f in lint_script(source, "s.py").findings
            if f.rule_id == "unenforced-recovery-policy"
        ]
        assert len(findings) == 1
        assert "422" in findings[0].message
        assert "never validated" not in findings[0].message

        # Half 1 — the 422 the message promises. Same bad value the linted source uses.
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            bad = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env("run-f3-bad"), recovery="idempotant"),
            )
        assert bad.status_code == 422
        m_run.assert_not_awaited()

        # Half 2 — the gap really is only client-side: a VALID value on ``run_step``'s wire
        # shape is accepted and reaches the gate as the declared policy.
        run_id = "run-f3-good"
        _register_run(run_id)
        seen: list = []

        def _spy_decide(r_id, s_id, fingerprint, policy):
            seen.append(policy)
            return ReplayDecision(
                verdict=ReplayVerdict.EXECUTE, envelope=None, reason="test", rule=None
            )

        with (
            patch(_DECIDE, side_effect=_spy_decide),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())),
        ):
            good = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run_id), recovery="idempotent"),
            )
        assert good.status_code == 200
        # The MEMBER, not the string — the gate compares identity against ``RecoveryPolicy``.
        assert seen == [RecoveryPolicy.IDEMPOTENT]

    def test_absent_recovery_yields_the_undeclared_behaviour(self, client):
        """Undeclared REPLAYS at the catch-all where ``manual`` halts at rule 7 — the one
        place the two differ, so this is what discriminates them."""
        run_id = "run-rec-absent"
        body = _body(env_vars=_env(run_id))
        assert "recovery" not in body
        _seed_replayable(run_id, body, _envelope())

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            undeclared = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert undeclared.status_code == 200
        assert undeclared.json()["replayed"] is True

        # Same row, same fields, ``manual`` declared -> halts instead.
        manual_body = _body(env_vars=_env(run_id), recovery="manual")
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            manual = client.post(TERMINALS_RUN_STEP_ROUTE, json=manual_body)
        assert manual.status_code == 409
        assert manual.json()["detail"]["rule"] == "policy_manual"

    @pytest.mark.parametrize("value", ["idempotent", "reconcile", "manual"])
    def test_each_valid_recovery_value_reaches_decide_unchanged(self, client, value):
        run_id = f"run-rec-{value}"
        _register_run(run_id)
        seen: list = []

        def _spy_decide(r_id, s_id, fingerprint, policy):
            seen.append(policy)
            return ReplayDecision(
                verdict=ReplayVerdict.EXECUTE, envelope=None, reason="test", rule=None
            )

        with (
            patch(_DECIDE, side_effect=_spy_decide),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())),
        ):
            resp = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run_id), recovery=value),
            )

        assert resp.status_code == 200
        # The MEMBER, not the string: ``decide`` compares identity against
        # ``RecoveryPolicy`` members, so a bare string would silently miss.
        assert seen == [RecoveryPolicy(value)]

    def test_absent_recovery_reaches_decide_as_none(self, client):
        run_id = "run-rec-none"
        _register_run(run_id)
        seen: list = []

        def _spy_decide(r_id, s_id, fingerprint, policy):
            seen.append(policy)
            return ReplayDecision(
                verdict=ReplayVerdict.EXECUTE, envelope=None, reason="test", rule=None
            )

        with (
            patch(_DECIDE, side_effect=_spy_decide),
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=_env(run_id)))

        assert resp.status_code == 200
        assert seen == [None]


# ---------------------------------------------------------------------------
# SR-3 — the envelope is returned VERBATIM; this route adds nothing.
# ---------------------------------------------------------------------------
class TestEnvelopeReturnedVerbatim:
    def test_last_message_is_byte_identical_to_parse_envelope(self, client):
        """A second ``redact_secrets`` pass can match its own ``[REDACTED:<name>]``
        marker, which would make a sanitised message look tampered with. The stored
        text is already redacted and bounded, so it is returned as-is."""
        stored_text = (
            "done: token=[REDACTED:aws_access_key_id] and a literal "
            "[REDACTED:github_token] plus unicode é中 and a tab\tend"
        )
        run_id = "run-verbatim"
        body = _body(env_vars=_env(run_id))
        envelope = _envelope(last_message=stored_text)
        _seed_replayable(run_id, body, envelope)

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        row = workflow_journal.get_step(run_id, "s1")
        assert row is not None
        from_disk = parse_envelope(row.result_json)
        assert from_disk is not None
        assert resp.json()["last_message"] == from_disk.last_message == stored_text

    def test_the_route_never_re_sanitises_and_never_bypasses_the_envelope(self):
        """Scoped to ``run_step``'s own source, not the module: ``api/main.py``
        imports ``secret_gate`` for the graph-export endpoint, which is unrelated
        to this route and must not make the check vacuous."""
        from cli_agent_orchestrator.api.main import run_step

        source = inspect.getsource(run_step)
        # Strip comments/docstring prose, which legitimately DISCUSS these names.
        code_lines = [
            line.split("#", 1)[0]
            for line in source.splitlines()
            if not line.strip().startswith("#")
        ]
        code = "\n".join(code_lines)
        for forbidden in ("secret_gate", "redact_secrets", "build_envelope", "result_json"):
            assert forbidden not in code, forbidden


# ---------------------------------------------------------------------------
# BR-3/SR-7 — the route ACTS on the verdict and decides nothing; it logs nothing new.
# ---------------------------------------------------------------------------
class TestTheRouteDecidesNothing:
    def test_the_route_reimplements_no_part_of_the_decision_order(self):
        """The decision order must exist in exactly ONE place (INV-3). The
        temptation to "just check this one case" at the boundary is how a second
        copy of it appears, so the absence is asserted rather than trusted."""
        import re

        from cli_agent_orchestrator.api.main import run_step

        code = _code_of(run_step)
        # No scheme classification, no policy comparison, no fingerprint comparison.
        assert "scheme_of" not in code
        assert "RecoveryPolicy." not in code
        assert not re.search(r"fingerprint\s*[!=]=", code)
        assert "_REEXECUTION_PERMITTED" not in code
        # The route reads exactly two things off the decision: the verdict and,
        # on a halt, the rule.
        assert "decision.verdict" in code
        assert "decision.rule" in code

    def test_the_route_logs_only_inside_best_effort_bookkeeping_guards(self):
        """SR-7: the gate logs nothing by design and the decision log belongs to
        unit 12. A replay is a normal successful outcome; logging every one would
        make the quiet path noisy and create a new place for a digest to leak.

        TWO calls since PR #628's review, not one, and the shape is what is asserted rather
        than the count alone: both are ``logger.warning`` inside an ``except`` guard around
        best-effort step bookkeeping — ``_settle_step``'s (``settlement-rewire``) and
        ``_record_replayed_step``'s (F4). Neither logs on the success path and neither can
        carry a digest, an envelope or a prompt: each renders a fixed sentence plus
        ``exc_info``. What this test still forbids is a log line on the REPLAY path itself,
        which is the noise-and-leak surface SR-7 is about.
        """
        import re

        from cli_agent_orchestrator.api.main import run_step

        code = _code_of(run_step)
        calls = re.findall(r"logger\.\w+", code)
        assert calls == ["logger.warning", "logger.warning"]
        # Every call is a WARNING inside a bookkeeping guard — never an info/debug narration
        # of a replay, and never one that interpolates a value.
        assert "logger.info" not in code
        assert "logger.debug" not in code
        for line in code.splitlines():
            if "logger." in line:
                assert "exc_info=True" in line or "bookkeeping" in line


def _code_of(func) -> str:
    """A function's source with comment lines stripped.

    Comments and docstrings legitimately DISCUSS the names these checks forbid, so
    a raw text scan of the source would match its own prose.
    """
    source = inspect.getsource(func)
    return "\n".join(
        line.split("#", 1)[0] for line in source.splitlines() if not line.strip().startswith("#")
    )


# ---------------------------------------------------------------------------
# TD-5 — compatibility: ``replayed`` defaults to False.
# ---------------------------------------------------------------------------
class TestCompatibility:
    def test_an_executed_script_step_reports_replayed_false(self, client):
        run_id = "run-compat-a"
        _register_run(run_id)  # no step row -> EXECUTE
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=_env(run_id)))

        assert resp.status_code == 200
        assert resp.json()["replayed"] is False
        m_run.assert_awaited_once()

    def test_an_ordinary_handoff_response_reports_replayed_false(self, client):
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())

        assert resp.status_code == 200
        data = resp.json()
        assert data["replayed"] is False
        # The rest of the response is unchanged for every existing consumer.
        assert data["terminal_id"] == "fresh-terminal"
        assert data["last_message"] == "fresh answer"
        assert data["status"] == "completed"

    def test_the_scope_dependency_is_unchanged(self):
        """SR-1: this unit adds fields to an already-guarded route. It must not
        weaken or duplicate the authorisation path.

        Issue #829 changed the pinned text on purpose. The tiers are the same
        (write or admin); the scope set now comes from ``get_run_step_scopes``,
        which also accepts the run token of a script-tier run on this one route.
        ``test_run_step_run_token.py`` covers what that token can and cannot do.
        """
        from cli_agent_orchestrator.api.main import run_step

        signature = inspect.signature(run_step)
        assert "_scopes" in signature.parameters
        source = inspect.getsource(run_step)
        assert (
            "require_any_scope(SCOPE_WRITE, SCOPE_ADMIN, scopes_from=get_run_step_scopes)" in source
        )
        assert source.count("require_any_scope(") == 1


# ---------------------------------------------------------------------------
# PR #628 review, P1 — replay exposes the original response status, not journal state.
# ---------------------------------------------------------------------------
class TestReplayPreservesOriginalResponseStatus:
    @pytest.mark.parametrize("timeout_excludes_waiting", [False, True])
    def test_unvalidated_completion_replays_the_live_completed_status(
        self, client, timeout_excludes_waiting
    ):
        """A schema-invalid structured output is a journal-quality distinction, not a changed
        run-step response: live and replay must both answer ``completed`` while the durable
        row remains ``completed_unvalidated`` for the YAML-tier-compatible state machine."""
        from cli_agent_orchestrator.services.step_output_store import record_step_output

        run_id = "run-unvalidated-status"
        body = _body(env_vars=_env(run_id))
        if timeout_excludes_waiting:
            body.update(timeout_excludes_waiting=True, max_waiting=30)
        _register_run(run_id)

        async def _run_with_terminal_ready(**kwargs):
            callback = kwargs["on_step_terminal_ready"]
            assert callback is not None
            callback("fresh-terminal", _route_fingerprint(body))
            record_step_output(
                run_id,
                "s1",
                {"answer": "not-an-integer"},
                {
                    "type": "object",
                    "properties": {"answer": {"type": "integer"}},
                    "required": ["answer"],
                },
            )
            return _ok_result().model_copy(update={"waited_seconds": 12.5})

        with patch(_RUN_STEP, new=AsyncMock(side_effect=_run_with_terminal_ready)):
            live = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        replay = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert live.status_code == 200
        assert replay.status_code == 200
        assert live.json()["status"] == "completed"
        assert replay.json()["status"] == live.json()["status"]
        for response in (live, replay):
            if timeout_excludes_waiting:
                assert response.json()["waited_seconds"] == 12.5
            else:
                assert "waited_seconds" not in response.json()
        row = workflow_journal.get_step(run_id, "s1")
        assert row is not None
        assert row.state == "completed_unvalidated"


# ---------------------------------------------------------------------------
# PR #628 review, Copilot F4 — a REPLAY must still appear in the run's step list.
# ---------------------------------------------------------------------------
class TestAReplayedStepIsVisibleInTheRunResult:
    """The defect: the early replay return bypasses BOTH script callbacks.

    ``make_step_terminal_recorder`` is what seeds ``ScriptRunRecord.step_states[step_id]`` and
    ``record_step_completion`` is what settles it, and neither fires on the replay path —
    correctly, since a replay must create no terminal and write no durable row (BR-4). But
    ``_finalize`` builds ``WorkflowRunResult.steps`` ONLY from that in-memory map, and
    ``resume_script_run`` reconstructs the record with ``step_states={}``. So a fully replayed
    resume reported ``steps=[]`` while every journal row was sitting right there.

    The fix records the replayed step in memory ONLY, hydrated from the durable row — which is
    why :class:`TestReplayCreatesNothing` above still passes unchanged.
    """

    def test_a_replayed_step_appears_in_the_live_record(self, client):
        run_id = "run-f4-visible"
        body = _body(env_vars=_env(run_id))
        record = _register_run(run_id)
        assert record is not None
        _seed_step(run_id, fingerprint=_route_fingerprint(body), envelope=_envelope())
        assert record.step_states == {}  # nothing yet — this is a resumed drive's starting state

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200
        assert resp.json()["replayed"] is True
        m_run.assert_not_awaited()  # still no execution

        # THE ASSERTION F4 IS ABOUT.
        assert "s1" in record.step_states
        st = record.step_states["s1"]
        assert st.step_id == "s1"

    def test_the_recorded_state_comes_from_the_durable_row_not_a_default(self, client):
        """Hydrated from the journal, not invented. Asserted on values that could not have
        been guessed: the ``attempts`` count the original drive reached and the terminal id the
        envelope carries. A recorder that wrote ``StepRunState(step_id=...)`` and nothing else
        would pass the previous test and fail this one.
        """
        run_id = "run-f4-hydrated"
        body = _body(env_vars=_env(run_id))
        record = _register_run(run_id)
        assert record is not None
        _seed_step(
            run_id,
            fingerprint=_route_fingerprint(body),
            envelope=_envelope(terminal_id="original-terminal"),
        )

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert resp.json()["replayed"] is True

        row = workflow_journal.get_step(run_id, "s1")
        assert row is not None
        st = record.step_states["s1"]
        assert st.state.value == row.state
        assert st.attempts == row.attempts
        assert st.attempts >= 1  # the original attempt is not erased by the replay
        assert st.call_fingerprint == row.call_fingerprint

    def test_the_replayed_step_records_no_terminal_id(self, client):
        """THE ONE FIELD THAT MUST NOT BE COPIED, and the reason it gets its own test.

        The response serves the envelope's original ``terminal_id`` because a caller asked what
        the step returned — and pairs it with ``replayed=True`` precisely because that terminal
        no longer exists (SR-4). ``StepRunState.terminal_id`` is a different thing: it is the
        list ``_reconcile_orphans`` sweeps to TEAR DOWN live terminals, so putting a dead id
        there would be an instruction to delete something already gone.
        """
        run_id = "run-f4-no-terminal"
        body = _body(env_vars=_env(run_id))
        record = _register_run(run_id)
        assert record is not None
        _seed_step(
            run_id,
            fingerprint=_route_fingerprint(body),
            envelope=_envelope(terminal_id="original-terminal"),
        )

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        # The RESPONSE still carries it — the two are not the same field.
        assert resp.json()["terminal_id"] == "original-terminal"
        assert resp.json()["replayed"] is True
        assert record.step_states["s1"].terminal_id is None

    def test_recording_the_replay_writes_nothing_durable(self, client):
        """BR-4 is not weakened by the fix: the recorder is IN-MEMORY ONLY. Asserted by
        comparing the row byte-for-byte across the replayed call, the same way
        :class:`TestReplayCreatesNothing` does."""
        run_id = "run-f4-nowrite"
        body = _body(env_vars=_env(run_id))
        _register_run(run_id)
        _seed_step(run_id, fingerprint=_route_fingerprint(body), envelope=_envelope())
        before = _raw_row(run_id, "s1")

        with (
            patch("cli_agent_orchestrator.services.workflow_journal.begin_step") as m_begin,
            patch("cli_agent_orchestrator.services.workflow_journal.settle_step") as m_settle,
            patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.json()["replayed"] is True
        m_begin.assert_not_called()
        m_settle.assert_not_called()
        assert _raw_row(run_id, "s1") == before

    def test_a_yaml_tier_caller_records_nothing(self, client):
        """The recorder carries the SAME guard as its two siblings, so a non-script call
        reaches no registry lookup and no journal read. Proved by the absence of a record: a
        YAML-tier run has no ``ScriptRunRecord`` at all, and asking for one must not create it.
        """
        run_id = "run-f4-yaml"
        _register_run(run_id, script_tier=False)

        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=_env(run_id)))

        assert resp.status_code == 200
        assert resp.json()["replayed"] is False  # no gate at all for this tier
        m_run.assert_awaited_once()
        assert run_id not in workflow_service.run_registry


def test_preterminal_drift_and_ephemeral_handlers_precede_value_error():
    from cli_agent_orchestrator.api import main as api_main

    tree = ast.parse(inspect.getsource(api_main.run_step))
    ladders = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Try)
        and any(h.type and ast.unparse(h.type) == "PlanInputsChangedError" for h in n.handlers)
    ]
    assert len(ladders) == 1
    handlers = ladders[0].handlers
    names = [ast.unparse(h.type) if h.type else "" for h in handlers]
    assert names.index("PlanInputsChangedError") < names.index("ValueError")
    assert names.index("EphemeralPolicyError") < names.index("ValueError")
    drift = handlers[names.index("PlanInputsChangedError")]
    assert not any(
        isinstance(n, ast.Call) and ast.unparse(n.func) == "_settle_step" for n in ast.walk(drift)
    )


# ---------------------------------------------------------------------------
# PR #1558 review — each request settles its own terminal.
# ---------------------------------------------------------------------------
class TestEachRequestSettlesItsOwnTerminal:
    """Rule 2 runs a ``running`` step again when its recovery policy permits it, so two
    requests can share one ``StepRunState``. A failure arm settles with no terminal of
    its own to pass, so the row and its envelope must name the failing request's terminal,
    whatever the other request wrote to the shared state in the meantime."""

    def test_a_failure_after_the_other_request_starts_names_its_own_terminal(self, client):
        run_id = "run-own-terminal"
        body = _body(env_vars=_env(run_id))
        _register_run(run_id)
        fingerprint = _route_fingerprint(body)

        async def _run(*_args, **kwargs):
            kwargs["on_step_terminal_ready"]("terminal-a", fingerprint)
            # The other request starts the same step in its own terminal.
            script_runner.make_step_terminal_recorder(_env(run_id))("terminal-b", fingerprint)
            raise OutputExtractionError("no response marker in the scrollback")

        with patch(_RUN_STEP, new=AsyncMock(side_effect=_run)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 500
        row = workflow_journal.get_step(run_id, "s1")
        assert row is not None
        assert row.terminal_id == "terminal-a"
        envelope = parse_envelope(row.result_json)
        assert envelope is not None
        assert envelope.terminal_id == "terminal-a"

    def test_a_failure_before_its_terminal_exists_names_no_terminal(self, client):
        run_id = "run-no-own-terminal"
        body = _body(env_vars=_env(run_id))
        _register_run(run_id)
        fingerprint = _route_fingerprint(body)

        async def _run(*_args, **_kwargs):
            # The other request runs the same step in its own terminal and settles
            # before this one is refused a terminal.
            env = _env(run_id)
            script_runner.make_step_terminal_recorder(env)("terminal-a", fingerprint)
            settle = script_runner.record_step_completion(env)
            assert settle is not None
            settle("terminal-a", None, "the answer", None, None)
            raise TerminalLimitError("node is at CAO_MAX_TERMINALS")

        with patch(_RUN_STEP, new=AsyncMock(side_effect=_run)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 429
        row = workflow_journal.get_step(run_id, "s1")
        assert row is not None
        assert row.terminal_id is None
        envelope = parse_envelope(row.result_json)
        assert envelope is not None
        assert envelope.terminal_id is None

    def test_a_skip_replays_a_failure_that_names_no_terminal(self, client):
        """A ``skip`` accepts the stored failure. That envelope names no terminal, so the
        replayed response names none, and the route writes nothing."""
        run_id = "run-skip-no-terminal"
        body = _body(env_vars=_env(run_id))
        _register_run(run_id)
        fingerprint = _route_fingerprint(body)

        async def _run(*_args, **_kwargs):
            env = _env(run_id)
            script_runner.make_step_terminal_recorder(env)("terminal-a", fingerprint)
            settle = script_runner.record_step_completion(env)
            assert settle is not None
            settle("terminal-a", None, "the answer", None, None)
            raise TerminalLimitError("node is at CAO_MAX_TERMINALS")

        with patch(_RUN_STEP, new=AsyncMock(side_effect=_run)):
            assert client.post(TERMINALS_RUN_STEP_ROUTE, json=body).status_code == 429

        halted = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        assert halted.status_code == 409
        assert halted.json()["detail"]["rule"] == HaltRule.OUTCOME_FAILED.value

        workflow_journal.apply_decisions(run_id, {"s1": "skip"})
        before = _raw_row(run_id)
        with patch(_RUN_STEP, new=AsyncMock(return_value=_ok_result())) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["replayed"] is True
        assert data["terminal_id"] is None
        assert data["status"] == "failed"
        m_run.assert_not_awaited()
        assert _raw_row(run_id) == before


class TestProducesInAScript:
    """``produces`` from the author's call to the journal and back (#639).

    The real client, route, ``run_agent_step``, journal and replay gate run; only the
    terminal and the socket are faked.
    """

    @pytest.fixture
    def run(self, client, tmp_path, monkeypatch):
        """A live script run in ``tmp_path`` whose client posts to the test server."""
        run_id = "run-produces"
        _register_run(run_id, spec_snapshot=_guarded_snapshot(), working_directory=str(tmp_path))
        monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", run_id)
        monkeypatch.setenv("CAO_WORKFLOW_GENERATION", "1")
        monkeypatch.setenv("CAO_API_BASE_URL", "http://localhost")

        def post(url, body, timeout=None, bearer=None):
            response = client.post(url.removeprefix("http://localhost"), json=body)
            return SimpleNamespace(status=response.status_code, body=response.text)

        monkeypatch.setattr(cao_workflow, "_post", post)
        return run_id

    @staticmethod
    @contextlib.contextmanager
    def _agent(writes=lambda: None):
        create, send, *others = _patch_terminal_layer()
        with create as created, send as prompt:
            prompt.side_effect = lambda *args, **kwargs: writes()
            with contextlib.ExitStack() as stack:
                for other in others:
                    stack.enter_context(other)
                yield created

    @pytest.mark.parametrize("surface", ["step", "run_step"])
    def test_the_failure_reads_the_same_everywhere_and_never_replays(
        self, client, tmp_path, run, surface
    ):
        (tmp_path / "plan.md").write_text("the plan of an earlier run")
        policy = {"recovery": "idempotent"} if surface == "step" else {}

        def call():
            return getattr(cao_workflow, surface)(
                "kiro_cli", "developer", "plan it", step_id="s1", produces=["plan.md"], **policy
            )

        with self._agent(), pytest.raises(cao_workflow.ShimHTTPError) as failed:
            call()
        assert failed.value.status == 502
        assert "(produces_failed)" in str(failed.value)
        assert "'plan.md': unchanged since the step began" in str(failed.value)

        row = workflow_journal.get_step(run, "s1")
        assert (row.state, row.error_kind) == ("failed", "produces_failed")
        live = client.get(f"/workflows/runs/{run}").json()["steps"][0]
        record = workflow_service.run_registry.pop(run)
        cold = client.get(f"/workflows/runs/{run}").json()["steps"][0]
        for step in (live, cold):
            assert (step["state"], step["error_kind"]) == ("failed", "produces_failed")

        workflow_service.run_registry[run] = record
        with self._agent() as created, pytest.raises(cao_workflow.ShimHTTPError) as halted:
            call()
        assert halted.value.status == 409
        assert "(decision_required)" in str(halted.value)
        created.assert_not_awaited()

    def test_the_failure_says_what_the_agent_answered(self, client, run):
        """The terminal is gone, so the answer is what says why the file is missing. It is
        stored where a provider error is stored, and a secret in it is stored nowhere."""
        secret = "ghp_" + "a1B2" * 9
        answer = f"I could not write plan.md: access denied for {secret}"
        with (
            self._agent(),
            patch(f"{_AGENT_STEP}.terminal_service.get_output", return_value=answer),
            pytest.raises(cao_workflow.ShimHTTPError) as failed,
        ):
            cao_workflow.run_step(
                "kiro_cli", "developer", "plan it", step_id="s1", produces=["plan.md"]
            )

        row = workflow_journal.get_step(run, "s1")
        live = client.get(f"/workflows/runs/{run}").json()["steps"][0]
        workflow_service.run_registry.pop(run)
        cold = client.get(f"/workflows/runs/{run}").json()["steps"][0]
        for error in (str(failed.value), row.error, live["error"], cold["error"]):
            assert "'plan.md': missing" in error
            assert "I could not write plan.md: access denied for " in error
            assert secret not in error

    @pytest.mark.parametrize("kind", ["produces_failed", "timeout"])
    def test_a_rerun_never_stores_the_output_of_the_failed_attempt(self, tmp_path, run, kind):
        """The first agent returns its output with ``workflow_return`` and the step fails.
        After a timeout the agent still runs, so its output can arrive later than the failure.
        """
        plan = tmp_path / "plan.md"

        def attempt():
            return cao_workflow.run_step(
                "kiro_cli", "developer", "plan it", step_id="s1", timeout=0.01, produces=["plan.md"]
            )

        def returns_output():
            from cli_agent_orchestrator.services.step_output_store import record_step_output

            record_step_output(run, "s1", {"verdict": "of attempt 1"})

        if kind == "timeout":
            with (
                self._agent(),
                patch(
                    f"{_AGENT_STEP}.status_monitor.get_status",
                    return_value=TerminalStatus.PROCESSING,
                ),
                pytest.raises(cao_workflow.ShimHTTPError, match="timeout"),
            ):
                attempt()
            returns_output()
        else:
            with (
                self._agent(writes=returns_output),
                pytest.raises(cao_workflow.ShimHTTPError, match="produces_failed"),
            ):
                attempt()

        workflow_journal.apply_decisions(run, {"s1": "rerun"})
        with self._agent(writes=lambda: plan.write_text("new")):
            assert attempt().status == "completed"
        row = workflow_journal.get_step(run, "s1")
        assert (row.state, row.attempts, row.output_json) == ("completed", 2, None)

    @pytest.mark.parametrize("replay_first", [False, True])
    def test_a_refused_rerun_does_not_publish_an_earlier_attempts_output(
        self, tmp_path, run, replay_first
    ):
        from cli_agent_orchestrator.services.step_output_store import record_step_output

        plan = tmp_path / "plan.md"

        def call():
            return cao_workflow.run_step(
                "kiro_cli", "developer", "draft", step_id="s1", produces=["plan.md"]
            )

        def write():
            plan.write_text("original")
            record_step_output(run, "s1", {"version": "old"})

        with self._agent(writes=write):
            call()
        assert workflow_journal.get_step(run, "s1").output_json is not None
        if replay_first:
            with self._agent() as created:
                call()
            created.assert_not_awaited()

        plan.unlink()
        plan.mkdir()
        workflow_journal.apply_decisions(run, {"s1": "rerun"})
        with (
            self._agent() as created,
            pytest.raises(cao_workflow.ShimHTTPError, match="produces_failed"),
        ):
            call()
        created.assert_not_awaited()
        assert workflow_journal.get_step(run, "s1").output_json is None
        assert workflow_service.run_registry[run].step_states["s1"].output is None
        assert script_runner.step_output_store.get(run, "s1") is None

    def test_refused_overlap_preserves_the_active_terminals_output(self, client, tmp_path, run):
        from cli_agent_orchestrator.services.step_output_store import record_step_output

        plan = tmp_path / "plan"

        def call():
            body = _body(env_vars=_env(run), produces=["plan"], recovery="idempotent")
            return client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        def first():
            plan.write_text("one")
            record_step_output(run, "s1", {"version": 1})

        with self._agent(writes=first):
            assert call().status_code == 200
        assert call().json()["replayed"]
        workflow_journal.apply_decisions(run, {"s1": "rerun"})

        def second():
            output = record_step_output(run, "s1", {"version": 2})
            plan.unlink()
            plan.mkdir()
            # A concurrent retry cannot start a terminal. Its failure must
            # not discard the result waiting for this terminal to settle.
            assert call().status_code == 502
            assert script_runner.step_output_store.get(run, "s1") is output
            workflow_journal.apply_decisions(run, {"s1": "rerun"})
            assert call().status_code == 502
            assert script_runner.step_output_store.get(run, "s1") is output
            plan.rmdir()
            plan.write_text("two")

        with self._agent(writes=second) as created:
            assert call().status_code == 200
        created.assert_awaited_once()
        row = workflow_journal.get_step(run, "s1")
        assert json.loads(row.output_json) == {"version": 2}

    def test_a_rerun_needs_the_finished_files_deleted_or_changed(self, tmp_path, run):
        """The way out that the authoring guide names for a step that wrote only some files."""
        first, second = tmp_path / "first.md", tmp_path / "second.md"

        def rerun(writes):
            workflow_journal.apply_decisions(run, {"s1": "rerun"})
            return attempt(writes)

        def attempt(writes):
            with self._agent(writes):
                return cao_workflow.step(
                    "kiro_cli",
                    "developer",
                    "write both",
                    step_id="s1",
                    recovery="idempotent",
                    produces=["first.md", "second.md"],
                )

        with pytest.raises(cao_workflow.ShimHTTPError, match="'second.md': missing"):
            attempt(lambda: first.write_text("first"))
        with pytest.raises(cao_workflow.ShimHTTPError, match="'first.md': unchanged"):
            rerun(lambda: second.write_text("second"))

        first.unlink()
        second.unlink()
        handle = rerun(lambda: (first.write_text("first"), second.write_text("second")))
        assert (handle.status, handle.replayed) == ("completed", False)

    @pytest.mark.parametrize(
        ("damage", "rule"),
        [
            ("delete", "produces_missing"),
            ("truncate", "produces_changed"),
            ("replace", "produces_changed"),
            ("outside", "produces_unreadable"),
        ],
    )
    def test_replay_checks_the_recorded_bytes_before_returning(
        self, client, tmp_path, run, damage, rule
    ):
        plan = tmp_path / "plan.md"

        def call():
            return client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run), produces=["plan.md"], recovery="idempotent"),
            )

        with self._agent(writes=lambda: plan.write_text("new")):
            assert call().json()["replayed"] is False
        before = _raw_row(run)
        plan.unlink()
        if damage == "truncate":
            plan.touch()
        elif damage == "replace":
            plan.write_text("old")
        elif damage == "outside":
            plan.symlink_to(tmp_path.parent / "outside")
        with self._agent() as created:
            halted = call()
            assert halted.status_code == 409
            detail = halted.json()["detail"]
            assert (detail["kind"], detail["rule"]) == ("decision_required", rule)
            assert "produces[0]" in detail["message"]
            assert "plan.md" not in halted.text and str(tmp_path) not in halted.text
            assert _raw_row(run) == before
            plan.unlink(missing_ok=True)
            plan.write_text("new")
            assert call().json()["replayed"] is True
        created.assert_not_awaited()

    @pytest.mark.parametrize("nested", [False, True])
    def test_later_writer_supersedes_only_the_file_it_changed(self, client, tmp_path, run, nested):
        root = tmp_path / "docs" if nested else tmp_path
        root.mkdir(exist_ok=True)
        plan, notes = root / "plan.md", tmp_path / "notes.md"

        def call(step_id):
            if step_id == "z-draft":
                files = ["notes.md", str(plan.relative_to(tmp_path))]
                directory = tmp_path
            else:
                files, directory = ["./plan.md"], root
            return client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(
                    env_vars=_env(run, step_id), produces=files, working_directory=str(directory)
                ),
            )

        with self._agent(writes=lambda: (plan.write_text("one"), notes.write_text("note"))):
            assert call("z-draft").status_code == 200
        with self._agent(writes=lambda: plan.write_text("two")):
            assert call("a-edit").status_code == 200
        with self._agent() as created:
            assert call("z-draft").json()["replayed"]
            assert call("a-edit").json()["replayed"]
            notes.unlink()
            assert call("z-draft").json()["detail"]["rule"] == "produces_missing"
            # Accepting the missing notes must not accept an earlier version of the plan.
            prior = workflow_journal.apply_decisions(run, {"z-draft": "skip"})
            assert call("z-draft").json()["replayed"]
            plan.write_text("one")
            detail = call("z-draft").json()["detail"]
            assert (detail["rule"], detail["step_id"]) == ("produces_changed", "a-edit")
            workflow_journal.revoke_unconsumed_decisions(run, prior)
            notes.write_text("note")
            assert call("z-draft").json()["detail"]["step_id"] == "a-edit"
        created.assert_not_awaited()

        # Only the explicitly authorized writer runs, exactly once.
        workflow_journal.apply_decisions(run, {"a-edit": "rerun"})
        with self._agent(writes=lambda: plan.write_text("new")) as created:
            assert call("z-draft").json()["replayed"]
            assert not call("a-edit").json()["replayed"]
            assert call("z-draft").json()["replayed"]
            assert call("a-edit").json()["replayed"]
        created.assert_awaited_once()
        assert workflow_journal.get_step(run, "a-edit").attempts == 2

    @pytest.mark.parametrize("preflight", [None, "plan.md", "notes.md"])
    @pytest.mark.parametrize("new_plan", ["draft", "new draft"])
    def test_rerunning_an_earlier_writer_invalidates_the_old_edit(
        self, client, tmp_path, run, preflight, new_plan
    ):
        plan, notes = tmp_path / "plan.md", tmp_path / "notes.md"

        def call(step_id):
            paths = ["plan.md", "notes.md"] if step_id == "draft" else ["plan.md"]
            return client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run, step_id), produces=paths),
            )

        with self._agent(writes=lambda: (plan.write_text("draft"), notes.write_text("notes"))):
            assert call("draft").status_code == 200
        with self._agent(writes=lambda: plan.write_text("edited")):
            assert call("edit").status_code == 200

        if preflight:
            refused = tmp_path / preflight
            original = refused.read_bytes()
            refused.unlink()
            refused.mkdir()
            with self._agent() as created:
                workflow_journal.apply_decisions(run, {"draft": "rerun"})
                failed = call("draft")
                assert failed.status_code == 502
                assert failed.json()["detail"]["kind"] == "produces_failed"
            created.assert_not_awaited()
            failed_step = workflow_journal.get_step(run, "draft")
            assert step_effects.observed_files(failed_step) is None
            refused.rmdir()
            refused.write_bytes(original)

        workflow_journal.apply_decisions(run, {"draft": "rerun"})
        with self._agent(writes=lambda: (plan.write_text(new_plan), notes.write_text("new notes"))):
            assert call("draft").json()["replayed"] is False

        # Even byte-identical draft content cannot prove the old edit ran last.
        with self._agent() as created:
            halted = call("edit")
            assert halted.status_code == 409
            detail = halted.json()["detail"]
            assert (detail["rule"], detail["step_id"]) == ("produces_unverifiable", "edit")
        created.assert_not_awaited()

        workflow_journal.apply_decisions(run, {"edit": "rerun"})
        with self._agent(writes=lambda: plan.write_text("new edit")):
            assert call("edit").json()["replayed"] is False
        with self._agent() as created:
            assert call("draft").json()["replayed"]
            assert call("edit").json()["replayed"]
        created.assert_not_awaited()

    @pytest.mark.parametrize("rewritten", [False, True])
    def test_skipping_a_failed_draft_cannot_hide_an_earlier_rewrite(
        self, client, tmp_path, run, rewritten
    ):
        plan, notes = tmp_path / "plan.md", tmp_path / "notes.md"

        def call(name):
            files = ["plan.md", "notes.md"] if name == "draft" else ["plan.md"]
            return client.post(
                TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=_env(run, name), produces=files)
            )

        def decide(action):
            workflow_service.run_registry[run].step_states.clear()
            workflow_journal.apply_decisions(run, {"draft": action})

        with self._agent(writes=lambda: (plan.write_text("one"), notes.write_text("note"))):
            assert call("draft").status_code == 200
        with self._agent(writes=lambda: plan.write_text("two")):
            assert call("edit").status_code == 200

        if rewritten:
            # The draft writes exactly the bytes the edit had produced.
            plan.unlink()
            decide("rerun")
            with self._agent(writes=lambda: (plan.write_text("two"), notes.write_text("new"))):
                assert call("draft").json()["replayed"] is False
            assert call("edit").status_code == 409

        notes.unlink()
        notes.mkdir()
        with self._agent() as created:
            for _ in range(2):
                decide("rerun")
                assert call("draft").status_code == 502
            notes.rmdir()
            notes.write_text("restored")
            decide("skip")
            assert call("draft").json()["status"] == "failed"
            edit = call("edit")
            if rewritten:
                assert edit.status_code == 409
                detail = edit.json()["detail"]
                assert (detail["rule"], detail["step_id"]) == ("produces_unverifiable", "edit")
            else:
                assert edit.json()["replayed"] is True
        created.assert_not_awaited()

    @pytest.mark.parametrize("rewritten", [False, True])
    @pytest.mark.parametrize("fail", [False, True])
    def test_redirected_draft_preserves_the_order_at_its_old_target(
        self, client, tmp_path, run, rewritten, fail
    ):
        plan, alias = tmp_path / "plan", tmp_path / "alias"
        alias.symlink_to("plan")

        def call(step):
            path = "alias" if step == "draft" else "plan"
            return client.post(
                TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=_env(run, step), produces=[path])
            )

        with self._agent(writes=lambda: alias.write_text("one")):
            assert call("draft").status_code == 200
        with self._agent(writes=lambda: plan.write_text("two")):
            assert call("edit").status_code == 200
        if rewritten:
            plan.unlink()
            workflow_journal.apply_decisions(run, {"draft": "rerun"})
            with self._agent(writes=lambda: alias.write_text("two")):
                assert call("draft").status_code == 200

        alias.unlink()
        alias.symlink_to("other")
        workflow_journal.apply_decisions(run, {"draft": "rerun"})
        with self._agent(writes=lambda: None if fail else alias.write_text("elsewhere")):
            assert call("draft").status_code == (502 if fail else 200)
        if fail:
            workflow_journal.apply_decisions(run, {"draft": "skip"})
        with self._agent() as created:
            if fail:
                assert call("draft").json()["status"] == "failed"
            edit = call("edit")
            if rewritten:
                assert edit.status_code == 409
                assert edit.json()["detail"]["rule"] == "produces_unverifiable"
            else:
                assert edit.json()["replayed"] is True
        created.assert_not_awaited()

    def test_skip_after_a_refused_preflight_still_requires_the_original_target(
        self, client, tmp_path, run
    ):
        alias, notes = tmp_path / "alias", tmp_path / "notes"
        alias.symlink_to("original")

        def call():
            return client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run), produces=["alias", "notes"]),
            )

        with self._agent(writes=lambda: (alias.write_text("one"), notes.write_text("two"))):
            assert call().status_code == 200
        alias.unlink()
        alias.symlink_to("other")
        alias.write_text("one")
        notes.unlink()
        notes.mkdir()
        with self._agent() as created:
            workflow_journal.apply_decisions(run, {"s1": "rerun"})
            assert call().status_code == 502
            notes.rmdir()
            notes.write_text("two")
            workflow_journal.apply_decisions(run, {"s1": "skip"})
            halted = call()
            assert halted.status_code == 409
            assert halted.json()["detail"]["rule"] == "produces_unverifiable"
            alias.unlink()
            alias.symlink_to("original")
            assert call().json()["status"] == "failed"
        created.assert_not_awaited()

    @pytest.mark.parametrize("existing_link", [False, True])
    def test_changed_target_during_a_step_fails_even_inside_the_directory(
        self, client, tmp_path, run, existing_link
    ):
        plan = tmp_path / "plan.md"
        if existing_link:
            (tmp_path / "original").write_text("old")
            plan.symlink_to("original")

        def redirect():
            (tmp_path / "replacement").write_text("new")
            plan.unlink(missing_ok=True)
            plan.symlink_to("replacement")

        with self._agent(writes=redirect):
            response = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run), produces=["plan.md"]),
            )
        assert response.status_code == 502
        detail = response.json()["detail"]
        assert detail["kind"] == "produces_failed"
        assert "changed target" in detail["message"]
        assert workflow_journal.get_step(run, "s1").state == "failed"

    def test_skip_accepts_a_gap_between_ordered_writes_only_once(self, client, tmp_path, run):
        plan = tmp_path / "plan.md"

        def call(name):
            return client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run, name), produces=["plan.md"]),
            )

        with self._agent(writes=lambda: plan.write_text("one")):
            assert call("draft").status_code == 200
        plan.write_text("manual edit")
        with self._agent(writes=lambda: plan.write_text("two")):
            assert call("edit").status_code == 200
        with self._agent() as created:
            detail = call("draft").json()["detail"]
            assert (detail["rule"], detail["step_id"]) == ("produces_unverifiable", "edit")
            prior = workflow_journal.apply_decisions(run, {detail["step_id"]: "skip"})
            assert call("draft").json()["replayed"]
            assert call("edit").json()["replayed"]
            workflow_journal.revoke_unconsumed_decisions(run, prior)
            assert call("draft").status_code == 409
        created.assert_not_awaited()

    def test_a_rerun_by_an_older_server_leaves_stale_evidence(
        self, client, tmp_path, run, _isolated_journal
    ):
        plan = tmp_path / "plan.md"

        def call(name):
            return client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run, name), produces=["plan.md"]),
            )

        with self._agent(writes=lambda: plan.write_text("one")):
            assert call("draft").status_code == 200
        with self._agent(writes=lambda: plan.write_text("two")):
            assert call("edit").status_code == 200
        # Older upserts increment attempts and leave the new effects column untouched.
        with closing_transaction(sqlite3.connect(_isolated_journal)) as conn:
            conn.execute("UPDATE workflow_run_step SET attempts=attempts+1 WHERE step_id='edit'")
        with self._agent() as created:
            for name in ("draft", "edit"):
                detail = call(name).json()["detail"]
                assert (detail["rule"], detail["step_id"]) == ("produces_unverifiable", "edit")
            for suffix in ("", "/result"):
                response = client.get(f"/workflows/runs/{run}{suffix}")
                steps = {step["id"]: step for step in response.json()["steps"]}
                assert "produces" in steps["draft"] and "produces" not in steps["edit"]
        created.assert_not_awaited()

    @pytest.mark.parametrize("shared", [False, True])
    def test_each_declared_name_stays_bound_to_its_target(self, client, tmp_path, run, shared):
        plan, notes = tmp_path / "plan.md", tmp_path / "notes.md"
        plan.symlink_to("left")
        notes.symlink_to("left" if shared else "right")

        def call(*paths):
            return client.post(
                TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=_env(run), produces=paths)
            )

        with self._agent(writes=lambda: (plan.write_text("one"), notes.write_text("two"))):
            assert call("plan.md", "notes.md").status_code == 200
        step = client.get(f"/workflows/runs/{run}").json()["steps"][0]
        assert {file["path"] for file in step["produces"]} == {"plan.md", "notes.md"}
        with self._agent() as created:
            assert call("notes.md", "plan.md").json()["replayed"]
            plan.unlink()
            notes.unlink()
            plan.symlink_to("right")
            notes.symlink_to("left")
            assert call("plan.md", "notes.md").json()["detail"]["rule"] == "produces_unverifiable"
        created.assert_not_awaited()

    def test_completion_keeps_the_checked_bytes_and_reports_only_the_redacted_name_and_size(
        self, client, tmp_path, run
    ):
        secret = "ghp_" + "a1B2" * 9
        plan = tmp_path / (secret + ".md")
        body = _body(env_vars=_env(run), produces=[plan.name])
        from cli_agent_orchestrator.services import agent_step

        check = agent_step._failed_produces

        def change_after_check(*args):
            failures = check(*args)
            plan.write_text("edited")
            return failures

        with (
            self._agent(writes=lambda: plan.write_text("new")),
            patch.object(agent_step, "_failed_produces", side_effect=change_after_check),
        ):
            assert client.post(TERMINALS_RUN_STEP_ROUTE, json=body).status_code == 200
        digest = hashlib.sha256(b"new").hexdigest()
        raw = workflow_journal.get_step(run, "s1").effects_json
        assert digest in raw and secret not in raw and str(tmp_path) not in raw
        with self._agent() as created:
            halted = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
            assert halted.json()["detail"]["rule"] == "produces_changed"
            assert digest not in halted.text and secret not in halted.text
        created.assert_not_awaited()

        record = workflow_service.run_registry[run]
        expected = script_runner._build_steps(record)[0].model_dump()["produces"]
        assert expected[0]["size"] == 3 and "REDACTED" in expected[0]["path"]
        assert set(expected[0]) == {"path", "size"}
        for suffix in ("", "", "/result"):
            response = client.get(f"/workflows/runs/{run}{suffix}")
            assert response.json()["steps"][0]["produces"] == expected
            assert digest not in response.text and secret not in response.text
            workflow_service.run_registry.pop(run, None)

    def test_a_skip_accepts_the_result_for_one_drive_only(self, client, tmp_path, run):
        plan = tmp_path / "plan.md"
        body = _body(env_vars=_env(run), produces=["plan.md"])
        with self._agent(writes=lambda: plan.write_text("one")):
            assert client.post(TERMINALS_RUN_STEP_ROUTE, json=body).status_code == 200
        plan.unlink()
        prior = workflow_journal.apply_decisions(run, {"s1": "skip"})
        with self._agent() as created:
            assert client.post(TERMINALS_RUN_STEP_ROUTE, json=body).json()["replayed"]
            workflow_journal.revoke_unconsumed_decisions(run, prior)
            halted = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
            assert halted.json()["detail"]["rule"] == "produces_missing"
        created.assert_not_awaited()

    @pytest.mark.parametrize("conflict", ["corrupt", "read_error", "stale", "unrelated"])
    def test_replay_never_settles_on_an_evidence_read_race(
        self, client, tmp_path, run, _isolated_journal, monkeypatch, conflict
    ):
        plan = tmp_path / "plan.md"
        body = _body(env_vars=_env(run), produces=["plan.md"])
        with self._agent(writes=lambda: plan.write_text("one")):
            assert client.post(TERMINALS_RUN_STEP_ROUTE, json=body).status_code == 200
        if conflict == "corrupt":
            with closing_transaction(sqlite3.connect(_isolated_journal)) as conn:
                conn.execute("UPDATE workflow_run_step SET effects_json = '['")
        if conflict == "read_error":
            monkeypatch.setattr(
                workflow_journal, "get_effects", MagicMock(side_effect=sqlite3.Error)
            )
        read = step_effects.read_facts

        def during_read(*args):
            facts = read(*args)
            if conflict == "stale":
                workflow_service.update_run_generation(run, "2")
            if conflict == "unrelated":
                other = _body(env_vars=_env(run, "other"), produces=["other.md"])
                with self._agent(writes=lambda: (tmp_path / "other.md").write_text("two")):
                    assert client.post(TERMINALS_RUN_STEP_ROUTE, json=other).status_code == 200
            return facts

        before = _raw_row(run)
        monkeypatch.setattr(step_effects, "read_facts", during_read)
        with self._agent() as created:
            reply = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)
        created.assert_not_awaited()
        assert _raw_row(run) == before
        if conflict == "unrelated":
            assert reply.json()["replayed"]
        else:
            assert reply.status_code == 409
            if conflict != "stale":
                assert reply.json()["detail"]["rule"] == "produces_unverifiable"

    def test_a_skipped_failure_does_not_own_an_earlier_steps_file(self, client, tmp_path, run):
        plan = tmp_path / "plan.md"

        def call(name):
            return client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(env_vars=_env(run, name), produces=["plan.md"]),
            )

        with self._agent(writes=lambda: plan.write_text("one")):
            assert call("draft").status_code == 200
            assert call("edit").status_code == 502
        with self._agent() as created:
            assert call("draft").json()["detail"]["rule"] == "produces_unverifiable"
            workflow_journal.apply_decisions(run, {"edit": "skip"})
            assert call("draft").json()["replayed"]
            assert call("edit").json()["status"] == "failed"
            plan.unlink()
            assert call("draft").json()["detail"]["rule"] == "produces_missing"
        created.assert_not_awaited()

    def test_an_old_row_without_evidence_keeps_its_replay_contract(self, client, tmp_path, run):
        body = _body(env_vars=_env(run), produces=["missing.md"])
        with self._agent() as created:
            # Model an entry saved by a server that checked produces only on execution.
            fp = _route_fingerprint(body, effective_working_directory=str(tmp_path))
            _seed_step(run, fingerprint=fp, envelope=_envelope())
            assert client.post(TERMINALS_RUN_STEP_ROUTE, json=body).json()["replayed"]
        created.assert_not_awaited()

    def test_a_result_never_replays_for_another_list_of_files(self, tmp_path, run):
        """The list decides what was checked, so a changed one is another call. The same
        files in another order still name the same call."""

        def call(*files):
            return cao_workflow.run_step(
                "kiro_cli", "developer", "write the files", step_id="s1", produces=list(files)
            )

        with self._agent(writes=lambda: [(tmp_path / name).write_text("new") for name in "ab"]):
            assert call("a", "b").replayed is False
        with self._agent() as created:
            assert call("b", "a").replayed is True
            for files in (("a",), ("a", "c"), ("a", "b", "c")):
                with pytest.raises(cao_workflow.ShimHTTPError, match="diverged") as halted:
                    call(*files)
                assert halted.value.status == 409
        created.assert_not_awaited()

    def test_a_result_from_a_server_without_the_check_needs_a_rerun(self, tmp_path, run):
        """A server from before ``produces`` ignored the field and stored an unchecked
        success. Such a row has the fingerprint of a call without the field."""

        def call(**declared):
            return cao_workflow.step(
                "kiro_cli",
                "developer",
                "plan it",
                step_id="s1",
                recovery="idempotent",
                **declared,
            )

        with self._agent():
            assert call().status == "completed"
        with self._agent() as created:
            with pytest.raises(cao_workflow.ShimHTTPError, match="diverged"):
                call(produces=["plan.md"])
        created.assert_not_awaited()

        workflow_journal.apply_decisions(run, {"s1": "rerun"})
        with self._agent(writes=lambda: (tmp_path / "plan.md").write_text("new")):
            rerun = call(produces=["plan.md"])
        assert (rerun.status, rerun.replayed) == ("completed", False)
        with self._agent() as created:
            assert call(produces=["plan.md"]).replayed is True
        created.assert_not_awaited()
