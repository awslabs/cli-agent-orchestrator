"""Journal events for the ``needs_you_record`` table (issue #1768, step 2).

When the event journal is on, the transaction that opens or closes a ``needs_you_record`` row also
appends a ``needs_you.opened`` or ``needs_you.closed`` event to ``cao_events``. The table stays the
state and the journal stays a copy: a failed event write rolls the record write back with it,
pruning the journal never touches the table, and with the journal off nothing changes at all.

The journal-off tests, the journal-off case of
``test_startup_step_without_an_approvals_table_opens_every_request``, and
``test_failed_record_write_adds_no_event`` pin existing behaviour and pass on ``main`` at
``98870e976``. The others fail there, because ``main`` writes no ``needs_you.*`` event. That
includes the race tests: they assert one ``needs_you.*`` event or call a writer with ``journal``.
"""

import json
import sqlite3
from pathlib import Path
from test.fixtures.database_file import legacy_schema  # noqa: F401
from typing import Any, Dict, List

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database as database_client
from cli_agent_orchestrator.clients import schema_migrations
from cli_agent_orchestrator.services import (
    approval_gate,
    approval_store,
    event_store,
    execution_manifest,
    needs_you_record,
    plan_requests,
    settings_service,
)
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

PLAN_A = "plan-v1:" + "a" * 64
PLAN_B = "plan-v1:" + "b" * 64
T1 = "2026-12-01T10:00:00+00:00"
T2 = "2026-12-01T11:00:00+00:00"
T3 = "2026-12-01T12:00:00+00:00"

# DDL of the two plan tables as main had them before needs_you_record existed (same text as
# test_needs_you_record.py, which cites its source commits).
_APPROVAL_DDL = (
    "CREATE TABLE IF NOT EXISTS workflow_plan_approval ("
    "plan_id TEXT PRIMARY KEY, approved_at TEXT NOT NULL, approved_by TEXT NOT NULL)"
)
_REQUEST_DDL = (
    "CREATE TABLE IF NOT EXISTS workflow_plan_request ("
    "plan_id TEXT PRIMARY KEY, workflow_name TEXT NOT NULL, "
    "first_requested_at TEXT NOT NULL, last_requested_at TEXT NOT NULL)"
)

_RELEASED_LAYOUT = Path(__file__).resolve().parents[1] / "fixtures/db_schemas/v2.5.5.sql"

_BLOCK_NEEDS_YOU_EVENTS = (
    "CREATE TRIGGER block_needs_you_events BEFORE INSERT ON cao_events "
    "WHEN NEW.kind LIKE 'needs_you.%' "
    "BEGIN SELECT RAISE(ABORT, 'journal unwritable'); END"
)

# Blocks only the close event, so the opens earlier in the same transaction succeed first and the
# test reaches ``reconcile_plan_approvals``.
_BLOCK_CLOSED_EVENTS = (
    "CREATE TRIGGER block_needs_you_closed BEFORE INSERT ON cao_events "
    "WHEN NEW.kind = 'needs_you.closed' "
    "BEGIN SELECT RAISE(ABORT, 'journal unwritable'); END"
)


def _spy_journal(monkeypatch: pytest.MonkeyPatch) -> List[tuple]:
    """Record each journal write attempt (kind, item id), then make the real write."""
    calls: List[tuple] = []
    real_opened = getattr(needs_you_record, "_journal_opened", None)
    real_closed = getattr(needs_you_record, "_journal_closed", None)
    if real_opened is None or real_closed is None:
        return calls  # a build without journal events: the behaviour asserts decide

    def opened(conn: sqlite3.Connection, record_id: int, **kw: Any) -> None:
        calls.append(("needs_you.opened", kw["item_id"]))
        real_opened(conn, record_id, **kw)

    def closed(conn: sqlite3.Connection, record_id: int, **kw: Any) -> None:
        calls.append(("needs_you.closed", kw["item_id"]))
        real_closed(conn, record_id, **kw)

    monkeypatch.setattr(needs_you_record, "_journal_opened", opened)
    monkeypatch.setattr(needs_you_record, "_journal_closed", closed)
    return calls


class _Store:
    def __init__(self, path: Path, settings_file: Path) -> None:
        self.path = path
        self.settings_file = settings_file
        self.now = T1

    def journal(self, enabled: bool) -> None:
        self.settings_file.write_text(
            json.dumps({"workflow": {"require_approval": True}, "events": {"enabled": enabled}})
        )


@pytest.fixture
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, legacy_schema
) -> _Store:
    path = tmp_path / "cao.db"
    new_engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    request.addfinalizer(new_engine.dispose)

    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    monkeypatch.setattr(database_client, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(database_client, "engine", new_engine)
    monkeypatch.setattr(database_client, "SessionLocal", sessionmaker(bind=new_engine))
    monkeypatch.setattr(approval_store, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(plan_requests, "DATABASE_FILE", path, raising=False)
    monkeypatch.setattr(event_store, "DATABASE_FILE", path, raising=False)

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    for name in (
        "CAO_WORKFLOW_REQUIRE_APPROVAL",
        "CAO_EVENTS_ENABLED",
        "CAO_EVENTS_RETENTION_DAYS",
        "CAO_EVENTS_RETENTION_MAX_ROWS",
    ):
        monkeypatch.delenv(name, raising=False)

    handle = _Store(path, settings_file)
    handle.journal(True)
    monkeypatch.setattr(plan_requests, "_now", lambda: handle.now)
    monkeypatch.setattr(approval_store, "_now", lambda: handle.now)
    return handle


def _records(path: Path) -> List[tuple]:
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        return conn.execute(
            "SELECT id, kind, subject_id, raised_at, closed_at, outcome, closed_via, closed_by "
            "FROM needs_you_record ORDER BY id ASC"
        ).fetchall()


def _events(path: Path) -> List[Dict[str, Any]]:
    """Raw ``needs_you.*`` rows, read without the service reader."""
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cao_events'"
        ).fetchone()
        if exists is None:
            return []
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM cao_events WHERE kind LIKE 'needs_you.%' ORDER BY seq ASC"
        ).fetchall()
    return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]


def _summary(path: Path) -> List[tuple]:
    return [
        (e["kind"], e["subject_type"], e["subject_id"], e["correlation_id"], e["payload"])
        for e in _events(path)
    ]


def _manifest(plan_id: str) -> str:
    return execution_manifest.serialise(
        execution_manifest.build(
            plan_id=plan_id, source_hash="sha256:abc", inputs={}, repo_baseline={}
        )
    )


def _seed_plan_tables(path: Path) -> None:
    """An older database: an open request for A, and a request for B that was approved later."""
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        # A released layout to upgrade from: the 3.0 schema runner refuses a file that is not
        # CAO's. 2.5.5 has the approvals table already, with the same DDL.
        conn.executescript(_RELEASED_LAYOUT.read_text())
        conn.execute(_APPROVAL_DDL)
        conn.execute(_REQUEST_DDL)
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T1)
        )
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_B, "backup", T1, T2)
        )
        conn.execute("INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_B, T2, "os"))


def _opened(record_id: int, plan_id: str, raised_at: str, source: str) -> tuple:
    return (
        "needs_you.opened",
        "needs_you",
        str(record_id),
        plan_id,
        {"kind": "plan_approval", "item_id": plan_id, "raised_at": raised_at, "source": source},
    )


def _closed(record_id: int, plan_id: str, closed_at: str) -> tuple:
    return (
        "needs_you.closed",
        "needs_you",
        str(record_id),
        plan_id,
        {
            "kind": "plan_approval",
            "item_id": plan_id,
            "closed_at": closed_at,
            "outcome": "approved",
            "closed_via": "approve",
        },
    )


# ---------------------------------------------------------------------------
# Open and close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refused_plan_opens_record_and_adds_opened_event(store: _Store) -> None:
    database_client.init_db()

    with pytest.raises(approval_gate.PlanApprovalRequiredError):
        await approval_gate.ensure_plan_approved_recorded(
            tier="script", manifest_json=_manifest(PLAN_A), workflow_name="deploy"
        )

    [record] = _records(store.path)
    assert record[1:] == ("plan_approval", PLAN_A, T1, None, None, None, None)
    assert _summary(store.path) == [_opened(record[0], PLAN_A, T1, "refusal")]
    # Metadata only: the workflow name stays in workflow_plan_request.
    assert "deploy" not in json.dumps(_events(store.path))


def test_repeat_refusal_adds_no_second_opened_event(store: _Store) -> None:
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    plan_requests.record_refusal(PLAN_A, "deploy")

    assert len(_records(store.path)) == 1
    assert [e["kind"] for e in _events(store.path)] == ["needs_you.opened"]


def test_approval_closes_record_and_adds_closed_event(store: _Store) -> None:
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    store.now = T3
    plan_requests.record_refusal(PLAN_B, "backup")  # the next write reconciles A

    rec_a, rec_b = _records(store.path)
    assert rec_a[1:] == ("plan_approval", PLAN_A, T1, T2, "approved", "approve", None)
    assert rec_b[1:] == ("plan_approval", PLAN_B, T3, None, None, None, None)
    assert _summary(store.path) == [
        _opened(rec_a[0], PLAN_A, T1, "refusal"),
        _opened(rec_b[0], PLAN_B, T3, "refusal"),
        _closed(rec_a[0], PLAN_A, T2),
    ]


def test_startup_close_adds_closed_event(store: _Store) -> None:
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")

    database_client.init_db()
    database_client.init_db()  # rerun: nothing more to close, so no second event

    [record] = _records(store.path)
    assert record[4:6] == (T2, "approved")
    assert _summary(store.path) == [
        _opened(record[0], PLAN_A, T1, "refusal"),
        _closed(record[0], PLAN_A, T2),
    ]


def test_startup_backfill_adds_opened_events_once(store: _Store) -> None:
    _seed_plan_tables(store.path)

    database_client.init_db()
    database_client.init_db()

    rec_a, rec_b = _records(store.path)
    assert rec_a[1:] == ("plan_approval", PLAN_A, T1, None, None, None, None)
    assert rec_b[1:] == ("plan_approval", PLAN_B, T1, T2, "approved", "approve", None)
    assert _summary(store.path) == [
        _opened(rec_a[0], PLAN_A, T1, "backfill"),
        _opened(rec_b[0], PLAN_B, T1, "backfill"),
        _closed(rec_b[0], PLAN_B, T2),
    ]


def _drop_events_table(path: Path) -> None:
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        conn.execute("DROP TABLE cao_events")
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cao_events'"
            ).fetchone()
            is None
        )


def test_refusal_creates_a_missing_events_table(store: _Store) -> None:
    database_client.init_db()
    _drop_events_table(store.path)

    plan_requests.record_refusal(PLAN_A, "deploy")

    [record] = _records(store.path)
    assert _summary(store.path) == [_opened(record[0], PLAN_A, T1, "refusal")]


def test_startup_step_creates_a_missing_events_table(store: _Store) -> None:
    _seed_plan_tables(store.path)
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute("DELETE FROM workflow_plan_approval")
        conn.execute("DELETE FROM workflow_plan_request WHERE plan_id = ?", (PLAN_B,))
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute("DELETE FROM needs_you_record")
    _drop_events_table(store.path)

    database_client._migrate_needs_you_record()

    [record] = _records(store.path)
    assert record[1:3] == ("plan_approval", PLAN_A)
    assert _summary(store.path) == [_opened(record[0], PLAN_A, T1, "backfill")]


def _table_names(path: Path) -> set:
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


@pytest.mark.parametrize("journal", [True, False], ids=["journal-on", "journal-off"])
def test_startup_step_without_an_approvals_table_opens_every_request(
    store: _Store, journal: bool
) -> None:
    """A database that has plan requests but no ``workflow_plan_approval`` table: every request is
    still open, so the backfill opens each one (``approvals_table=False``) and the journal, when
    on, gets one opened event per row, oldest request first. With the journal off the step leaves
    ``cao_events`` uncreated."""
    store.journal(journal)
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(_REQUEST_DDL)
        # Inserted newest first, so the order of the events comes from the backfill, not the table.
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_B, "backup", T2, T3)
        )
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T3)
        )
    assert "workflow_plan_approval" not in _table_names(store.path)

    database_client._migrate_needs_you_record()

    tables = _table_names(store.path)
    assert "workflow_plan_approval" not in tables
    assert ("cao_events" in tables) is journal
    by_plan = {r[2]: r for r in _records(store.path)}
    assert set(by_plan) == {PLAN_A, PLAN_B}
    assert by_plan[PLAN_A][1:] == ("plan_approval", PLAN_A, T1, None, None, None, None)
    assert by_plan[PLAN_B][1:] == ("plan_approval", PLAN_B, T2, None, None, None, None)
    assert _summary(store.path) == (
        [
            _opened(by_plan[PLAN_A][0], PLAN_A, T1, "backfill"),
            _opened(by_plan[PLAN_B][0], PLAN_B, T2, "backfill"),
        ]
        if journal
        else []
    )


def test_reopened_plan_event_carries_the_new_raise_time(store: _Store) -> None:
    """After a closed row, a new refusal opens a row raised at this refusal's time (see
    ``test_refusal_after_closed_row_uses_current_refusal_time``), and its event says the same."""
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_A, "deploy", T1, T1)
        )
        conn.execute(
            "INSERT INTO needs_you_record "
            "(kind, subject_id, launch_id, raised_at, closed_at, outcome, closed_via, closed_by) "
            "VALUES (?, ?, NULL, ?, ?, ?, NULL, NULL)",
            ("plan_approval", PLAN_A, T1, T2, "dismissed"),
        )

    store.now = T3
    plan_requests.record_refusal(PLAN_A, "deploy")

    _, reopened = _records(store.path)
    assert reopened[1:] == ("plan_approval", PLAN_A, T3, None, None, None, None)
    assert _summary(store.path) == [_opened(reopened[0], PLAN_A, T3, "refusal")]


def test_startup_close_events_follow_record_order(store: _Store) -> None:
    """Several rows closed by one start-up step get their events in the order the rows were opened,
    not in plan-id order."""
    database_client.init_db()
    plan_requests.record_refusal(PLAN_B, "backup")
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    approval_store.grant(PLAN_B, "os-account")

    database_client._migrate_needs_you_record()

    rec_b, rec_a = _records(store.path)
    assert (rec_b[2], rec_a[2]) == (PLAN_B, PLAN_A)
    assert _summary(store.path)[2:] == [
        _closed(rec_b[0], PLAN_B, T2),
        _closed(rec_a[0], PLAN_A, T2),
    ]


# ---------------------------------------------------------------------------
# Races: another writer commits between the read and the write
# ---------------------------------------------------------------------------


def _hooked_factory(prefix: str, before: Any, ran: List[bool]) -> Any:
    """A ``sqlite3.Connection`` factory that runs ``before()`` once, just before the first
    statement starting with ``prefix``, then runs that statement as usual."""

    class _Hooked(sqlite3.Connection):
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
            if not ran and sql.lstrip().startswith(prefix):
                ran.append(True)
                before()
            return super().execute(sql, *args, **kwargs)

    return _Hooked


def test_close_race_leaves_one_closed_event(store: _Store) -> None:
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    ran: List[bool] = []

    def other_writer() -> None:
        with closing_transaction(sqlite3.connect(str(store.path))) as other:
            assert needs_you_record.reconcile_plan_approvals(other, journal=True) == 1

    factory = _hooked_factory("UPDATE needs_you_record", other_writer, ran)
    with closing_transaction(sqlite3.connect(str(store.path), factory=factory)) as conn:
        assert needs_you_record.reconcile_plan_approvals(conn, journal=True) == 0

    assert ran == [True]
    assert [e["kind"] for e in _events(store.path)].count("needs_you.closed") == 1


def test_backfill_race_leaves_one_row_and_one_opened_event(store: _Store) -> None:
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as seed:
        seed.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_B, "backup", T1, T2)
        )
        seed.execute("INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_B, T3, "os"))
    ran: List[bool] = []

    def other_writer() -> None:
        with closing_transaction(sqlite3.connect(str(store.path))) as other:
            assert needs_you_record.backfill_plan_records(other, journal=True) == 1
            assert needs_you_record.reconcile_plan_approvals(other, journal=True) == 1

    factory = _hooked_factory("INSERT INTO needs_you_record", other_writer, ran)
    with closing_transaction(sqlite3.connect(str(store.path), factory=factory)) as conn:
        assert needs_you_record.backfill_plan_records(conn, journal=True) == 0

    assert ran == [True]
    assert len(_records(store.path)) == 1
    assert [e["kind"] for e in _events(store.path)].count("needs_you.opened") == 1


def test_backfill_skips_a_plan_approved_before_its_request_by_a_racing_writer(
    store: _Store,
) -> None:
    """The approval commits between the backfill's read and its insert and is no later than the
    request, so the plan was never open: no row and no opened event."""
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as seed:
        seed.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)", (PLAN_B, "backup", T2, T2)
        )
    ran: List[bool] = []

    def other_writer() -> None:
        with closing_transaction(sqlite3.connect(str(store.path))) as other:
            other.execute("INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_B, T1, "os"))

    factory = _hooked_factory("INSERT INTO needs_you_record", other_writer, ran)
    with closing_transaction(sqlite3.connect(str(store.path), factory=factory)) as conn:
        assert needs_you_record.backfill_plan_records(conn, journal=True) == 0

    assert ran == [True]
    assert _records(store.path) == []
    assert _events(store.path) == []


# ---------------------------------------------------------------------------
# One transaction: the record and its event commit or roll back together
# ---------------------------------------------------------------------------


def test_failed_event_write_rolls_back_the_record_write(
    store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(_BLOCK_NEEDS_YOU_EVENTS)

    with caplog.at_level("WARNING"):
        plan_requests.record_refusal(PLAN_A, "deploy")

    assert _records(store.path) == []
    assert _events(store.path) == []
    assert "Could not update needs_you_record" in caplog.text
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        assert conn.execute("SELECT plan_id FROM workflow_plan_request").fetchall() == [(PLAN_A,)]
        conn.execute("DROP TRIGGER block_needs_you_events")

    store.now = T2
    plan_requests.record_refusal(PLAN_A, "deploy")  # healthy again: both land, first time kept

    [record] = _records(store.path)
    assert record[3] == T1
    assert _summary(store.path) == [_opened(record[0], PLAN_A, T1, "refusal")]


def test_failed_close_event_rolls_back_the_close_and_the_earlier_open(
    store: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B's open and its event succeed, then A's close event fails: the savepoint undoes all three
    (A's close, B's open, B's event) and keeps B's request row."""
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(_BLOCK_CLOSED_EVENTS)
    calls = _spy_journal(monkeypatch)

    store.now = T3
    with caplog.at_level("WARNING"):
        plan_requests.record_refusal(PLAN_B, "backup")

    [record] = _records(store.path)
    assert record[1:] == ("plan_approval", PLAN_A, T1, None, None, None, None)
    assert _summary(store.path) == [_opened(record[0], PLAN_A, T1, "refusal")]
    assert "Could not update needs_you_record" in caplog.text
    # The close was reached, after B's open event was written.
    assert calls == [("needs_you.opened", PLAN_B), ("needs_you.closed", PLAN_A)]
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        requests = conn.execute("SELECT plan_id FROM workflow_plan_request ORDER BY plan_id")
        assert requests.fetchall() == [(PLAN_A,), (PLAN_B,)]
        conn.execute("DROP TRIGGER block_needs_you_closed")

    plan_requests.record_refusal(PLAN_B, "backup")  # healthy again: the retry lands both

    rec_a, rec_b = _records(store.path)
    assert rec_a[4:6] == (T2, "approved")
    assert rec_b[1:4] == ("plan_approval", PLAN_B, T3)
    assert _summary(store.path) == [
        _opened(rec_a[0], PLAN_A, T1, "refusal"),
        _opened(rec_b[0], PLAN_B, T3, "refusal"),
        _closed(rec_a[0], PLAN_A, T2),
    ]


def test_failed_record_write_adds_no_event(store: _Store) -> None:
    database_client.init_db()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(
            "CREATE TRIGGER block_nyr_insert BEFORE INSERT ON needs_you_record "
            "BEGIN SELECT RAISE(ABORT, 'table unwritable'); END"
        )

    plan_requests.record_refusal(PLAN_A, "deploy")

    assert _records(store.path) == []
    assert _events(store.path) == []


def test_failed_close_event_at_startup_rolls_back_backfill_and_close(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both backfills and their opened events succeed, then B's close event fails: the whole
    startup step rolls back, and the next start writes all of it.

    On 3.0 the schema runner also refuses that start, as for any failed legacy step; main logs
    the failure and goes on.
    """
    _seed_plan_tables(store.path)
    event_store.migrate()
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(_BLOCK_CLOSED_EVENTS)
    calls = _spy_journal(monkeypatch)

    with pytest.raises(schema_migrations.SchemaError, match="journal unwritable"):
        database_client.init_db()

    assert _records(store.path) == []
    assert _events(store.path) == []
    assert calls == [
        ("needs_you.opened", PLAN_A),
        ("needs_you.opened", PLAN_B),
        ("needs_you.closed", PLAN_B),
    ]

    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute("DROP TRIGGER block_needs_you_closed")
    database_client.init_db()

    rec_a, rec_b = _records(store.path)
    assert rec_b[4:6] == (T2, "approved")
    assert _summary(store.path) == [
        _opened(rec_a[0], PLAN_A, T1, "backfill"),
        _opened(rec_b[0], PLAN_B, T1, "backfill"),
        _closed(rec_b[0], PLAN_B, T2),
    ]


# ---------------------------------------------------------------------------
# Journal off: today's behaviour, unchanged
# ---------------------------------------------------------------------------


def test_journal_off_writes_no_event(store: _Store) -> None:
    store.journal(False)
    _seed_plan_tables(store.path)
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    plan_requests.record_refusal(PLAN_B, "backup")
    database_client.init_db()

    rec_a, rec_b = _records(store.path)
    assert rec_a[1:] == ("plan_approval", PLAN_A, T1, T2, "approved", "approve", None)
    assert rec_b[1:] == ("plan_approval", PLAN_B, T1, T2, "approved", "approve", None)
    assert _events(store.path) == []


def test_journal_off_record_write_never_touches_cao_events(store: _Store) -> None:
    """With the journal off the refusal runs no statement against ``cao_events``, not even DDL."""
    store.journal(False)
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        conn.execute(_APPROVAL_DDL)
        conn.execute(_REQUEST_DDL)
        conn.execute("INSERT INTO workflow_plan_approval VALUES (?, ?, ?)", (PLAN_B, T1, "os"))
    statements: List[str] = []
    real_connect = sqlite3.connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(plan_requests.sqlite3, "connect", traced)
        plan_requests.record_refusal(PLAN_A, "deploy")
        plan_requests.record_refusal(PLAN_B, "backup")

    assert statements, "trace captured nothing"
    assert not [s for s in statements if "cao_events" in s]
    with closing_transaction(real_connect(str(store.path))) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "cao_events" not in tables
    assert [r[2] for r in _records(store.path)] == [PLAN_A]


# ---------------------------------------------------------------------------
# Pruning, vocabulary, existing databases
# ---------------------------------------------------------------------------


def test_pruning_the_journal_leaves_the_table_alone(store: _Store) -> None:
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    plan_requests.record_refusal(PLAN_B, "backup")
    before = _records(store.path)
    assert len(_events(store.path)) == 3

    deleted = event_store.sweep(retention_days=36500, retention_max_rows=1)

    assert deleted >= 2
    assert len(_events(store.path)) <= 1
    assert _records(store.path) == before
    with closing_transaction(sqlite3.connect(str(store.path))) as conn:
        assert [r.subject_id for r in needs_you_record.open_plan_records(conn)] == [PLAN_B]


def test_event_vocabulary_matches_the_documentation() -> None:
    from cli_agent_orchestrator.models import event_store as models

    opened = models.CORE_KINDS["needs_you.opened"]
    closed = models.CORE_KINDS["needs_you.closed"]
    assert set(opened.model_fields) == {"kind", "item_id", "raised_at", "source"}
    assert set(closed.model_fields) == {"kind", "item_id", "closed_at", "outcome", "closed_via"}
    assert "needs_you" in models.RESERVED_NAMESPACES
    good = {"kind": "plan_approval", "item_id": PLAN_A, "raised_at": T1, "source": "refusal"}
    assert models.validate_payload("needs_you.opened", good) == good
    for extra in ({"prompt": "x"}, {"workflow_name": "deploy"}, {"answer": "y"}):
        with pytest.raises(ValueError):
            models.validate_payload("needs_you.opened", {**good, **extra})
    with pytest.raises(ValueError):
        models.validate_payload("needs_you.opened", {**good, "source": "free text"})

    doc = (Path(__file__).resolve().parents[2] / "docs" / "event-store.md").read_text()
    for name in ("`needs_you.opened`", "`needs_you.closed`", "`subject_type` `needs_you`"):
        assert name in doc
    for field in sorted(set(opened.model_fields) | set(closed.model_fields)):
        assert f"`{field}`" in doc


def test_existing_record_rows_keep_working_after_the_journal_is_turned_on(store: _Store) -> None:
    """A database whose rows were written with no journal: no event is invented for an old open,
    and closing that old row still adds its closed event."""
    store.journal(False)
    database_client.init_db()
    plan_requests.record_refusal(PLAN_A, "deploy")
    [old] = _records(store.path)

    store.journal(True)
    database_client.init_db()
    assert _events(store.path) == []

    store.now = T2
    approval_store.grant(PLAN_A, "os-account")
    database_client.init_db()

    [record] = _records(store.path)
    assert record[0] == old[0] and record[3] == T1 and record[4] == T2
    assert _summary(store.path) == [_closed(old[0], PLAN_A, T2)]
