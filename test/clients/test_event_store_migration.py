"""The event timeline is migrated into both new and existing CAO databases."""

import sqlite3


def test_migration_is_idempotent_for_existing_database(tmp_path, monkeypatch):
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.services import event_store

    path = tmp_path / "existing.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE existing_data (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO existing_data VALUES (42)")
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    database._migrate_event_store()
    database._migrate_event_store()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT id FROM existing_data").fetchone() == (42,)
        assert {row[1] for row in conn.execute("PRAGMA table_info(cao_events)")} >= {
            "seq",
            "ts",
            "kind",
            "payload",
            "tenant_id",
            "actor_id",
        }
