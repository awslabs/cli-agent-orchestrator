"""``memory_recall`` with ``memory.recall.default_detail``: cards when on, today's bytes when off (#1329)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib.util
import json
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

import pytest
from fastmcp import Client

import cli_agent_orchestrator
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.mcp_server import server as off_server
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.memory import Memory
from cli_agent_orchestrator.services import (
    memory_gateway,
    memory_service,
    memory_usage_receipt,
    settings_service,
)
from cli_agent_orchestrator.services.memory_card import NEXT_STEP, memory_cards
from cli_agent_orchestrator.services.memory_service import MemoryService

AT = datetime(2026, 5, 4, 3, 2, 1, tzinfo=timezone.utc)
ENV = "CAO_MEMORY_RECALL_DEFAULT_DETAIL"

# Measured on the code before the setting existed.
OFF_TOOL = "ac085347e177d4c00a17946086e3778fe9f3d603c89044d792cf8707ba830871"
OFF_REPLIES = {
    ("full", False): "8ac32dbb6d5960c09d51ff8162ecabd808d0c3d9139cb9e7404409cdcab2bbe1",
    ("full", True): "7dc4527f136798de7abe66cbcb30817f7e3f9f9af1fe634e36ef4a2f2e45300d",
    ("snippet", False): "5146e52bb7798f00b4f60981c8be8d9ccccd6fe5d37256086d0cbdfd9a97209c",
    ("snippet", True): "dd1feb07a68baa6d03e9875e14f7ecae739eab481c088eb2f72e7a6f391e703c",
}
OFF_REMOTE_REQUEST = {
    "query": "valve",
    "limit": 10,
    "terminal_context": {"terminal_id": "deadbeef", "agent_profile": "worker"},
    "include_related": False,
    "include_v2_fields": False,
}


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def _note(key: str, content: str = "Turn the brass valve first.", **fields: Any) -> Memory:
    defaults: dict[str, Any] = {
        "id": "00000000-0000-0000-0000-000000000001",
        "memory_type": "reference",
        "scope": "global",
        "file_path": f"/invented/{key}.md",
        "tags": "valves",
        "created_at": AT,
        "updated_at": AT,
        "edited_at": AT,
        "match": {"mode": "bm25", "terms": ["valve"], "rank_reason": "bm25 match"},
    }
    return Memory(key=key, content=content, **{**defaults, **fields})


def _notes() -> list[Memory]:
    return [
        _note("native", "Turn the brass valve first. " * 30),
        _note("vault", source_kind="vault", source_path="Valves.md", index_freshness="fresh"),
        _note("old", lifecycle_status="superseded", scope="project", memory_type="feedback"),
        _note("near", is_related=True, scope="agent"),
        _note("today", "The valve is open.", kind="state", scope="project"),
    ]


@pytest.fixture(scope="module")
def on_server() -> Any:
    """The server as an agent started with the setting on has it: its own module and tools."""
    name = "server_with_cards"
    spec = importlib.util.spec_from_file_location(name, off_server.__file__)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, name, module)
        patch.setenv(ENV, "card")
        spec.loader.exec_module(module)
        yield module


@pytest.fixture
def recall(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Call the tool as an MCP client does. ``recall.asked`` is what the service was asked."""
    asked: list[dict[str, Any]] = []

    async def service_recall(self: Any, **kwargs: Any) -> list[Memory]:
        asked.append(kwargs)
        return _notes()

    async def each_key_opens_its_note(self: Any, notes: Any, _context: Any) -> list[bool]:
        return [False] * len(notes)

    monkeypatch.setattr(MemoryService, "recall", service_recall)
    monkeypatch.setattr(MemoryService, "misled_by_key", each_key_opens_its_note, raising=False)
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "is_memory_recall_v2_fields_enabled", lambda: False)
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: None)

    def call(
        module: ModuleType,
        profile: Optional[AgentProfile] = None,
        context: Optional[dict[str, Any]] = None,
        bound: bool = True,
        known: bool = True,
        **arguments: Any,
    ) -> dict[str, Any]:
        if bound:
            monkeypatch.setenv("CAO_TERMINAL_ID", "deadbeef")
            context = {
                "terminal_id": "deadbeef",
                "agent_profile": "worker",
                "allowed_tools": ["*"],
                **(context or {}),
            }
        else:
            monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)

        if not known:  # the gate refuses such a caller first; the tool must not rely on that
            context = None
            monkeypatch.setattr(module, "_tool_denied_reason", lambda name: None)

        def load(name: str) -> AgentProfile:
            if profile is None:
                raise FileNotFoundError(name)
            return profile

        monkeypatch.setattr(module, "_get_terminal_context_from_env", lambda: context)
        monkeypatch.setattr("cli_agent_orchestrator.utils.agent_profiles.load_agent_profile", load)

        async def run() -> dict[str, Any]:
            async with Client(module.mcp) as client:
                result = await client.call_tool("memory_recall", {"query": "valve", **arguments})
                return json.loads(result.content[0].text)

        return asyncio.run(run())

    call.asked = asked  # type: ignore[attr-defined]
    return call


def _profile(tools: Optional[list[str]] = None) -> AgentProfile:
    return AgentProfile(name="worker", description="A worker.", tools=tools)


def _tool(module: ModuleType) -> dict[str, Any]:
    [tool] = [t for t in asyncio.run(module.mcp.list_tools()) if t.name == "memory_recall"]
    # A copy: the live schema is shared with every other test.
    return {"description": tool.description, "parameters": copy.deepcopy(tool.parameters)}


# -- off -------------------------------------------------------------------------------------


def test_off_advertises_the_same_tool():
    assert _sha(_tool(off_server)) == OFF_TOOL


@pytest.mark.parametrize("detail,v2", list(OFF_REPLIES))
def test_off_replies_with_the_same_bytes(recall, monkeypatch, detail, v2):
    monkeypatch.setattr(settings_service, "is_memory_recall_v2_fields_enabled", lambda: v2)

    assert _sha(recall(off_server, _profile(), detail=detail)) == OFF_REPLIES[detail, v2]
    if detail == "full":
        assert _sha(recall(off_server, _profile())) == OFF_REPLIES[detail, v2]
    assert all("include_v2_fields" not in asked for asked in recall.asked)


def test_off_refuses_card(recall):
    with pytest.raises(Exception, match="full.*snippet"):
        recall(off_server, _profile(), detail="card")
    assert recall.asked == []


@pytest.mark.parametrize("cards_on", [False, True])
def test_a_remote_owner_gets_the_same_request_and_its_full_text_is_kept(
    recall, on_server, monkeypatch, cards_on
):
    sent: list[Any] = []

    def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        sent.append((path, body))
        return {"memories": [note.model_dump(mode="json") for note in _notes()]}

    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: "http://owner")
    monkeypatch.setattr(memory_gateway, "_post", post)

    context = {"terminal_id": "deadbeef", "agent_profile": "worker"}
    reply = recall(on_server if cards_on else off_server, _profile(), context=context)

    [(path, body)] = sent
    body["terminal_context"].pop("allowed_tools")
    assert (path, body) == ("/internal/memory/recall", OFF_REMOTE_REQUEST)
    assert "cards" not in reply and reply["memories"][0]["content"] == _notes()[0].content


# -- on --------------------------------------------------------------------------------------


@pytest.mark.parametrize("arguments", [{}, {"detail": "card"}])
def test_on_replies_with_cards(recall, on_server, arguments):
    reply = recall(on_server, _profile(), **arguments)

    assert reply == {
        "success": True,
        "cards": memory_cards(_notes(), [False] * 5),
        "next": NEXT_STEP,
    }
    assert list(reply) == ["success", "cards", "next"]
    assert [card["key"] for card in reply["cards"]] == ["native", "vault", "old", "near", "today"]
    assert reply["cards"][4]["kind"] == "state"
    # The match, the edit date and the entry count come from the v2 fields, setting or not.
    [asked] = recall.asked
    assert asked["include_v2_fields"] is True and asked["detail"] == "full"


def test_the_next_line_says_what_to_do_when_a_note_does_not_answer(recall, on_server):
    line = recall(on_server, _profile())["next"]

    assert "memory_get(key=<key>, scope=<scope>)" in line
    assert line.endswith(
        'If a note doesn\'t answer, open the next card, or recall with detail="full".'
    )
    # Recall lists the newest note first unless another ranking is chosen.
    assert "best" not in line.lower()


@pytest.mark.parametrize("detail,v2", list(OFF_REPLIES))
def test_on_still_gives_full_and_snippet_when_asked(recall, on_server, monkeypatch, detail, v2):
    monkeypatch.setattr(settings_service, "is_memory_recall_v2_fields_enabled", lambda: v2)

    assert _sha(recall(on_server, _profile(), detail=detail)) == OFF_REPLIES[detail, v2]
    assert "include_v2_fields" not in recall.asked[0]


def test_on_advertises_cards_first(on_server):
    tool, before = _tool(on_server), _tool(off_server)

    detail = tool["parameters"]["properties"].pop("detail")
    assert (detail["default"], detail["enum"]) == ("card", ["card", "full", "snippet"])
    before["parameters"]["properties"].pop("detail")
    assert 'detail="card" (default) to skim' in detail["description"]
    assert 'detail="snippet" for a short excerpt near a query match' in detail["description"]
    assert 'detail="full" to read complete recalled content in one call' in detail["description"]
    assert tool["parameters"] == before["parameters"]
    assert tool["description"].startswith(before["description"])
    added = tool["description"].removeprefix(before["description"])
    assert detail["description"] in added
    assert "`cards`" in added and "memory_get" in added


@pytest.mark.parametrize(
    "tools",
    [
        None,
        ["*"],
        ["fs_read", "@cao-mcp-server"],
        ["@cao-mcp-server/memory_get"],
        ["@cao-mcp-server/memory_*"],
        ["@cao-*"],
        ["mcp__cao-mcp-server__memory_get"],
        ["mcp__cao-mcp-server__*"],
    ],
)
def test_on_a_profile_that_can_open_notes_gets_cards(recall, on_server, tools):
    assert "cards" in recall(on_server, _profile(tools))


@pytest.mark.parametrize(
    "tools",
    [
        [],
        ["fs_read"],
        ["memory_get"],
        ["@cao-mcp-server/memory_recall"],
        ["@other/memory_get"],
        ["mcp__cao-mcp-server__memory_recall"],
    ],
)
def test_on_a_profile_that_cannot_open_notes_keeps_full_text(recall, on_server, tools):
    assert _sha(recall(on_server, _profile(tools))) == OFF_REPLIES["full", False]
    assert "include_v2_fields" not in recall.asked[0]


@pytest.mark.parametrize(
    "blocked,cards", [("[memory_get]", False), ("[memory_forget]", False), ("[]", True)]
)
def test_on_a_profile_file_that_blocks_tools_keeps_full_text(
    recall, on_server, monkeypatch, tmp_path, blocked, cards
):
    """``disabledTools`` is CAO's own profile, so CAO can see it. Any entry counts."""
    from cli_agent_orchestrator.utils import agent_profiles

    (tmp_path / "worker.md").write_text(
        "---\nname: worker\ndescription: A worker.\nmcpServers:\n"
        f"  cao-mcp-server: {{command: cao-mcp-server, disabledTools: {blocked}}}\n"
        "  other: {command: other, disabledTools: [memory_get]}\n---\nWork.\n"
    )
    monkeypatch.setattr(agent_profiles, "LOCAL_AGENT_STORE_DIR", tmp_path)
    profile = agent_profiles.load_agent_profile("worker")
    assert profile.mcpServers["cao-mcp-server"]["command"] == "cao-mcp-server"

    reply = recall(on_server, profile)

    assert ("cards" in reply) is cards
    if not cards:
        assert _sha(reply) == OFF_REPLIES["full", False]


def test_on_a_server_entry_that_is_no_mapping_is_not_a_block(recall, on_server):
    profile = _profile().model_copy(update={"mcpServers": {"cao-mcp-server": "cao-mcp-server"}})
    assert "cards" in recall(on_server, profile)


def test_on_a_card_never_leads_to_a_newer_note_that_recall_did_not_return(
    on_server, monkeypatch, tmp_path, isolated_memory_db
):
    """Two directories of one project hold the key ``shared``; the search finds the older note."""
    service = MemoryService(base_dir=tmp_path / "memory", db_engine=isolated_memory_db)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: None)
    monkeypatch.setattr(memory_service, "MemoryService", lambda: service)
    monkeypatch.setattr(
        database,
        "list_aliases_for_project",
        lambda name: [{"kind": "cwd_hash", "alias": "alias"}] if name == "main" else [],
    )
    monkeypatch.setattr(
        service, "resolve_scope_id", lambda scope, at: at["project"] if scope == "project" else None
    )
    context = {"terminal_id": "deadbeef", "agent_profile": "worker", "allowed_tools": ["*"]}
    monkeypatch.setenv("CAO_TERMINAL_ID", "deadbeef")
    monkeypatch.setattr(
        on_server, "_get_terminal_context_from_env", lambda: {**context, "project": "main"}
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.agent_profiles.load_agent_profile", lambda _name: _profile()
    )

    async def run() -> tuple[Any, ...]:
        async def store(content: str, project: str) -> None:
            await service.store(
                content, scope="project", key="shared", terminal_context={"project": project}
            )

        await store("Unique brass valve procedure.", "alias")
        await asyncio.sleep(1.1)  # a note's date has whole seconds
        await store("Unrelated iron pulley correction.", "main")
        async with Client(on_server.mcp) as client:
            asked = {"search_mode": "metadata", "scope": "project", "limit": 1}
            replies = [
                await client.call_tool("memory_recall", {**asked, "query": "brass valve"}),
                await client.call_tool("memory_recall", {**asked, "query": "iron pulley"}),
                await client.call_tool("memory_get", {"key": "shared", "scope": "project"}),
            ]
            return tuple(json.loads(reply.content[0].text) for reply in replies)

    older, newer, opened = asyncio.run(run())

    assert opened["memory"]["content"] == "Unrelated iron pulley correction."
    [card] = newer["cards"]
    assert (card["key"], card["scope"]) == (opened["memory"]["key"], opened["memory"]["scope"])
    assert card["gist"] == opened["memory"]["content"] and "content" not in card
    [card] = older["cards"]
    assert card["content"] == "Unique brass valve procedure."
    assert "gist" not in card and "open_with" not in card


def test_on_a_hand_made_file_gets_a_card_under_its_exact_key(
    on_server, monkeypatch, tmp_path, isolated_memory_db
):
    service = MemoryService(base_dir=tmp_path / "memory", db_engine=isolated_memory_db)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: None)
    monkeypatch.setattr(memory_service, "MemoryService", lambda: service)
    monkeypatch.setattr(on_server, "_get_terminal_context_from_env", lambda: None)

    async def run() -> tuple[dict, dict]:
        note = await service.store("Handwritten valve procedure.", scope="global", key="oldnote")
        source = Path(note.file_path)
        source.rename(source.with_name("Old_Note.md"))
        index = source.parent.parent / "index.md"
        index.write_text(
            index.read_text(encoding="utf-8").replace("oldnote", "Old_Note"), encoding="utf-8"
        )
        async with Client(on_server.mcp) as client:
            recalled = await client.call_tool(
                "memory_recall",
                {"scope": "global", "query": "handwritten valve", "search_mode": "metadata"},
            )
            [card] = json.loads(recalled.content[0].text)["cards"]
            opened = await client.call_tool(
                "memory_get", {"key": card["key"], "scope": card["scope"]}
            )
            return card, json.loads(opened.content[0].text)["memory"]

    card, opened = asyncio.run(run())

    assert card["key"] == opened["key"] == "Old_Note"
    assert card["gist"] == opened["content"] == "Handwritten valve procedure."
    assert "content" not in card


def test_on_the_terminal_is_looked_up_outside_the_event_loop(recall, on_server, monkeypatch):
    """The look-up is a blocking request: on the loop it would hold up every other call."""
    looked_up: list[int] = []
    recall(on_server, bound=False)
    monkeypatch.setattr(
        on_server,
        "_get_terminal_context_from_env",
        lambda: looked_up.append(threading.get_ident()),
    )

    async def run() -> int:
        async with Client(on_server.mcp) as client:
            await client.call_tool("memory_recall", {"query": "valve"})
        return threading.get_ident()

    loop_thread = asyncio.run(run())

    assert looked_up and loop_thread not in looked_up


def test_the_profile_is_checked_outside_the_event_loop_only_with_cards(
    recall, on_server, monkeypatch
):
    checked: list[int] = []

    def has_memory_get(_context: dict[str, Any]) -> bool:
        checked.append(threading.get_ident())
        return True

    monkeypatch.setattr(off_server, "caller_has_memory_get", has_memory_get)
    monkeypatch.setattr(on_server, "caller_has_memory_get", has_memory_get)

    assert "memories" in recall(off_server, _profile())
    assert not checked

    assert "cards" in recall(on_server, _profile())
    assert len(checked) == 1
    assert checked[0] != threading.get_ident()


@pytest.fixture
def receipts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What the usage receipts are asked to save, with the switch on."""
    saved: list[dict[str, Any]] = []
    monkeypatch.setattr(settings_service, "is_memory_usage_receipt_enabled", lambda: True)
    monkeypatch.setattr(
        memory_usage_receipt, "record", lambda kind, **fields: saved.append({"kind": kind} | fields)
    )
    monkeypatch.setattr(MemoryService, "_blank_usage_receipts", lambda self, *_, **__: None)
    return saved


@pytest.mark.parametrize("found", [_notes(), []], ids=["notes", "nothing"])
def test_on_a_reply_with_cards_writes_one_usage_receipt(
    recall, on_server, monkeypatch, receipts, found
):
    async def service_recall(self: Any, **_kwargs: Any) -> list[Memory]:
        return found

    monkeypatch.setattr(MemoryService, "recall", service_recall)

    reply = recall(on_server, _profile())

    [receipt] = receipts
    assert "cards" in reply and receipt["detail"] == "card"
    assert receipt["kind"] == "recall_served" and receipt["query"] == "valve"
    assert [note[0] for note in receipt["notes"]] == [note.key for note in found]
    sent = json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
    assert receipt["result_bytes"] == len(sent.encode())


@pytest.mark.parametrize("detail,fails", [("full", False), ("snippet", False), (None, True)])
def test_on_a_reply_without_cards_has_its_own_detail_in_the_receipt(
    recall, on_server, monkeypatch, receipts, detail, fails
):
    if fails:
        monkeypatch.setattr(on_server, "memory_cards", lambda *_: 1 / 0)

    reply = recall(on_server, _profile(), **({"detail": detail} if detail else {}))

    assert "memories" in reply
    assert [receipt["detail"] for receipt in receipts] == [detail or "full"]


def test_every_text_says_when_and_how_to_open_a_note(recall, on_server):
    """Not if the text is on the card: ``memory_get`` finds nothing, or opens another note.

    With ``open_with``, or ``memory_get`` leaves out an older entry or the end of a long note.
    """
    advice = "memory_get(key="
    skill = Path(cli_agent_orchestrator.__file__).parent / "skills/cao-memory/SKILL.md"
    texts = {
        "next": recall(on_server, _profile())["next"],
        "tool": _tool(on_server)["description"],
        "skill": skill.read_text(encoding="utf-8"),
    }

    for name, text in texts.items():
        [sentence] = [
            part
            for part in re.split(r"\. |\n", text)
            if advice in part and (name == "next" or "card" in part)
        ]
        assert re.search(r"\bopen_with\b.* unless .*\bwhole\b.*\bcontent\b", sentence), name


def test_on_an_empty_reply_has_no_next_line(recall, on_server, monkeypatch):
    async def nothing(self: Any, **_kwargs: Any) -> list[Memory]:
        return []

    monkeypatch.setattr(MemoryService, "recall", nothing)

    assert recall(on_server, _profile()) == {"success": True, "cards": []}


@pytest.mark.parametrize("part", ["memory_cards", "misled_by_key"])
def test_a_card_maker_that_fails_leaves_the_full_reply(
    recall, on_server, monkeypatch, caplog, part
):
    def fail(*_: Any) -> Any:
        raise ZeroDivisionError("Turn the brass valve first.")

    owner = on_server if part == "memory_cards" else MemoryService
    monkeypatch.setattr(owner, part, fail)

    assert _sha(recall(on_server, _profile())) == OFF_REPLIES["full", False]
    [line] = [r.getMessage() for r in caplog.records if "card maker" in r.getMessage()]
    assert "ZeroDivisionError" in line and "brass" not in caplog.text


def test_on_every_note_of_a_long_reply_gets_a_card(recall, on_server, monkeypatch):
    found = [_note(f"note-{n}") for n in range(12)]

    async def service_recall(self: Any, **_kwargs: Any) -> list[Memory]:
        return found

    monkeypatch.setattr(MemoryService, "recall", service_recall)

    cards = recall(on_server, _profile(), limit=12)["cards"]

    assert [card["key"] for card in cards] == [f"note-{n}" for n in range(12)]


@pytest.mark.parametrize("cards_on", [False, True])
def test_a_running_agent_keeps_the_setting_it_started_with(
    recall, on_server, monkeypatch, cards_on
):
    monkeypatch.setenv(ENV, "full" if cards_on else "card")
    changed = settings_service.memory_recall_default_detail()
    assert changed == ("full" if cards_on else "card")

    reply = recall(on_server if cards_on else off_server, _profile())

    assert ("cards" in reply) is cards_on


def test_on_a_profile_that_cannot_be_read_keeps_full_text(recall, on_server):
    assert _sha(recall(on_server, None)) == OFF_REPLIES["full", False]
    assert _sha(recall(on_server, _profile(), {"agent_profile": None})) == (
        OFF_REPLIES["full", False]
    )
    # Asking for a card by name doesn't make the note openable.
    assert "memories" in recall(on_server, None, detail="card")


def test_on_profile_read_failure_logs_the_kind_of_error(monkeypatch, caplog):
    from cli_agent_orchestrator.utils.caller_tools import caller_has_memory_get

    message = "Synthetic profile read failure"

    def unreadable(_name: str) -> AgentProfile:
        raise RuntimeError(message)

    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.agent_profiles.load_agent_profile", unreadable
    )

    assert not caller_has_memory_get({"agent_profile": "worker"})
    assert "profile 'worker' could not be read (RuntimeError)" in caplog.text
    assert message not in caplog.text


def test_on_an_ephemeral_agent_gets_cards_without_a_stored_profile(recall, on_server):
    context = {"agent_profile": "builder-1a2b", "ephemeral": True}
    assert "cards" in recall(on_server, None, context)


def test_on_the_curator_keeps_full_text_and_its_filter(recall, on_server):
    curator = {"agent_profile": "memory_manager"}

    reply = recall(on_server, _profile(["*"]), curator)

    assert reply == recall(off_server, _profile(["*"]), curator)
    assert [memory["key"] for memory in reply["memories"]] == ["native", "vault", "old"]
    assert "cards" not in recall(on_server, _profile(["*"]), curator, detail="card")
    assert "cards" not in recall(on_server, _profile(["*"]), {**curator, "ephemeral": True})


def test_on_a_host_outside_cao_gets_cards_but_an_unknown_terminal_does_not(recall, on_server):
    assert "cards" in recall(on_server, bound=False)
    assert "memories" in recall(on_server, known=False)


# -- the setting -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env,saved,value,warns",
    [
        (None, {}, "full", False),
        (None, {"recall": {"default_detail": "card"}}, "card", False),
        (None, {"recall": {"default_detail": "full"}}, "full", False),
        ("card", {}, "card", False),
        ("full", {"recall": {"default_detail": "card"}}, "full", False),
        (" ", {"recall": {"default_detail": "card"}}, "card", False),
        ("true", {"recall": {"default_detail": "card"}}, "full", True),
        (None, {"recall": {"default_detail": "snippet"}}, "full", True),
        (None, {"recall": {"default_detail": ["card"]}}, "full", True),
        (None, {"recall": "card"}, "full", True),
    ],
)
def test_the_setting(monkeypatch, caplog, env, saved, value, warns):
    from cli_agent_orchestrator.services.config_service import ConfigService

    monkeypatch.setattr(settings_service, "_load", lambda: {"memory": saved})
    monkeypatch.delenv(ENV, raising=False)
    if env is not None:
        monkeypatch.setenv(ENV, env)

    assert settings_service.memory_recall_default_detail() == value
    assert ("memory.recall.default_detail" in caplog.text) is warns
    assert ConfigService.get("memory.recall.default_detail") == value
    assert ConfigService.get_config().memory.recall.default_detail == value


def test_config_set_writes_the_setting_and_keeps_the_others(monkeypatch, tmp_path):
    from cli_agent_orchestrator.services.config_service import ConfigService

    path = tmp_path / "settings.json"
    path.write_text('{"memory": {"enabled": true, "recall": {"v2_fields": true}}}')
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", path)
    monkeypatch.delenv(ENV, raising=False)

    for value in ("card", "full"):
        ConfigService.set("memory.recall.default_detail", value)

        assert json.loads(path.read_text())["memory"] == {
            "enabled": True,
            "recall": {"v2_fields": True, "default_detail": value},
        }
        assert settings_service.memory_recall_default_detail() == value
        assert ConfigService.get("memory.recall.default_detail") == value

    ConfigService.set("memory.recall.default_detail", "card")
    ConfigService.set("memory.recall.v2_fields", False)
    assert json.loads(path.read_text())["memory"]["recall"] == {
        "v2_fields": False,
        "default_detail": "card",
    }


@pytest.mark.parametrize("value", ["snippet", "Card", "", True, 1, None, ["card"], {"card": 1}])
def test_config_set_refuses_another_value(monkeypatch, tmp_path, value):
    from cli_agent_orchestrator.services.config_service import ConfigService

    path = tmp_path / "settings.json"
    path.write_text('{"memory": {"recall": {"default_detail": "card"}}}')
    before = path.read_bytes()
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", path)

    with pytest.raises(ValueError, match="recall.default_detail must be full or card"):
        ConfigService.set("memory.recall.default_detail", value)

    assert path.read_bytes() == before


def test_unreadable_settings_mean_full(monkeypatch, caplog):
    def unreadable() -> dict[str, Any]:
        raise settings_service.SettingsUnreadableError("broken")

    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(settings_service, "_load", unreadable)

    assert settings_service.memory_recall_default_detail() == "full"
    assert "memory.recall.default_detail" in caplog.text
