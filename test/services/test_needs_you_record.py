"""Tests for the ``needs_you_record`` table, migration, and plan-approval lifecycle (issue #1768, S1).

Every test in this file fails on ``main`` (``66de3171``), where ``needs_you_record`` and
``services/needs_you_record.py`` do not exist.

Note on upgrade fixtures: the two older-database fixtures below seed only the plan tables from DDL
copied out of tag ``v2.6.0`` (``src/cli_agent_orchestrator/clients/database.py:1945-1949``) and
``main`` commit ``66de3171`` (``src/cli_agent_orchestrator/clients/database.py:2472-2477``); every
other table is created by today's ``init_db()`` schema.
"""

import inspect
import json
import sqlite3
import threading
from pathlib import Path
from test.fixtures.database_file import legacy_schema  # noqa: F401
from typing import List

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database as database_client
from cli_agent_orchestrator.services import (
    approval_gate,
    approval_store,
    execution_manifest,
    plan_requests,
    settings_service,
)
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

PLAN_A = "plan-v1:" + "a" * 64
PLAN_B = "plan-v1:" + "b" * 64
PLAN_C = "plan-v1:" + "c" * 64
T1 = "2026-12-01T10:00:00+00:00"
T2 = "2026-12-01T11:00:00+00:00"
T3 = "2026-12-01T12:00:00+00:00"
T4 = "2026-12-01T13:00:00+00:00"

# Verbatim DDL from tag v2.6.0 (src/cli_agent_orchestrator/clients/database.py:1945-1949):
# v2.6.0 had workflow_plan_approval and no workflow_plan_request table.
_V2_6_0_APPROVAL_DDL = (
    "CREATE TABLE IF NOT EXISTS workflow_plan_approval ("
    "plan_id TEXT PRIMARY KEY, "
    "approved_at TEXT NOT NULL, "
    "approved_by TEXT NOT NULL"
    ")"
)

# Verbatim DDL from main at 66de3171 (src/cli_agent_orchestrator/clients/database.py:2472-2477).
_MAIN_66DE3171_REQUEST_DDL = (
    "CREATE TABLE IF NOT EXISTS workflow_plan_request ("
    "plan_id TEXT PRIMARY KEY, "
    "workflow_name TEXT NOT NULL, "
    "first_requested_at TEXT NOT NULL, "
    "last_requested_at TEXT NOT NULL"
    ")"
)


class _Store:
    """Isolated database file and controllable clocks for request and approval timestamps."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.now = T1


@pytest.fixture
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, legacy_schema
) -> _Store:
    """Point database singletons and approval settings at a throwaway directory."""
    path = tmp_path / "cao.db"
    new_engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    request.addfinalizer(new_engine.dispose)

    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(database_client, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(database_client, "engine", new_engine)
    monkeypatch.setattr(database_client, "SessionLocal", sessionmaker(bind=new_engine))
    monkeypatch.setattr(approval_store, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(plan_requests, "DATABASE_FILE", path, raising=False)

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"workflow": {"require_approval": True}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)

    handle = _Store(path)
    monkeypatch.setattr(plan_requests, "_now", lambda: handle.now)
    monkeypatch.setattr(approval_store, "_now", lambda: handle.now)
    return handle


def _released_layout(conn: sqlite3.Connection) -> None:
    """A released CAO layout to upgrade from; the schema runner refuses a non-CAO file."""
    conn.executescript(
        (Path(__file__).resolve().parents[1] / "fixtures/db_schemas/v2.5.5.sql").read_text()
    )


def _manifest(plan_id: str = PLAN_A) -> str:
    return execution_manifest.serialise(
        execution_manifest.build(
            plan_id=plan_id, source_hash="sha256:abc", inputs={}, repo_baseline={}
        )
    )


def _record_rows(path: Path) -> List[tuple]:
    """Raw ``needs_you_record`` rows without relying on the service reader."""
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        return conn.execute(
            "SELECT kind, subject_id, launch_id, raised_at, closed_at, outcome, "
            "closed_via, closed_by "
            "FROM needs_you_record ORDER BY id ASC"
        ).fetchall()


def _request_rows(path: Path) -> List[tuple]:
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        return conn.execute(
            "SELECT plan_id, workflow_name, first_requested_at, last_requested_at "
            "FROM workflow_plan_request ORDER BY plan_id ASC"
        ).fetchall()


async def _refuse(plan_id: str = PLAN_A, name: str = "deploy"):
    with pytest.raises(approval_gate.PlanApprovalRequiredError) as excinfo:
        await approval_gate.ensure_plan_approved_recorded(
            tier="script", manifest_json=_manifest(plan_id), workflow_name=name
        )
    return excinfo.value


# ---------------------------------------------------------------------------
# 1. Schema, index, init_db registration, and migration failure safety
# ---------------------------------------------------------------------------


def test_fresh_database_has_expected_columns_index_and_init_db_order(store: _Store) -> None:
    database_client.init_db()

    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        columns = conn.execute("PRAGMA table_info(needs_you_record)").fetchall()
        indexes = conn.execute("PRAGMA index_list(needs_you_record)").fetchall()
        index_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("uq_needs_you_record_open",),
        ).fetchone()
        index_cols = conn.execute("PRAGMA index_info(uq_needs_you_record_open)").fetchall()

    assert [(c[1], c[2], c[3], c[5]) for c in columns] == [
        ("id", "INTEGER", 0, 1),
        ("kind", "TEXT", 1, 0),
        ("subject_id", "TEXT", 1, 0),
        ("launch_id", "INTEGER", 0, 0),
        ("raised_at", "TEXT", 1, 0),
        ("closed_at", "TEXT", 0, 0),
        ("outcome", "TEXT", 0, 0),
        ("closed_via", "TEXT", 0, 0),
        ("closed_by", "TEXT", 0, 0),
    ]
    unique_by_name = {row[1]: row[2] for row in indexes}
    assert unique_by_name.get("uq_needs_you_record_open") == 1
    assert [row[2] for row in index_cols] == ["kind", "subject_id"]
    assert index_sql_row is not None
    assert "WHERE closed_at IS NULL" in index_sql_row[0]

    # The legacy chain init_db runs through the schema runner (3.0-beta1).
    init_src = inspect.getsource(database_client._apply_legacy_schema)
    assert "run_step(_migrate_needs_you_record)" in init_src
    assert init_src.index("run_step(_migrate_workflow_plan_approval)") < init_src.index(
        "run_step(_migrate_needs_you_record)"
    )
    assert init_src.index("run_step(_migrate_workflow_plan_request)") < init_src.index(
        "run_step(_migrate_needs_you_record)"
    )


def test_failed_migration_is_logged_and_never_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path)  # directory cannot be opened

    with caplog.at_level("DEBUG", logger=database_client.logger.name):
        database_client._migrate_needs_you_record()

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "needs_you_record migration failed" in message
    assert "OperationalError" in message
    assert str(tmp_path) not in message


# ---------------------------------------------------------------------------
# 2. Existing databases: v2.6.0 and main at 66de3171
# ---------------------------------------------------------------------------


def test_upgrade_from_v2_6_0_creates_empty_table_and_keeps_approvals(store: _Store) -> None:
    """v2.6.0 had workflow_plan_approval and no workflow_plan_request; backfill must create 0 rows."""
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        _released_layout(conn)
        conn.execute(_V2_6_0_APPROVAL_DDL)
        conn.execute(
            "INSERT INTO workflow_plan_approval (plan_id, approved_at, approved_by) "
            "VALUES (?, ?, ?)",
            (PLAN_A, T1, "os-account"),
        )
        conn.execute(
            "INSERT INTO workflow_plan_approval (plan_id, approved_at, approved_by) "
            "VALUES (?, ?, ?)",
            (PLAN_B, T2, "os-account"),
        )

    database_client.init_db()
    database_client.init_db()

    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        approvals = conn.execute(
            "SELECT plan_id, approved_at, approved_by FROM workflow_plan_approval ORDER BY plan_id"
        ).fetchall()
    assert "needs_you_record" in tables
    assert _record_rows(store.path) == []
    assert approvals == [(PLAN_A, T1, "os-account"), (PLAN_B, T2, "os-account")]


def test_upgrade_from_main_66de3171_backfills_once_and_reconciles(store: _Store) -> None:
    """main 66de3171 DB with open request, approved request, and orphan approval -> 1 open, 1 closed."""
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        _released_layout(conn)
        conn.execute(_V2_6_0_APPROVAL_DDL)
        conn.execute(_MAIN_66DE3171_REQUEST_DDL)
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T1)
        )
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_B, "backup", T2, T2)
        )
        conn.execute(
            "INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_B, T3, "server-os")
        )
        conn.execute(
            "INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_C, T4, "server-os")
        )

    database_client.init_db()
    database_client.init_db()

    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, None, None, None, None),
        ("plan_approval", PLAN_B, None, T2, T3, "approved", "approve", None),
    ]


def test_concurrent_migrations_do_not_duplicate_backfill_rows(store: _Store) -> None:
    """Two concurrent migrators (init_db and cao init) produce no duplicate rows."""
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(_V2_6_0_APPROVAL_DDL)
        conn.execute(_MAIN_66DE3171_REQUEST_DDL)
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T1)
        )
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_B, "backup", T2, T2)
        )
        conn.execute(
            "INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_B, T3, "server-os")
        )

    barrier = threading.Barrier(2)
    errors: List[BaseException] = []

    def run_migrate() -> None:
        try:
            barrier.wait(timeout=5)
            database_client._migrate_needs_you_record()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run_migrate) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, None, None, None, None),
        ("plan_approval", PLAN_B, None, T2, T3, "approved", "approve", None),
    ]


def test_backfill_never_reopens_a_closed_row(store: _Store) -> None:
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T1)
        )
        # Direct SQL: S1 has no non-approval close writer, so seed a closed row directly.
        conn.execute(
            "INSERT INTO needs_you_record "
            "(kind, subject_id, launch_id, raised_at, closed_at, outcome, closed_via, closed_by) "
            "VALUES (?, ?, NULL, ?, ?, ?, NULL, NULL)",
            ("plan_approval", PLAN_A, T1, T2, "dismissed"),
        )

    database_client._migrate_needs_you_record()
    database_client.init_db()

    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, T2, "dismissed", None, None),
    ]


# ---------------------------------------------------------------------------
# 3. Raise, race, reconcile, and open_plan_records
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_refusals_give_one_open_row_with_unchanged_raised_at(store: _Store) -> None:
    await _refuse(PLAN_A, "deploy")
    store.now = T2
    await _refuse(PLAN_A, "deploy")

    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, None, None, None, None),
    ]


def test_refusal_after_closed_row_uses_current_refusal_time(store: _Store) -> None:
    """When a closed row already exists, a new refusal opens at this refusal's time, not T1."""
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T1)
        )
        # Direct SQL: S1 has no writer that produces a non-approval close (future S3 dismissal).
        conn.execute(
            "INSERT INTO needs_you_record "
            "(kind, subject_id, launch_id, raised_at, closed_at, outcome, closed_via, closed_by) "
            "VALUES (?, ?, NULL, ?, ?, ?, NULL, NULL)",
            ("plan_approval", PLAN_A, T1, T2, "dismissed"),
        )

    store.now = T3
    plan_requests.record_refusal(PLAN_A, "deploy")

    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, T2, "dismissed", None, None),
        ("plan_approval", PLAN_A, None, T3, None, None, None, None),
    ]


def test_concurrent_refusals_from_two_writers_give_one_open_row(store: _Store) -> None:
    database_client.init_db()
    barrier = threading.Barrier(2)
    errors: List[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            plan_requests.record_refusal(PLAN_A, "deploy")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, None, None, None, None),
    ]


def test_refusal_after_approval_opens_no_row(store: _Store) -> None:
    from cli_agent_orchestrator.services import needs_you_record

    approval_store.grant(PLAN_A, "os-account")
    store.now = T2
    plan_requests.record_refusal(PLAN_A, "deploy")

    assert _record_rows(store.path) == []
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        assert needs_you_record.open_plan_records(conn) == []


@pytest.mark.asyncio
async def test_approval_committed_before_refusal_insert_leaves_no_open_row(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Race order: gate sees ABSENT, approval commits, then refusal's insert runs -> no open row."""
    from cli_agent_orchestrator.services import needs_you_record

    real_record = plan_requests.record_refusal

    def racing_record(plan_id: str, workflow_name: str) -> None:
        store.now = T2
        approval_store.grant(plan_id, "os-account")
        store.now = T3
        real_record(plan_id, workflow_name)

    monkeypatch.setattr(plan_requests, "record_refusal", racing_record)
    await _refuse(PLAN_A, "deploy")

    assert _record_rows(store.path) == []
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        assert needs_you_record.open_plan_records(conn) == []


def test_restart_after_approval_raced_refusal_opens_no_row(store: _Store) -> None:
    """Grant at T2, first refusal at T3, then restart: the backfill must not seed a row that
    reconcile would close at T2, before its T3 raise time."""
    database_client.init_db()
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    store.now = T3
    plan_requests.record_refusal(PLAN_A, "deploy")
    assert _record_rows(store.path) == []

    database_client._migrate_needs_you_record()
    database_client.init_db()

    assert _record_rows(store.path) == []


@pytest.mark.asyncio
async def test_reconcile_is_idempotent_and_open_plan_records_filters_approved_plans(
    store: _Store,
) -> None:
    from cli_agent_orchestrator.services import needs_you_record

    await _refuse(PLAN_A, "deploy")
    store.now = T2
    await _refuse(PLAN_B, "backup")

    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        opened = needs_you_record.open_plan_records(conn)
    assert [r.subject_id for r in opened] == [PLAN_A, PLAN_B]

    # Grant PLAN_A without running reconcile yet: reader-side truth must still exclude PLAN_A.
    store.now = T3
    approval_store.grant(PLAN_A, "server-os-account")
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        assert [r.subject_id for r in needs_you_record.open_plan_records(conn)] == [PLAN_B]

    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        first_closed = needs_you_record.reconcile_plan_approvals(conn)
        second_closed = needs_you_record.reconcile_plan_approvals(conn)

    assert first_closed == 1
    assert second_closed == 0
    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, T3, "approved", "approve", None),
        ("plan_approval", PLAN_B, None, T2, None, None, None, None),
    ]

    # Reconcile also runs inside the next refusal transaction.
    store.now = T4
    approval_store.grant(PLAN_B, "server-os-account")
    await _refuse(PLAN_C, "cleanup")

    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, T3, "approved", "approve", None),
        ("plan_approval", PLAN_B, None, T2, T4, "approved", "approve", None),
        ("plan_approval", PLAN_C, None, T4, None, None, None, None),
    ]


# ---------------------------------------------------------------------------
# 4. Closed sets in service, SQL CHECKs, and partial unique index
# ---------------------------------------------------------------------------


def test_closed_sets_pinned_and_invalid_values_refused_by_service(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.services import needs_you_record

    assert needs_you_record.VALID_KINDS == frozenset({"plan_approval"})
    assert needs_you_record.VALID_OUTCOMES == frozenset({"approved"})

    for kind in needs_you_record.VALID_KINDS:
        assert needs_you_record.validate_kind(kind) == kind
    for outcome in needs_you_record.VALID_OUTCOMES:
        assert needs_you_record.validate_outcome(outcome) == outcome

    for bad_kind in ("", "worker_question", "other", "PLAN_APPROVAL"):
        with pytest.raises(ValueError, match="Invalid needs_you_record kind"):
            needs_you_record.validate_kind(bad_kind)
    for bad_outcome in ("", "dismissed", "answered", "APPROVED", "closed"):
        with pytest.raises(ValueError, match="Invalid needs_you_record outcome"):
            needs_you_record.validate_outcome(bad_outcome)

    # Every write function checks the closed set before touching SQLite.
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        with monkeypatch.context() as mp:
            mp.setattr(needs_you_record, "KIND_PLAN_APPROVAL", "bogus_kind")
            with pytest.raises(ValueError, match="Invalid needs_you_record kind"):
                needs_you_record.record_plan_refusal(
                    conn, PLAN_A, first_requested_at=T1, refused_at=T1
                )
            with pytest.raises(ValueError, match="Invalid needs_you_record kind"):
                needs_you_record.backfill_plan_records(conn)

        with monkeypatch.context() as mp:
            mp.setattr(needs_you_record, "OUTCOME_APPROVED", "bogus_outcome")
            with pytest.raises(ValueError, match="Invalid needs_you_record outcome"):
                needs_you_record.reconcile_plan_approvals(conn)
    assert _record_rows(store.path) == []


def test_sql_check_and_partial_unique_index_reject_invalid_direct_sql(store: _Store) -> None:
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        # CHECK ((closed_at IS NULL) = (outcome IS NULL))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO needs_you_record (kind, subject_id, raised_at, closed_at, outcome) "
                "VALUES (?, ?, ?, ?, NULL)",
                ("plan_approval", PLAN_A, T1, T2),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO needs_you_record (kind, subject_id, raised_at, closed_at, outcome) "
                "VALUES (?, ?, ?, NULL, ?)",
                ("plan_approval", PLAN_A, T1, "approved"),
            )

        # CHECK (closed_at IS NOT NULL OR (closed_via IS NULL AND closed_by IS NULL))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO needs_you_record (kind, subject_id, raised_at, closed_via) "
                "VALUES (?, ?, ?, ?)",
                ("plan_approval", PLAN_A, T1, "approve"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO needs_you_record (kind, subject_id, raised_at, closed_by) "
                "VALUES (?, ?, ?, ?)",
                ("plan_approval", PLAN_A, T1, "alice"),
            )

        # Partial unique index allows one open row, rejects a second open row
        conn.execute(
            "INSERT INTO needs_you_record (kind, subject_id, raised_at) VALUES (?, ?, ?)",
            ("plan_approval", PLAN_A, T1),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO needs_you_record (kind, subject_id, raised_at) VALUES (?, ?, ?)",
                ("plan_approval", PLAN_A, T2),
            )

        # Updating an open row to carry closed_at alone, closed_via, or closed_by is rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE needs_you_record SET closed_at = ? WHERE subject_id = ?",
                (T2, PLAN_A),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE needs_you_record SET closed_via = ? WHERE subject_id = ?",
                ("approve", PLAN_A),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE needs_you_record SET closed_by = ? WHERE subject_id = ?",
                ("alice", PLAN_A),
            )

        # Closing allows a new open row for the same (kind, subject_id) (e.g. after dismissal)
        conn.execute(
            "UPDATE needs_you_record SET closed_at = ?, outcome = ? WHERE subject_id = ?",
            (T2, "dismissed", PLAN_A),
        )
        conn.execute(
            "INSERT INTO needs_you_record (kind, subject_id, raised_at) VALUES (?, ?, ?)",
            ("plan_approval", PLAN_A, T3),
        )

    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, T2, "dismissed", None, None),
        ("plan_approval", PLAN_A, None, T3, None, None, None, None),
    ]


# ---------------------------------------------------------------------------
# 5. Failure isolation: ordinary savepoint faults vs transaction-closing faults
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unwritable_record_table_keeps_request_row_and_403(
    store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(
            "CREATE TRIGGER block_nyr_insert BEFORE INSERT ON needs_you_record "
            "BEGIN SELECT RAISE(ABORT, 'table unwritable'); END"
        )

    with caplog.at_level("WARNING"):
        refusal = await _refuse(PLAN_A, "deploy")

    assert refusal.plan_id == PLAN_A
    assert _request_rows(store.path) == [(PLAN_A, "deploy", T1, T1)]
    assert _record_rows(store.path) == []
    assert "Could not update needs_you_record" in caplog.text
    assert "IntegrityError" in caplog.text


def test_patched_record_insert_failure_keeps_request_row_and_raises_nothing(
    store: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from cli_agent_orchestrator.services import needs_you_record

    database_client.init_db()

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("simulated fault")

    monkeypatch.setattr(needs_you_record, "record_plan_refusal", broken)
    with caplog.at_level("WARNING"):
        plan_requests.record_refusal(PLAN_A, "deploy")

    assert _request_rows(store.path) == [(PLAN_A, "deploy", T1, T1)]
    assert _record_rows(store.path) == []
    assert "Could not update needs_you_record" in caplog.text
    assert "OperationalError" in caplog.text


def test_transaction_closing_record_failure_reraises_and_rolls_back_request(
    store: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """When SQLite closes the whole transaction (e.g. disk full / I/O), re-raise so the loss is logged."""
    from cli_agent_orchestrator.services import needs_you_record

    database_client.init_db()

    def abort_whole_tx(conn: sqlite3.Connection, *_args, **_kwargs):
        conn.execute("ROLLBACK")
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(needs_you_record, "record_plan_refusal", abort_whole_tx)
    with caplog.at_level("WARNING"):
        with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
            plan_requests.record_refusal(PLAN_A, "deploy")

    assert _request_rows(store.path) == []
    assert _record_rows(store.path) == []
    assert "Could not update needs_you_record" not in caplog.text


def test_savepoint_rolls_back_partial_record_work_and_later_refusal_keeps_first_time(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If reconcile fails after insert, the savepoint undoes the insert while keeping the request.

    A later healthy refusal then opens the record using ``first_requested_at`` from the first call.
    """
    from cli_agent_orchestrator.services import needs_you_record

    database_client.init_db()

    def broken_reconcile(*_args, **_kwargs):
        raise sqlite3.OperationalError("reconcile fault")

    with monkeypatch.context() as mp:
        mp.setattr(needs_you_record, "reconcile_plan_approvals", broken_reconcile)
        plan_requests.record_refusal(PLAN_A, "deploy")

    assert _request_rows(store.path) == [(PLAN_A, "deploy", T1, T1)]
    assert _record_rows(store.path) == []

    store.now = T2
    plan_requests.record_refusal(PLAN_A, "deploy")

    assert _request_rows(store.path) == [(PLAN_A, "deploy", T1, T2)]
    assert _record_rows(store.path) == [
        ("plan_approval", PLAN_A, None, T1, None, None, None, None),
    ]
