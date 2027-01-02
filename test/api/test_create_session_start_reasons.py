"""``POST /sessions`` says why a start failed: ``X-CAO-Start-*`` headers, the body unchanged.

The code comes from the exception the raise site declared (``utils/start_failure.py``), never
from the text, so a client can choose its own message without reading CAO's wording. The body is
exactly what origin/main sent (FastAPI's ``HTTPException`` body, ``{"detail": ...}``); the reason
is only in the headers (CodeQL py/stack-trace-exposure).
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.providers.kiro_capabilities import KiroCapabilityError
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError
from cli_agent_orchestrator.services.terminal_service import IdempotentCreateFailed
from cli_agent_orchestrator.utils.paths import WorkingDirectoryError
from cli_agent_orchestrator.utils.start_failure import (
    StartFailure,
    StartReason,
    declare,
    provider_not_ready_error,
    shell_not_ready_error,
)

_CREATE = "cli_agent_orchestrator.api.main.session_service.create_session"

_HEADERS = {
    "reason": "x-cao-start-reason",
    "provider": "x-cao-start-provider",
    "init_timeout_follows_setting": "x-cao-start-init-timeout-follows-setting",
}


def _start_headers(response):
    """The ``X-CAO-Start-*`` headers of ``response``, as the fields they carry."""
    fields = {}
    for field, name in _HEADERS.items():
        if name in response.headers:
            value = response.headers[name]
            if field == "init_timeout_follows_setting":
                value = {"true": True, "false": False}[value]
            fields[field] = value
    return fields


def _main_body(**fields):
    """The bytes FastAPI's JSON response renders for ``fields`` (as origin/main sent them)."""
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()


def _post(client, error, **params):
    with patch(_CREATE, new=AsyncMock(side_effect=error)):
        return client.post(
            "/sessions", params={"provider": "kiro_cli", "agent_profile": "dev", **params}
        )


@pytest.mark.parametrize(
    "error, status, fields",
    [
        (
            declare(
                ValueError("Session 'cao-a' already exists"), StartFailure(StartReason.NAME_TAKEN)
            ),
            400,
            {"reason": "name_taken"},
        ),
        (
            WorkingDirectoryError("'/nope' is not a folder"),
            400,
            {"reason": "directory_missing"},
        ),
        (
            declare(
                ValueError("Unknown provider type: nope"),
                StartFailure(StartReason.PROVIDER_INVALID),
            ),
            400,
            {"reason": "provider_invalid"},
        ),
        (
            KiroAgentIdentityError("agent_not_found", "dev", "Kiro agent 'dev' was not found"),
            400,
            {"reason": "profile_missing"},
        ),
        (
            KiroAgentIdentityError("identity_mismatch", "dev", "Kiro started agent 'x'"),
            400,
            {"reason": "profile_missing"},
        ),
        (
            KiroAgentIdentityError(
                "identity_mismatch",
                "dev",
                "Kiro agent identity not confirmed for 'dev': the pane stayed in plan mode",
                reason=StartReason.PROFILE_NOT_LOADED,
            ),
            400,
            {"reason": "profile_not_loaded"},
        ),
        (
            KiroAgentIdentityError("fallback_agent", "dev", "Kiro agent 'dev' is refused"),
            400,
            {"reason": "profile_refused"},
        ),
        (
            KiroAgentIdentityError("header_not_found", "dev", "Kiro agent identity not confirmed"),
            400,
            {"reason": "identity_unconfirmed"},
        ),
        (
            KiroCapabilityError("missing_executable", KiroEngine.V2, "kiro-cli was not found."),
            400,
            {"reason": "provider_failed", "provider": "kiro_cli"},
        ),
        (
            provider_not_ready_error(
                "Copilot initialization timed out after 60 seconds",
                provider="copilot_cli",
                follows_init_timeout=False,
            ),
            500,
            {
                "reason": "provider_not_ready",
                "provider": "copilot_cli",
                "init_timeout_follows_setting": False,
            },
        ),
        (
            provider_not_ready_error(
                "Codex initialization timed out after 60s",
                provider="codex",
                follows_init_timeout=True,
            ),
            500,
            {
                "reason": "provider_not_ready",
                "provider": "codex",
                "init_timeout_follows_setting": True,
            },
        ),
        (
            shell_not_ready_error("Shell initialization timed out after 60s", provider="codex"),
            500,
            {"reason": "shell_not_ready", "provider": "codex"},
        ),
        (ValueError("Session 'cao-a' already exists"), 400, {"reason": "unknown"}),
        (RuntimeError("boom"), 500, {"reason": "unknown"}),
    ],
    ids=lambda v: v.get("reason") + "-" + type(v).__name__ if isinstance(v, dict) else None,
)
def test_each_failure_says_its_reason_in_headers_and_the_body_is_mains(
    client, error, status, fields
):
    response = _post(client, error)
    assert response.status_code == status, response.text
    detail = str(error) if status == 400 else f"Failed to create session: {error}"
    # origin/main's ``raise HTTPException(status_code=..., detail=...)``, byte for byte
    assert response.content == _main_body(detail=detail)
    assert _start_headers(response) == fields


def test_the_500_body_is_unchanged(client):
    response = _post(client, RuntimeError("tmux went away"))
    assert response.status_code == 500
    assert response.content == b'{"detail":"Failed to create session: tmux went away"}'
    assert response.headers["x-cao-start-reason"] == "unknown"


def test_a_header_carries_no_text_of_the_exception(client):
    """Only declared fields go out; a provider that is not a type name is not sent."""
    error = declare(
        RuntimeError("secret\r\nX-Evil: 1"),
        StartFailure(StartReason.PROVIDER_FAILED, provider="bad\r\nX-Evil: 1"),
    )
    response = _post(client, error)
    assert response.status_code == 500
    assert _start_headers(response) == {"reason": "provider_failed"}
    assert "x-evil" not in response.headers


def test_a_plain_value_error_with_a_raise_sites_wording_is_still_unknown(client):
    """No text is matched: only the class says the reason."""
    response = _post(client, ValueError("Unknown provider type: nope"))
    assert response.headers["x-cao-start-reason"] == "unknown"


def test_a_directory_refused_before_the_service_is_directory_missing(client):
    """A real path, no mock of the refusal: the boundary's own normalization refuses it."""
    with patch(_CREATE, new=AsyncMock()) as create:
        response = client.post(
            "/sessions",
            params={
                "provider": "kiro_cli",
                "agent_profile": "dev",
                "working_directory": "~no_such_user_for_cao_tests/x",
            },
        )
    assert response.status_code == 400, response.text
    assert response.headers["x-cao-start-reason"] == StartReason.DIRECTORY_MISSING.value
    assert set(response.json()) == {"detail"}
    create.assert_not_called()


def test_a_keyed_replay_of_a_failed_create_says_the_first_tries_reason(client):
    failed = IdempotentCreateFailed(
        "terminal 't1' for idempotency_key 'k' failed to initialize: Codex initialization "
        "timed out after 60s",
        failure=StartFailure(
            StartReason.PROVIDER_NOT_READY, provider="codex", init_timeout_follows_setting=True
        ),
    )
    response = _post(client, failed, idempotency_key="k")
    assert response.status_code == 424, response.text
    # origin/main's 424 body (``_idempotent_create_failed_response``), byte for byte
    assert response.content == _main_body(detail=failed.detail, terminal_id=None)
    assert _start_headers(response) == {
        "reason": "provider_not_ready",
        "provider": "codex",
        "init_timeout_follows_setting": True,
    }


@pytest.mark.parametrize("status", [400, 500])
def test_an_ephemeral_policy_refusal_sends_no_reason(client, status):
    """``docs/api.md`` names it as a 400 or 500 without ``X-CAO-Start-Reason``."""
    from cli_agent_orchestrator.services.ephemeral_service import EphemeralPolicyError

    response = _post(client, EphemeralPolicyError("unexpected_failure", status_code=status))
    assert response.status_code == status, response.text
    assert "x-cao-start-reason" not in response.headers


def test_a_memory_pack_refusal_sends_no_reason(client):
    """Refused before any start is tried, so ``docs/api.md`` names it as a 400 without one."""
    with patch(_CREATE, new=AsyncMock()) as create:
        response = client.post(
            "/sessions",
            params={"provider": "kiro_cli", "agent_profile": "dev"},
            json={"memory_pack": {}},
        )
    assert response.status_code == 400, response.text
    assert "memory_pack" in response.json()["detail"]
    assert "x-cao-start-reason" not in response.headers
    create.assert_not_called()


def test_a_refusal_with_its_own_status_is_unchanged(client):
    """429 (the terminal cap) keeps its plain body: ``reason`` is on a 400, 424 or 500."""
    from cli_agent_orchestrator.models.terminal import TerminalLimitError

    response = _post(client, TerminalLimitError("at the cap"))
    assert response.status_code == 429
    assert "reason" not in response.json()
    assert "x-cao-start-reason" not in response.headers
