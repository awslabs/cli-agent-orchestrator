"""The plan-request record that feeds ``GET /needs-you`` (issue #1669, first step).

A refused script start writes no run row, on purpose, and an approval gets a row only once it is
granted. So a plan that is waiting for a person has no durable trace, and the "needs you" list has
nothing to show. ``workflow_plan_request`` is that trace: one row per refused ``plan_id``, with the
workflow name and the first and last time it was refused. It is written by ONE async wrapper around
``approval_gate.ensure_plan_approved``, which the three call sites share.

These tests pin what the table must never become:

* a second approval record (an item is open only while ``workflow_plan_approval`` has no row);
* a side effect on the refusal itself (a failed write must not change what the caller is told);
* a record of anything but a genuine "this plan needs approval" refusal.
"""

import json
import sqlite3
from pathlib import Path
from typing import List

import pytest

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database as database_client
from cli_agent_orchestrator.services import (
    approval_gate,
    approval_store,
    execution_manifest,
    settings_service,
    workflow_journal,
)
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

PLAN_A = "plan-v1:" + "a" * 64
PLAN_B = "plan-v1:" + "b" * 64
T1 = "2026-12-01T10:00:00+00:00"
T2 = "2026-12-01T11:30:00+00:00"
T3 = "2026-12-01T12:00:00+00:00"


class _Store:
    """The temporary database, and the clock the request table reads."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.now = T1


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch) -> "_Store":
    """A throwaway database, and approval enforcement on through the REAL setting."""
    from cli_agent_orchestrator.services import plan_requests

    path = tmp_path / "cao.db"
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(database_client, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(workflow_journal, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(approval_store, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(plan_requests, "DATABASE_FILE", path, raising=False)

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"workflow": {"require_approval": True}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)

    handle = _Store(path)
    monkeypatch.setattr(plan_requests, "_now", lambda: handle.now)
    return handle


def _manifest(plan_id: str = PLAN_A) -> str:
    return execution_manifest.serialise(
        execution_manifest.build(
            plan_id=plan_id, source_hash="sha256:abc", inputs={}, repo_baseline={}
        )
    )


def _rows(path: Path) -> List[tuple]:
    """Raw rows, so a test does not depend on the reader it is checking."""
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        try:
            return conn.execute(
                "SELECT plan_id, workflow_name, first_requested_at, last_requested_at "
                "FROM workflow_plan_request ORDER BY plan_id"
            ).fetchall()
        except sqlite3.OperationalError:
            return []


async def _refuse(plan_id: str = PLAN_A, name: str = "deploy"):
    with pytest.raises(approval_gate.PlanApprovalRequiredError) as excinfo:
        await approval_gate.ensure_plan_approved_recorded(
            tier="script", manifest_json=_manifest(plan_id), workflow_name=name
        )
    return excinfo.value


# ---------------------------------------------------------------------------
# 1 and 2. One row per refused plan; approving closes it; nothing is deleted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refusing_a_plan_twice_gives_one_item_and_moves_only_the_last_time(store):
    from cli_agent_orchestrator.services import plan_requests

    await _refuse()
    store.now = T2
    await _refuse()

    assert _rows(store.path) == [(PLAN_A, "deploy", T1, T2)]
    opened = plan_requests.list_open()
    assert [
        (p.plan_id, p.workflow_name, p.first_requested_at, p.last_requested_at) for p in opened
    ] == [(PLAN_A, "deploy", T1, T2)]


@pytest.mark.asyncio
async def test_a_later_refusal_never_moves_the_last_time_backwards(store):
    await _refuse()
    store.now = T3
    await _refuse()
    store.now = T2  # a slower writer that lands late
    await _refuse()

    assert _rows(store.path) == [(PLAN_A, "deploy", T1, T3)]


@pytest.mark.asyncio
async def test_two_plans_are_two_items(store):
    from cli_agent_orchestrator.services import plan_requests

    await _refuse(PLAN_A, "deploy")
    store.now = T2
    await _refuse(PLAN_B, "backup")

    assert [p.plan_id for p in plan_requests.list_open()] == [PLAN_A, PLAN_B]


@pytest.mark.asyncio
async def test_approving_the_plan_closes_the_item_and_deletes_nothing(store):
    from cli_agent_orchestrator.services import plan_requests

    await _refuse()
    assert [p.plan_id for p in plan_requests.list_open()] == [PLAN_A]

    approval_store.grant(PLAN_A, "someone")

    assert plan_requests.list_open() == []
    assert _rows(store.path) == [(PLAN_A, "deploy", T1, T1)], "the request stays as history"


@pytest.mark.asyncio
async def test_an_edited_plan_has_a_new_id_and_the_old_request_stays_listed(store):
    from cli_agent_orchestrator.services import plan_requests

    await _refuse(PLAN_A, "deploy")
    approval_store.grant(PLAN_B, "someone")  # approval for the edited plan, not for A

    assert [p.plan_id for p in plan_requests.list_open()] == [PLAN_A]


@pytest.mark.asyncio
async def test_an_approved_plan_is_not_recorded_again(store):
    approval_store.grant(PLAN_A, "someone")

    await approval_gate.ensure_plan_approved_recorded(
        tier="script", manifest_json=_manifest(), workflow_name="deploy"
    )

    assert _rows(store.path) == []


# ---------------------------------------------------------------------------
# 3. A failed write still gives the same refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_write_still_raises_the_same_refusal_and_is_logged(
    store, monkeypatch, caplog
):
    from cli_agent_orchestrator.services import plan_requests

    baseline = await _refuse()

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(plan_requests, "record_refusal", broken)
    with caplog.at_level("WARNING"):
        failed = await _refuse()

    assert type(failed) is approval_gate.PlanApprovalRequiredError
    assert str(failed) == str(baseline)
    assert failed.plan_id == baseline.plan_id == PLAN_A
    assert "Could not record the plan request" in caplog.text


@pytest.mark.asyncio
async def test_the_write_runs_off_the_event_loop(store, monkeypatch):
    import threading

    from cli_agent_orchestrator.services import plan_requests

    seen = {}

    def spy(plan_id, workflow_name):
        seen["thread"] = threading.current_thread()

    monkeypatch.setattr(plan_requests, "record_refusal", spy)
    await _refuse()

    assert seen["thread"] is not threading.main_thread()


@pytest.mark.asyncio
async def test_a_refusal_with_no_plan_id_adds_nothing(store, monkeypatch):
    """The table is keyed by plan id, so there is nothing to key a nameless refusal by."""

    def refuse(**_kwargs):
        raise approval_gate.PlanApprovalRequiredError("needs approval")

    monkeypatch.setattr(approval_gate, "ensure_plan_approved", refuse)

    with pytest.raises(approval_gate.PlanApprovalRequiredError, match="needs approval"):
        await approval_gate.ensure_plan_approved_recorded(
            tier="script", manifest_json=_manifest(), workflow_name="deploy"
        )

    assert _rows(store.path) == []


@pytest.mark.asyncio
async def test_a_plan_id_less_identity_refusal_stays_unrecorded_even_if_it_carried_an_id(
    store, monkeypatch
):
    """Defence in depth for the ``except PlanIdentityUnavailableError`` clause.

    The type always carries ``plan_id=None``, so the ``if plan_id`` guard alone stops a write; the
    parametrised identity test below cannot tell whether the clause is there. This one hands the
    type an id it should never have, so only the clause can keep it out.
    """
    refusal = approval_gate.PlanIdentityUnavailableError("no identity")
    refusal.plan_id = PLAN_A

    def refuse(**_kwargs):
        raise refusal

    monkeypatch.setattr(approval_gate, "ensure_plan_approved", refuse)
    with pytest.raises(approval_gate.PlanIdentityUnavailableError):
        await approval_gate.ensure_plan_approved_recorded(
            tier="script", manifest_json=_manifest(), workflow_name="deploy"
        )

    assert _rows(store.path) == []


@pytest.mark.asyncio
async def test_cancellation_during_the_write_replaces_the_refusal_and_the_row_still_lands(
    store, monkeypatch
):
    """``asyncio.to_thread`` cannot be cancelled, so the write finishes on its own thread.

    The caller sees ``CancelledError`` instead of the 403, which is the normal answer to being
    cancelled. Nothing is left half written.
    """
    import asyncio
    import threading

    from cli_agent_orchestrator.services import plan_requests

    started = threading.Event()
    release = threading.Event()
    written = threading.Event()  # set by the writer thread once the row is committed
    real = plan_requests.record_refusal

    def slow(plan_id, workflow_name):
        started.set()
        release.wait(5)
        real(plan_id, workflow_name)
        written.set()

    monkeypatch.setattr(plan_requests, "record_refusal", slow)
    task = asyncio.ensure_future(
        approval_gate.ensure_plan_approved_recorded(
            tier="script", manifest_json=_manifest(), workflow_name="deploy"
        )
    )
    assert await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)

    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The barrier is the write itself: the event is set after the row is committed, so this
    # returns as soon as it has landed, however slow the runner. The argument only keeps a
    # broken writer from hanging the test.
    assert await asyncio.get_running_loop().run_in_executor(None, written.wait, 30)
    assert _rows(store.path) == [(PLAN_A, "deploy", T1, T1)]


# ---------------------------------------------------------------------------
# 5. YAML runs and runs with approval turned off add nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_yaml_run_adds_nothing(store):
    await approval_gate.ensure_plan_approved_recorded(
        tier="yaml", manifest_json=None, workflow_name="deploy"
    )

    assert _rows(store.path) == []


@pytest.mark.asyncio
async def test_a_run_with_approval_turned_off_adds_nothing(store, tmp_path, monkeypatch):
    settings_file = tmp_path / "off.json"
    settings_file.write_text(json.dumps({"workflow": {"require_approval": False}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)

    await approval_gate.ensure_plan_approved_recorded(
        tier="script", manifest_json=_manifest(), workflow_name="deploy"
    )

    assert _rows(store.path) == []


# ---------------------------------------------------------------------------
# 6. An unreadable identity or approval store adds nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("manifest_json", [None, "{not json", json.dumps({"plan_id": ""})])
async def test_an_unreadable_plan_identity_adds_nothing(store, manifest_json):
    # This holds with or without the ``except PlanIdentityUnavailableError`` clause, because that
    # type always carries ``plan_id=None`` and the ``if plan_id`` guard stops the write. The clause
    # itself is exercised by test_a_plan_id_less_identity_refusal_stays_unrecorded_even_if_it_...
    with pytest.raises(approval_gate.PlanIdentityUnavailableError):
        await approval_gate.ensure_plan_approved_recorded(
            tier="script",
            manifest_json=manifest_json,
            unavailable_reason="internal",
            workflow_name="deploy",
        )

    assert _rows(store.path) == []


@pytest.mark.asyncio
async def test_an_unreadable_approval_store_adds_nothing(store, monkeypatch):
    def unreadable():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(approval_store, "_connect", unreadable)

    with pytest.raises(approval_gate.PlanApprovalUnavailableError):
        await approval_gate.ensure_plan_approved_recorded(
            tier="script", manifest_json=_manifest(), workflow_name="deploy"
        )

    assert _rows(store.path) == []


# ---------------------------------------------------------------------------
# 4. A refused resume leaves the run row and generation unchanged
# ---------------------------------------------------------------------------


def _insert_failed_script_run(run_id: str) -> None:
    workflow_journal.insert_run(
        run_id,
        "resumable",
        json.dumps({"source": "print(1)", "path": None, "content_hash": "sha256:abc"}),
        "{}",
        "failed",
        "2026-08-19T00:00:00+00:00",
        "script",
        "1",
        _manifest(),
    )


@pytest.mark.asyncio
async def test_a_refused_resume_records_the_request_but_leaves_the_run_untouched(store):
    from cli_agent_orchestrator.services import plan_requests, script_runner

    _insert_failed_script_run("run-1")
    before = workflow_journal.get_run("run-1")

    with pytest.raises(approval_gate.PlanApprovalRequiredError) as excinfo:
        await script_runner.resume_script_run("run-1")

    after = workflow_journal.get_run("run-1")
    assert excinfo.value.plan_id == PLAN_A
    assert after == before, "the run row, including its generation, must not change"
    assert after.generation == "1"
    assert _rows(store.path) == [(PLAN_A, "resumable", T1, T1)]
    assert [p.plan_id for p in plan_requests.list_open()] == [PLAN_A]


@pytest.mark.asyncio
async def test_a_refused_resume_with_a_failing_write_still_refuses_and_leaves_the_run(
    store, monkeypatch
):
    from cli_agent_orchestrator.services import plan_requests, script_runner

    _insert_failed_script_run("run-2")
    before = workflow_journal.get_run("run-2")

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(plan_requests, "record_refusal", broken)
    with pytest.raises(approval_gate.PlanApprovalRequiredError):
        await script_runner.resume_script_run("run-2")

    assert workflow_journal.get_run("run-2") == before


# ---------------------------------------------------------------------------
# 10. The migration works on an existing database and runs twice safely
# ---------------------------------------------------------------------------


def test_the_table_is_keyed_like_the_approval_table(store):
    """Issue 778 will re-key both, so they must be keyed the same way until then."""
    database_client._migrate_workflow_plan_approval()
    database_client._migrate_workflow_plan_request()

    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        request = conn.execute("PRAGMA table_info(workflow_plan_request)").fetchall()
        approval = conn.execute("PRAGMA table_info(workflow_plan_approval)").fetchall()

    assert [(c[1], c[2], c[3], c[5]) for c in request] == [
        ("plan_id", "TEXT", 0, 1),
        ("workflow_name", "TEXT", 1, 0),
        ("first_requested_at", "TEXT", 1, 0),
        ("last_requested_at", "TEXT", 1, 0),
    ]
    assert [c[1] for c in approval if c[5]] == ["plan_id"]
    assert [c[1] for c in request if c[5]] == ["plan_id"]


def test_the_migration_runs_twice_and_keeps_rows(store):
    database_client._migrate_workflow_plan_request()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T2)
        )

    database_client._migrate_workflow_plan_request()

    assert _rows(store.path) == [(PLAN_A, "deploy", T1, T2)]


def test_a_failed_migration_is_logged_and_never_raised(tmp_path, monkeypatch, caplog):
    """Like every migrator: a broken database must not stop the server from starting."""
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path)  # a directory cannot be opened

    with caplog.at_level("DEBUG", logger=database_client.logger.name):
        database_client._migrate_workflow_plan_request()

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, "a failed migration is a warning, not a debug line"
    message = warnings[0].getMessage()
    assert "workflow_plan_request migration failed" in message
    assert "OperationalError" in message, "the exception type is named"
    assert str(tmp_path) not in message, "and nothing else from the exception"


def test_init_db_adds_the_table_to_an_existing_database(tmp_path, monkeypatch, request):
    """A database from the previous release has the approval table and no request table."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    db_file = tmp_path / "existing.db"
    with closing_transaction(sqlite3.connect(str(db_file))) as conn:
        # A released layout (v2.5.5 has the approval table and no request table): the
        # schema runner refuses a file that is not a CAO database.
        conn.executescript(
            (Path(__file__).resolve().parents[1] / "fixtures/db_schemas/v2.5.5.sql").read_text()
        )
        conn.execute("INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_B, T1, "me"))

    new_engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    request.addfinalizer(new_engine.dispose)
    monkeypatch.setattr(database_client, "engine", new_engine)
    monkeypatch.setattr(database_client, "SessionLocal", sessionmaker(bind=new_engine))
    monkeypatch.setattr(constants, "DATABASE_FILE", db_file)

    database_client.init_db()
    database_client.init_db()

    with closing_transaction(sqlite3.connect(str(db_file))) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        approvals = conn.execute(
            "SELECT plan_id, approved_by FROM workflow_plan_approval"
        ).fetchall()
    assert "workflow_plan_request" in tables
    assert approvals == [(PLAN_B, "me")]
