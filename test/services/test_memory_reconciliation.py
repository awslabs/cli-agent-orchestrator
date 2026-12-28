"""Focused tests for filesystem-first memory metadata reconciliation."""

from __future__ import annotations

import asyncio
import fcntl
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients.database import Base, MemoryMetadataModel
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.memory_reconciliation import (
    DEFAULTED_METADATA_FIELDS,
    MemoryIdentity,
    MemoryReconciliationError,
    MemoryReconciliationService,
    RepairAction,
    RepairRecord,
    RepairReport,
    _MetadataIdentityAppeared,
)
from cli_agent_orchestrator.services.memory_service import MemoryService


def test_add_headings_skips_listed_key_with_clear_reason(tmp_path: Path, engine: Any, monkeypatch):
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "approved-rule")
    original = topic.read_text(encoding="utf-8").split("## 2026-07-15T01:00:00Z", 1)[0]
    topic.write_text(original + "Legacy body without timestamp\n", encoding="utf-8")
    previous = topic.read_bytes()
    monkeypatch.setattr(
        settings_service,
        "get_memory_injection_v2_settings",
        lambda: {"note_rulings": ["approved-rule"]},
    )
    monkeypatch.setattr(settings_service, "get_approved_note_rulings", lambda: ["approved-rule"])
    report = MemoryReconciliationService(base, engine).apply(add_headings=True)
    record = next(
        item for item in report.records if item.identity and item.identity.key == "approved-rule"
    )
    assert record.status == "skipped"
    assert record.finding.kind == "approved_standing_rule"
    assert "approved standing rule" in record.finding.message
    assert topic.read_bytes() == previous


def test_add_headings_refuses_unreadable_approval_settings(
    tmp_path: Path, engine: Any, monkeypatch
):
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "approved-rule")
    topic.write_text(topic.read_text().split("## 2026-07-15T01:00:00Z", 1)[0] + "Legacy body\n")
    before = topic.read_bytes()
    settings_file = tmp_path / "home" / "settings.json"
    settings_file.parent.mkdir()
    settings_file.write_text("{")
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    report = MemoryReconciliationService(base, engine).apply(add_headings=True)
    assert topic.read_bytes() == before
    assert any(
        record.status == "skipped" and record.identity and record.identity.key == "approved-rule"
        for record in report.records
    )


def test_add_headings_preserves_state_kind(tmp_path: Path, engine: Any):
    from cli_agent_orchestrator.services.memory_kind import read_kind

    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "status-note")
    lines = topic.read_text().split("## 2026-07-15T01:00:00Z", 1)[0].splitlines()
    topic.write_text(
        "\n".join([*lines[:2], "<!-- cao-kind: state -->", "", "current status"]) + "\n"
    )
    assert read_kind(topic.read_text()) == "state"
    report = MemoryReconciliationService(base, engine).apply(add_headings=True)
    assert any(
        record.status == "repaired" and record.identity and record.identity.key == "status-note"
        for record in report.records
    )
    assert read_kind(topic.read_text()) == "state"
    assert "current status" not in MemoryService(
        base_dir=base, db_engine=engine
    ).get_memory_context({"cwd": str(tmp_path)})


@pytest.fixture
def engine(tmp_path: Path) -> Any:
    db_engine = create_engine(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=db_engine)
    return db_engine


def _topic_path(base: Path, scope: str, scope_id: str | None, key: str) -> Path:
    if scope == "project":
        assert scope_id is not None
        return base / scope_id / "wiki" / scope / f"{key}.md"
    if scope in {"session", "agent"}:
        assert scope_id is not None
        return base / "global" / "wiki" / scope / scope_id / f"{key}.md"
    if scope == "federated":
        return base / "federated" / "wiki" / scope / f"{key}.md"
    return base / "global" / "wiki" / scope / f"{key}.md"


def _write_topic(
    base: Path,
    scope: str,
    scope_id: str | None,
    key: str,
    *,
    memory_type: str = "reference",
    tags: str = "one, two",
    body: str = "durable body",
) -> Path:
    path = _topic_path(base, scope, scope_id, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# {key}\n"
        f"<!-- id: {uuid.uuid4()} | scope: {scope} | "
        f"type: {memory_type} | tags: {tags} -->\n\n"
        "## 2026-07-15T01:00:00Z\n"
        f"{body}\n\n"
        "## 2026-07-16T02:00:00Z\n"
        "latest entry\n",
        encoding="utf-8",
    )
    return path


def _rows(engine: Any) -> list[MemoryMetadataModel]:
    with sessionmaker(bind=engine)() as db:
        return db.query(MemoryMetadataModel).order_by(MemoryMetadataModel.key).all()


@pytest.mark.parametrize(
    ("scope", "scope_id"),
    [
        ("global", None),
        ("project", "project-one"),
        ("session", "session-one"),
        ("agent", "code_supervisor"),
    ],
)
def test_discovers_and_repairs_every_canonical_scope(
    tmp_path: Path, engine: Any, scope: str, scope_id: str | None
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, scope, scope_id, f"{scope}-topic")
    original = topic.read_bytes()
    service = MemoryReconciliationService(base, engine)

    first_plan = service.plan()
    second_plan = service.plan()

    assert first_plan == second_plan
    assert first_plan.records[0].identity == MemoryIdentity(f"{scope}-topic", scope, scope_id)
    assert RepairAction.CREATE_METADATA in first_plan.records[0].actions
    assert RepairAction.REBUILD_INDEX in first_plan.records[0].actions
    assert topic.read_bytes() == original
    assert _rows(engine) == []

    applied = service.apply()
    assert applied.counts["repaired"] == 1
    assert applied.records[0].defaulted_fields == DEFAULTED_METADATA_FIELDS
    assert topic.read_bytes() == original

    row = _rows(engine)[0]
    assert (row.key, row.scope, row.scope_id) == (f"{scope}-topic", scope, scope_id)
    assert row.id != first_plan.records[0].identity.key
    assert row.tags == "one,two"
    assert row.source_provider is None
    assert row.source_terminal_id is None
    assert row.access_count == 0
    assert row.last_accessed_at is None
    assert row.last_compiled_at is None
    assert row.related_keys is None
    assert row.created_at == datetime(2026, 7, 15, 1, 0)
    assert row.updated_at == datetime(2026, 7, 16, 2, 0)
    assert row.token_estimate == len(topic.read_text(encoding="utf-8")) // 4

    second_apply = service.apply()
    assert second_apply.counts["unchanged"] == 1
    assert len(_rows(engine)) == 1


def test_updates_reconstructable_fields_and_preserves_private_metadata(
    tmp_path: Path, engine: Any
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "preserve", tags="fixed")
    row_id = str(uuid.uuid4())
    last_accessed = datetime(2026, 6, 1, tzinfo=timezone.utc)
    last_compiled = datetime(2026, 6, 2, tzinfo=timezone.utc)
    with sessionmaker(bind=engine)() as db:
        db.add(
            MemoryMetadataModel(
                id=row_id,
                key="preserve",
                memory_type="user",
                scope="global",
                scope_id=None,
                file_path=str(topic),
                tags="stale",
                source_provider="codex",
                source_terminal_id="terminal-one",
                token_estimate=1,
                created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                updated_at=datetime(2020, 1, 2, tzinfo=timezone.utc),
                access_count=7,
                last_accessed_at=last_accessed,
                last_compiled_at=last_compiled,
                related_keys="other",
            )
        )
        db.commit()

    service = MemoryReconciliationService(base, engine)
    assert RepairAction.UPDATE_METADATA in service.plan().records[0].actions
    service.apply()

    row = _rows(engine)[0]
    assert row.id == row_id
    assert row.memory_type == "reference"
    assert row.tags == "fixed"
    assert row.access_count == 7
    assert row.source_provider == "codex"
    assert row.source_terminal_id == "terminal-one"
    assert row.last_accessed_at == last_accessed.replace(tzinfo=None)
    assert row.last_compiled_at == last_compiled.replace(tzinfo=None)
    assert row.related_keys == "other"


def test_nullable_timestamps_are_repaired_without_blocking_other_topics(
    tmp_path: Path, engine: Any
) -> None:
    base = tmp_path / "memory"
    first = _write_topic(base, "global", None, "nullable")
    _write_topic(base, "global", None, "independent")
    with sessionmaker(bind=engine)() as db:
        db.add(
            MemoryMetadataModel(
                id=str(uuid.uuid4()),
                key="nullable",
                memory_type="reference",
                scope="global",
                scope_id=None,
                file_path=str(first),
                tags="one,two",
            )
        )
        db.commit()
        db.execute(
            MemoryMetadataModel.__table__.update()
            .where(MemoryMetadataModel.key == "nullable")
            .values(created_at=None, updated_at=None)
        )
        db.commit()

    report = MemoryReconciliationService(base, engine).apply()

    assert report.counts["repaired"] == 2
    rows = {row.key: row for row in _rows(engine)}
    assert rows["nullable"].created_at == datetime(2026, 7, 15, 1, 0)
    assert rows["nullable"].updated_at == datetime(2026, 7, 16, 2, 0)
    assert "independent" in rows


def test_store_generated_tags_with_spaces_and_angle_are_repair_idempotent(
    tmp_path: Path, engine: Any
) -> None:
    base = tmp_path / "memory"
    store = MemoryService(base, engine)
    asyncio.run(
        store.store(
            content="durable body",
            scope="global",
            memory_type="reference",
            key="tag-grammar",
            tags="foo bar, angle>tag, pipe|tag",
        )
    )
    asyncio.run(
        store.store(
            content="second entry",
            scope="global",
            memory_type="reference",
            key="tag-grammar",
            tags="foo bar, angle>tag, pipe|tag",
        )
    )
    service = MemoryReconciliationService(base, engine)

    service.apply()
    second = service.apply()

    assert second.counts["unchanged"] == 1
    expected_tags = "foo bar,angle>tag,pipe|tag"
    assert _rows(engine)[0].tags == expected_tags
    parsed = store._parse_index(base / "global" / "wiki" / "index.md")
    assert parsed[0]["tags"] == expected_tags
    topic = _topic_path(base, "global", None, "tag-grammar")
    recalled = store._parse_wiki_file(topic, topic.read_text(encoding="utf-8"), parsed[0])
    assert recalled is not None
    assert recalled.tags == expected_tags


def test_rebuilds_only_matching_index_entry_and_collapses_duplicates(
    tmp_path: Path, engine: Any
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "agent", "developer", "target", tags="new")
    index = base / "global" / "wiki" / "index.md"
    index.write_text(
        "# CAO Memory Index\n<!-- Updated: old -->\n\n"
        "## agent\n"
        "- [target](agent/developer/target.md) — type:user tags:old ~1tok updated:old\n"
        "- [target](agent/developer/target.md) — type:user tags:old ~1tok updated:old\n"
        "- [orphan](agent/reviewer/orphan.md) — type:user tags:keep ~1tok updated:old\n",
        encoding="utf-8",
    )

    MemoryReconciliationService(base, engine).apply()

    content = index.read_text(encoding="utf-8")
    assert content.count("[target]") == 1
    assert "[orphan](agent/reviewer/orphan.md)" in content
    assert "type:reference tags:new" in content
    assert topic.exists()


def test_shared_index_is_read_and_written_constant_times(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    for number in range(12):
        _write_topic(base, "global", None, f"topic-{number}")
    index = base / "global" / "wiki" / "index.md"
    index.write_text("# CAO Memory Index\n<!-- Updated: old -->\n", encoding="utf-8")
    reads = 0
    writes = 0
    original_read = Path.read_text
    original_write = Path.write_text

    def count_read(path: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal reads
        if path == index:
            reads += 1
        return original_read(path, *args, **kwargs)

    def count_write(path: Path, *args: Any, **kwargs: Any) -> int:
        nonlocal writes
        if path.name == ".index.md.tmp" and path.parent == index.parent:
            writes += 1
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", count_read)
    monkeypatch.setattr(Path, "write_text", count_write)

    MemoryReconciliationService(base, engine).apply()

    assert reads == 3
    assert writes == 1
    assert index.read_text(encoding="utf-8").count("](global/topic-") == 12


def test_apply_metadata_revalidation_uses_bounded_table_loads(tmp_path: Path, engine: Any) -> None:
    base = tmp_path / "memory"
    for number in range(12):
        project = f"project-{number}"
        _write_topic(base, "project", project, f"topic-{number}")
    service = MemoryReconciliationService(base, engine)
    service.apply()
    metadata_selects: list[str] = []

    def count_metadata_selects(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "memory_metadata" in statement:
            metadata_selects.append(statement)

    event.listen(engine, "before_cursor_execute", count_metadata_selects)
    try:
        report = service.apply()
    finally:
        event.remove(engine, "before_cursor_execute", count_metadata_selects)

    assert report.counts["unchanged"] == 12
    assert len(metadata_selects) == 2


def test_directory_enumeration_failure_does_not_block_independent_scope(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    _write_topic(base, "global", None, "good")
    blocked = base / "global" / "wiki" / "agent"
    blocked.mkdir(parents=True)
    original_iterdir = Path.iterdir

    def fail_one_directory(path: Path):
        if path == blocked:
            raise PermissionError("injected")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", fail_one_directory)

    report = MemoryReconciliationService(base, engine).apply()

    assert report.counts["repaired"] == 1
    assert report.counts["skipped"] == 1
    assert any(
        record.finding is not None and record.finding.kind == "directory_enumeration_failed"
        for record in report.records
    )
    assert [row.key for row in _rows(engine)] == ["good"]


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda text: text.replace("<!-- id:", "<!-- broken:"), RepairAction.MALFORMED),
        (lambda text: text.replace("scope: global", "scope: agent"), RepairAction.CONFLICT),
    ],
)
def test_malformed_and_conflicting_topics_are_reported_without_mutation(
    tmp_path: Path, engine: Any, mutate: Any, expected: RepairAction
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "broken")
    topic.write_text(mutate(topic.read_text(encoding="utf-8")), encoding="utf-8")
    before = topic.read_bytes()

    report = MemoryReconciliationService(base, engine).apply()

    assert report.records[0].actions == (expected,)
    assert report.records[0].status == "skipped"
    assert topic.read_bytes() == before
    assert _rows(engine) == []


def test_escaping_symlink_is_reported_and_not_read(tmp_path: Path, engine: Any) -> None:
    base = tmp_path / "memory"
    outside = tmp_path / "outside.md"
    outside.write_text("private outside data", encoding="utf-8")
    link = _topic_path(base, "global", None, "escaped")
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)

    report = MemoryReconciliationService(base, engine).plan()

    assert report.records[0].actions == (RepairAction.UNSAFE_PATH,)
    assert "private outside data" not in report.records[0].finding.message
    assert _rows(engine) == []


def test_in_base_project_parent_symlink_is_unsafe_and_apply_does_not_relock(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "project", "project-a", "shared")
    original = topic.read_bytes()
    (base / "project-b").symlink_to(base / "project-a", target_is_directory=True)
    service = MemoryReconciliationService(base, engine)

    plan = service.plan()

    repairable = [record for record in plan.records if record.status != "skipped"]
    assert [record.identity for record in repairable] == [
        MemoryIdentity("shared", "project", "project-a")
    ]
    unsafe = [record for record in plan.records if record.actions == (RepairAction.UNSAFE_PATH,)]
    assert len(unsafe) == 1
    assert unsafe[0].finding is not None
    assert unsafe[0].finding.kind == "symlink_component"

    held_locks: set[Path] = set()

    def track_flock(lock_fd: Any, operation: int) -> None:
        lock_path = Path(lock_fd.name).resolve()
        if operation & fcntl.LOCK_EX:
            assert lock_path not in held_locks
            held_locks.add(lock_path)
        elif operation == fcntl.LOCK_UN:
            held_locks.remove(lock_path)

    monkeypatch.setattr(fcntl, "flock", track_flock)

    report = service.apply()

    assert report.counts["repaired"] == 1
    assert report.counts["skipped"] == 1
    assert held_locks == set()
    assert topic.read_bytes() == original
    assert [row.key for row in _rows(engine)] == ["shared"]


def test_apply_rejects_duplicate_resolved_paths_before_locking(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "project", "project-a", "shared")
    service = MemoryReconciliationService(base, engine)
    records = tuple(
        RepairRecord(
            identity=MemoryIdentity("shared", "project", project),
            file_path=str(topic),
            actions=(RepairAction.CREATE_METADATA,),
            status="planned",
        )
        for project in ("project-a", "project-b")
    )
    monkeypatch.setattr(service, "plan", lambda: RepairReport(records=records, applied=False))

    def fail_flock(_lock_fd: Any, _operation: int) -> None:
        raise AssertionError("duplicate paths must be rejected before lock acquisition")

    monkeypatch.setattr(fcntl, "flock", fail_flock)

    report = service.apply()

    assert report.counts["skipped"] == 2
    assert all(record.actions == (RepairAction.CONFLICT,) for record in report.records)
    assert all(
        record.finding is not None and record.finding.kind == "duplicate_resolved_topic_path"
        for record in report.records
    )
    assert _rows(engine) == []


def test_duplicate_and_wrong_path_rows_are_conflicts(tmp_path: Path, engine: Any) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "conflicted")
    # Seed the legacy pre-#657 state: duplicate global rows only exist on a
    # database whose partial unique index is absent, so drop it first.
    with engine.connect() as conn:
        conn.exec_driver_sql("DROP INDEX IF EXISTS uq_memory_key_scope_null")
        conn.commit()
    with sessionmaker(bind=engine)() as db:
        for suffix in ("one", "two"):
            db.add(
                MemoryMetadataModel(
                    id=str(uuid.uuid4()),
                    key="conflicted",
                    memory_type="reference",
                    scope="global",
                    scope_id=None,
                    file_path=str(topic.with_name(f"{suffix}.md")),
                    tags="",
                )
            )
        db.commit()

    report = MemoryReconciliationService(base, engine).apply()

    assert report.records[0].actions == (RepairAction.CONFLICT,)
    assert report.records[0].finding.kind == "duplicate_database_identity"
    assert "manually" in report.records[0].finding.message
    assert len(_rows(engine)) == 2


def _seed_duplicate_global_rows(
    base: Path,
    engine: Any,
    key: str,
    *,
    canonical_path: str,
    stale_paths: tuple[str, ...],
) -> None:
    """Seed the legacy pre-#657 duplicate state on an index-less database."""
    with engine.connect() as conn:
        conn.exec_driver_sql("DROP INDEX IF EXISTS uq_memory_key_scope_null")
        conn.commit()
    with sessionmaker(bind=engine)() as db:
        db.add(
            MemoryMetadataModel(
                id=str(uuid.uuid4()),
                key=key,
                memory_type="reference",
                scope="global",
                scope_id=None,
                file_path=canonical_path,
                tags="",
            )
        )
        for path in stale_paths:
            db.add(
                MemoryMetadataModel(
                    id=str(uuid.uuid4()),
                    key=key,
                    memory_type="reference",
                    scope="global",
                    scope_id=None,
                    file_path=path,
                    tags="",
                )
            )
        db.commit()


def test_duplicate_rows_dedupe_to_canonical_path_survivor(tmp_path: Path, engine: Any) -> None:
    """The unambiguous legacy case: one row anchors the canonical topic path.

    The repair the #657 migrator advertises must actually clear the state —
    the stale sibling goes, the canonical row keeps its id, and the partial
    unique index lands in the same repair run instead of at next startup.
    """
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "shared")
    _seed_duplicate_global_rows(
        base,
        engine,
        "shared",
        canonical_path=str(topic),
        stale_paths=(str(topic.with_name("stale.md")),),
    )
    # Pin the ids the seeded rows actually got so the survivor assertion is
    # about identity, not insertion order.
    with sessionmaker(bind=engine)() as db:
        rows = db.query(MemoryMetadataModel).order_by(MemoryMetadataModel.file_path).all()
        survivor_id = next(row.id for row in rows if row.file_path == str(topic))

    service = MemoryReconciliationService(base, engine)
    dry = service.plan()
    dedupe_records = [r for r in dry.records if RepairAction.DEDUPE_METADATA in r.actions]
    assert len(dedupe_records) == 1
    assert dry.applied is False
    assert len(_rows(engine)) == 2, "dry-run must not touch rows"

    report = service.apply()

    assert report.counts["dedupe_metadata"] == 1
    remaining = _rows(engine)
    assert len(remaining) == 1
    assert remaining[0].id == survivor_id
    assert remaining[0].file_path == str(topic)
    with engine.connect() as conn:
        names = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list('memory_metadata')").fetchall()
        }
    assert "uq_memory_key_scope_null" in names, "index must land in the repair run"


def test_ambiguous_duplicate_rows_remain_a_manual_conflict(tmp_path: Path, engine: Any) -> None:
    """Neither row anchors the canonical path: no silent winner, no data loss.

    The reviewer's ambiguity requirement: rows are retained with explicit
    manual-resolution guidance and no index is created over them.
    """
    base = tmp_path / "memory"
    _write_topic(base, "global", None, "shared")
    topic = base / "global" / "wiki" / "global" / "shared.md"
    _seed_duplicate_global_rows(
        base,
        engine,
        "shared",
        canonical_path=str(topic.with_name("a.md")),
        stale_paths=(str(topic.with_name("b.md")),),
    )

    service = MemoryReconciliationService(base, engine)
    report = service.apply()

    assert report.records[0].actions == (RepairAction.CONFLICT,)
    assert report.records[0].finding.kind == "duplicate_database_identity"
    assert "manually" in report.records[0].finding.message
    assert len(_rows(engine)) == 2, "ambiguous duplicates must never be deleted"
    with engine.connect() as conn:
        names = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list('memory_metadata')").fetchall()
        }
    assert "uq_memory_key_scope_null" not in names


def test_duplicate_federated_rows_are_discovered_and_deduped(tmp_path: Path, engine: Any) -> None:
    """Federated duplicates are covered by the same warning — and the repair.

    The federated container was never scanned before, so its NULL-scope rows
    could never even be reported, let alone repaired.
    """
    base = tmp_path / "memory"
    topic = _write_topic(base, "federated", None, "shared")
    with engine.connect() as conn:
        conn.exec_driver_sql("DROP INDEX IF EXISTS uq_memory_key_scope_null")
        conn.commit()
    with sessionmaker(bind=engine)() as db:
        db.add(
            MemoryMetadataModel(
                id=str(uuid.uuid4()),
                key="shared",
                memory_type="reference",
                scope="federated",
                scope_id=None,
                file_path=str(topic),
                tags="",
            )
        )
        db.add(
            MemoryMetadataModel(
                id=str(uuid.uuid4()),
                key="shared",
                memory_type="reference",
                scope="federated",
                scope_id=None,
                file_path=str(topic.with_name("stale.md")),
                tags="",
            )
        )
        db.commit()

    service = MemoryReconciliationService(base, engine)
    dry = service.plan()
    assert any(
        RepairAction.DEDUPE_METADATA in record.actions
        for record in dry.records
        if record.identity is not None and record.identity.scope == "federated"
    ), "federated topics must be discovered by the scan"

    _report = service.apply()
    remaining = _rows(engine)
    assert len(remaining) == 1
    assert remaining[0].scope == "federated"
    assert remaining[0].file_path == str(topic)
    with engine.connect() as conn:
        names = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list('memory_metadata')").fetchall()
        }
    assert "uq_memory_key_scope_null" in names
    federated_index = base / "federated" / "wiki" / "index.md"
    assert federated_index.exists(), "federated index entries are rebuilt"


def test_unmapped_duplicate_rows_conflict_without_a_canonical_topic(
    tmp_path: Path, engine: Any
) -> None:
    """Duplicates whose topic file is gone must still be reported (P2-1).

    Planning is filesystem-first, so a NULL-scope identity with no surviving
    canonical topic is invisible to it — repair used to exit 0 with total=0
    while the duplicate rows stayed and the migrator kept skipping the index.
    Every such identity must surface as an actionable conflict naming manual
    resolution, with rows preserved.
    """
    base = tmp_path / "memory"
    with engine.connect() as conn:
        conn.exec_driver_sql("DROP INDEX IF EXISTS uq_memory_key_scope_null")
        conn.commit()
    with sessionmaker(bind=engine)() as db:
        for scope, path in (
            ("global", "/gone/global-a.md"),
            ("global", "/gone/global-b.md"),
            ("federated", "/gone/federated-a.md"),
            ("federated", "/gone/federated-b.md"),
        ):
            db.add(
                MemoryMetadataModel(
                    id=str(uuid.uuid4()),
                    key="orphan" if scope == "global" else "fed-orphan",
                    memory_type="reference",
                    scope=scope,
                    scope_id=None,
                    file_path=path,
                    tags="",
                )
            )
        db.commit()

    service = MemoryReconciliationService(base, engine)
    plan = service.plan()
    conflicts = [
        record
        for record in plan.records
        if record.finding is not None and record.finding.kind == "duplicate_database_identity"
    ]
    assert [record.identity.scope for record in conflicts] == ["federated", "global"]
    for record in conflicts:
        assert record.actions == (RepairAction.CONFLICT,)
        assert "manually" in record.finding.message or "restore" in record.finding.message
        assert "no canonical topic" in record.finding.message

    report = service.apply()
    assert report.counts["skipped"] == 2, "both conflicts survive apply untouched"
    assert report.has_unresolved is True, "CLI maps this to exit 1"
    assert len(_rows(engine)) == 4, "no row is ever deleted without a topic anchor"


def test_dedupe_survives_mixed_naive_and_null_timestamps(tmp_path: Path, engine: Any) -> None:
    """Mixed naive/aware/NULL ``updated_at`` must not crash dedupe (P2-2).

    SQLite stores naive datetimes; legacy duplicate rows can mix naive,
    aware and NULL values, and comparing any of them with the tz-aware
    ``_MIN_DT`` floor used to raise ``TypeError`` mid-repair, leaving both
    rows and the index absent. The survivor pick must normalize first, so
    the newest row wins and the index lands in the same run.
    """
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "shared")
    _seed_duplicate_global_rows(
        base,
        engine,
        "shared",
        canonical_path=str(topic),
        stale_paths=(str(topic.with_name("stale.md")),),
    )
    with sessionmaker(bind=engine)() as db:
        db.execute(
            MemoryMetadataModel.__table__.update()
            .where(MemoryMetadataModel.file_path == str(topic))
            .values(updated_at=datetime(2026, 7, 1, 10, 0))
        )
        db.execute(
            MemoryMetadataModel.__table__.update()
            .where(MemoryMetadataModel.file_path == str(topic.with_name("stale.md")))
            .values(updated_at=None)
        )
        db.commit()
        survivor_id = (
            db.query(MemoryMetadataModel)
            .filter(MemoryMetadataModel.file_path == str(topic))
            .one()
            .id
        )

    report = MemoryReconciliationService(base, engine).apply()

    assert report.counts["dedupe_metadata"] == 1
    remaining = _rows(engine)
    assert len(remaining) == 1
    assert remaining[0].id == survivor_id, "newest (only dated) row survives"
    with engine.connect() as conn:
        names = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list('memory_metadata')").fetchall()
        }
    assert "uq_memory_key_scope_null" in names


def test_dedupe_tiebreak_picks_the_maximum_id_at_equal_normalized_time(
    tmp_path: Path, engine: Any
) -> None:
    """Equal normalized ``updated_at`` falls back to the ``id`` tie-break.

    Both duplicate rows anchor the canonical topic path with identical
    timestamps, so survivor selection must actually compare both ids and
    keep the documented maximum. Ids are seeded deterministically before
    insert — mutating live primary keys after the fact races SQLite's
    UNIQUE flush (review P2-2).
    """
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "shared")
    with engine.connect() as conn:
        conn.exec_driver_sql("DROP INDEX IF EXISTS uq_memory_key_scope_null")
        conn.commit()
    with sessionmaker(bind=engine)() as db:
        for row_id in (
            "11111111-1111-1111-1111-111111111111",
            "99999999-9999-9999-9999-999999999999",
        ):
            db.add(
                MemoryMetadataModel(
                    id=row_id,
                    key="shared",
                    memory_type="reference",
                    scope="global",
                    scope_id=None,
                    file_path=str(topic),
                    tags="",
                )
            )
        db.execute(
            MemoryMetadataModel.__table__.update().values(updated_at=datetime(2026, 7, 1, 10, 0))
        )
        db.commit()

    report = MemoryReconciliationService(base, engine).apply()

    assert report.counts["dedupe_metadata"] == 1
    remaining = _rows(engine)
    assert len(remaining) == 1
    assert remaining[0].id == "99999999-9999-9999-9999-999999999999"
    assert remaining[0].file_path == str(topic)


def test_foreign_path_duplicate_clears_in_one_repair_run(tmp_path: Path, engine: Any) -> None:
    """A dedupe-freed path conflict must clear in the same run (review P3).

    Topic X's stale duplicate row sits on topic Y's canonical path. The
    pre-mutation snapshot plans Y as ``ambiguous_database_path`` while X
    dedupes; without a re-plan, Y needs a second identical repair run. One
    run must now clear both.
    """
    base = tmp_path / "memory"
    topic_x = _write_topic(base, "global", None, "x-shared")
    topic_y = _write_topic(base, "global", None, "y-victim")
    _seed_duplicate_global_rows(
        base,
        engine,
        "x-shared",
        canonical_path=str(topic_x),
        stale_paths=(str(topic_y),),
    )

    report = MemoryReconciliationService(base, engine).apply()

    assert report.counts["skipped"] == 0, f"conflicts remained: {report.records}"
    rows = {row.key: row for row in _rows(engine)}
    assert set(rows) == {"x-shared", "y-victim"}, "both topics keep exactly one row"
    assert rows["y-victim"].file_path == str(topic_y)
    with engine.connect() as conn:
        names = {
            row[1]
            for row in conn.exec_driver_sql("PRAGMA index_list('memory_metadata')").fetchall()
        }
    assert "uq_memory_key_scope_null" in names


def test_replanned_topic_lock_blocks_concurrent_store(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each phase holds one topic lock at a time, and Phase 2 re-acquires it.

    Topic X's stale duplicate row sits on topic Y's canonical path, so Y
    plans a row-state conflict and is repaired only by the second-pass
    re-plan. That re-plan used to run without Y's topic lock, letting a
    concurrent ``MemoryService.store()`` interleave: the Markdown stayed
    new while SQLite and the index kept the pre-store projection. The
    store must block against the replan and every surface must finish
    describing the newest content.
    """
    base = tmp_path / "memory"
    topic_x = _write_topic(base, "global", None, "x-shared")
    topic_y = _write_topic(base, "global", None, "y-victim", body="original")
    _seed_duplicate_global_rows(
        base,
        engine,
        "x-shared",
        canonical_path=str(topic_x),
        stale_paths=(str(topic_y),),
    )
    with sessionmaker(bind=engine)() as db:
        db.add(
            MemoryMetadataModel(
                id=str(uuid.uuid4()),
                key="y-victim",
                memory_type="reference",
                scope="global",
                scope_id=None,
                file_path=str(topic_y),
                tags="",
            )
        )
        db.commit()

    repair = MemoryReconciliationService(base, engine)
    store = MemoryService(base, engine)
    replan_started = threading.Event()
    store_returned = threading.Event()
    blocked_during_replan = threading.Event()

    original_repair_metadata = repair._repair_metadata

    def paused_repair_metadata(topic: Any, action: RepairAction) -> None:
        if (
            topic.identity is not None
            and topic.identity.key == "y-victim"
            and not replan_started.is_set()
        ):
            replan_started.set()
            # Hold the replan open long enough for the concurrent store to
            # reach the topic flock; it must still be blocked here.
            time.sleep(1.5)
            if not store_returned.is_set():
                blocked_during_replan.set()
        original_repair_metadata(topic, action)

    monkeypatch.setattr(repair, "_repair_metadata", paused_repair_metadata)

    def run_repair() -> None:
        repair.apply()

    def run_store() -> None:
        replan_started.wait(timeout=10)
        asyncio.run(
            store.store(
                content="concurrent new content",
                scope="global",
                memory_type="reference",
                key="y-victim",
            )
        )
        store_returned.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run_repair), pool.submit(run_store)]
        for future in futures:
            future.result(timeout=30)

    assert blocked_during_replan.is_set(), "store did not block on the replanned topic"

    file_text = topic_y.read_text(encoding="utf-8")
    assert "concurrent new content" in file_text
    file_latest = (
        max(line for line in file_text.splitlines() if line.startswith("## 20"))
        .lstrip("# ")
        .strip()
    )
    file_latest_at = datetime.strptime(file_latest, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc
    )

    row = next(row for row in _rows(engine) if row.key == "y-victim")
    row_updated_at = row.updated_at
    assert row_updated_at is not None
    assert row_updated_at.replace(tzinfo=timezone.utc) >= file_latest_at

    index_text = (base / "global" / "wiki" / "index.md").read_text(encoding="utf-8")
    y_lines = [line for line in index_text.splitlines() if "[y-victim]" in line]
    assert len(y_lines) == 1
    assert f"updated:{file_latest}" in y_lines[0]


def test_unmapped_duplicate_scan_orders_across_scope_id_nullness(
    tmp_path: Path, engine: Any
) -> None:
    """Identities differing only in ``scope_id`` nullness still sort (review P3).

    The no-topic duplicate scan used dataclass ordering on
    ``MemoryIdentity``, so two rows sharing key and scope with one NULL
    and one string ``scope_id`` raised ``TypeError`` inside ``plan()``
    instead of reporting.
    """
    base = tmp_path / "memory"
    with sessionmaker(bind=engine)() as db:
        db.add(
            MemoryMetadataModel(
                id="11111111-1111-1111-1111-111111111111",
                key="shared",
                memory_type="reference",
                scope="global",
                scope_id=None,
                file_path=str(base / "global" / "wiki" / "global" / "gone-null.md"),
                tags="",
            )
        )
        db.add(
            MemoryMetadataModel(
                id="99999999-9999-9999-9999-999999999999",
                key="shared",
                memory_type="reference",
                scope="global",
                scope_id="legacy-nonnull",
                file_path=str(base / "global" / "wiki" / "global" / "gone-str.md"),
                tags="",
            )
        )
        db.commit()

    report = MemoryReconciliationService(base, engine).plan()

    assert report.summary_text().startswith("memory_repair mode=dry-run")
    assert report.counts["total"] == 0


def test_unexpected_failure_does_not_rollback_other_records(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    _write_topic(base, "global", None, "a-good")
    _write_topic(base, "global", None, "z-fails")
    service = MemoryReconciliationService(base, engine)
    original = service._repair_metadata

    def fail_last(topic: Any, action: RepairAction) -> None:
        if topic.identity.key == "z-fails":
            raise RuntimeError("injected")
        original(topic, action)

    monkeypatch.setattr(service, "_repair_metadata", fail_last)

    with pytest.raises(MemoryReconciliationError) as caught:
        service.apply()

    assert caught.value.report.counts["repaired"] == 1
    assert caught.value.report.counts["failed"] == 1
    assert [row.key for row in _rows(engine)] == ["a-good"]


def test_concurrent_store_and_repair_converge_without_duplicate_identity(
    tmp_path: Path, engine: Any
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "concurrent", body="original")
    repair = MemoryReconciliationService(base, engine)
    store = MemoryService(base, engine)
    barrier = Barrier(2)

    def run_repair() -> None:
        barrier.wait()
        repair.apply()

    def run_store() -> None:
        barrier.wait()
        asyncio.run(
            store.store(
                content="concurrent append",
                scope="global",
                memory_type="reference",
                key="concurrent",
            )
        )

    import asyncio

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run_repair), pool.submit(run_store)]
        for future in futures:
            future.result(timeout=10)

    assert len(_rows(engine)) == 1
    assert "original" in topic.read_text(encoding="utf-8")
    assert "concurrent append" in topic.read_text(encoding="utf-8")
    index = base / "global" / "wiki" / "index.md"
    assert index.read_text(encoding="utf-8").count("[concurrent]") == 1


def test_apply_handles_more_notes_than_rlimit_nofile(tmp_path: Path) -> None:
    """Repair succeeds when note count exceeds the process soft NOFILE limit (#1996)."""
    import subprocess
    import sys

    script = """
import resource, sys, uuid
from pathlib import Path
from sqlalchemy import create_engine
from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

base = Path(sys.argv[1]) / "memory"
db_path = Path(sys.argv[1]) / "metadata.db"
engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
Base.metadata.create_all(engine)

soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
target_soft = 128
resource.setrlimit(resource.RLIMIT_NOFILE, (target_soft, hard))
topic_dir = base / "global" / "wiki" / "global"
topic_dir.mkdir(parents=True, exist_ok=True)
count = target_soft + 32
for i in range(count):
    (topic_dir / f"note-{i:04d}.md").write_text(
        f"# note-{i:04d}\\n"
        f"<!-- id: {uuid.uuid4()} | scope: global | type: reference | tags: bulk -->\\n\\n"
        f"## 2026-07-15T01:00:00Z\\nBody {i}\\n",
        encoding="utf-8",
    )

report = MemoryReconciliationService(base, engine).apply()
assert report.counts["repaired"] == count, report.summary_text()
assert report.counts["failed"] == 0, report.summary_text()
engine.dispose()
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_repair_index_batch_reparses_topic_replaced_after_lock_release(
    tmp_path: Path, engine: Any
) -> None:
    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "raced-topic", body="old")
    service = MemoryReconciliationService(base, engine)
    candidate = service._candidate_from_record(service.plan().records[0])
    parsed = service._parse_candidate(candidate, ())
    assert not isinstance(parsed, RepairRecord)
    stale_fp = service._file_fingerprint(topic_path)
    assert stale_fp is not None

    index = base / "global" / "wiki" / "index.md"
    tmp_file = topic_path.parent / ".raced-topic.tmp"
    tmp_file.write_text(topic_path.read_text(encoding="utf-8") + "\nnew\n", encoding="utf-8")
    tmp_file.replace(topic_path)

    skipped = service._repair_index_batch([parsed], {parsed.identity: stale_fp})
    assert skipped == {}
    index_text = index.read_text(encoding="utf-8")
    assert "[raced-topic](global/raced-topic.md)" in index_text
    assert "tags:one,two" in index_text
    current = service._parse_candidate(candidate, ())
    assert not isinstance(current, RepairRecord)
    assert f"~{current.index_token_estimate}tok" in index_text


def test_repair_index_batch_preserves_row_timestamps_for_replaced_lenient_topic(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from sqlalchemy.orm import sessionmaker

    from cli_agent_orchestrator.clients.database import MemoryMetadataModel
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_parser_lenient", lambda: True)
    base = tmp_path / "memory"
    memory_id = str(uuid.uuid4())
    topic_path = base / "global" / "wiki" / "global" / "lenient-raced.md"
    topic_path.parent.mkdir(parents=True, exist_ok=True)
    topic_path.write_text(
        f"# lenient-raced\n"
        f"<!-- id: {memory_id} | scope: global | type: reference | tags: one -->\n"
        "old body\n",
        encoding="utf-8",
    )
    row_created = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    row_updated = datetime(2024, 6, 7, 8, 9, 10, tzinfo=timezone.utc)
    session_factory = sessionmaker(bind=engine)
    with session_factory() as session:
        session.add(
            MemoryMetadataModel(
                id=memory_id,
                key="lenient-raced",
                scope="global",
                scope_id=None,
                memory_type="reference",
                tags="one",
                file_path=str(topic_path),
                token_estimate=10,
                created_at=row_created,
                updated_at=row_updated,
            )
        )
        session.commit()

    service = MemoryReconciliationService(base, engine)
    rows_by_identity, _ = service._row_maps(service._load_rows())
    candidate = service._candidate_from_record(service.plan().records[0])
    parsed = service._parse_candidate(
        candidate, rows_by_identity.get(MemoryIdentity("lenient-raced", "global", None), ())
    )
    assert not isinstance(parsed, RepairRecord)
    stale_fp = service._file_fingerprint(topic_path)
    assert stale_fp is not None

    tmp_file = topic_path.parent / ".lenient-raced.tmp"
    tmp_file.write_text(
        topic_path.read_text(encoding="utf-8").replace("old body", "new body"),
        encoding="utf-8",
    )
    tmp_file.replace(topic_path)

    skipped = service._repair_index_batch(
        [parsed],
        {parsed.identity: stale_fp},
        rows_by_identity,
    )
    assert skipped == {}
    index_text = (base / "global" / "wiki" / "index.md").read_text(encoding="utf-8")
    assert "2024-06-07T08:09:10Z" in index_text


def test_apply_index_batch_preserves_row_timestamps_for_replaced_lenient_topic(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_parser_lenient", lambda: True)
    base = tmp_path / "memory"
    memory_id = str(uuid.uuid4())
    topic_path = base / "global" / "wiki" / "global" / "lenient-apply.md"
    topic_path.parent.mkdir(parents=True, exist_ok=True)
    topic_path.write_text(
        f"# lenient-apply\n"
        f"<!-- id: {memory_id} | scope: global | type: reference | tags: one -->\n"
        "old body\n",
        encoding="utf-8",
    )
    row_created = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    row_updated = datetime(2024, 6, 7, 8, 9, 10, tzinfo=timezone.utc)
    with sessionmaker(bind=engine)() as session:
        session.add(
            MemoryMetadataModel(
                id=memory_id,
                key="lenient-apply",
                scope="global",
                scope_id=None,
                memory_type="reference",
                tags="one",
                file_path=str(topic_path),
                token_estimate=10,
                created_at=row_created,
                updated_at=row_updated,
            )
        )
        session.commit()

    service = MemoryReconciliationService(base, engine)
    real_batch = service._repair_index_batch

    def racing_batch(
        topics: Any, expected_fingerprints: Any = None, rows_by_identity: Any = None
    ) -> Any:
        tmp_file = topic_path.parent / ".lenient-apply.tmp"
        tmp_file.write_text(
            topic_path.read_text(encoding="utf-8").replace("old body", "new body"),
            encoding="utf-8",
        )
        tmp_file.replace(topic_path)
        return real_batch(topics, expected_fingerprints, rows_by_identity)

    monkeypatch.setattr(service, "_repair_index_batch", racing_batch)
    report = service.apply()

    assert report.counts["failed"] == 0
    index_text = (base / "global" / "wiki" / "index.md").read_text(encoding="utf-8")
    assert "2024-06-07T08:09:10Z" in index_text


def test_repair_index_batch_reports_skipped_when_replaced_topic_is_unparsable(
    tmp_path: Path, engine: Any
) -> None:
    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "raced-topic", body="old")
    service = MemoryReconciliationService(base, engine)
    candidate = service._candidate_from_record(service.plan().records[0])
    parsed = service._parse_candidate(candidate, ())
    assert not isinstance(parsed, RepairRecord)
    stale_fp = service._file_fingerprint(topic_path)
    assert stale_fp is not None
    topic_path.write_text("# wrong-heading\n", encoding="utf-8")

    skipped = service._repair_index_batch([parsed], {parsed.identity: stale_fp})
    assert parsed.identity in skipped
    assert skipped[parsed.identity].status == "skipped"
    assert skipped[parsed.identity].finding is not None


def test_apply_index_batch_reparses_compile_rewrite(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "compiled-topic", body="old")
    service = MemoryReconciliationService(base, engine)
    real_batch = service._repair_index_batch

    def racing_batch(
        topics: Any, expected_fingerprints: Any = None, rows_by_identity: Any = None
    ) -> Any:
        # Simulate a background compile replacing the topic after Phase 1
        # released its topic lock; compile never updates index.md.
        tmp = topic_path.parent / ".compiled-topic.tmp"
        tmp.write_text(
            topic_path.read_text(encoding="utf-8").replace("old", "compiled output"),
            encoding="utf-8",
        )
        tmp.replace(topic_path)
        return real_batch(topics, expected_fingerprints, rows_by_identity)

    monkeypatch.setattr(service, "_repair_index_batch", racing_batch)
    report = service.apply()

    assert report.counts["failed"] == 0
    assert report.records[0].status == "repaired"
    index_text = (base / "global" / "wiki" / "index.md").read_text(encoding="utf-8")
    assert "[compiled-topic](global/compiled-topic.md)" in index_text
    current = service._parse_candidate(service._candidate_from_record(report.records[0]), ())
    assert not isinstance(current, RepairRecord)
    assert f"~{current.index_token_estimate}tok" in index_text


def test_apply_index_batch_reports_skipped_when_replaced_topic_is_unparsable(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "raced-topic", body="old")
    service = MemoryReconciliationService(base, engine)
    real_batch = service._repair_index_batch

    def corrupting_batch(
        topics: Any, expected_fingerprints: Any = None, rows_by_identity: Any = None
    ) -> Any:
        topic_path.write_text("# wrong-heading\n", encoding="utf-8")
        return real_batch(topics, expected_fingerprints, rows_by_identity)

    monkeypatch.setattr(service, "_repair_index_batch", corrupting_batch)
    report = service.apply()

    assert report.counts["skipped"] == 1
    assert report.records[0].status == "skipped"
    assert not (base / "global" / "wiki" / "index.md").exists()


def test_apply_keeps_projection_of_topic_that_becomes_unparsable_during_index_batch(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text

    from cli_agent_orchestrator.services import memory_entities

    monkeypatch.setattr(memory_entities, "configuration", lambda: (True, {}))
    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "raced-topic", body="PR #42")
    service = MemoryReconciliationService(base, engine)
    service.apply()
    (base / "global" / "wiki" / "index.md").unlink()
    real_batch = service._repair_index_batch

    def corrupting_batch(
        topics: Any, expected_fingerprints: Any = None, rows_by_identity: Any = None
    ) -> Any:
        topic_path.write_text("# wrong-heading\nPR #42\n", encoding="utf-8")
        return real_batch(topics, expected_fingerprints, rows_by_identity)

    monkeypatch.setattr(service, "_repair_index_batch", corrupting_batch)
    report = service.apply()

    assert [record.status for record in report.records] == ["skipped"]
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT key, entity_id FROM memory_mentions")).fetchall()
    assert rows == [("raced-topic", "pr:42")]


def test_apply_omits_topic_deleted_before_projection_reads(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text

    from cli_agent_orchestrator.services import memory_entities, settings_service

    monkeypatch.setattr(memory_entities, "configuration", lambda: (True, {}))
    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: True)
    base = tmp_path / "memory"
    _write_topic(base, "global", None, "kept-note", body="PR #42")
    deleted_path = _write_topic(base, "global", None, "deleted-note", body="PR #7")
    service = MemoryReconciliationService(base, engine)
    real_batch = service._repair_index_batch

    def deleting_batch(
        topics: Any, expected_fingerprints: Any = None, rows_by_identity: Any = None
    ) -> Any:
        skipped = real_batch(topics, expected_fingerprints, rows_by_identity)
        deleted_path.unlink()
        return skipped

    monkeypatch.setattr(service, "_repair_index_batch", deleting_batch)
    report = service.apply()

    assert report.counts["failed"] == 0
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT key, entity_id FROM memory_mentions")).fetchall()
    assert rows == [("kept-note", "pr:42")]


def test_apply_does_not_report_topic_forgotten_before_index_batch_as_unreadable(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    _write_topic(base, "global", None, "kept-note")
    forgotten_path = _write_topic(base, "global", None, "forgotten-note")
    service = MemoryReconciliationService(base, engine)
    real_batch = service._repair_index_batch

    def forgetting_batch(
        topics: Any, expected_fingerprints: Any = None, rows_by_identity: Any = None
    ) -> Any:
        forgotten_path.unlink()
        return real_batch(topics, expected_fingerprints, rows_by_identity)

    monkeypatch.setattr(service, "_repair_index_batch", forgetting_batch)
    report = service.apply()

    assert not report.has_unresolved
    index_text = (base / "global" / "wiki" / "index.md").read_text(encoding="utf-8")
    assert "[kept-note]" in index_text
    assert "[forgotten-note]" not in index_text


@pytest.mark.parametrize("deleted_during", ["plan", "phase1", "phase2"])
def test_repair_does_not_report_topic_forgotten_before_it_is_read(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch, deleted_during: str
) -> None:
    from contextlib import contextmanager

    base = tmp_path / "memory"
    kept_path = _write_topic(base, "global", None, "kept-note")
    forgotten_path = _write_topic(base, "global", None, "zz-forgotten-note")
    if deleted_during == "phase2":
        # A stale kept-note row on this path defers the topic to Phase 2.
        _seed_duplicate_global_rows(
            base,
            engine,
            "kept-note",
            canonical_path=str(kept_path),
            stale_paths=(str(forgotten_path),),
        )
    service = MemoryReconciliationService(base, engine)
    real_load_rows = service._load_rows
    real_topic_lock = service._topic_lock
    delete_on_lock = {"phase1": 1, "phase2": 2}.get(deleted_during)
    locks = 0

    def forgetting_load_rows() -> Any:
        # plan() lists the topics, then loads rows, then reads each topic.
        if deleted_during == "plan":
            forgotten_path.unlink(missing_ok=True)
        return real_load_rows()

    @contextmanager
    def forgetting_lock(path: Path):
        nonlocal locks
        with real_topic_lock(path) as contended:
            if path == forgotten_path:
                locks += 1
                if locks == delete_on_lock:
                    forgotten_path.unlink()
            yield contended

    monkeypatch.setattr(service, "_load_rows", forgetting_load_rows)
    monkeypatch.setattr(service, "_topic_lock", forgetting_lock)
    report = service.apply()

    assert not forgotten_path.exists()
    assert not report.has_unresolved
    assert [record.identity.key for record in report.records if record.identity] == ["kept-note"]


def test_apply_waits_for_a_topic_lock_another_writer_holds(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "busy-note", tags="old")
    lock_path = topic_path.parent / f".{topic_path.stem}.lock"
    service = MemoryReconciliationService(base, engine)
    real_flock = fcntl.flock
    repair_is_waiting = threading.Event()

    def observed_flock(fd: Any, operation: int) -> None:
        if operation == fcntl.LOCK_EX and getattr(fd, "name", None) == str(lock_path):
            repair_is_waiting.set()
        real_flock(fd, operation)

    with ThreadPoolExecutor(max_workers=1) as pool, lock_path.open("w") as writer:
        real_flock(writer, fcntl.LOCK_EX)
        monkeypatch.setattr(fcntl, "flock", observed_flock)
        repair = pool.submit(service.apply)
        try:
            assert repair_is_waiting.wait(timeout=10), "repair did not wait for the held lock"
            with pytest.raises(FutureTimeoutError):
                repair.result(timeout=0.2)
            assert _rows(engine) == []
            _write_topic(base, "global", None, "busy-note", tags="new")
        finally:
            real_flock(writer, fcntl.LOCK_UN)
        report = repair.result(timeout=10)

    assert not report.has_unresolved
    assert [row.tags for row in _rows(engine)] == ["new"]


def test_apply_reports_added_heading_after_metadata_race_retry(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "undated-note")
    lines = topic_path.read_text(encoding="utf-8").splitlines(keepends=True)
    topic_path.write_text(
        "".join(line for line in lines if not line.startswith("## ")), encoding="utf-8"
    )
    service = MemoryReconciliationService(base, engine)
    real_repair_metadata = service._repair_metadata
    calls = 0

    def racing_metadata(topic: Any, action: RepairAction) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _MetadataIdentityAppeared("row appeared")
        real_repair_metadata(topic, action)

    monkeypatch.setattr(service, "_repair_metadata", racing_metadata)
    report = service.apply(add_headings=True)

    assert calls == 2
    assert topic_path.with_suffix(".md.bak").exists()
    record = report.records[0]
    assert record.status == "repaired"
    assert record.actions[0] == RepairAction.INDEX_WITH_FALLBACK_DATES
    assert record.finding is not None and "backed-up heading was added" in record.finding.message


def test_startup_repair_error_logs_oserror_errno(
    monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    import errno
    import logging
    import os

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import memory_reconciliation

    def fail_emfile() -> None:
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    monkeypatch.setattr(memory_reconciliation, "reconcile_memory_startup", fail_emfile)
    with caplog.at_level(logging.ERROR):
        api_main._reconcile_memory_at_startup()

    assert f"errno {errno.EMFILE}" in caplog.text
    assert os.strerror(errno.EMFILE) in caplog.text


def test_failed_record_includes_oserror_errno() -> None:
    import errno
    import os

    record = RepairRecord(
        identity=MemoryIdentity("alpha", "global"),
        file_path="/tmp/alpha.md",
        actions=(RepairAction.UPDATE_METADATA,),
        status="planned",
    )
    failed = MemoryReconciliationService._failed_record(
        record, OSError(errno.EMFILE, os.strerror(errno.EMFILE))
    )
    assert failed.actions == (RepairAction.UPDATE_METADATA, RepairAction.FAILED)
    assert failed.status == "failed"
    assert failed.finding is not None
    assert f"errno {errno.EMFILE}" in failed.finding.message
    assert os.strerror(errno.EMFILE) in failed.finding.message


@pytest.mark.parametrize("trigger", ["contended", "fingerprint", "row_appeared"])
def test_apply_reloads_rows_under_topic_lock_for_all_race_triggers(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    from contextlib import contextmanager

    base = tmp_path / "memory"
    topic_path = _write_topic(base, "global", None, "raced-topic", body="v1")
    service = MemoryReconciliationService(base, engine)
    real_load_rows = service._load_rows
    real_topic_lock = service._topic_lock
    real_fp = service._file_fingerprint
    load_calls = 0
    fp_calls = 0

    def counting_load_rows() -> list[Any]:
        nonlocal load_calls
        load_calls += 1
        return real_load_rows()

    def insert_row_mid_race() -> None:
        with sessionmaker(bind=engine)() as db:
            db.add(
                MemoryMetadataModel(
                    id=str(uuid.uuid4()),
                    key="raced-topic",
                    memory_type="reference",
                    scope="global",
                    scope_id=None,
                    file_path=str(topic_path),
                    tags="",
                )
            )
            db.commit()

    @contextmanager
    def maybe_contended_lock(path: Path):
        with real_topic_lock(path) as contended:
            if trigger == "row_appeared":
                insert_row_mid_race()
            yield True if trigger == "contended" else contended

    def maybe_changed_fp(path: Path):
        nonlocal fp_calls
        fp_calls += 1
        fp = real_fp(path)
        if trigger == "fingerprint" and fp_calls == 2 and fp is not None:
            return (fp[0], fp[1], fp[2] + 1, fp[3])
        return fp

    monkeypatch.setattr(service, "_load_rows", counting_load_rows)
    monkeypatch.setattr(service, "_topic_lock", maybe_contended_lock)
    monkeypatch.setattr(service, "_file_fingerprint", maybe_changed_fp)

    report = service.apply()
    # plan() + apply() initial load + one reload under the topic lock.
    assert load_calls == 3
    assert report.counts["failed"] == 0


def test_apply_resyncs_mentions_changed_or_deleted_during_entity_rebuild(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text

    from cli_agent_orchestrator.services import memory_entities

    monkeypatch.setenv("CAO_MEMORY_ENTITIES", "1")
    monkeypatch.setattr(memory_entities, "configuration", lambda: (True, {}))
    base = tmp_path / "memory"
    updated_path = _write_topic(base, "global", None, "updated-note", body="plain text")
    deleted_path = _write_topic(base, "global", None, "deleted-note", body="PR #42")
    service = MemoryReconciliationService(base, engine)
    real_rebuild = memory_entities.rebuild

    def racing_rebuild(db_engine: Any, topics: Any, preserved: Any = None) -> None:
        # Simulate concurrent store() updating updated-note and forget() removing
        # deleted-note between Phase 3 reads and rebuild()'s DELETE+INSERT.
        updated_tmp = updated_path.parent / ".updated-note.tmp"
        updated_tmp.write_text(
            updated_path.read_text(encoding="utf-8").replace("plain text", "PR #42"),
            encoding="utf-8",
        )
        updated_tmp.replace(updated_path)
        deleted_path.unlink()
        real_rebuild(db_engine, topics, preserved=preserved)

    real_forget_topic = memory_entities.forget_topic
    lock_held_during_forget: list[bool] = []

    def checking_forget_topic(db_engine: Any, scope: str, scope_id: str | None, key: str) -> None:
        if key == "deleted-note":
            lock_path = deleted_path.parent / f".{deleted_path.stem}.lock"
            with lock_path.open("r+") as lock_fd:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_held_during_forget.append(True)
                else:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    lock_held_during_forget.append(False)
        real_forget_topic(db_engine, scope, scope_id, key)

    monkeypatch.setattr(memory_entities, "rebuild", racing_rebuild)
    monkeypatch.setattr(memory_entities, "forget_topic", checking_forget_topic)
    service.apply()

    assert lock_held_during_forget == [True]
    with engine.connect() as conn:
        rows = set(conn.execute(text("SELECT key, entity_id FROM memory_mentions")).fetchall())
    assert rows == {("updated-note", "pr:42")}


def test_phase2_failed_record_keeps_replanned_actions(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic_x = _write_topic(base, "global", None, "x-shared")
    topic_y = _write_topic(base, "global", None, "y-victim", body="original")
    _seed_duplicate_global_rows(
        base,
        engine,
        "x-shared",
        canonical_path=str(topic_x),
        stale_paths=(str(topic_y),),
    )
    service = MemoryReconciliationService(base, engine)
    real_repair_metadata = service._repair_metadata

    def selective_boom(topic: Any, action: Any) -> None:
        if topic.identity.key == "y-victim":
            raise RuntimeError("metadata write failed")
        real_repair_metadata(topic, action)

    monkeypatch.setattr(service, "_repair_metadata", selective_boom)
    with pytest.raises(MemoryReconciliationError) as caught:
        service.apply()

    y_records = [
        r for r in caught.value.report.records if r.identity and r.identity.key == "y-victim"
    ]
    assert len(y_records) == 1
    assert RepairAction.CREATE_METADATA in y_records[0].actions
    assert y_records[0].actions[-1] == RepairAction.FAILED
    assert RepairAction.CONFLICT not in y_records[0].actions


def test_phase2_metadata_identity_appeared_retries_replan(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic_x = _write_topic(base, "global", None, "x-shared")
    topic_y = _write_topic(base, "global", None, "y-victim", body="original")
    _seed_duplicate_global_rows(
        base,
        engine,
        "x-shared",
        canonical_path=str(topic_x),
        stale_paths=(str(topic_y),),
    )
    service = MemoryReconciliationService(base, engine)
    real_repair_metadata = service._repair_metadata
    injected = {"done": False}

    def racing_metadata(topic: Any, action: RepairAction) -> None:
        if (
            topic.identity.key == "y-victim"
            and action == RepairAction.CREATE_METADATA
            and not injected["done"]
        ):
            injected["done"] = True
            with sessionmaker(bind=engine)() as db:
                db.add(
                    MemoryMetadataModel(
                        id=str(uuid.uuid4()),
                        key="y-victim",
                        memory_type="reference",
                        scope="global",
                        scope_id=None,
                        file_path=str(topic.file_path),
                        tags="",
                    )
                )
                db.commit()
        real_repair_metadata(topic, action)

    monkeypatch.setattr(service, "_repair_metadata", racing_metadata)
    report = service.apply()

    assert injected["done"] is True
    assert report.counts["failed"] == 0
    y_records = [r for r in report.records if r.identity and r.identity.key == "y-victim"]
    assert len(y_records) == 1
    assert y_records[0].status == "repaired"
    assert {row.key for row in _rows(engine)} == {"x-shared", "y-victim"}


def test_phase2_contended_reload_refreshes_rows(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    base = tmp_path / "memory"
    topic_x = _write_topic(base, "global", None, "x-shared")
    topic_y = _write_topic(base, "global", None, "y-victim", body="original")
    _seed_duplicate_global_rows(
        base,
        engine,
        "x-shared",
        canonical_path=str(topic_x),
        stale_paths=(str(topic_y),),
    )
    service = MemoryReconciliationService(base, engine)
    real_load_rows = service._load_rows
    real_topic_lock = service._topic_lock
    load_calls = 0
    y_locks = 0

    def counting_load_rows() -> list[Any]:
        nonlocal load_calls
        load_calls += 1
        return real_load_rows()

    @contextmanager
    def contesting_lock(path: Path):
        nonlocal y_locks
        with real_topic_lock(path) as contended:
            if path.name == "y-victim.md":
                y_locks += 1
                if y_locks == 2:
                    yield True
                    return
            yield contended

    monkeypatch.setattr(service, "_load_rows", counting_load_rows)
    monkeypatch.setattr(service, "_topic_lock", contesting_lock)
    report = service.apply()

    assert y_locks == 2
    assert load_calls == 4
    assert report.counts["failed"] == 0
    assert {row.key for row in _rows(engine)} == {"x-shared", "y-victim"}


def test_phase2_checks_heading_approval_under_the_reacquired_lock(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    base = tmp_path / "memory"
    duplicate = _write_topic(base, "global", None, "x-shared")
    topic = _write_topic(base, "global", None, "y-rule")
    _seed_duplicate_global_rows(
        base, engine, "x-shared", canonical_path=str(duplicate), stale_paths=(str(topic),)
    )
    original = topic.read_text().split("## 2026-07-15T01:00:00Z", 1)[0] + "Legacy rule\n"
    service = MemoryReconciliationService(base, engine)
    topic_lock = service._topic_lock
    acquisitions = 0

    @contextmanager
    def rewrite_between_phases(path: Path):
        nonlocal acquisitions
        with topic_lock(path) as contended:
            if path == topic:
                acquisitions += 1
            yield contended
        if path == topic and acquisitions == 1:
            with topic_lock(path):
                topic.write_text(original, encoding="utf-8")

    def approved_under_lock() -> list[str]:
        assert acquisitions == 2
        with topic.with_name(f".{topic.stem}.lock").open("r+") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return ["y-rule"]

    monkeypatch.setattr(service, "_topic_lock", rewrite_between_phases)
    monkeypatch.setattr(settings_service, "get_approved_note_rulings", approved_under_lock)
    report = service.apply(add_headings=True)

    record = next(
        item for item in report.records if item.identity and item.identity.key == "y-rule"
    )
    assert record.status == "skipped"
    assert record.finding and record.finding.kind == "approved_standing_rule"
    assert topic.read_text() == original
    assert not topic.with_suffix(".md.bak").exists()


def test_apply_marks_records_failed_when_index_batch_raises(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    _write_topic(base, "global", None, "index-fails")
    service = MemoryReconciliationService(base, engine)

    def fail_batch(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("index lock failed")

    monkeypatch.setattr(service, "_repair_index_batch", fail_batch)
    with pytest.raises(MemoryReconciliationError) as caught:
        service.apply()

    records = [
        r
        for r in caught.value.report.records
        if r.identity is not None and r.identity.key == "index-fails"
    ]
    assert len(records) == 1
    assert records[0].status == "failed"
    assert RepairAction.REBUILD_INDEX in records[0].actions
    assert records[0].actions[-1] == RepairAction.FAILED
    assert records[0].finding is not None
    assert records[0].finding.kind == "unexpected_error"
    assert "RuntimeError" in records[0].finding.message


def test_apply_drops_record_when_topic_deleted_before_index_fingerprint(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "vanished-after-repair")
    service = MemoryReconciliationService(base, engine)
    real_fingerprint = service._file_fingerprint
    calls = 0

    def delete_on_post_repair_fingerprint(path: Path) -> tuple[int, int, int, int] | None:
        nonlocal calls
        if path == topic:
            calls += 1
            if calls == 3:
                topic.unlink()
                return None
        return real_fingerprint(path)

    monkeypatch.setattr(service, "_file_fingerprint", delete_on_post_repair_fingerprint)
    report = service.apply()

    assert calls == 3
    assert [
        r for r in report.records if r.identity and r.identity.key == "vanished-after-repair"
    ] == []


def test_apply_marks_record_failed_when_post_repair_fingerprint_missing(
    tmp_path: Path, engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "memory"
    topic = _write_topic(base, "global", None, "stat-fails-after-repair")
    service = MemoryReconciliationService(base, engine)
    real_fingerprint = service._file_fingerprint
    calls = 0

    def none_on_post_repair_fingerprint(path: Path) -> tuple[int, int, int, int] | None:
        nonlocal calls
        if path == topic:
            calls += 1
            if calls == 3:
                return None
        return real_fingerprint(path)

    monkeypatch.setattr(service, "_file_fingerprint", none_on_post_repair_fingerprint)
    with pytest.raises(MemoryReconciliationError) as caught:
        service.apply()

    assert calls == 3
    records = [
        r
        for r in caught.value.report.records
        if r.identity is not None and r.identity.key == "stat-fails-after-repair"
    ]
    assert len(records) == 1
    assert records[0].status == "failed"
    assert RepairAction.REBUILD_INDEX in records[0].actions
    assert records[0].actions[-1] == RepairAction.FAILED
