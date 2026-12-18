"""SQLite schema, reader, and refresh fence regressions."""

import json
import os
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


def test_compatible_partial_schema_is_completed(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "partial.sqlite3"
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(migration.DDL[0])
        connection.execute(migration.DDL[1])
    migration.migrate(database)
    migration.migrate(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name='backlog_projection'"
        ).fetchone()
        assert connection.execute("SELECT version FROM backlog_schema").fetchone() == (1,)
        assert "park_reason" in {
            row[1] for row in connection.execute("PRAGMA table_info(backlog_items)")
        }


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
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(migration.DDL[0])
        connection.execute(migration.DDL[1].replace("park_reason TEXT,", ""))
        connection.execute(
            """INSERT INTO backlog_workplaces
               (slug,root,root_device,root_inode,created_by,created_at)
               VALUES ('demo',?,1,1,'local-operator',1)""",
            (str(tmp_path),),
        )
        connection.execute("""INSERT INTO backlog_items
               (workplace,item_id,item_key,title,priority,weight,created_by,created_at,version)
               VALUES ('demo','item','key','Existing item',0,'light','local-operator',1,1)""")
        before = connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog schema"):
        migration.migrate(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT title FROM backlog_items").fetchall() == [
            ("Existing item",)
        ]
        assert (
            connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
            == before
        )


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


def test_manual_refresh_waits_for_an_in_flight_pass(store, monkeypatch):
    from cli_agent_orchestrator.services.backlog import facts

    _, engine = store
    seed(engine)
    reading, release, waiter_started = Event(), Event(), Event()
    original = facts.read_artifact

    def delayed(*args, **kwargs):
        reading.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def wait_for_pass():
        waiter_started.set()
        return engine.refresh("demo")

    monkeypatch.setattr(facts, "read_artifact", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(engine.refresh, "demo")
        try:
            assert reading.wait(5)
            second = pool.submit(wait_for_pass)
            assert waiter_started.wait(5)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.1)
        finally:
            release.set()
        assert first.result(timeout=5)["refresh_id"] != second.result(timeout=5)["refresh_id"]
    assert not engine._locks


def test_refresh_does_not_allocate_locks_for_missing_workplaces(store):
    from cli_agent_orchestrator.services.backlog.store import NotFound

    _, engine = store
    for slug in ("missing-one", "missing-two"):
        with pytest.raises(NotFound):
            engine.refresh(slug)
    assert not engine._locks


@pytest.mark.parametrize(
    "malformed",
    ['{"ask":"private test prose"', '["private test prose"]', '{"kind":"not-supported"}'],
)
def test_malformed_pending_intent_is_rejected_without_stalling(store, caplog, malformed):
    database, engine = store
    poison = enqueue(engine, "add", "poison-request", key="poison", title="Poisoned item")
    seed(engine)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE backlog_requests SET intent=? WHERE request_id=?",
            (malformed, poison["request_id"]),
        )
    engine.refresh("demo")
    rejected = engine.request("demo", poison["request_id"])
    assert (rejected["status"], rejected["reason"]) == ("rejected", "invalid_intent")
    assert [item["key"] for item in engine.list_items("demo")["items"]] == ["one"]
    engine.refresh("demo")
    assert caplog.text.count("Backlog request rejected: invalid_intent") == 1
    assert "private test prose" not in caplog.text
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert "private test prose" not in str(
            connection.execute("SELECT payload FROM backlog_history").fetchall()
        )


def test_removing_a_hold_before_source_recovery_does_not_restore_the_prior_episode(
    store, monkeypatch
):
    from cli_agent_orchestrator.services.backlog import refresh

    _, engine = store
    clock = [1_000_000]
    monkeypatch.setattr(refresh, "now_ms", lambda: clock[0])
    enqueue(
        engine,
        "add",
        key="one",
        title="One",
        source_key="feed",
        check={"kind": "artifact_present@1", "path": "artifact"},
    )
    enqueue(engine, "approve", key="one")

    def observe(generation, health):
        enqueue(
            engine,
            "observe_source",
            f"generation-{generation}",
            source_key="feed",
            source_generation=generation,
            source_health=health,
        )
        engine.refresh("demo")
        return engine.list_items("demo")["items"][0]

    initial = observe(1, "healthy")
    clock[0] += 1
    assert observe(2, "degraded")["episode_id"] == initial["episode_id"]

    hold = enqueue(engine, "hold", key="one", who="user", on="none", ask="Review")
    engine.refresh("demo")
    assert engine.list_items("demo")["items"][0]["episode_id"] is None
    enqueue(engine, "release", key="one", hold_id=hold["request_id"])
    engine.refresh("demo")

    clock[0] += 1
    recovered = observe(3, "healthy")
    assert recovered["state"] == "ready"
    assert recovered["episode_id"] and recovered["episode_id"] != initial["episode_id"]
    assert recovered["ready_since"] == clock[0]


@pytest.mark.parametrize(
    ("shape", "relative_path", "state", "rule", "result"),
    [
        ("leaf symlink", "artifact", "unknown", "source_unavailable", "unknown"),
        ("directory symlink", "link/artifact", "unknown", "source_unavailable", "unknown"),
        ("fifo", "artifact", "unknown", "source_unavailable", "unknown"),
        ("oversized", "artifact", "unknown", "source_unavailable", "unknown"),
        ("absent", "nonexistent/artifact", "ready", "eligible", "fail"),
    ],
)
def test_artifact_root_classifies_unsafe_and_missing_paths(
    store,
    tmp_path,
    shape,
    relative_path,
    state,
    rule,
    result,
):
    _, engine = store
    if shape == "leaf symlink":
        target = tmp_path / "target"
        target.write_text("proof")
        (tmp_path / "artifact").symlink_to(target)
    elif shape == "directory symlink":
        target = tmp_path / "target"
        target.mkdir()
        (target / "artifact").write_text("proof")
        (tmp_path / "link").symlink_to(target, target_is_directory=True)
    elif shape == "fifo":
        os.mkfifo(tmp_path / "artifact")
    elif shape == "oversized":
        with (tmp_path / "artifact").open("wb") as artifact:
            artifact.truncate(64 * 1024 * 1024 + 1)

    enqueue(
        engine,
        "add",
        key="one",
        title="One",
        check={"kind": "artifact_present@1", "path": relative_path},
    )
    enqueue(engine, "approve", key="one")
    engine.refresh("demo")
    item = engine.list_items("demo")["items"][0]
    assert (item["state"], item["rule"], item["check_result"]) == (state, rule, result)


def test_artifact_symlink_that_escapes_root_is_rejected_at_add(store, tmp_path):
    _, engine = store
    (tmp_path / "artifact").symlink_to(tmp_path.parent / "outside")
    receipt = enqueue(
        engine,
        "add",
        key="one",
        title="One",
        check={"kind": "artifact_present@1", "path": "artifact"},
    )
    engine.refresh("demo")
    rejected = engine.request("demo", receipt["request_id"])
    assert (rejected["status"], rejected["reason"]) == ("rejected", "invalid_check")
    assert engine.list_items("demo")["items"] == []


def test_check_evaluated_is_recorded_only_when_the_check_outcome_changes(
    store, tmp_path, monkeypatch
):
    from cli_agent_orchestrator.services.backlog import facts
    from cli_agent_orchestrator.services.done_checks import canonical_hash

    database, engine = store
    enqueue(
        engine,
        "add",
        key="one",
        title="One",
        check={
            "all": [
                {"kind": "artifact_present@1", "path": "first"},
                {"kind": "artifact_present@1", "path": "second"},
            ]
        },
    )
    enqueue(engine, "approve", key="one")

    def evaluated():
        with closing_transaction(sqlite3.connect(database)) as connection:
            return [row[0] for row in connection.execute("""SELECT event_id FROM backlog_history
                       WHERE kind='backlog.check_evaluated' ORDER BY rowid""")]

    def refreshed():
        engine.refresh("demo")
        item = engine.list_items("demo")["items"][0]
        return engine.show("demo", item["item_id"])

    first = refreshed()
    assert first["check_result"] == "fail"
    assert len(evaluated()) == 1
    assert first["check_event_id"] == evaluated()[0]

    unchanged = refreshed()
    assert evaluated() == [first["check_event_id"]]
    assert unchanged["check_event_id"] == first["check_event_id"]

    # Same result, different leaf counts.
    (tmp_path / "first").write_text("present")
    counted = refreshed()
    assert counted["check_result"] == "fail"
    assert len(evaluated()) == 2
    assert counted["check_event_id"] == evaluated()[1] != first["check_event_id"]
    assert refreshed()["check_event_id"] == counted["check_event_id"]
    assert len(evaluated()) == 2

    # Different result.
    def unreadable(*args, **kwargs):
        raise OSError("test source error")

    monkeypatch.setattr(facts, "read_artifact", unreadable)
    unknown = refreshed()
    assert unknown["check_result"] == "unknown"
    assert len(evaluated()) == 3
    assert unknown["check_event_id"] == evaluated()[2]
    assert refreshed()["check_event_id"] == unknown["check_event_id"]
    assert len(evaluated()) == 3

    # Different check hash with the same result and leaf counts (the frozen row is rewritten).
    check = {
        "all": [
            {"kind": "artifact_present@1", "path": "second"},
            {"kind": "artifact_present@1", "path": "first"},
        ]
    }
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE backlog_items SET check_spec=?, check_hash=?",
            (json.dumps(check, sort_keys=True, separators=(",", ":")), canonical_hash(check)),
        )
    rehashed = refreshed()
    assert rehashed["check_result"] == "unknown"
    assert len(evaluated()) == 4
    assert rehashed["check_event_id"] == evaluated()[3]
