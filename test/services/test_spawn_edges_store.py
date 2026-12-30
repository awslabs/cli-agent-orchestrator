"""Data Foundation P0: ``spawn_edges`` settings, retention and migration.

Lifecycle events are #1658's ``cao_events`` journal (``test_event_store.py``);
this file covers only the lineage table.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import SpawnEdgeInput
from cli_agent_orchestrator.services import data_foundation
from cli_agent_orchestrator.services.config_service import ConfigService


def _launch(terminal_id: str) -> None:
    database.create_launch_record(
        terminal_id=terminal_id,
        session_name="s",
        provider="kiro_cli",
        target_name="dev",
        target_kind="installed",
        launched_model=None,
        model_honored=None,
        spawn_edge=SpawnEdgeInput(
            "operator_launch", "root", None, None, "operator", None, "a" * 32, "b" * 16, None
        ),
    )


def _child(terminal_id: str, parent: str) -> None:
    """A launch whose edge names ``parent``'s open launch, as a handoff records it."""
    database.create_launch_record(
        terminal_id=terminal_id,
        session_name="s",
        provider="kiro_cli",
        target_name="dev",
        target_kind="installed",
        launched_model=None,
        model_honored=None,
        spawn_edge=SpawnEdgeInput(
            "handoff",
            "caller",
            parent,
            database.get_spawn_parent_info(parent).launch_id,
            None,
            None,
            "a" * 32,
            "c" * 16,
            "b" * 16,
        ),
    )


def _age_edges(days: int) -> None:
    old = datetime.now(timezone.utc) - timedelta(days=days)
    with database.SessionLocal() as db:
        db.query(database.SpawnEdgeModel).update({"created_at": old})
        db.commit()


class TestSetting:
    def test_retention_defaults_and_validates(self, monkeypatch):
        monkeypatch.delenv("CAO_SPAWN_EDGES_RETENTION_DAYS", raising=False)
        assert data_foundation.spawn_edges_retention_days() == 90
        ConfigService.set("data_foundation.spawn_edges.retention_days", 0)
        assert data_foundation.spawn_edges_retention_days() == 0
        assert ConfigService.get_config().data_foundation.spawn_edges.retention_days == 0
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.spawn_edges.retention_days", -1)
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.spawn_edges.retention_days", True)
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.nope", 1)

    def test_the_removed_event_store_setting_is_refused(self):
        """The durable store moved to #1658 (``events.enabled``); its old key is gone."""
        with pytest.raises(ValueError):
            ConfigService.set("data_foundation.events.enabled", True)

    def test_invalid_retention_reads_as_default(self, monkeypatch):
        monkeypatch.setenv("CAO_SPAWN_EDGES_RETENTION_DAYS", "-5")
        assert data_foundation.spawn_edges_retention_days() == 90


class TestRetention:
    def test_ended_edges_are_pruned_but_a_live_launch_keeps_its_edge(self, isolated_memory_db):
        _launch("live0001")
        _launch("done0001")
        database.finalize_launch_records(["done0001"], "deleted")
        _age_edges(120)
        assert data_foundation.prune_expired_spawn_edges() == 1
        assert [e["terminal_id"] for e in database.list_spawn_edges()] == ["live0001"]
        # The launch record itself is never deleted.
        assert database.get_launch_record("done0001") is not None

    def test_an_ended_parent_keeps_its_edge_while_a_kept_child_names_it(self, isolated_memory_db):
        """#1667: pruning the parent would hide its live child from a walk down."""
        _launch("top00001")
        _child("mid00001", "top00001")
        _child("low00001", "mid00001")
        database.finalize_launch_records(["top00001", "mid00001"], "deleted")
        _age_edges(120)
        assert data_foundation.prune_expired_spawn_edges() == 0
        assert [e["terminal_id"] for e in database.list_spawn_edges()] == [
            "top00001",
            "mid00001",
            "low00001",
        ]

    def test_an_ended_chain_with_nothing_kept_below_goes_in_one_sweep(self, isolated_memory_db):
        _launch("top00002")
        _child("mid00002", "top00002")
        _child("low00002", "mid00002")
        _launch("live0002")
        database.finalize_launch_records(["top00002", "mid00002", "low00002"], "deleted")
        _age_edges(120)
        assert data_foundation.prune_expired_spawn_edges() == 3
        assert [e["terminal_id"] for e in database.list_spawn_edges()] == ["live0002"]

    def test_zero_keeps_all(self, isolated_memory_db, monkeypatch):
        _launch("done0002")
        database.finalize_launch_records(["done0002"], "deleted")
        _age_edges(120)
        monkeypatch.setenv("CAO_SPAWN_EDGES_RETENTION_DAYS", "0")
        assert data_foundation.prune_expired_spawn_edges() == 0
        assert len(database.list_spawn_edges()) == 1

    def test_startup_cleanup_runs_the_sweep(self, isolated_memory_db):
        from cli_agent_orchestrator.services import cleanup_service

        with patch.object(data_foundation, "prune_expired_spawn_edges", return_value=0) as edges:
            cleanup_service.cleanup_old_data()
        edges.assert_called_once()

    def test_startup_cleanup_prunes_even_when_an_earlier_sweep_fails(self, isolated_memory_db):
        """spawn_edges has no other pruner: a failed terminal/inbox sweep must not skip it."""
        from cli_agent_orchestrator.services import cleanup_service

        with (
            patch.object(cleanup_service, "SessionLocal", side_effect=RuntimeError("db locked")),
            patch.object(data_foundation, "prune_expired_spawn_edges", return_value=0) as edges,
        ):
            cleanup_service.cleanup_old_data()
        edges.assert_called_once()

    def test_a_huge_retention_saturates_instead_of_raising(self, isolated_memory_db, monkeypatch):
        _launch("done0003")
        database.finalize_launch_records(["done0003"], "deleted")
        _age_edges(30)
        monkeypatch.setenv("CAO_SPAWN_EDGES_RETENTION_DAYS", "10000000")
        assert data_foundation._cutoff(10_000_000) == datetime.min.replace(tzinfo=timezone.utc)
        assert data_foundation.prune_expired_spawn_edges() == 0
        assert len(database.list_spawn_edges()) == 1

    def test_startup_cleanup_survives_a_huge_retention(self, isolated_memory_db, monkeypatch):
        from cli_agent_orchestrator.services import cleanup_service

        monkeypatch.setenv("CAO_SPAWN_EDGES_RETENTION_DAYS", "10000000")
        cleanup_service.cleanup_old_data()  # raised OverflowError before


class TestMigrations:
    def test_an_existing_database_gains_spawn_edges_idempotently(self, tmp_path, monkeypatch):
        from cli_agent_orchestrator import constants

        db_file = tmp_path / "old.db"
        # A database from before this PR: it already has launch_records and a row.
        conn = sqlite3.connect(db_file)
        conn.execute("CREATE TABLE launch_records (id INTEGER PRIMARY KEY, terminal_id TEXT)")
        conn.execute("INSERT INTO launch_records (terminal_id) VALUES ('abcd1234')")
        conn.commit()
        conn.close()
        monkeypatch.setattr(constants, "DATABASE_FILE", db_file)
        for _ in range(2):
            database._migrate_add_spawn_edges()
        conn = sqlite3.connect(db_file)
        try:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            indexes = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
            kept = conn.execute("SELECT terminal_id FROM launch_records").fetchall()
            unique = {
                r[1]: r[2] for r in conn.execute("PRAGMA index_list('spawn_edges')").fetchall()
            }
            row = ("t", "unknown", "root", "s", "a", "b", "2026-01-01 00:00:00")
            insert = (
                "INSERT INTO spawn_edges (launch_id, terminal_id, primitive, parent_source,"
                " session_name, trace_id, span_id, created_at) VALUES (7, ?, ?, ?, ?, ?, ?, ?)"
            )
            conn.execute(insert, row)
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(insert, row)
        finally:
            conn.close()
        assert "spawn_edges" in tables
        assert "events" not in tables
        assert kept == [("abcd1234",)]
        assert unique["ux_spawn_edges_launch_id"] == 1
        assert {
            "ux_spawn_edges_launch_id",
            "ix_spawn_edges_terminal_id",
            "ix_spawn_edges_parent_terminal_id",
            "ix_spawn_edges_run_id",
            "ix_spawn_edges_created_at",
        } <= indexes

    def test_one_launch_one_edge_is_a_database_fact(self, isolated_memory_db):
        from sqlalchemy.exc import IntegrityError

        with database.SessionLocal() as db:
            for _ in range(2):
                db.add(
                    database.SpawnEdgeModel(
                        launch_id=1,
                        terminal_id="t",
                        primitive="unknown",
                        parent_source="root",
                        session_name="s",
                        trace_id="a",
                        span_id="b",
                    )
                )
            with pytest.raises(IntegrityError):
                db.commit()
