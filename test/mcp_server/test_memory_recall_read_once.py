"""A recall reply holds its notes twice, as text and as data. The agent is told to print one copy (#1976)."""

import json
from pathlib import Path

import pytest
import pytest_asyncio
from fastmcp import Client
from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.services import memory_gateway, memory_service, settings_service

KEYS = {"note-0", "note-1", "note-2"}


@pytest_asyncio.fixture
async def notes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three notes in a real, temporary store that the tool reads."""
    engine = create_engine(f"sqlite:///{tmp_path / 'metadata.db'}")
    Base.metadata.create_all(bind=engine)
    service = memory_service.MemoryService(tmp_path, engine)
    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: None)
    monkeypatch.setattr(memory_service, "MemoryService", lambda: service)
    for key in sorted(KEYS):
        await service.store(
            content=f"The deploy lesson of {key}.", scope="global", memory_type="project", key=key
        )


@pytest.mark.asyncio
async def test_the_agent_is_told_to_print_one_copy() -> None:
    async with Client(server.mcp) as client:
        [recall] = [tool for tool in await client.list_tools() if tool.name == "memory_recall"]

    assert (
        "In a script, print only `structuredContent` (or the text if there is none), "
        "not the whole reply: the reply holds the same notes twice."
    ) in " ".join((recall.description or "").split())


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["full", "snippet"])
async def test_each_copy_alone_holds_every_note(notes: None, detail: str) -> None:
    async with Client(server.mcp) as client:
        reply = await client.call_tool_mcp("memory_recall", {"query": "deploy", "detail": detail})

    [block] = reply.content
    for copy in (json.loads(block.text), reply.structured_content):
        assert {memory["key"] for memory in copy["memories"]} == KEYS
        for memory in copy["memories"]:
            assert f"The deploy lesson of {memory['key']}." in json.dumps(memory)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "value"), [("limit", 500), ("detail", "nope")])
async def test_a_refused_argument_is_explained_only_in_the_text(name: str, value: object) -> None:
    """Why the sentence names the text too: a script that printed only the data would hide this error."""
    async with Client(server.mcp) as client:
        reply = await client.call_tool_mcp("memory_recall", {"query": "deploy", name: value})

    assert reply.is_error
    assert reply.structured_content is None
    [block] = reply.content
    assert name in block.text and str(value) in block.text
