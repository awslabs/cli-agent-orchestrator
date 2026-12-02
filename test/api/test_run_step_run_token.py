"""What a run token can and cannot do at the HTTP boundary (issue #829).

A run token is the credential of one script-tier workflow run
(``security/run_tokens.py``). ``test_script_step_auth_enabled.py`` shows the
reported case working end to end. This module covers the limits the fix has to
keep:

* the token serves the run and generation it was minted for, and no other;
* no route other than ``POST /terminals/run-step`` accepts it, in local-token
  mode and with an identity provider;
* a request without a valid credential is refused as before;
* the operator's own bearer works on run-step as before.

Tokens are minted through the production ``run_tokens.mint``. Runs are real
journal rows with a live record, so a refusal can only come from the check under
test and not from a missing run. Only the provider launch behind
``run_agent_step`` is stubbed.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from test.security.test_authz_matrix import _fill, _handlers_stubbed
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.constants import TERMINALS_RUN_STEP_ROUTE
from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
from cli_agent_orchestrator.models.workflow_runtime import RunState
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.security import auth, run_tokens
from cli_agent_orchestrator.services import workflow_journal, workflow_service
from cli_agent_orchestrator.services.script_runner import ScriptRunRecord

_RUN_AGENT_STEP = "cli_agent_orchestrator.api.main.run_agent_step"
RUN_STEP = ("POST", TERMINALS_RUN_STEP_ROUTE)
TS = "2026-12-01T00:00:00Z"
IDP_AUDIENCE = "cao-api"
IDP_ISSUER = "https://idp.example"

_AUTH_VARS = (
    "AUTH0_DOMAIN",
    "AUTH0_AUDIENCE",
    "CAO_AUTH_JWKS_URI",
    "CAO_AUTH_AUDIENCE",
    "CAO_AUTH_ISSUER",
    "CAO_AUTH_LOCAL_TOKEN",
)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A temporary journal, an empty run registry, no auth variables, no live tokens."""
    monkeypatch.setattr(
        "cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db", raising=True
    )
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    for var in _AUTH_VARS:
        monkeypatch.delenv(var, raising=False)
    auth.get_jwks_cache().clear()
    before = dict(workflow_service.run_registry)
    workflow_service.run_registry.clear()
    api_main.app.state.plugin_registry = PluginRegistry()
    yield
    for run_id in list(run_tokens._digest_by_run):
        run_tokens.revoke_run(run_id)
    workflow_service.run_registry.clear()
    workflow_service.run_registry.update(before)
    auth.get_jwks_cache().clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(api_main.app, base_url="http://localhost", raise_server_exceptions=False)


@pytest.fixture
def operator_token(monkeypatch: pytest.MonkeyPatch) -> str:
    """Local-token mode: the operator's bearer, built at run time."""
    token = secrets.token_hex(16)
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
    assert auth.is_local_token_mode()
    return token


class _FakeJwksClient:
    def __init__(self, public_key: Any) -> None:
        self._public_key = public_key

    def get_signing_key_from_jwt(self, _token: str) -> Any:
        return type("_Key", (), {"key": self._public_key})()


@pytest.fixture
def idp_tokens(monkeypatch: pytest.MonkeyPatch) -> Dict[str, str]:
    """Identity-provider mode with real JWT verification against a local key.

    Returns one signed token per scope tier. No ``CAO_AUTH_LOCAL_TOKEN`` is set,
    so the server holds no operator bearer it could hand to a script.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setenv("CAO_AUTH_JWKS_URI", f"{IDP_ISSUER}/.well-known/jwks.json")
    monkeypatch.setenv("CAO_AUTH_AUDIENCE", IDP_AUDIENCE)
    monkeypatch.setattr(
        auth.get_jwks_cache(), "get_client", lambda _uri: _FakeJwksClient(key.public_key())
    )
    assert auth.is_idp_configured() and not auth.is_local_token_mode()
    now = datetime.now(timezone.utc)

    def _signed(scope: str) -> str:
        claims = {
            "aud": IDP_AUDIENCE,
            "iss": IDP_ISSUER,
            "iat": now,
            "exp": now + timedelta(hours=1),
            "scope": scope,
        }
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"})

    return {scope: _signed(scope) for scope in auth.FULL_SCOPE_SET}


def _register_run(run_id: str, generation: str = "1") -> ScriptRunRecord:
    """Journal a script run and publish its live record, as the run route does."""
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot='{"source":"","launch_guard":null}',
        inputs_json="{}",
        state="running",
        started_at=TS,
        tier="script",
        generation=generation,
    )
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
    )
    workflow_service.run_registry[run_id] = record
    return record


def _body(env_vars: Optional[Dict[str, str]] = None, **extra: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {"provider": "kiro_cli", "agent": "developer", "prompt": "do it"}
    if env_vars is not None:
        body["env_vars"] = env_vars
    body.update(extra)
    return body


def _env(run_id: str, generation: str = "1", step_id: str = "s1") -> Dict[str, str]:
    return {
        "CAO_WORKFLOW_RUN_ID": run_id,
        "CAO_WORKFLOW_GENERATION": generation,
        "CAO_WORKFLOW_STEP_ID": step_id,
    }


def _bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _stub_launch() -> Any:
    return patch(
        _RUN_AGENT_STEP,
        new=AsyncMock(
            return_value=AgentStepResult(
                terminal_id="fresh-terminal",
                last_message="the answer",
                status=TerminalStatus.COMPLETED,
            )
        ),
    )


# ---------------------------------------------------------------------------
# The token serves its own run
# ---------------------------------------------------------------------------
def test_run_token_launches_a_step_of_its_own_run(client, operator_token) -> None:
    _register_run("run-a")
    token = run_tokens.mint("run-a", "1")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(_env("run-a")), headers=_bearer(token)
        )

    assert response.status_code == 200, response.text
    assert response.json()["last_message"] == "the answer"
    launch.assert_awaited_once()


def test_run_token_works_with_an_identity_provider(client, idp_tokens) -> None:
    """Identity-provider mode has no local token to forward; the run token still works."""
    _register_run("run-a")
    token = run_tokens.mint("run-a", "1")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(_env("run-a")), headers=_bearer(token)
        )

    assert response.status_code == 200, response.text
    launch.assert_awaited_once()


# ---------------------------------------------------------------------------
# ... and no other run, generation or kind of call
# ---------------------------------------------------------------------------
def test_run_token_cannot_launch_a_step_of_another_run(client, operator_token) -> None:
    """Both runs are live and at the same generation: only the binding differs."""
    _register_run("run-a")
    _register_run("run-b")
    token_a = run_tokens.mint("run-a", "1")
    run_tokens.mint("run-b", "1")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(_env("run-b")), headers=_bearer(token_a)
        )

    assert response.status_code == 403
    launch.assert_not_awaited()


def test_run_token_cannot_be_used_at_another_generation(client, operator_token) -> None:
    """The run is at generation 2 and the request says 2, so the generation fence
    would pass. The token was minted for generation 1, so the request is refused."""
    _register_run("run-a", generation="2")
    token = run_tokens.mint("run-a", "1")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(_env("run-a", generation="2")),
            headers=_bearer(token),
        )

    assert response.status_code == 403
    launch.assert_not_awaited()


def test_run_token_at_a_stale_generation_meets_the_generation_fence(client, operator_token) -> None:
    """The request matches its token, so it passes the binding; the run has moved
    on to generation 2, so the existing fence answers 409 as it does today."""
    _register_run("run-a", generation="2")
    token = run_tokens.mint("run-a", "1")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(_env("run-a", generation="1")),
            headers=_bearer(token),
        )

    assert response.status_code == 409
    launch.assert_not_awaited()


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_body(), id="no-env-vars"),
        pytest.param(_body({}), id="empty-env-vars"),
    ],
)
def test_run_token_cannot_make_a_call_that_names_no_run(client, operator_token, body) -> None:
    """A run token is not a general write credential for run-step: a call outside
    a workflow run (what the handoff tool sends) is refused."""
    _register_run("run-a")
    token = run_tokens.mint("run-a", "1")

    with _stub_launch() as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=body, headers=_bearer(token))

    assert response.status_code == 403
    launch.assert_not_awaited()


def test_a_refused_run_token_call_records_no_job(client, operator_token) -> None:
    """The binding is checked before the handler writes anything."""
    _register_run("run-a")
    _register_run("run-b")
    token_a = run_tokens.mint("run-a", "1")
    job_id = secrets.token_hex(16)

    with (
        _stub_launch(),
        patch.object(api_main, "_record_job_state", new=AsyncMock()) as record_job_state,
    ):
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(_env("run-b"), job_id=job_id),
            headers=_bearer(token_a),
        )

    assert response.status_code == 403
    record_job_state.assert_not_awaited()


# ---------------------------------------------------------------------------
# A token that is not live is refused, and says why without echoing itself
# ---------------------------------------------------------------------------
def test_a_revoked_run_token_is_401(client, operator_token) -> None:
    _register_run("run-a")
    token = run_tokens.mint("run-a", "1")
    run_tokens.revoke(token)

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(_env("run-a")), headers=_bearer(token)
        )

    assert response.status_code == 401
    assert response.headers.get("WWW-Authenticate") == "Bearer"
    assert "run token is not valid" in response.json()["detail"]
    assert token not in response.text
    launch.assert_not_awaited()


def test_a_replaced_run_token_is_401(client, operator_token) -> None:
    """After a resume the earlier process's token is dead, at any generation."""
    _register_run("run-a", generation="2")
    earlier = run_tokens.mint("run-a", "1")
    run_tokens.mint("run-a", "2")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json=_body(_env("run-a", generation="2")),
            headers=_bearer(earlier),
        )

    assert response.status_code == 401
    launch.assert_not_awaited()


def test_a_run_token_that_was_never_minted_is_401(client, operator_token) -> None:
    _register_run("run-a")
    run_tokens.mint("run-a", "1")
    forged = run_tokens.RUN_TOKEN_PREFIX + secrets.token_urlsafe(32)

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(_env("run-a")), headers=_bearer(forged)
        )

    assert response.status_code == 401
    assert forged not in response.text
    launch.assert_not_awaited()


# ---------------------------------------------------------------------------
# What the route did before, it still does
# ---------------------------------------------------------------------------
def test_run_step_without_a_bearer_is_still_401(client, operator_token) -> None:
    """Pins existing behaviour: the issue's own symptom stays the answer for a
    caller with no credential."""
    _register_run("run-a")
    run_tokens.mint("run-a", "1")

    with _stub_launch() as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(_env("run-a")))

    assert response.status_code == 401
    assert response.json() == {"detail": "missing bearer token"}
    assert response.headers.get("WWW-Authenticate") == "Bearer"
    launch.assert_not_awaited()


def test_run_step_with_a_wrong_bearer_is_still_401(client, operator_token) -> None:
    """Pins existing behaviour, message included."""
    _register_run("run-a")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(_env("run-a")), headers=_bearer("wrong")
        )

    assert response.status_code == 401
    assert response.json()["detail"].startswith("invalid token: ")
    launch.assert_not_awaited()


@pytest.mark.parametrize("env_vars", [None, _env("run-a")], ids=["handoff", "script-step"])
def test_the_operator_bearer_still_works_on_run_step(client, operator_token, env_vars) -> None:
    """Pins existing behaviour: the operator's bearer is not bound to a run."""
    _register_run("run-a")

    with _stub_launch() as launch:
        response = client.post(
            TERMINALS_RUN_STEP_ROUTE, json=_body(env_vars), headers=_bearer(operator_token)
        )

    assert response.status_code == 200, response.text
    launch.assert_awaited_once()


def test_a_local_token_written_like_a_run_token_is_still_the_operator(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator may choose any local token, also one with the run-token prefix.
    It was never minted as a run token, so it is checked as the operator's."""
    operator = run_tokens.RUN_TOKEN_PREFIX + secrets.token_urlsafe(32)
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", operator)

    with _stub_launch() as launch:
        response = client.post(TERMINALS_RUN_STEP_ROUTE, json=_body(), headers=_bearer(operator))

    assert response.status_code == 200, response.text
    launch.assert_awaited_once()


def test_identity_provider_scopes_still_gate_run_step(client, idp_tokens) -> None:
    """Pins existing behaviour with real JWTs: read is refused, write and admin pass."""
    with _stub_launch():
        statuses = {
            scope: client.post(
                TERMINALS_RUN_STEP_ROUTE, json=_body(), headers=_bearer(token)
            ).status_code
            for scope, token in idp_tokens.items()
        }

    assert statuses == {auth.SCOPE_READ: 403, auth.SCOPE_WRITE: 200, auth.SCOPE_ADMIN: 200}


# ---------------------------------------------------------------------------
# The caller the route sees
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_run_token_caller_holds_write_scope_only(operator_token) -> None:
    """Not read (it reads nothing) and not admin (plan approval is admin-only)."""
    token = run_tokens.mint("run-a", "7")

    caller = await auth.get_run_step_caller(authorization=f"Bearer {token}")

    assert caller.scopes == [auth.SCOPE_WRITE]
    assert caller.run_grant == run_tokens.RunTokenGrant(run_id="run-a", generation="7")


@pytest.mark.asyncio
async def test_an_operator_caller_has_its_own_scopes_and_no_run_grant(operator_token) -> None:
    caller = await auth.get_run_step_caller(authorization=f"Bearer {operator_token}")

    assert caller.scopes == auth.FULL_SCOPE_SET
    assert caller.run_grant is None


@pytest.mark.asyncio
async def test_with_authentication_off_nothing_is_read_from_the_request() -> None:
    """Pins the default posture: full scope set, no grant, also for a live run
    token in the header. A run token restricts nothing when nothing is enforced."""
    assert not auth.is_auth_enabled()
    token = run_tokens.mint("run-a", "1")

    for authorization in (None, "Bearer anything", f"Bearer {token}"):
        caller = await auth.get_run_step_caller(authorization=authorization)
        assert caller.scopes == auth.FULL_SCOPE_SET
        assert caller.run_grant is None


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_on", [True, False])
async def test_every_bearer_but_a_live_run_token_goes_through_the_general_verifier(
    monkeypatch: pytest.MonkeyPatch, auth_on: bool
) -> None:
    """Run-step has no copy of ``get_current_scopes``: it calls it. A check added
    to the general verifier therefore applies to run-step too. Only a live run
    token is answered without it."""
    if auth_on:
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", secrets.token_urlsafe(32))
    seen: List[Optional[str]] = []

    async def general_verifier(authorization: Optional[str] = None) -> List[str]:
        seen.append(authorization)
        return ["from-the-general-verifier"]

    monkeypatch.setattr(auth, "get_current_scopes", general_verifier)

    for authorization in (None, "Bearer operator-or-anything", "Bearer cao-run-not-live"):
        caller = await auth.get_run_step_caller(authorization=authorization)
        assert caller.scopes == ["from-the-general-verifier"]
        assert caller.run_grant is None
    assert seen == [None, "Bearer operator-or-anything", "Bearer cao-run-not-live"]

    if auth_on:
        live = run_tokens.mint("run-a", "1")
        caller = await auth.get_run_step_caller(authorization=f"Bearer {live}")
        assert caller.run_grant == run_tokens.RunTokenGrant(run_id="run-a", generation="1")
        assert len(seen) == 3, "a live run token is not sent to the general verifier"


@pytest.mark.asyncio
async def test_only_a_401_for_a_run_token_shaped_bearer_gets_the_run_token_message(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """The run-token wording replaces the verifier's 401 detail and nothing else:
    its status and headers are kept, and any other refusal passes through."""
    refusal = HTTPException(status_code=401, detail="verifier said no", headers={"X-From": "v"})

    async def general_verifier(authorization: Optional[str] = None) -> List[str]:
        raise refusal

    monkeypatch.setattr(auth, "get_current_scopes", general_verifier)

    with pytest.raises(HTTPException) as shaped:
        await auth.get_run_step_caller(authorization="Bearer cao-run-not-live")
    assert shaped.value.status_code == 401
    assert shaped.value.detail == auth._RUN_TOKEN_REFUSED
    assert shaped.value.headers == {"X-From": "v"}

    with pytest.raises(HTTPException) as other:
        await auth.get_run_step_caller(authorization="Bearer some-other-bearer")
    assert other.value is refusal

    refusal = HTTPException(status_code=403, detail="a later check refused it")
    with pytest.raises(HTTPException) as forbidden:
        await auth.get_run_step_caller(authorization="Bearer cao-run-not-live")
    assert forbidden.value is refusal


# ---------------------------------------------------------------------------
# No other route accepts a run token
# ---------------------------------------------------------------------------
def test_the_general_verifier_does_not_accept_a_run_token(operator_token) -> None:
    """The WebSocket and SSE handshakes call this verifier directly."""
    token = run_tokens.mint("run-a", "1")
    with pytest.raises(jwt.PyJWTError):
        auth.extract_scopes_from_token(token)


def _probe_every_route(client: TestClient, headers: Dict[str, str]) -> Dict[Tuple[str, str], int]:
    """Request every route of the live table once; handlers are stubbed."""
    overrides = api_main.app.dependency_overrides
    gates = {
        api_main._require_plugins_enabled: lambda: None,
        api_main._require_agui_enabled: lambda: None,
        api_main._require_ephemeral_enabled: lambda: {},
    }
    overrides.update(gates)
    statuses: Dict[Tuple[str, str], int] = {}
    try:
        with _handlers_stubbed():
            for route in api_main.app.routes:
                if not isinstance(route, APIRoute):
                    continue
                for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                    statuses[(method, route.path)] = client.request(
                        method, _fill(route.path), headers=headers
                    ).status_code
    finally:
        for gate in gates:
            overrides.pop(gate, None)
    return statuses


def _assert_only_run_step_admits(
    anonymous: Dict[Tuple[str, str], int], with_run_token: Dict[Tuple[str, str], int]
) -> None:
    # The feature gates are opened, so a route that needs a credential answers 401.
    needs_credential: List[Tuple[str, str]] = [
        key for key, code in anonymous.items() if code == 401
    ]
    assert RUN_STEP in needs_credential
    assert len(needs_credential) > 50, "the probe reached too few gated routes to prove anything"

    differs = {key for key in anonymous if with_run_token[key] != anonymous[key]}
    assert differs == {RUN_STEP}, (
        "a run token changed the answer of a route other than run-step: "
        f"{sorted(differs - {RUN_STEP})}"
    )
    assert with_run_token[RUN_STEP] not in (401, 403)


def test_no_other_route_accepts_a_run_token_in_local_token_mode(client, operator_token) -> None:
    """Every route of the live table answers a live run token exactly as it
    answers a caller with no credential. Run-step is the one exception. The plan
    approval route and every read are in the table, so this is what stops a
    script from approving a plan or reading state with its token."""
    token = run_tokens.mint("run-a", "1")

    anonymous = _probe_every_route(client, {})
    with_run_token = _probe_every_route(client, _bearer(token))

    _assert_only_run_step_admits(anonymous, with_run_token)
    assert with_run_token[("POST", "/workflows/plans/approve")] == 401


def test_no_other_route_accepts_a_run_token_with_an_identity_provider(client, idp_tokens) -> None:
    """The same table check with real JWT verification on every other route."""
    token = run_tokens.mint("run-a", "1")

    anonymous = _probe_every_route(client, {})
    with_run_token = _probe_every_route(client, _bearer(token))

    _assert_only_run_step_admits(anonymous, with_run_token)
    assert with_run_token[("POST", "/workflows/plans/approve")] == 401


def test_the_table_check_can_fail(client, operator_token) -> None:
    """The check above goes red when a second route resolves its caller the
    run-step way. Proven by pointing one admin route's scope source at the
    run-step resolver for the length of this test."""
    token = run_tokens.mint("run-a", "1")
    anonymous = _probe_every_route(client, {})

    api_main.app.dependency_overrides[auth.get_current_scopes] = auth.get_run_step_scopes
    try:
        with_run_token = _probe_every_route(client, _bearer(token))
    finally:
        api_main.app.dependency_overrides.pop(auth.get_current_scopes, None)

    with pytest.raises(AssertionError, match="a run token changed the answer"):
        _assert_only_run_step_admits(anonymous, with_run_token)
