"""Prove each owned table accepts a write through its store after the upgrade."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from datetime import datetime, timezone
from test.clients.store_sql import SQL_MONITORING_AVAILABLE, check_sql_errors
from test.clients.test_schema_upgrade_from_releases import release_db  # noqa: F401
from test.clients.test_writers_both_shapes import shape  # noqa: F401
from test.services.test_backlog import enqueue
from test.test_data_store_list import _read_list
from threading import Event
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import OperationalError

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.decisions.store import DecisionStore
from cli_agent_orchestrator.models.delegation import EdgeSource
from cli_agent_orchestrator.models.workflow import ScriptSpec
from cli_agent_orchestrator.services import (
    approval_store,
    ephemeral_service,
    event_store,
    memory_briefing,
    memory_usage_receipt,
    memory_write_receipt,
    plan_requests,
    task_service,
    workflow_journal,
    workflow_spec_service,
)
from cli_agent_orchestrator.services.backlog.models import (
    LOCAL_OPERATOR,
    Accept,
    ConductorBody,
    ObserveAttempt,
)
from cli_agent_orchestrator.services.backlog.refresh import AttemptSettings, RefreshCoordinator
from cli_agent_orchestrator.services.backlog.wakes import WakeSettings
from cli_agent_orchestrator.services.memory_relationship_service import MemoryRelationshipService
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.outcome_service import OutcomeService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

TERMINAL = "abcdef01"
WORKER = "abcdef02"
CHECK = {"kind": "artifact_present@1", "path": "result.txt"}
PERSON = {"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"}


def _write_terminals(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    database.create_terminal(
        TERMINAL,
        "session",
        "0",
        "claude_code",
        "reviewer",
        allowed_tools=["fs_read", "@cao-mcp-server"],
        new_session_incarnation=True,
        session_incarnation_id="initial",
        idempotency_key="first",
        request_fingerprint="request",
    )
    database.create_terminal(WORKER, "session", "1", "claude_code")
    database.mark_terminal_kept(WORKER, "session", kept_until=now, reason="handoff")
    database.create_inbox_message(TERMINAL, WORKER, "A test message")
    database.create_delegation_edge(TERMINAL, WORKER, EdgeSource.ASSIGN)
    database.upsert_handoff_result("job", "completed", terminal_id=WORKER)
    database.record_project_alias("project", "alias", "cwd")
    database.create_flow("flow", "flow.yaml", "0 * * * *", "reviewer", "claude_code", "", now)
    edge = database.SpawnEdgeInput(
        "operator_launch",
        "root",
        None,
        None,
        "operator_launch",
        None,
        "a" * 32,
        "b" * 16,
        None,
    )
    database.create_launch_record(
        TERMINAL, "session", "claude_code", "reviewer", "installed", None, None, spawn_edge=edge
    )
    database.record_launch_status_event(TERMINAL, "PROCESSING", now)
    DecisionStore(emit=lambda _: None).insert(
        {
            "point": "model.route",
            "state": "off",
            "kind": "model",
            "provider": "claude_code",
            "fallback_source": "default",
            "outcome": "fallback",
        }
    )
    monkeypatch.setattr(ephemeral_service, "EPHEMERAL_DIR", tmp_path / "ephemeral")
    ephemeral_service.create_ephemeral_agent(
        {"spec_version": 1, "purpose": "test_store", "brief": "Read files.", "tools": ["fs_read"]},
        TERMINAL,
    )


def _write_workflow():
    now = datetime.now(timezone.utc).isoformat()
    workflow_journal.insert_run_with_steps(
        "run", "example", "{}", "{}", "running", now, [("first", "pending")], now
    )
    workflow_journal.append_event("run", 1, "run.started", event_schema_version=1, ts=now)
    workflow_journal.persist_high_water("run", 1)
    spec = ScriptSpec(name="example", path="workflow.py", source="", content_hash="")
    workflow_spec_service.upsert_index(spec, "workflow.py")
    plan_requests.record_refusal("plan", "example")
    approval_store.grant("plan", "operator")
    OutcomeService().record_outcome(session_name="session", task_label="test", success=True)


def _write_task(tmp_path):
    task_id = task_service.create("Build", "Done", actor="owner", working_directory=str(tmp_path))[
        "id"
    ]
    task_service.approve(task_id, actor="owner", check={"all": [PERSON, CHECK]})
    task_service.assign(task_id, actor="owner", assignee=WORKER)
    task_service.report_status(task_id, actor=WORKER, worker_status="reported_done")
    task_service.accept(task_id, actor="owner", channel="cli")


def _write_memory(tmp_path):
    service = MemoryService(base_dir=tmp_path / "memory", db_engine=database.engine)
    for key in ("first", "second"):
        asyncio.run(
            service.store(
                "Synthetic note",
                scope="global",
                key=key,
                memory_type="project",
                tags="host:test-machine",
            )
        )
    MemoryRelationshipService(database.SessionLocal).create(
        "global", None, "first", "second", "relates_to", "human"
    )
    memory_briefing._store_briefing_metadata(TERMINAL, {"notes": []})
    memory_briefing.persist_briefing_record(TERMINAL)
    memory_write_receipt.record_after_store(TERMINAL, "first", "global", "created", None)
    memory_usage_receipt.record(
        "opened", terminal_id=TERMINAL, origin="local", notes=[("first", "global", None, "native")]
    )


def _write_backlog(path, tmp_path):
    engine = RefreshCoordinator(
        path,
        attempts=AttemptSettings("effective", external_ttl_ms=120_000),
        wake=WakeSettings("dry_run"),
    )
    engine.register("demo", str(tmp_path))
    assert engine.bind("demo", "bind", ConductorBody(terminal_id=TERMINAL))[0] == 200
    for key, check in (
        ("wake", CHECK),
        ("held", CHECK),
        ("attempt", CHECK),
        ("accept", {**PERSON, "who": LOCAL_OPERATOR.identity}),
    ):
        enqueue(engine, "add", key, key=key, title=key, group="all", check=check)
    enqueue(engine, "approve", group="all")
    enqueue(engine, "depend", key="held", dependency_key="wake")
    enqueue(engine, "hold", key="held", who="user", on="none", ask="Hold", return_days=1)
    enqueue(
        engine,
        "observe_source",
        source_key="github:org/repo",
        source_generation=1,
        source_health="healthy",
        facts={"prs": [], "issues": []},
    )
    engine.refresh("demo")
    (item,) = engine.list_items("demo", key="accept")["items"]
    item = engine.show("demo", item["item_id"])
    engine.enqueue(
        "demo",
        "accept-item",
        Accept(item_id=item["item_id"], check_hash=item["check_hash"]),
        LOCAL_OPERATOR,
    )
    engine.enqueue(
        "demo",
        "observe_attempt",
        ObserveAttempt(
            kind="observe_attempt",
            key="attempt",
            source_key="github:org/repo",
            source_generation=1,
            external_ref="external",
            observation="open",
        ),
        LOCAL_OPERATOR,
    )
    engine.refresh("demo")


@pytest.mark.parametrize("shape", [2], indirect=True)
def test_product_writers_cover_all_owned_tables(shape, tmp_path, monkeypatch):
    path, _ = shape
    monkeypatch.setattr(approval_store, "DATABASE_FILE", path)
    # The upgrade seeds membership. It governs access and has no resource owner.
    expected = {row.store for row in _read_list("Tables") if row.organisation == "yes"} - {
        "membership"
    }
    assert len(expected) == 53
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT m.role,m.status FROM membership AS m JOIN installation AS i "
            "ON m.tenant_id=i.local_tenant_id AND m.principal_id=i.local_principal_id"
        ).fetchall() == [("admin", "active")]
        assert not {
            table
            for table in expected
            if connection.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
        }
    with check_sql_errors():
        _write_terminals(tmp_path, monkeypatch)
        _write_workflow()
        _write_task(tmp_path)
        _write_memory(tmp_path)
        _write_backlog(path, tmp_path)
    with closing(sqlite3.connect(path)) as connection:
        written = {
            table
            for table in expected
            if connection.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
        }
        assert written == expected
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("shape", [2], indirect=True)
@pytest.mark.parametrize("table", ["cao_events", "launch_status_events", "project_aliases"])
@pytest.mark.skipif(not SQL_MONITORING_AVAILABLE, reason="SQL monitoring requires Python 3.12")
def test_hidden_sql_fails_the_check_and_warnings_are_bounded(shape, table, caplog, monkeypatch):
    path, _ = shape
    monkeypatch.setattr(database, "_write_warning_kinds", {})
    monkeypatch.setattr(event_store, "_gaps", {})
    if table == "project_aliases":
        database.record_project_alias("known", "known-alias", "cwd")
    event = {"deleted": 1, "first_seq": 1, "last_seq": 1}
    writers = {
        "cao_events": lambda: event_store.append("store.pruned", payload=event),
        "launch_status_events": lambda: database.record_launch_status_event(TERMINAL, "PROCESSING"),
        "project_aliases": lambda: database.record_project_alias("project", "alias", "cwd"),
    }
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute(f"""CREATE TRIGGER planted BEFORE INSERT ON {table}
                BEGIN SELECT RAISE(ABORT, 'planted private value'); END""")
    write = writers[table]
    with pytest.raises(AssertionError, match="Hidden SQL error"), check_sql_errors():
        write()
    if table != "cao_events":
        if table == "project_aliases":
            database.record_project_alias("known", "known-alias", "cwd")
        with check_sql_errors() as errors:
            with errors.expect(sqlite3.IntegrityError, "planted private value"):
                write()
        assert len(caplog.messages) == 1
        assert caplog.records[0].levelname == "WARNING"
        assert "SQLITE_CONSTRAINT_TRIGGER" in caplog.messages[0]
        assert "planted private value" not in caplog.messages[0]
        with closing_transaction(sqlite3.connect(path)) as connection:
            connection.execute("DROP TRIGGER planted")
        write()
        with closing_transaction(sqlite3.connect(path)) as connection:
            connection.execute(
                f"CREATE TRIGGER planted BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'again'); END"
            )
        with check_sql_errors() as errors, errors.expect(sqlite3.IntegrityError, "again"):
            if table == "project_aliases":
                database.record_project_alias("other", "new-alias", "cwd")
            else:
                write()
        assert len(caplog.messages) == 2


@pytest.mark.skipif(not SQL_MONITORING_AVAILABLE, reason="SQL monitoring requires Python 3.12")
def test_sql_check_ignores_a_worker_left_by_an_earlier_scope():
    release = Event()

    def fail_late():
        assert release.wait(timeout=5)
        with suppress(sqlite3.OperationalError), closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("INSERT INTO absent VALUES (1)")

    with ThreadPoolExecutor(max_workers=1) as executor:
        with check_sql_errors():
            late = executor.submit(fail_late)
        with check_sql_errors():
            release.set()
            late.result(timeout=5)


@pytest.mark.parametrize("wrapped", [False, True], ids=["sqlite", "sqlalchemy"])
def test_warning_distinguishes_sqlite_error_names_and_keeps_debug_details(
    caplog, monkeypatch, wrapped
):
    failures = []
    for name in ("SQLITE_BUSY", "SQLITE_FULL"):
        original = sqlite3.OperationalError("private reason")
        original.sqlite_errorname = name
        failure = OperationalError("private statement", (), original) if wrapped else original
        failures.extend([failure, failure])

    monkeypatch.setattr(database, "_write_warning_kinds", {})
    monkeypatch.setattr(database, "SessionLocal", Mock(side_effect=failures))
    with caplog.at_level("DEBUG", logger=database.__name__):
        for _ in failures:
            database.record_launch_status_event(TERMINAL, "PROCESSING")

    assert [record.message for record in caplog.records if record.levelname == "WARNING"] == [
        "Launch status event write failed (OperationalError SQLITE_BUSY)",
        "Launch status event write failed (OperationalError SQLITE_FULL)",
    ]
    debug = [record.message for record in caplog.records if record.levelname == "DEBUG"]
    assert len(debug) == 4
    assert all(TERMINAL in message and "private reason" in message for message in debug)
