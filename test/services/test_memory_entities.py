"""Synthetic entity-projection and visibility regressions."""

import asyncio

import pytest
from sqlalchemy import inspect, text

from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.memory_service import MemoryService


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


def test_extraction_is_deterministic_and_restore_is_idempotent(
    tmp_path, isolated_memory_db, monkeypatch
):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    asyncio.run(
        service.store(
            "PR #42 and issue #7; bare #8.",
            scope="global",
            key="synthetic",
            tags="repo:sample/widgets,provider-import,42",
        )
    )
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
            tags="repo:sample/widgets,provider-import,42",
        )
    )
    assert _rows(isolated_memory_db) == expected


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
        with pytest.raises(ValueError):
            configuration()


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


def test_entity_page_is_only_hub_when_visible(tmp_path, isolated_memory_db, monkeypatch):
    _enable(monkeypatch)
    service = MemoryService(base_dir=tmp_path, db_engine=isolated_memory_db)
    context = {"session_name": "alpha"}
    asyncio.run(service.store("PR #42", scope="session", key="synthetic", terminal_context=context))
    asyncio.run(service.store("Hub", scope="session", key="entity-pr-42", terminal_context=context))
    summary = asyncio.run(service.entity_map(terminal_context=context))
    assert summary["entities"][0]["hub_key"] == "entity-pr-42"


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
