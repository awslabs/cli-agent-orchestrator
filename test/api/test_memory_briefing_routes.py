"""HTTP coverage for the optional delegation briefing request."""

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

# Synthetic ID used by mocked terminal responses, not a live worker.
TERMINAL_ID = "abcd5678"


def test_http_get_without_pack_omits_briefing_field(client):
    from cli_agent_orchestrator.api import main

    with patch.object(
        main.terminal_service,
        "get_terminal",
        return_value={
            "id": TERMINAL_ID,
            "name": "worker",
            "provider": "codex",
            "session_name": "session",
        },
    ):
        response = client.get("/terminals/" + TERMINAL_ID)
    assert response.status_code == 200
    assert "memory_briefing" not in response.json()


def test_http_create_forwards_pack_and_returns_content_free_record(client):
    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.models.terminal import Terminal

    pack = {"keys": ["safe"], "query": "useful"}
    record = {"briefed": [{"key": "safe", "scope": "global"}], "dropped": [], "digest": "a" * 64}
    worker = Terminal(
        id=TERMINAL_ID,
        name="worker",
        provider="claude_code",
        session_name="test-session",
        memory_briefing=record,
    )
    with (
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_enabled", return_value=True
        ),
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_briefing_enabled",
            return_value=True,
        ),
        patch(
            "cli_agent_orchestrator.services.memory_gateway.remote_memory_url", return_value=None
        ),
        patch.object(
            main.terminal_service, "create_terminal", new_callable=AsyncMock, return_value=worker
        ) as spawn,
    ):
        response = client.post(
            "/sessions/test-session/terminals",
            params={
                "agent_profile": "developer",
                "caller_id": "dcba" + "8765",
                "provider": "claude_code",
            },
            json={"memory_pack": pack},
        )
    assert response.status_code == 201
    assert spawn.call_args.kwargs["memory_pack"] == pack
    assert response.json()["memory_briefing"] == record


@pytest.mark.parametrize("route", ["create", "run-step"])
def test_bad_memory_pack_is_rejected_before_spawning(client, route):
    from cli_agent_orchestrator.api import main

    pack = {"keys": ["bad/key"]}
    with (
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_enabled", return_value=True
        ),
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_briefing_enabled",
            return_value=True,
        ),
        patch.object(main.terminal_service, "create_terminal") as spawn,
    ):
        if route == "create":
            response = client.post(
                "/sessions/cao-test-session/terminals",
                params={"agent_profile": "developer", "caller_id": "dcba" + "8765"},
                json={"memory_pack": pack},
            )
        else:
            response = client.post(
                "/terminals/run-step",
                json={
                    "provider": "codex",
                    "agent": "developer",
                    "prompt": "task",
                    "memory_pack": pack,
                },
            )
    assert response.status_code == 400
    spawn.assert_not_called()


@pytest.mark.parametrize("pack", [["safe"], "safe"])
def test_non_object_memory_pack_fails_body_validation(client, pack):
    response = client.post(
        "/sessions/cao-test-session/terminals",
        params={"agent_profile": "developer", "caller_id": "dcba8765"},
        json={"memory_pack": pack},
    )
    assert response.status_code == 422


def test_reuse_rejects_memory_pack_before_running_step(client):
    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus

    terminal_id = TERMINAL_ID
    step_result = AgentStepResult(
        terminal_id=terminal_id, last_message="done", status=TerminalStatus.COMPLETED
    )
    with (
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_enabled", return_value=True
        ),
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_briefing_enabled",
            return_value=True,
        ),
        patch(
            "cli_agent_orchestrator.services.memory_gateway.remote_memory_url", return_value=None
        ),
        patch.object(main, "run_agent_step", new=AsyncMock(return_value=step_result)) as run_step,
    ):
        response = client.post(
            "/terminals/run-step",
            json={
                "provider": "codex",
                "agent": "developer",
                "prompt": "task",
                "reuse_terminal_id": terminal_id,
                "memory_pack": {"keys": ["safe"]},
            },
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "memory_pack cannot be combined with reuse_terminal_id"
    run_step.assert_not_called()


def test_run_step_and_handoff_result_carry_briefing(client):
    from test.services.test_agent_step import _patch_terminal_layer

    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.services.agent_step import run_agent_step
    from cli_agent_orchestrator.utils.orchestration import _run_step_and_build_result

    pack = {"keys": ["safe"]}
    record = {"briefed": [{"key": "safe", "scope": "global"}], "dropped": [], "digest": "a" * 64}
    create, send, delete, get_output, exit_cli, get_wd, wait, status = _patch_terminal_layer()
    with (
        create,
        send,
        delete,
        get_output,
        exit_cli,
        get_wd,
        wait,
        status,
        patch(
            "cli_agent_orchestrator.clients.database.get_terminal_metadata",
            return_value={"memory_briefing": record},
        ),
    ):
        result = asyncio.run(run_agent_step("kiro_cli", "developer", "task", memory_pack=pack))
    assert result.memory_briefing == record
    with (
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_enabled", return_value=True
        ),
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_briefing_enabled",
            return_value=True,
        ),
        patch(
            "cli_agent_orchestrator.services.memory_gateway.remote_memory_url", return_value=None
        ),
        patch.object(main, "run_agent_step", new=AsyncMock(return_value=result)) as step,
    ):
        response = client.post(
            "/terminals/run-step",
            json={
                "provider": "kiro_cli",
                "agent": "developer",
                "prompt": "task",
                "memory_pack": pack,
            },
        )
    assert response.status_code == 200
    assert step.call_args.kwargs["memory_pack"] == pack
    assert response.json()["memory_briefing"] == record
    with patch("cli_agent_orchestrator.utils.orchestration.requests.post", return_value=response):
        handoff = asyncio.run(
            _run_step_and_build_result(
                {"memory_pack": pack}, "developer", "kiro_cli", 10, time.time()
            )
        )
    assert handoff.memory_briefing == record


def test_briefed_early_handoff_reuses_without_pack_and_returns_creation_record(client):
    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
    from cli_agent_orchestrator.utils import orchestration

    record = {"briefed": [{"key": "orig", "scope": "global"}], "dropped": [], "digest": "a" * 64}
    terminal_id = TERMINAL_ID
    step_result = AgentStepResult(
        terminal_id=terminal_id, last_message="done", status=TerminalStatus.COMPLETED
    )
    seen = []

    def run_real_route(url, **kwargs):
        assert url.endswith("/terminals/run-step")
        return client.post("/terminals/run-step", json=kwargs["json"])

    with (
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_enabled", return_value=True
        ),
        patch(
            "cli_agent_orchestrator.services.settings_service.is_memory_briefing_enabled",
            return_value=True,
        ),
        patch(
            "cli_agent_orchestrator.services.memory_gateway.remote_memory_url", return_value=None
        ),
        patch.object(
            orchestration,
            "_resolve_handoff_provider",
            return_value=orchestration.HandoffContext(
                provider="kiro_cli", session_name=None, caller_id=None, allowed_tools=None
            ),
        ),
        patch.object(
            orchestration, "_create_terminal", return_value=(terminal_id, "kiro_cli")
        ) as create,
        patch.object(orchestration, "_get_briefing_record", return_value=record) as get_record,
        patch.object(
            orchestration, "_delete_terminal_impl", return_value={"success": True}
        ) as delete,
        patch.object(orchestration.requests, "post", side_effect=run_real_route),
        patch.object(main, "run_agent_step", new=AsyncMock(return_value=step_result)) as run_step,
    ):
        result = asyncio.run(
            orchestration._handoff_impl(
                "developer", "Do task", memory={"keys": ["orig"]}, on_terminal_id=seen.append
            )
        )
    assert create.call_args.kwargs["memory_pack"] == {
        "keys": ["orig"],
        "query": "",
        "access": "read_write",
    }
    assert seen == [terminal_id]
    assert result.success is True
    assert result.memory_briefing == record
    assert run_step.call_args.kwargs["reuse_terminal_id"] == terminal_id
    assert run_step.call_args.kwargs["memory_pack"] is None
    get_record.assert_called_once_with(terminal_id)
    delete.assert_called_once()
