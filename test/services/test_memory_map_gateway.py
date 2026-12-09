"""Remote map requests retain caller identity and owner-side filtering."""

import asyncio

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
