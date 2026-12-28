"""Synthetic entity-projection and visibility regressions."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, text

from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.memory_service import MemoryService


@pytest.fixture(autouse=True)
def reset_entity_warning_deduplication(monkeypatch):
    from cli_agent_orchestrator.services import memory_entities

    monkeypatch.setattr(memory_entities, "_warned_invalid_rows", set())
    monkeypatch.setattr(memory_entities, "_warned_alias_configs", set())


def _enable(monkeypatch, aliases=None):
    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"enabled": True, "entities": {"enabled": True, "aliases": aliases or {}}},
    )


def _rows(engine):
    with engine.connect() as connection:
        return set(
            connection.execute(text("SELECT scope, key, entity_id FROM memory_mentions")).all()
        )


def test_disabled_does_not_create_tables_or_extract(tmp_path, isolated_memory_db, monkeypatch):
    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"enabled": True, "entities": {"enabled": False}},
    )
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    assert "memory_mentions" not in inspect(isolated_memory_db).get_table_names()
    assert asyncio.run(service.entity_map()) == {"success": False, "disabled": True}


def test_falsy_memory_enabled_disables_existing_entity_map(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"enabled": 0, "entities": {"enabled": True}},
    )
    assert asyncio.run(service.entity_map()) == {"success": False, "disabled": True}


def test_extraction_is_deterministic_and_restore_is_idempotent(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    stored = asyncio.run(
        service.store(
            "PR #42 and issue #7; bare #8.",
            scope="global",
            key="synthetic",
            tags="repo:sample/widgets,planning,42",
        )
    )
    assert "planning" in stored.tags.split(",")
    expected = {
        ("global", "synthetic", "pr:42"),
        ("global", "synthetic", "issue:7"),
        ("global", "synthetic", "repo:sample/widgets"),
    }
    assert _rows(isolated_memory_db) == expected
    asyncio.run(
        service.store(
            "PR #42 and issue #7; bare #8.",
            scope="global",
            key="synthetic",
            tags="repo:sample/widgets,planning,42",
        )
    )
    assert _rows(isolated_memory_db) == expected


def test_see_also_sections_do_not_hide_later_mentions():
    from cli_agent_orchestrator.services.memory_entities import extract_mentions

    topic = (
        "PR #1\n\n## See Also\nPR #2\n\n## Later\nissue #3\n"
        "\n## See Also\nissue #4\n\n## New Entry\nPR #5\n"
    )
    assert set(extract_mentions(topic, {})) == {"pr:1", "issue:3", "pr:5"}


@pytest.mark.parametrize(
    ("topic", "expected"),
    [
        ("PR #1\n\n## See Also  \nPR #2\n\n## Later\nPR #3", {"pr:1", "pr:3"}),
        ("PR #1\n\n## See Also\nPR #2\n\n# New Topic\nPR #3", {"pr:1", "pr:3"}),
        ("```\n## See Also\n```\nPR #7 is the fix", {"pr:7"}),
    ],
)
def test_see_also_extraction_uses_shared_section_bounds(topic, expected):
    from cli_agent_orchestrator.services.memory_entities import extract_mentions

    assert set(extract_mentions(topic, {})) == expected


def test_alias_rebuild_is_reversible(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch, {"host:workstation": "host:machine"})
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(
        service.store("Host detail", scope="global", key="synthetic", tags="host:workstation")
    )
    assert ("global", "synthetic", "host:machine") in _rows(isolated_memory_db)
    _enable(monkeypatch)
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    MemoryReconciliationService(base_dir=tmp_path, db_engine=isolated_memory_db).reconcile(
        apply=True
    )
    assert ("global", "synthetic", "host:workstation") in _rows(isolated_memory_db)
    assert ("global", "synthetic", "host:machine") not in _rows(isolated_memory_db)


def test_configured_host_alias_matches_text_without_hardcoded_names(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch, {"host:workstation": "host:machine"})
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("The workstation is offline.", scope="global", key="synthetic"))
    assert _rows(isolated_memory_db) == {("global", "synthetic", "host:machine")}


def test_host_text_matches_alias_key_only():
    from cli_agent_orchestrator.services.memory_entities import extract_mentions

    aliases = {"host:workstation": "host:machine"}
    assert extract_mentions("The workstation is offline.", aliases) == {"host:machine": "content"}
    assert extract_mentions("The machine and laptop are offline.", aliases) == {}


def test_host_alias_matches_body_not_metadata():
    from cli_agent_orchestrator.services.memory_entities import extract_mentions

    aliases = {"host:workstation": "host:machine"}
    header = (
        "<!-- id: workstation | scope: global | type: reference | tags: tool:workstation -->\n"
        "# workstation\n"
        '<!-- memory-version: {"version":"workstation"} -->\n'
    )
    assert extract_mentions(header + "The tool needs maintenance.", aliases) == {
        "tool:workstation": "tag"
    }
    assert extract_mentions(header + "The workstation needs maintenance.", aliases) == {
        "tool:workstation": "tag",
        "host:machine": "content",
    }
    assert extract_mentions(header + "See PR #42 for the repair.", aliases) == {
        "tool:workstation": "tag",
        "pr:42": "content",
    }
    assert extract_mentions(header + "# workstation\nRepair notes", aliases) == {
        "tool:workstation": "tag",
        "host:machine": "content",
    }


@pytest.mark.parametrize(
    "text,matched",
    [
        ("Reboot on build-box.", True),
        ("Reboot on build-box.\nNext task", True),
        ("Reboot on build-box\nNext task", True),
        ("Reboot on build-box.example.com", False),
        ("Reboot on build-box-2", False),
        ("Reboot on build-box_2", False),
        ("Reboot on build-box,", True),
        ("Reboot on (build-box)", True),
    ],
)
def test_host_alias_text_boundaries(text, matched):
    from cli_agent_orchestrator.services.memory_entities import extract_mentions

    mentions = extract_mentions(text, {"host:build-box": "host:machine"})
    assert ("host:machine" in mentions) is matched


@pytest.mark.parametrize("entity_id", ["host:../bad", "tool:bad\x00name", "pr:3" + "x" * 300])
def test_hostile_entity_ids_are_rejected(entity_id):
    from cli_agent_orchestrator.services.memory_entities import parse_entity_id

    with pytest.raises(ValueError):
        parse_entity_id(entity_id)


def test_same_entity_two_private_scopes_only_visible_to_each_caller(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for name in ("alpha", "beta"):
        asyncio.run(
            service.store(
                "PR #42",
                scope="session",
                key=f"note-{name}",
                terminal_context={"session_name": name},
            )
        )
    for name in ("alpha", "beta"):
        context = {"session_name": name}
        summary = asyncio.run(service.entity_map(terminal_context=context))
        assert summary["entities"] == [
            {"entity_id": "pr:42", "kind": "pr", "label": "42", "mention_count": 1, "hub_key": None}
        ]
        detail = asyncio.run(service.entity_map(entity_id="pr:42", terminal_context=context))
        assert [mention["key"] for mention in detail["mentions"]] == [f"note-{name}"]


def test_context_free_map_counts_same_key_in_two_sessions(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for session_name in ("alpha", "beta"):
        asyncio.run(
            service.store(
                "PR #42",
                scope="session",
                key="shared",
                terminal_context={"session_name": session_name},
            )
        )
    summary = asyncio.run(service.entity_map())
    assert summary["entities"][0]["mention_count"] == 2
    detail = asyncio.run(service.entity_map(entity_id="pr:42"))
    assert {row["scope_id"] for row in detail["mentions"]} == {"alpha", "beta"}


def test_detail_reports_total_and_truncation(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for number in range(3):
        asyncio.run(service.store("PR #42", scope="global", key=f"note-{number}"))
    detail = asyncio.run(service.entity_map(entity_id="pr:42", limit=2))
    assert len(detail["mentions"]) == 2
    assert detail["mention_count"] == 3
    assert detail["truncated"] is True
    assert asyncio.run(service.entity_map(entity_id="pr:42", limit=3))["truncated"] is False


def test_forget_clears_mentions(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    service._forget_native_memory("synthetic", "global", None)
    assert _rows(isolated_memory_db) == set()


def test_rebuild_recovers_missing_rows_and_removes_stale_rows(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("issue #12", scope="global", key="synthetic"))
    with isolated_memory_db.begin() as connection:
        connection.execute(text("DELETE FROM memory_mentions"))
        connection.execute(
            text(
                "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                "VALUES ('global', '', 'missing', 'pr:99', 'tag', 'active')"
            )
        )
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    reconciler = MemoryReconciliationService(base_dir=tmp_path, db_engine=isolated_memory_db)
    reconciler.reconcile(apply=False)
    assert _rows(isolated_memory_db) == {("global", "missing", "pr:99")}
    reconciler.reconcile(apply=True)
    assert _rows(isolated_memory_db) == {("global", "synthetic", "issue:12")}


def test_alias_validation_rejects_cycle_and_cross_kind(monkeypatch):
    from cli_agent_orchestrator.services.memory_entities import configuration

    for aliases in (
        {"host:one": "host:two", "host:two": "host:one"},
        {"host:one": "repo:two"},
    ):
        _enable(monkeypatch, aliases)
        assert configuration() == (False, {})


@pytest.mark.parametrize("aliases", [{"pr:042": "pr:7"}, {"pr:42": "pr:007"}])
def test_alias_validation_rejects_noncanonical_numeric_ids(monkeypatch, aliases):
    from cli_agent_orchestrator.services.memory_entities import configuration

    _enable(monkeypatch, aliases)
    assert configuration() == (False, {})


def test_invalid_alias_warning_once_per_configuration(monkeypatch, caplog):
    from cli_agent_orchestrator.services.memory_entities import configuration

    for aliases in (
        {"host:warning-one": "repo:warning-one"},
        {"host:warning-two": "repo:warning-two"},
    ):
        _enable(monkeypatch, aliases)
        assert configuration() == (False, {})
        assert configuration() == (False, {})
    assert caplog.text.count("entity aliases unavailable") == 2


def test_corrupt_projection_row_is_skipped(tmp_path, isolated_memory_db, monkeypatch, caplog):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    with isolated_memory_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                "VALUES ('global', '', 'synthetic', 'PR:x', 'tag', 'active')"
            )
        )
    for _ in range(2):
        result = asyncio.run(service.entity_map())
        assert result["entities"][0]["entity_id"] == "pr:42"
        assert result["counts_by_kind"] == {"pr": 1}
    assert caplog.text.count("invalid memory entity projection row") == 1


def test_invalid_aliases_do_not_break_forget(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    _enable(monkeypatch, {"host:one": "repo:two"})
    service._forget_native_memory("synthetic", "global", None)
    assert asyncio.run(service.read_exact_key("synthetic", scope="global")) is None


@pytest.mark.parametrize("present", [False, True])
def test_forget_completes_when_entity_projection_fails(
    tmp_path, isolated_memory_db, monkeypatch, present
):
    from cli_agent_orchestrator.services import memory_entities

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    if present:
        asyncio.run(service.store("PR #42", scope="global", key="synthetic"))

    def fail_projection(*args):
        raise OSError("synthetic projection failure")

    monkeypatch.setattr(memory_entities, "forget_topic", fail_projection)
    result = service._forget_native_memory("synthetic", "global", None)
    assert result.action == ("deleted" if present else "absent")
    assert asyncio.run(service.read_exact_key("synthetic", scope="global")) is None


def test_repair_keeps_skipped_readable_mentions(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #1", scope="global", key="alpha"))
    asyncio.run(service.store("PR #2", scope="global", key="beta"))
    with isolated_memory_db.begin() as connection:
        connection.execute(
            text("UPDATE memory_metadata SET file_path='/elsewhere/beta.md' WHERE key='beta'")
        )
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    MemoryReconciliationService(base_dir=tmp_path, db_engine=isolated_memory_db).reconcile(
        apply=True
    )
    assert {row[2] for row in _rows(isolated_memory_db)} == {"pr:1", "pr:2"}


def test_rebuild_skips_corrupt_preserved_entity_ids(tmp_path, isolated_memory_db, monkeypatch):
    from cli_agent_orchestrator.services.memory_entities import rebuild

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #1", scope="global", key="synthetic"))
    with isolated_memory_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                "VALUES ('global', '', 'synthetic', 'PR:broken', 'tag', 'active')"
            )
        )
    rebuild(isolated_memory_db, [], preserved={("global", "", "synthetic")})
    assert _rows(isolated_memory_db) == {("global", "synthetic", "pr:1")}


def test_repair_reports_projection_failure_after_remaining_steps(
    tmp_path, isolated_memory_db, monkeypatch
):
    from cli_agent_orchestrator.services import memory_entities
    from cli_agent_orchestrator.services.memory_reconciliation import (
        MemoryReconciliationError,
        MemoryReconciliationService,
    )

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #1", scope="global", key="synthetic"))
    repaired = MemoryReconciliationService(base_dir=tmp_path, db_engine=isolated_memory_db)
    finished = []
    monkeypatch.setattr(
        repaired, "_ensure_null_scope_unique_index", lambda: finished.append("index")
    )

    def fail_rebuild(*args, **kwargs):
        raise OSError("synthetic projection failure")

    monkeypatch.setattr(memory_entities, "rebuild", fail_rebuild)
    with pytest.raises(MemoryReconciliationError) as caught:
        repaired.reconcile(apply=True)
    assert finished == ["index"]
    assert caught.value.report.counts["failed"] == 1


def test_disabled_repair_skips_entity_projection_and_extra_topic_read(
    tmp_path, isolated_memory_db, monkeypatch
):
    from pathlib import Path

    from cli_agent_orchestrator.services import memory_entities
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    topic_path = service.get_wiki_path("global", None, "synthetic")
    reconciler = MemoryReconciliationService(base_dir=tmp_path, db_engine=isolated_memory_db)
    original_open = Path.open
    reads = []
    rebuild_calls = []

    def count_reads(path, mode="r", *args, **kwargs):
        if mode.startswith("r") and path == topic_path:
            reads.append(path)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_reads)
    monkeypatch.setattr(
        memory_entities, "rebuild", lambda *args, **kwargs: rebuild_calls.append(args)
    )
    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"enabled": True, "entities": {"enabled": False}},
    )
    disabled_report = reconciler.reconcile(apply=True)
    disabled_reads = len(reads)
    assert not rebuild_calls
    assert "entity_projection_failed" not in {
        record.finding.kind for record in disabled_report.records if record.finding
    }

    _enable(monkeypatch)
    reads.clear()
    reconciler.reconcile(apply=True)
    assert len(rebuild_calls) == 1
    assert len(reads) == disabled_reads + 1


def test_numeric_ids_and_mention_cap():
    from cli_agent_orchestrator.services.memory_entities import extract_mentions, parse_entity_id

    assert parse_entity_id("pr:042") == ("pr", "42")
    assert len(extract_mentions(" ".join(f"PR #{number}" for number in range(100)), {})) <= 64


def test_hub_key_must_not_collapse_distinct_names(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("Note", scope="global", key="synthetic", tags="tool:node.js"))
    asyncio.run(service.store("Unrelated page", scope="global", key="entity-tool-nodejs"))
    summary = asyncio.run(service.entity_map())
    assert summary["entities"][0]["hub_key"] is None


def test_map_only_reads_hubs_for_returned_entities(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for key, body in (("first", "PR #42 issue #7"), ("second", "PR #42")):
        asyncio.run(service.store(body, scope="global", key=key))
    asyncio.run(service.store("Hub", scope="global", key="entity-pr-42"))
    asyncio.run(service.store("Hub", scope="global", key="entity-issue-7"))
    original = service.read_exact_key
    page_reads = []

    async def tracked_read(key, **kwargs):
        if key.startswith("entity-"):
            page_reads.append(key)
        return await original(key, **kwargs)

    monkeypatch.setattr(service, "read_exact_key", tracked_read)
    summary = asyncio.run(service.entity_map(limit=1))
    assert summary["counts_by_kind"] == {"issue": 1, "pr": 1}
    assert summary["entities"][0]["hub_key"] == "entity-pr-42"
    assert page_reads == ["entity-pr-42"]


def test_map_derives_metadata_without_a_separate_entity_table(
    tmp_path, isolated_memory_db, monkeypatch
):
    from sqlalchemy import event

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    queries = []

    def record_query(connection, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(isolated_memory_db, "before_cursor_execute", record_query)
    try:
        result = asyncio.run(service.entity_map())
    finally:
        event.remove(isolated_memory_db, "before_cursor_execute", record_query)
    assert result["entities"][0]["label"] == "42"
    assert result["counts_by_kind"] == {"pr": 1}
    assert "memory_entities" not in inspect(isolated_memory_db).get_table_names()
    assert not any("JOIN memory_entities" in query for query in queries)


def test_sync_uses_only_mention_projection(tmp_path, isolated_memory_db, monkeypatch):
    from sqlalchemy import event

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #1", scope="global", key="one"))
    asyncio.run(service.store("PR #2", scope="global", key="two"))
    projection_writes = []

    def record_delete(_connection, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith(("DELETE FROM memory_mentions", "INSERT INTO memory_mentions")):
            projection_writes.append(statement)

    event.listen(isolated_memory_db, "before_cursor_execute", record_delete)
    try:
        asyncio.run(service.store("PR #1", scope="global", key="one"))
    finally:
        event.remove(isolated_memory_db, "before_cursor_execute", record_delete)
    assert projection_writes
    assert "memory_entities" not in inspect(isolated_memory_db).get_table_names()


def test_map_parses_each_index_once(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for number in range(12):
        asyncio.run(service.store(f"PR #{number}", scope="global", key=f"note-{number}"))
    original = service._parse_index
    calls = []
    caller_thread = threading.get_ident()
    original_sources = service._resolve_sources
    source_calls = []
    original_read = service.read_exact_key
    exact_reads = []

    def counting_parse(path):
        calls.append((path, threading.get_ident()))
        return original(path)

    monkeypatch.setattr(service, "_parse_index", counting_parse)

    def counting_sources(*args, **kwargs):
        source_calls.append(args)
        return original_sources(*args, **kwargs)

    monkeypatch.setattr(service, "_resolve_sources", counting_sources)

    async def counting_exact(key, **kwargs):
        exact_reads.append(key)
        return await original_read(key, **kwargs)

    monkeypatch.setattr(service, "read_exact_key", counting_exact)
    result = asyncio.run(service.entity_map(limit=20))
    assert len(result["entities"]) == 12
    assert len(calls) <= 2
    assert all(thread_id != caller_thread for _, thread_id in calls)
    assert len(source_calls) <= 2
    assert exact_reads == []


def test_map_batched_read_policy_queries(tmp_path, isolated_memory_db, monkeypatch):
    from sqlalchemy import event

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for number in range(12):
        asyncio.run(service.store(f"PR #{number}", scope="global", key=f"note-{number}"))
    reads = []

    def count_reads(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)

    event.listen(isolated_memory_db, "before_cursor_execute", count_reads)
    try:
        summary = asyncio.run(service.entity_map())
    finally:
        event.remove(isolated_memory_db, "before_cursor_execute", count_reads)
    assert len(summary["entities"]) == 12
    assert len(reads) <= 5


def test_detail_filters_mentions_in_sql(tmp_path, isolated_memory_db, monkeypatch):
    from sqlalchemy import event

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #1 issue #2", scope="global", key="synthetic"))
    selects = []

    def record_select(_connection, _cursor, statement, parameters, _context, _executemany):
        if "FROM memory_mentions" in statement and statement.startswith(
            "SELECT m.scope, m.scope_id"
        ):
            selects.append((statement, parameters))

    event.listen(isolated_memory_db, "before_cursor_execute", record_select)
    try:
        assert asyncio.run(service.entity_map(entity_id="pr:1"))["success"] is True
    finally:
        event.remove(isolated_memory_db, "before_cursor_execute", record_select)
    assert len(selects) == 1
    assert "m.entity_id=" in selects[0][0]


def test_same_key_in_two_projects_does_not_leak_counts_or_detail(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for project, content in (("alpha", "PR #42"), ("beta", "PR #42 issue #9")):
        asyncio.run(
            service.store(
                content,
                scope="project",
                key="shared",
                terminal_context={"cwd": str(tmp_path / project)},
            )
        )
    for project, expected in (("alpha", {"pr:42"}), ("beta", {"pr:42", "issue:9"})):
        context = {"cwd": str(tmp_path / project)}
        summary = asyncio.run(service.entity_map(terminal_context=context))
        assert {row["entity_id"] for row in summary["entities"]} == expected
        assert all(row["mention_count"] == 1 for row in summary["entities"])
        assert (
            len(
                asyncio.run(service.entity_map(entity_id="pr:42", terminal_context=context))[
                    "mentions"
                ]
            )
            == 1
        )


def test_map_does_not_read_other_project_notes(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    alpha = {"cwd": str(tmp_path / "alpha")}
    beta = {"cwd": str(tmp_path / "beta")}
    asyncio.run(service.store("PR #42", scope="project", key="visible", terminal_context=alpha))
    for number in range(12):
        asyncio.run(
            service.store(
                "issue #9", scope="project", key=f"hidden-{number}", terminal_context=beta
            )
        )
    original = service.read_exact_key
    calls = []
    original_load = service._load_related_memory
    loaded_keys = []

    async def counting_read(key, **kwargs):
        calls.append(key)
        return await original(key, **kwargs)

    monkeypatch.setattr(service, "read_exact_key", counting_read)

    def counting_load(key, *args, **kwargs):
        loaded_keys.append(key)
        return original_load(key, *args, **kwargs)

    monkeypatch.setattr(service, "_load_related_memory", counting_load)
    summary = asyncio.run(service.entity_map(terminal_context=alpha))
    assert [item["entity_id"] for item in summary["entities"]] == ["pr:42"]
    assert loaded_keys == ["visible"]
    assert calls == []


def test_project_alias_directory_does_not_mix_same_key_notes(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    alpha = {"cwd": str(tmp_path / "alpha")}
    beta = {"cwd": str(tmp_path / "beta")}
    asyncio.run(service.store("PR #42", scope="project", key="shared", terminal_context=alpha))
    asyncio.run(
        service.store("PR #42 issue #9", scope="project", key="shared", terminal_context=beta)
    )
    beta_dir = service._get_project_dir("project", service.resolve_scope_id("project", beta))
    original = service._resolve_sources

    def with_alias(scope, context, *, scan_all):
        directories, bindings, maximum, config = original(scope, context, scan_all=scan_all)
        if scope is None and context == alpha:
            directories.append(beta_dir)
        return directories, bindings, maximum, config

    monkeypatch.setattr(service, "_resolve_sources", with_alias)
    for lifecycle in (False, True):
        monkeypatch.setattr(settings_service, "is_memory_lifecycle_enabled", lambda: lifecycle)
        summary = asyncio.run(service.entity_map(terminal_context=alpha))
        assert [item["entity_id"] for item in summary["entities"]] == ["pr:42"]
        assert summary["entities"][0]["mention_count"] == 1
        assert (
            len(
                asyncio.run(service.entity_map(entity_id="pr:42", terminal_context=alpha))[
                    "mentions"
                ]
            )
            == 1
        )


def test_migration_receipt_forces_exact_read_check(tmp_path, isolated_memory_db, monkeypatch):
    from cli_agent_orchestrator.clients.database import VAULT_NOTE_SCOPE_ID_SENTINEL

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    with isolated_memory_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO vault_migration_receipt (receipt_id, scope, scope_id, cao_key, "
                "native_relpath, native_snapshot_sha256, vault_id, managed_relpath, "
                "vault_note_uid, published_content_sha256, status, created_at) VALUES "
                "('synthetic', 'global', :scope_id, 'synthetic', 'synthetic.md', 'hash', "
                "'vault', 'synthetic.md', 'synthetic', 'hash', 'active', '2026-01-01 00:00:00')"
            ),
            {"scope_id": VAULT_NOTE_SCOPE_ID_SENTINEL},
        )
    assert asyncio.run(service.read_exact_key("synthetic", scope="global")) is None
    assert asyncio.run(service.entity_map())["entities"] == []


@pytest.mark.parametrize(("queue_delay", "expected_scanned"), [(0, 2), (0.12, 0)])
def test_map_fallback_deadline_stops_worker_scan(
    tmp_path, isolated_memory_db, monkeypatch, queue_delay, expected_scanned
):
    from cli_agent_orchestrator.services import memory_entities

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("Plain note", scope="global", key="fixture"))
    monkeypatch.setattr(settings_service, "is_memory_lifecycle_enabled", lambda: True)
    with isolated_memory_db.begin() as connection:
        memory_entities.ensure_tables(connection)
        connection.execute(
            text(
                "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                "VALUES ('global', '', :key, 'pr:42', 'body', 'active')"
            ),
            [{"key": f"note-{index:04d}"} for index in range(100)],
        )
    clock = [0.0]
    touched = []

    async def slow_read(key, **kwargs):
        touched.append(key)
        clock[0] += 0.06
        return None

    monkeypatch.setattr(
        memory_entities, "time", SimpleNamespace(monotonic=lambda: clock[0]), raising=False
    )
    monkeypatch.setattr(memory_entities, "_MAP_SCAN_TIMEOUT", 0.1, raising=False)
    monkeypatch.setattr(service, "read_exact_key", slow_read)
    original_to_thread = memory_entities.asyncio.to_thread

    async def queued_to_thread(*args, **kwargs):
        clock[0] += queue_delay
        return await original_to_thread(*args, **kwargs)

    monkeypatch.setattr(memory_entities.asyncio, "to_thread", queued_to_thread)
    result = asyncio.run(service.entity_map(entity_id="pr:42"))
    assert result == {
        "success": True,
        "entity_id": "pr:42",
        "mentions": [],
        "mention_count": 0,
        "truncated": False,
        "partial": True,
        "scanned_rows": expected_scanned,
        "total_rows": 100,
    }
    assert touched == [f"note-{index:04d}" for index in range(expected_scanned)]


def test_map_fallback_does_not_start_read_after_deadline(tmp_path, isolated_memory_db, monkeypatch):
    from cli_agent_orchestrator.services import memory_entities

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("Plain note", scope="global", key="fixture"))
    monkeypatch.setattr(settings_service, "is_memory_lifecycle_enabled", lambda: True)
    with isolated_memory_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                "VALUES ('global', '', 'note', 'pr:42', 'body', 'active')"
            )
        )
    clock = [0.0]
    touched = []
    original_validator = memory_entities._valid_projection_id

    def slow_validation(entity_id):
        clock[0] += 0.12
        return original_validator(entity_id)

    async def read(key, **kwargs):
        touched.append(key)
        return None

    monkeypatch.setattr(memory_entities, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(memory_entities, "_MAP_SCAN_TIMEOUT", 0.1)
    monkeypatch.setattr(memory_entities, "_valid_projection_id", slow_validation)
    monkeypatch.setattr(service, "read_exact_key", read)
    result = asyncio.run(service.entity_map(entity_id="pr:42"))
    assert result["partial"] is True
    assert result["scanned_rows"] == 0
    assert result["total_rows"] == 1
    assert touched == []


def test_map_list_partial_counts_filtered_rows_and_skips_hubs(
    tmp_path, isolated_memory_db, monkeypatch
):
    from cli_agent_orchestrator.services import memory_entities

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="fixture"))
    monkeypatch.setattr(settings_service, "is_memory_lifecycle_enabled", lambda: True)
    with isolated_memory_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO memory_mentions (scope, scope_id, key, entity_id, origin, status) "
                "VALUES ('global', '', :key, :entity_id, 'body', 'active')"
            ),
            [{"key": "a-invalid", "entity_id": "invalid"}]
            + [{"key": f"note-{index:04d}", "entity_id": "pr:42"} for index in range(100)],
        )
    clock = [0.0]
    touched = []
    original_read = service.read_exact_key

    async def slow_read(key, **kwargs):
        touched.append(key)
        candidate = await original_read(key, **kwargs)
        clock[0] += 0.12
        return candidate

    monkeypatch.setattr(memory_entities, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(memory_entities, "_MAP_SCAN_TIMEOUT", 0.1)
    monkeypatch.setattr(service, "read_exact_key", slow_read)

    def unexpected_hub_probe(*args, **kwargs):
        raise AssertionError("partial list must skip hub resolution")

    monkeypatch.setattr(memory_entities, "re", SimpleNamespace(fullmatch=unexpected_hub_probe))
    result = asyncio.run(service.entity_map())
    assert result == {
        "success": True,
        "counts_by_kind": {"pr": 1},
        "entities": [
            {"entity_id": "pr:42", "kind": "pr", "label": "42", "mention_count": 1, "hub_key": None}
        ],
        "partial": True,
        "scanned_rows": 2,
        "total_rows": 102,
    }
    assert touched == ["fixture"]


def test_map_list_stops_hub_reads_when_deadline_expires_mid_loop(
    tmp_path, isolated_memory_db, monkeypatch
):
    from cli_agent_orchestrator.services import memory_entities

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42 and issue #7", scope="global", key="fixture"))
    monkeypatch.setattr(settings_service, "is_memory_lifecycle_enabled", lambda: True)
    clock = [0.0]
    touched = []
    original_read = service.read_exact_key

    async def read(key, **kwargs):
        touched.append(key)
        if key == "fixture":
            return await original_read(key, **kwargs)
        clock[0] += 0.12
        return None

    monkeypatch.setattr(memory_entities, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(memory_entities, "_MAP_SCAN_TIMEOUT", 0.1)
    monkeypatch.setattr(service, "read_exact_key", read)
    result = asyncio.run(service.entity_map())
    assert result["success"] is True
    assert [item["entity_id"] for item in result["entities"]] == ["issue:7", "pr:42"]
    assert all(item["hub_key"] is None for item in result["entities"])
    assert touched == ["fixture", "entity-issue-7"]
    assert result["partial"] is True
    assert result["scanned_rows"] == result["total_rows"] == 2


def test_vault_note_does_not_expose_hidden_native_replica_mentions(tmp_path, monkeypatch):
    from test.services.vault.test_vault_injection_renderer import _injectable_renderer

    from cli_agent_orchestrator.services.memory_entities import rebuild, sync_topic
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    _enable(monkeypatch)
    service, _, vault_root, vault_config = _injectable_renderer(tmp_path, monkeypatch)
    context = {"cwd": str(tmp_path / "project"), "agent_profile": "developer"}
    replica = service.get_wiki_path("project", "fixture-project", "design")
    replica.parent.mkdir(parents=True, exist_ok=True)
    replica.write_text("PR #42", encoding="utf-8")
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: VaultConfig(enabled=False))
    sync_topic(service._db_engine, "project", "fixture-project", "design", "PR #42")
    assert ("project", "design", "pr:42") in _rows(service._db_engine)

    monkeypatch.setattr(settings_service, "get_vault_config", lambda: vault_config)
    vault_note = vault_root / "Projects" / "CAO Design" / "Design.md"
    vault_note.write_text("---\ncao:\n  key: design\n---\nissue #9", encoding="utf-8")
    visible = asyncio.run(
        service.read_exact_key("design", scope="project", terminal_context=context)
    )
    assert visible is not None and visible.source_kind == "vault"
    assert "issue #9" in visible.content
    assert asyncio.run(service.entity_map(terminal_context=context)) == {
        "success": True,
        "counts_by_kind": {},
        "entities": [],
    }
    assert asyncio.run(service.entity_map(entity_id="pr:42", terminal_context=context)) == {
        "success": False,
        "error_kind": "not_found",
    }
    assert asyncio.run(service.entity_map(entity_id="issue:9", terminal_context=context)) == {
        "success": False,
        "error_kind": "not_found",
    }
    sync_topic(service._db_engine, "project", "fixture-project", "design", "PR #42")
    assert _rows(service._db_engine) == set()
    rebuild(service._db_engine, [("project", "fixture-project", "design", "PR #42")])
    assert _rows(service._db_engine) == set()


def test_rebuild_drops_preserved_mentions_in_vault_mapped_scope(tmp_path, monkeypatch):
    from test.services.vault.test_vault_injection_renderer import _injectable_renderer

    from cli_agent_orchestrator.services.memory_entities import rebuild, sync_topic
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    _enable(monkeypatch)
    service, _, _, vault_config = _injectable_renderer(tmp_path, monkeypatch)
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: VaultConfig(enabled=False))
    sync_topic(service._db_engine, "project", "fixture-project", "design", "PR #42")
    assert _rows(service._db_engine) == {("project", "design", "pr:42")}

    monkeypatch.setattr(settings_service, "get_vault_config", lambda: vault_config)
    rebuild(service._db_engine, [], preserved={("project", "fixture-project", "design")})
    assert _rows(service._db_engine) == set()


def test_native_only_replica_still_contributes_entities(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="native-note"))
    assert asyncio.run(service.entity_map())["counts_by_kind"] == {"pr": 1}


def test_fast_map_does_not_count_unreadable_native_file(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    service.get_wiki_path("global", None, "synthetic").write_text(
        "<!-- id: synthetic | scope: global | type: project | tags: -->\n",
        encoding="utf-8",
    )
    assert asyncio.run(service.read_exact_key("synthetic", scope="global")) is None
    assert asyncio.run(service.entity_map())["entities"] == []


def test_fast_map_requires_readable_index_entry(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    index_path = tmp_path / "global" / "wiki" / "index.md"
    index_path.write_text("## global\n", encoding="utf-8")
    assert asyncio.run(service.read_exact_key("synthetic", scope="global")) is None
    assert asyncio.run(service.entity_map())["entities"] == []


def test_entity_hidden_from_other_private_scope(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(
        service.store(
            "PR #42", scope="session", key="synthetic", terminal_context={"session_name": "alpha"}
        )
    )
    result = asyncio.run(
        service.entity_map(entity_id="pr:42", terminal_context={"session_name": "beta"})
    )
    assert result == {"success": False, "error_kind": "not_found"}
    assert asyncio.run(service.entity_map(terminal_context={"session_name": "beta"})) == {
        "success": True,
        "counts_by_kind": {},
        "entities": [],
    }


def test_vault_bound_exact_reads_still_prefilter_other_agent_ids(
    tmp_path, isolated_memory_db, monkeypatch
):
    from cli_agent_orchestrator.services.vault.binding import VaultBinding
    from cli_agent_orchestrator.services.vault.config import FolderMapping

    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for agent_profile in ("alpha", "beta"):
        asyncio.run(
            service.store(
                "PR #42",
                scope="agent",
                key=f"note-{agent_profile}",
                terminal_context={"agent_profile": agent_profile},
            )
        )
    original_sources = service._resolve_sources
    binding = VaultBinding(
        scope="agent",
        scope_id="alpha",
        vault_id="synthetic",
        root=str(tmp_path),
        mapping=FolderMapping(folder="Agents", scope="agent", scope_id="alpha"),
    )

    def bound_sources(scope, context, *, scan_all):
        directories, _, maximum, config = original_sources(scope, context, scan_all=scan_all)
        return directories, [binding], maximum, config

    monkeypatch.setattr(service, "_resolve_sources", bound_sources)
    monkeypatch.setattr(settings_service, "is_memory_lifecycle_enabled", lambda: True)
    checked = []

    async def vault_exact_read(key, *, scope, scope_id, **_kwargs):
        checked.append((scope_id, key))
        return SimpleNamespace(
            scope=scope,
            scope_id=scope_id,
            key=key,
            source_kind="native",
            file_path=str(service.get_wiki_path(scope, scope_id, key)),
        )

    monkeypatch.setattr(service, "read_exact_key", vault_exact_read)
    summary = asyncio.run(service.entity_map(terminal_context={"agent_profile": "alpha"}))
    assert summary["entities"][0]["mention_count"] == 1
    assert checked == [("alpha", "note-alpha"), ("alpha", "entity-pr-42")]


@pytest.mark.parametrize("source_kind,wrong_path", [("vault", False), ("native", True)])
def test_map_rejects_exact_read_with_wrong_native_provenance(
    tmp_path, isolated_memory_db, monkeypatch, source_kind, wrong_path
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(service.store("PR #42", scope="global", key="synthetic"))
    monkeypatch.setattr(settings_service, "is_memory_lifecycle_enabled", lambda: True)

    async def mismatched_exact_read(key, *, scope, scope_id, **_kwargs):
        if key != "synthetic":
            return None
        return SimpleNamespace(
            scope=scope,
            scope_id=scope_id,
            key=key,
            source_kind=source_kind,
            file_path=(
                str(tmp_path / "different-note.md")
                if wrong_path
                else str(service.get_wiki_path(scope, scope_id, key))
            ),
        )

    monkeypatch.setattr(service, "read_exact_key", mismatched_exact_read)
    assert asyncio.run(service.entity_map())["entities"] == []
    assert asyncio.run(service.entity_map(entity_id="pr:42")) == {
        "success": False,
        "error_kind": "not_found",
    }


def test_entity_page_is_only_hub_when_visible(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    context = {"session_name": "alpha"}
    asyncio.run(service.store("PR #42", scope="session", key="synthetic", terminal_context=context))
    asyncio.run(service.store("Hub", scope="session", key="entity-pr-42", terminal_context=context))
    summary = asyncio.run(service.entity_map(terminal_context=context))
    assert summary["entities"][0]["hub_key"] == "entity-pr-42"


def test_context_free_hub_reads_mention_scope_id(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    beta = {"session_name": "beta"}
    asyncio.run(service.store("PR #42", scope="session", key="note", terminal_context=beta))
    asyncio.run(
        service.store("Beta hub", scope="session", key="entity-pr-42", terminal_context=beta)
    )
    asyncio.run(
        service.store(
            "Alpha hub",
            scope="session",
            key="entity-pr-42",
            terminal_context={"session_name": "alpha"},
        )
    )
    original_read = service.read_exact_key
    hub_reads = []

    async def tracked_read(key, **kwargs):
        if key == "entity-pr-42":
            hub_reads.append(kwargs.get("scope_id"))
        return await original_read(key, **kwargs)

    monkeypatch.setattr(service, "read_exact_key", tracked_read)
    summary = asyncio.run(service.entity_map())
    assert summary["entities"][0]["hub_key"] == "entity-pr-42"
    assert hub_reads == ["beta"]


def test_invalid_map_arguments_are_rejected(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    for arguments in (
        {"scope": "unknown"},
        {"kind": "secret"},
        {"limit": 0},
        {"entity_id": "host:../../other"},
        {"entity_id": "pr:42", "kind": "host"},
    ):
        with pytest.raises(ValueError):
            asyncio.run(service.entity_map(**arguments))
