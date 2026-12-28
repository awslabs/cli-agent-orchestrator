"""Attempt schema, activation rule and component-version steps (#1648 slice 2a)."""

import sqlite3
from uuid import uuid4

import pytest
from pydantic import ValidationError

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


def _v1_schema(database):
    from cli_agent_orchestrator.services.backlog import migration

    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        actual = migration._schema(connection)
    with closing_transaction(sqlite3.connect(":memory:")) as expected:
        for statement in migration.DDL:
            expected.execute(statement)
        expected.row_factory = sqlite3.Row
        names = set(migration._schema(expected))
    return {name: sql for name, sql in actual.items() if name in names}


def _component(database):
    with closing_transaction(sqlite3.connect(database)) as connection:
        return connection.execute(
            "SELECT version FROM backlog_component_schema WHERE component='attempts'"
        ).fetchall()


@pytest.mark.parametrize(
    ("settings", "local", "mode"),
    [
        ({}, True, "off"),
        ({"backlog": {"enabled": True}, "tasks": {"enabled": True}}, True, "off"),
        ({"backlog": {"enabled": True, "attempts": {"enabled": True}}}, True, "off"),
        (
            {
                "backlog": {"enabled": True, "attempts": {"enabled": "true"}},
                "tasks": {"enabled": True},
            },
            True,
            "off",
        ),
        (
            {
                "backlog": {"enabled": True, "attempts": {"enabled": True}},
                "tasks": {"enabled": True},
            },
            True,
            "effective",
        ),
        (
            {
                "backlog": {"enabled": True, "attempts": {"enabled": True}},
                "tasks": {"enabled": True},
            },
            False,
            "read_only",
        ),
        (
            {
                "backlog": {
                    "enabled": True,
                    "attempts": {"enabled": True, "external_ttl_seconds": 59},
                },
                "tasks": {"enabled": True},
            },
            False,
            "invalid_settings",
        ),
        (
            {
                "backlog": {
                    "enabled": True,
                    "attempts": {"enabled": True, "external_ttl_seconds": 86400},
                },
                "tasks": {"enabled": True},
            },
            True,
            "effective",
        ),
    ],
)
def test_attempts_mode_and_the_one_activation_predicate(settings, local, mode):
    from cli_agent_orchestrator.utils.backlog_mode import attempts_active, attempts_mode

    assert attempts_mode(settings, local) == mode
    assert attempts_active(mode) is (mode in {"effective", "read_only"})


def test_invalid_settings_is_not_active():
    from cli_agent_orchestrator.utils.backlog_mode import attempts_active

    assert attempts_active("invalid_settings") is False
    assert attempts_active("off") is False


def test_migrate_attempts_is_additive_and_records_its_component(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    before = _v1_schema(database)
    migration.migrate_attempts(database)
    migration.migrate_attempts(database)
    assert _v1_schema(database) == before
    assert _component(database) == [(2,)]
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT version FROM backlog_schema").fetchall() == [(1,)]
    # A slice 1 binary still accepts the database: it ignores names it does not expect.
    migration.migrate(database)


def _seed_item(connection, item_id="item-1", request_id="r" * 64):
    connection.execute(
        """INSERT INTO backlog_workplaces (slug,root,root_device,root_inode,created_by,created_at)
           VALUES ('demo','/tmp',1,1,'local-operator',1)"""
    )
    connection.execute(
        """INSERT INTO backlog_items (workplace,item_id,item_key,title,priority,weight,created_by,
           created_at,version) VALUES ('demo',?,'one','One',0,'light','local-operator',1,1)""",
        (item_id,),
    )
    for suffix in ("1", "2"):
        connection.execute(
            """INSERT INTO backlog_requests
               (workplace,request_id,fingerprint,actor,trust,channel,intent,received_at)
               VALUES ('demo',?,'f','local-operator','advisory','http','{}',1)""",
            (request_id[:-1] + suffix,),
        )


def _attempt(connection, request_id, status="active", closed_at=None, ref="w"):
    connection.execute(
        """INSERT INTO backlog_attempts
           (workplace,attempt_id,item_id,request_id,kind,status,opened_by,weight,actor,trust,
            source_key,external_ref,source_generation,opened_at,closed_at,version)
           VALUES ('demo',?,'item-1',?,'external',?,'external','light','local-operator','advisory',
                   'feed',?,1,1,?,1)""",
        (request_id, request_id, status, ref, closed_at),
    )


def test_one_live_attempt_per_item_and_closed_matches_closed_at(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    migration.migrate_attempts(database)
    first, second = "r" * 63 + "1", "r" * 63 + "2"
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        _seed_item(connection)
        _attempt(connection, first)
        with pytest.raises(sqlite3.IntegrityError):
            _attempt(connection, second, ref="other")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE backlog_attempts SET status='closed' WHERE attempt_id=?", (first,)
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE backlog_attempts SET closed_at=5 WHERE attempt_id=?", (first,)
            )
        connection.execute(
            "UPDATE backlog_attempts SET status='closed', closed_at=5 WHERE attempt_id=?", (first,)
        )
        _attempt(connection, second, ref="other")


def test_compatible_partial_attempt_schema_is_completed(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(migration.ATTEMPTS_DDL[0])
        connection.execute(migration.ATTEMPTS_DDL[1])
        connection.commit()
    migration.migrate_attempts(database)
    assert _component(database) == [(2,)]
    with closing_transaction(sqlite3.connect(database)) as connection:
        indexes = {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='backlog_attempts'"
            )
        }
    assert "backlog_attempts_live_item" in indexes


def test_incompatible_attempt_schema_is_refused_and_preserved(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE backlog_attempts (workplace TEXT, attempt_id TEXT)")
        connection.execute("INSERT INTO backlog_attempts VALUES ('demo', 'kept')")
        connection.commit()
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog attempts schema"):
        migration.migrate_attempts(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT * FROM backlog_attempts").fetchall() == [("demo", "kept")]
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name='backlog_component_schema'"
            ).fetchall()
            == []
        )


def test_failed_attempt_migration_rolls_back(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    monkeypatch.setattr(migration, "ATTEMPTS_DDL", (migration.ATTEMPTS_DDL[0], "CREATE BOGUS"))
    with pytest.raises(sqlite3.Error):
        migration.migrate_attempts(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert (
            connection.execute("""SELECT name FROM sqlite_master
                   WHERE name IN ('backlog_attempts','backlog_component_schema')""").fetchall()
            == []
        )


def test_higher_component_version_checks_own_objects_and_keeps_its_version(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    migration.migrate_attempts(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE backlog_component_schema SET version=3")
        connection.execute("CREATE TABLE backlog_future (workplace TEXT PRIMARY KEY)")
        connection.commit()
    migration.migrate_attempts(database)
    assert _component(database) == [(3,)]
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("DROP INDEX backlog_attempts_live_item")
        connection.commit()
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog attempts schema"):
        migration.migrate_attempts(database)
    assert _component(database) == [(3,)]


def test_first_refresh_after_enabling_attempts_changes_no_projection(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.backlog import migration, refresh
    from cli_agent_orchestrator.services.backlog.models import LOCAL_OPERATOR, parse_intent

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    monkeypatch.setattr(refresh, "_mirror_enabled", lambda: False)
    engine = refresh.RefreshCoordinator(database)
    engine.register("demo", str(tmp_path))
    for key, intent in (
        ("a", {"kind": "add", "key": "one", "title": "One"}),
        ("b", {"kind": "approve", "key": "one"}),
        ("c", {"kind": "add", "key": "two", "title": "Two"}),
    ):
        engine.enqueue("demo", key, parse_intent(intent), LOCAL_OPERATOR)
    engine.refresh("demo")
    with closing_transaction(sqlite3.connect(database)) as connection:
        before = connection.execute(
            "SELECT item_id,state,rule,ready_since,episode_id FROM backlog_projection ORDER BY 1"
        ).fetchall()
        history = connection.execute("SELECT COUNT(*) FROM backlog_history").fetchone()
    migration.migrate_attempts(database)
    active = refresh.RefreshCoordinator(database, refresh.AttemptSettings("effective", 900_000))
    active.refresh("demo")
    with closing_transaction(sqlite3.connect(database)) as connection:
        after = connection.execute(
            "SELECT item_id,state,rule,ready_since,episode_id FROM backlog_projection ORDER BY 1"
        ).fetchall()
        assert connection.execute(
            "SELECT COUNT(*) FROM backlog_history WHERE kind='backlog.state_changed' AND sequence>?",
            history,
        ).fetchone() == (0,)
    assert after == before


@pytest.mark.parametrize(
    "intent",
    [
        {
            "kind": "observe_attempt",
            "key": "one",
            "source_key": "feed",
            "source_generation": 1,
            "external_ref": "w",
            "observation": "open",
        },
        {"kind": "close_attempt", "key": "one", "attempt_id": "a" * 64},
    ],
)
def test_slice_one_parser_still_refuses_slice_two_kinds(intent):
    """Rollback step 2: a slice 1 binary records each pending slice 2 row as invalid_intent."""
    from cli_agent_orchestrator.services.backlog.models import parse_any_intent, parse_intent

    with pytest.raises(ValidationError):
        parse_intent(intent)
    assert parse_any_intent(intent).kind == intent["kind"]


def test_widened_event_model_still_validates_slice_one_payloads():
    from cli_agent_orchestrator.services.backlog.history import BacklogEvent

    slice_one = {
        "history_id": str(uuid4()),
        "previous": "ready",
        "state": "waiting",
        "rule": "active_hold",
        "counts": {"ready": 1, "waiting": 2},
    }
    assert BacklogEvent(**slice_one).model_dump(exclude_none=True) == slice_one
    widened = BacklogEvent(
        history_id=slice_one["history_id"],
        previous="working",
        state="ready",
        counts={
            state: 1
            for state in ("waiting", "unknown", "queued", "ready", "done", "cancelled", "working")
        },
    )
    assert widened.previous == "working"
    with pytest.raises(ValidationError):
        BacklogEvent(history_id=slice_one["history_id"], external_ref_digest="plain-ref")


def test_a_version_one_database_steps_up_to_two_with_the_conductor_table(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    migration.migrate_attempts(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("DROP TABLE backlog_conductors")
        connection.execute("UPDATE backlog_component_schema SET version=1")
        connection.commit()
    before = _v1_schema(database)
    migration.migrate_attempts(database)
    assert _component(database) == [(2,)]
    assert _v1_schema(database) == before
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name='backlog_conductors'"
        ).fetchall() == [("backlog_conductors",)]
