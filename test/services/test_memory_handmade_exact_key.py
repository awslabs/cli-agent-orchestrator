"""memory_get opens a hand-made note file under the file name recall lists (#1974)."""

import asyncio

import pytest

from cli_agent_orchestrator.services.memory_service import MemoryNotFoundError, MemoryService


@pytest.fixture
def notes(tmp_path):
    """Store oldnote and my-key, then copy them by hand to other file names."""
    svc = MemoryService(base_dir=tmp_path)
    asyncio.run(
        svc.store(content="oldnote text", scope="global", memory_type="project", key="oldnote")
    )
    asyncio.run(
        svc.store(content="my-key text", scope="global", memory_type="project", key="my-key")
    )
    topic_dir = tmp_path / "global" / "wiki" / "global"
    source = (topic_dir / "oldnote.md").read_text(encoding="utf-8")
    for name, text in (
        ("Old_Note.md", "Old note hand text"),
        ("Lone_Note.md", "Lone note hand text"),
        ("my--key.md", "my double dash text"),
    ):
        (topic_dir / name).write_text(source.replace("oldnote text", text), encoding="utf-8")
    return svc


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("Old_Note", "Old note hand text"),
        ("my--key", "my double dash text"),
        ("Lone_Note", "Lone note hand text"),
    ],
)
def test_memory_get_opens_the_hand_made_note_named_by_the_key(notes, key, expected):
    result = asyncio.run(notes.get_memory(key, scope="global"))
    assert result["key"] == key
    assert expected in result["content"]


@pytest.mark.parametrize(
    ("key", "expected"), [("oldnote", "oldnote text"), ("my-key", "my-key text")]
)
def test_memory_get_still_opens_the_stored_note_under_its_own_key(notes, key, expected):
    result = asyncio.run(notes.get_memory(key, scope="global"))
    assert result["key"] == key
    assert expected in result["content"]


def test_memory_get_falls_back_to_the_sanitised_key_when_no_hand_made_note_matches(notes):
    result = asyncio.run(notes.get_memory("Old Note", scope="global"))
    assert result["key"] == "oldnote"


def test_memory_get_does_not_open_a_hand_made_note_through_a_path(notes):
    try:
        result = asyncio.run(notes.get_memory("../global/Old_Note", scope="global"))
    except MemoryNotFoundError:
        return
    assert result["key"] != "Old_Note"
    assert "Old note hand text" not in result["content"]
