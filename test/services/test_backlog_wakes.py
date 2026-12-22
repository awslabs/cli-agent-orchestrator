"""Wake activation, settings validation and the wakes component (#1648 slice 3, part 3a-1)."""

import sqlite3

import pytest

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

ON_MCP = {"mcp_enabled": 1}
OFF_MCP = {"mcp_enabled": 0}
BUILT = frozenset({"hook"})


def settings(wake=None, *, attempts=True):
    block: dict = {"enabled": True}
    if attempts:
        block["attempts"] = {"enabled": True}
    if wake is not None:
        block["wake"] = wake
    return {"backlog": block, "tasks": {"enabled": True}}


@pytest.mark.parametrize(
    ("wake", "attempts", "numbers", "built", "mode", "reason"),
    [
        (None, "effective", ON_MCP, BUILT, "off", None),
        ({}, "effective", ON_MCP, BUILT, "off", None),
        ({"mode": "off"}, "effective", ON_MCP, BUILT, "off", None),
        ({"mode": "off", "max_items": 99}, "effective", ON_MCP, BUILT, "off", None),
        ({"mode": "off"}, "read_only", OFF_MCP, frozenset(), "off", None),
        ({"mode": "dry_run"}, "effective", OFF_MCP, frozenset(), "dry_run", None),
        (
            {"mode": "dry_run"},
            "read_only",
            OFF_MCP,
            frozenset(),
            "unavailable",
            "attempts_not_effective",
        ),
        (
            {"mode": "dry_run"},
            "invalid_settings",
            OFF_MCP,
            frozenset(),
            "unavailable",
            "attempts_not_effective",
        ),
        ({"mode": "dry_run"}, "off", OFF_MCP, frozenset(), "unavailable", "attempts_not_effective"),
        ({"mode": "on"}, "read_only", ON_MCP, BUILT, "unavailable", "attempts_not_effective"),
        ({"mode": "on"}, "effective", OFF_MCP, BUILT, "unavailable", "mcp_off"),
        ({"mode": "on"}, "effective", ON_MCP, frozenset(), "unavailable", "no_delivery_path"),
        ({"mode": "on"}, "effective", ON_MCP, BUILT, "on", None),
        ({"mode": "On"}, "effective", ON_MCP, BUILT, "invalid_settings", None),
        ({"mode": "bogus"}, "effective", ON_MCP, BUILT, "invalid_settings", None),
        ({"mode": 1}, "effective", ON_MCP, BUILT, "invalid_settings", None),
        ({"mode": None}, "effective", ON_MCP, BUILT, "invalid_settings", None),
        ({"mode": ["dry_run"]}, "effective", ON_MCP, BUILT, "invalid_settings", None),
        ({"mode": "bogus"}, "off", OFF_MCP, frozenset(), "invalid_settings", None),
        (
            {"mode": "dry_run", "max_items": 0},
            "off",
            OFF_MCP,
            frozenset(),
            "invalid_settings",
            None,
        ),
    ],
)
def test_wakes_mode_follows_the_activation_table(wake, attempts, numbers, built, mode, reason):
    from cli_agent_orchestrator.utils.backlog_mode import wake_reason, wakes_active, wakes_mode

    assert wakes_mode(settings(wake), attempts, numbers, built) == mode
    assert wake_reason(settings(wake), attempts, numbers, built) == reason
    assert wakes_active(mode) is (mode in {"dry_run", "on"})


def test_this_binary_builds_no_delivery_path():
    from cli_agent_orchestrator.utils.backlog_mode import BUILT_PATHS

    assert BUILT_PATHS == frozenset()


@pytest.mark.parametrize(
    ("key", "low", "high", "default"),
    [
        ("max_per_episode", 1, 10, 3),
        ("spacing_seconds", 60, 86_400, 1_800),
        ("min_interval_seconds", 60, 3_600, 300),
        ("max_items", 1, 10, 3),
        ("late_ready_hours", 1, 168, 6),
    ],
)
def test_every_integer_wake_key_is_validated_at_both_edges(key, low, high, default):
    from cli_agent_orchestrator.utils.backlog_mode import wake_numbers, wakes_mode

    assert wake_numbers(settings({"mode": "dry_run"}))[key] == default
    for good in (low, high):
        found = wake_numbers(settings({"mode": "dry_run", key: good}))
        assert found is not None and found[key] == good
        assert wakes_mode(settings({"mode": "dry_run", key: good}), "effective", OFF_MCP) == (
            "dry_run"
        )
    for bad in (low - 1, high + 1, True, float(low), str(low), None):
        assert wake_numbers(settings({"mode": "dry_run", key: bad})) is None
        assert wakes_mode(settings({"mode": "dry_run", key: bad}), "effective", OFF_MCP) == (
            "invalid_settings"
        )


@pytest.mark.parametrize("key", ["message", "needs_you_feed"])
def test_every_boolean_wake_key_is_validated(key):
    from cli_agent_orchestrator.utils.backlog_mode import wake_numbers, wakes_mode

    assert wake_numbers(settings({"mode": "dry_run"}))[key] is False
    for good in (True, False):
        assert wake_numbers(settings({"mode": "dry_run", key: good}))[key] is good
    for bad in ("true", 1, 0, None, {}):
        assert wakes_mode(settings({"mode": "dry_run", key: bad}), "effective", OFF_MCP) == (
            "invalid_settings"
        )


def test_activation_reads_the_wake_settings_from_the_one_settings_read(tmp_path, monkeypatch):
    import json

    from cli_agent_orchestrator.services import settings_service

    file = tmp_path / "settings.json"
    file.write_text(
        json.dumps(settings({"mode": "dry_run", "max_items": 5, "spacing_seconds": 60}))
    )
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", file)
    reads = []
    original = settings_service._load

    def counted():
        reads.append(1)
        return original()

    monkeypatch.setattr(settings_service, "_load", counted)
    _, attempts, numbers = settings_service.get_backlog_activation_settings(True)
    assert reads == [1]
    assert attempts == "effective"
    assert (numbers["wake_mode"], numbers["wake_reason"]) == ("dry_run", None)
    assert numbers["wake_max_items"] == 5 and numbers["wake_spacing_seconds"] == 60
    assert numbers["wake_max_per_episode"] == 3 and numbers["wake_min_interval_seconds"] == 300


# ------------------------------------------------------------------ the wakes component


def _component(database, name="wakes"):
    with closing_transaction(sqlite3.connect(database)) as connection:
        return connection.execute(
            "SELECT version FROM backlog_component_schema WHERE component=?", (name,)
        ).fetchall()


def _names(database):
    with closing_transaction(sqlite3.connect(database)) as connection:
        return {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE name GLOB 'backlog_wake*'"
            )
        }


def _migrated(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    migration.migrate_attempts(database)
    return database


def test_migrate_wakes_is_idempotent_additive_and_records_its_component(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = _migrated(tmp_path)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        before = migration._schema(connection)
    migration.migrate_wakes(database)
    migration.migrate_wakes(database)
    assert _component(database) == [(1,)]
    assert _component(database, "attempts") == [(migration.ATTEMPTS_VERSION,)]
    assert _names(database) == {
        "backlog_wake_episodes",
        "backlog_wakes",
        "backlog_wake_items",
        "backlog_wake_workplace",
        "backlog_wakes_outstanding",
        "backlog_wakes_claim_key",
        "backlog_wakes_pass",
        "backlog_wakes_created",
    }
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        after = migration._schema(connection)
        assert [tuple(row) for row in connection.execute("SELECT version FROM backlog_schema")] == [
            (1,)
        ]
    assert {name: after[name] for name in before} == before


def test_a_2c_binary_accepts_a_database_with_the_wake_tables(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = _migrated(tmp_path)
    migration.migrate_wakes(database)
    # The 2c binary runs these two and nothing else; each checks only its own names.
    migration.migrate(database)
    migration.migrate_attempts(database)
    own = set(migration._expected(migration.ATTEMPTS_DDL))
    assert not own & _names(database)


def test_a_newer_stored_wakes_version_with_matching_objects_is_served_on(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = _migrated(tmp_path)
    migration.migrate_wakes(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE backlog_component_schema SET version=7 WHERE component='wakes'")
        connection.commit()
    migration.migrate_wakes(database)
    assert _component(database) == [(7,)]


def test_a_newer_version_with_a_missing_object_is_refused(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = _migrated(tmp_path)
    migration.migrate_wakes(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE backlog_component_schema SET version=2 WHERE component='wakes'")
        connection.execute("DROP INDEX backlog_wakes_pass")
        connection.commit()
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog wakes schema"):
        migration.migrate_wakes(database)


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE backlog_wakes (workplace TEXT, wake_id TEXT)",
        "CREATE TABLE backlog_wake_workplace (workplace TEXT PRIMARY KEY)",
    ],
)
def test_an_incompatible_wake_object_is_refused_and_kept(tmp_path, statement):
    from cli_agent_orchestrator.services.backlog import migration

    database = _migrated(tmp_path)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(statement)
        connection.commit()
    with pytest.raises(sqlite3.DatabaseError):
        migration.migrate_wakes(database)
    assert _component(database) == []
    with closing_transaction(sqlite3.connect(database)) as connection:
        (sql,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name=?", (statement.split()[2],)
        ).fetchone()
    assert sql == statement


def test_the_ledger_indexes_bind_one_outstanding_row_per_launch(tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database = _migrated(tmp_path)
    migration.migrate_wakes(database)
    insert = """INSERT INTO backlog_wakes (workplace,wake_id,path,status,conductor_launch_id,
                conductor_gate,idempotency_key,refresh_id,created_at,server_instance_id)
                VALUES ('demo',?,?,?,?,'live',?,?,1,'x')"""
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(insert, ("1" * 32, "message", "queued", 5, None, None))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(insert, ("2" * 32, "message", "enqueuing", 5, None, None))
        connection.execute(insert, ("3" * 32, "message", "queued", 6, None, None))
        connection.execute(insert, ("4" * 32, "message", "pasted", 5, None, None))
        connection.execute(insert, ("5" * 32, "stop_hook", "claimed", 5, "k-1", None))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(insert, ("6" * 32, "stop_hook", "claimed", 5, "k-1", None))
        connection.execute(insert, ("7" * 32, "dry_run", "dry_run", None, None, "r-1"))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(insert, ("8" * 32, "dry_run", "dry_run", None, None, "r-1"))
        connection.execute(insert, ("9" * 32, "message", "pasted", 5, None, "r-1"))
        launch = connection.execute(
            "SELECT conductor_launch_id FROM backlog_wakes WHERE wake_id=?", ("1" * 32,)
        ).fetchone()[0]
    assert type(launch) is int
