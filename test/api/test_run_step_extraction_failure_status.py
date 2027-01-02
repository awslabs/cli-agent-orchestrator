"""run-step must not report an output-extraction failure as 404 (issue #570).

A provider's ``extract_last_message_from_script`` raises when it cannot find a
completion marker in the scrollback. That failure used to share ``run_step``'s
blanket ``except ValueError`` arm with genuine bad-terminal references, so it
surfaced as 404 Not Found -- indistinguishable from a missing route, and the
reason the reporter in #562 went and pulled the live OpenAPI schema to check
whether the endpoint existed at all.

The terminal exists, the route exists, the step ran. Per this endpoint's own
documented failure contract ("A bad terminal reference -> 404; any other
failure -> 500"), it is a 500.
"""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from cli_agent_orchestrator.constants import HANDOFF_RESULTS_ROUTE, TERMINALS_RUN_STEP_ROUTE
from cli_agent_orchestrator.providers.base import OutputExtractionError

_RUN_STEP = "cli_agent_orchestrator.api.main.run_agent_step"

# The real message from providers/opencode_cli.py.
_MARKER_MISSING = "No completion marker found after last user message"

# Two 8-hex terminal ids: the step's worker, and one that is not it.
_WORKER = "ab" * 4
_OTHER = "de" * 4


def _body(**overrides):
    base = {"provider": "opencode_cli", "agent": "developer", "prompt": "do it"}
    base.update(overrides)
    return base


class TestExtractionFailureStatus:
    def test_extraction_failure_is_not_404(self, client):
        # The regression itself: 404 is the one status this must never be.
        with patch(_RUN_STEP, new=AsyncMock(side_effect=OutputExtractionError(_MARKER_MISSING))):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code != 404

    def test_extraction_failure_maps_to_500(self, client):
        with patch(_RUN_STEP, new=AsyncMock(side_effect=OutputExtractionError(_MARKER_MISSING))):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 500

    def test_detail_is_structured_with_the_worker_terminal_id(self, client):
        # Issue #1261 (b): the step ran on a known worker, so the 500 names it as a
        # field. The client never scrapes a terminal id out of 5xx text.
        exc = OutputExtractionError(f"terminal {_WORKER}: {_MARKER_MISSING}")
        exc.terminal_id = _WORKER
        with patch(_RUN_STEP, new=AsyncMock(side_effect=exc)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 500
        assert resp.json()["detail"] == {
            "message": f"terminal {_WORKER}: {_MARKER_MISSING}",
            "kind": "extraction_failed",
            "terminal_id": _WORKER,
        }

    def test_detail_says_that_the_worker_was_kept(self, client):
        exc = OutputExtractionError("read its answer there later")
        exc.terminal_id, exc.terminal_kept = _WORKER, True
        with patch(_RUN_STEP, new=AsyncMock(side_effect=exc)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.json()["detail"]["terminal_kept"] is True

    def test_detail_without_a_worker_has_null_terminal_id(self, client):
        # A worker id that is not a plain string is never relayed.
        exc = OutputExtractionError(f"terminal {_OTHER}: {_MARKER_MISSING}")
        exc.terminal_id = {"id": _OTHER}
        for error in (OutputExtractionError(_MARKER_MISSING), exc):
            with patch(_RUN_STEP, new=AsyncMock(side_effect=error)):
                resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
            assert resp.status_code == 500
            detail = resp.json()["detail"]
            assert detail["kind"] == "extraction_failed"
            assert detail["terminal_id"] is None
            assert detail["message"] == str(error)

    def test_catch_all_500_stays_a_plain_string_without_kind(self, client):
        # The other 500 knows no worker: it keeps the documented plain-string shape.
        with patch(_RUN_STEP, new=AsyncMock(side_effect=RuntimeError(f"terminal {_OTHER} boom"))):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 500
        assert resp.json()["detail"] == f"Failed to run step: terminal {_OTHER} boom"

    def test_bad_terminal_reference_still_maps_to_404(self, client):
        # The other half of the contract, pinned so narrowing the arm above did
        # not take the genuine lookup failure with it.
        with patch(_RUN_STEP, new=AsyncMock(side_effect=ValueError("Terminal 'abc123' not found"))):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body())
        assert resp.status_code == 404


class TestExceptionType:
    def test_subclasses_value_error(self):
        # Existing `except ValueError` callers (including the retry loops inside
        # terminal_service.get_output) must keep catching it.
        assert issubclass(OutputExtractionError, ValueError)

    def test_carries_the_provider_message(self):
        with pytest.raises(ValueError, match=_MARKER_MISSING):
            raise OutputExtractionError(_MARKER_MISSING)


class TestExtractionFailureJobState:
    """The extraction arm persists the worker it names (issue #1261).

    A caller whose HTTP call timed out reads the job through
    ``GET /handoff-results``; the row must name the worker, as the
    StepExecutionError arm's row does.
    """

    def test_job_state_names_the_worker_after_an_extraction_failure(self, client):
        job_id = uuid4().hex
        exc = OutputExtractionError(f"terminal {_WORKER}: {_MARKER_MISSING}")
        exc.terminal_id = _WORKER
        with patch(_RUN_STEP, new=AsyncMock(side_effect=exc)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(job_id=job_id))
        assert resp.status_code == 500

        job = client.get(HANDOFF_RESULTS_ROUTE.format(job_id=job_id))
        assert job.status_code == 200
        record = job.json()
        assert record["state"] == "error"
        assert record["terminal_id"] == _WORKER
        assert record["error_message"] == f"terminal {_WORKER}: {_MARKER_MISSING}"

    def test_job_state_has_no_worker_when_the_error_names_none(self, client):
        # A non-string worker id is neither relayed nor persisted.
        job_id = uuid4().hex
        exc = OutputExtractionError(_MARKER_MISSING)
        exc.terminal_id = {"id": _OTHER}
        with patch(_RUN_STEP, new=AsyncMock(side_effect=exc)):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(job_id=job_id))
        assert resp.status_code == 500

        record = client.get(HANDOFF_RESULTS_ROUTE.format(job_id=job_id)).json()
        assert record["state"] == "error"
        assert record["terminal_id"] is None


class TestExtractionFailureSettlement:
    """An extraction failure must settle a script step as FAILED.

    The ``run_step`` boundary settles the step in its OutputExtractionError arm
    (``_settle_step(None, str(e))``), just like the other arms that run after
    dispatch. These assertions pin that bookkeeping so the call cannot be
    dropped or altered without detection -- same shape as the parametrized
    untyped-failure settlement guard in test_run_step.py.
    """

    def test_extraction_failure_settles_script_step_failed(self, client, monkeypatch):
        from cli_agent_orchestrator.models.workflow import StepState
        from cli_agent_orchestrator.models.workflow_runtime import RunState
        from cli_agent_orchestrator.services import workflow_journal, workflow_service
        from cli_agent_orchestrator.services.script_runner import ScriptRunRecord

        run_id = f"run-bookkeeping-{uuid4().hex}"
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

        exc = OutputExtractionError(_MARKER_MISSING)
        with (
            patch(
                "cli_agent_orchestrator.services.workflow_service.check_generation",
                return_value=None,
            ),
            patch(_RUN_STEP, new=AsyncMock(side_effect=exc)),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=env_vars))

        assert resp.status_code == 500
        step = record.step_states["step-1"]
        assert step.state == StepState.FAILED
        assert step.attempts == 1
        assert step.error == _MARKER_MISSING

    def test_extraction_failure_settles_the_step_on_its_worker(self, client, monkeypatch):
        # Issue #1261: the settled step names the worker the error carries, as the
        # StepExecutionError arm's settlement does.
        from cli_agent_orchestrator.models.workflow import StepState
        from cli_agent_orchestrator.models.workflow_runtime import RunState
        from cli_agent_orchestrator.services import workflow_journal, workflow_service
        from cli_agent_orchestrator.services.script_runner import ScriptRunRecord

        run_id = f"run-bookkeeping-{uuid4().hex}"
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

        exc = OutputExtractionError(f"terminal {_WORKER}: {_MARKER_MISSING}")
        exc.terminal_id = _WORKER
        with (
            patch(
                "cli_agent_orchestrator.services.workflow_service.check_generation",
                return_value=None,
            ),
            patch(_RUN_STEP, new=AsyncMock(side_effect=exc)),
        ):
            resp = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars=env_vars))

        assert resp.status_code == 500
        step = record.step_states["step-1"]
        assert step.state == StepState.FAILED
        assert step.terminal_id == _WORKER
