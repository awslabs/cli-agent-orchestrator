"""SQLite schema, reader, and refresh fence regressions."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def store(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.backlog import migration, refresh

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    monkeypatch.setattr(refresh, "_mirror_enabled", lambda: False)
    engine = refresh.RefreshCoordinator(database)
    engine.register("demo", str(tmp_path))
    return database, engine


@pytest.mark.parametrize("era", ["fresh", "main-era", "1675-era", "partly migrated", "re-enabled"])
def test_migration_only_when_effective(tmp_path, era):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    with closing_transaction(sqlite3.connect(database)) as connection:
        if era == "main-era":
            connection.execute("CREATE TABLE terminals (id TEXT PRIMARY KEY)")
        if era == "1675-era":
            connection.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
        if era == "re-enabled":
            migration.migrate(database)
        if era == "partly migrated":
            connection.execute(migration.DDL[0])
        before = connection.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall()
        migration.activate(database, effective=False)
        assert (
            connection.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall() == before
        )
    migration.activate(database, effective=True)
    migration.activate(database, effective=True)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name='backlog_projection'"
        ).fetchone()
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='backlog_leases'"
            ).fetchone()
            is None
        )


def test_migration_failure_rolls_back(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    monkeypatch.setattr(migration, "DDL", (migration.DDL[0], "CREATE BOGUS"))
    with pytest.raises(sqlite3.Error):
        migration.migrate(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'backlog_%'"
            ).fetchall()
            == []
        )


def enqueue(engine, kind, suffix=None, **fields):
    from cli_agent_orchestrator.services.backlog.models import LOCAL_OPERATOR, parse_intent

    return engine.enqueue(
        "demo", suffix or kind, parse_intent({"kind": kind, **fields}), LOCAL_OPERATOR
    )


def seed(engine):
    enqueue(
        engine,
        "add",
        key="one",
        title="One",
        check={"kind": "artifact_present@1", "path": "artifact"},
    )
    enqueue(engine, "approve", key="one")


def test_history_failure_rolls_back_plan_and_can_retry(store):
    database, engine = store
    seed(engine)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("""CREATE TRIGGER break_history BEFORE INSERT ON backlog_history
            WHEN NEW.kind = 'backlog.item_created'
            BEGIN SELECT RAISE(ABORT, 'test history failure'); END""")
    with pytest.raises(sqlite3.Error):
        engine.refresh("demo")
    with closing_transaction(sqlite3.connect(database)) as connection:
        for table in ("backlog_items", "backlog_request_outcomes", "backlog_projection"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        connection.execute("DROP TRIGGER break_history")
    engine.refresh("demo")
    assert engine.list_items("demo")["items"][0]["state"] == "ready"


def test_reader_exception_yields_unknown(store, monkeypatch):
    from cli_agent_orchestrator.services.backlog import facts

    _, engine = store
    seed(engine)

    def unreadable(*args, **kwargs):
        raise OSError("test source error")

    monkeypatch.setattr(facts, "read_artifact", unreadable)
    engine.refresh("demo")
    item = engine.list_items("demo")["items"][0]
    assert item["state"] == "unknown"
    assert item["check_result"] == "unknown"


def test_manual_and_timed_refresh_do_not_both_commit(store, monkeypatch):
    from cli_agent_orchestrator.services.backlog import facts

    database, engine = store
    seed(engine)
    entered, release = Event(), Event()
    real = facts.read_artifact

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(facts, "read_artifact", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        manual = pool.submit(engine.refresh, "demo")
        try:
            assert entered.wait(5)
            timed = pool.submit(engine.refresh_due)
            assert timed.result(timeout=5) == []
        finally:
            release.set()
        assert manual.result(timeout=5)["refresh_id"]
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM backlog_history WHERE kind = 'backlog.refresh_completed'"
            ).fetchone()[0]
            == 1
        )


def test_changed_inputs_fence_a_plan_under_the_write_lock(store, monkeypatch):
    from cli_agent_orchestrator.services.backlog import facts, refresh

    database, engine = store
    seed(engine)
    entered, release = Event(), Event()
    real = facts.read_artifact

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(facts, "read_artifact", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(engine.refresh, "demo", retries=0)
        try:
            assert entered.wait(5)
            enqueue(engine, "cancel", key="one")
        finally:
            release.set()
        with pytest.raises(refresh.RefreshConflict):
            stale.result(timeout=5)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM backlog_projection").fetchone()[0] == 0
        assert (
            connection.execute("SELECT COUNT(*) FROM backlog_request_outcomes").fetchone()[0] == 0
        )
    engine.refresh("demo")
    assert engine.list_items("demo")["items"][0]["state"] == "cancelled"


def test_defensive_check_validation_and_root_pin_fail_closed(store):
    database, engine = store
    seed(engine)
    engine.refresh("demo")
    with closing_transaction(sqlite3.connect(database)) as connection:
        original_hash = connection.execute("SELECT check_hash FROM backlog_items").fetchone()[0]
        connection.execute("UPDATE backlog_items SET check_hash=?", ("a" * 64,))
    engine.refresh("demo")
    assert engine.list_items("demo")["items"][0]["rule"] == "invalid_check"

    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE backlog_items SET check_hash=?", (original_hash,))
        connection.execute("UPDATE backlog_workplaces SET root_inode=root_inode+1")
    (database.parent / "artifact").write_text("must not complete outside pinned root")
    engine.refresh("demo")
    item = engine.list_items("demo")["items"][0]
    assert (item["state"], item["rule"]) == ("unknown", "source_unavailable")


def test_an_expired_return_does_not_bypass_dependency_hold_or_degraded_source(
    store,
    monkeypatch,
):
    from cli_agent_orchestrator.services.backlog import refresh

    _, engine = store
    clock = [1_000_000]
    monkeypatch.setattr(refresh, "now_ms", lambda: clock[0])
    enqueue(engine, "add", "first", key="prerequisite", title="Prerequisite")
    enqueue(
        engine,
        "add",
        key="one",
        title="One",
        source_key="import",
        check={"kind": "artifact_present@1", "path": "artifact"},
    )
    enqueue(engine, "approve", key="one")
    enqueue(engine, "depend", key="one", dependency_key="prerequisite")
    enqueue(
        engine, "hold", "return", key="one", who="reviewer", on="none", ask="Review", return_days=1
    )
    hold = enqueue(
        engine, "hold", "stay", key="one", who="user", on="none", ask="Hold", return_days=1
    )
    enqueue(
        engine,
        "observe_source",
        "healthy-one",
        source_key="import",
        source_generation=1,
        source_health="healthy",
    )
    engine.refresh("demo")
    clock[0] += 86_400_001
    engine.refresh("demo")
    item_id = engine.list_items("demo", key="one")["items"][0]["item_id"]
    assert engine.show("demo", item_id)["rule"] == "source_unavailable"

    enqueue(
        engine,
        "observe_source",
        "healthy-two",
        source_key="import",
        source_generation=2,
        source_health="healthy",
    )
    engine.refresh("demo")
    assert engine.show("demo", item_id)["rule"] == "dependency_pending"
    enqueue(engine, "undepend", key="one", dependency_key="prerequisite")
    engine.refresh("demo")
    item = engine.show("demo", item_id)
    assert item["rule"] == "active_hold" and item["holds"][0]["overdue"]
    enqueue(engine, "release", key="one", hold_id=hold["request_id"])
    engine.refresh("demo")
    assert engine.show("demo", item_id)["rule"] == "eligible"
    assert engine.show("demo", item_id)["recheck_hold_id"]


def test_incompatible_partial_schema_is_preserved(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "partial.sqlite3"
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE backlog_workplaces (slug TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO backlog_workplaces VALUES ('demo')")
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog schema"):
        migration.migrate(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT * FROM backlog_workplaces").fetchall() == [("demo",)]
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'backlog_*'"
        ).fetchall() == [("backlog_workplaces",)]


@pytest.mark.parametrize(
    "outage_ms,keeps_episode", [(599_999, True), (600_001, False)], ids=["short", "long"]
)
def test_ready_episode_grace_across_source_outage(store, monkeypatch, outage_ms, keeps_episode):
    from cli_agent_orchestrator.services.backlog import refresh

    _, engine = store
    clock = [1_000_000]
    monkeypatch.setattr(refresh, "now_ms", lambda: clock[0])
    enqueue(
        engine,
        "add",
        key="one",
        title="One",
        source_key="snapshot",
        check={"kind": "artifact_present@1", "path": "artifact"},
    )
    enqueue(engine, "approve", key="one")

    def observe(generation, health):
        enqueue(
            engine,
            "observe_source",
            f"snapshot-{generation}",
            source_key="snapshot",
            source_generation=generation,
            source_health=health,
        )
        engine.refresh("demo")
        return engine.list_items("demo")["items"][0]

    initial = observe(1, "healthy")
    assert initial["state"] == "ready"
    assert initial["ready_since"] == clock[0]
    assert initial["episode_id"]

    clock[0] += 1
    suspended = observe(2, "degraded")
    assert suspended["state"] == "unknown"
    assert suspended["ready_since"] == initial["ready_since"]
    assert suspended["episode_id"] == initial["episode_id"]

    clock[0] += outage_ms
    engine.refresh("demo")
    during_outage = engine.list_items("demo")["items"][0]
    assert during_outage["state"] == "unknown"
    recovered = observe(3, "healthy")
    assert recovered["state"] == "ready"
    if keeps_episode:
        assert during_outage["episode_id"] == recovered["episode_id"] == initial["episode_id"]
        assert recovered["ready_since"] == initial["ready_since"]
    else:
        assert during_outage["episode_id"] is None
        assert during_outage["ready_since"] is None
        assert recovered["episode_id"] and recovered["episode_id"] != initial["episode_id"]
        assert recovered["ready_since"] == clock[0]


def test_v1_items_gain_nullable_park_reason_only_when_enabled(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "v1.sqlite3"
    with closing_transaction(sqlite3.connect(database)) as connection:
        for statement in migration.DDL:
            connection.execute(statement)
        connection.execute("INSERT INTO backlog_schema VALUES (1, 1)")
        connection.execute(
            """INSERT INTO backlog_workplaces
               (slug,root,root_device,root_inode,created_by,created_at) VALUES (?,?,?,?,?,?)""",
            ("demo", str(tmp_path), 1, 1, "local-operator", 1),
        )
        connection.execute("""INSERT INTO backlog_items
               (workplace,item_id,item_key,title,priority,weight,created_by,created_at,version)
               VALUES ('demo','item','key','Existing item',0,'light','local-operator',1,1)""")
    migration.activate(database, effective=False)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT version FROM backlog_schema").fetchone() == (1,)
        assert "park_reason" not in {
            row[1] for row in connection.execute("PRAGMA table_info(backlog_items)")
        }
    migration.activate(database, effective=True)
    migration.activate(database, effective=True)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT version FROM backlog_schema").fetchone() == (2,)
        assert connection.execute(
            "SELECT title, park_reason FROM backlog_items WHERE item_key='key'"
        ).fetchone() == ("Existing item", None)
