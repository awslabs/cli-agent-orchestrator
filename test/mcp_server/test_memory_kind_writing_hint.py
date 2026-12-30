"""Check the note-kind advice an agent sees in the live tool schema (#1335)."""

import asyncio

from cli_agent_orchestrator.mcp_server.server import mcp


def test_memory_store_explains_when_to_choose_a_kind():
    [tool] = [tool for tool in asyncio.run(mcp.list_tools()) if tool.name == "memory_store"]
    hint = tool.parameters["properties"]["kind"]["description"]

    assert "Use fact for lasting knowledge, including lessons." in hint
    assert "Use ruling only for what the user decided." in hint
    assert "The operator approves standing rules in settings." in hint
    assert "Use state for current progress." in hint
    assert "Reuse the same project or session key." in hint
    assert "State is recallable and never injected." in hint
    assert "Omit kind for vault-mapped scopes." in hint
    assert "Without it, new notes have no kind and existing notes keep theirs." in hint
