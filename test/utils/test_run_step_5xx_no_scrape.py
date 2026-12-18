"""A run-step 5xx never yields a terminal id scraped from its text (issue #1261, part b).

The run-step route sends the worker's id as a ``terminal_id`` field on every 5xx that has
one: 502/504 step outcomes and the output-extraction 500. A plain-string 5xx comes from the
catch-all 500, or from something in front of the server such as a proxy. Text like
``terminal <8hex>`` in it does not name the step's worker. The client used to scrape it,
return it to the supervisor as the worker and, for a remote handoff, DELETE it on that node.
"""

import asyncio
import time
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.utils import orchestration
from cli_agent_orchestrator.utils.orchestration import (
    _parse_run_step_error,
    _run_step_and_build_result,
)

_FOREIGN = "de" * 4  # an 8-hex id that is not the step's worker
_WORKER = "ab" * 4  # the worker the server names as a field
_TEXT = f"Failed to run step: upstream terminal {_FOREIGN} unreachable"
_CLAIM = "0" * 32


def _response(status, detail):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = {"detail": detail}
    return resp


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_plain_string_5xx_text_is_not_scraped(status):
    kind, message, tid, rule = _parse_run_step_error(_response(status, _TEXT))
    assert (kind, message, tid, rule) == (None, _TEXT, None, None)


@pytest.mark.parametrize("status", [500, 502, 504])
def test_plain_string_5xx_not_scraped_even_when_caller_asks(status):
    _, _, tid, _ = _parse_run_step_error(_response(status, _TEXT), scrape_terminal_id=True)
    assert tid is None


def test_plain_string_4xx_scrape_is_unchanged():
    # Part (b) is about 5xx only; an unclaimed 4xx keeps the legacy fallback.
    _, _, tid, _ = _parse_run_step_error(_response(404, f"terminal {_FOREIGN} not found"))
    assert tid == _FOREIGN


def test_structured_5xx_terminal_id_is_read_from_the_field():
    detail = {"message": f"terminal {_WORKER}: no marker", "kind": "extraction_failed"}
    detail["terminal_id"] = _WORKER
    kind, message, tid, rule = _parse_run_step_error(_response(500, detail))
    assert (kind, message, tid, rule) == ("extraction_failed", detail["message"], _WORKER, None)


def _run(response, payload, target_host=None):
    with (
        patch.object(orchestration.requests, "post", return_value=response),
        patch.object(orchestration.requests, "delete") as delete,
    ):
        result = asyncio.run(
            _run_step_and_build_result(
                payload,
                "developer",
                "claude_code",
                600,
                time.time(),
                base_url="http://node-b:9889" if target_host else orchestration.API_BASE_URL,
                target_host=target_host,
            )
        )
    return result, delete


@pytest.mark.parametrize("status", [500, 502, 504])
def test_remote_plain_string_5xx_deletes_nothing(status):
    result, delete = _run(_response(status, _TEXT), {"job_id": "j1"}, target_host="node-b")
    assert result.success is False
    assert result.terminal_id is None
    delete.assert_not_called()
    assert f"Worker terminal {_FOREIGN}" not in result.message
    assert f"remote terminal {_FOREIGN}" not in result.message


@pytest.mark.parametrize("status", [500, 502, 504])
def test_claimed_plain_string_5xx_names_no_worker(status):
    result, _ = _run(_response(status, _TEXT), {"claim_id": _CLAIM})
    assert result.terminal_id is None
    if status == 500:
        # No worker is known, so this is a launch failure and keeps #1240's generic text.
        assert result.message == "ephemeral launch failed (500)"
        assert result.rule == "unexpected_failure"


def test_claimed_structured_extraction_500_keeps_worker_and_message():
    message = f"terminal {_WORKER}: no completion marker"
    detail = {"message": message, "kind": "extraction_failed", "terminal_id": _WORKER}
    result, _ = _run(_response(500, detail), {"claim_id": _CLAIM})
    assert result.terminal_id == _WORKER
    assert result.message == "Handoff failed: " + message
    assert result.rule is None


def test_remote_structured_extraction_500_cleans_only_the_named_worker():
    message = f"terminal {_WORKER}: no completion marker"
    detail = {"message": message, "kind": "extraction_failed", "terminal_id": _WORKER}
    response = _response(500, detail)
    with (
        patch.object(orchestration.requests, "post", return_value=response),
        patch.object(orchestration.requests, "delete") as delete,
    ):
        delete.return_value.status_code = 404
        result = asyncio.run(
            _run_step_and_build_result(
                {"job_id": "j1"},
                "developer",
                "claude_code",
                600,
                time.time(),
                base_url="http://node-b:9889",
                target_host="node-b",
            )
        )
    assert result.terminal_id == _WORKER
    delete.assert_called_once()
    assert delete.call_args[0][0] == f"http://node-b:9889/terminals/{_WORKER}"


def _remote_structured(status, kind, field_tid):
    detail = {"message": "step failed", "kind": kind, "terminal_id": field_tid}
    response = _response(status, detail)
    with (
        patch.object(orchestration.requests, "post", return_value=response),
        patch.object(orchestration.requests, "delete") as delete,
    ):
        delete.return_value.status_code = 404
        result = asyncio.run(
            _run_step_and_build_result(
                {"job_id": "j1"},
                "developer",
                "claude_code",
                600,
                time.time(),
                base_url="http://node-b:9889",
                target_host="node-b",
            )
        )
    return result, delete


_5XX_KINDS = [(500, "extraction_failed"), (502, "error"), (504, "timeout")]


@pytest.mark.parametrize(("status", "kind"), _5XX_KINDS)
@pytest.mark.parametrize("field_tid", [int("ab" * 4, 16), [_WORKER], {"id": _WORKER}])
def test_remote_structured_5xx_non_string_terminal_id_deletes_nothing(status, kind, field_tid):
    # Input validation of the structured id: a 5xx names its worker only through this
    # field, so an id that is not a string is treated as no id.
    result, delete = _remote_structured(status, kind, field_tid)
    assert result.terminal_id is None
    delete.assert_not_called()


@pytest.mark.parametrize(("status", "kind"), _5XX_KINDS)
@pytest.mark.parametrize(
    "field_tid",
    [_WORKER.upper(), _WORKER + "0", _WORKER[:7], f"{_WORKER}/../{_FOREIGN}", f"{_WORKER}\n", ""],
    ids=["upper", "nine", "seven", "path", "newline", "empty"],
)
def test_remote_structured_5xx_malformed_terminal_id_deletes_nothing(status, kind, field_tid):
    result, delete = _remote_structured(status, kind, field_tid)
    assert result.terminal_id is None
    delete.assert_not_called()


@pytest.mark.parametrize(("status", "kind"), _5XX_KINDS)
def test_remote_structured_5xx_valid_terminal_id_is_cleaned(status, kind):
    result, delete = _remote_structured(status, kind, _WORKER)
    assert result.terminal_id == _WORKER
    delete.assert_called_once()
    assert delete.call_args[0][0] == f"http://node-b:9889/terminals/{_WORKER}"


def test_structured_4xx_terminal_id_is_not_revalidated():
    # The id check is for 5xx only; a structured 4xx field is returned as before.
    detail = {"message": "bad", "kind": "ephemeral_policy", "terminal_id": _WORKER.upper()}
    _, _, tid, _ = _parse_run_step_error(_response(400, detail))
    assert tid == _WORKER.upper()
