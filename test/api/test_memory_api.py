"""Tests for memory REST endpoints (issue #286).

Endpoint logic is isolated by patching the _get_memory_service factory
(mirroring test/cli/commands/test_memory.py) and the is_memory_enabled
gate at the seam the endpoints read.
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from test.fixtures.vault_factory import build_vault_fixture
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.models.memory import Memory
from cli_agent_orchestrator.services import memory_service, settings_service
from cli_agent_orchestrator.services.memory_service import (
    ForgetResult,
    MemoryPartialWriteError,
    MemoryService,
)
from cli_agent_orchestrator.services.vault import reader
from cli_agent_orchestrator.services.vault import reconcile as reconcile_module
from cli_agent_orchestrator.services.vault.config import VaultConfig
from cli_agent_orchestrator.services.vault.status import VaultStatus

MEMORY_BASE = Path("/home/user/.aws/cli-agent-orchestrator/memory")

FACTORY_TARGET = "cli_agent_orchestrator.api.main._get_memory_service"
ENABLED_TARGET = "cli_agent_orchestrator.services.settings_service.is_memory_enabled"


def _walk_values(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_values(child)
    else:
        yield value


def _make_memory(
    key="test-key",
    scope="global",
    scope_id=None,
    memory_type="project",
    tags="",
    content="Test content.",
    project_dir="global",
):
    """Build a Memory with a realistic on-disk file_path.

    Layout (memory_service.get_wiki_path): base/<container>/wiki/<scope>[/<scope_id>]/<key>.md
    where container is the project id for project scope and "global" otherwise.
    """
    if scope in ("session", "agent") and scope_id:
        file_path = MEMORY_BASE / "global" / "wiki" / scope / scope_id / f"{key}.md"
    else:
        file_path = MEMORY_BASE / project_dir / "wiki" / scope / f"{key}.md"
    return Memory(
        id=f"{scope}:{key}",
        key=key,
        memory_type=memory_type,
        scope=scope,
        scope_id=scope_id,
        file_path=str(file_path),
        tags=tags,
        created_at=datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc),
        content=content,
    )


def _real_vault_service(tmp_path: Path, monkeypatch, keys: tuple[str, ...]):
    """Index real vault notes and return their service and immutable byte snapshots."""
    engine = create_engine(f"sqlite:///{tmp_path / 'state.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(reconcile_module, "SessionLocal", session_factory)
    monkeypatch.setattr(reader, "SessionLocal", session_factory)
    monkeypatch.setattr(reconcile_module, "_replace_vault_edges", lambda _notes, **_kwargs: None)
    monkeypatch.setattr(reconcile_module, "_clear_stale_vault_edges", lambda *_args: None)
    monkeypatch.setattr(reconcile_module, "_emit_audit_events", lambda *_args: None)
    monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: True)

    fixture = build_vault_fixture(tmp_path)
    config = VaultConfig(enabled=True, vaults=[fixture.vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    service = MemoryService(base_dir=tmp_path / "native", db_engine=engine)
    for key in keys:
        stored = asyncio.run(
            service.store(
                content=f"body for {key}",
                scope="global",
                memory_type="reference",
                key=key,
            )
        )
        assert stored.source_kind == "vault"

    reconcile_module.reconcile(fixture.vault, apply=True, run_id="api-clear-index")
    note_paths = tuple(fixture.root / "CAO" / f"{key}.md" for key in keys)
    return service, {path: path.read_bytes() for path in note_paths}


@pytest.fixture
def mock_service():
    """Patch the module-level factory with a service mock (async recall/forget)."""
    svc = MagicMock()
    svc.base_dir = MEMORY_BASE
    svc.recall = AsyncMock(return_value=[])
    svc.read_exact_key = AsyncMock(return_value=None)
    svc.forget = AsyncMock(return_value=True)
    with patch(FACTORY_TARGET, return_value=svc):
        yield svc


class TestInternalMemoryContext:
    def test_exclusion_flags_reach_service(self, client, mock_service):
        mock_service.get_memory_context.return_value = "global context"
        with patch(ENABLED_TARGET, return_value=True):
            response = client.post(
                "/internal/memory/context",
                json={
                    "terminal_context": {
                        "terminal_id": "worker",
                        "session_name": "test-session",
                        "cwd": "/synthetic",
                    },
                    "include_session_scope": False,
                },
            )

        assert response.status_code == 200
        assert response.json() == {"context": "global context"}
        assert mock_service.get_memory_context.call_args.kwargs == {
            "budget_chars": 3000,
            "include_session_scope": False,
            "include_agent_scope": False,
        }


class TestMemorySettingsEndpoint:
    """Tests for GET /settings/memory."""

    def test_enabled(self, client):
        with patch(ENABLED_TARGET, return_value=True):
            response = client.get("/settings/memory")
        assert response.status_code == 200
        body = response.json()
        assert body["enabled"] is True
        assert "learning_enabled" in body

    def test_disabled(self, client):
        with patch(ENABLED_TARGET, return_value=False):
            response = client.get("/settings/memory")
        assert response.status_code == 200
        body = response.json()
        assert body["enabled"] is False
        # learning is a child of memory: disabled memory forces it off
        assert body["learning_enabled"] is False


class TestVaultStatusEndpoint:
    def test_returns_content_free_counters_and_honors_vault_filter(self, client):
        statuses = (
            VaultStatus(
                "alpha",
                (("indexed", 2),),
                (("secret_detected", 1),),
                ("agent-scoped mapping is recall-only",),
                3,
                2,
                1,
                4,
                (("vault_recall", 5),),
            ),
            VaultStatus("beta", (), (), (), 0, 0, 0, 0),
        )
        config = MagicMock(enabled=True)
        with (
            patch(
                "cli_agent_orchestrator.services.settings_service.get_vault_config",
                return_value=config,
            ),
            patch(
                "cli_agent_orchestrator.services.vault.status.get_vault_status",
                return_value=(statuses[0],),
            ) as get_status,
        ):
            response = client.get("/memory/vault/status?vault_id=alpha")

        assert response.status_code == 200
        assert response.json()["vaults"][0]["process_local_secret_gate_write_refusals"] == 4
        assert response.json()["vaults"][0]["finding_counts"] == {"secret_detected": 1}
        get_status.assert_called_once_with(config, vault_id="alpha")
        assert [item["vault_id"] for item in response.json()["vaults"]] == ["alpha"]
        assert not any(
            "/" in str(value) or str(value).endswith(".md")
            for value in _walk_values(response.json())
        )

    def test_unavailable_config_degrades_to_not_configured(self, client):
        with patch(
            "cli_agent_orchestrator.services.settings_service.get_vault_config",
            side_effect=ValueError("unavailable"),
        ):
            response = client.get("/memory/vault/status")

        assert response.status_code == 200
        assert response.json() == {"configured": False, "vaults": []}


class TestInternalMemoryStore:
    def test_partial_write_returns_typed_recovery_envelope(self, mock_service):
        from cli_agent_orchestrator.api import main

        error = MemoryPartialWriteError(
            key="partial-topic",
            scope="global",
            scope_id=None,
            file_path="/safe/memory/global/wiki/global/partial-topic.md",
        )
        mock_service.store = AsyncMock(side_effect=error)

        response = asyncio.run(
            main.internal_memory_store(
                main.InternalMemoryStoreRequest(
                    **{
                        "content": "already durable",
                        "scope": "global",
                        "memory_type": "reference",
                        "key": "partial-topic",
                    }
                ),
                [],
            )
        )

        assert response.status_code == 500
        assert json.loads(response.body) == {
            "error_kind": "memory_metadata_partial_write",
            "partial_write": {
                "key": "partial-topic",
                "scope": "global",
                "scope_id": None,
                "file_path": "/safe/memory/global/wiki/global/partial-topic.md",
                "completed_phases": ["wiki", "index"],
                "repair_command": "cao memory repair --apply",
            },
        }


class TestListMemories:
    """Tests for GET /memory."""

    def test_list_success(self, client, mock_service):
        mock_service.recall.return_value = [
            _make_memory(key="alpha", scope="global"),
            _make_memory(key="beta", scope="project", project_dir="proj-abc123"),
        ]
        response = client.get("/memory")

        assert response.status_code == 200
        data = response.json()
        assert [m["key"] for m in data] == ["alpha", "beta"]
        # project scope_id is derived from the storage path; global has none
        assert data[0]["scope_id"] is None
        assert data[1]["scope_id"] == "proj-abc123"
        # file_path must never leak into the response
        assert "file_path" not in data[0]

    def test_list_recall_args(self, client, mock_service):
        """recall uses internal limit 1000 + scan_all + metadata; response sliced to user limit."""
        mock_service.recall.return_value = [_make_memory(key=f"key-{i}") for i in range(5)]
        response = client.get("/memory?limit=3&scope=global&type=feedback")

        assert response.status_code == 200
        assert len(response.json()) == 3
        mock_service.recall.assert_awaited_once_with(
            scope="global",
            memory_type="feedback",
            limit=1000,
            scan_all=True,
            search_mode="metadata",
            record_access=False,
        )

    def test_list_filters_project_by_scope_id(self, client, mock_service):
        mock_service.recall.return_value = [
            _make_memory(key="mine", scope="project", project_dir="proj-mine"),
            _make_memory(key="other", scope="project", project_dir="proj-other"),
        ]
        response = client.get("/memory?scope=project&scope_id=proj-mine")

        assert response.status_code == 200
        data = response.json()
        assert [m["key"] for m in data] == ["mine"]

    def test_list_slices_after_scope_id_filter(self, client, mock_service):
        """The user limit applies to the FILTERED set, not the raw recall page."""
        mock_service.recall.return_value = [
            # interleave non-matching first so a slice-before-filter would
            # return too few matching rows
            mem
            for i in range(5)
            for mem in (
                _make_memory(key=f"other-{i}", scope="project", project_dir="proj-other"),
                _make_memory(key=f"mine-{i}", scope="project", project_dir="proj-mine"),
            )
        ]
        response = client.get("/memory?scope=project&scope_id=proj-mine&limit=3")

        assert response.status_code == 200
        assert [m["key"] for m in response.json()] == ["mine-0", "mine-1", "mine-2"]

    def test_list_dot_only_scope_id_returns_422(self, client, mock_service):
        assert client.get("/memory?scope_id=..").status_code == 422
        assert client.get("/memory?scope_id=.").status_code == 422
        mock_service.recall.assert_not_awaited()

    def test_list_scope_id_excludes_globals(self, client, mock_service):
        """scope_id strictly narrows: global memories (scope_id=None) never match."""
        mock_service.recall.return_value = [
            _make_memory(key="global-one", scope="global"),
            _make_memory(key="mine", scope="project", project_dir="proj-mine"),
        ]
        response = client.get("/memory?scope_id=proj-mine")

        assert response.status_code == 200
        assert [m["key"] for m in response.json()] == ["mine"]

    def test_list_filters_session_by_native_scope_id(self, client, mock_service):
        mock_service.recall.return_value = [
            _make_memory(key="s-one", scope="session", scope_id="sess-1"),
            _make_memory(key="s-two", scope="session", scope_id="sess-2"),
        ]
        response = client.get("/memory?scope=session&scope_id=sess-1")

        assert response.status_code == 200
        data = response.json()
        assert [m["key"] for m in data] == ["s-one"]
        assert data[0]["scope_id"] == "sess-1"

    def test_list_disabled_returns_404(self, client, mock_service):
        with patch(ENABLED_TARGET, return_value=False):
            response = client.get("/memory")
        assert response.status_code == 404
        assert "disabled" in response.json()["detail"]

    def test_list_invalid_scope_returns_422(self, client, mock_service):
        assert client.get("/memory?scope=bogus").status_code == 422

    def test_list_invalid_limit_returns_422(self, client, mock_service):
        assert client.get("/memory?limit=0").status_code == 422
        assert client.get("/memory?limit=101").status_code == 422

    def test_list_server_error_returns_500(self, client, mock_service):
        mock_service.recall.side_effect = Exception("storage exploded")
        response = client.get("/memory")
        assert response.status_code == 500
        assert "Failed to list memories" in response.json()["detail"]


class TestGetMemory:
    """Tests for GET /memory/{key}."""

    def test_get_success(self, client, mock_service):
        mock_service.read_exact_key.return_value = _make_memory(
            key="my-key", content="Full content here."
        )
        response = client.get("/memory/my-key")

        assert response.status_code == 200
        data = response.json()
        assert data["key"] == "my-key"
        assert data["content"] == "Full content here."
        assert "file_path" not in data
        mock_service.read_exact_key.assert_awaited_once_with(
            "my-key",
            scope=None,
            scope_id=None,
            scan_all=True,
            record_access=False,
        )

    def test_get_narrows_by_scope_id(self, client, mock_service):
        mock_service.read_exact_key.return_value = _make_memory(
            key="dup", scope="project", project_dir="proj-mine"
        )
        response = client.get("/memory/dup?scope=project&scope_id=proj-mine")

        assert response.status_code == 200
        assert response.json()["scope_id"] == "proj-mine"
        mock_service.read_exact_key.assert_awaited_once_with(
            "dup",
            scope="project",
            scope_id="proj-mine",
            scan_all=True,
            record_access=False,
        )

    def test_get_project_alias_reads_listed_native_folder(self, client, tmp_path, monkeypatch):
        from cli_agent_orchestrator.clients.database import record_project_alias

        alias = "legacy-project"
        service = MemoryService(base_dir=tmp_path / "native")
        monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: True)
        monkeypatch.setattr(
            settings_service, "get_vault_config", lambda: VaultConfig(enabled=False)
        )
        monkeypatch.setattr(
            service,
            "resolve_scope_id",
            lambda scope, _context: alias if scope == "project" else None,
        )
        asyncio.run(
            service.store(
                content="legacy native project note",
                scope="project",
                memory_type="reference",
                key="legacy-note",
                terminal_context={"cwd": str(tmp_path / "project")},
            )
        )
        record_project_alias("canonical-project", alias, "cwd_hash")

        with patch(FACTORY_TARGET, return_value=service):
            response = client.get(f"/memory/legacy-note?scope=project&scope_id={alias}")

        assert response.status_code == 200
        assert response.json()["content"] == "legacy native project note"

    def test_get_rejects_global_vault_note_for_other_scope_id(self, client, tmp_path, monkeypatch):
        service, _snapshots = _real_vault_service(tmp_path, monkeypatch, ("vault-global-note",))

        with patch(FACTORY_TARGET, return_value=service):
            response = client.get("/memory/vault-global-note?scope_id=other")

        assert response.status_code == 404

    def test_get_not_found(self, client, mock_service):
        response = client.get("/memory/missing-key")
        assert response.status_code == 404
        assert "Memory 'missing-key' not found" in response.json()["detail"]

    def test_get_invalid_keys_return_422(self, client, mock_service):
        # uppercase, underscore, overlong — all rejected pre-handler
        assert client.get("/memory/BadKey").status_code == 422
        assert client.get("/memory/bad_key").status_code == 422
        assert client.get(f"/memory/{'a' * 61}").status_code == 422
        # encoded traversal never routes to the handler (404 from Starlette,
        # not from our not-found path) — the property that matters is that
        # the service is never reached
        assert client.get("/memory/%2E%2E%2Fetc").status_code == 404
        mock_service.read_exact_key.assert_not_awaited()

    def test_get_disabled_returns_404(self, client, mock_service):
        with patch(ENABLED_TARGET, return_value=False):
            response = client.get("/memory/my-key")
        assert response.status_code == 404
        assert "disabled" in response.json()["detail"]

    def test_get_server_error_returns_500(self, client, mock_service):
        mock_service.read_exact_key.side_effect = Exception("boom")
        response = client.get("/memory/my-key")
        assert response.status_code == 500
        assert "Failed to get memory" in response.json()["detail"]


class TestDeleteMemory:
    """Tests for DELETE /memory/{key}."""

    def test_delete_global_success(self, client, mock_service):
        mock_service.forget.return_value = ForgetResult("deleted", "native", "topic.md")
        response = client.delete("/memory/my-key?scope=global")

        assert response.status_code == 200
        assert response.json()["action"] == "deleted"
        mock_service.forget.assert_awaited_once_with(key="my-key", scope="global", scope_id=None)

    def test_delete_project_with_scope_id(self, client, mock_service):
        mock_service.forget.return_value = ForgetResult("deleted", "native", "topic.md")
        response = client.delete("/memory/my-key?scope=project&scope_id=proj-abc")

        assert response.status_code == 200
        mock_service.forget.assert_awaited_once_with(
            key="my-key", scope="project", scope_id="proj-abc"
        )

    def test_delete_project_without_scope_id_returns_400(self, client, mock_service):
        """Default scope is project (CLI parity) and non-global scopes need scope_id."""
        response = client.delete("/memory/my-key")
        assert response.status_code == 400
        assert "requires scope_id" in response.json()["detail"]
        mock_service.forget.assert_not_awaited()

    def test_delete_not_found(self, client, mock_service):
        mock_service.forget.return_value = ForgetResult("absent", "native", None)
        response = client.delete("/memory/my-key?scope=global")
        assert response.status_code == 404
        assert "not found in scope 'global'" in response.json()["detail"]

    def test_delete_vault_deindex_returns_retained_file_action(self, client, mock_service):
        mock_service.forget.return_value = ForgetResult(
            "deindexed", "vault", "CAO/managed-topic.md"
        )

        response = client.delete("/memory/managed-topic?scope=global")

        assert response.status_code == 200
        assert response.json() == {
            "success": True,
            "action": "deindexed",
            "path": "CAO/managed-topic.md",
            "source_kind": "vault",
        }

    def test_delete_invalid_key_returns_422(self, client, mock_service):
        assert client.delete("/memory/Bad_Key?scope=global").status_code == 422
        mock_service.forget.assert_not_awaited()

    def test_delete_dot_only_scope_id_returns_422(self, client, mock_service):
        """Traversal tokens are rejected at the boundary, not by the path guard."""
        assert client.delete("/memory/my-key?scope=project&scope_id=..").status_code == 422
        assert client.delete("/memory/my-key?scope=project&scope_id=.").status_code == 422
        mock_service.forget.assert_not_awaited()

    def test_delete_disabled_returns_404(self, client, mock_service):
        with patch(ENABLED_TARGET, return_value=False):
            response = client.delete("/memory/my-key?scope=global")
        assert response.status_code == 404
        assert "disabled" in response.json()["detail"]

    def test_delete_server_error_returns_500(self, client, mock_service):
        mock_service.forget.side_effect = Exception("boom")
        response = client.delete("/memory/my-key?scope=global")
        assert response.status_code == 500
        assert "Failed to delete memory" in response.json()["detail"]


class TestClearMemories:
    """Tests for DELETE /memory (clear by scope)."""

    def test_clear_global_success(self, client, mock_service):
        mock_service.recall.return_value = [
            _make_memory(key="one"),
            _make_memory(key="two"),
        ]
        mock_service.forget.return_value = ForgetResult("deleted", "native", "topic.md")
        response = client.delete("/memory?scope=global")

        assert response.status_code == 200
        assert response.json() == {"success": True, "deleted_count": 2}
        assert mock_service.forget.await_count == 2

    def test_clear_counts_vault_deindexed_results(self, client, tmp_path, monkeypatch):
        keys = ("api-alpha", "api-beta")
        service, note_bytes = _real_vault_service(tmp_path, monkeypatch, keys)
        before = asyncio.run(service.recall(scope="global", limit=1000))

        with patch(FACTORY_TARGET, return_value=service):
            response = client.delete("/memory?scope=global")

        after = asyncio.run(service.recall(scope="global", limit=1000))
        assert response.status_code == 200
        assert {memory.key for memory in before} == set(keys)
        assert response.json() == {"success": True, "deleted_count": 2}
        assert after == []
        assert all(path.read_bytes() == content for path, content in note_bytes.items())

    def test_clear_counts_each_success_action_once(self, client, mock_service):
        mock_service.recall.return_value = [_make_memory(key=f"m{index}") for index in range(5)]
        mock_service.forget.side_effect = [
            ForgetResult("deleted", "native", "global/m0.md"),
            ForgetResult("deindexed", "vault", "CAO/m1.md"),
            ForgetResult("deleted_and_deindexed", "both", "CAO/m2.md"),
            ForgetResult("absent", "native", None),
            RuntimeError("induced failure"),
        ]

        response = client.delete("/memory?scope=global")

        assert response.status_code == 200
        assert response.json() == {"success": True, "deleted_count": 3}
        assert mock_service.forget.await_count == 5

    def test_clear_requires_scope(self, client, mock_service):
        assert client.delete("/memory").status_code == 422

    def test_clear_project_without_scope_id_returns_400(self, client, mock_service):
        response = client.delete("/memory?scope=project")
        assert response.status_code == 400
        assert "requires scope_id" in response.json()["detail"]

    def test_clear_project_filters_and_passes_scope_id(self, client, mock_service):
        mock_service.recall.return_value = [
            _make_memory(key="mine", scope="project", project_dir="proj-mine"),
            _make_memory(key="other", scope="project", project_dir="proj-other"),
        ]
        mock_service.forget.return_value = ForgetResult("deleted", "native", "topic.md")
        response = client.delete("/memory?scope=project&scope_id=proj-mine")

        assert response.status_code == 200
        assert response.json()["deleted_count"] == 1
        mock_service.forget.assert_awaited_once_with(
            key="mine", scope="project", scope_id="proj-mine"
        )

    def test_clear_session_passes_native_scope_id(self, client, mock_service):
        mock_service.recall.return_value = [
            _make_memory(key="s-one", scope="session", scope_id="sess-1"),
        ]
        mock_service.forget.return_value = ForgetResult("deleted", "native", "topic.md")
        response = client.delete("/memory?scope=session&scope_id=sess-1")

        assert response.status_code == 200
        mock_service.forget.assert_awaited_once_with(
            key="s-one", scope="session", scope_id="sess-1"
        )

    def test_clear_continues_past_per_item_failure(self, client, mock_service):
        mock_service.recall.return_value = [
            _make_memory(key="one"),
            _make_memory(key="two"),
        ]
        mock_service.forget.side_effect = [
            Exception("boom"),
            ForgetResult("deleted", "native", "topic.md"),
        ]
        response = client.delete("/memory?scope=global")

        assert response.status_code == 200
        assert response.json()["deleted_count"] == 1
        assert mock_service.forget.await_count == 2

    def test_clear_disabled_returns_404(self, client, mock_service):
        with patch(ENABLED_TARGET, return_value=False):
            response = client.delete("/memory?scope=global")
        assert response.status_code == 404
        assert "disabled" in response.json()["detail"]

    def test_clear_recall_error_returns_500(self, client, mock_service):
        mock_service.recall.side_effect = Exception("boom")
        response = client.delete("/memory?scope=global")
        assert response.status_code == 500
        assert "Failed to clear memories" in response.json()["detail"]
