"""Exercise the dormant owner-key migration on released databases."""

import json
import re
import sqlite3
from contextlib import closing
from test.api.test_lifespan_inbox import _patched_lifespan
from test.clients.test_owner_columns import migrate as migrate_owners
from test.clients.test_schema_upgrade_from_releases import release_db  # noqa: F401
from test.clients.test_schema_upgrade_from_releases import (
    BACKLOG_MIGRATORS,
    FEATURES_ON,
    RELEASES,
    SCHEMAS,
    columns,
    schema_objects,
    seed_all_tables,
    seed_approved_plan,
    sequences,
    table_names,
    table_rows,
)
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main as api_main
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients import schema_migrations as migrations
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.backlog import migration as backlog

OWNER = ("tenant_id", "owner_principal_id")
KEYS = {
    "workflow_index": ("name",),
    "flows": ("name",),
    "project_aliases": ("alias",),
    "idempotency_keys": ("key",),
    "session_incarnations": ("session_name",),
    "workflow_plan_approval": ("plan_id",),
    "workflow_plan_request": ("plan_id",),
    "memory_metadata": ("key", "scope", "scope_id", "source_kind"),
    "memory_mentions": ("scope", "scope_id", "key", "entity_id"),
    "memory_relationships": ("scope", "scope_id", "source_key", "target_key", "type", "origin"),
    "needs_you_record": ("kind", "subject_id"),
    "backlog_workplaces": ("name",),
}
INTERNAL_KEYS = {
    "memory_metadata": "id",
    "memory_relationships": "id",
    "needs_you_record": "id",
    "backlog_workplaces": "slug",
}
EXTRA = {
    "workflow_plan_approval": "approver_principal_id",
    "session_incarnations": "physical_name",
    "backlog_workplaces": "name",
}


def _ddl_rules(sql):
    # Extract complete CHECK bodies, including nested parentheses, and column collations.
    tokens = re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[\w]+|[^\s]", sql)
    rules = []
    for start, word in enumerate(tokens):
        if word.upper() == "COLLATE":
            rules.append(tuple(tokens[start : start + 2]))
        elif word.upper() == "CHECK":
            depth = 0
            for end in range(start + 1, len(tokens)):
                depth += (tokens[end] == "(") - (tokens[end] == ")")
                if depth == 0:
                    rules.append(tuple(tokens[start : end + 1]))
                    break
    return rules


def _key(connection, table, origin):
    matches = set()
    for row in connection.execute(f'PRAGMA index_list("{table}")'):
        if row[2] and row[3] == origin:
            matches.add(
                tuple(term[2] for term in connection.execute(f'PRAGMA index_info("{row[1]}")'))
            )
    return matches


def _baseline_db(path, release):
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript((SCHEMAS / f"{release}.sql").read_text())
        connection.execute("PRAGMA foreign_keys=ON")
        seed_all_tables(connection)
    if release in FEATURES_ON:
        settings_service.SETTINGS_FILE.write_text(
            json.dumps({"memory": {"entities": {"enabled": True}}})
        )
    database.init_db()
    if release in FEATURES_ON:
        for apply in BACKLOG_MIGRATORS:
            apply(path)


@pytest.mark.parametrize("release", RELEASES)
def test_filled_releases_keep_data_and_table_rules(release, release_db):
    _baseline_db(release_db, release)
    with closing(sqlite3.connect(release_db)) as connection, connection:
        # Early releases acquire these tables or an empty index during the baseline upgrade.
        with connection:
            if not connection.execute("SELECT 1 FROM needs_you_record LIMIT 1").fetchone():
                seed_approved_plan(connection, settled=True)
            if not connection.execute("SELECT 1 FROM workflow_index LIMIT 1").fetchone():
                connection.execute(
                    "INSERT INTO workflow_index (name, source_path, mode, indexed_at) "
                    "VALUES ('workflow', 'workflow.yaml', 'sequential', 'now')"
                )
        tables = table_names(connection)
        covered = KEYS.keys() & tables
        before = schema_objects(connection)
        old_sequences = sequences(connection)
        names = {table: [column[1] for column in columns(connection, table)] for table in covered}
        if "backlog_workplaces" in names:
            names["backlog_workplaces"] = [
                col for col in names["backlog_workplaces"] if col not in ("tenant_id", "owner_id")
            ]
        rows = {table: table_rows(connection, table, names[table]) for table in covered}
        old_references = {
            table: connection.execute(f'PRAGMA foreign_key_list("{table}")').fetchall()
            for table in covered
        }
        old_types = {
            table: {
                col[1]: col[2:5] for col in columns(connection, table) if col[1] in names[table]
            }
            for table in covered
        }
        old_default = old_types["memory_metadata"]["access_count"][-1]
        if release in {"v2.4.1", "v2.5.0", "v2.5.1"}:
            assert old_default == "0"

        connection.execute("BEGIN IMMEDIATE")
        tenant, principal = migrate_owners(connection)
        after_m3 = schema_objects(connection)
        migrations.rebuild_owner_keys(connection)
        assert connection.in_transaction
        after = schema_objects(connection)

        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert sequences(connection) == old_sequences
        assert {
            obj: sql for obj, sql in after.items() if obj[0] == "table" and obj[1] not in covered
        } == {
            obj: sql for obj, sql in after_m3.items() if obj[0] == "table" and obj[1] not in covered
        }
        for table in sorted(covered):
            assert table_rows(connection, table, names[table]) == rows[table], table
            expected_rules = _ddl_rules(before["table", table])
            if table == "backlog_workplaces":
                expected_rules += _ddl_rules("CHECK (name IS NOT NULL OR slug IS NULL)")
            assert _ddl_rules(after["table", table]) == expected_rules, table
            now = {col[1]: col[2:5] for col in columns(connection, table)}
            assert "owner_id" not in now
            assert set(now) - set(names[table]) == set(OWNER) | (
                {EXTRA[table]} if table in EXTRA else set()
            )
            for name in OWNER:
                assert now[name] == ("TEXT", 1, None)
            for name, rules in old_types[table].items():
                assert now[name] == (("INTEGER", 1, "'0'") if name == "access_count" else rules), (
                    table,
                    name,
                )
            assert (
                connection.execute(
                    f'SELECT 1 FROM "{table}" WHERE tenant_id IS NOT ? OR owner_principal_id IS NOT ?',
                    (tenant, principal),
                ).fetchall()
                == []
            )
            references = {
                row[2:] for row in connection.execute(f'PRAGMA foreign_key_list("{table}")')
            }
            old = {row[2:] for row in old_references[table]}
            assert references - old == {
                ("tenant", "tenant_id", "id", "NO ACTION", "NO ACTION", "NONE"),
                ("principal", "owner_principal_id", "id", "NO ACTION", "NO ACTION", "NONE"),
            } | (
                {("principal", "approver_principal_id", "id", "NO ACTION", "NO ACTION", "NONE")}
                if table == "workflow_plan_approval"
                else set()
            )
            key = OWNER + KEYS[table]
            if table not in INTERNAL_KEYS:
                assert _key(connection, table, "pk") == {key}, table
            elif table in ("memory_metadata", "memory_relationships", "backlog_workplaces"):
                assert _key(connection, table, "pk") == {(INTERNAL_KEYS[table],)}, table
                assert _key(connection, table, "u") == {key}, table
            if table == "memory_metadata":
                assert _key(connection, table, "c") == {OWNER + ("key", "scope", "source_kind")}
            elif table in ("memory_relationships", "needs_you_record"):
                assert _key(connection, table, "c") == {key}
            elif table == "session_incarnations":
                assert _key(connection, table, "c") == {("physical_name",)}
        for table, invalid in (
            ("session_incarnations", "physical_name IS NOT session_name"),
            ("workflow_plan_approval", "approver_principal_id IS NOT NULL"),
            ("backlog_workplaces", "name IS NOT slug"),
        ):
            if table in covered:
                assert connection.execute(f"SELECT 1 FROM {table} WHERE {invalid}").fetchall() == []


@pytest.fixture
def legacy():
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript((SCHEMAS / "v2.7.0.sql").read_text())
        connection.execute("PRAGMA foreign_keys=ON")
        seed_all_tables(connection)
        connection.commit()
        connection.execute("PRAGMA foreign_keys=OFF")
        yield connection


def _owner_keys(connection):
    connection.execute("BEGIN IMMEDIATE")
    tenant, principal = migrate_owners(connection)
    migrations.rebuild_owner_keys(connection)
    return tenant, principal


@pytest.mark.parametrize("duplicate", [False, True])
def test_missing_null_scope_index_is_created_only_without_duplicates(legacy, caplog, duplicate):
    legacy.execute("DROP INDEX uq_memory_key_scope_null")
    sql = """INSERT INTO memory_metadata
        (id, key, memory_type, scope, scope_id, file_path, tags)
        VALUES (?, 'duplicate-check', 'project', 'global', NULL, ?, '')"""
    legacy.execute(sql, ("note1", "/one"))
    if duplicate:
        legacy.execute(sql, ("note2", "/two"))
    legacy.commit()
    with legacy:
        _owner_keys(legacy)
        assert legacy.execute(
            "SELECT id FROM memory_metadata WHERE key='duplicate-check' ORDER BY id"
        ).fetchall() == ([("note1",), ("note2",)] if duplicate else [("note1",)])
        assert bool(_key(legacy, "memory_metadata", "c")) == (not duplicate)
    assert (
        "Missing uq_memory_key_scope_null; run cao memory repair --apply" in caplog.text
    ) == duplicate


@pytest.mark.parametrize(
    "notes",
    [
        [("global", None, "native"), ("global", None, "vault")],
        [("project", "first", "native"), ("project", "second", "native")],
        [("global", None, "native"), ("federated", None, "native")],
    ],
    ids=["different-source-kinds", "different-scope-ids", "different-scopes"],
)
def test_distinct_notes_do_not_disable_the_null_scope_index(legacy, caplog, notes):
    legacy.execute("DROP INDEX uq_memory_key_scope_null")
    legacy.executemany(
        """INSERT INTO memory_metadata (id, key, memory_type, scope, scope_id, source_kind, file_path, tags)
           VALUES (?, 'shared-key', 'project', ?, ?, ?, ?, '')""",
        [(f"note-{number}", *note, f"/note-{number}") for number, note in enumerate(notes)],
    )
    legacy.commit()
    with legacy:
        _owner_keys(legacy)
        assert _key(legacy, "memory_metadata", "c") == {OWNER + ("key", "scope", "source_kind")}
        assert legacy.execute(
            "SELECT count(*) FROM memory_metadata WHERE key='shared-key'"
        ).fetchone() == (2,)
    assert "Missing uq_memory_key_scope_null" not in caplog.text


@pytest.mark.parametrize("table", KEYS)
def test_names_can_be_reused_by_another_owner_only(legacy, table):
    with legacy:
        tenant, principal = _owner_keys(legacy)
    legacy.execute("PRAGMA foreign_keys=ON")
    legacy.execute("INSERT INTO principal VALUES ('second', 'user', 'Second', 'active', 'now')")
    cursor = legacy.execute(f'SELECT * FROM "{table}" ORDER BY rowid LIMIT 1')
    row = dict(zip((item[0] for item in cursor.description), cursor.fetchone(), strict=True))
    # Insert new rows so a DISTINCT internal identifier never causes the expected failure.
    if table == "needs_you_record":
        row.update(closed_at=None, outcome=None, closed_by=None, closed_via=None)
        row["subject_id"] = "unseen-plan"
    else:
        row[KEYS[table][0]] = "new-name"
    if table == "memory_metadata":
        row["scope_id"] = ""
    if table == "session_incarnations":
        row["physical_name"] = "new-physical-name"

    def insert(owner, serial, **changes):
        values = {**row, "tenant_id": tenant, "owner_principal_id": owner, **changes}
        if table == "needs_you_record":
            del values["id"]
        elif table in INTERNAL_KEYS:
            values[INTERNAL_KEYS[table]] = f"internal-{serial}"
        fields = ", ".join(f'"{name}"' for name in values)
        legacy.execute(
            f'INSERT INTO "{table}" ({fields}) ' f'VALUES ({", ".join("?" for _ in values)})',
            tuple(values.values()),
        )

    insert(principal, 1)
    if table == "session_incarnations":
        insert("second", 2, physical_name="another-physical-name")
        with pytest.raises(sqlite3.IntegrityError, match="session_incarnations.physical_name"):
            insert("second", 3, session_name="another-visible-name")
        row["physical_name"] = "third-physical-name"
    else:
        insert("second", 2)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        insert(principal, 3)
    if table == "memory_metadata":
        insert(principal, 4, scope_id=None)
        insert("second", 5, scope_id=None)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
            insert(principal, 6, scope_id=None)
    if table == "needs_you_record":
        insert(principal, 4, closed_at="now", outcome="approved")
        insert(principal, 5, closed_at="now", outcome="approved")


def test_old_case_empty_and_orphan_keys_survive(legacy):
    legacy.executemany(
        "INSERT INTO session_incarnations VALUES (?, ?)",
        [("", "empty"), ("CASE", "up"), ("case", "down")],
    )
    legacy.execute(
        "INSERT INTO memory_mentions VALUES ('global', '', 'orphan', 'example', 'auto', 'active')"
    )
    legacy.execute(
        "INSERT INTO backlog_workplaces (slug, root, root_device, root_inode, created_by, created_at) "
        "VALUES (NULL, '/work/legacy', 1, 2, 'operator', 1)"
    )
    legacy.commit()
    with legacy:
        tenant, principal = _owner_keys(legacy)
        assert legacy.execute(
            "SELECT name FROM backlog_workplaces WHERE slug IS NULL"
        ).fetchall() == [(None,)]
        assert legacy.execute(
            "SELECT session_name, physical_name FROM session_incarnations "
            "WHERE incarnation_id IN ('empty', 'up', 'down') ORDER BY session_name"
        ).fetchall() == [("", ""), ("CASE", "CASE"), ("case", "case")]
        assert legacy.execute(
            "SELECT tenant_id, owner_principal_id FROM memory_mentions WHERE key='orphan'"
        ).fetchone() == (tenant, principal)


def test_workplace_with_a_slug_requires_a_name(legacy):
    with legacy:
        tenant, principal = _owner_keys(legacy)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            legacy.execute(
                """INSERT INTO backlog_workplaces
                   (slug, root, root_device, root_inode, created_by, created_at,
                    tenant_id, owner_principal_id)
                   VALUES ('no-visible-name', '/work/legacy', 1, 2, 'operator', 1, ?, ?)""",
                (tenant, principal),
            )


def test_missing_table_is_skipped_and_second_run_is_refused():
    with closing(sqlite3.connect(":memory:")) as connection, connection:
        connection.execute(
            "CREATE TABLE session_incarnations (session_name VARCHAR NOT NULL PRIMARY KEY, incarnation_id VARCHAR NOT NULL)"
        )
        connection.execute("INSERT INTO session_incarnations VALUES ('legacy', 'original')")
        connection.commit()
        _owner_keys(connection)
        assert table_names(connection) & KEYS.keys() == {"session_incarnations"}
        with pytest.raises(
            migrations.MigrationFailedError, match="session_incarnations.*owner_principal_id"
        ):
            migrations.rebuild_owner_keys(connection)


def test_rebuild_requires_caller_transaction_and_foreign_keys_off(legacy):
    with pytest.raises(migrations.MigrationFailedError, match="transaction is required"):
        migrations.rebuild_owner_keys(legacy)
    legacy.execute("PRAGMA foreign_keys=ON")
    legacy.execute("BEGIN")
    with (
        patch.object(migrations, "rebuild_table") as rebuild,
        pytest.raises(migrations.MigrationFailedError, match="foreign keys off"),
    ):
        migrations.rebuild_owner_keys(legacy)
    rebuild.assert_not_called()
    assert legacy.in_transaction


def test_partial_owner_shape_names_the_existing_column(legacy):
    legacy.execute("ALTER TABLE session_incarnations ADD COLUMN physical_name TEXT")
    legacy.commit()
    with pytest.raises(
        migrations.MigrationFailedError, match="session_incarnations.*physical_name"
    ):
        with legacy:
            _owner_keys(legacy)
    assert "tenant_id" not in {row[1] for row in columns(legacy, "workflow_index")}


@pytest.mark.parametrize("stage", [*KEYS, "backfill", "rename", "verify", "foreign keys"])
def test_failure_keeps_every_table_and_backlog_row(legacy, monkeypatch, stage):
    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if (
                (stage == "backfill" and sql.startswith('UPDATE main."backlog_workplaces"'))
                or (stage == "rename" and "RENAME COLUMN owner_id" in sql)
                or (
                    stage == "verify"
                    and sql.startswith('SELECT 1 FROM main."backlog_workplaces" WHERE')
                )
                or (stage == "foreign keys" and sql == "PRAGMA main.foreign_key_check")
            ):
                raise sqlite3.OperationalError("failure at " + stage)
            return super().execute(sql, parameters)

    real_rebuild = migrations.rebuild_table

    def fail_after_rebuild(connection, table, *args, **kwargs):
        real_rebuild(connection, table, *args, **kwargs)
        if stage == table:
            raise migrations.MigrationFailedError("failure after " + table)

    monkeypatch.setattr(migrations, "rebuild_table", fail_after_rebuild)
    with closing(sqlite3.connect(":memory:", factory=FailingConnection)) as connection:
        legacy.backup(connection)
        before = schema_objects(connection)
        sequence_before = sequences(connection)
        names = {table: [col[1] for col in columns(connection, table)] for table in KEYS}
        data_before = {table: table_rows(connection, table, names[table]) for table in KEYS}

        connection.execute("BEGIN IMMEDIATE")
        migrate_owners(connection)
        with pytest.raises(migrations.MigrationFailedError):
            migrations.rebuild_owner_keys(connection)
        assert connection.in_transaction
        connection.rollback()
        assert schema_objects(connection) == before
        assert sequences(connection) == sequence_before
        assert {table: table_rows(connection, table, names[table]) for table in KEYS} == data_before


def test_rebuild_refuses_an_incorrect_but_valid_owner(legacy, monkeypatch):
    rebuild = migrations.rebuild_table

    def corrupt_owner(connection, table, *args, **kwargs):
        rebuild(connection, table, *args, **kwargs)
        if table == "workflow_index":
            connection.execute(
                "INSERT INTO principal VALUES ('wrong', 'user', 'Wrong', 'active', 'now')"
            )
            connection.execute("UPDATE workflow_index SET owner_principal_id='wrong'")

    monkeypatch.setattr(migrations, "rebuild_table", corrupt_owner)
    with pytest.raises(
        migrations.MigrationFailedError, match="workflow_index.*backfill is incomplete"
    ):
        with legacy:
            _owner_keys(legacy)


def test_foreign_key_validation_checks_unchanged_children(legacy):
    legacy.execute("UPDATE backlog_items SET workplace = 'missing'")
    legacy.commit()
    with pytest.raises(
        migrations.MigrationFailedError, match="foreign key check failed in backlog_"
    ):
        with legacy:
            _owner_keys(legacy)


def test_backlog_starts_with_rebuilt_workplaces_and_refuses_other_shapes(legacy, tmp_path):
    path = tmp_path / "backlog.db"
    with legacy:
        _owner_keys(legacy)
    with closing(sqlite3.connect(path)) as connection:
        legacy.backup(connection)
    for initialize in (backlog.migrate, backlog.migrate_attempts, backlog.migrate_wakes):
        initialize(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("ALTER TABLE backlog_workplaces ADD COLUMN unexpected TEXT")
    with pytest.raises(sqlite3.DatabaseError, match="incompatible backlog schema"):
        backlog.migrate(path)


@pytest.mark.asyncio
async def test_start_never_rebuilds_owner_keys(release_db):
    with (
        patch.object(migrations, "rebuild_owner_keys") as rebuild,
        _patched_lifespan(MagicMock(), []),
        patch.object(api_main, "init_db", database.init_db),
    ):
        async with api_main.lifespan(api_main.app):
            pass
    rebuild.assert_not_called()
    assert migrations.HEAD == 1
    with closing(sqlite3.connect(release_db)) as connection:
        assert "owner_principal_id" not in {col[1] for col in columns(connection, "workflow_index")}
        assert connection.execute(
            "SELECT version, state FROM cao_schema_migrations"
        ).fetchall() == [(1, "applied")]
