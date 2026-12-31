"""Tests for the combined POST /terminals/run-step endpoint (issue #312, N0).

Asserts the handler delegates to run_agent_step and maps domain failures to
HTTPException at the API boundary (SD-2.2 / project boundary-map rule).
"""

import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import BackgroundTasks

from cli_agent_orchestrator.constants import TERMINALS_RUN_STEP_ROUTE
from cli_agent_orchestrator.models.terminal import (
    AgentStepResult,
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.agent_step import StepExecutionError

_RUN_STEP = "cli_agent_orchestrator.api.main.run_agent_step"
_AGENT_STEP = "cli_agent_orchestrator.services.agent_step"
_NOTIFY_TERMINAL_ENDED = "cli_agent_orchestrator.api.main._notify_elastic_terminal_ended"
_PANE_WITHOUT_ANSWER = (
    Path(__file__).parents[1] / "providers" / "fixtures" / "claude_code_865_startup_idle.txt"
)


@pytest.fixture
def isolated_journal(tmp_path, monkeypatch):
    """Point the workflow journal at a temp DB for one test (issue #583).

    Any test here that drives a SCRIPT-TIER call both WRITES durable journal rows
    (``settlement-rewire``) and READS them back before dispatch
    (``run-step-replay-branch``), so against the developer's real database the
    first run leaves rows that change the verdict of the next one — the test would
    pass once and then fail on every subsequent local run. Isolation is what makes
    the assertion about the response, not about the machine's history.
    """
    from cli_agent_orchestrator.clients.database import (
        _migrate_workflow_run,
        _migrate_workflow_run_step,
    )

    monkeypatch.setattr(
        "cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db", raising=True
    )
    _migrate_workflow_run()
    _migrate_workflow_run_step()


def _body(**overrides):
    base = {"provider": "kiro_cli", "agent": "developer", "prompt": "do it"}
    base.update(overrides)
    return base


class TestRunStepEndpoint:
    """Exercise step dispatch and HTTP failure responses."""

    def test_happy_path_returns_result(self, client):
        result = AgentStepResult(
            terminal_id="abc12345",
            last_message="all done",
            status=TerminalStatus.COMPLETED,
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())

        assert resp.status_code == 200
        data = resp.json()
        assert data["terminal_id"] == "abc12345"
        assert data["last_message"] == "all done"
        assert data["status"] == "completed"
        # The handler forwarded the request fields to the substrate.
        kwargs = m_run.await_args.kwargs
        assert kwargs["provider"] == "kiro_cli"
        assert kwargs["agent"] == "developer"
        assert kwargs["prompt"] == "do it"
        assert kwargs["model"] is None

    def test_response_includes_memory_receipt_fields(self, client):
        memory_written = [{"key": "example", "scope": "global", "op": "created"}]
        result = AgentStepResult(
            terminal_id="abc12345",
            last_message="all done",
            status=TerminalStatus.COMPLETED,
            memory_written=memory_written,
            memory_receipt_error="memory_receipt_unavailable",
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())

        assert resp.status_code == 200
        assert resp.json()["memory_written"] == memory_written
        assert resp.json()["memory_receipt_error"] == "memory_receipt_unavailable"

    @pytest.mark.parametrize("torn_down", [True, False])
    def test_response_reports_torn_down_from_the_step(self, client, torn_down):
        """Issue #1203: the response states whether the server deleted the worker."""
        result = AgentStepResult(
            terminal_id="abc12345",
            last_message="all done",
            status=TerminalStatus.COMPLETED,
            torn_down=torn_down,
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())

        assert resp.status_code == 200
        assert resp.json()["torn_down"] is torn_down

    def test_model_forwarded_to_substrate(self, client):
        result = AgentStepResult(
            terminal_id="abc12345", last_message="all done", status=TerminalStatus.COMPLETED
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(model="fable-5"))

        assert resp.status_code == 200
        assert m_run.await_args.kwargs["model"] == "fable-5"

    def test_waiting_options_forwarded_and_reported(self, client):
        result = AgentStepResult(
            terminal_id="abc12345",
            last_message="all done",
            status=TerminalStatus.COMPLETED,
            waited_seconds=12.5,
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as run_step:
            response = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(timeout_excludes_waiting=True, max_waiting=30),
            )

        assert response.status_code == 200
        assert response.json()["waited_seconds"] == 12.5
        assert run_step.await_args.kwargs["timeout_excludes_waiting"] is True
        assert run_step.await_args.kwargs["max_waiting"] == 30

    @pytest.mark.parametrize(
        "overrides",
        [
            {"max_waiting": 30},
            {"timeout_excludes_waiting": True, "max_waiting": 0},
        ],
    )
    def test_invalid_waiting_options_return_422(self, client, overrides):
        with patch(_RUN_STEP, new=AsyncMock()) as run_step:
            response = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(**overrides))

        assert response.status_code == 422
        run_step.assert_not_awaited()

    def test_successful_one_shot_schedules_elastic_terminal_ended_signal(self):
        from cli_agent_orchestrator.api import main

        background_tasks = BackgroundTasks()
        with patch(_NOTIFY_TERMINAL_ENDED) as notify:
            main._schedule_elastic_terminal_ended(
                background_tasks,
                "abc12345",
                teardown=True,
                reuse_terminal_id=None,
            )

        assert len(background_tasks.tasks) == 1
        task = background_tasks.tasks[0]
        assert task.func is notify
        assert task.args == ("abc12345",)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"teardown": False},
            {"reuse_terminal_id": "abc12345"},
        ],
    )
    def test_live_or_reused_terminal_does_not_signal_terminal_ended(self, overrides):
        from cli_agent_orchestrator.api import main

        background_tasks = BackgroundTasks()
        with patch(_NOTIFY_TERMINAL_ENDED) as notify:
            main._schedule_elastic_terminal_ended(
                background_tasks,
                "abc12345",
                teardown=overrides.get("teardown", True),
                reuse_terminal_id=overrides.get("reuse_terminal_id"),
            )

        assert background_tasks.tasks == []
        notify.assert_not_called()

    def test_elastic_terminal_ended_signal_uses_release_token(self, monkeypatch):
        from cli_agent_orchestrator.api import main
        from cli_agent_orchestrator.services import terminal_service

        monkeypatch.setenv("CAO_ELASTIC_WORKER_ID", "deadbeef")
        monkeypatch.setenv("CAO_ELASTIC_BROKER_URL", "http://broker:9890/")
        monkeypatch.setenv("CAO_ELASTIC_RELEASE_TOKEN", "release-token")
        response = Mock(status_code=200)

        with patch.object(terminal_service.requests, "post", return_value=response) as post:
            main._notify_elastic_terminal_ended("abc12345")

        post.assert_called_once_with(
            "http://broker:9890/workers/deadbeef/terminal-ended",
            json={"terminal_id": "abc12345"},
            headers={"X-CAO-Release-Token": "release-token"},
            timeout=5.0,
        )
        response.raise_for_status.assert_called_once_with()

    @pytest.mark.parametrize(
        "bad_model",
        [
            "fable-5\nrm -rf /",  # newline -- delivery hazard, not word-splitting
            "fable\x00-5",  # NUL
            "fable 5",  # whitespace
            "fable;5",  # shell metacharacter
            "x" * 129,  # exceeds MODEL_ID_MAX_LEN (128)
        ],
    )
    def test_invalid_model_returns_422_and_never_reaches_the_substrate(self, client, bad_model):
        """PR #501 review: a control character/newline/metacharacter in
        model must be rejected at the request boundary, not merely arrive
        shlex-quoted at a provider's launch command."""
        with patch(_RUN_STEP, new=AsyncMock()) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(model=bad_model))

        assert resp.status_code == 422
        m_run.assert_not_awaited()

    def test_valid_model_with_slash_and_dots_is_accepted(self, client):
        """OpenCode's "vendor/model" form, and dotted version suffixes, must
        not be rejected by the boundary check."""
        result = AgentStepResult(
            terminal_id="abc12345", last_message="all done", status=TerminalStatus.COMPLETED
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as m_run:
            resp = client.post(
                TERMINALS_RUN_STEP_ROUTE, json=_body(model="anthropic/claude-3.5-sonnet")
            )

        assert resp.status_code == 200
        assert m_run.await_args.kwargs["model"] == "anthropic/claude-3.5-sonnet"

    def test_explicit_model_null_is_accepted_same_as_omitted(self, client):
        """Regression: Pydantic v2 does not run field_validators on a field
        that falls back to its default (validate_default=False, the
        default) -- so `model` omitted entirely never exercises
        validate_model's `if v is None` branch. An explicit `"model": null`
        in the request body does exercise it, and must be accepted exactly
        like omitting the field."""
        result = AgentStepResult(
            terminal_id="abc12345", last_message="all done", status=TerminalStatus.COMPLETED
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(model=None))

        assert resp.status_code == 200
        assert m_run.await_args.kwargs["model"] is None

    def test_matching_v2_reuse_constraints_are_forwarded(self, client):
        result = AgentStepResult(
            terminal_id="existing-v2",
            last_message="all done",
            status=TerminalStatus.COMPLETED,
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as m_run:
            resp = client.post(
                TERMINALS_RUN_STEP_ROUTE,
                json=_body(reuse_terminal_id="existing-v2", engine="v2"),
            )

        assert resp.status_code == 200
        kwargs = m_run.await_args.kwargs
        assert kwargs["reuse_terminal_id"] == "existing-v2"
        assert kwargs["engine"] == "v2"

    def test_invalid_engine_is_422(self, client):
        with patch(_RUN_STEP, new=AsyncMock()) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(engine="v4"))

        assert resp.status_code == 422
        m_run.assert_not_awaited()

    def test_timeout_maps_to_504_with_structured_terminal_id(self, client):
        with patch(
            _RUN_STEP,
            new=AsyncMock(
                side_effect=StepExecutionError(
                    "terminal abc12345 did not complete",
                    kind="timeout",
                    terminal_id="abc12345",
                )
            ),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 504
        # Structured detail carries terminal_id + kind as fields (no scraping).
        detail = resp.json()["detail"]
        assert detail["kind"] == "timeout"
        assert detail["terminal_id"] == "abc12345"

    def test_worker_error_maps_to_502_with_structured_terminal_id(self, client):
        """A crashed worker (kind='error') is a distinct status (502) from a
        timeout (504), so the caller can tell 'crashed' from 'ran long'."""
        with patch(
            _RUN_STEP,
            new=AsyncMock(
                side_effect=StepExecutionError(
                    "terminal abc12345 reached ERROR status",
                    kind="error",
                    terminal_id="abc12345",
                )
            ),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 502
        detail = resp.json()["detail"]
        assert detail["kind"] == "error"
        assert detail["terminal_id"] == "abc12345"

    def test_provider_error_maps_to_502_with_structured_kind(self, client):
        with patch(
            _RUN_STEP,
            new=AsyncMock(
                side_effect=StepExecutionError(
                    "provider error (api_error) from codex: 401 invalid_api_key",
                    kind="provider_error",
                    terminal_id="abc12345",
                )
            ),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 502
        detail = resp.json()["detail"]
        assert detail["kind"] == "provider_error"
        assert detail["terminal_id"] == "abc12345"

    def test_value_error_maps_to_404(self, client):
        with patch(_RUN_STEP, new=AsyncMock(side_effect=ValueError("Terminal 'x' not found"))):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 404

    def test_unexpected_error_maps_to_500(self, client):
        with patch(_RUN_STEP, new=AsyncMock(side_effect=RuntimeError("boom"))):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 500
        assert "boom" in resp.json()["detail"]

    @pytest.mark.parametrize(
        ("exc", "expected_status"),
        [(TimeoutError("raw timeout"), 504), (RuntimeError("unexpected"), 500)],
    )
    def test_untyped_failure_settles_script_step_failed(
        self, client, monkeypatch, isolated_journal, exc, expected_status
    ):
        """Failures outside StepExecutionError must not leave a script step RUNNING."""
        from cli_agent_orchestrator.models.workflow import StepState
        from cli_agent_orchestrator.models.workflow_runtime import RunState
        from cli_agent_orchestrator.services import workflow_journal, workflow_service
        from cli_agent_orchestrator.services.script_runner import ScriptRunRecord

        # ONE RUN ID PER PARAMETRISATION (issue #583, unit ``run-step-replay-branch``).
        # Both cases settle a DURABLE journal row for their (run_id, step_id) key, and
        # a script-tier run-step call now consults the replay gate before dispatch —
        # so a shared key made the second case arrive at a row the first case had
        # already settled, and the gate correctly halted it (409
        # ``provenance_unverifiable``: settled, but with no current-scheme
        # fingerprint) instead of reaching the failure arm under test. Each case is
        # independent by intent; the shared key was invisible until the route became
        # journal-aware.
        run_id = f"run-bookkeeping-{type(exc).__name__.lower()}"
        env_vars = {
            "CAO_WORKFLOW_RUN_ID": run_id,
            "CAO_WORKFLOW_GENERATION": "1",
            "CAO_WORKFLOW_STEP_ID": "step-1",
        }
        record = ScriptRunRecord(
            run_id=run_id,
            workflow_name="wf",
            state=RunState.RUNNING,
            cancelled=False,
            current_step_id=None,
            step_states={},
            process=None,
            generation="1",
            started_at="2026-07-15T00:00:00Z",
            finished_at=None,
        )
        monkeypatch.setitem(workflow_service.run_registry, run_id, record)
        monkeypatch.setattr(workflow_journal, "append_step", lambda *args, **kwargs: None)
        monkeypatch.setattr(workflow_journal, "update_step", lambda *args, **kwargs: None)

        with (
            patch(
                "cli_agent_orchestrator.services.workflow_service.check_generation",
                return_value=None,
            ),
            patch(_RUN_STEP, new=AsyncMock(side_effect=exc)),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=env_vars))

        assert resp.status_code == expected_status
        step = record.step_states["step-1"]
        assert step.state == StepState.FAILED
        assert step.attempts == 1
        assert step.error == str(exc)

    def test_provider_error_settles_script_step_with_kind(
        self, client, monkeypatch, isolated_journal
    ):
        """The script path must persist the kind, not only return it over HTTP."""
        from cli_agent_orchestrator.models.workflow import StepState
        from cli_agent_orchestrator.models.workflow_runtime import RunState
        from cli_agent_orchestrator.services import workflow_journal, workflow_service
        from cli_agent_orchestrator.services.script_runner import ScriptRunRecord

        run_id = "run-provider-error-settlement"
        env_vars = {
            "CAO_WORKFLOW_RUN_ID": run_id,
            "CAO_WORKFLOW_GENERATION": "1",
            "CAO_WORKFLOW_STEP_ID": "step-1",
        }
        record = ScriptRunRecord(
            run_id=run_id,
            workflow_name="wf",
            state=RunState.RUNNING,
            cancelled=False,
            current_step_id=None,
            step_states={},
            process=None,
            generation="1",
            started_at="2026-07-15T00:00:00Z",
            finished_at=None,
        )
        workflow_journal.insert_run(
            run_id=run_id,
            workflow_name="wf",
            spec_snapshot="{}",
            inputs_json="{}",
            state=RunState.RUNNING.value,
            started_at="2026-07-15T00:00:00Z",
            tier="script",
        )
        monkeypatch.setitem(workflow_service.run_registry, run_id, record)
        monkeypatch.setattr(workflow_journal, "append_step", lambda *args, **kwargs: None)
        monkeypatch.setattr(workflow_journal, "update_step", lambda *args, **kwargs: None)

        error = StepExecutionError(
            "provider error (api_error) from codex",
            kind="provider_error",
            terminal_id="term-provider",
        )
        with (
            patch(
                "cli_agent_orchestrator.services.workflow_service.check_generation",
                return_value=None,
            ),
            patch(_RUN_STEP, new=AsyncMock(side_effect=error)),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=env_vars))

        assert resp.status_code == 502
        assert resp.json()["detail"]["kind"] == "provider_error"
        step = record.step_states["step-1"]
        assert step.state == StepState.FAILED
        assert step.error_kind == "provider_error"
        row = workflow_journal.get_step(run_id, "step-1")
        assert row is not None
        assert row.error_kind == "provider_error"

        inspection = client.get(f"/workflows/runs/{run_id}")
        assert inspection.status_code == 200
        assert inspection.json()["steps"][0]["error_kind"] == "provider_error"

        workflow_service.run_registry.pop(run_id)
        cold_inspection = client.get(f"/workflows/runs/{run_id}")
        assert cold_inspection.status_code == 200, cold_inspection.text
        assert cold_inspection.json()["steps"][0]["error_kind"] == "provider_error"

    def test_missing_required_field_is_422(self, client):
        # Pydantic request-model validation rejects a missing prompt.
        resp = client.post(TERMINALS_RUN_STEP_ROUTE, json={"provider": "p", "agent": "a"})
        assert resp.status_code == 422

    def test_use_worktree_defaults_to_false_and_is_forwarded(self, client):
        """issue #100 Phase 1: the field is unconditionally forwarded (not
        omitted-when-falsy like the Optional fields above), so a caller that
        never mentions it still gets an explicit False into run_agent_step --
        no ambiguity between 'not set' and 'set to false'."""
        result = AgentStepResult(
            terminal_id="abc12345", last_message="done", status=TerminalStatus.COMPLETED
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())

        assert resp.status_code == 200
        assert m_run.await_args.kwargs["use_worktree"] is False

    def test_use_worktree_true_is_forwarded(self, client):
        result = AgentStepResult(
            terminal_id="abc12345", last_message="done", status=TerminalStatus.COMPLETED
        )
        with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as m_run:
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(use_worktree=True))

        assert resp.status_code == 200
        assert m_run.await_args.kwargs["use_worktree"] is True

    def test_worktree_error_maps_to_400_not_500(self, client):
        """A working_directory that isn't a git repo (or a failed
        'git worktree add') is a client-input problem, not a server crash --
        distinct from the generic 500 fallback."""
        from cli_agent_orchestrator.services.worktree_service import WorktreeError

        with patch(
            _RUN_STEP,
            new=AsyncMock(side_effect=WorktreeError("'/tmp/x' is not inside a git repository")),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(use_worktree=True))

        assert resp.status_code == 400
        assert "not inside a git repository" in resp.json()["detail"]

    def test_terminal_input_blocked_error_maps_to_504_not_500(self, client):
        """Keep HTTP 504 and ``kind="timeout"`` for ERROR-state and bare-shell refusals.

        Explicit run-step handoffs pass ``OrchestrationType.HANDOFF``. A
        ``WAITING_USER_ANSWER`` refusal returns HTTP 409 with
        ``kind="waiting_user_answer"`` and the live worker's ``terminal_id``.

        :param client: Run-step API client.
        """
        with patch(
            _RUN_STEP,
            new=AsyncMock(
                side_effect=TerminalInputBlockedError(
                    "Terminal abc12345 provider is in ERROR state "
                    "(provider process may have exited). Refusing to deliver input."
                )
            ),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 504
        detail = resp.json()["detail"]
        assert detail["kind"] == "timeout"
        assert detail["terminal_id"] is None

    def test_handoff_dialog_refusal_reports_and_records_live_worker(self, client):
        """Identify the worker waiting for an answer in the response and the job.

        :param client: Run-step API client.
        """
        refusal = TerminalInputBlockedError(
            "dialog", reason=TerminalInputBlockedReason.WAITING_USER_ANSWER, terminal_id="abc12345"
        )
        job_id = "cafe1234" * 4
        body = _body(
            provider="claude_code",
            orchestration_type="handoff",
            delegation_message="do it",
            job_id=job_id,
        )
        with (
            patch(_RUN_STEP, side_effect=refusal),
            patch("cli_agent_orchestrator.api.main.upsert_handoff_result") as record,
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=body)

        assert resp.status_code == 409
        assert resp.json()["detail"] == {
            "message": "dialog",
            "kind": "waiting_user_answer",
            "terminal_id": "abc12345",
        }
        record.assert_called_with(job_id, "error", terminal_id="abc12345", error_message="dialog")

    def test_a_reused_kiro_terminal_still_being_checked_is_a_retryable_409(self, client):
        """#1074: a reused Kiro terminal whose identity check is still running
        refuses input as identity_pending. Nothing was typed and the same call
        can succeed once it is ready, so it is not reported as a timeout.

        :param client: Run-step API client.
        """

        refusal = TerminalInputBlockedError(
            "Terminal abc12345 has not passed its Kiro identity check yet. "
            "Retry when it is ready.",
            reason=TerminalInputBlockedReason.IDENTITY_PENDING,
        )
        with patch(_RUN_STEP, new=AsyncMock(side_effect=refusal)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(reuse_terminal_id="abc12345"))

        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert detail["terminal_id"] == "abc12345"
        assert (detail["kind"], detail["retryable"]) == ("identity_pending", True)
        assert "Retry when it is ready" in detail["message"]

    def test_a_reused_kiro_terminal_with_another_agent_is_a_409_that_is_not_retryable(self, client):
        """#1135: a person has to switch the agent back first, so a retry cannot help."""
        from cli_agent_orchestrator.models.terminal import TerminalInputBlockedReason
        from cli_agent_orchestrator.services.terminal_service import TerminalInputBlockedError

        refusal = TerminalInputBlockedError(
            "Terminal abc12345: The Kiro agent in this terminal is now 'Plan'",
            reason=TerminalInputBlockedReason.AGENT_CHANGED,
        )
        with patch(_RUN_STEP, new=AsyncMock(side_effect=refusal)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())

        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert (detail["kind"], detail["retryable"]) == ("agent_changed", False)
        assert "is now 'Plan'" in detail["message"]

    def test_a_reused_kiro_terminal_whose_init_ended_unverified_stays_504(self, client):
        """The permanent refusal is not retryable; it keeps the timeout shape."""
        from cli_agent_orchestrator.models.terminal import (
            ProviderExitedInputBlockedError,
            TerminalInputBlockedReason,
        )

        refusal = ProviderExitedInputBlockedError(
            "Terminal abc12345 failed deferred initialization (identity_unverified). "
            "Refusing to deliver input.",
            reason=TerminalInputBlockedReason.INIT_FAILED,
        )
        with patch(_RUN_STEP, new=AsyncMock(side_effect=refusal)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())

        assert resp.status_code == 504
        assert resp.json()["detail"]["kind"] == "timeout"


@pytest.mark.parametrize("description", [None, "", "  ", "Review code", "😀" * 65])
def test_run_step_description_forwarded(client, description):
    result = AgentStepResult(
        terminal_id="abcd1234", last_message="Done", status=TerminalStatus.COMPLETED
    )
    with patch(_RUN_STEP, new=AsyncMock(return_value=result)) as run:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(description=description))
    assert response.status_code == 200
    assert response.json()["last_message"] == "Done"
    assert run.call_args.kwargs["description"] == description


# ---------------------------------------------------------------------------
# produces=[...]: the step completes only if its files are new or changed (#639)
# ---------------------------------------------------------------------------
@contextmanager
def _faked_terminal(agent=lambda: None):
    """Run the real ``run_agent_step`` with only the terminal faked.

    ``agent`` runs when the prompt arrives, where a real agent would write its files.
    """
    terminal = f"{_AGENT_STEP}.terminal_service"
    created = SimpleNamespace(id="abc12345", provider="kiro_cli")
    with (
        patch(f"{terminal}.create_terminal", new=AsyncMock(return_value=created)) as create,
        patch(f"{terminal}.send_input", side_effect=lambda *args, **kwargs: agent()),
        patch(f"{terminal}.get_output", return_value="I wrote the plan."),
        patch(f"{terminal}.exit_terminal_cli"),
        patch(f"{terminal}.delete_terminal", return_value=True) as delete,
        patch(f"{_AGENT_STEP}.wait_until_status", new=AsyncMock(return_value=True)),
        patch(f"{_AGENT_STEP}.status_monitor.get_status", return_value=TerminalStatus.COMPLETED),
    ):
        yield SimpleNamespace(create=create, delete=delete)


def test_file_from_an_earlier_run_does_not_complete_the_step(client, tmp_path):
    (tmp_path / "plan.md").write_text("the plan of an earlier run")

    with _faked_terminal() as terminal:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(working_directory=str(tmp_path), produces=["plan.md"]),
        )

    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert detail["kind"] == "produces_failed"
    assert "plan.md" in detail["message"]
    assert detail["terminal_id"] == "abc12345"
    terminal.delete.assert_called_once()


def _replace_with_folder(path: Path) -> None:
    path.unlink()
    path.mkdir()


def _replace_with_outside_link(path: Path) -> None:
    outside = path.parent.parent / f"{path.parent.name}-outside.md"
    outside.write_text("written elsewhere")
    path.unlink()
    path.symlink_to(outside)


@pytest.mark.parametrize("before", [None, "", "old"])
def test_new_or_changed_file_completes_the_step(client, tmp_path, before):
    """Pins the behavior before #639: an honest step still completes."""
    plan = tmp_path / "docs" / "plan.md"
    plan.parent.mkdir()
    if before is not None:
        plan.write_text(before)

    with _faked_terminal(agent=lambda: plan.write_text("new")) as terminal:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(working_directory=str(tmp_path), produces=["docs/plan.md"]),
        )

    assert response.status_code == 200, response.text
    assert response.json()["last_message"] == "I wrote the plan."
    terminal.delete.assert_called_once()


@pytest.mark.parametrize(
    ("agent", "reason"),
    [
        pytest.param(lambda path: path.write_text("old"), "unchanged", id="same-bytes-again"),
        pytest.param(lambda path: os.utime(path, (1, 1)), "unchanged", id="only-touched"),
        pytest.param(lambda path: path.write_text(""), "empty", id="emptied"),
        pytest.param(lambda path: path.unlink(), "missing", id="deleted"),
        pytest.param(_replace_with_folder, "cannot be read", id="folder"),
        pytest.param(lambda path: path.write_text("x" * 65), "cannot be read", id="too-large"),
        pytest.param(_replace_with_outside_link, "cannot be read", id="link-to-outside"),
    ],
)
def test_file_that_is_no_new_work_fails_the_step(client, tmp_path, monkeypatch, agent, reason):
    """Each bad file is named with its reason, and a good one beside it is not."""
    monkeypatch.setattr("cli_agent_orchestrator.services.done_checks.MAX_ARTIFACT_BYTES", 64)
    plan = tmp_path / "plan.md"
    plan.write_text("old")

    def work():
        (tmp_path / "good.md").write_text("new")
        agent(plan)

    with _faked_terminal(agent=work) as terminal:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(working_directory=str(tmp_path), produces=["good.md", "plan.md"]),
        )

    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert detail["kind"] == "produces_failed"
    assert f"'plan.md': {reason}" in detail["message"]
    assert "good.md" not in detail["message"]
    terminal.delete.assert_called_once()


@pytest.mark.parametrize(
    ("answer", "ending"),
    [
        ("", ""),
        (" \n", ""),
        ("Access denied.\n", ". The agent answered: Access denied."),
        ("x" * 512, ". The agent answered: " + "x" * 512),
        ("a" + "x" * 512, ". The agent answered: [...] " + "x" * 512),
        # Cut first, and the end of the token stays, which no pattern recognizes any more.
        (
            "ghp_" + "a1B2" * 9 + " " + "y" * 500,
            ". The agent answered: [...] github_pat] " + "y" * 500,
        ),
    ],
    ids=["empty", "blank", "short", "at-the-limit", "over-the-limit", "secret-at-the-cut"],
)
def test_the_failure_ends_with_a_bounded_part_of_the_answer(client, tmp_path, answer, ending):
    with (
        _faked_terminal(),
        patch(f"{_AGENT_STEP}.terminal_service.get_output", return_value=answer),
    ):
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(working_directory=str(tmp_path), produces=["plan.md"]),
        )

    assert response.status_code == 502, response.text
    assert response.json()["detail"]["message"].endswith("'plan.md': missing" + ending)


@pytest.mark.parametrize(
    ("readable_lines", "marker"),
    [
        (
            50000,
            "[NO RESPONSE - agent completed without producing a text response"
            " (51 lines in buffer)]",
        ),
        (
            50,
            "[PARTIAL RESPONSE - response marker not found, buffer overflow likely"
            " (51 lines retrieved)]",
        ),
    ],
    ids=["no-answer", "answer-scrolled-out"],
)
def test_a_raw_pane_is_not_quoted_as_the_answer(client, tmp_path, readable_lines, marker):
    """The real ``get_output`` reads a recorded Claude Code pane that holds no answer."""
    get_output = terminal_service.get_output
    backend = Mock(max_history_lines=readable_lines)
    backend.get_history.return_value = _PANE_WITHOUT_ANSWER.read_text()
    metadata = {"tmux_session": "s", "tmux_window": "w"}
    provider = ClaudeCodeProvider("abc12345", "s", "w")
    with (
        _faked_terminal(),
        patch.object(terminal_service, "get_output", get_output),
        patch.object(terminal_service, "get_terminal_metadata", return_value=metadata),
        patch.object(terminal_service, "get_backend", return_value=backend),
        patch.object(terminal_service.provider_manager, "get_provider", return_value=provider),
    ):
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(working_directory=str(tmp_path), produces=["plan.md"]),
        )

    assert response.status_code == 502, response.text
    assert response.json()["detail"]["message"].endswith("'plan.md': missing. " + marker)


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("", "must be relative"),
        ("/etc/hosts", "must be relative"),
        ("..", "escapes working directory"),
        ("../plan.md", "escapes working directory"),
        ("link-to-outside", "escapes working directory"),
        (".", "cannot be read"),
        ("folder", "cannot be read"),
        ("large.md", "cannot be read"),
        ("n" * 300, "cannot be read"),
        ("nul\x00byte", ""),  # the reason is Python's own and differs between versions
        pytest.param("\ud800.md", "", id="lone-surrogate"),
    ],
)
def test_path_that_can_never_pass_costs_no_agent(client, tmp_path, monkeypatch, path, reason):
    monkeypatch.setattr("cli_agent_orchestrator.services.done_checks.MAX_ARTIFACT_BYTES", 64)
    root = tmp_path / "root"
    (root / "folder").mkdir(parents=True)
    (tmp_path / "outside.md").write_text("outside")
    (root / "link-to-outside").symlink_to(tmp_path / "outside.md")
    (root / "large.md").write_text("x" * 65)

    with _faked_terminal() as terminal:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            content=json.dumps(_body(working_directory=str(root), produces=[path])),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert (detail["kind"], detail["terminal_id"]) == ("produces_failed", None)
    assert f"{path!r}: " in detail["message"]
    assert reason in detail["message"]
    terminal.create.assert_not_awaited()


@pytest.mark.parametrize("directory", [None, "missing", "/etc"])
def test_produces_without_a_usable_directory_costs_no_agent(client, tmp_path, directory):
    working_directory = str(tmp_path / directory) if directory else None
    with _faked_terminal() as terminal:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(working_directory=working_directory, produces=["hosts"]),
        )

    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert (detail["kind"], detail["terminal_id"]) == ("produces_failed", None)
    assert "directory" in detail["message"]
    terminal.create.assert_not_awaited()


@pytest.mark.parametrize(
    "overrides",
    [
        {"produces": []},
        {"produces": "plan.md"},
        {"produces": [1]},
        {"produces": [None]},
        {"produces": [f"{number}.md" for number in range(17)]},
        {"produces": ["plan.md"], "use_worktree": True},
        {"produces": ["plan.md"], "reuse_terminal_id": "abc12345"},
    ],
)
def test_invalid_produces_returns_422(client, overrides):
    with patch(_RUN_STEP, new=AsyncMock()) as run_step:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(**overrides))

    assert response.status_code == 422
    run_step.assert_not_awaited()


def test_sixteen_files_are_accepted(client, tmp_path):
    """Pins the behavior before #639 at the upper limit of the list."""
    names = [f"{number}.md" for number in range(16)]

    def work():
        for name in names:
            (tmp_path / name).write_text(name)

    with _faked_terminal(agent=work):
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(working_directory=str(tmp_path), produces=names),
        )

    assert response.status_code == 200, response.text


@pytest.mark.parametrize("absent", [{}, {"produces": None}])
def test_step_without_produces_reads_no_file(client, tmp_path, absent):
    """Pins the behavior before #639: the same response, and no file is read."""
    (tmp_path / "plan.md").write_text("old")
    with (
        _faked_terminal(),
        patch(f"{_AGENT_STEP}.baseline_facts") as before,
        patch(f"{_AGENT_STEP}.read_facts") as after,
    ):
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(working_directory=str(tmp_path), **absent)
        )

    assert response.status_code == 200
    assert response.json() == {
        "terminal_id": "abc12345",
        "last_message": "I wrote the plan.",
        "status": "completed",
        "torn_down": True,
        "replayed": False,
    }
    before.assert_not_called()
    after.assert_not_called()
