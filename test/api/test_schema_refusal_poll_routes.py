"""An older server reports a newer database consistently on polled reads."""

import sqlite3

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.clients import database, schema_migrations
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def versioned_db(tmp_path, monkeypatch):
    path = tmp_path / "versioned.db"
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute(schema_migrations.CREATE_RECORD)
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(1, 'baseline_2_5', 'applied', '3.0', 'now', 'now', NULL)"
        )
    engine = create_engine(f"sqlite:///{path}")
    database.guard_engine(engine)
    monkeypatch.setattr(database, "engine", engine)
    yield path
    engine.dispose()


def _read_database():
    with database.engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")


def _wrap_db_read(result, *, wrapped=False):
    def read(*_args, **_kwargs):
        if wrapped:
            try:
                _read_database()
            except schema_migrations.SchemaError as error:
                raise RuntimeError("poll failed") from error
        else:
            _read_database()
        return result

    return read


@pytest.mark.parametrize(
    "path,service,attribute,result,wrapped",
    [
        ("/sessions", main.session_service, "list_sessions", [], False),
        ("/sessions/cao-test", main.session_service, "get_session", {}, True),
        (
            "/sessions/cao-test/terminals",
            main.session_service,
            "list_current_session_terminals",
            [],
            True,
        ),
        (
            "/terminals/abcd1234",
            main.terminal_service,
            "get_terminal",
            {
                "id": "abcd1234",
                "name": "test",
                "provider": "claude_code",
                "session_name": "cao-test",
            },
            True,
        ),
        ("/terminals/abcd1234/output", main.terminal_service, "get_output", "", True),
        (
            "/terminals/abcd1234/output/range?offset=0&length=1",
            main.terminal_service,
            "read_output_range",
            "",
            True,
        ),
    ],
)
def test_poll_route_refuses_future_database(
    versioned_db, monkeypatch, path, service, attribute, result, wrapped
):
    monkeypatch.setattr(service, attribute, _wrap_db_read(result, wrapped=wrapped))
    client = TestClient(main.app, base_url="http://localhost")
    assert client.get(path).status_code == 200
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'future', 'applied', 'future-writer', 'now', 'now', NULL)"
        )
    response = client.get(path)
    assert response.status_code == 503
    assert "restart this process" in response.json()["detail"]
