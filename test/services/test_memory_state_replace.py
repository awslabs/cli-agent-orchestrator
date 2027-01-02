"""With ``memory.state.replace`` on, a state note shows its newest text and keeps the older ones."""

import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands import memory as memory_command
from cli_agent_orchestrator.clients.database import MemoryMetadataModel
from cli_agent_orchestrator.services import settings_service, wiki_compiler
from cli_agent_orchestrator.services.memory_content_links import extract_content_link_targets
from cli_agent_orchestrator.services.memory_entities import extract_mentions
from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
from cli_agent_orchestrator.services.memory_service import MemoryService


@pytest.fixture
def service(tmp_path, isolated_memory_db, monkeypatch):
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "llm")
    settings_service.set_memory_setting("state.replace", True)
    return MemoryService(tmp_path / "memory", isolated_memory_db)


OLD = "Paused after oldunique deployment. 雪 café [[old-link]] PR #1234"
NEW = "Now running. [[new-link]] PR #4321"


def store(service, text, **kwargs):
    return asyncio.run(service.store(text, scope="global", key="status", **kwargs))


def history(service):
    return asyncio.run(service.get_memory("status", scope="global", include_history=True))


def version_from(result):
    return re.search(r"version='([^']+)'", result.superseded[0].undo).group(1)


def export(service, monkeypatch, out, *flags):
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    result = CliRunner().invoke(
        memory_command.memory, ["export", "--scope", "global", "--output", str(out), *flags]
    )
    assert result.exit_code == 0, result.output


def texts(service):
    return [entry["content"] for entry in history(service)["history"]]


def found(service, word, **options):
    return [row.key for row in asyncio.run(service.recall(word, scope="global", **options))]


@pytest.fixture(params=["llm", "append"])
def compile_mode(request, monkeypatch):
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: request.param)


def test_every_reader_gets_only_the_newest_text(service, monkeypatch):
    from cli_agent_orchestrator.services import wiki_lint

    store(service, OLD, kind="state")
    path = Path(store(service, NEW).file_path)
    for mode in ("metadata", "bm25", "hybrid"):
        assert found(service, "oldunique", search_mode=mode) == []
        assert found(service, "running", search_mode=mode) == ["status"]
    [card] = asyncio.run(service.recall(scope="global", detail="snippet", include_v2_fields=True))
    assert card.content.startswith("Now running.") and "oldunique" not in card.content
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    shown = CliRunner().invoke(memory_command.memory, ["show", "status", "--scope", "global"])
    assert "Now running." in shown.output and "oldunique" not in shown.output

    text = path.read_text()
    assert extract_content_link_targets(text, service._sanitize_key) == ["new-link"]
    assert extract_mentions(text, {}) == {"pr:4321": "content"}
    linted = []
    monkeypatch.setattr(
        wiki_lint, "_detect_stale_claims", lambda rows, root: linted.extend(rows) or []
    )
    asyncio.run(wiki_lint.run_lint("", base_dir=service.base_dir, db_engine=service._db_engine))
    [row] = linted
    assert "Now running." in row["content"] and "oldunique" not in row["content"]


def test_the_history_is_complete_and_goes_into_an_export(service, monkeypatch, tmp_path):
    for text in ("First.", OLD, NEW):
        saved = store(service, text, kind="state")
    assert texts(service) == [NEW, OLD, "First."]
    assert history(service)["content"] == NEW
    text = Path(saved.file_path).read_text()
    assert text.count("\n## ") == 3 and OLD in text  # an ordinary note, for any reader
    export(service, monkeypatch, tmp_path / "out", "--include-history")
    assert "oldunique" not in (tmp_path / "out" / "status.md").read_text()
    assert "oldunique" in (tmp_path / "out" / "history" / "status.md").read_text()


def test_the_setting_changes_only_what_is_shown(service):
    settings_service.set_memory_setting("state.replace", False)
    store(service, OLD, kind="state")
    path = Path(store(service, NEW).file_path)
    before = path.read_bytes()
    for enabled, hits in ((False, ["status"]), (True, []), (False, ["status"]), (True, [])):
        settings_service.set_memory_setting("state.replace", enabled)
        for mode in ("metadata", "bm25", "hybrid"):
            assert found(service, "oldunique", search_mode=mode) == hits
        assert texts(service) == [NEW, OLD]
        assert path.read_bytes() == before


STAMP = "2099-01-01T00:00:00Z"


@pytest.mark.parametrize(
    "line, saved",
    [
        (f"## {STAMP}", f"##  {STAMP}"),
        (f"```\n## {STAMP}\n```", f"```\n##  {STAMP}\n```"),
        (f"Mac\r## {STAMP}\rMac", f"Mac\n##  {STAMP}\nMac"),
        (f"Windows\r\n## {STAMP}\r\nWindows", f"Windows\n##  {STAMP}\nWindows"),
        *(
            (line, line)
            for line in (
                f"  ## {STAMP}",
                f"### {STAMP}",
                f"## {STAMP} by hand",
                f"See `## {STAMP}` in the log",
                f"printf '## {STAMP}'",
            )
        ),
    ],
)
def test_only_a_line_that_is_an_entry_heading_gets_a_space(service, line, saved):
    for text in ("Before.", f"Plan.\n{line}\nBelow.", "After."):
        store(service, text, kind="state")
    assert texts(service) == ["After.", f"Plan.\n{saved}\nBelow.", "Before."]


def test_a_text_with_code_comes_back_exactly(service, compile_mode):
    text = (
        "_Originally recorded: 2020-01-01T00:00:00Z_\n\n# Plan  \n\n* step one\n    * `a  b`\n\n"
        "```python\ndef f(x):\n\n    return {'k': \"\\t\"}   # é 雪\n```\n\n"
        "| a | b |\n|---|---|\n\n<!-- id: fabricated -->\n<!-- cao-kind: ruling -->\n"
        "Run printf '## 2020-01-01T00:00:00Z' and [[a-link]].\n\n\nEnd."
    )
    store(service, text, kind="state")
    assert history(service)["content"] == text
    [note] = asyncio.run(service.recall(scope="global"))
    assert (note.content, note.kind) == (text, "state")
    update = store(service, "Done.")
    assert texts(service) == ["Done.", text]
    version = version_from(update)
    for answer in ("previous_version", "already_restored"):
        undo = asyncio.run(service.restore("status", scope="global", version=version))
        assert undo["restored"] == answer
        assert texts(service) == [text, "Done.", text]


def test_an_indented_dated_line_from_before_the_setting_does_not_hide_the_text(service):
    settings_service.set_memory_setting("state.replace", False)
    store(service, "Plan.\n  ## 2020-01-01T00:00:00Z\nBelow.", kind="state")
    settings_service.set_memory_setting("state.replace", True)
    assert history(service)["content"].startswith("Plan.")


def test_undo_works_in_both_compile_modes(service, compile_mode):
    assert not settings_service.is_memory_auto_supersede_enabled()
    store(service, OLD, kind="state")
    update = store(service, NEW)
    undo = asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert undo["restored"] == "previous_version"
    assert texts(service) == [OLD, NEW, OLD]
    back = re.search(r"version='([^']+)'", undo["reverse_undo"])[1]
    assert asyncio.run(service.restore("status", scope="global", version=back))["success"]
    assert texts(service) == [NEW, OLD, NEW, OLD]


def test_a_state_note_that_was_compacted_before_can_be_replaced_and_undone(service):
    settings_service.set_memory_setting("state.replace", False)
    path = Path(store(service, OLD, kind="state").file_path)
    header, _, entry = path.read_text().partition("\n## ")
    marker = f"<!-- cao-compiled: {entry[:20]} entries=3 -->"
    path.write_text(f"{header.rstrip()}\n{marker}\n\n## {entry}")
    settings_service.set_memory_setting("state.replace", True)
    update = store(service, NEW)
    assert found(service, "oldunique") == [] and texts(service) == [NEW, OLD]
    asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert history(service)["content"] == OLD


@pytest.mark.parametrize("enabled", [False, True])
def test_a_state_note_is_never_compacted(service, monkeypatch, enabled):
    settings_service.set_memory_setting("state.replace", enabled)
    compile_article = Mock(side_effect=AssertionError("compiler received a state note"))
    schedule = Mock()
    monkeypatch.setattr(wiki_compiler, "compile", compile_article)
    monkeypatch.setattr(service, "_schedule_background_compile", schedule)
    store(service, OLD, kind="state")
    path = Path(store(service, NEW).file_path)
    before = path.read_bytes()
    assert asyncio.run(service.compact(key="status"))["status"] == "refused:state_note"
    assert path.read_bytes() == before
    schedule.assert_not_called()
    compile_article.assert_not_called()

    # As a fact it is an ordinary note again, and every entry is found.
    store(service, "Known.", kind="fact")
    schedule.assert_called_once()
    assert found(service, "oldunique", search_mode="metadata") == ["status"]
    assert texts(service) == ["Known.", NEW, OLD]


@pytest.mark.parametrize("name", ["Old_Status", "old--status"])
def test_a_hand_named_state_note_reads_the_same(service, name):
    store(service, OLD, kind="state")
    path = Path(store(service, NEW).file_path)
    path.rename(path.with_name(f"{name}.md"))
    read = asyncio.run(service.get_memory(name, scope="global", include_history=True))
    assert (read["key"], read["content"]) == (name, NEW)
    assert [entry["content"] for entry in read["history"]] == [NEW, OLD]


def test_a_heading_edited_by_hand_loses_no_text(service):
    for text in ("First.", "Second."):
        path = Path(store(service, text, kind="state").file_path)
    head, _, last = path.read_text().rpartition("\n## ")
    path.write_text(f"{head}\n## Status\n{last.partition(chr(10))[2]}")
    assert history(service)["content"] == "First.\n\n## Status\nSecond."
    store(service, "Third.")
    assert texts(service) == ["Third.", "First.\n\n## Status\nSecond."]


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"memory_type": "project"},
        {"query": "Waiting", "search_mode": "metadata"},
        {"query": "Waiting", "search_mode": "bm25"},
        {"query": "Waiting", "search_mode": "bm25", "memory_type": "project"},
        {"query": "Waiting", "search_mode": "hybrid"},
    ],
)
def test_an_unreadable_note_does_not_stop_a_search(service, caplog, options):
    path = Path(store(service, "Waiting.", kind="state").file_path)
    asyncio.run(service.store("Waiting too.", scope="global", key="other", memory_type="project"))
    path.write_bytes(b"\xff")
    rows = asyncio.run(service.recall(scope="global", **options))
    assert [row.key for row in rows] == ["other"]
    assert "Skipped an unreadable note" in caplog.text and str(path) in caplog.text


def test_repair_uses_the_newest_text_and_its_date(service):
    store(service, "Long " + "text " * 1000 + "[[old-link]]", kind="state")
    path = Path(store(service, "Current.\n## 2099-01-01T00:00:00Z\nBelow.").file_path)
    before = path.read_bytes()
    index = service.get_index_path("global", None)
    index.unlink()
    with service._get_db_session() as db:
        db.query(MemoryMetadataModel).delete()
        db.commit()
    repair = MemoryReconciliationService(service.base_dir, service._db_engine)
    assert not repair.apply().has_unresolved
    assert "2099" not in index.read_text()
    assert int(re.search(r"~(\d+)tok", index.read_text())[1]) < 100
    assert path.read_bytes() == before


def test_undo_reaches_a_state_note_under_its_exact_key(service):
    """Two hyphens are a valid key, and the key with one hyphen is another note."""
    store(service, OLD, kind="state")
    update = store(service, "Running.")
    path = Path(update.file_path).rename(Path(update.file_path).with_name("old--status.md"))
    other = asyncio.run(service.store("Other.", scope="global", key="old-status", kind="state"))
    before = Path(other.file_path).read_bytes()
    undo = asyncio.run(service.restore("old--status", scope="global", version=version_from(update)))
    assert undo["success"] and undo["key"] == "old--status"
    read = asyncio.run(service.get_memory("old--status", scope="global", include_history=True))
    assert [entry["content"] for entry in read["history"]] == [OLD, "Running.", OLD]
    assert path.exists() and Path(other.file_path).read_bytes() == before


def expired_session_note(service):
    """A state note with one replaced text, past the 14 days of its session."""
    context = {"terminal_id": "writer", "session_name": "run", "provider": "codex"}
    options = {"scope": "session", "key": "status", "kind": "state", "terminal_context": context}
    options["memory_type"] = "project"
    today = datetime.now(timezone.utc)
    for text, days in (("Waiting.", 21), ("Running.", 20)):
        saved = asyncio.run(
            service.store(text, occurred_at=today - timedelta(days=days), **options)
        )
    return saved, options


def session_history(service, context):
    read = asyncio.run(
        service.get_memory(
            "status", scope="session", terminal_context=context, include_history=True
        )
    )
    return read["history"]


@pytest.mark.parametrize("mode", ["llm", "append"])
@pytest.mark.parametrize("saved_again", ["before_the_cleanup", "after_its_scan"])
def test_cleanup_keeps_a_state_note_saved_again_with_the_same_text(
    service, monkeypatch, mode, saved_again
):
    from cli_agent_orchestrator.services import cleanup_service

    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: mode)
    monkeypatch.setattr(cleanup_service, "MEMORY_BASE_DIR", service.base_dir)
    replaced, options = expired_session_note(service)
    context = options["terminal_context"]
    waiting = session_history(service, context)[1]
    scan = cleanup_service._find_expired_entries
    replies = []

    def save_again():
        replies.append(asyncio.run(service.store("Running.", **options)))

    def scan_then_save(index, now):
        found = scan(index, now)
        assert [entry["key"] for entry in found] == ["status"]
        save_again()
        return found

    if saved_again == "before_the_cleanup":
        save_again()
    else:
        monkeypatch.setattr(cleanup_service, "_find_expired_entries", scan_then_save)
    asyncio.run(cleanup_service.cleanup_expired_memories())

    assert Path(replaced.file_path).exists()
    [reply] = replies
    assert reply.superseded == []  # no second undo call
    current, *older = session_history(service, context)
    assert current == {
        "date": reply.updated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "content": "Running.",
    }
    assert older == [waiting]
    undo = asyncio.run(
        service.restore(
            "status", "session", terminal_context=context, version=version_from(replaced)
        )
    )
    assert undo["restored"] == "previous_version"
    assert session_history(service, context)[0]["content"] == "Waiting."


def test_repair_keeps_the_date_of_a_same_text_save(service):
    saved, options = expired_session_note(service)
    again = asyncio.run(service.store("Running.", **options))
    index = service.get_index_path("session", saved.scope_id)
    date = f"updated:{again.updated_at.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    assert date in index.read_text()
    index.unlink()
    with service._get_db_session() as db:
        db.query(MemoryMetadataModel).delete()
        db.commit()
    assert (
        not MemoryReconciliationService(service.base_dir, service._db_engine).apply().has_unresolved
    )
    assert date in index.read_text()


def test_same_text_from_an_import_keeps_the_date_that_the_import_gives(service):
    """As with the setting off. A text without a date of its own gets the date of the save."""
    saved, options = expired_session_note(service)
    context = options["terminal_context"]
    current, waiting = session_history(service, context)
    own = datetime.strptime(current["date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    for date in (own, own + timedelta(days=3)):
        asyncio.run(service.store("Running.", occurred_at=date, **options))
        stamp = date.strftime("%Y-%m-%dT%H:%M:%SZ")
        assert session_history(service, context) == [{**current, "date": stamp}, waiting]
        assert f"updated:{stamp}" in service.get_index_path("session", saved.scope_id).read_text()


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
    repeated = asyncio.run(
        tool(content="Running.", scope="global", key="status", tags="fresh", memory_type="project")
    )
    assert repeated["action"] == "updated"
    assert "replacement" not in repeated and "superseded" not in repeated
    assert [entry["content"] for entry in history(service)["history"]] == ["Running.", "Waiting."]
    assert history(service)["tags"] == "fresh"
    version = re.search(r"version='([^']+)'", reply["replacement"])[1]
    assert asyncio.run(service.restore("status", scope="global", version=version))["success"]
    assert history(service)["content"] == "Waiting."


def test_replacement_and_undo_write_audit_lines_with_the_same_reason(
    service, monkeypatch, tmp_path
):
    from cli_agent_orchestrator.services import audit_log

    monkeypatch.setattr(audit_log, "MEMORY_BASE_DIR", tmp_path / "audit")

    def lines():
        return re.findall(
            r"\[(memory_supersede\w+)\].*?reason=(\w+)", audit_log.read_audit_log(), re.S
        )

    store(service, "Secretly waiting.", kind="state")
    assert lines() == []
    update = store(service, "Running.")
    assert update.superseded[0].reason == "state_replace"
    assert lines() == [("memory_superseded", "state_replace")]
    store(service, "Running.")
    assert len(lines()) == 1
    asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert lines() == [
        ("memory_superseded", "state_replace"),
        ("memory_supersede_undone", "state_replace"),
    ]
    assert "Secretly" not in audit_log.read_audit_log()


def test_undo_of_ordinary_notes_still_needs_automatic_supersede(service, monkeypatch):
    settings_service.set_memory_setting("supersede.auto", True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    store(service, "First.", kind="fact")
    second = store(service, "Second.")
    path = Path(second.file_path)
    before = path.read_bytes()

    def undo():
        return asyncio.run(service.restore("status", scope="global", version=version_from(second)))

    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "llm")
    assert undo()["error_kind"] == "llm_mode"
    settings_service.set_memory_setting("supersede.auto", False)
    assert undo()["error_kind"] == "disabled"
    assert path.read_bytes() == before


def test_undo_restores_previous_tags_type_and_kind(service):
    store(service, "Known.", kind="state", tags="previous", memory_type="reference")
    update = store(service, "Checking.", kind="state", tags="current", memory_type="project")
    undone = asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert undone["metadata_restored"]
    [current] = asyncio.run(service.recall(scope="global"))
    assert (current.tags, current.memory_type, current.kind) == (
        "previous",
        "reference",
        "state",
    )


def test_only_the_line_of_the_version_that_can_be_restored_is_kept(service):
    for number, tags in enumerate(("one", "two", "three", "four")):
        saved = store(service, f"Text {number}.", kind="state", tags=tags)
    path = Path(saved.file_path)
    assert path.read_text().count("<!-- memory-version: ") == 1

    undo = asyncio.run(service.restore("status", scope="global", version=version_from(saved)))
    assert undo["restored"] == "previous_version" and undo["metadata_restored"]
    [current] = asyncio.run(service.recall(scope="global"))
    assert (current.content.strip(), current.tags, current.kind) == ("Text 2.", "three", "state")
    assert path.read_text().count("<!-- memory-version: ") == 1

    back = re.search(r"version='([^']+)'", undo["reverse_undo"]).group(1)
    again = asyncio.run(service.restore("status", scope="global", version=back))
    assert again["restored"] == "previous_version" and again["metadata_restored"]
    [current] = asyncio.run(service.recall(scope="global"))
    assert (current.content.strip(), current.tags) == ("Text 3.", "four")
    assert texts(service) == ["Text 3.", "Text 2.", "Text 3.", "Text 2.", "Text 1.", "Text 0."]


NOT_REPLACED = (
    "Not replaced: this note has {}, not state. The text was added as a new entry and the "
    "note keeps its kind. Save progress under a key of its own."
)


@pytest.mark.parametrize("kind", [None, "fact", "ruling"])
def test_a_state_save_never_replaces_a_note_of_another_kind(service, kind):
    options = {"_background_compile": False}
    store(service, "First oldunique.", kind=kind, **options)
    store(service, "Second.", **options)
    # The second state save counts too: the first must not turn the note into a state note.
    for text in ("Waiting.", "Running."):
        saved = store(service, text, kind="state", **options)
        assert (saved.kind, saved.superseded) == (kind, [])
        assert saved.not_replaced == NOT_REPLACED.format(f"kind {kind}" if kind else "no kind")
    text = Path(saved.file_path).read_text()
    assert text.count("\n## ") == 4
    assert [entry["content"] for entry in history(service)["history"]] == [
        "Running.",
        "Waiting.",
        "Second.",
        "First oldunique.",
    ]
    [found] = asyncio.run(service.recall("oldunique", scope="global", search_mode="metadata"))
    assert (found.key, found.kind) == ("status", kind)


def test_a_new_note_and_a_state_note_are_replaced_without_the_message(service):
    assert store(service, "Waiting.", kind="state").not_replaced is None
    update = store(service, "Running.", kind="state")
    assert update.not_replaced is None and update.superseded[0].reason == "state_replace"


def test_with_replacement_off_a_state_save_still_changes_the_kind(service):
    settings_service.set_memory_setting("state.replace", False)
    store(service, "Known.", kind="fact", _background_compile=False)
    saved = store(service, "Waiting.", kind="state", _background_compile=False)
    assert (saved.kind, saved.not_replaced) == ("state", None)


def test_undo_in_a_retyped_note_keeps_its_entries_visible(service, monkeypatch):
    settings_service.set_memory_setting("supersede.auto", True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    store(service, "Waiting.", kind="state")
    for text in ("First fact.", "Second fact.", "Third fact."):
        saved = store(service, text, kind="fact")
    undo = asyncio.run(service.restore("status", scope="global", version=version_from(saved)))
    assert undo["restored"] == "previous_version"
    assert history(service)["content"] == "Second fact."
    text = Path(saved.file_path).read_text()
    assert all(fact in text for fact in ("First fact.", "Second fact.", "Third fact."))


def test_undo_of_an_undo_across_kinds_loses_nothing(service, monkeypatch):
    settings_service.set_memory_setting("supersede.auto", True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    store(service, "Oldest.", kind="state")
    store(service, "Waiting.")
    version = version_from(store(service, "Known.", kind="fact"))
    expected = ["Known.", "Waiting.", "Oldest."]
    for text, kind in (("Waiting.", "state"), ("Known.", "fact"), ("Waiting.", "state")):
        undo = asyncio.run(service.restore("status", scope="global", version=version))
        assert undo["restored"] == "previous_version" and undo["metadata_restored"]
        version = re.search(r"version='([^']+)'", undo["reverse_undo"]).group(1)
        expected.insert(0, text)
        [note] = asyncio.run(service.recall(scope="global"))
        assert (note.content, note.kind) == (text, kind)
        assert texts(service) == expected


def test_the_command_says_whether_it_replaced_the_text(service, monkeypatch):
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)

    def save(key, text, *options):
        arguments = ["store", text, "--scope", "global", "--key", key, *options]
        result = CliRunner().invoke(memory_command.memory, arguments)
        assert result.exit_code == 0, result.output
        return result.output

    state = ("--kind", "state")
    assert save("status", "Waiting.", *state) == "Stored global/status\n"
    assert save("status", "Running.", *state) == (
        "Stored global/status\nReplaced the previous text; it stays in the note's history.\n"
    )
    assert save("known", "Known.", "--kind", "fact") == "Stored global/known\n"
    message = NOT_REPLACED.format("kind fact")
    assert save("known", "Running.", *state) == f"Stored global/known\n{message}\n"


def mcp_tool(service, monkeypatch, remote, name):
    """An MCP memory tool that works on ``service``, directly or through a remote owner."""
    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.mcp_server import server
    from cli_agent_orchestrator.services import memory_gateway, memory_service

    monkeypatch.setattr(server, "_get_terminal_context_from_env", lambda: None)
    if remote:
        monkeypatch.setattr(main, "_get_memory_service", lambda: service)
        client = TestClient(main.app, base_url="http://localhost")

        def post(path, body):
            response = client.post(path, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: "http://owner")
        monkeypatch.setattr(memory_gateway, "_post", post)
    else:

        class LocalMemoryService(MemoryService):
            def __new__(cls):
                return service

        monkeypatch.setattr(memory_service, "MemoryService", LocalMemoryService)
    tool = getattr(server, name)
    return getattr(tool, "fn", tool)


@pytest.mark.parametrize("remote", [False, True])
def test_the_tool_says_why_a_note_was_not_replaced(service, monkeypatch, remote):
    store(service, "Known.", kind="fact")
    tool = mcp_tool(service, monkeypatch, remote, "memory_store")
    reply = asyncio.run(
        tool(
            content="Running.",
            scope="global",
            key="status",
            tags="",
            memory_type="project",
            kind="state",
        )
    )
    assert reply["success"], reply
    assert reply["replacement"] == NOT_REPLACED.format("kind fact")
    assert "superseded" not in reply


def test_merge_import_never_replaces_a_note_of_another_kind(service, monkeypatch, tmp_path):
    store(service, "Progress.", kind="state")
    export(service, monkeypatch, tmp_path / "out")
    asyncio.run(service.forget("status", scope="global"))
    store(service, "Known.", kind="fact", _background_compile=False)
    result = CliRunner().invoke(
        memory_command.memory,
        ["import", str(tmp_path / "out"), "--scope", "global", "--conflict", "merge"],
    )
    assert result.exit_code == 0, result.output
    [note] = asyncio.run(service.recall(scope="global"))
    assert note.kind == "fact"
    # A text older than the newest entry gets an "_Originally recorded: ..._" line above it.
    assert [text.splitlines()[-1] for text in texts(service)] == ["Progress.", "Known."]


@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "above, below",
    [
        (["# Deploy status"], []),
        (["# status", "# Second title"], []),
        (["# status"], ["# Notes"]),
        (["# status", ""], ["", "# Rollout scope: staging type: none", "", "# More"]),
        ([], ["# Only title"]),
    ],
)
def test_first_replacement_moves_no_title_typed_by_hand(service, above, below, line_end):
    settings_service.set_memory_setting("state.replace", False)
    first = store(service, "First.", kind="state", _background_compile=False)
    path = Path(first.file_path)
    [title, *header], entry = (
        part.splitlines() for part in path.read_text().rstrip().split("\n\n", 1)
    )
    assert title == "# status"
    path.write_bytes(line_end.join([*above, *header, *below, "", *entry, ""]).encode())

    def current():
        # CAO's own marker lines go below everything that a person typed.
        lines = path.read_text().split("\n## ", 1)[0].splitlines()
        return [line for line in lines if not line.startswith("<!-- memory-version")]

    def read():
        [memory] = asyncio.run(service.recall(scope="global"))
        return memory.scope, memory.memory_type, memory.kind, memory.content

    before = first.scope, first.memory_type, "state"
    assert read() == (*before, "First.")
    [found] = asyncio.run(service.recall(scope="global", memory_type=before[1]))
    assert found.key == "status"
    settings_service.set_memory_setting("state.replace", True)
    update = store(service, "Current.")
    assert current() == [*above, *header, *below]
    assert read() == (*before, "Current.")
    assert [entry["content"] for entry in history(service)["history"]] == ["Current.", "First."]
    undo = asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert undo["restored"] == "previous_version"
    assert current() == [*above, *header, *below]
    assert read() == (*before, "First.")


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


@pytest.mark.parametrize("kind", [None, "fact", "ruling"])
def test_ordinary_topics_are_byte_identical_when_setting_changes(
    service, tmp_path, monkeypatch, kind
):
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
