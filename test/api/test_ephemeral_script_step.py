"""The request boundary and replay contract for declared ephemeral workflow steps."""

import hashlib
from unittest.mock import AsyncMock, patch

import pytest

from cli_agent_orchestrator.constants import TERMINALS_RUN_STEP_ROUTE
from cli_agent_orchestrator.services.ephemeral_service import canonical_spec_bytes, validate_shape

SPEC = {"purpose": "log_triage", "brief": "Inspect the build log.", "tools": ["fs_read"]}
BODY = {"provider": "claude_code", "prompt": "Triage the failure", "agent_spec": SPEC}


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({"agent": "developer"}, "agent"),
        ({"reuse_terminal_id": "abc12345"}, "reuse_terminal_id"),
        ({"allowed_tools": ["fs_read"]}, "allowed_tools"),
    ],
)
def test_agent_spec_exclusive_request_shape(client, extra, expected):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json={**BODY, **extra})
    assert response.status_code == 422, (expected, response.text)
    assert expected in " ".join(error["msg"] for error in response.json()["detail"])
    launch.assert_not_awaited()


def test_missing_both_agent_forms_is_422(client):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json={"provider": "claude_code", "prompt": "hi"}
        )
    assert response.status_code == 422, response.text
    launch.assert_not_awaited()


def test_declared_spec_requires_a_live_script_step(client):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=BODY)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["rule"] == "agent_spec_requires_script_step"
    launch.assert_not_awaited()


def test_declared_spec_rejects_per_call_model(client):
    with patch("cli_agent_orchestrator.api.main.run_agent_step", new_callable=AsyncMock) as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json={**BODY, "model": "some-model"})
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["rule"] == "model_override_not_allowed"
    launch.assert_not_awaited()


def test_agent_key_is_canonical_over_newlines():
    spec = validate_shape(SPEC)
    crlf_spec = validate_shape({**SPEC, "brief": "Inspect\r\nthe build log."})
    lf_spec = validate_shape({**SPEC, "brief": "Inspect\nthe build log."})
    key = "ephemeral:" + hashlib.sha256(canonical_spec_bytes(spec)).hexdigest()
    assert key.startswith("ephemeral:")
    assert canonical_spec_bytes(crlf_spec) == canonical_spec_bytes(lf_spec)
    assert canonical_spec_bytes(spec) != canonical_spec_bytes(lf_spec)
