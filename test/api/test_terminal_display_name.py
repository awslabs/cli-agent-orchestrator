"""display_name persistence and HTTP contracts using an isolated SQLite database."""

import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.terminal import Terminal, TerminalStatus
from cli_agent_orchestrator.services import session_service, terminal_service
from cli_agent_orchestrator.utils.display_name import normalize_display_name
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def display_name_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'display-name.db'}")
    db.Base.metadata.create_all(engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine))
    created = db.create_terminal(
        "abcd1234", "cao-demo", "w", "kiro_cli", "developer", display_name="Toast"
    )
    assert created["display_name"] == "Toast"
    yield
    engine.dispose()


def test_migration_adds_display_name_idempotently(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with closing_transaction(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE terminals (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO terminals VALUES ('old')")
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path)
    db._migrate_terminals_schema()
    db._migrate_terminals_schema()
    with closing_transaction(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT display_name FROM terminals").fetchall() == [(None,)]
        assert [row[1] for row in conn.execute("PRAGMA table_info(terminals)")].count(
            "display_name"
        ) == 1


@pytest.mark.parametrize("value", [None, "", "  ", "  Toast\nworker  ", "😀" * 64])
def test_patch_persists_and_reads_every_projection(client, display_name_db, value):
    with patch.object(
        terminal_service.status_monitor, "get_status", return_value=TerminalStatus.COMPLETED
    ):
        response = client.patch("/terminals/abcd1234/display-name", json={"display_name": value})
    assert response.status_code == 200
    expected = normalize_display_name(value)
    assert response.json()["display_name"] == expected
    assert response.json()["id"] == "abcd1234"
    assert response.json()["status"] == "completed"
    assert db.get_terminal_metadata("abcd1234")["display_name"] == expected
    assert db.list_terminals_by_session("cao-demo")[0]["display_name"] == expected
    assert db.list_terminals_in_sessions(["cao-demo"])[0]["display_name"] == expected
    assert db.list_all_terminals()[0]["display_name"] == expected
    assert db.get_terminal_metadata("abcd1234")["metadata"] is None


@pytest.mark.parametrize("body", [{}, {"display_name": "x" * 65}, {"display_name": "😀" * 65}])
def test_patch_rejects_invalid_and_preserves_value(client, display_name_db, body):
    db.update_terminal_display_name("abcd1234", "Previous")
    response = client.patch("/terminals/abcd1234/display-name", json=body)
    assert response.status_code == 422
    assert db.get_terminal_metadata("abcd1234")["display_name"] == "Previous"


def test_missing_terminal_is_404(client, display_name_db):
    assert (
        client.patch("/terminals/ffffffff/display-name", json={"display_name": None}).status_code
        == 404
    )


def test_clear_and_delete(display_name_db):
    assert terminal_service.update_display_name("abcd1234", "Mapple")
    assert terminal_service.update_display_name("abcd1234", "   ")
    assert db.get_terminal_metadata("abcd1234")["display_name"] is None
    assert db.delete_terminal("abcd1234", end_reason="deleted")
    assert not terminal_service.update_display_name("abcd1234", "Again")
    assert db.get_terminal_metadata("abcd1234") is None


@pytest.mark.asyncio
async def test_session_service_passes_display_name():
    with (
        patch.object(
            session_service, "create_terminal", new=AsyncMock(return_value=MagicMock())
        ) as create,
        patch.object(session_service, "dispatch_plugin_event"),
    ):
        await session_service.create_session(
            "kiro_cli", "developer", session_name="demo", display_name="Toast"
        )
    assert create.call_args.kwargs["display_name"] == "Toast"


@pytest.mark.parametrize("query", ["", "&display_name=Toast"])
def test_post_sessions_forwards_display_name_query(client, query):
    terminal = Terminal(id="abcd1234", name="w", provider="kiro_cli", session_name="cao-demo")
    with patch.object(
        session_service, "create_session", new=AsyncMock(return_value=terminal)
    ) as create:
        response = client.post(
            f"/sessions?provider=kiro_cli&agent_profile=developer&session_name=demo{query}",
            json={},
        )
    assert response.status_code == 201
    assert create.call_args.kwargs["display_name"] == ("Toast" if query else None)


@pytest.mark.parametrize(
    "route",
    ["/sessions/cao-demo/terminals", "/sessions/cao-demo/terminals:operator"],
)
def test_terminal_creation_routes_forward_display_name_query(client, route):
    terminal = Terminal(id="abcd1234", name="w", provider="kiro_cli", session_name="cao-demo")
    params = {"provider": "kiro_cli", "agent_profile": "developer", "display_name": "Toast"}
    if route.endswith("/terminals"):
        params["caller_id"] = "dcba8765"
    with patch(
        "cli_agent_orchestrator.api.main.terminal_service.create_terminal",
        new=AsyncMock(return_value=terminal),
    ) as create:
        response = client.post(route, params=params, json={})
    assert response.status_code == 201
    assert create.call_args.kwargs["display_name"] == "Toast"


@pytest.mark.asyncio
async def test_idempotent_retry_keeps_operator_edit(display_name_db):
    initial = normalize_display_name("  Toast\nworker ", truncate=True)
    args = (
        "kiro_cli",
        "developer",
        "cao-demo",
        None,
        None,
        None,
        False,
        None,
        None,
        None,
        None,
        None,
        None,
    )
    fingerprint = terminal_service._request_fingerprint(*args, display_name=initial)
    db.create_terminal(
        "feed1234",
        "cao-demo",
        "w2",
        "kiro_cli",
        "developer",
        display_name=initial,
        idempotency_key=terminal_service._scoped_idempotency_key("retry", fingerprint),
        request_fingerprint=fingerprint,
    )
    terminal_service.update_display_name("feed1234", "Operator edit")
    with patch.object(
        terminal_service,
        "get_terminal",
        return_value={
            "id": "feed1234",
            "name": "w2",
            "provider": "kiro_cli",
            "session_name": "cao-demo",
            "display_name": db.get_terminal_metadata("feed1234")["display_name"],
        },
    ):
        retry = await terminal_service.create_terminal(
            "kiro_cli",
            "developer",
            session_name="cao-demo",
            idempotency_key="retry",
            display_name="  Toast\nworker ",
        )
        assert retry.display_name == "Operator edit"
        with pytest.raises(terminal_service.IdempotencyKeyNotFound):
            await terminal_service.create_terminal(
                "kiro_cli",
                "developer",
                session_name="cao-demo",
                idempotency_key="retry",
                display_name="Mapple",
                lookup_only=True,
            )
