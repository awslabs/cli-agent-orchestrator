"""An agent storing a lesson is told how to start it, right where it writes the text (#1329)."""

from __future__ import annotations

import asyncio

import pytest

from cli_agent_orchestrator.mcp_server.server import mcp

RULE = (
    "start with what to do, in one sentence of at most 160 characters; put the background after it."
)


def _content_hint(tool_name: str) -> str:
    """What the live server says about ``content``: the schema a CLI hands to its model."""
    [tool] = [tool for tool in asyncio.run(mcp.list_tools()) if tool.name == tool_name]
    return tool.parameters["properties"]["content"]["description"]


@pytest.mark.parametrize("tool_name", ["memory_store", "store_lesson"])
def test_content_says_how_to_start_a_lesson(tool_name):
    assert RULE in _content_hint(tool_name).replace("Start with", "start with")


def test_memory_store_asks_it_of_lessons_only():
    hint = _content_hint("memory_store")

    assert hint.startswith("Memory content to store (markdown supported). ")
    assert f'For a lesson (memory_type="feedback"), {RULE}' in hint


def test_store_lesson_still_asks_for_a_trigger_and_no_secrets():
    hint = _content_hint("store_lesson")

    assert "ending with 'Applies when: <trigger>'" in hint
    assert "never transcripts, logs, or secrets" in hint
