"""Store feedback must be optional and must not change the existing response."""

import asyncio
from types import SimpleNamespace

import pytest

from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.services import memory_service, settings_service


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
        ("global", "every agent in every project"),
        ("project", "agents in this project"),
        ("session", "agents in this session"),
        ("agent", "agents with this role"),
        ("federated", "agents in every project on this machine"),
    ],
)
def test_reach_for_every_scope(stored, scope, audience):
    result = store("Always use clear names.", scope=scope)
    assert result["reach"] == f"{scope}: shown to {audience}"
    assert "hint" not in result


@pytest.mark.parametrize(
    "content",
    [
        "widgets-api requires a release smoke test.",
        "PR #142 changes how our endpoints work.",
        "The files in {cwd}/src need a lint pass.",
    ],
)
def test_global_project_specific_note_suggests_one_line_move(stored, content):
    result = store(content.format(**stored), key="build-rules", tags="build,testing")
    assert result["reach"] == "global: shown to every agent in every project"
    assert "scope='project'" in result["hint"]
    assert "key='build-rules'" in result["hint"]
    assert "memory_type='project'" in result["hint"]
    assert "tags='build,testing'" in result["hint"]
    assert "content=original_content" in result["hint"]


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
    assert result["reach"] == "global: shown to every agent in every project"
    assert "hint" not in result


def test_feedback_error_does_not_turn_successful_store_into_failure(monkeypatch, stored):
    def failed_remote(cwd):
        raise RuntimeError("git unavailable")

    monkeypatch.setattr(memory_service, "_git_remote_identity", failed_remote)
    result = store("PR #142 changes widgets-api.")
    assert result["success"] is True
    assert result["key"] == "note"
