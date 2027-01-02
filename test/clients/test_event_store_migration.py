"""The event timeline is migrated into both new and existing CAO databases."""

import sqlite3

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


def test_fresh_database_has_ordered_event_table(tmp_path, monkeypatch):
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.clients import database

    path = tmp_path / "fresh.sqlite"
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    database._migrate_event_store()
    with closing_transaction(sqlite3.connect(path)) as conn:
        assert {row[1] for row in conn.execute("PRAGMA table_info(cao_events)")} >= {
            "seq",
            "id",
            "kind",
            "kind_version",
            "subject_id",
            "owner_id",
        }
        assert len(list(conn.execute("PRAGMA index_list(cao_events)"))) >= 4


def test_migration_is_idempotent_for_existing_database(tmp_path, monkeypatch):
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.clients import database

    path = tmp_path / "existing.sqlite"
    with closing_transaction(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE terminals (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO terminals VALUES (42)")
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    database._migrate_event_store()
    database._migrate_event_store()
    with closing_transaction(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT id FROM terminals").fetchone() == (42,)
        assert {row[1] for row in conn.execute("PRAGMA table_info(cao_events)")} >= {
            "seq",
            "ts",
            "kind",
            "payload",
            "tenant_id",
            "actor_id",
        }
