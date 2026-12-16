"""Local-default and remote-client tests for distributed CAO memory."""

from unittest.mock import Mock, patch

import pytest
import requests
from sqlalchemy.exc import OperationalError

from cli_agent_orchestrator.models.memory import Memory
from cli_agent_orchestrator.services import memory_gateway
from cli_agent_orchestrator.services.memory_service import (
    ForgetResult,
    MemoryPartialWriteError,
)


def _memory() -> Memory:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return Memory(
        id="m1",
        key="shared-fact",
        memory_type="project",
        scope="project",
        scope_id="project-1",
        file_path="/memory/shared-fact.md",
        created_at=now,
        updated_at=now,
        content="Shared across workers.",
    )


def test_remote_memory_is_opt_in(monkeypatch):
    monkeypatch.delenv("CAO_MEMORY_API_URL", raising=False)
    assert memory_gateway.remote_memory_url() is None


def test_run_admission_remote_request_excludes_session_and_curator(monkeypatch):
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: "http://owner")
    post = Mock(return_value={"context": "run root memory"})
    monkeypatch.setattr(memory_gateway, "_post", post)
    assert memory_gateway.memory_context_for_run("/synthetic/root") == "run root memory"
    post.assert_called_once_with(
        "/internal/memory/context",
        {"terminal_context": {"cwd": "/synthetic/root"}, "include_session_scope": False},
    )


def test_remote_memory_url_normalized(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://cao-supervisor:9889/")
    assert memory_gateway.remote_memory_url() == "http://cao-supervisor:9889"


def test_partial_write_gateway_preserves_superseded_hint(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")
    response = Mock(status_code=500)
    response.json.return_value = {
        "error_kind": MemoryPartialWriteError.error_kind,
        "partial_write": {
            "key": "relay",
            "scope": "global",
            "scope_id": None,
            "file_path": "/memory/relay.md",
            "superseded": [
                {
                    "key": "relay",
                    "scope": "global",
                    "reason": "same_key",
                    "undo": "memory_restore(...)",
                }
            ],
        },
    }
    with patch.object(memory_gateway.requests, "post", return_value=response):
        with pytest.raises(MemoryPartialWriteError) as error:
            memory_gateway._post("/internal/memory/store", {})
    assert error.value.superseded[0].undo == "memory_restore(...)"


def test_partial_restore_gateway_preserves_reverse_hint(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")
    response = Mock(status_code=500)
    response.json.return_value = {
        "error_kind": MemoryPartialWriteError.error_kind,
        "partial_write": {
            "key": "relay",
            "scope": "global",
            "scope_id": None,
            "file_path": "/memory/relay.md",
            "completed_phases": ["wiki"],
            "reverse_undo": "memory_restore(version='reverse')",
        },
    }
    with patch.object(memory_gateway.requests, "post", return_value=response):
        with pytest.raises(MemoryPartialWriteError) as caught:
            memory_gateway._post("/internal/memory/restore", {})
    assert caught.value.reverse_undo == "memory_restore(version='reverse')"


def test_remote_context_propagates_local_terminal_lookup_failure(monkeypatch):
    from cli_agent_orchestrator.clients import database

    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")

    def locked_session():
        raise OperationalError("SELECT terminals", {}, Exception("database is locked"))

    monkeypatch.setattr(database, "SessionLocal", locked_session)
    post = Mock()
    monkeypatch.setattr(memory_gateway, "_post", post)

    with pytest.raises(RuntimeError, match="Could not get terminal context"):
        memory_gateway.memory_context_for_terminal("worker")

    post.assert_not_called()


@pytest.mark.asyncio
async def test_remote_store_serializes_context(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")

    async def run_inline(function, *args):
        return function(*args)

    monkeypatch.setattr(memory_gateway.asyncio, "to_thread", run_inline)
    stored = _memory()
    response = Mock(status_code=200)
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "memory": stored.model_dump(mode="json"),
        "action": "created",
    }
    with patch.object(memory_gateway.requests, "post", return_value=response) as post:
        result = await memory_gateway.store_memory(
            content=stored.content,
            scope="project",
            memory_type="project",
            key=stored.key,
            tags="shared",
            terminal_context={"terminal_id": "abc12345", "cwd": "/workspace/repo"},
        )
    assert result.key == "shared-fact"
    assert result.action == "created"
    assert post.call_args.args[0] == "http://memory-owner:9889/internal/memory/store"
    assert post.call_args.kwargs["json"]["terminal_context"]["terminal_id"] == "abc12345"


@pytest.mark.asyncio
async def test_remote_forget_reconstructs_typed_result(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")

    async def run_inline(function, *args):
        return function(*args)

    monkeypatch.setattr(memory_gateway.asyncio, "to_thread", run_inline)
    response = Mock(status_code=200)
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "deleted": ForgetResult("deindexed", "vault", "CAO/topic.md").__dict__
    }
    with patch.object(memory_gateway.requests, "post", return_value=response):
        result = await memory_gateway.forget_memory(
            key="topic",
            scope="project",
            terminal_context=None,
        )

    assert result.action == "deindexed"
    assert result.path == "CAO/topic.md"
    assert bool(result) is True


@pytest.mark.asyncio
async def test_remote_recall_omits_none_fields(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")

    async def run_inline(function, *args):
        return function(*args)

    monkeypatch.setattr(memory_gateway.asyncio, "to_thread", run_inline)
    post = Mock(return_value={"memories": []})
    monkeypatch.setattr(memory_gateway, "_post", post)

    result = await memory_gateway.recall_memory(
        query=None,
        scope=None,
        memory_type=None,
        limit=10,
        terminal_context=None,
        search_mode=None,
        sort_by=None,
        include_related=False,
    )

    assert result == []
    assert post.call_args.args == (
        "/internal/memory/recall",
        {"limit": 10, "include_related": False},
    )


@pytest.mark.asyncio
async def test_remote_related_has_gateway_parity(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")

    async def run_inline(function, *args):
        return function(*args)

    monkeypatch.setattr(memory_gateway.asyncio, "to_thread", run_inline)
    expected = {
        "success": True,
        "key": "source",
        "scope": "global",
        "edges": [],
        "neighbours": [],
    }
    post = Mock(return_value=expected)
    monkeypatch.setattr(memory_gateway, "_post", post)

    result = await memory_gateway.related_memory(
        key="source",
        scope=None,
        depth=2,
        types=["relates_to"],
        direction="both",
        limit=20,
        terminal_context={"terminal_id": "fixture-terminal"},
    )

    assert result == expected
    assert post.call_args.args == (
        "/internal/memory/related",
        {
            "key": "source",
            "depth": 2,
            "types": ["relates_to"],
            "direction": "both",
            "limit": 20,
            "terminal_context": {"terminal_id": "fixture-terminal"},
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phases, expected",
    [(["wiki"], ["wiki"]), ("wiki", ["wiki", "index"]), (["wiki", 1], ["wiki", "index"])],
)
async def test_remote_store_reconstructs_partial_write_error(monkeypatch, phases, expected):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")

    async def run_inline(function, *args):
        return function(*args)

    monkeypatch.setattr(memory_gateway.asyncio, "to_thread", run_inline)
    response = Mock(status_code=500)
    response.json.return_value = {
        "error_kind": "memory_metadata_partial_write",
        "error": "metadata failed after durable writes",
        "partial_write": {
            "key": "shared-fact",
            "scope": "project",
            "scope_id": "project-1",
            "file_path": "/memory/project-1/wiki/project/shared-fact.md",
            "completed_phases": phases,
            "repair_command": "cao memory repair --apply",
        },
    }

    with (
        patch.object(memory_gateway.requests, "post", return_value=response),
        pytest.raises(MemoryPartialWriteError) as caught,
    ):
        await memory_gateway.store_memory(
            content="already durable",
            scope="project",
            memory_type="project",
            key="shared-fact",
            tags="",
            terminal_context={"cwd": "/workspace/repo"},
        )

    assert caught.value.key == "shared-fact"
    assert caught.value.scope_id == "project-1"
    assert caught.value.completed_phases == expected
    if expected == ["wiki"]:
        assert "index were saved" not in str(caught.value)
    response.raise_for_status.assert_not_called()


def test_remote_non_typed_error_still_raises_http_error(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")
    response = Mock(status_code=503)
    response.json.return_value = {"detail": "unavailable"}
    response.raise_for_status.side_effect = requests.HTTPError("503")

    with (
        patch.object(memory_gateway.requests, "post", return_value=response),
        pytest.raises(requests.HTTPError, match="503"),
    ):
        memory_gateway._post("/internal/memory/store", {})


@pytest.mark.parametrize(
    ("status_code", "error_kind", "error"),
    [
        (404, "not_found", "memory not found: missing"),
        (409, "ambiguous_scope", "memory key is present in multiple scopes: duplicate"),
        (422, "invalid_argument", "direction must be one of: in, out, both"),
    ],
)
def test_remote_related_preserves_structured_read_error(
    monkeypatch, status_code, error_kind, error
):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://memory-owner:9889")
    response = Mock(status_code=status_code)
    response.json.return_value = {
        "success": False,
        "error_kind": error_kind,
        "error": error,
    }

    with patch.object(memory_gateway.requests, "post", return_value=response):
        result = memory_gateway._post("/internal/memory/related", {"key": "missing"})

    assert result["error_kind"] == error_kind
    assert result["error"] == error
    response.raise_for_status.assert_not_called()


def test_remote_memory_uses_elastic_gateway_credentials(monkeypatch):
    monkeypatch.setenv("CAO_MEMORY_API_URL", "http://cao-worker-broker:9890")
    monkeypatch.setenv("CAO_ELASTIC_WORKER_ID", "deadbeef")
    monkeypatch.setenv("CAO_ELASTIC_RELEASE_TOKEN", "release-token")
    response = Mock(status_code=200)
    response.raise_for_status.return_value = None
    response.json.return_value = {"context": "shared"}

    with patch.object(memory_gateway.requests, "post", return_value=response) as post:
        result = memory_gateway._post("/internal/memory/context", {})

    assert result == {"context": "shared"}
    assert post.call_args.kwargs["headers"] == {
        "X-CAO-Worker-ID": "deadbeef",
        "X-CAO-Release-Token": "release-token",
    }
