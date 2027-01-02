"""Tests for the Bolt-3 workflow run CLI verbs (issue #312, N5).

Covers ``cao workflow run`` / ``status`` / ``cancel`` as thin HTTP clients:
happy path, error-detail surfacing, ``--input k=v`` parsing (raw strings), and
the non-zero exit on a non-COMPLETED run. ``requests`` is mocked — no server.
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest
import requests
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands.workflow import _parse_inputs, workflow
from cli_agent_orchestrator.constants import (
    MCP_REQUEST_TIMEOUT,
    WORKFLOW_POLL_INTERVAL_SECONDS,
    WORKFLOW_RUN_REQUEST_TIMEOUT,
    WORKFLOW_STEP_REQUEST_TIMEOUT,
    WORKFLOW_STEP_TIMEOUT,
)
from cli_agent_orchestrator.utils import api_http


@pytest.fixture
def runner():
    return CliRunner()


def _resp(status_code=200, json_body=None):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = json_body if json_body is not None else {}
    return r


# ---------------------------------------------------------------------------
# --input parsing / coercion
# ---------------------------------------------------------------------------
def test_parse_inputs_keeps_raw_strings():
    assert _parse_inputs(["a=true", "b=42", "c=02139", "d=hello"]) == {
        "a": "true",
        "b": "42",
        "c": "02139",
        "d": "hello",
    }


def test_parse_inputs_ok():
    assert _parse_inputs(["a=1", "b=hi", "c=true"]) == {"a": "1", "b": "hi", "c": "true"}


def test_string_input_digits_pass_validation():
    from types import SimpleNamespace

    from cli_agent_orchestrator.models.workflow import InputDecl
    from cli_agent_orchestrator.services.workflow_service import _validate_inputs

    spec = SimpleNamespace(
        inputs={
            "ticket": InputDecl(type="string", required=True),
            "n": InputDecl(type="int", required=True),
            "f": InputDecl(type="bool", required=True),
        }
    )
    got = _validate_inputs(spec, _parse_inputs(["ticket=02139", "n=7", "f=true"]))
    assert got == {"ticket": "02139", "n": 7, "f": True}


def test_parse_inputs_missing_eq(runner):
    import click

    with pytest.raises(click.ClickException):
        _parse_inputs(["noequals"])


def _submit_resp(run_id="run1", state="running"):
    """A 202 ack from ``POST /workflows/runs:submit`` with the links map."""
    return _resp(
        202,
        {
            "run_id": run_id,
            "state": state,
            "links": {
                "self": f"/workflows/runs/{run_id}",
                "status": f"/workflows/runs/{run_id}",
                "events": f"/workflows/runs/{run_id}/events",
                "result": f"/workflows/runs/{run_id}/result",
                "cancel": f"/workflows/runs/{run_id}/cancel",
            },
        },
    )


def _snap(state, run_id="run1", current=None, steps=None):
    """A status snapshot body from ``GET /workflows/runs/{id}``."""
    return {
        "run_id": run_id,
        "state": state,
        "current_step_id": current,
        "steps": steps if steps is not None else [],
    }


# ---------------------------------------------------------------------------
# run — bare default: submit (:submit) + follow to terminal (T1/T3/T5)
# ---------------------------------------------------------------------------
def test_run_bare_follows_to_completed_exit_0(runner):
    """T1 (EC-1): bare ``run`` submits, follows the poll to ``completed``, exits 0."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.side_effect = [_resp(200, _snap("running")), _resp(200, _snap("completed"))]
        result = runner.invoke(workflow, ["run", "wf", "--input", "topic=cats"])
    assert result.exit_code == 0
    assert "run1" in result.output
    assert "completed" in result.output
    # Submit targets the async :submit spine and carries the parsed inputs.
    args, kwargs = mock_req.post.call_args
    assert args[0].endswith("/workflows/runs:submit")
    assert kwargs["json"]["inputs"] == {"topic": "cats"}


def test_run_bare_follows_to_failed_exit_1(runner):
    """T1 (EC-1): a poll settling on ``failed`` yields exit 1 (failed/cancelled -> 1)."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.return_value = _resp(200, _snap("failed"))
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code == 1


def test_run_non_tty_failed_run_nonzero_exit(runner):
    """T2 (EC-2, MANDATED NFR-2b): with stdout NOT a TTY (CliRunner default), a
    FAILED run still follows to terminal and still yields a NON-ZERO exit."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
        patch("cli_agent_orchestrator.cli.commands.workflow.sys.stdout.isatty", return_value=False),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.return_value = _resp(200, _snap("failed"))
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code != 0
    # Non-TTY follow emits a stable machine object carrying the terminal state.
    payload = json.loads(result.stdout)
    assert payload == {"run_id": "run1", "state": "failed"}


def test_run_json_follow_stable_and_preserves_exit(runner):
    """T3 (EC-3): ``run --json`` emits parseable JSON and the exit code still equals
    the terminal status (JSON does not drift the exit code)."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.return_value = _resp(200, _snap("completed"))
        result = runner.invoke(workflow, ["run", "wf", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload == {"run_id": "run1", "state": "completed"}


def test_follow_renders_each_step_transition(runner):
    """FP-6 (issue #505 review): the follow loop renders STEP progress, not just run
    state.

    The bug: the printer keyed on the run state alone, and the run state is ``running``
    for the ENTIRE drive — so a 10-step, 40-minute workflow printed
    ``[running] current: (none)`` once and then nothing until it finished, looking
    identical to a hung run. ``current_step_id`` is already in every snapshot, so
    keying on the ``(state, current_step_id)`` PAIR yields real per-step progress at
    no extra request cost.

    MUTATION PROOF: revert the predicate to ``state != last_state`` and this goes RED
    (only the first line is printed; s2/s3 never appear).
    """
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
        patch("cli_agent_orchestrator.cli.commands.workflow._machine_mode", return_value=False),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.side_effect = [
            _resp(200, _snap("running", current="s1")),
            _resp(200, _snap("running", current="s2")),
            _resp(200, _snap("running", current="s3")),
            _resp(200, _snap("completed", current=None)),
        ]
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code == 0
    for step in ("s1", "s2", "s3"):
        assert f"[running] current: {step}" in result.output, f"step {step} was never rendered"


def test_follow_does_not_reprint_an_unchanged_step(runner):
    """FP-6 must not become chatty: repeated identical (state, step) snapshots print
    ONCE, so a 1s poll on a 10-minute step does not emit 600 identical lines."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
        patch("cli_agent_orchestrator.cli.commands.workflow._machine_mode", return_value=False),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.side_effect = [
            _resp(200, _snap("running", current="s1")),
            _resp(200, _snap("running", current="s1")),
            _resp(200, _snap("running", current="s1")),
            _resp(200, _snap("completed", current=None)),
        ]
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code == 0
    assert result.output.count("[running] current: s1") == 1


def test_follow_json_mode_emits_no_progress_lines(runner):
    """FP-6 must not leak human progress lines into a machine stream: under ``--json``
    the step-transition printer stays silent and stdout is exactly one JSON object."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.side_effect = [
            _resp(200, _snap("running", current="s1")),
            _resp(200, _snap("running", current="s2")),
            _resp(200, _snap("completed", current=None)),
        ]
        result = runner.invoke(workflow, ["run", "wf", "--json"])
    assert result.exit_code == 0
    assert "current:" not in result.stdout
    assert json.loads(result.stdout) == {"run_id": "run1", "state": "completed"}


def test_run_ctrl_c_detaches_without_cancel(runner):
    """T4 (CC-1, MANDATED): a KeyboardInterrupt mid-follow DETACHES — exit 0, a
    "still running" hint is printed, and NO cancel POST is issued."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch(
            "cli_agent_orchestrator.cli.commands.workflow._poll_to_terminal",
            side_effect=KeyboardInterrupt,
        ),
    ):
        mock_req.post.return_value = _submit_resp()
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code == 0
    assert "still running" in result.output
    assert "run1" in result.output
    # Exactly ONE POST — the submit. Cancel was NEVER called.
    assert mock_req.post.call_count == 1
    assert mock_req.post.call_args_list[0].args[0].endswith("/workflows/runs:submit")
    assert not any("cancel" in str(call.args[0]) for call in mock_req.post.call_args_list)


def test_run_prints_id_before_follow_survives_first_poll_interrupt(runner):
    """T5 (FP-1): the run id is surfaced even when the follow is interrupted on the
    FIRST poll — the handle survives the interrupt.

    Patches the request methods individually so the interrupt reaches the outer
    ``except KeyboardInterrupt`` without the whole-module mock turning the inner
    ``except RequestException`` into a non-class.
    """
    with (
        patch(
            "cli_agent_orchestrator.cli.commands.workflow.api_http.post",
            return_value=_submit_resp(),
        ),
        patch(
            "cli_agent_orchestrator.cli.commands.workflow.api_http.get",
            side_effect=KeyboardInterrupt,
        ),
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
        patch("cli_agent_orchestrator.cli.commands.workflow.sys.stdout.isatty", return_value=True),
    ):
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code == 0
    # On a TTY the id is printed up front (before the loop) AND in the detach hint.
    assert "run1" in result.output


def test_run_lost_socket_is_not_run_death(runner):
    """T6 (FP-3): a poll transport error (retry exhausted) reports lost contact and
    does NOT report the run as failed — exit reflects lost-contact, not a failure.

    Patches ``requests.post``/``requests.get`` individually (not the whole module)
    so the real ``requests.exceptions`` hierarchy stays intact for the except clause.
    """
    with (
        patch(
            "cli_agent_orchestrator.cli.commands.workflow.api_http.post",
            return_value=_submit_resp(),
        ),
        patch(
            "cli_agent_orchestrator.cli.commands.workflow.api_http.get",
            side_effect=requests.exceptions.ConnectionError("down"),
        ),
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code == 0
    assert "lost contact" in result.output
    assert "failed" not in result.output


def test_run_detach_exits_0_after_submit_no_follow(runner):
    """T7 (VR-1): ``run --detach`` returns exit 0 right after a 202, prints id +
    links, and does NOT enter the poll loop (no snapshot GET)."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _submit_resp()
        result = runner.invoke(workflow, ["run", "wf", "--detach"])
    assert result.exit_code == 0
    assert "run1" in result.output
    mock_req.get.assert_not_called()
    assert mock_req.post.call_args.kwargs["json"]["working_directory"] == os.path.abspath(
        os.getcwd()
    )


def test_run_wait_uses_blocking_route_and_long_timeout(runner):
    """T8 (VR-2, C-6): ``run --wait`` POSTs the blocking ``/workflows/runs`` (NOT
    ``:submit``) with the worst-case ``WORKFLOW_RUN_REQUEST_TIMEOUT``."""
    body = {"run_id": "run1", "state": "completed", "steps": []}
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["run", "wf", "--wait"])
    assert result.exit_code == 0
    args, kwargs = mock_req.post.call_args
    assert args[0].endswith("/workflows/runs")
    assert not args[0].endswith(":submit")
    assert kwargs["timeout"] == WORKFLOW_RUN_REQUEST_TIMEOUT
    assert WORKFLOW_RUN_REQUEST_TIMEOUT > MCP_REQUEST_TIMEOUT


@pytest.mark.parametrize("mode", ("--detach", "--wait"))
def test_run_sends_explicit_root_on_first_request(runner, tmp_path, mode):
    status_code = 202 if mode == "--detach" else 200
    response = (
        _submit_resp()
        if mode == "--detach"
        else _resp(200, {"run_id": "run1", "state": "completed", "steps": []})
    )
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = response
        result = runner.invoke(
            workflow,
            ["run", "wf", mode, "--working-directory", str(tmp_path)],
        )

    assert result.exit_code == 0
    assert mock_req.post.call_count == 1
    assert mock_req.post.call_args.kwargs["json"]["working_directory"] == os.path.abspath(tmp_path)
    assert mock_req.post.return_value.status_code == status_code


def test_run_unknown_workflow_404(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(404, {"detail": "unknown workflow 'ghost'"})
        result = runner.invoke(workflow, ["run", "ghost"])
    assert result.exit_code != 0
    assert "unknown workflow" in result.output


def test_run_reserved_mode_501_surfaces_detail(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(501, {"detail": "mode 'parallel' is reserved"})
        result = runner.invoke(workflow, ["run", "wf"])
    assert result.exit_code != 0
    assert "reserved" in result.output


def test_poll_interval_is_named_constant():
    """T13 (FP-5): the follow poll interval is a named constant pinned to 1.0s."""
    assert WORKFLOW_POLL_INTERVAL_SECONDS == 1.0


def test_run_follow_poll_uses_normal_timeout(runner):
    """T13 (FP-4): each follow poll uses MCP_REQUEST_TIMEOUT, not the long timeout."""
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.return_value = _resp(200, _snap("completed"))
        runner.invoke(workflow, ["run", "wf"])
    _, get_kwargs = mock_req.get.call_args
    assert get_kwargs["timeout"] == MCP_REQUEST_TIMEOUT


def test_resume_keeps_long_blocking_timeout(runner):
    """U8-T2 (TR-2): ``resume`` re-drives the whole run inline, so it POSTs the
    ``/resume`` route with the worst-case WORKFLOW_RUN_REQUEST_TIMEOUT (never the
    flat MCP_REQUEST_TIMEOUT — a 30s ceiling would report a still-running resume as
    a failure)."""
    body = {"run_id": "run1", "state": "completed", "steps": []}
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["resume", "run1"])
    assert result.exit_code == 0
    args, kwargs = mock_req.post.call_args
    assert args[0].endswith("/workflows/runs/run1/resume")
    assert kwargs["timeout"] == WORKFLOW_RUN_REQUEST_TIMEOUT


# ---------------------------------------------------------------------------
# U8 (issue #505): the consolidating C-6 timeout split-guard. Asserts BOTH
# families in one place: the blocking client paths (run --wait, resume) keep the
# long WORKFLOW_RUN_REQUEST_TIMEOUT; the async client paths (:submit + every poll,
# wait, result, runs, status) use the normal MCP_REQUEST_TIMEOUT; and the constant
# relationship WORKFLOW_RUN_REQUEST_TIMEOUT > MCP_REQUEST_TIMEOUT holds so an async
# path can never silently revert to the long timeout (and a blocking path never to
# 30s). Overlaps the per-path assertions above (test_run_wait_..., _resume_...,
# _run_follow_poll_...); this test is the single split-guard that fails loudly if
# EITHER family drifts.
# ---------------------------------------------------------------------------
def test_c6_timeout_split_guard_cli(runner):
    """U8-T5 (TS-2, C-6): the CLI blocking vs async timeout split, asserted together.

    (a) constant relationship holds; (b) ``run --wait`` + ``resume`` use the long
    blocking timeout; (c) the async ``:submit`` + poll, ``wait``, ``result``,
    ``runs``, ``status`` all use the normal per-call timeout.
    """
    # (a) The regression guard on the constant relationship (C-6): the split can
    # never collapse — a blocking path can never drop to 30s, an async path can
    # never rise to the long timeout, without this assertion firing.
    assert WORKFLOW_RUN_REQUEST_TIMEOUT > MCP_REQUEST_TIMEOUT

    # (b) BLOCKING family -> the long timeout.
    body = {"run_id": "run1", "state": "completed", "steps": []}
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, body)
        runner.invoke(workflow, ["run", "wf", "--wait"])
    assert mock_req.post.call_args.kwargs["timeout"] == WORKFLOW_RUN_REQUEST_TIMEOUT

    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, body)
        runner.invoke(workflow, ["resume", "run1"])
    assert mock_req.post.call_args.kwargs["timeout"] == WORKFLOW_RUN_REQUEST_TIMEOUT

    # (c) ASYNC family -> the normal per-call timeout. Assert the submit POST and
    # each read GET (poll, wait, result, runs, status) all pass MCP_REQUEST_TIMEOUT.
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.post.return_value = _submit_resp()
        mock_req.get.return_value = _resp(200, _snap("completed"))
        runner.invoke(workflow, ["run", "wf"])  # bare = submit + follow
    # The submit POST and the poll GET both use the normal timeout.
    assert mock_req.post.call_args.kwargs["timeout"] == MCP_REQUEST_TIMEOUT
    assert mock_req.get.call_args.kwargs["timeout"] == MCP_REQUEST_TIMEOUT

    for argv, body_or_rows in (
        (["wait", "run1"], _snap("completed")),
        (["result", "run1"], {"run_id": "run1", "state": "completed", "steps": [], "kind": None}),
        (["runs"], []),
        (["status", "run1"], _snap("completed")),
    ):
        with (
            patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
            patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
        ):
            mock_req.get.return_value = _resp(200, body_or_rows)
            runner.invoke(workflow, argv)
        assert mock_req.get.call_args.kwargs["timeout"] == MCP_REQUEST_TIMEOUT, argv


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def test_status_happy(runner):
    body = {
        "run_id": "run1",
        "state": "running",
        "current_step_id": "s1",
        "steps": [{"id": "s1", "state": "running", "attempts": 1}],
    }
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["status", "run1"])
    assert result.exit_code == 0
    assert "running" in result.output


def test_status_renders_structured_error_kind(runner):
    body = {
        "run_id": "run1",
        "state": "failed",
        "current_step_id": "s1",
        "steps": [
            {
                "id": "s1",
                "state": "failed",
                "attempts": 2,
                "error_kind": "provider_error",
            }
        ],
    }
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["status", "run1"])
    assert result.exit_code == 0
    assert "s1: failed [provider_error] (attempts=2)" in result.output


def test_status_unknown_404(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(404, {"detail": "unknown run 'ghost'"})
        result = runner.invoke(workflow, ["status", "ghost"])
    assert result.exit_code != 0
    assert "unknown run" in result.output


def test_status_no_id_resolves_most_recent(runner):
    """T12 (VR-4): ``status`` with no id resolves the most-recently-started run via
    ``?limit=1`` (first row) then GETs its snapshot."""
    rows = [
        {
            "run_id": "recent",
            "workflow_name": "wf",
            "state": "running",
            "tier": "yaml",
            "started_at": "2026-07-27T10:00:00Z",
            "finished_at": None,
            "current_step_id": "s1",
        },
    ]
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.side_effect = [
            _resp(200, rows),  # list ?limit=1
            _resp(200, _snap("running", run_id="recent", current="s1")),  # snapshot
        ]
        result = runner.invoke(workflow, ["status"])
    assert result.exit_code == 0
    assert "recent" in result.output
    # The list call clamped to a single most-recent row.
    first_call = mock_req.get.call_args_list[0]
    assert first_call.kwargs["params"] == {"limit": 1}


def test_status_no_id_empty_list(runner):
    """T12 (VR-4): ``status`` with no id and an empty run list prints "no runs
    found" and exits 0 (never a 404)."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, [])
        result = runner.invoke(workflow, ["status"])
    assert result.exit_code == 0
    assert "no runs found" in result.output


# ---------------------------------------------------------------------------
# runs (T11) — distinct from `list`
# ---------------------------------------------------------------------------
def test_runs_renders_table(runner):
    """T11 (VR-3): ``runs`` renders the RUN_ID/WORKFLOW/STATE/TIER/STARTED table."""
    rows = [
        {
            "run_id": "run1",
            "workflow_name": "wf",
            "state": "completed",
            "tier": "yaml",
            "started_at": "2026-07-27T10:00:00Z",
            "finished_at": "2026-07-27T10:05:00Z",
            "current_step_id": None,
        },
    ]
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, rows)
        result = runner.invoke(workflow, ["runs"])
    assert result.exit_code == 0
    assert "RUN_ID" in result.output and "WORKFLOW" in result.output
    assert "STATE" in result.output and "TIER" in result.output and "STARTED" in result.output
    assert "run1" in result.output and "completed" in result.output


def test_runs_json_and_filters(runner):
    """T11 (EC-3): ``runs --json --state --limit`` emits the array and forwards the
    filter params."""
    rows = [
        {
            "run_id": "run1",
            "workflow_name": "wf",
            "state": "failed",
            "tier": "yaml",
            "started_at": "t",
            "finished_at": None,
            "current_step_id": None,
        }
    ]
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, rows)
        result = runner.invoke(workflow, ["runs", "--state", "failed", "--limit", "5", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == rows
    _, kwargs = mock_req.get.call_args
    assert kwargs["params"] == {"state": "failed", "limit": 5}


def test_runs_empty(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, [])
        result = runner.invoke(workflow, ["runs"])
    assert result.exit_code == 0
    assert "No runs found" in result.output


def test_runs_illegal_state_400(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(400, {"detail": "illegal run state filter 'bogus'"})
        result = runner.invoke(workflow, ["runs", "--state", "bogus"])
    assert result.exit_code != 0
    assert "illegal run state" in result.output


def test_runs_help_distinct_from_list(runner):
    """T11 (VR-3): the ``runs`` help text is distinct from the ``list`` help text —
    ``runs`` lists RUNS, ``list`` lists SPECS."""
    runs_help = runner.invoke(workflow, ["runs", "--help"]).output
    list_help = runner.invoke(workflow, ["list", "--help"]).output
    assert runs_help != list_help
    assert "runs" in runs_help.lower()
    assert "indexed workflows" in list_help  # list's own help mentions the spec index


# ---------------------------------------------------------------------------
# wait (T9) — poll an existing run to terminal
# ---------------------------------------------------------------------------
def test_wait_polls_to_terminal_exit_0(runner):
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.get.side_effect = [_resp(200, _snap("running")), _resp(200, _snap("completed"))]
        result = runner.invoke(workflow, ["wait", "run1"])
    assert result.exit_code == 0
    assert "completed" in result.output


def test_wait_failed_exit_1(runner):
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.get.return_value = _resp(200, _snap("cancelled"))
        result = runner.invoke(workflow, ["wait", "run1"])
    assert result.exit_code == 1


@pytest.mark.parametrize(
    "command", [["run", "wf"], ["run", "wf", "--wait"], ["wait", "run1"], ["resume", "run1"]]
)
def test_a_stop_at_a_gate_is_not_a_failure(runner, command):
    """Issue #641: every command that follows a run ends at a gate, says so and exits 0."""
    snapshot = _resp(200, _snap("awaiting_approval"))
    submitted = _resp(202, {"run_id": "run1", "state": "running", "links": {}})
    with (
        patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req,
        patch("cli_agent_orchestrator.cli.commands.workflow.time.sleep"),
    ):
        mock_req.get.side_effect = [snapshot] * 5  # not endless: a follower that polls on fails
        mock_req.post.return_value = submitted if command == ["run", "wf"] else snapshot
        result = runner.invoke(workflow, command)
    assert result.exit_code == 0, result.output
    assert "awaiting_approval" in result.output


def test_wait_unknown_404(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(404, {"detail": "unknown run 'ghost'"})
        result = runner.invoke(workflow, ["wait", "ghost"])
    assert result.exit_code != 0
    assert "unknown run" in result.output


# ---------------------------------------------------------------------------
# wait --timeout (#1663) — bound the wait without touching the run
# ---------------------------------------------------------------------------
class _FakeClock:
    """A monotonic clock that only moves when the code sleeps or a request takes time."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock():
    fake = _FakeClock()
    with patch("cli_agent_orchestrator.cli.commands.workflow.time", fake):
        yield fake


def _patch_get(**kwargs):
    # Patches only ``get`` so the real ``api_http`` exception classes stay in place.
    return patch("cli_agent_orchestrator.cli.commands.workflow.api_http.get", **kwargs)


def test_wait_timeout_exits_124_with_last_state(runner, clock):
    """A run stuck on ``running`` ends the wait at the deadline, not later."""
    # Bounded so that a missing deadline fails the test instead of hanging it.
    with _patch_get(side_effect=[_resp(200, _snap("running"))] * 20):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "5"])
    assert result.exit_code == 124
    assert clock.now == 1005.0
    assert "run1" in result.stderr
    assert "last known state: running" in result.stderr
    assert "cao workflow status run1" in result.stderr


def test_wait_timeout_run_finishes_before_deadline(runner, clock):
    with _patch_get(side_effect=[_resp(200, _snap("running")), _resp(200, _snap("completed"))]):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "5"])
    assert result.exit_code == 0
    assert "completed" in result.stdout


@pytest.mark.parametrize("state, exit_code", [("completed", 0), ("failed", 1)])
def test_wait_timeout_terminal_state_on_last_poll_wins(runner, clock, state, exit_code):
    """The last response lands exactly on the deadline and is terminal: not a timeout."""

    def slow_get(url, timeout):
        clock.now += timeout
        return _resp(200, _snap(state))

    with _patch_get(side_effect=slow_get):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "5"])
    assert clock.now == 1005.0
    assert result.exit_code == exit_code
    assert state in result.stdout


def test_wait_timeout_json_stdout_is_one_object(runner, clock):
    with _patch_get(side_effect=[_resp(200, _snap("running"))] * 20):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "3", "--json"])
    assert result.exit_code == 124
    assert json.loads(result.stdout) == {"run_id": "run1", "state": "running", "timed_out": True}


def test_wait_without_timeout_has_no_deadline(runner, clock):
    """Default behavior is unchanged: full sleeps, full request timeout, no limit."""
    responses = [_resp(200, _snap("running"))] * 500 + [_resp(200, _snap("completed"))]
    with _patch_get(side_effect=responses) as get:
        result = runner.invoke(workflow, ["wait", "run1"])
    assert result.exit_code == 0
    assert clock.sleeps == [WORKFLOW_POLL_INTERVAL_SECONDS] * 500
    assert {call.kwargs["timeout"] for call in get.call_args_list} == {MCP_REQUEST_TIMEOUT}


@pytest.mark.parametrize(
    "value, reason",
    [
        ("0", "is not in the range 1<=x<=1000000000"),
        ("-1", "is not in the range 1<=x<=1000000000"),
        ("1000000001", "is not in the range 1<=x<=1000000000"),
        # Too large for a float: without a maximum, adding it to the clock overflows.
        pytest.param("9" * 400, "is not in the range 1<=x<=1000000000", id="overflows-float"),
        ("1.5", "is not a valid integer"),
        ("abc", "is not a valid integer"),
        ("", "is not a valid integer"),
    ],
)
def test_wait_timeout_rejects_invalid_values(runner, value, reason):
    """The error text matters: an unknown option also exits 2."""
    with _patch_get() as get:
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", value])
    assert result.exit_code == 2
    assert "Invalid value for '--timeout'" in result.stderr
    assert reason in result.stderr
    get.assert_not_called()


def test_wait_timeout_accepts_maximum(runner, clock):
    """Pins existing behavior: the new maximum does not block a large valid value."""
    with _patch_get(side_effect=[_resp(200, _snap("running")), _resp(200, _snap("completed"))]):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "1000000000"])
    assert result.exit_code == 0


def test_wait_timeout_request_cut_short_is_not_lost_contact(runner, clock):
    """A request that outlives the deadline is reported as a timeout (124), even though
    it surfaces as a transport error, and its timeout is capped to the time left."""
    request_timeouts = []

    def get(url, timeout):
        request_timeouts.append(timeout)
        if len(request_timeouts) == 1:
            return _resp(200, _snap("running"))
        clock.now += timeout
        raise requests.exceptions.ReadTimeout("read timed out")

    with _patch_get(side_effect=get):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "5"])
    assert result.exit_code == 124
    assert request_timeouts == [5.0, 4.0]
    assert "last known state: running" in result.stderr
    assert "lost contact" not in result.stderr


def test_wait_timeout_with_no_successful_poll_reports_unknown_state(runner, clock):
    def get(url, timeout):
        clock.now += timeout
        raise requests.exceptions.ConnectTimeout("connect timed out")

    with _patch_get(side_effect=get):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "2", "--json"])
    assert result.exit_code == 124
    assert json.loads(result.stdout) == {"run_id": "run1", "state": None, "timed_out": True}
    assert "last known state: unknown" in result.stderr


def test_wait_timeout_lost_contact_before_deadline_still_exits_0(runner, clock):
    """An unreachable server is still lost contact when the deadline has not passed."""
    with _patch_get(side_effect=requests.exceptions.ConnectionError("refused")) as get:
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "60"])
    assert result.exit_code == 0
    assert "lost contact" in result.stderr
    assert get.call_count == 2  # the first attempt and one retry


def test_wait_timeout_caps_retry_sleep_to_deadline(runner, clock):
    """The transport-error retry path sleeps only for the time left."""

    def get(url, timeout):
        clock.now += 1.75
        raise requests.exceptions.ConnectionError("refused")

    with _patch_get(side_effect=get):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "2"])
    assert result.exit_code == 124
    assert clock.sleeps == [0.25]


def test_wait_timeout_reports_last_transport_error(runner, clock):
    """With the server down, the message says why the state is unknown."""
    with _patch_get(side_effect=requests.exceptions.ConnectionError("refused")):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "1", "--json"])
    assert result.exit_code == 124
    assert "last known state: unknown; last error: refused" in result.stderr
    # The JSON object does not change.
    assert json.loads(result.stdout) == {"run_id": "run1", "state": None, "timed_out": True}


def test_wait_timeout_omits_transport_error_after_successful_poll(runner, clock):
    """Pins the message without an error: a later good poll makes the error out of date."""
    responses = [requests.exceptions.ConnectionError("refused")]
    responses += [_resp(200, _snap("running"))] * 20
    with _patch_get(side_effect=responses):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "3"])
    assert result.exit_code == 124
    assert "last known state: running" in result.stderr
    assert "last error" not in result.stderr


def test_wait_timeout_second_transport_error_at_deadline_is_not_lost_contact(runner, clock):
    """The second failure in a row normally means lost contact (exit 0). When it lands
    on the deadline, it is a timeout (124)."""
    calls = []

    def get(url, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise requests.exceptions.ConnectionError("refused")
        clock.now += timeout
        raise requests.exceptions.ReadTimeout("read timed out")

    with _patch_get(side_effect=get):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "5"])
    assert len(calls) == 2
    assert clock.now == 1005.0
    assert result.exit_code == 124
    assert "last error: read timed out" in result.stderr
    assert "lost contact" not in result.stderr


def test_wait_timeout_reports_known_state_and_later_transport_error(runner, clock):
    """A server that stops after a good poll: the message has the state and the error."""
    responses = [_resp(200, _snap("running")), requests.exceptions.ConnectionError("refused")]
    with _patch_get(side_effect=responses):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "2"])
    assert result.exit_code == 124
    assert "last known state: running; last error: refused" in result.stderr


def test_wait_timeout_isolated_transport_errors_do_not_end_the_wait(runner, clock):
    """Pins existing behavior: only two failures in a row mean lost contact, and a run
    that then finishes prints no error."""
    responses = [
        requests.exceptions.ConnectionError("refused"),
        _resp(200, _snap("running")),
        requests.exceptions.ConnectionError("refused"),
        _resp(200, _snap("completed")),
    ]
    with _patch_get(side_effect=responses):
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "60"])
    assert result.exit_code == 0
    assert "completed" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize("state, exit_code", [("running", 124), ("completed", 0), ("failed", 1)])
def test_wait_timeout_slow_response_past_deadline(runner, clock, state, exit_code):
    """Pins existing behavior: the limit is approximate, so a slow response can arrive
    after the deadline. Its state still counts, and no further request is sent."""

    def slow_get(url, timeout):
        clock.now += timeout * 2
        return _resp(200, _snap(state))

    with _patch_get(side_effect=slow_get) as get:
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "5"])
    assert clock.now == 1010.0
    assert get.call_count == 1
    assert result.exit_code == exit_code


@pytest.mark.parametrize(
    "response, message",
    [
        ({"return_value": _resp(404, {"detail": "unknown"})}, "unknown run 'run1'"),
        ({"return_value": _resp(500, {"detail": "boom"})}, "boom"),
        ({"side_effect": api_http.AuthNotConfiguredError("no token")}, "no token"),
    ],
    ids=["unknown-run", "server-error", "auth-not-configured"],
)
def test_wait_timeout_request_errors_end_the_wait_at_once(runner, clock, response, message):
    """Pins existing behavior: these errors exit 1, and are not retried until the deadline."""
    with _patch_get(**response) as get:
        result = runner.invoke(workflow, ["wait", "run1", "--timeout", "5"])
    assert result.exit_code == 1
    assert message in result.stderr
    assert "stopped waiting" not in result.stderr
    assert get.call_count == 1


# ---------------------------------------------------------------------------
# result (T10) — retained run result
# ---------------------------------------------------------------------------
def test_result_happy(runner):
    body = {
        "run_id": "run1",
        "workflow_name": "wf",
        "state": "completed",
        "steps": [{"id": "s1", "state": "completed", "attempts": 1}],
        "started_at": "t",
        "finished_at": "t2",
        "kind": None,
    }
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["result", "run1"])
    assert result.exit_code == 0
    assert "run1" in result.output and "completed" in result.output


def test_result_json_verbatim(runner):
    body = {
        "run_id": "run1",
        "workflow_name": "wf",
        "state": "failed",
        "steps": [],
        "started_at": "t",
        "finished_at": "t2",
        "kind": "error",
    }
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["result", "run1", "--json"])
    assert result.exit_code == 0
    # --json emits the server body verbatim (round-trippable).
    assert json.loads(result.stdout) == body


def test_result_unknown_404(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(404, {"detail": "unknown run 'ghost'"})
        result = runner.invoke(workflow, ["result", "ghost"])
    assert result.exit_code != 0
    assert "unknown run" in result.output


# ---------------------------------------------------------------------------
# U9 (issue #505): the failure envelope render on the human ``result`` output.
# ``--json`` stays the verbatim server body (NFR-3); the human render adds the
# envelope lines beneath a failed/cancelled result and omits them otherwise.
# ---------------------------------------------------------------------------
def _failed_result_body(run_id="run1", kind="error"):
    """A retained result body for a FAILED run carrying the U9 failure envelope."""
    return {
        "run_id": run_id,
        "workflow_name": "wf",
        "state": "failed",
        "steps": [{"id": "s2", "state": "failed", "attempts": 3}],
        "started_at": "t",
        "finished_at": "t2",
        "kind": kind,
        "failure_envelope": {
            "failing_step": "s2",
            "attempt": 3,
            "error_kind": kind,
            "terminal_reference": run_id,
            "next_command": f"cao workflow result {run_id}",
        },
    }


def test_result_renders_failure_envelope_for_failed_run(runner):
    """U9-T10 (FR-7.1): a failed run's human ``result`` render prints the failure
    envelope fields (failing step, attempt, error kind, terminal reference, next
    command)."""
    body = _failed_result_body()
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["result", "run1"])
    assert result.exit_code == 0
    out = result.output
    assert "Failure:" in out
    assert "s2" in out  # failing step
    assert "3" in out  # attempt
    assert "error" in out  # error kind
    assert "cao workflow result run1" in out  # next command hint


def test_result_renders_retained_run_diagnostic(runner):
    """Issue #753: human output must show the stderr retained in warnings."""
    body = _failed_result_body()
    body["warnings"] = ["Traceback: script failed"]
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["result", "run1"])

    assert result.exit_code == 0
    assert "Traceback: script failed" in result.output


def test_result_failed_json_verbatim_carries_envelope(runner):
    """U9-T8 (ST-1 / NFR-3): ``result --json`` for a failed run emits the server
    body verbatim — the failure envelope (and its stable next_command hint) is in
    the JSON, round-trippable, not re-shaped by the CLI."""
    body = _failed_result_body(kind="timeout")
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["result", "run1", "--json"])
    assert result.exit_code == 0
    parsed = json.loads(result.stdout)
    assert parsed == body
    assert parsed["failure_envelope"]["next_command"] == "cao workflow result run1"


def test_result_completed_run_renders_no_failure_block(runner):
    """U9 (NFR-3): a COMPLETED run carries no envelope, so the human render shows no
    ``Failure:`` block — the success render is unchanged."""
    body = {
        "run_id": "run1",
        "workflow_name": "wf",
        "state": "completed",
        "steps": [{"id": "s1", "state": "completed", "attempts": 1}],
        "started_at": "t",
        "finished_at": "t2",
        "kind": None,
    }
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["result", "run1"])
    assert result.exit_code == 0
    assert "Failure:" not in result.output


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------
def test_cancel_happy(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, {"success": True, "run_id": "run1"})
        result = runner.invoke(workflow, ["cancel", "run1"])
    assert result.exit_code == 0
    assert "cancelling" in result.output
    # cancel is a quick write — it correctly keeps the flat MCP_REQUEST_TIMEOUT.
    _, kwargs = mock_req.post.call_args
    assert kwargs["timeout"] == MCP_REQUEST_TIMEOUT


def test_cancel_finished_409(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(409, {"detail": "run 'run1' is already completed"})
        result = runner.invoke(workflow, ["cancel", "run1"])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# list (Bug 1: a script-tier row's step_count=None must not crash the table)
# ---------------------------------------------------------------------------
def test_list_renders_none_step_count_as_dash(runner):
    """A script spec indexes with step_count=None (run-time-determined). The table
    must render that as '-', never crash formatting None with the :<6 field."""
    rows = [
        {"name": "yamlwf", "mode": "sequential", "step_count": 3, "description": "a yaml one"},
        {"name": "scriptwf", "mode": "script", "step_count": None, "description": "a script one"},
    ]
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, rows)
        result = runner.invoke(workflow, ["list"])
    assert result.exit_code == 0
    # The YAML row shows its numeric count; the script row shows the placeholder.
    # Assert on the rendered data lines specifically — the header underline is a
    # run of dashes, so a bare "'-' in output" would pass even without the fix.
    lines = result.output.splitlines()
    yaml_line = next(line for line in lines if line.startswith("yamlwf"))
    script_line = next(line for line in lines if line.startswith("scriptwf"))
    assert "3" in yaml_line.split()  # YAML row's numeric step count
    assert "-" in script_line.split()  # script row renders None as the placeholder
    assert "None" not in script_line  # never the literal None


def test_list_all_rows_script_none_step_count(runner):
    """Edge case: a listing of ONLY script specs (every step_count None) still
    renders every row without a TypeError."""
    rows = [
        {"name": "s1", "mode": "script", "step_count": None, "description": ""},
        {"name": "s2", "mode": "script", "step_count": None, "description": "second"},
    ]
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, rows)
        result = runner.invoke(workflow, ["list"])
    assert result.exit_code == 0
    assert "s1" in result.output and "s2" in result.output


def test_list_empty(runner):
    """Edge case: an empty index prints a friendly message, not an empty table."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, [])
        result = runner.invoke(workflow, ["list"])
    assert result.exit_code == 0
    assert "No workflows found" in result.output


def test_list_json_passthrough_preserves_none(runner):
    """The --json path emits rows verbatim (step_count stays null), never coerced."""
    rows = [{"name": "scriptwf", "mode": "script", "step_count": None, "description": ""}]
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.get.return_value = _resp(200, rows)
        result = runner.invoke(workflow, ["list", "--json"])
    assert result.exit_code == 0
    assert '"step_count": null' in result.output


# ---------------------------------------------------------------------------
# step — single-step re-execution against a recorded run (issue #640)
# ---------------------------------------------------------------------------
def _replay_body(**overrides):
    """A ``:replay`` response body (the shape ``replay_single_step`` returns)."""
    body = {
        "run_id": "run1",
        "step_id": "s2",
        "provider": "claude_code",
        "agent": "reviewer",
        "prompt": "write about 42 for cats",
        "terminal_id": "t1",
        "last_message": "done",
        "output": {"answer": "fresh"},
        "validated": True,
        "error": None,
        "error_kind": None,
    }
    body.update(overrides)
    return body


def test_step_replays_one_step_and_renders_prompt_and_output(runner):
    """Happy path: POSTs the :replay route, renders the resolved prompt + output, exits 0."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, _replay_body())
        result = runner.invoke(workflow, ["step", "run1", "s2"])
    assert result.exit_code == 0
    args, kwargs = mock_req.post.call_args
    assert args[0].endswith("/workflows/runs/run1/steps/s2:replay")
    # No override sent when neither flag is given (the server reuses the snapshot).
    assert kwargs["json"] == {}
    # A step runs an agent inline server-side, so this is a BLOCKING client path —
    # but it runs at most ONE step, so it takes the single-step ceiling, NOT the
    # multi-step WORKFLOW_RUN_REQUEST_TIMEOUT (~2.45h of idle socket on a hung
    # server). Bracketed on both sides so neither drift is silent.
    assert kwargs["timeout"] == WORKFLOW_STEP_REQUEST_TIMEOUT
    assert MCP_REQUEST_TIMEOUT < WORKFLOW_STEP_REQUEST_TIMEOUT < WORKFLOW_RUN_REQUEST_TIMEOUT
    assert WORKFLOW_STEP_REQUEST_TIMEOUT == WORKFLOW_STEP_TIMEOUT + 180.0
    assert "write about 42 for cats" in result.output
    assert '"answer": "fresh"' in result.output


def test_step_json_emits_body_verbatim(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, _replay_body())
        result = runner.invoke(workflow, ["step", "run1", "s2", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output) == _replay_body()


def test_step_prompt_override_is_sent(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, _replay_body(prompt="be terse"))
        result = runner.invoke(workflow, ["step", "run1", "s2", "--prompt-override", "be terse"])
    assert result.exit_code == 0
    assert mock_req.post.call_args.kwargs["json"] == {"prompt_override": "be terse"}


def test_step_prompt_file_is_read_and_sent(runner, tmp_path):
    prompt_path = tmp_path / "p.md"
    prompt_path.write_text("from a file\n", encoding="utf-8")
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, _replay_body(prompt="from a file\n"))
        result = runner.invoke(workflow, ["step", "run1", "s2", "--prompt-file", str(prompt_path)])
    assert result.exit_code == 0
    assert mock_req.post.call_args.kwargs["json"] == {"prompt_override": "from a file\n"}


def test_step_prompt_flags_are_mutually_exclusive(runner, tmp_path):
    """Both prompt flags together is rejected BEFORE any request is issued."""
    prompt_path = tmp_path / "p.md"
    prompt_path.write_text("x", encoding="utf-8")
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        result = runner.invoke(
            workflow,
            ["step", "run1", "s2", "--prompt-file", str(prompt_path), "--prompt-override", "y"],
        )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output
    assert mock_req.post.called is False


def test_step_missing_prompt_file_is_a_clear_error(runner, tmp_path):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        result = runner.invoke(
            workflow, ["step", "run1", "s2", "--prompt-file", str(tmp_path / "nope.md")]
        )
    assert result.exit_code != 0
    assert "could not read --prompt-file" in result.output
    assert mock_req.post.called is False


def test_step_empty_prompt_override_is_rejected_before_any_request(runner):
    """An empty override is not ``None``: without this it POSTed a blank prompt."""
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        result = runner.invoke(workflow, ["step", "run1", "s2", "--prompt-override", ""])
    assert result.exit_code != 0
    assert "--prompt-override is empty" in result.output
    assert mock_req.post.called is False


def test_step_whitespace_only_prompt_file_is_rejected_and_names_the_file(runner, tmp_path):
    """The common shape of the mistake: a "prompt file" holding only a newline."""
    prompt_path = tmp_path / "blank.md"
    prompt_path.write_text("\n  \n", encoding="utf-8")
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        result = runner.invoke(workflow, ["step", "run1", "s2", "--prompt-file", str(prompt_path)])
    assert result.exit_code != 0
    assert "is empty" in result.output
    assert str(prompt_path) in result.output  # names the file, not just the flag
    assert mock_req.post.called is False


def test_step_renders_a_run_with_no_structured_output(runner):
    """A step that emitted nothing structured still succeeds — output is just absent.

    Distinct from the failure path below: no ``error``, so exit 0, and the render says
    so explicitly rather than printing an empty ``Output:`` heading.
    """
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(
            200, _replay_body(output=None, validated=None, last_message="all done")
        )
        result = runner.invoke(workflow, ["step", "run1", "s2"])
    assert result.exit_code == 0
    assert "(no structured output)" in result.output
    assert "all done" in result.output


def test_step_unknown_run_surfaces_the_server_detail(runner):
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(404, {"detail": "run 'run1' has no step 's9'"})
        result = runner.invoke(workflow, ["step", "run1", "s9"])
    assert result.exit_code != 0
    assert "has no step 's9'" in result.output


def test_step_unresolvable_prompt_400_surfaces_detail(runner):
    detail = "cannot resolve the prompt for step 's2' of run 'run1': ... produced no output"
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(400, {"detail": detail})
        result = runner.invoke(workflow, ["step", "run1", "s2"])
    assert result.exit_code != 0
    assert "produced no output" in result.output


def test_step_failed_step_exits_1(runner):
    """A failed step is a 200 whose body carries ``error`` — the exit code follows it."""
    body = _replay_body(error="terminal reached ERROR", error_kind="error", output=None)
    with patch("cli_agent_orchestrator.cli.commands.workflow.api_http") as mock_req:
        mock_req.post.return_value = _resp(200, body)
        result = runner.invoke(workflow, ["step", "run1", "s2"])
    assert result.exit_code == 1
    assert "terminal reached ERROR" in result.output


def test_step_unreachable_server(runner):
    with patch(
        "cli_agent_orchestrator.cli.commands.workflow.api_http.post",
        side_effect=requests.exceptions.ConnectionError("refused"),
    ):
        result = runner.invoke(workflow, ["step", "run1", "s2"])
    assert result.exit_code != 0
    assert "could not reach cao-server" in result.output


def test_approve_help_does_not_offer_an_agent_off_switch(runner):
    result = runner.invoke(workflow, ["approve", "--help"])
    assert result.exit_code == 0
    assert "workflow.require_approval" not in result.output
    assert "settings.json" not in result.output
    assert "operator" in result.output and "disabled enforcement" in result.output
