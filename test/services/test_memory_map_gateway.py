"""Remote map requests retain caller identity and owner-side filtering."""

import asyncio
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

# Bound here, before a test patches the memory settings.
import cli_agent_orchestrator.services.workflow_retention  # noqa: F401
from cli_agent_orchestrator.services import memory_gateway


def test_map_gateway_forwards_context_to_owner(monkeypatch):
    captured = {}

    def fake_post(path, body):
        captured.update({"path": path, "body": body})
        return {"success": True, "counts_by_kind": {}, "entities": []}

    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: "http://example.invalid")
    monkeypatch.setattr(memory_gateway, "_post", fake_post)
    result = asyncio.run(
        memory_gateway.map_memory_entities(
            scope="session",
            entity_id=None,
            kind="pr",
            limit=5,
            terminal_context={"session_name": "synthetic"},
        )
    )
    assert result["success"] is True
    assert captured == {
        "path": "/internal/memory/map",
        "body": {
            "scope": "session",
            "entity_id": None,
            "kind": "pr",
            "limit": 5,
            "terminal_context": {"session_name": "synthetic"},
        },
    }


def test_map_route_requires_read_permission():
    from cli_agent_orchestrator.api.main import app

    route = next(route for route in app.routes if route.path == "/internal/memory/map")
    assert "POST" in route.methods
    assert route.dependant.dependencies


def test_disabled_map_is_absent_from_mcp_tools():
    from cli_agent_orchestrator.mcp_server.server import mcp

    assert "memory_map" not in {tool.name for tool in asyncio.run(mcp._list_tools())}


def test_map_registration_tracks_entities_configuration(monkeypatch):
    from fastmcp import FastMCP

    from cli_agent_orchestrator.mcp_server import server
    from cli_agent_orchestrator.services import memory_entities

    scratch = FastMCP("memory-map-registration")
    monkeypatch.setattr(server, "mcp", scratch)
    monkeypatch.setattr(memory_entities, "configuration", lambda: (False, {}))
    assert server._register_memory_map(server.memory_map) is server.memory_map
    assert "memory_map" not in {tool.name for tool in asyncio.run(scratch._list_tools())}

    monkeypatch.setattr(memory_entities, "configuration", lambda: (True, {}))
    server._register_memory_map(server.memory_map)
    assert "memory_map" in {tool.name for tool in asyncio.run(scratch._list_tools())}


def test_owner_route_filters_each_caller(tmp_path, isolated_memory_db, monkeypatch):
    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.memory_service import MemoryService

    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"enabled": True, "entities": {"enabled": True}},
    )
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for name, body in (("alpha", "PR #42"), ("beta", "issue #9")):
        asyncio.run(
            service.store(
                body, scope="session", key=f"note-{name}", terminal_context={"session_name": name}
            )
        )
    monkeypatch.setattr(main, "_get_memory_service", lambda: service)
    route = next(route for route in main.app.routes if route.path == "/internal/memory/map")
    main.app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: ["memory:read"]
    try:
        with TestClient(main.app, base_url="http://localhost") as client:
            for name, expected in (("alpha", "pr:42"), ("beta", "issue:9")):
                response = client.post(
                    "/internal/memory/map", json={"terminal_context": {"session_name": name}}
                )
                assert response.status_code == 200
                assert [item["entity_id"] for item in response.json()["entities"]] == [expected]
    finally:
        main.app.dependency_overrides.clear()


def test_owner_route_rejects_invalid_map_arguments(tmp_path, isolated_memory_db, monkeypatch):
    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.memory_service import MemoryService

    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"enabled": True, "entities": {"enabled": True}},
    )
    monkeypatch.setattr(
        main,
        "_get_memory_service",
        lambda: MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db),
    )
    route = next(route for route in main.app.routes if route.path == "/internal/memory/map")
    main.app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: ["memory:read"]
    try:
        with TestClient(main.app, base_url="http://localhost") as client:
            response = client.post("/internal/memory/map", json={"scope": "unknown"})
        assert response.status_code == 422
        assert response.json() == {
            "success": False,
            "error_kind": "invalid_argument",
            "error": "invalid memory map argument",
        }
    finally:
        main.app.dependency_overrides.clear()


def test_map_gateway_passes_through_invalid_argument(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")
    error = {
        "success": False,
        "error_kind": "invalid_argument",
        "error": "invalid memory map argument",
    }
    response = Mock(status_code=422)
    response.json.return_value = error
    with patch.object(memory_gateway.requests, "post", return_value=response):
        assert memory_gateway._post("/internal/memory/map", {"scope": "unknown"}) == error
    response.raise_for_status.assert_not_called()


def test_memory_map_tool_success_disabled_and_errors(monkeypatch):
    from cli_agent_orchestrator.mcp_server import server
    from cli_agent_orchestrator.services import memory_entities, settings_service

    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(memory_entities, "configuration", lambda: (True, {}))
    expected = {"success": True, "counts_by_kind": {"pr": 1}, "entities": []}
    captured = []

    async def map_request(**kwargs):
        captured.append(kwargs)
        return expected

    monkeypatch.setattr(memory_gateway, "map_memory_entities", map_request)
    arguments = {"scope": "global", "entity_id": None, "kind": "pr", "limit": 3}
    assert asyncio.run(server.memory_map(**arguments)) == expected
    assert captured[0]["scope"] == "global"
    assert captured[0]["kind"] == "pr"
    assert captured[0]["limit"] == 3
    monkeypatch.setattr(memory_entities, "configuration", lambda: (False, {}))
    assert asyncio.run(server.memory_map(**arguments)) == {"success": False, "disabled": True}
    monkeypatch.setattr(memory_entities, "configuration", lambda: (True, {}))

    async def invalid_map(**_kwargs):
        raise ValueError("invalid scope")

    monkeypatch.setattr(memory_gateway, "map_memory_entities", invalid_map)
    assert asyncio.run(server.memory_map(**arguments)) == {
        "success": False,
        "error_kind": "invalid_argument",
        "error": "invalid memory map argument",
    }
