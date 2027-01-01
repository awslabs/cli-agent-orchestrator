"""Write through the live stores on both sides of the staged ownership upgrade."""

import json
import re
import sqlite3
from contextlib import closing
from test.clients.store_sql import check_sql_errors
from test.clients.test_journal_task_backlog_ownership import _apply
from test.clients.test_schema_upgrade_from_releases import SCHEMAS, release_db  # noqa: F401
from test.services.test_backlog import enqueue
from test.services.test_memory_dream import _write

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.models.workflow import ScriptSpec
from cli_agent_orchestrator.services import (
    event_store,
    memory_dream,
    memory_usage_receipt,
    needs_you_record,
    plan_requests,
    settings_service,
    task_service,
    workflow_spec_service,
)
from cli_agent_orchestrator.services.backlog import migration as backlog
from cli_agent_orchestrator.services.backlog.refresh import RefreshCoordinator
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


def _owned_defaults(connection):
    tenant, owner = _apply(connection)
    literals = connection.execute("SELECT quote(?), quote(?)", (tenant, owner)).fetchone()
    tables = connection.execute(
        "SELECT name, sql FROM main.sqlite_master WHERE type='table'"
    ).fetchall()
    for table, sql in tables:
        if table in {"cao_events", "tasks", "backlog_items", "installation", "membership"}:
            continue
        definition = sql[sql.index("(") :]
        changed = []
        for column, literal in zip(("tenant_id", "owner_principal_id"), literals, strict=True):
            pattern = rf'("?{column}"?\s+TEXT(?: NOT NULL)?)(?: DEFAULT \'\')?'
            definition, count = re.subn(pattern, rf"\1 DEFAULT {literal}", definition, count=1)
            if count:
                changed.append(column)
        if changed:
            migrations.rebuild_table(connection, table, definition, {}, change_columns=changed)


@pytest.fixture(autouse=True)
def store_sql():
    with check_sql_errors() as errors:
        yield errors


@pytest.fixture(params=(1, 2), ids=("legacy", "owned"))
def shape(request, release_db, monkeypatch):
    monkeypatch.setattr(plan_requests, "DATABASE_FILE", release_db)
    settings_service.SETTINGS_FILE.write_text(
        json.dumps(
            {
                "events": {"enabled": True},
                "memory": {"entities": {"enabled": True}, "learning_enabled": True},
                "ephemeral": {"enabled": True},
            }
        )
    )
    database.init_db()
    backlog.migrate(release_db)
    backlog.migrate_attempts(release_db)
    backlog.migrate_wakes(release_db)
    if request.param == 2:
        with closing(sqlite3.connect(release_db)) as connection:
            assert (
                connection.execute(
                    "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='membership'"
                ).fetchone()
                is None
            ), "Cover membership writes once startup creates the table."
        step = migrations.Migration(2, "test_owned_defaults", _owned_defaults, True, False)
        monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, step))
        monkeypatch.setattr(migrations, "HEAD", 2)
        database.init_db(caller="server")
    return release_db, request.param == 2


def test_task_journal_and_session_writers(shape, tmp_path):
    path, owned = shape
    task = task_service.create("Build", "Done", actor="agent", working_directory=str(tmp_path))
    assert task == task_service.get(task["id"]) == task_service.list_tasks()[0]
    assert task["tenant_id"] is task["owner_id"] is None
    assert "owner_principal_id" not in task
    database.create_terminal(
        "a",
        "first",
        "0",
        "kiro_cli",
        new_session_incarnation=True,
        session_incarnation_id="initial",
    )
    database.create_terminal("b", "second", "0", "kiro_cli")
    assert database.update_terminals_session_incarnation(["b"], "later", session_name="second")
    assert database.get_session_incarnations(["first", "second"]) == {
        "first": "initial",
        "second": "later",
    }
    event_store.count_gap()
    assert event_store.append("store.pruned", payload={"deleted": 1, "first_seq": 1, "last_seq": 1})
    events = event_store.read()["events"]
    assert all(event["tenant_id"] is event["owner_id"] is None for event in events)
    assert all("owner_principal_id" not in event for event in events)
    with closing(sqlite3.connect(path)) as connection:
        if owned:
            pair = migrations.local_owner(connection)
            assert (
                connection.execute("SELECT tenant_id,owner_principal_id FROM tasks").fetchone()
                == pair
            )
            assert (
                connection.execute(
                    "SELECT tenant_id,owner_principal_id FROM cao_events WHERE kind='task.created'"
                ).fetchone()
                == pair
            )
            assert connection.execute(
                "SELECT DISTINCT tenant_id,owner_principal_id FROM cao_events WHERE kind LIKE 'store.%'"
            ).fetchall() == [(None, None)]
            assert connection.execute(
                "SELECT physical_name FROM session_incarnations ORDER BY session_name"
            ).fetchall() == [("first",), ("second",)]


def test_plan_and_workflow_writers(shape, tmp_path, store_sql):
    path, _ = shape
    plan_requests.record_refusal("plan", "first")
    plan_requests.record_refusal("plan", "second")
    with (
        store_sql.expect(
            sqlite3.IntegrityError,
            "NOT NULL constraint failed: workflow_plan_request.workflow_name",
        ),
        pytest.raises(sqlite3.IntegrityError),
    ):
        plan_requests.record_refusal("plan", None)
    with closing_transaction(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT workflow_name FROM workflow_plan_request").fetchall() == [
            ("first",)
        ]
        assert connection.execute("SELECT subject_id FROM needs_you_record").fetchall() == [
            ("plan",)
        ]
        for journal in (False, True):
            connection.execute(
                "INSERT INTO workflow_plan_request (plan_id,workflow_name,first_requested_at,last_requested_at) VALUES (?,'flow','first','last')",
                (str(journal),),
            )
            assert needs_you_record.backfill_plan_records(connection, journal=journal) == 1
            assert needs_you_record.backfill_plan_records(connection, journal=journal) == 0
    spec = ScriptSpec(name="example", path="", source="", content_hash="")
    for filename in ("old.py", "new.py"):
        workflow_spec_service.upsert_index(spec, str(tmp_path / filename))
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT source_path FROM workflow_index").fetchall() == [
            (str(tmp_path / "new.py"),)
        ]


def test_backlog_writers(shape, tmp_path):
    path, owned = shape
    engine = RefreshCoordinator(path)
    workplace, created = engine.register("demo", str(tmp_path))
    assert created and workplace["slug"] == "demo"
    assert {"name", "tenant_id", "owner_principal_id"}.isdisjoint(workplace)
    enqueue(
        engine,
        "add",
        "first",
        key="one",
        title="One",
        group="group",
        check={"kind": "artifact_present@1", "path": "artifact"},
    )
    enqueue(engine, "add", "second", key="two", title="Two")
    enqueue(engine, "depend", key="one", dependency_key="two")
    enqueue(engine, "approve", group="group")
    enqueue(
        engine,
        "observe_source",
        source_key="github:org/repo",
        source_generation=1,
        source_health="healthy",
        facts={"prs": [], "issues": []},
    )
    engine.refresh("demo")
    with closing(sqlite3.connect(path)) as connection:
        for table in ("dependencies", "sources", "github_facts", "group_approvals"):
            assert connection.execute(f"SELECT count(*) FROM backlog_{table}").fetchone() == (
                1,
            ), table
        tenant = migrations.local_owner(connection)[0] if owned else None
        assert connection.execute(
            "SELECT DISTINCT tenant_id,owner_id FROM backlog_items"
        ).fetchall() == [(tenant, None)]
        if owned:
            assert connection.execute("SELECT name FROM backlog_workplaces").fetchone() == ("demo",)


def test_receipt_and_scratch_copy(shape, tmp_path, monkeypatch):
    path, owned = shape
    monkeypatch.setattr(memory_usage_receipt, "_lost", 1)
    memory_usage_receipt.record("opened", terminal_id=None, origin="local", notes=[])
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT kind FROM memory_usage_events ORDER BY id"
        ).fetchall() == [("gap",), ("opened",)]
        if owned:
            assert connection.execute(
                "SELECT tenant_id,owner_principal_id FROM memory_usage_events ORDER BY id"
            ).fetchall() == [(None, None), migrations.local_owner(connection)]
    service = MemoryService(base_dir=tmp_path / "memory", db_engine=database.engine)
    _write(service, "existing-note", "A note for the scratch copy")
    _write(service, "related-note", "A second note")
    with closing_transaction(sqlite3.connect(path)) as connection:
        connection.execute(
            "INSERT INTO memory_relationships (id,scope,scope_id,source_key,target_key,type,origin,status) "
            "VALUES ('edge','global','','existing-note','related-note','relates_to','human','active')"
        )
    snapshot = memory_dream.snapshot_scope(service, "global", None, tmp_path / "scratch", path)
    with closing(sqlite3.connect(snapshot.database)) as connection:
        assert connection.execute("SELECT id FROM memory_relationships").fetchall() == [("edge",)]
        assert connection.execute("SELECT key FROM memory_metadata ORDER BY key").fetchall() == [
            ("existing-note",),
            ("related-note",),
        ]


def test_legacy_upgrade_runs_the_live_backfill_and_journal(release_db):
    settings_service.SETTINGS_FILE.write_text(json.dumps({"events": {"enabled": True}}))
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
        connection.execute(
            "INSERT INTO workflow_plan_request VALUES ('old-plan','flow','first','last')"
        )
    database.init_db()
    with closing(sqlite3.connect(release_db)) as connection:
        assert connection.execute("SELECT version,state FROM cao_schema_migrations").fetchall() == [
            (1, "applied")
        ]
        assert connection.execute("SELECT subject_id FROM needs_you_record").fetchall() == [
            ("old-plan",)
        ]
        assert connection.execute("SELECT kind,tenant_id,owner_id FROM cao_events").fetchall() == [
            ("needs_you.opened", None, None)
        ]
