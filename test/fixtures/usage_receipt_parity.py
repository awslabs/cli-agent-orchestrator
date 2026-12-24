"""Collect the memory output an agent sees, for the usage-receipt parity test (#1329).

``test/fixtures/usage_receipt_parity_base.json`` is what :func:`collect` returned on the commit
before usage receipts existed (71cbf2f41900ff5f4d876284fc05f7751ed94a3a). The notes and dates are
invented and fixed. ``connections`` counts the database connections each call opened, so an
extra one shows up too.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

CONTEXT = {
    "terminal_id": "abcdef12",
    "session_name": "parity-session",
    "provider": "claude_code",
    "agent_profile": "parity-agent",
    "cwd": "/parity/project",
}
NOTES = [
    ("cobalt-rule", "global", None, "feedback", "Use the cobalt valve before the amber one."),
    ("shared-name", "global", None, "reference", "The global cobalt entry."),
    ("shared-name", "project", "parity-project", "project", "The project cobalt entry."),
    ("project-fact", "project", "parity-project", "project", "The cobalt pump is in bay four."),
    ("session-fact", "session", "parity-session", "project", "The cobalt test runs tonight."),
    ("agent-fact", "agent", "parity-agent", "feedback", "Check cobalt levels twice."),
]


def fast_engine(path: Path, **connect_args: Any) -> Any:
    """A SQLite engine that skips disk syncs, which are most of a small test's time."""
    engine = create_engine(
        f"sqlite:///{path}", connect_args={"check_same_thread": False, **connect_args}
    )

    @event.listens_for(engine, "connect")
    def no_sync(connection: Any, _record: Any) -> None:
        connection.execute("PRAGMA synchronous = OFF")

    return engine


def build_store(base_dir: Path, engine: Any) -> None:
    """Write :data:`NOTES` with fixed dates, their index lines and their metadata rows."""
    from cli_agent_orchestrator.services.memory_service import MemoryService

    service = MemoryService(base_dir=base_dir, db_engine=engine)
    for number, (key, scope, scope_id, memory_type, body) in enumerate(NOTES, start=1):
        path = service.get_wiki_path(scope, scope_id, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"# {key}\n"
            f"<!-- id: 00000000-0000-0000-0000-00000000000{number} | scope: {scope} | "
            f"type: {memory_type} | tags: parity -->\n\n"
            f"## 2026-01-0{number}T00:00:00Z\nAn earlier cobalt line.\n\n"
            f"## 2026-02-0{number}T00:00:00Z\n{body}\n",
            encoding="utf-8",
        )
        stamp = f"2026-02-0{number}T00:00:00Z"
        service._update_index(scope, scope_id, key, memory_type, "parity", body, stamp, "update")
        service._upsert_metadata(
            key=key,
            memory_type=memory_type,
            scope=scope,
            scope_id=scope_id,
            file_path=str(path),
            tags="parity",
            source_provider="claude_code",
            source_terminal_id=None,
            token_estimate=10,
        )


def collect(sandbox: Path) -> dict[str, dict[str, Any]]:
    """Run every read an agent can make and return its exact output, by name."""
    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.mcp_server import server
    from cli_agent_orchestrator.services import memory_relationship_service, memory_service

    base_dir = sandbox / "memory"
    engine = fast_engine(sandbox / "state.db")
    database.Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    results: dict[str, dict[str, Any]] = {}
    opened = 0
    connect = sqlite3.connect

    def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal opened
        opened += 1
        return connect(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CAO_PROJECT_ID", "parity-project")
        patch.setattr(memory_service, "MEMORY_BASE_DIR", base_dir)
        patch.setattr(database, "SessionLocal", factory)
        patch.setattr(memory_relationship_service, "SessionLocal", factory)
        patch.setattr(server, "_get_terminal_context_from_env", lambda: dict(CONTEXT))
        patch.setattr(main, "_get_memory_service", memory_service.MemoryService)
        build_store(base_dir, engine)
        client = TestClient(main.app, base_url="http://localhost")
        patch.setattr(sqlite3, "connect", counting_connect)
        patch.setattr(sqlite3.dbapi2, "connect", counting_connect)

        def record(name: str, call: Callable[[], str]) -> None:
            nonlocal opened
            # Each call starts with empty pools, so every connection it needs is counted.
            engine.dispose()
            database.engine.dispose()
            opened = 0
            text = call().replace(str(sandbox), "<sandbox>")
            text = re.sub(r"\d{4}-\d\d-\d\dT[\d:]+Z(?=[^>]{0,2}>)", "<now>", text)
            results[name] = {"output": text, "connections": opened}

        def tool(function: Any, **kwargs: Any) -> Callable[[], str]:
            return lambda: json.dumps(asyncio.run(function(**kwargs)))

        def route(path: str, body: dict[str, Any]) -> Callable[[], str]:
            def call() -> str:
                response = client.post(path, json={**body, "terminal_context": CONTEXT})
                return f"{response.status_code} {response.text}"

            return call

        get: dict[str, Any] = {"scope": None, "include_history": False, "max_chars": 8000}
        record("get", tool(server.memory_get, **{**get, "key": "cobalt-rule"}))
        record(
            "get_history",
            tool(server.memory_get, **{**get, "key": "session-fact", "include_history": True}),
        )
        record(
            "get_clipped", tool(server.memory_get, **{**get, "key": "agent-fact", "max_chars": 5})
        )
        record("get_ambiguous", tool(server.memory_get, **{**get, "key": "shared-name"}))
        record("get_missing", tool(server.memory_get, **{**get, "key": "no-such-note"}))
        recall: dict[str, Any] = {
            "query": "cobalt",
            "scope": None,
            "memory_type": None,
            "limit": 10,
            "sort_by": None,
            "include_related": False,
        }
        record("recall", tool(server.memory_recall, **recall, detail="full"))
        record("recall_snippet", tool(server.memory_recall, **recall, detail="snippet"))
        record("route_get", route("/internal/memory/get", {"key": "project-fact"}))
        record("route_get_missing", route("/internal/memory/get", {"key": "no-such-note"}))
        record("route_recall", route("/internal/memory/recall", {"query": "cobalt"}))
        record("route_context_v1", route("/internal/memory/context", {}))
        record(
            "route_context_v2",
            route("/internal/memory/context", {"mode": "v2", "task_description": "cobalt pump"}),
        )
    engine.dispose()
    return results
