"""Open real release DDL, preserving rows and taking a checked snapshot."""

import json
import re
import sqlite3
import stat
from collections import Counter
from pathlib import Path
from test.fixtures.database_file import use_database_file, use_legacy_schema

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import event_store, settings_service
from cli_agent_orchestrator.services.backlog import history
from cli_agent_orchestrator.services.backlog import migration as backlog_schema
from cli_agent_orchestrator.services.backlog import models, requests
from cli_agent_orchestrator.services.done_checks import canonical_hash
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

SCHEMAS = Path(__file__).resolve().parents[1] / "fixtures/db_schemas"
PRE_FORMAT_RELEASES = (
    "v2.4.1",
    "v2.5.0",
    "v2.5.1",
    "v2.5.2",
    "v2.5.4",
    "v2.5.5",
    "v2.4.1-to-v2.5.5",
    "v2.6.0",
)
RELEASES = (
    *PRE_FORMAT_RELEASES,
    "v2.7.0",
    "v2.7.0-default",
    "v2.4.1-to-v2.7.0",
    "3.0-beta1",
)
UPGRADES_FROM_27 = {"v2.7.0", "v2.7.0-default", "v2.4.1-to-v2.7.0"}
FEATURES_ON = {"v2.7.0", "3.0-beta1"}
TASK_TABLES = {"tasks", "task_events", "task_assignment_acceptances", "task_baselines"}
BACKLOG_MIGRATORS = (
    backlog_schema.migrate,
    backlog_schema.migrate_attempts,
    backlog_schema.migrate_wakes,
)
REQUESTED_AT = "2026-12-25T10:00:00+00:00"
APPROVED_AT = "2026-12-25T11:00:00+00:00"
PLAN_ID = "plan-v2:" + "a" * 64
SOURCE = "github:example/demo"
PRIOR_BACKUP = "/archive/released.v0-to-v1.db"
# In 2.7 the only supported kind is plan_approval. It has no launch, and
# reconciliation leaves closed_by NULL because an approval's OS account is not a person ID.
UNSEEDED_COLUMNS = {("needs_you_record", "launch_id"), ("needs_you_record", "closed_by")}


def seed_approved_plan(connection, *, settled):
    connection.execute(
        "INSERT INTO workflow_plan_request VALUES (?, 'sample-workflow', ?, ?)",
        (PLAN_ID, REQUESTED_AT, REQUESTED_AT),
    )
    connection.execute(
        "INSERT INTO workflow_plan_approval VALUES (?, ?, 'operator')", (PLAN_ID, APPROVED_AT)
    )
    closure = (APPROVED_AT, "approved", "approve") if settled else (None, None, None)
    connection.execute(
        "INSERT INTO needs_you_record "
        "(kind, subject_id, raised_at, closed_at, outcome, closed_via) "
        "VALUES ('plan_approval', ?, ?, ?, ?, ?)",
        (PLAN_ID, REQUESTED_AT, *closure),
    )


def seed_backlog(connection):
    # Foreign keys remain enabled as the shared workplace, items, requests, source
    # and wake are inserted. Keep the component versions at their 2.7.0 values.
    connection.execute(
        """INSERT INTO backlog_workplaces (slug,root,root_device,root_inode,created_by,created_at,refresh_id,computed_at,duration_ms,
            heartbeat_at,tenant_id,owner_id)
           VALUES ('sample','/work/sample',1,2,'operator',100,'refresh-a',119,3,120,'org','owner')"""
    )
    actor = models.Principal("operator", "authenticated", "http")
    check = models.PersonCheck(kind="person_accepted@1", who="operator", ask="Accept draft")
    params = {
        "check": check.model_dump_json(),
        "check_hash": canonical_hash(check.model_dump()),
        "source": SOURCE,
    }
    for key, intent, now in (
        ("approve", models.Approve(kind="approve", group="review"), 102),
        (
            "hold",
            models.HoldIntent(
                kind="hold", key="report", who="reviewer", on="item:draft", ask="Review"
            ),
            103,
        ),
        (
            "timed_hold",
            models.HoldIntent(
                kind="hold", key="draft", who="user", on="none", ask="Review draft", return_days=1
            ),
            103,
        ),
        ("rejected", models.Approve(kind="approve", group="missing"), 104),
        ("attempt", models.Start(item_id="item-b", expected_output_sha256="b" * 64), 104),
        (
            "bind",
            models.BindConductor(terminal_id="face0001", launch_id=1, selector="terminal_id"),
            105,
        ),
    ):
        request_id = requests.request_id_for("sample", key)
        requests.record_request(connection, "sample", request_id, intent, actor, now)
        params[key] = request_id

    params["external_attempt"] = requests.request_id_for("sample", "external")
    requests.record_request(
        connection,
        "sample",
        params["external_attempt"],
        models.ObserveAttempt(
            kind="observe_attempt",
            key="report",
            source_key=SOURCE,
            external_ref="pr:12",
            source_generation=1,
            observation="closed",
        ),
        actor,
        110,
    )
    params["hold_ids"] = json.dumps([params["hold"]])

    for statement in (
        """INSERT INTO backlog_items
           (workplace,item_id,item_key,title,group_name,priority,weight,created_by,created_at,
            version,check_spec,check_hash,approved_at,approved_by,approval_trust,source_key,
            tenant_id,owner_id,park_reason)
           VALUES ('sample','item-a','report','Write the report','review',2,'light','operator',
                   101,2,:check,:check_hash,102,'operator','authenticated',:source,'org','owner','paused'),
                  ('sample','item-b','draft','Finish the draft','review',1,'light','operator',
                   101,2,:check,:check_hash,102,'operator','authenticated',NULL,NULL,NULL,NULL),
                  ('sample','item-c','outline','Outline the report','review',0,'light','operator',
                   101,2,:check,:check_hash,102,'operator','authenticated',NULL,NULL,NULL,NULL),
                  ('sample','item-d','references','Check references','review',0,'light','operator',
                   101,2,:check,:check_hash,102,'operator','authenticated',NULL,NULL,NULL,NULL)""",
        """INSERT INTO backlog_request_outcomes (workplace,request_id,status,item_id,applied_at,reason)
           VALUES ('sample',:approve,'applied',NULL,102,NULL), ('sample',:hold,'applied','item-a',103,NULL),
                  ('sample',:timed_hold,'applied','item-b',103,NULL),
                  ('sample',:attempt,'applied','item-b',104,NULL), ('sample',:bind,'applied',NULL,105,NULL),
                  ('sample',:external_attempt,'applied','item-a',110,NULL),
                  ('sample',:rejected,'rejected',NULL,104,'group_empty')""",
        """INSERT INTO backlog_group_approvals (workplace,group_name,request_id,approved_at,actor,trust)
           VALUES ('sample','review',:approve,102,'operator','authenticated')""",
        """INSERT INTO backlog_dependencies (workplace,item_id,prerequisite_id)
           VALUES ('sample','item-a','item-b')""",
        """INSERT INTO backlog_holds
           (workplace,hold_id,item_id,who,ask,referenced_item_id,created_by,created_at,returns_at,closed_at)
           VALUES ('sample',:hold,'item-a','reviewer','Review','item-b','operator',103,NULL,NULL),
                  ('sample',:timed_hold,'item-b','user','Review draft',NULL,'operator',103,86400103,116)""",
        """INSERT INTO backlog_sources (workplace,source_key,generation,health,observed_at)
           VALUES ('sample',:source,1,'healthy',110)""",
        """INSERT INTO backlog_github_facts
           (workplace,source_key,facts_generation,confirmed_generation,facts)
           VALUES ('sample',:source,1,1,'{"prs":[],"issues":[]}')""",
        """INSERT INTO backlog_acceptances (workplace,item_id,check_hash,who,channel,trust,accepted_at)
           VALUES ('sample','item-b',:check_hash,'operator','http','authenticated',108)""",
        """INSERT INTO backlog_projection
           (workplace,item_id,state,rule,priority,dependency_ids,hold_ids,computed_at,
            ready_since,episode_id,suspended_at,done_at,cancelled_at,check_result,check_event_id,recheck_hold_id)
           VALUES ('sample','item-a','waiting','parked',2,'["item-b"]',:hold_ids,120,
                   102,'episode-a',103,NULL,NULL,NULL,NULL,NULL),
                  ('sample','item-b','ready','eligible',1,'[]','[]',120,
                   116,'episode-b',NULL,NULL,NULL,NULL,NULL,:timed_hold),
                  ('sample','item-c','cancelled','cancelled',0,'[]','[]',120,
                   NULL,NULL,NULL,NULL,112,NULL,NULL,NULL),
                  ('sample','item-d','done','check_passed',0,'[]','[]',120,
                   NULL,NULL,NULL,115,NULL,'pass','check-event-a',NULL)""",
        "INSERT INTO backlog_schema (id,version) VALUES (1,1)",
        "INSERT INTO backlog_component_schema (component,version) VALUES ('attempts',2),('wakes',1)",
        """INSERT INTO backlog_attempts
           (workplace,attempt_id,item_id,request_id,kind,status,opened_by,weight,actor,trust,
            task_id,opened_at,reserved_until,version,task_check_hash,assignment_id,assigned_at,
            worker_launch_id,verified_launch,conductor_launch_id,source_key,external_ref,source_generation,
            activated_at,observed_at,expires_at,closed_at,status_reason,close_reason,
            ready_since_at_open,episode_id_at_open)
           VALUES ('sample','attempt-a','item-b',:attempt,'task','closed','start','light','operator',
                   'authenticated','seed-1-tasks-id',104,130,2,:check_hash,'assignment-a',106,
                   2,1,1,NULL,NULL,NULL,107,NULL,NULL,114,'task_held','task_held',102,'episode-b'),
                  ('sample','attempt-b','item-a',:external_attempt,'external','closed','external','light','operator',
                   'authenticated',NULL,106,NULL,2,NULL,NULL,NULL,
                   NULL,0,NULL,:source,'pr:12',1,106,110,132,110,NULL,'external_closed',102,'episode-a')""",
        """INSERT INTO backlog_conductors
           (workplace,launch_id,terminal_id,request_id,bound_at,bound_by,trust,observed,observed_at,version)
           VALUES ('sample',1,'face0001',:bind,105,'operator','authenticated','live',110,1)""",
        """INSERT INTO backlog_wake_episodes
           (workplace,item_id,episode_id,ready_since,wake_count,last_wake_at,last_path,dry_run_count,
            dry_run_last_at,late_at,late_reason,dry_run_late_at,dry_run_late_reason,closed_at)
           VALUES ('sample','item-a','episode-a',102,1,106,'message',1,103,
                   112,'woken_not_started',104,'ready_too_long',114)""",
        """INSERT INTO backlog_wakes
           (workplace,wake_id,path,status,conductor_gate,created_at,server_instance_id,version,
            conductor_launch_id,conductor_terminal_id,idempotency_key,refresh_id,inbox_id,delivered_seen_at,outcome_at)
           VALUES ('sample','wake-a','dry_run','dry_run','unbound',103,'server-a',0,
                   NULL,NULL,NULL,'refresh-dry',NULL,NULL,NULL),
                  ('sample','wake-b','message','pasted','live',106,'server-a',2,
                   1,'face0001','wake-key','refresh-a',1,107,107)""",
        """INSERT INTO backlog_wake_items (workplace,wake_id,item_id,episode_id,position,weight,prior_last_wake_at)
           VALUES ('sample','wake-a','item-a','episode-a',1,'light',NULL),
                  ('sample','wake-b','item-a','episode-a',1,'light',103)""",
        """INSERT INTO backlog_wake_workplace
           (workplace,dry_run_last_wake_at,unbound_since,last_real_wake_at,last_real_wake_launch_id,
            last_skip_reason,last_change_at)
           VALUES ('sample',103,118,106,1,'conductor_unbound',120)""",
    ):
        connection.execute(statement, params)
    history.record(
        connection,
        "sample",
        101,
        "item_created",
        mirror=False,
        item_id="item-a",
        actor=actor,
        item_version=1,
    )


def table_names(connection):
    return {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def columns(connection, table):
    return connection.execute(f'PRAGMA table_info("{table}")').fetchall()


def seed_value(table, name, declared_type, number):
    if name == "related_keys":
        # The named note does not exist, so startup has no link to backfill.
        return "missing-memory" if number == 1 else ""
    if name in {"attributes_json", "inputs_json", "payload", "correlation", "facts"}:
        return "{}"
    if name in {"depends_on", "evidence"}:
        return "[]"
    if (table, name) in {("launch_records", "terminal_id"), ("terminals", "id")}:
        return f"face{number:04d}"
    if (table, name) == ("task_events", "kind"):
        return "task.created"
    if (table, name) == ("task_assignment_acceptances", "channel"):
        return "cli"
    if (table, name) == ("task_assignment_acceptances", "trust"):
        return "advisory"
    if table.startswith("task_") and name == "task_id":
        return f"seed-{number}-tasks-id"
    if table == "tasks" and name == "state":
        return "ready"
    if "FLOAT" in declared_type or "REAL" in declared_type:
        return 0.5
    if "BOOL" in declared_type:
        return number % 2
    if "INT" in declared_type:
        return number
    if "DATE" in declared_type or name.endswith("_at"):
        return REQUESTED_AT if number == 1 else APPROVED_AT
    if declared_type == "JSON":
        return "{}"
    return f"seed-{number}-{table}-{name}"


def seed_all_tables(connection):
    tables = table_names(connection)
    seeded_separately = set()
    if "backlog_schema" in tables:
        seed_backlog(connection)
        seeded_separately.update(table for table in tables if table.startswith("backlog_"))
    if "needs_you_record" in tables:
        seed_approved_plan(connection, settled=True)
        seeded_separately.update(
            {"needs_you_record", "workflow_plan_request", "workflow_plan_approval"}
        )
    if "memory_mentions" in tables:
        connection.execute(
            "INSERT INTO memory_mentions VALUES "
            "('global','','seed-1-memory_metadata-key','repo:sample','tag','active'), "
            "('project','seed-2-memory_metadata-scope_id','seed-2-memory_metadata-key',"
            "'repo:sample','tag','active')"
        )
        seeded_separately.add("memory_mentions")
    if "cao_events" in tables:
        connection.execute(
            "INSERT INTO cao_events "
            "(id,ts,kind,kind_version,subject_type,subject_id,payload,actor_type,actor_id,"
            "correlation_id,traceparent,tenant_id,owner_id) "
            "VALUES ('sample-event',?,'terminal.ended',1,'terminal','face0001','{}',"
            "'terminal','face0002','sample-correlation',?,'org','owner')",
            (APPROVED_AT, "00-" + "a" * 32 + "-" + "b" * 16 + "-01"),
        )
        seeded_separately.add("cao_events")
    if "cao_schema_migrations" in tables:
        connection.execute(
            # An applied record can retain its backup path after the operator archives the file.
            "INSERT INTO cao_schema_migrations VALUES (1,'baseline_2_5','applied','2.7.0',?,?,?)",
            (REQUESTED_AT, APPROVED_AT, PRIOR_BACKUP),
        )
        seeded_separately.add("cao_schema_migrations")

    for table in sorted(tables - seeded_separately):
        writable = [
            (row[1], row[2].upper())
            for row in columns(connection, table)
            if not (row[1] == "id" and "INT" in row[2].upper())
        ]
        names = ", ".join(f'"{name}"' for name, _ in writable)
        markers = ", ".join("?" for _ in writable)
        connection.executemany(
            f'INSERT INTO "{table}" ({names}) VALUES ({markers})',
            (
                [seed_value(table, name, kind, number) for name, kind in writable]
                for number in (1, 2)
            ),
        )
    seeded = snapshot(connection, tables)
    empty_columns = {
        (table, name)
        for table, (names, rows) in seeded.items()
        for index, name in enumerate(names)
        if all(row[index] in (None, "") for row in rows)
    }
    assert empty_columns == {pair for pair in UNSEEDED_COLUMNS if pair[0] in tables}
    return seeded


def table_rows(connection, table, names):
    selected = ", ".join(f'"{name}"' for name in names)
    return Counter(connection.execute(f'SELECT {selected} FROM "{table}"'))


def snapshot(connection, tables):
    snapshots = {}
    for table in sorted(tables):
        names = [row[1] for row in columns(connection, table)]
        rows = table_rows(connection, table, names)
        assert rows, f"{table} was not seeded"
        snapshots[table] = (names, rows)
    return snapshots


def foreign_keys(connection, tables):
    return {
        table: connection.execute(f'PRAGMA foreign_key_list("{table}")').fetchall()
        for table in tables
    }


def assert_seeded(connection, snapshots):
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    for table, (names, rows) in snapshots.items():
        assert table_rows(connection, table, names) == rows, table


def with_emptied_workflow_index(snapshots):
    # The upgrade drops the old cache. A later listing can rebuild it from the specs.
    names, _ = snapshots["workflow_index"]
    assert "format_version" not in names
    return {**snapshots, "workflow_index": (names, Counter())}


def schema(connection):
    return connection.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()


def schema_objects(connection):
    return {(kind, name): sql for kind, name, sql in schema(connection)}


def expected_upgraded_schema(release, schema_before):
    # The generated beta fixture is the schema of a fresh installation.
    with closing_transaction(sqlite3.connect(":memory:")) as fresh:
        fresh.executescript((SCHEMAS / "3.0-beta1.sql").read_text())
        expected = schema_objects(fresh)
        if release not in FEATURES_ON:
            for kind, name, table in fresh.execute(
                "SELECT type, name, tbl_name FROM sqlite_master"
            ):
                if optional_tables({table}):
                    expected.pop((kind, name), None)

    if release != "3.0-beta1":
        # A fresh install never needs the table that journals pre-upgrade backups.
        expected["table", "cao_schema_migration_backups"] = (
            "CREATE TABLE cao_schema_migration_backups ("
            "target_version INTEGER PRIMARY KEY, from_version INTEGER NOT NULL, "
            "backup_path TEXT NOT NULL, change_counter INTEGER)"
        )
    if release == "v2.4.1-to-v2.7.0":
        # The chained home has historical SQL spelling and column order.
        # Keep the fresh object set and preserve the DDL the chain actually wrote.
        expected.update({key: schema_before[key] for key in expected.keys() & schema_before.keys()})
    if release in UPGRADES_FROM_27:
        # Fresh beta declares runner_id VARCHAR inline. Upgrading appends TEXT,
        # which has the same SQLite affinity and leaves the rest of the table intact.
        key = ("table", "terminals")
        with closing_transaction(sqlite3.connect(":memory:")) as terminals:
            terminals.execute(schema_before[key])
            terminals.execute("ALTER TABLE terminals ADD COLUMN runner_id TEXT")
            expected[key] = schema_objects(terminals)[key]
    return expected


def sqlite_affinity(declared_type):
    kind = declared_type.upper()
    if "INT" in kind:
        return "INTEGER"
    if any(part in kind for part in ("CHAR", "CLOB", "TEXT")):
        return "TEXT"
    if not kind or "BLOB" in kind:
        return "BLOB"
    if any(part in kind for part in ("REAL", "FLOA", "DOUB")):
        return "REAL"
    return "NUMERIC"


def legacy_table_layout(connection, table):
    layout = {}
    for _, name, declared_type, required, default, primary_key, hidden in connection.execute(
        f'PRAGMA table_xinfo("{table}")'
    ):
        affinity = sqlite_affinity(declared_type)
        # The old ALTERs and the fresh ORM DDL spell these integer defaults differently.
        if (table, name) in {
            ("inbox", "is_system_notice"),
            ("inbox", "delivery_attempts"),
            ("memory_metadata", "access_count"),
            ("delegation_edges", "receipt_after_id"),
        } and default == "'0'":
            default = "0"
        # Early terminal ALTERs used INTEGER for these two 0/1 flags.
        if (
            table == "terminals"
            and name in {"deferred_init_external_owner", "deferred_init_runtime_reclaimed"}
            and declared_type.upper() in {"BOOLEAN", "INTEGER"}
        ):
            affinity = "BOOLEAN"
        layout[name] = (affinity, required, default, primary_key, hidden)
    return layout


def index_layout(connection, table):
    layouts = Counter()
    for _, name, unique, origin, partial in connection.execute(f'PRAGMA index_list("{table}")'):
        # SQLite chooses names for implicit indexes. Compare their purpose and columns.
        columns = tuple(
            (column, descending, collation, key)
            for _, _, column, descending, collation, key in connection.execute(
                f'PRAGMA index_xinfo("{name}")'
            )
        )
        predicate = ""
        if partial:
            (sql,) = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name=?", (name,)
            ).fetchone()
            predicate = " ".join(re.split(r"\bWHERE\b", sql, maxsplit=1, flags=re.I)[1].split())
        layouts[(name if origin == "c" else origin, unique, columns, predicate)] += 1
    return layouts


def assert_live_schema(connection, release, schema_before):
    expected = expected_upgraded_schema(release, schema_before)
    actual = schema_objects(connection)
    assert actual.keys() == expected.keys()
    if release not in PRE_FORMAT_RELEASES:
        assert actual == expected
        return
    # Older releases have equivalent definitions with different column order and
    # SQL spelling. Check their complete column and index layout against fresh DDL.
    # This comparison does not detect lost CHECK constraints or AUTOINCREMENT.
    with closing_transaction(sqlite3.connect(":memory:")) as reference:
        for key in sorted(expected, key=lambda key: key[0] != "table"):
            reference.execute(expected[key])
        for kind, name in expected:
            if kind == "table":
                assert legacy_table_layout(connection, name) == legacy_table_layout(
                    reference, name
                ), name
                assert index_layout(connection, name) == index_layout(reference, name), name
            elif kind != "index":
                assert actual[kind, name] == expected[kind, name]


def sequences(connection):
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
        return dict(connection.execute("SELECT name, seq FROM sqlite_sequence"))
    return {}


def assert_preserved_sequences(connection, expected):
    found = sequences(connection)
    assert {table: found.get(table) for table in expected} == expected


@pytest.fixture
def release_db(tmp_path, monkeypatch):
    use_legacy_schema(monkeypatch)
    path = tmp_path / "released.db"
    engine = use_database_file(monkeypatch, path)
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", tmp_path / "settings.json")
    try:
        yield path
    finally:
        engine.dispose()


def optional_tables(tables):
    return {table for table in tables if table.startswith("backlog_") or table == "memory_mentions"}


@pytest.mark.parametrize("release", RELEASES)
def test_released_schema_converges_with_snapshot(release, release_db):
    backups = release_db.parent / "backups"
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        connection.executescript((SCHEMAS / f"{release}.sql").read_text())
        connection.execute("PRAGMA foreign_keys = ON")
        tables = table_names(connection)
        if release in FEATURES_ON:
            assert "memory_mentions" in tables
            assert sum(table.startswith("backlog_") for table in tables) == 20
        else:
            assert optional_tables(tables) == set()
        if release in UPGRADES_FROM_27 or release == "3.0-beta1":
            assert TASK_TABLES <= tables
        snapshots = seed_all_tables(connection)
        keys = foreign_keys(connection, tables)
        schema_before = schema_objects(connection)
        sequence_before = sequences(connection)
        # Counters can be ahead of the largest surviving row after deletions.
        if sequence_before:
            connection.execute("UPDATE sqlite_sequence SET seq = seq + 10")
            sequence_before = sequences(connection)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    expected = (
        with_emptied_workflow_index(snapshots) if release in PRE_FORMAT_RELEASES else snapshots
    )

    if release in FEATURES_ON:
        settings_service.SETTINGS_FILE.write_text(
            json.dumps({"memory": {"entities": {"enabled": True}}}),
            encoding="utf-8",
        )
    database.init_db()
    if release in FEATURES_ON:
        for migrate in BACKLOG_MIGRATORS:
            migrate(release_db)
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        assert_seeded(connection, expected)
        assert foreign_keys(connection, tables) == keys
        assert_preserved_sequences(connection, sequence_before)
        assert_live_schema(connection, release, schema_before)
        version, backup = connection.execute(
            "SELECT version, backup_path FROM cao_schema_migrations WHERE state='applied'"
        ).fetchone()
        assert version == 1

    if release == "3.0-beta1":
        assert backup == PRIOR_BACKUP
        expected_backups = []
    else:
        with closing_transaction(sqlite3.connect(backup)) as copy:
            assert copy.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert_seeded(copy, snapshots)
            assert schema_objects(copy) == schema_before
            assert sequences(copy) == sequence_before
        assert stat.S_IMODE(backups.stat().st_mode) == 0o700
        assert stat.S_IMODE(Path(backup).stat().st_mode) == 0o600
        expected_backups = [Path(backup)]

    assert list(backups.glob("*.db")) == expected_backups
    database.init_db()
    assert list(backups.glob("*.db")) == expected_backups
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        assert_seeded(connection, expected)
        assert_preserved_sequences(connection, sequence_before)


def test_upgrade_reconciles_approved_plan_exactly_as_2_7_startup_does(release_db):
    related_tables = {"workflow_plan_request", "workflow_plan_approval", "needs_you_record"}
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        connection.executescript((SCHEMAS / "v2.7.0-default.sql").read_text())
        seed_approved_plan(connection, settled=False)
        pending_plan = "plan-v2:" + "b" * 64
        connection.execute(
            "INSERT INTO workflow_plan_request VALUES (?, 'pending-workflow', ?, ?)",
            (pending_plan, REQUESTED_AT, REQUESTED_AT),
        )
        connection.execute(
            "INSERT INTO needs_you_record (kind, subject_id, raised_at) VALUES ('plan_approval', ?, ?)",
            (pending_plan, REQUESTED_AT),
        )
        before = snapshot(connection, related_tables)

    database.init_db()

    # A 2.7.0 restart closes the existing record using the persisted approval time.
    expected = dict(before)
    names, rows = before["needs_you_record"]
    approved_before = (1, "plan_approval", PLAN_ID, None, REQUESTED_AT, None, None, None, None)
    approved_after = (
        1,
        "plan_approval",
        PLAN_ID,
        None,
        REQUESTED_AT,
        APPROVED_AT,
        "approved",
        "approve",
        None,
    )
    expected["needs_you_record"] = (
        names,
        rows - Counter([approved_before]) + Counter([approved_after]),
    )
    with closing_transaction(sqlite3.connect(release_db)) as connection:
        assert_seeded(connection, expected)
        (backup,) = connection.execute("SELECT backup_path FROM cao_schema_migrations").fetchone()
    with closing_transaction(sqlite3.connect(backup)) as copy:
        assert_seeded(copy, before)
