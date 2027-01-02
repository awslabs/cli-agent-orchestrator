"""Rebuilds preserve SQLite data and schema inside the caller's transaction."""

import sqlite3
from contextlib import closing
from test.api.test_lifespan_inbox import _patched_lifespan
from test.clients.test_schema_upgrade_from_releases import SCHEMAS, seed_all_tables, snapshot
from test.fixtures.database_file import use_database_file
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.clients import database, schema_migrations
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.services.backlog import migration as backlog_schema

# Include the task and backlog dependents whose shape may change in the same migration.
REBUILD_TABLES = (
    "session_incarnations",
    "memory_metadata",
    "memory_relationships",
    "project_aliases",
    "flows",
    "idempotency_keys",
    "workflow_plan_approval",
    "workflow_index",
    "workflow_plan_request",
    "needs_you_record",
    "memory_mentions",
    "cao_events",
    "tasks",
    "task_events",
    "task_assignment_acceptances",
    "task_baselines",
)


def catalog(connection, table=None):
    return connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE ? IS NULL OR tbl_name = ? ORDER BY type, name",
        (table, table),
    ).fetchall()


def definition(connection, table):
    sql = next(sql for kind, _, _, sql in catalog(connection, table) if kind == "table")
    return sql[sql.index("(") :]


def sequences(connection):
    if catalog(connection, "sqlite_sequence"):
        return connection.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall()
    return []


@pytest.fixture
def filled_release():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            seed_all_tables(connection)
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        connection.execute("PRAGMA foreign_keys = OFF")
        yield connection


@pytest.fixture
def samples():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript("""
            CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT, value COLLATE NOCASE);
            CREATE INDEX samples_value ON samples (value DESC) WHERE value IS NOT NULL;
            INSERT INTO samples (id, value) VALUES
                (1, 'A'), (2, 'a'), (3, x'61'), (4, 1), (5, 1.0), (6, NULL),
                (7, 'a' || char(0) || 'b'), (8, '1'), (200, 'deleted');
            DELETE FROM samples WHERE id = 200;
        """)
        yield connection


def test_release_tables_with_same_shape(filled_release):
    connection = filled_release
    before = catalog(connection)
    tables = (
        *REBUILD_TABLES,
        *(name for kind, name, _, _ in before if kind == "table" and name.startswith("backlog_")),
    )
    rows = snapshot(connection, tables)
    assert all(counts for _, counts in rows.values())
    counters = sequences(connection)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for table in tables:
            schema_migrations.rebuild_table(connection, table, definition(connection, table), {})
            assert connection.in_transaction
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    # SQLite quotes the renamed table name in CREATE TABLE; compare the definitions separately.
    after = catalog(connection)
    assert [row for row in before if row[0] != "table"] == [
        row for row in after if row[0] != "table"
    ]
    assert {row[1] for row in before} == {row[1] for row in after}
    for kind, name, _, sql in before:
        if kind == "table" and name in tables:
            assert definition(connection, name) == sql[sql.index("(") :]
    assert snapshot(connection, tables) == rows
    assert sequences(connection) == counters


def test_backlog_starts_after_rebuilding_every_checked_table(filled_release, tmp_path):
    path = tmp_path / "backlog.db"
    initializers = (
        backlog_schema.migrate,
        backlog_schema.migrate_attempts,
        backlog_schema.migrate_wakes,
    )
    with closing(sqlite3.connect(path)) as connection:
        filled_release.backup(connection)
        tables = [
            name
            for kind, name, _, _ in catalog(connection)
            if kind == "table" and name.startswith("backlog_")
        ]
        assert len(tables) == 20
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            for table in tables:
                schema_migrations.rebuild_table(
                    connection, table, definition(connection, table), {}
                )
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    for initialize in initializers:
        initialize(path)


def test_backlog_still_refuses_quotes_inside_a_different_definition(tmp_path):
    path = tmp_path / "backlog.db"
    backlog_schema.migrate(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        original = definition(connection, "backlog_workplaces")
        changed = original.replace(
            "input_revision INTEGER NOT NULL DEFAULT 0",
            'input_revision INTEGER NOT NULL DEFAULT "0"',
        )
        assert changed != original
        connection.execute("BEGIN IMMEDIATE")
        schema_migrations.rebuild_table(
            connection, "backlog_workplaces", changed, {}, change_columns={"input_revision"}
        )
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog schema"):
        backlog_schema.migrate(path)


@pytest.mark.parametrize(
    ("table", "ddl", "reason"),
    [
        ("samples", "AS SELECT 1", "expected a parenthesized table definition"),
        ("missing_table", "(id INTEGER)", "table does not exist in main"),
        ("sqlite_sequence", "(name, seq)", "unsupported table object"),
    ],
)
def test_refuses_invalid_definition_or_table(samples, table, ddl, reason):
    before = catalog(samples)
    rows = snapshot(samples, ("samples",))
    counters = sequences(samples)

    with samples:
        samples.execute("BEGIN IMMEDIATE")
        with pytest.raises(schema_migrations.MigrationFailedError, match=rf"{table}.*{reason}"):
            schema_migrations.rebuild_table(samples, table, ddl, {})
        assert samples.in_transaction
        assert catalog(samples) == before
        assert snapshot(samples, ("samples",)) == rows
        assert sequences(samples) == counters


def test_rebuild_works_without_table_list(samples):
    def authorize(action, first, second, schema, origin):
        if first in {"pragma_table_list", "table_list"}:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    ddl = definition(samples, "samples")
    with samples:
        samples.execute("BEGIN")
        samples.set_authorizer(authorize)
        try:
            schema_migrations.rebuild_table(samples, "samples", ddl, {})
        finally:
            samples.set_authorizer(None)


@pytest.mark.parametrize(
    ("owner_ddl", "rule"),
    [
        ("owner TEXT DEFAULT 'first'", "NOT NULL"),
        ("owner TEXT NOT NULL DEFAULT 'second'", "DEFAULT"),
        ("owner TEXT NOT NULL", "DEFAULT"),
        ("owner VARCHAR NOT NULL DEFAULT 'first'", "declared type"),
    ],
)
def test_existing_column_rules_require_explicit_change(owner_ddl, rule):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            "CREATE TABLE names (id TEXT PRIMARY KEY, owner TEXT NOT NULL DEFAULT 'first'); "
            "INSERT INTO names VALUES ('id', 'existing')"
        )
        before = catalog(connection)
        target = f"(id TEXT PRIMARY KEY, {owner_ddl})"
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match=f"names.*{rule}.*owner"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "names", target, {})
        assert catalog(connection) == before
        with connection:
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(
                connection, "names", target, {}, change_columns={"owner"}
            )
            assert connection.execute("SELECT * FROM names").fetchall() == [("id", "existing")]


@pytest.mark.parametrize(
    ("argument", "value", "target"),
    [
        ("change_columns", "owner_id", "(id VARCHAR, owner_id TEXT)"),
        ("change_columns", b"owner_id", "(id VARCHAR, owner_id TEXT)"),
        ("change_foreign_keys", "owner_id", "(id TEXT, owner_id TEXT)"),
        ("change_unique_keys", "owner_id", "(id TEXT, owner_id TEXT)"),
    ],
)
def test_change_collections_reject_bare_strings(argument, value, target):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            "CREATE TABLE names (id TEXT, owner_id TEXT); "
            "INSERT INTO names VALUES ('id', 'owner')"
        )
        before = catalog(connection)
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match=f"names.*{argument}"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "names", target, {}, **{argument: value})
        assert catalog(connection) == before


@pytest.mark.parametrize(
    "foreign_key",
    [
        "",
        ", FOREIGN KEY (scope, parent) REFERENCES parents (scope, id) ON UPDATE CASCADE",
        ", FOREIGN KEY (scope, parent) REFERENCES parents (scope, id) ON DELETE CASCADE",
        ", FOREIGN KEY (scope, parent) REFERENCES parents (id, scope) ON DELETE CASCADE ON UPDATE CASCADE",
    ],
)
def test_existing_foreign_keys_require_explicit_change(foreign_key):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            "CREATE TABLE parents (scope TEXT, id TEXT, PRIMARY KEY (scope, id)); "
            "CREATE TABLE children (scope TEXT, parent TEXT, "
            "FOREIGN KEY (scope, parent) REFERENCES parents (scope, id) ON DELETE CASCADE ON UPDATE CASCADE); "
            "INSERT INTO parents VALUES ('scope', 'id'); "
            "INSERT INTO children VALUES ('scope', 'id')"
        )
        before = catalog(connection)
        target = f"(scope TEXT, parent TEXT{foreign_key})"
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match="children.*foreign key"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "children", target, {})
        assert catalog(connection) == before
        with connection:
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(
                connection, "children", target, {}, change_foreign_keys={("scope", "parent")}
            )
        assert connection.execute("SELECT * FROM children").fetchall() == [("scope", "id")]


def test_primary_key_change_requires_a_replacement_key():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE names (id TEXT PRIMARY KEY)")
        before = catalog(connection)
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match="names.*primary key"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(
                connection, "names", "(id TEXT)", {}, change_primary_key=True
            )
        assert catalog(connection) == before


@pytest.mark.parametrize(
    ("options", "rule"),
    [
        ({"index_changes": {"SAMPLES_VALUE": None}}, "unknown index"),
        ({"change_unique_keys": {("value",)}}, "unknown unique key"),
    ],
)
def test_refuse_unknown_index_and_unique_key_changes(samples, options, rule):
    before = catalog(samples)
    with pytest.raises(schema_migrations.MigrationFailedError, match=f"samples.*{rule}"), samples:
        samples.execute("BEGIN")
        schema_migrations.rebuild_table(
            samples, "samples", definition(samples, "samples"), {}, **options
        )
    assert catalog(samples) == before


@pytest.mark.parametrize(
    ("statement", "kind"),
    [
        ("CREATE TEMP VIEW temp_view AS SELECT value FROM main.samples", "view"),
        (
            "CREATE TEMP TRIGGER temp_trigger AFTER UPDATE ON main.samples BEGIN SELECT 1; END",
            "trigger",
        ),
    ],
)
def test_rebuild_refuses_temporary_views_and_triggers(samples, statement, kind):
    samples.execute(statement)
    before = samples.execute("SELECT * FROM temp.sqlite_master").fetchall()
    with pytest.raises(schema_migrations.MigrationFailedError, match=f"samples.*{kind}"), samples:
        samples.execute("BEGIN")
        schema_migrations.rebuild_table(samples, "samples", definition(samples, "samples"), {})
    assert samples.execute("SELECT * FROM temp.sqlite_master").fetchall() == before


def test_copy_keeps_rowid_order_with_shadowed_rowid():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            "CREATE TABLE items (rowid TEXT, value TEXT); "
            "INSERT INTO items (_rowid_, rowid, value) VALUES "
            "(10, '3', 'first'), (20, '2', 'second'), (30, '1', 'third'); "
            "PRAGMA reverse_unordered_selects = ON"
        )
        with connection:
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "items", "(rowid TEXT, value TEXT)", {})
        assert connection.execute("SELECT value FROM items ORDER BY _rowid_").fetchall() == [
            ("first",),
            ("second",),
            ("third",),
        ]


def test_rebuild_refuses_when_all_rowid_names_are_shadowed():
    ddl = "(rowid TEXT, _rowid_ TEXT, oid TEXT)"
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            f"CREATE TABLE items {ddl}; INSERT INTO items VALUES ('a', 'b', 'c')"
        )
        before = catalog(connection)
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match="items.*rowid aliases"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "items", ddl, {})
        assert catalog(connection) == before
        assert connection.execute("SELECT * FROM items").fetchall() == [("a", "b", "c")]


def test_copy_new_values_and_keep_types_index_and_counter(samples):
    before = samples.execute("SELECT id, typeof(value), value FROM samples ORDER BY id").fetchall()
    statements = []
    with samples:
        samples.execute("BEGIN")
        samples.set_trace_callback(statements.append)
        try:
            schema_migrations.rebuild_table(
                samples,
                "samples",
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, value COLLATE NOCASE, owner TEXT NOT NULL)",
                {"owner": ":owner"},
                parameters={"owner": "some owner's id"},
            )
        finally:
            samples.set_trace_callback(None)
        assert samples.in_transaction
    assert not any(sql.upper().startswith(("BEGIN", "COMMIT", "ROLLBACK")) for sql in statements)
    assert (
        samples.execute("SELECT id, typeof(value), value FROM samples ORDER BY id").fetchall()
        == before
    )
    assert samples.execute("SELECT DISTINCT owner FROM samples").fetchall() == [
        ("some owner's id",)
    ]
    assert samples.execute(
        "SELECT sql FROM sqlite_schema WHERE name = 'samples_value'"
    ).fetchone() == ("CREATE INDEX samples_value ON samples (value DESC) WHERE value IS NOT NULL",)
    assert samples.execute("INSERT INTO samples (owner) VALUES ('later')").lastrowid == 201


@pytest.mark.parametrize("empty", [False, True])
def test_counter_cannot_be_lost(samples, empty):
    if empty:
        with samples:
            samples.execute("DELETE FROM samples")
    with samples:
        samples.execute("BEGIN")
        schema_migrations.rebuild_table(samples, "samples", definition(samples, "samples"), {})
    assert sequences(samples) == [("samples", 200)]
    assert samples.execute("INSERT INTO samples DEFAULT VALUES").lastrowid == 201


def test_autoincrement_is_kept_even_before_first_insert():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE fresh (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match="fresh.*AUTOINCREMENT"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "fresh", "(id INTEGER PRIMARY KEY)", {})


def test_quoted_names_and_autoincrement_in_a_literal():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("""CREATE TABLE "some table" (
            "id, value" TEXT PRIMARY KEY, "a""b" TEXT DEFAULT 'AUTOINCREMENT'
        )""")
        connection.execute("""INSERT INTO "some table" ("id, value") VALUES ('row')""")
        connection.commit()
        with connection:
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(
                connection,
                "some table",
                '("id, value" TEXT PRIMARY KEY, "a""b" TEXT)',
                {},
                change_columns={'a"b'},
            )
        assert connection.execute('SELECT * FROM "some table"').fetchall() == [
            ("row", "AUTOINCREMENT"),
        ]


def test_only_explicit_key_and_index_changes_are_applied():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript("""
            CREATE TABLE names (id TEXT PRIMARY KEY, label TEXT UNIQUE, code TEXT UNIQUE);
            CREATE UNIQUE INDEX names_open ON names (label DESC) WHERE code IS NOT NULL;
            CREATE INDEX names_code ON names (code);
            INSERT INTO names VALUES ('id', 'label', 'code');
        """)
        with connection:
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(
                connection,
                "names",
                "(id TEXT, label TEXT, code TEXT UNIQUE, owner TEXT, "
                "PRIMARY KEY (owner, id), UNIQUE (owner, label))",
                {"owner": "'first'"},
                change_primary_key=True,
                change_unique_keys={("label",)},
                index_changes={
                    "names_open": "CREATE UNIQUE INDEX names_open ON names (owner, label DESC) "
                    "WHERE code IS NOT NULL",
                    "names_code": None,
                    "names_label": "CREATE INDEX names_label ON names (label)",
                },
            )
        connection.execute("INSERT INTO names VALUES ('id', 'label', 'other code', 'second')")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO names VALUES ('id', 'label', 'third code', 'second')")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO names VALUES ('other id', 'other label', 'code', 'third')"
            )
        assert {row[1] for row in catalog(connection, "names") if row[0] == "index" and row[3]} == {
            "names_open",
            "names_label",
        }


@pytest.mark.parametrize(
    ("replacement", "kind"),
    [
        ("(id TEXT, code TEXT UNIQUE, label TEXT UNIQUE COLLATE NOCASE)", "primary key"),
        ("(id TEXT PRIMARY KEY, code TEXT, label TEXT UNIQUE COLLATE NOCASE)", "unique key"),
        ("(id TEXT PRIMARY KEY, code TEXT UNIQUE, label TEXT UNIQUE)", "unique key"),
    ],
)
def test_refuse_unannounced_constraint_changes(replacement, kind):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE names (id TEXT PRIMARY KEY, code TEXT UNIQUE, label TEXT UNIQUE COLLATE NOCASE)"
        )
        before = catalog(connection)
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match=f"names.*{kind}"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "names", replacement, {})
        assert catalog(connection) == before


@pytest.mark.parametrize("fail", [False, True])
def test_backlog_workplace_backfill_and_rebuild(filled_release, fail):
    connection = filled_release
    # The release seeder supplies sample owners. Start this migration with the old unassigned values.
    with connection:
        connection.execute("UPDATE backlog_workplaces SET tenant_id = NULL, owner_id = NULL")
    assert connection.execute("SELECT tenant_id, owner_id FROM backlog_workplaces").fetchall() == [
        (None, None)
    ]
    original = snapshot(connection, ["backlog_workplaces"])
    before = catalog(connection)
    child_references = connection.execute("PRAGMA foreign_key_list(backlog_items)").fetchall()
    assert any(reference[2] == "backlog_workplaces" for reference in child_references)
    # Existing child references still use slug as their stable internal key.
    new_definition = (
        definition(connection, "backlog_workplaces")
        .replace("slug TEXT PRIMARY KEY", "slug TEXT NOT NULL UNIQUE")
        .replace("tenant_id TEXT, owner_id TEXT", "tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL")
        .rstrip()[:-1]
        + ", PRIMARY KEY (tenant_id, owner_id, slug))"
    )
    if fail:
        new_definition = new_definition.replace(
            "tenant_id TEXT NOT NULL", "tenant_id TEXT CHECK (tenant_id IS NULL)"
        )
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE backlog_workplaces SET tenant_id = 'local', owner_id = 'owner'"
            )
            updated = snapshot(connection, ["backlog_workplaces"])
            schema_migrations.rebuild_table(
                connection,
                "backlog_workplaces",
                new_definition,
                {},
                change_primary_key=True,
                change_columns={"slug", "tenant_id", "owner_id"},
            )
            assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    except schema_migrations.MigrationFailedError as error:
        assert (
            fail
            and str(error)
            == "Cannot rebuild backlog_workplaces: copy rows failed (SQLITE_CONSTRAINT_CHECK)"
        )
        assert catalog(connection) == before
        assert snapshot(connection, ["backlog_workplaces"]) == original
    else:
        assert not fail
        assert snapshot(connection, ["backlog_workplaces"]) == updated
        assert (
            connection.execute("PRAGMA foreign_key_list(backlog_items)").fetchall()
            == child_references
        )
        assert connection.execute(
            "SELECT name FROM pragma_table_info('backlog_workplaces') WHERE pk ORDER BY pk"
        ).fetchall() == [
            ("tenant_id",),
            ("owner_id",),
            ("slug",),
        ]


def test_journal_backfill_preserves_installation_rows_and_counter(filled_release):
    connection = filled_release
    with connection:
        connection.execute("UPDATE cao_events SET tenant_id = NULL, owner_id = NULL")
        event_store._insert(connection, "store.gap", {})
        event_store._insert(connection, "store.pruned", {})
        pruned = event_store._insert(connection, "store.pruned", {})
        connection.execute("DELETE FROM cao_events WHERE seq = ?", (pruned,))
    before_counter = sequences(connection)
    with connection:
        connection.execute("BEGIN")
        connection.execute(
            "UPDATE cao_events SET tenant_id = 'local', owner_id = 'owner' WHERE kind NOT IN ('store.gap', 'store.pruned')"
        )
        updated = snapshot(connection, ["cao_events"])
        schema_migrations.rebuild_table(
            connection, "cao_events", definition(connection, "cao_events"), {}
        )
    assert snapshot(connection, ["cao_events"]) == updated
    assert connection.execute(
        "SELECT DISTINCT tenant_id, owner_id FROM cao_events WHERE kind IN ('store.gap', 'store.pruned')"
    ).fetchall() == [(None, None)]
    assert connection.execute(
        "SELECT DISTINCT tenant_id, owner_id FROM cao_events WHERE kind NOT IN ('store.gap', 'store.pruned')"
    ).fetchall() == [("local", "owner")]
    assert sequences(connection) == before_counter
    assert event_store._insert(connection, "store.gap", {}) == pruned + 1


@pytest.mark.parametrize(
    ("setup", "kind"),
    [
        ("CREATE TABLE unsupported (id INTEGER PRIMARY KEY) WITHOUT ROWID", "WITHOUT ROWID"),
        ("CREATE TABLE unsupported (id, generated AS (id + 1))", "generated"),
        ("CREATE VIEW unsupported AS SELECT 1 AS id", "view"),
        (
            "CREATE TABLE unsupported (id PRIMARY KEY, parent REFERENCES unsupported(id))",
            "self-reference",
        ),
        (
            "CREATE TABLE unsupported (id); CREATE INDEX expression ON unsupported ((id + 1))",
            "expression index",
        ),
        (
            "CREATE TABLE unsupported (id); CREATE VIEW uses_it AS SELECT id FROM unsupported",
            "view",
        ),
        (
            "CREATE TABLE unsupported (id); CREATE TRIGGER uses_it AFTER UPDATE ON unsupported BEGIN SELECT 1; END",
            "trigger",
        ),
    ],
)
def test_unsupported_schema_is_refused(setup, kind):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(setup)
        before = catalog(connection)
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match=f"unsupported.*{kind}"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "unsupported", "(id)", {})
        assert catalog(connection) == before


@pytest.mark.parametrize("table", ["unsupported", "unsupported_items"])
def test_virtual_table_name_is_refused(table):
    with closing(sqlite3.connect(":memory:")) as connection:
        try:
            connection.execute("CREATE VIRTUAL TABLE unsupported USING fts5(id)")
        except sqlite3.OperationalError as error:
            if str(error) != "no such module: fts5":
                raise
            pytest.skip("SQLite lacks FTS5")
        connection.execute("CREATE TABLE unsupported_items (id)")
        before = catalog(connection)
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match=f"{table}.*virtual"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, table, "(id)", {})
        assert catalog(connection) == before


@pytest.mark.parametrize(
    ("replacement", "values", "error"),
    [
        ("(id INTEGER PRIMARY KEY AUTOINCREMENT)", {}, "old columns"),
        ("(id INTEGER PRIMARY KEY AUTOINCREMENT, value, new DEFAULT 1)", {}, "new columns"),
        ("(id INTEGER PRIMARY KEY AUTOINCREMENT, value)", {"value": "42"}, "new columns"),
        ("(id INTEGER PRIMARY KEY AUTOINCREMENT, value TEXT)", {}, "content"),
        ("(id INTEGER PRIMARY KEY AUTOINCREMENT, value NOT NULL)", {}, "copy rows"),
        (
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, value CHECK (value != 'private sample value'))",
            {},
            "copy rows",
        ),
        ("(id INTEGER PRIMARY KEY AUTOINCREMENT, value, generated AS (id + 1))", {}, "generated"),
        (
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, value REFERENCES samples(id))",
            {},
            "self-reference",
        ),
    ],
)
def test_bad_definition_rolls_back_without_disclosing_values(samples, replacement, values, error):
    with samples:
        samples.execute("INSERT INTO samples (id, value) VALUES (9, 'private sample value')")
    before = catalog(samples), snapshot(samples, ["samples"]), sequences(samples)
    with (
        pytest.raises(schema_migrations.MigrationFailedError, match=f"samples.*{error}") as raised,
        samples,
    ):
        samples.execute("BEGIN")
        schema_migrations.rebuild_table(
            samples,
            "samples",
            replacement,
            values,
            change_columns={"value"} if error in {"content", "copy rows"} else (),
        )
    assert "private sample value" not in str(raised.value)
    if error == "copy rows":
        assert "(SQLITE_CONSTRAINT_" in str(raised.value)
    assert raised.value.__suppress_context__ or raised.value.__context__ is None
    assert (catalog(samples), snapshot(samples, ["samples"]), sequences(samples)) == before


@pytest.mark.parametrize(
    ("sql", "kind"),
    [
        ("COMMIT", "expected CREATE INDEX"),
        ("CREATE INDEX secondary ON samples ((id + 1))", "expression index"),
        ("CREATE INDEX different_name ON samples (id)", "indexes changed"),
    ],
)
def test_invalid_index_change_rolls_back(samples, sql, kind):
    before = catalog(samples), snapshot(samples, ["samples"]), sequences(samples)
    with pytest.raises(schema_migrations.MigrationFailedError, match=f"samples.*{kind}"), samples:
        samples.execute("BEGIN")
        schema_migrations.rebuild_table(
            samples, "samples", definition(samples, "samples"), {}, index_changes={"secondary": sql}
        )
    assert (catalog(samples), snapshot(samples, ["samples"]), sequences(samples)) == before


def test_refuse_implicit_index_collation_change(samples):
    before = catalog(samples)
    with (
        pytest.raises(schema_migrations.MigrationFailedError, match="samples.*indexes changed"),
        samples,
    ):
        samples.execute("BEGIN")
        schema_migrations.rebuild_table(
            samples, "samples", "(id INTEGER PRIMARY KEY AUTOINCREMENT, value COLLATE BINARY)", {}
        )
    assert catalog(samples) == before


@pytest.mark.parametrize(
    ("mutation", "kind"),
    [
        ("DELETE FROM main._cao_rebuild_table WHERE id = 1", "row count"),
        ("UPDATE main._cao_rebuild_table SET value = 'a' WHERE id = 1", "content"),
        ("UPDATE main._cao_rebuild_table SET value = 'a' WHERE id = 3", "content"),
        ("UPDATE main._cao_rebuild_table SET value = 1.0 WHERE id = 4", "content"),
        ("UPDATE main._cao_rebuild_table SET value = '' WHERE id = 6", "content"),
        (
            "UPDATE main._cao_rebuild_table SET value = 'a' || char(0) || 'c' WHERE id = 7",
            "content",
        ),
    ],
)
def test_verifiers_refuse_corrupt_copy(samples, monkeypatch, mutation, kind):
    verify = schema_migrations._verify_rebuild_rows
    before = catalog(samples), snapshot(samples, ["samples"]), sequences(samples)

    def mutate_then_verify(connection, *args):
        connection.execute(mutation)
        verify(connection, *args)

    monkeypatch.setattr(schema_migrations, "_verify_rebuild_rows", mutate_then_verify)
    with pytest.raises(schema_migrations.MigrationFailedError, match=f"samples.*{kind}"), samples:
        samples.execute("BEGIN")
        schema_migrations.rebuild_table(samples, "samples", definition(samples, "samples"), {})
    assert (catalog(samples), snapshot(samples, ["samples"]), sequences(samples)) == before


def test_duplicate_rows_are_compared_with_their_counts(monkeypatch):
    verify = schema_migrations._verify_rebuild_rows

    def mutate_then_verify(connection, *args):
        connection.execute("UPDATE main._cao_rebuild_table SET value = 'b' WHERE rowid = 1")
        verify(connection, *args)

    monkeypatch.setattr(schema_migrations, "_verify_rebuild_rows", mutate_then_verify)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(
            "CREATE TABLE duplicates (value); INSERT INTO duplicates VALUES ('a'), ('a'), ('b')"
        )
        with (
            pytest.raises(schema_migrations.MigrationFailedError, match="duplicates.*content"),
            connection,
        ):
            connection.execute("BEGIN")
            schema_migrations.rebuild_table(connection, "duplicates", "(value)", {})
        assert connection.execute("SELECT value FROM duplicates ORDER BY rowid").fetchall() == [
            ("a",),
            ("a",),
            ("b",),
        ]


def test_refuse_foreign_keys_on_and_leave_transaction_alone(samples):
    samples.execute("PRAGMA foreign_keys = ON")
    with samples:
        samples.execute("BEGIN")
        with pytest.raises(schema_migrations.MigrationFailedError, match="samples.*foreign key"):
            schema_migrations.rebuild_table(samples, "samples", definition(samples, "samples"), {})
        assert samples.in_transaction
        assert samples.execute("PRAGMA foreign_keys").fetchone() == (1,)


def test_require_active_caller_transaction(samples):
    with pytest.raises(schema_migrations.MigrationFailedError, match="samples.*transaction"):
        schema_migrations.rebuild_table(samples, "samples", definition(samples, "samples"), {})
    assert not samples.in_transaction


@pytest.mark.parametrize(
    ("action", "subject", "kind"),
    [
        (sqlite3.SQLITE_CREATE_TABLE, None, "create replacement"),
        (sqlite3.SQLITE_INSERT, None, "copy rows"),
        (sqlite3.SQLITE_FUNCTION, "count", "verify rows"),
        (sqlite3.SQLITE_FUNCTION, "sum", "verify rows"),
        (sqlite3.SQLITE_DROP_TABLE, "samples", "drop original"),
        (sqlite3.SQLITE_ALTER_TABLE, None, "rename replacement"),
        (sqlite3.SQLITE_CREATE_INDEX, "samples_value", "recreate indexes"),
        (sqlite3.SQLITE_UPDATE, "sqlite_sequence", "restore running number"),
    ],
)
def test_failure_at_each_write_step_is_left_to_caller_rollback(samples, action, subject, kind):
    before = catalog(samples), snapshot(samples, ["samples"]), sequences(samples)
    ddl = definition(samples, "samples")

    def authorize(code, arg1, arg2, schema, source):
        if code != action:
            return sqlite3.SQLITE_OK
        if code == sqlite3.SQLITE_FUNCTION:
            deny = arg2 == subject
        elif subject == "sqlite_sequence":
            # ALTER TABLE updates the name. Restoring the high-water mark updates seq.
            deny = arg1 == subject and arg2 == "seq"
        else:
            deny = (arg1 and not arg1.startswith("sqlite_")) if subject is None else arg1 == subject
        return sqlite3.SQLITE_DENY if deny else sqlite3.SQLITE_OK

    with pytest.raises(schema_migrations.MigrationFailedError, match=f"samples.*{kind}"), samples:
        samples.execute("BEGIN")
        samples.set_authorizer(authorize)
        try:
            schema_migrations.rebuild_table(samples, "samples", ddl, {})
        finally:
            samples.set_authorizer(None)
            assert samples.in_transaction
    assert (catalog(samples), snapshot(samples, ["samples"]), sequences(samples)) == before


@pytest.mark.asyncio
async def test_server_rebuilds_only_on_first_start(tmp_path, monkeypatch):
    path = tmp_path / "startup.db"
    engine = use_database_file(monkeypatch, path)
    monkeypatch.setattr(event_store, "DATABASE_FILE", path)
    try:
        with (
            _patched_lifespan(MagicMock(), []),
            patch.object(api_main, "init_db", database.init_db),
            patch.object(
                schema_migrations, "rebuild_table", wraps=schema_migrations.rebuild_table
            ) as rebuild,
        ):
            async with api_main.lifespan(api_main.app):
                with closing(sqlite3.connect(path)) as connection:
                    assert connection.execute(
                        "SELECT version, state FROM cao_schema_migrations ORDER BY version"
                    ).fetchall() == [(1, "applied"), (2, "applied")]
            assert "flows" in {call.args[1] for call in rebuild.call_args_list}
            rebuild.reset_mock()
            async with api_main.lifespan(api_main.app):
                rebuild.assert_not_called()
    finally:
        engine.dispose()
