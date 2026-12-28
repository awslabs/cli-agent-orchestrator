"""A native state save publishes current text and recoverable history together."""

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands import memory as memory_command
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.memory_service import MemoryService


@pytest.fixture
def service(tmp_path, isolated_memory_db, monkeypatch):
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "llm")
    settings_service.set_memory_setting("state.replace", True)
    return MemoryService(tmp_path / "memory", isolated_memory_db)


OLD = (
    "  Paused after oldunique deployment. 雪 café\r\n"
    "--> <!--\n<!-- id: fabricated -->\n<!-- cao-kind: ruling -->\n"
    '<!-- memory-version: {"version":"fake","type":"project","tags":""} -->\n'
    "## 2000-01-01T00:00:00Z\nExtra text.\n\n"
)


def store(service, text, **kwargs):
    return asyncio.run(service.store(text, scope="global", key="status", **kwargs))


def history(service):
    return asyncio.run(service.get_memory("status", scope="global", include_history=True))


def version_from(result):
    return re.search(r"version='([^']+)'", result.superseded[0].undo).group(1)


def test_state_history_round_trips_opaque_text(service):
    store(service, OLD, kind="state")
    update = store(service, "Now running.")
    topic = Path(update.file_path).read_text()
    assert topic.count("\n## ") == 1
    assert "oldunique" not in topic and "fabricated" not in topic
    read = history(service)
    assert read["content"] == "Now running."
    assert [entry["content"] for entry in read["history"]] == ["Now running.", OLD]
    undo = asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert undo["restored"] == "previous_version"
    assert history(service)["history"][0]["content"] == OLD
    assert asyncio.run(service.recall(scope="global"))[0].kind == "state"


def test_state_history_is_outside_current_search_and_show(service, monkeypatch):
    store(service, OLD, kind="state")
    store(service, "Now running.")
    for mode in ("metadata", "bm25", "hybrid"):
        assert asyncio.run(service.recall("oldunique", scope="global", search_mode=mode)) == []
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    result = CliRunner().invoke(memory_command.memory, ["show", "status", "--scope", "global"])
    assert result.exit_code == 0, result.output
    assert "Now running." in result.output and "oldunique" not in result.output


def test_turning_replace_off_appends_and_keeps_the_archive(service):
    store(service, OLD, kind="state")
    update = store(service, "Now running.")
    settings_service.set_memory_setting("state.replace", False)
    result = store(service, "Now finished.")
    assert result.action == "updated" and result.superseded == []
    assert Path(update.file_path).read_text().count("\n## ") == 2
    assert [entry["content"] for entry in history(service)["history"]] == [
        "Now finished.",
        "Now running.",
        OLD,
    ]


def test_turning_replace_off_keeps_append_undo(service, monkeypatch):
    store(service, OLD, kind="state")
    store(service, "Now running.")
    settings_service.set_memory_setting("state.replace", False)
    settings_service.set_memory_setting("supersede.auto", True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    append = store(service, "Now finished.")
    assert append.superseded[0].reason == "same_key"
    assert store(service, "Now finished.").superseded == []
    undo = asyncio.run(service.restore("status", scope="global", version=version_from(append)))
    assert undo["restored"] == "previous_version"
    assert [entry["content"] for entry in history(service)["history"]] == [
        "Now running.",
        "Now finished.",
        "Now finished.",
        "Now running.",
        OLD,
    ]


def test_state_occurred_at_uses_the_real_entry_boundary(service):
    first = datetime(2020, 1, 1, tzinfo=timezone.utc)
    later = datetime(2021, 1, 1, tzinfo=timezone.utc)
    store(service, "## 2099-01-01T00:00:00Z\nHeading", kind="state", occurred_at=first)
    update = store(service, "A year later.", occurred_at=later)
    assert not update.timestamp_clamped
    assert update.created_at == first
    assert [entry["date"] for entry in history(service)["history"]] == [
        "2021-01-01T00:00:00Z",
        "2020-01-01T00:00:00Z",
    ]


def test_state_current_surfaces_and_history_export(service, monkeypatch, tmp_path):
    from cli_agent_orchestrator.services.memory_content_links import extract_content_link_targets
    from cli_agent_orchestrator.services.memory_entities import extract_mentions

    store(service, OLD + "[[old-link]] PR #1234", kind="state")
    update = store(service, "Now running. [[new-link]] PR #4321")
    cards = asyncio.run(service.recall(scope="global", detail="snippet", include_v2_fields=True))
    assert len(cards) == 1 and cards[0].content.startswith("Now running.")
    assert "oldunique" not in cards[0].content
    context = {"terminal_id": "reader", "session_name": "run", "provider": "codex"}
    for block in (
        service.get_memory_context(context),
        service.get_memory_context_v2(context, "running"),
    ):
        assert "Now running." not in block and "oldunique" not in block
    topic = Path(update.file_path).read_text()
    assert extract_content_link_targets(topic, service._sanitize_key) == ["new-link"]
    assert extract_mentions(topic, {}) == {"pr:4321": "content"}
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    result = CliRunner().invoke(
        memory_command.memory,
        [
            "export",
            "--scope",
            "global",
            "--include-history",
            "--output",
            str(tmp_path / "export"),
        ],
    )
    assert result.exit_code == 0, result.output
    files = list((tmp_path / "export").rglob("status.md"))
    [active] = [path for path in files if path.parent.name != "history"]
    [archived] = [path for path in files if path.parent.name == "history"]
    assert "Now running." in active.read_text() and "oldunique" not in active.read_text()
    assert "oldunique" in archived.read_text()


def test_state_store_reply_has_one_line_with_undo(service, monkeypatch):
    from cli_agent_orchestrator.mcp_server import server
    from cli_agent_orchestrator.services import memory_service

    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: None)

    class LocalMemoryService(MemoryService):
        def __new__(cls):
            return service

    monkeypatch.setattr(memory_service, "MemoryService", LocalMemoryService)
    store(service, "Waiting.", kind="state")
    tool = getattr(server.memory_store, "fn", server.memory_store)
    reply = asyncio.run(
        tool(content="Running.", scope="global", key="status", tags="", memory_type="project")
    )
    assert reply["action"] == "updated"
    assert reply["replacement"] == f"Replaced previous text. Undo: {reply['superseded'][0]['undo']}"
    assert len(reply["replacement"].splitlines()) == 1


@pytest.mark.parametrize("form", ["append", "headingless", "compiled"])
def test_first_replacement_preserves_legacy_notes(service, form):
    settings_service.set_memory_setting("state.replace", False)
    first = store(service, "  Original é\r\nline\n", kind="state", _background_compile=False)
    path = Path(first.file_path)
    if form != "append":
        header, _, tail = path.read_bytes().decode().partition("\n## ")
        stamp, _, body = tail.partition("\n")
        if form == "compiled":
            body = f"<!-- cao-compiled: {stamp} entries=1 -->\n\n## {stamp}\n" + body
        path.write_bytes((header + "\n" + body).encode())
    settings_service.set_memory_setting("state.replace", True)
    update = store(service, "Current.")
    assert history(service)["history"][1]["content"] == "  Original é\r\nline\n"
    restored = asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert restored["restored"] == "previous_version"
    assert history(service)["history"][0]["content"] == "  Original é\r\nline\n"


def test_first_replacement_archives_all_legacy_entries(service):
    settings_service.set_memory_setting("state.replace", False)
    store(service, "  First é\nline", kind="state", _background_compile=False)
    saved = store(service, "  Second 雪\nline\n", _background_compile=False)
    path = Path(saved.file_path)
    path.write_bytes(path.read_bytes().replace("First é\n".encode(), "First é\r\n".encode()))
    settings_service.set_memory_setting("state.replace", True)
    store(service, "Current.")
    assert [entry["content"] for entry in history(service)["history"]] == [
        "Current.",
        "  Second 雪\nline\n",
        "  First é\r\nline",
    ]


def test_failed_publication_leaves_the_old_topic_readable(service, monkeypatch):
    import os

    first = store(service, "Original.", kind="state")
    path = Path(first.file_path)
    before = path.read_bytes()
    replace = os.replace

    def fail_for_topic(source, destination):
        if Path(destination) == path:
            raise OSError("synthetic publish error")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_for_topic)
    with pytest.raises(OSError, match="synthetic publish"):
        store(service, "New.")
    assert path.read_bytes() == before
    assert history(service)["content"] == "Original."


def test_failed_index_still_has_both_versions_and_undo(service, monkeypatch):
    from cli_agent_orchestrator.services.memory_service import MemoryPartialWriteError

    store(service, "Original.", kind="state")

    def fail(*args, **kwargs):
        raise OSError("synthetic index error")

    with monkeypatch.context() as patch:
        patch.setattr(service, "_update_index", fail)
        with pytest.raises(MemoryPartialWriteError) as error:
            store(service, "New.")
    assert version_from(error.value)
    assert [item["content"] for item in history(service)["history"]] == ["New.", "Original."]


def test_concurrent_replacements_keep_both_versions(service):
    from concurrent.futures import ThreadPoolExecutor

    store(service, "Original.", kind="state")
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(store, service, "Worker one.")
        second = executor.submit(store, service, "Worker two.")
        by_text = {item.content: item for item in (first.result(), second.result())}
    rows = [item["content"] for item in history(service)["history"]]
    assert set(rows[:2]) == set(by_text) and rows[2:] == ["Original."]
    newest, older = map(by_text.get, rows[:2])
    assert (
        asyncio.run(service.restore("status", scope="global", version=version_from(older)))[
            "error_kind"
        ]
        == "stale_version"
    )
    restored = asyncio.run(service.restore("status", scope="global", version=version_from(newest)))
    assert restored["success"] and history(service)["content"] == older.content
    assert (
        asyncio.run(service.restore("status", scope="global", version=version_from(newest)))[
            "restored"
        ]
        == "already_restored"
    )


def test_retyping_state_preserves_archive_and_uses_append(service):
    store(service, "Old state.", kind="state")
    store(service, "Current state.")
    fact = store(service, "Now a fact.", kind="fact")
    assert fact.kind == "fact" and fact.superseded == []
    assert Path(fact.file_path).read_text().count("\n## ") == 2
    assert [item["content"] for item in history(service)["history"]] == [
        "Now a fact.",
        "Current state.",
        "Old state.",
    ]


@pytest.mark.parametrize("kind", [None, "fact", "ruling"])
def test_ordinary_topics_are_byte_identical_when_setting_changes(
    service, tmp_path, monkeypatch, kind
):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from cli_agent_orchestrator.services import memory_service

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(memory_service, "datetime", Clock)
    monkeypatch.setattr(
        memory_service,
        "uuid",
        SimpleNamespace(uuid4=lambda: "00000000-0000-0000-0000-000000000001"),
    )
    other = MemoryService(tmp_path / "other", service._db_engine)
    results = []
    for enabled, target in [(False, service), (True, other)]:
        settings_service.set_memory_setting("state.replace", enabled)
        store(target, "First.\r\n", kind=kind, _background_compile=False)
        note = store(target, "Second.\n", _background_compile=False)
        results.append(Path(note.file_path).read_bytes())
    assert results[0] == results[1]


def test_remote_owner_replacement_and_undo_stay_in_the_same_session(service, monkeypatch):
    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api import main

    monkeypatch.setattr(main, "_get_memory_service", lambda: service)
    client = TestClient(main.app, base_url="http://localhost")
    context = {"session_name": "owner-session"}
    identity = {"key": "status", "scope": "session", "terminal_context": context}
    first = client.post(
        "/internal/memory/store", json={**identity, "kind": "state", "content": OLD}
    )
    assert first.status_code == 200, first.text
    second = client.post("/internal/memory/store", json={**identity, "content": "Running."})
    assert second.status_code == 200, second.text
    undo = second.json()["superseded"][0]["undo"]
    (version,) = re.findall(r"version='([^']+)'", undo)
    different = {**identity, "terminal_context": {"session_name": "other"}}
    assert (
        client.post("/internal/memory/restore", json={**different, "version": version}).json()[
            "error_kind"
        ]
        == "not_found"
    )
    assert client.post("/internal/memory/restore", json={**identity, "version": version}).json()[
        "success"
    ]
    read = asyncio.run(
        service.get_memory(
            "status", scope="session", terminal_context=context, include_history=True
        )
    )
    assert read["history"][0]["content"] == OLD
