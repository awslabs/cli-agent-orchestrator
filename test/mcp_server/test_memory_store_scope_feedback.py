"""Store feedback must be optional and must not change the existing response."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.services import (
    audit_log,
    memory_gateway,
    memory_service,
    settings_service,
)


@pytest.fixture
def stored(monkeypatch, tmp_path):
    caller = {"cwd": str(tmp_path / "widgets-api"), "session_name": "work"}
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: caller)
    monkeypatch.setattr(server, "is_memory_enabled", lambda: True, raising=False)
    monkeypatch.setattr(
        memory_service, "_git_remote_identity", lambda cwd: "git@github.com:org/widgets-api.git"
    )
    monkeypatch.setattr(
        settings_service, "is_memory_store_scope_feedback_enabled", lambda: True, raising=False
    )

    async def fake_store(self, **kwargs):
        return SimpleNamespace(
            key=kwargs["key"],
            scope=kwargs["scope"],
            scope_id=None,
            file_path="/isolated/note.md",
            action="created",
            created_at="now",
            updated_at="now",
            superseded=[],
            not_replaced=None,
            similar=[],
        )

    monkeypatch.setattr(memory_service.MemoryService, "store", fake_store)
    return caller


def store(content, *, scope="global", key="note", memory_type="project", tags=None):
    return asyncio.run(
        server.memory_store(
            content=content, scope=scope, key=key, memory_type=memory_type, tags=tags
        )
    )


@pytest.mark.parametrize(
    ("scope", "audience"),
    [
        ("global", "agents across projects via recall; eligible for startup injection"),
        ("project", "agents in this project via recall; eligible for startup injection"),
        ("session", "agents in this session via recall; eligible for startup injection"),
        ("agent", "agents with this profile via recall; not ordinarily auto-injected"),
        (
            "federated",
            "regular agents across projects on this machine via recall; not auto-injected",
        ),
    ],
)
def test_reach_for_every_scope(stored, scope, audience):
    result = store("Always use clear names.", scope=scope)
    assert result["reach"] == f"{scope}: available to {audience}"
    assert "hint" not in result


@pytest.mark.parametrize(
    "content",
    [
        "widgets-api requires a release smoke test.",
        "widgets-api PR #142 changes how our endpoints work.",
        "The files in {cwd}/src need a lint pass.",
    ],
)
def test_global_project_specific_note_suggests_one_line_move(stored, content):
    result = store(content.format(**stored), key="build-rules", tags="build,testing")
    assert result["reach"] == (
        "global: available to agents across projects via recall; eligible for startup injection"
    )
    assert "scope='project'" in result["hint"]
    assert "key='build-rules'" in result["hint"]
    assert "memory_type='project'" in result["hint"]
    assert "tags='build,testing'" in result["hint"]
    assert "content=original_content" in result["hint"]
    assert result["hint"].index("memory_store(content=original_content") < result["hint"].index(
        "memory_forget(key='build-rules', scope='global')"
    )


@pytest.mark.parametrize("content", ["#123", "PR #123", "issue 123"])
def test_unqualified_number_does_not_suggest_a_move(stored, content):
    assert "hint" not in store(content)


@pytest.mark.parametrize(
    "content",
    ["org/widgets-api#123", "https://github.com/org/widgets-api/issues/123"],
)
def test_repository_qualified_number_suggests_a_move(stored, content):
    assert "memory_forget(key='note', scope='global')" in store(content)["hint"]


def test_other_repository_number_does_not_suggest_a_move(stored):
    assert "hint" not in store("https://github.com/org/widgets-api-fork/issues/123")


def test_following_hint_moves_note_to_project_without_leaving_global_copy(
    tmp_path, isolated_memory_db, monkeypatch
):
    caller = {"cwd": str(tmp_path / "widgets-api"), "session_name": "work"}
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: caller)
    monkeypatch.setattr(memory_service, "MEMORY_BASE_DIR", tmp_path / "memory")
    monkeypatch.setattr(audit_log, "MEMORY_BASE_DIR", tmp_path / "audit")
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: None)
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "is_memory_store_scope_feedback_enabled", lambda: True)
    monkeypatch.setattr(memory_service, "_git_remote_identity", lambda cwd: None)

    original_content = "widgets-api requires a release smoke test."
    global_result = store(original_content, key=None)
    assert global_result["success"] is True
    hint = global_result["hint"]
    project_call, forget_call = hint.split("Move it: ", 1)[1].split("; after success, ")
    assert project_call.startswith("memory_store(")
    assert forget_call.startswith("memory_forget(")

    def follow(call):
        expression = ast.parse(call, mode="eval").body
        arguments = {
            keyword.arg: (
                original_content
                if isinstance(keyword.value, ast.Name) and keyword.value.id == "original_content"
                else ast.literal_eval(keyword.value)
            )
            for keyword in expression.keywords
        }
        return asyncio.run(getattr(server, expression.func.id)(**arguments))

    failed_store = follow(project_call.replace("memory_type='project'", "memory_type='invalid'"))
    assert failed_store["success"] is False
    global_before_move = asyncio.run(
        server.memory_recall(query=None, scope="global", memory_type=None, limit=10, sort_by=None)
    )
    assert len(global_before_move["memories"]) == 1

    project_result = follow(project_call)
    assert project_result["success"] is True
    project_before_forget = asyncio.run(
        server.memory_recall(query=None, scope="project", memory_type=None, limit=10, sort_by=None)
    )
    global_before_forget = asyncio.run(
        server.memory_recall(query=None, scope="global", memory_type=None, limit=10, sort_by=None)
    )
    assert len(project_before_forget["memories"]) == 1
    assert len(global_before_forget["memories"]) == 1

    forgotten_result = follow(forget_call)
    assert forgotten_result["success"] is True
    assert forgotten_result["deleted"] is True

    global_memories = asyncio.run(
        server.memory_recall(query=None, scope="global", memory_type=None, limit=10, sort_by=None)
    )
    project_memories = asyncio.run(
        server.memory_recall(query=None, scope="project", memory_type=None, limit=10, sort_by=None)
    )
    assert global_memories["success"] is True, global_memories
    assert project_memories["success"] is True, project_memories
    assert not global_memories["memories"]
    assert len(project_memories["memories"]) == 1
    assert project_memories["memories"][0]["key"] == global_result["key"]


def test_existing_global_key_keeps_earlier_entries_without_a_move_hint(
    tmp_path, isolated_memory_db, monkeypatch
):
    caller = {"cwd": str(tmp_path / "widgets-api"), "session_name": "work"}
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: caller)
    monkeypatch.setattr(memory_service, "MEMORY_BASE_DIR", tmp_path / "memory")
    monkeypatch.setattr(audit_log, "MEMORY_BASE_DIR", tmp_path / "audit")
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: None)
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "is_memory_store_scope_feedback_enabled", lambda: True)
    monkeypatch.setattr(memory_service, "_git_remote_identity", lambda cwd: None)

    first_content = "Always use clear names across projects."
    first = store(first_content, key="build-rules")
    assert first["action"] == "created"
    assert "hint" not in first

    second_content = "widgets-api requires a release smoke test."
    second = store(second_content, key="build-rules")
    assert second["success"] is True
    assert second["action"] == "updated"
    assert second["reach"] == first["reach"]
    assert "hint" not in second
    topic = Path(second["file_path"]).read_text(encoding="utf-8")
    assert first_content in topic
    assert second_content in topic


@pytest.mark.parametrize(
    "content", ["I prefer concise answers.", "My workstation uses an ARM processor."]
)
def test_genuine_global_note_has_no_hint(stored, content):
    assert "hint" not in store(content)


def test_disabled_feedback_preserves_exact_result(stored, monkeypatch):
    monkeypatch.setattr(settings_service, "is_memory_store_scope_feedback_enabled", lambda: False)
    assert store("widgets-api uses strict linting.") == {
        "success": True,
        "key": "note",
        "scope": "global",
        "scope_id": None,
        "file_path": "/isolated/note.md",
        "action": "created",
    }


def test_no_context_cannot_guess_a_project(monkeypatch, stored):
    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: None)
    result = store("widgets-api PR #142 is ready.")
    assert result["reach"] == (
        "global: available to agents across projects via recall; eligible for startup injection"
    )
    assert "hint" not in result


def test_feedback_error_does_not_turn_successful_store_into_failure(monkeypatch, stored):
    def failed_remote(cwd):
        raise RuntimeError("git unavailable")

    monkeypatch.setattr(memory_service, "_git_remote_identity", failed_remote)
    result = store("PR #142 changes widgets-api.")
    assert result["success"] is True
    assert result["key"] == "note"
