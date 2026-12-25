import sqlite3
from test.api.test_schema_refusal_poll_routes import _wrap_db_read
from test.api.test_schema_refusal_poll_routes import versioned_db as versioned_db

from fastapi.testclient import TestClient

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


def test_schema_handler_logs_refusal(versioned_db, monkeypatch, caplog):
    monkeypatch.setattr(main.session_service, "list_sessions", _wrap_db_read([]))
    with closing_transaction(sqlite3.connect(versioned_db)) as connection:
        connection.execute(
            "INSERT INTO cao_schema_migrations VALUES "
            "(2, 'future', 'applied', 'future-writer', 'now', 'now', NULL)"
        )
    with caplog.at_level("ERROR", logger=main.__name__):
        response = TestClient(main.app, base_url="http://localhost").get("/sessions")
    assert response.status_code == 503
    assert "restart this process" in response.json()["detail"]
    assert str(versioned_db) not in response.json()["detail"]
    assert any(
        record.message.startswith("schema refused GET /sessions:")
        and str(versioned_db) in record.message
        and "future-writer" in record.message
        for record in caplog.records
    )
