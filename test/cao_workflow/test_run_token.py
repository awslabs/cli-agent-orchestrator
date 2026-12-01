"""The workflow SDK sends its run token (issue #829).

With API authentication on, the server puts a run token in the script's
environment as ``CAO_WORKFLOW_RUN_TOKEN``. The SDK reads it at call time and
sends it as one ``Authorization`` header on its run-step request. With no token
in the environment (authentication off, the default) the request is unchanged.

``test_transport.py`` covers the rest of the transport and ``test_run_step.py``
the rest of ``run_step``; ``test/api/test_script_step_auth_enabled.py`` drives
the SDK against the real route.
"""

from __future__ import annotations

import io
import json
import secrets
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError

import pytest

import cao_workflow
from cao_workflow import _identity
from cao_workflow._transport import _post, _Response

URL = "http://localhost:9889/terminals/run-step"
_IDENTITY = {
    "CAO_WORKFLOW_RUN_ID": "run-1",
    "CAO_WORKFLOW_GENERATION": "1",
    "CAO_API_BASE_URL": "http://localhost:9889",
}


@pytest.fixture
def script_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _IDENTITY.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CAO_WORKFLOW_RUN_TOKEN", raising=False)


@pytest.fixture
def token() -> str:
    return "cao-run-" + secrets.token_urlsafe(32)


class _FakeCM:
    def __enter__(self) -> "_FakeCM":
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(
            {"terminal_id": "t-1", "last_message": "hi", "status": "COMPLETED", "replayed": False}
        ).encode("utf-8")

    def getcode(self) -> int:
        return 200


def _capture_requests(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, str]]:
    """Patch ``urlopen``; return the list each request's headers land in."""
    sent: List[Dict[str, str]] = []

    def fake_urlopen(request: Any, timeout: Optional[float] = None) -> _FakeCM:
        sent.append({key.title(): value for key, value in request.header_items()})
        return _FakeCM()

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)
    return sent


# ---------------------------------------------------------------------------
# The transport: one header, only when there is a token
# ---------------------------------------------------------------------------
def test_post_sends_the_bearer_as_an_authorization_header(monkeypatch, token) -> None:
    sent = _capture_requests(monkeypatch)

    _post(URL, {"a": 1}, bearer=token)

    assert sent == [{"Content-Type": "application/json", "Authorization": f"Bearer {token}"}]


@pytest.mark.parametrize("bearer", [None, ""])
def test_post_without_a_bearer_sends_no_authorization_header(monkeypatch, bearer) -> None:
    """Pins the request the SDK has always sent when authentication is off."""
    sent = _capture_requests(monkeypatch)

    _post(URL, {"a": 1}, bearer=bearer)

    assert sent == [{"Content-Type": "application/json"}]


def test_post_default_is_no_bearer(monkeypatch) -> None:
    sent = _capture_requests(monkeypatch)

    _post(URL, {"a": 1})

    assert sent == [{"Content-Type": "application/json"}]


# ---------------------------------------------------------------------------
# run_step and step: read the token from the environment at call time
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("surface", ["run_step", "step"])
def test_both_surfaces_send_the_run_token(monkeypatch, script_env, token, surface) -> None:
    monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", token)
    sent = _capture_requests(monkeypatch)

    if surface == "step":
        cao_workflow.step("kiro_cli", "reviewer", "hi", recovery="idempotent")
    else:
        cao_workflow.run_step("kiro_cli", "reviewer", "hi")

    assert [headers.get("Authorization") for headers in sent] == [f"Bearer {token}"]


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_no_token_in_the_environment_sends_no_header(monkeypatch, script_env, value) -> None:
    """The server sets the variable only when authentication is on. Without it
    the call is not an error and carries no ``Authorization`` header."""
    if value is not None:
        monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", value)
    sent = _capture_requests(monkeypatch)

    handle = cao_workflow.run_step("kiro_cli", "reviewer", "hi")

    assert handle.output == "hi"
    assert sent == [{"Content-Type": "application/json"}]


def test_the_token_is_read_at_call_time_not_at_import(monkeypatch, script_env, token) -> None:
    sent = _capture_requests(monkeypatch)

    cao_workflow.run_step("kiro_cli", "reviewer", "one")
    monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", token)
    cao_workflow.run_step("kiro_cli", "reviewer", "two")

    assert [headers.get("Authorization") for headers in sent] == [None, f"Bearer {token}"]


def test_the_token_never_enters_the_request_body(monkeypatch, script_env, token) -> None:
    """``env_vars`` in the body is staged into the agent's terminal. The token
    must not travel there: the agent is not the script."""
    monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", token)
    bodies: List[str] = []

    def fake_urlopen(request: Any, timeout: Optional[float] = None) -> _FakeCM:
        bodies.append(request.data.decode("utf-8"))
        return _FakeCM()

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)

    cao_workflow.run_step("kiro_cli", "reviewer", "hi")

    assert len(bodies) == 1 and token not in bodies[0]
    assert set(json.loads(bodies[0])["env_vars"]) == {
        "CAO_WORKFLOW_RUN_ID",
        "CAO_WORKFLOW_GENERATION",
        "CAO_WORKFLOW_STEP_ID",
    }


# ---------------------------------------------------------------------------
# The token is a credential: it reaches no error an author might print or log
# ---------------------------------------------------------------------------
def test_an_http_refusal_does_not_echo_the_token(monkeypatch, script_env, token) -> None:
    monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", token)

    def fake_urlopen(request: Any, timeout: Optional[float] = None) -> Any:
        raise HTTPError(URL, 401, "Unauthorized", None, io.BytesIO(b'{"detail": "refused"}'))  # type: ignore[arg-type]

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)

    with pytest.raises(cao_workflow.ShimHTTPError) as exc_info:
        cao_workflow.run_step("kiro_cli", "reviewer", "hi")

    assert exc_info.value.status == 401
    assert token not in str(exc_info.value) and token not in repr(exc_info.value)
    assert token not in exc_info.value.body


def test_a_transport_failure_does_not_echo_the_token(monkeypatch, script_env, token) -> None:
    monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", token)

    def fake_urlopen(request: Any, timeout: Optional[float] = None) -> Any:
        raise URLError("connection refused")

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)

    with pytest.raises(cao_workflow.ShimTransportError) as exc_info:
        cao_workflow.run_step("kiro_cli", "reviewer", "hi")

    assert token not in str(exc_info.value) and token not in repr(exc_info.value)


def test_a_missing_identity_variable_does_not_echo_the_token(
    monkeypatch, script_env, token
) -> None:
    monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", token)
    monkeypatch.delenv("CAO_WORKFLOW_GENERATION")
    monkeypatch.setattr(cao_workflow, "_post", lambda *a, **k: _Response(status=200, body="{}"))

    with pytest.raises(cao_workflow.ShimIdentityError) as exc_info:
        cao_workflow.run_step("kiro_cli", "reviewer", "hi")

    assert token not in str(exc_info.value)


# ---------------------------------------------------------------------------
# The SDK's copy of the variable name is the server's
# ---------------------------------------------------------------------------
def test_the_variable_name_is_pinned_to_the_servers() -> None:
    """The SDK cannot import ``cli_agent_orchestrator`` (BR-2), so it repeats the
    variable name. A rename on one side only would send no header and bring the
    401 back; this test is what catches that."""
    from cli_agent_orchestrator.security.run_tokens import RUN_TOKEN_ENV_VAR

    assert _identity._RUN_TOKEN_VAR == RUN_TOKEN_ENV_VAR


def test_the_token_variable_cannot_be_forwarded_to_an_agent_terminal() -> None:
    """Pins existing behaviour that the fix relies on: run-step stages only the
    allowlisted ``env_vars`` into the agent's terminal, and the token is not one."""
    from cli_agent_orchestrator.constants import WORKFLOW_ENV_ALLOWLIST

    assert _identity._RUN_TOKEN_VAR not in WORKFLOW_ENV_ALLOWLIST
