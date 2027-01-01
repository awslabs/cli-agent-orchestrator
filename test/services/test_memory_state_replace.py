"""A native state save publishes current text and recoverable history together."""

import asyncio
import os
import re
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine

from cli_agent_orchestrator.cli.commands import memory as memory_command
from cli_agent_orchestrator.clients.database import Base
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


def marker_parts(path):
    """The marker name and the start of the base64 archive, as they stand in the file."""
    [archive] = re.findall(r"cao-state-history: [^\n]* (\S{40})\S* -->", path.read_text())
    return "cao-state-history", archive


def damage_marker(path, damage):
    """Break the archive line by hand and return it as it now stands in the file."""
    text = path.read_text()
    [marker] = re.findall(r"(?m)^<!-- cao-state-history: .*$", text)
    damaged = {
        "space": marker + " ",
        "count": re.sub(r"(history: \S+) \d+", r"\1 invalid", marker),
        "indent": "  " + marker,
        "heading": "## Notes\n" + marker,
    }[damage]
    path.write_text(text.replace(marker, damaged))
    return damaged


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


@pytest.mark.parametrize("name", ["Old_Status", "old--status"])
def test_a_hand_named_state_note_reads_the_same(service, name):
    store(service, OLD, kind="state")
    path = Path(store(service, "Now\r\nrunning.").file_path)
    ordinary = history(service)
    path.rename(path.with_name(f"{name}.md"))
    read = asyncio.run(service.get_memory(name, scope="global", include_history=True))
    assert (read["key"], read["content"]) == (name, ordinary["content"])
    assert [entry["content"] for entry in read["history"]] == ["Now\r\nrunning.", OLD]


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


def test_state_history_is_outside_current_search_and_show(service, monkeypatch):
    store(service, OLD, kind="state")
    saved = store(service, "Now running.")
    leaks = marker_parts(Path(saved.file_path))
    searched = []
    tokenize = service._bm25_tokenize
    monkeypatch.setattr(
        service, "_bm25_tokenize", lambda text: searched.append(text) or tokenize(text)
    )
    for mode in ("metadata", "bm25", "hybrid"):
        assert asyncio.run(service.recall("oldunique", scope="global", search_mode=mode)) == []
    assert any("Now running." in text for text in searched)
    assert not any(leak in text for leak in leaks for text in searched)
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    result = CliRunner().invoke(memory_command.memory, ["show", "status", "--scope", "global"])
    assert result.exit_code == 0, result.output
    assert "Now running." in result.output and "oldunique" not in result.output
    assert not any(leak in result.output for leak in leaks)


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


def test_hand_edited_state_does_not_break_other_notes(service, monkeypatch, tmp_path):
    store(service, "Archived.", kind="state")
    store(service, "Older live entry.")
    settings_service.set_memory_setting("state.replace", False)
    latest = store(service, "Current findme.")
    asyncio.run(service.store("Other findme.", key="other", scope="global", kind="fact"))
    path = Path(latest.file_path)
    path.write_bytes(path.read_bytes().replace(b"Older live entry.", b"Corrected older entry."))

    for mode in ("metadata", "bm25", "hybrid"):
        rows = asyncio.run(service.recall("findme", scope="global", search_mode=mode))
        assert {row.key for row in rows} == {"status", "other"}
        rows = asyncio.run(service.recall("Corrected", scope="global", search_mode=mode))
        assert rows == []
    assert [row["content"] for row in history(service)["history"]] == [
        "Current findme.",
        "Corrected older entry.",
        "Archived.",
    ]
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    runner = CliRunner()
    result = runner.invoke(memory_command.memory, ["list", "--scope", "global"])
    assert result.exit_code == 0 and "other" in result.output
    out = tmp_path / "export"
    result = runner.invoke(
        memory_command.memory,
        ["export", "--scope", "global", "--include-history", "--output", str(out)],
    )
    assert result.exit_code == 0, result.output
    assert list(out.rglob("other.md"))
    context = {"terminal_id": "reader", "session_name": "run", "provider": "codex"}
    assert "Other findme." in service.get_memory_context(context)
    assert "Other findme." in service.get_memory_context_v2(context, "findme")


@pytest.mark.parametrize("edit", ["status", "date_only", "space", "remark"])
def test_edited_current_heading_survives_replacement_and_undo(service, edit):
    bodies = ["First.\r\nStill first.", OLD, "Third.\n\n", "Fourth. 雪"]
    store(service, bodies[0], kind="state")
    second = store(service, bodies[1])
    path = Path(second.file_path)
    preamble, boundary, latest = path.read_bytes().partition(b"\n## ")
    stamp, newline, body = latest.partition(b"\n")
    edited = {
        "status": b"Status",
        "date_only": stamp[:10],
        "space": stamp + b" ",
        "remark": stamp + b" from a hand edit",
    }
    path.write_bytes(preamble + boundary + edited[edit] + newline + body)

    store(service, bodies[2])
    fourth = store(service, bodies[3])
    assert [row["content"] for row in history(service)["history"]] == bodies[::-1]
    undo = asyncio.run(service.restore("status", scope="global", version=version_from(fourth)))
    assert undo["restored"] == "previous_version"
    assert [row["content"] for row in history(service)["history"]] == [bodies[2], *bodies[::-1]]


@pytest.mark.parametrize(
    "heading",
    [rb"\1 ", rb"\1 from a hand edit", b"## Current status"],
    ids=["space", "remark", "status"],
)
def test_same_text_save_after_heading_edit_stays_indexed(service, heading):
    store(service, "Waiting.", kind="state")
    text = "Deployment is running."
    saved = store(service, text)
    path = Path(saved.file_path)
    path.write_bytes(re.sub(rb"(?m)^(## [^\n]+)$", heading, path.read_bytes(), count=1))
    edited = path.read_bytes()

    repeated = store(service, text)
    assert repeated.superseded == []
    assert path.read_bytes() == edited  # the person's heading is no date to renew
    current = asyncio.run(service.get_memory("status", scope="global"))
    assert current is not None and current["content"] == text
    for options in ({}, {"query": "Deployment", "search_mode": "metadata"}):
        [found] = asyncio.run(service.recall(scope="global", **options))
        assert (found.key, found.content) == ("status", text)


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
    from cli_agent_orchestrator.clients.database import MemoryMetadataModel
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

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


@pytest.mark.parametrize("failed_write", ["_update_index", "_upsert_metadata"])
def test_repair_after_a_failed_same_text_save_keeps_the_new_date(
    service, monkeypatch, failed_write
):
    """With a heading that a person edited, only the file's time shows the save."""
    from cli_agent_orchestrator.clients.database import MemoryMetadataModel
    from cli_agent_orchestrator.services import cleanup_service
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
    from cli_agent_orchestrator.services.memory_service import MemoryPartialWriteError

    monkeypatch.setattr(cleanup_service, "MEMORY_BASE_DIR", service.base_dir)
    saved, options = expired_session_note(service)
    path = Path(saved.file_path)
    path.write_text(re.sub(r"(?m)^## \S+$", "## Current status", path.read_text(), count=1))
    old = datetime.now(timezone.utc) - timedelta(days=20)
    os.utime(path, (old.timestamp(), old.timestamp()))
    with service._get_db_session() as db:
        db.query(MemoryMetadataModel).one().updated_at = old
        db.commit()

    def full_disk(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(service, failed_write, full_disk)
        with pytest.raises(MemoryPartialWriteError):
            asyncio.run(service.store("Running.", **options))
    MemoryReconciliationService(service.base_dir, service._db_engine).apply()
    changed = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    index = service.get_index_path("session", saved.scope_id).read_text()
    assert f"updated:{changed.strftime('%Y-%m-%dT%H:%M:%SZ')}" in index
    with service._get_db_session() as db:
        assert (
            db.query(MemoryMetadataModel).one().updated_at.replace(tzinfo=timezone.utc) == changed
        )
    asyncio.run(cleanup_service.cleanup_expired_memories())
    assert "\n## Current status\nRunning." in path.read_text()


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


def test_retyped_ruling_with_crlf_pins_current_text(service):
    store(service, "Before.", kind="state")
    store(service, "Second\r\nline.")
    store(service, "Ship after review.", kind="ruling")
    settings_service.set_memory_setting("injection.note_rulings", ["status"])
    context = {"terminal_id": "reader", "session_name": "run", "provider": "codex"}
    assert "Ship after review." in service.get_memory_context_v2(context, "review")
    assert history(service)["history"][1]["content"] == "Second\r\nline."


def test_repair_uses_current_state_date_and_size(service):
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    store(service, "Archived " + "text " * 1000, kind="state")
    store(service, "Old live\r\n## 2099-01-01T00:00:00Z\nBody heading")
    settings_service.set_memory_setting("state.replace", False)
    current = store(service, "Current.")
    path = Path(current.file_path)
    before = path.read_bytes()
    repair = MemoryReconciliationService(service.base_dir, service._db_engine)
    assert not repair.apply().has_unresolved
    index = service.get_index_path("global", None).read_text()
    assert "2099-01-01" not in index
    assert int(re.search(r"~(\d+)tok", index)[1]) < 100
    assert path.read_bytes() == before


@pytest.mark.parametrize("add_headings", [False, True])
@pytest.mark.parametrize("heading", ["## Status", r"\1 from a hand edit"], ids=["status", "remark"])
def test_repair_rebuilds_a_state_note_with_an_edited_heading(service, heading, add_headings):
    from cli_agent_orchestrator.clients.database import MemoryMetadataModel
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    first = datetime(2020, 1, 1, tzinfo=timezone.utc)
    store(service, "Archived.", kind="state", occurred_at=first)
    saved = store(service, "Current.\n## 1999-01-01T00:00:00Z\nBody heading.")
    path = Path(saved.file_path)
    path.write_text(re.sub(r"(?m)^(## \S+)$", heading, path.read_text(), count=1))
    before = path.read_bytes()
    with service._get_db_session() as db:
        db.query(MemoryMetadataModel).delete()
        db.commit()
    service.get_index_path("global", None).unlink()

    repair = MemoryReconciliationService(service.base_dir, service._db_engine)
    report = repair.apply(add_headings=add_headings)
    assert not report.has_unresolved
    [record] = report.records
    assert record.status == "repaired" and record.finding.kind == "fallback_dates"
    with service._get_db_session() as db:
        [row] = db.query(MemoryMetadataModel).all()
        assert row.created_at.replace(tzinfo=timezone.utc) == first
        changed = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        assert row.updated_at.replace(tzinfo=timezone.utc) == changed
    [found] = asyncio.run(service.recall("Current", scope="global"))
    assert found.key == "status"
    assert path.read_bytes() == before
    assert [row["content"] for row in history(service)["history"]][1:] == ["Archived."]


def test_repair_keeps_the_date_below_an_indented_archive_with_crlf(service):
    from cli_agent_orchestrator.clients.database import MemoryMetadataModel
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    store(service, "Archived.", kind="state", occurred_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    latest = datetime(2020, 1, 2, tzinfo=timezone.utc)
    path = Path(store(service, "Current.", occurred_at=latest).file_path)
    damage_marker(path, "indent")
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    with service._get_db_session() as db:
        db.query(MemoryMetadataModel).delete()
        db.commit()
    MemoryReconciliationService(service.base_dir, service._db_engine).apply()
    with service._get_db_session() as db:
        [row] = db.query(MemoryMetadataModel).all()
        assert row.updated_at.replace(tzinfo=timezone.utc) == latest


@pytest.mark.parametrize("damage", ["space", "count", "indent", "heading"])
def test_add_headings_leaves_a_damaged_archive_in_the_header(service, damage):
    from cli_agent_orchestrator.clients.database import MemoryMetadataModel
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    store(service, "Archived.", kind="state")
    path = Path(store(service, "Current.").file_path)
    path.write_text(re.sub(r"(?m)^## \S+$", "## Status", path.read_text(), count=1))
    damage_marker(path, damage)
    before = path.read_bytes()
    with service._get_db_session() as db:
        db.query(MemoryMetadataModel).delete()
        db.commit()

    # A heading above the archive would hide it from the compiler and the vault move.
    repair = MemoryReconciliationService(service.base_dir, service._db_engine)
    [record] = repair.apply(add_headings=True).records
    assert record.status == "repaired"
    assert "heading was added" not in record.finding.message
    assert path.read_bytes() == before


def test_damaged_state_archive_does_not_break_history_export(service, monkeypatch, tmp_path):
    store(service, "Archived.", kind="state")
    saved = store(service, "Current findme.")
    asyncio.run(service.store("Other findme.", key="other", scope="global"))
    path = Path(saved.file_path)
    damaged = re.sub(rb"(cao-state-history: [^\n]+ )[^ ]+ -->", rb"\1! -->", path.read_bytes())
    path.write_bytes(damaged)
    assert [entry["content"] for entry in history(service)["history"]] == ["Current findme."]
    current = asyncio.run(service.recall("findme", scope="global"))
    assert {record.key for record in current} == {"other", "status"}
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    out = tmp_path / "export"
    result = CliRunner().invoke(
        memory_command.memory,
        ["export", "--scope", "global", "--include-history", "--output", str(out)],
    )
    assert result.exit_code == 0, result.output
    assert list(out.rglob("other.md"))
    assert path.read_bytes() == damaged


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("damage", ["archive", "space", "count", "indent", "heading"])
def test_get_with_history_says_that_a_damaged_archive_leaves_a_gap(
    service, monkeypatch, damage, remote
):
    store(service, "Archived.", kind="state")
    store(service, "Visible.")
    settings_service.set_memory_setting("state.replace", False)
    path = Path(store(service, "Current.", _background_compile=False).file_path)
    tool = mcp_tool(service, monkeypatch, remote, "memory_get")

    def get(include_history):
        reply = asyncio.run(
            tool(key="status", scope="global", include_history=include_history, max_chars=8000)
        )
        assert reply["success"], reply
        return reply["memory"]

    whole = get(True)
    assert [entry["content"] for entry in whole["history"]] == ["Current.", "Visible.", "Archived."]
    assert "history_incomplete" not in whole and "history_hint" not in whole

    if damage == "archive":
        text = path.read_text()
        path.write_text(re.sub(r"(history: [^\n]+ )[^ ]+ -->", r"\1! -->", text))
    else:
        damage_marker(path, damage)
    before = path.read_bytes()
    lines = path.read_text().splitlines()
    number = next(i for i, line in enumerate(lines, 1) if "cao-state-history:" in line)

    partial = get(True)
    assert [entry["content"] for entry in partial["history"]] == ["Current.", "Visible."]
    assert partial["history_incomplete"] is True
    assert partial["history_hint"] == (
        f"line {number} looks like earlier texts that CAO can't read, so the history may be "
        "incomplete. If the line is only an example, put it inside a sentence."
    )
    assert "history_incomplete" not in get(False)
    assert path.read_bytes() == before


@pytest.mark.parametrize("windows", ["first", "last", "both"])
def test_a_damaged_archive_hides_no_entry_with_other_line_ends(
    service, monkeypatch, tmp_path, windows
):
    store(service, "Archived.", kind="state")
    store(service, "Visible.")
    settings_service.set_memory_setting("state.replace", False)
    path = Path(store(service, "Current.", _background_compile=False).file_path)
    damage_marker(path, "indent")
    parts = re.split(r"(\n## \S+)\n", path.read_text())
    assert len(parts) == 5
    first, last = ("\r\n" if windows in (end, "both") else "\n" for end in ("first", "last"))
    path.write_bytes("".join([*parts[:2], first, *parts[2:4], last, parts[4]]).encode())

    read = history(service)
    assert [entry["content"] for entry in read["history"]] == ["Current.", "Visible."]
    assert read["history_incomplete"] is True
    export(service, monkeypatch, tmp_path / "out", "--include-history")
    assert "Visible." in (tmp_path / "out" / "history" / "status.md").read_text()


def export(service, monkeypatch, out, *flags, exit_code=0):
    monkeypatch.setattr(memory_command, "_get_memory_service", lambda: service)
    result = CliRunner().invoke(
        memory_command.memory, ["export", "--scope", "global", "--output", str(out), *flags]
    )
    assert result.exit_code == exit_code, result.output
    return result.output


INCOMPLETE_NOTE = (
    "looks like earlier texts that CAO can't read, so the history may be incomplete{}. "
    "If the line is only an example, put it inside a sentence and export again.\n"
)
KEPT = "; the older file was kept"


@pytest.mark.parametrize("damage", ["archive", "space", "count", "indent", "heading"])
@pytest.mark.parametrize("target", ["bundle", "bundle.tar.gz"])
def test_history_export_names_a_note_with_an_unreadable_archive(
    service, monkeypatch, tmp_path, caplog, damage, target
):
    store(service, "Archived.", kind="state")
    path = Path(store(service, "Current.").file_path)
    asyncio.run(service.store("Other.", key="other", scope="global"))
    out = tmp_path / target
    assert "may be incomplete" not in export(service, monkeypatch, out, "--include-history")

    if damage == "archive":
        text = path.read_text()
        path.write_text(re.sub(r"(history: [^\n]+ )[^ ]+ -->", r"\1! -->", text))
    else:
        damage_marker(path, damage)
    lines = path.read_text().splitlines()
    number = next(i for i, line in enumerate(lines, 1) if "cao-state-history:" in line)

    assert "may be incomplete" not in export(service, monkeypatch, tmp_path / f"plain-{target}")
    assert "okf_export_unreadable_state_history" not in caplog.text
    output = export(service, monkeypatch, tmp_path / f"new-{target}", "--include-history")
    named = f"  'status.md': line {number} "
    assert "  history may be incomplete: 1\n" + named + INCOMPLETE_NOTE.format("") in output
    assert "'other.md'" not in output
    assert "okf_export_unreadable_state_history key=status" in caplog.text

    if target == "bundle":
        output = export(service, monkeypatch, out, "--include-history")
        assert named + INCOMPLETE_NOTE.format(KEPT) in output
        assert "Archived." in (out / "history" / "status.md").read_text()
    else:
        before = out.read_bytes()
        output = export(service, monkeypatch, out, "--include-history", exit_code=1)
        assert out.read_bytes() == before
        assert "already exists and was not replaced" in output
        assert "Choose another file name." in output
        assert named + INCOMPLETE_NOTE.format("") in output and "Exported scope" not in output


def test_an_example_line_in_an_ordinary_note_gets_the_same_true_message(
    service, monkeypatch, tmp_path
):
    store(service, "First.", kind="fact")
    store(service, "Second.")
    out = tmp_path / "out"
    export(service, monkeypatch, out, "--include-history")
    path = Path(store(service, "```\n<!-- cao-state-history: example -->\n```").file_path)
    output = export(service, monkeypatch, out, "--include-history")
    assert INCOMPLETE_NOTE.format(KEPT) in output

    path.write_text(path.read_text().replace("\n<!-- cao", "\nWrite <!-- cao"))
    output = export(service, monkeypatch, out, "--include-history")
    assert "may be incomplete" not in output
    assert "Second." in (out / "history/status.md").read_text()


def test_a_partial_history_never_replaces_the_file_of_an_earlier_export(
    service, monkeypatch, tmp_path
):
    store(service, "Archived.", kind="state")
    store(service, "Older visible.")
    settings_service.set_memory_setting("state.replace", False)
    path = Path(store(service, "Current.").file_path)
    export(service, monkeypatch, tmp_path / "old", "--include-history")
    path.write_text(re.sub(r"(history: [^\n]+ )[^ ]+ -->", r"\1! -->", path.read_text()))

    for name in ("old", "new"):
        export(service, monkeypatch, tmp_path / name, "--include-history", "--prune")

    old, new = ((tmp_path / name / "history/status.md").read_text() for name in ("old", "new"))
    assert "Archived." in old and "Older visible." in old
    assert "Archived." not in new and "Older visible." in new


INDEX = "# Index\n\n* [other](other.md) - Other.\n* [status](status.md) - Current.\n"


def read_bundle(out, folder):
    """The files of a bundle by name; a tarball is first unpacked into ``folder``."""
    if out.name.endswith(".tar.gz"):
        with tarfile.open(out) as tar:
            tar.extractall(folder, filter="data")
        out = folder
    return out, {p.relative_to(out).as_posix(): p.read_bytes() for p in out.rglob("*.md")}


@pytest.mark.parametrize("damage", ["count", "indent"])
@pytest.mark.parametrize("target", ["bundle", "bundle.tar.gz"])
def test_the_index_of_a_bundle_names_a_note_with_an_incomplete_history(
    service, monkeypatch, tmp_path, damage, target
):
    store(service, "Archived.", kind="state")
    path = Path(store(service, "Current.").file_path)
    asyncio.run(service.store("Other.", key="other", scope="global"))
    export(service, monkeypatch, tmp_path / f"good-{target}", "--include-history")
    _, good = read_bundle(tmp_path / f"good-{target}", tmp_path / "good")
    assert good["index.md"].decode() == INDEX

    damage_marker(path, damage)
    lines = path.read_text().splitlines()
    number = next(i for i, line in enumerate(lines, 1) if "cao-state-history:" in line)
    export(service, monkeypatch, tmp_path / target, "--include-history")
    bundle, files = read_bundle(tmp_path / target, tmp_path / "unpacked")
    index = files["index.md"].decode()
    assert index.startswith(INDEX + "\n## History may be incomplete\n\n")
    section = index[len(INDEX) :]
    assert f"\n* `status.md`: line {number} " + INCOMPLETE_NOTE.format("") in section
    assert "other" not in section and "](" not in section

    # Without the history nothing is missing, so there is nothing to say.
    export(service, monkeypatch, tmp_path / f"plain-{target}")
    _, plain = read_bundle(tmp_path / f"plain-{target}", tmp_path / "plain")
    assert plain["index.md"].decode() == INDEX

    # The section is not a note: import gives what it gives for the healthy index.
    stores = []
    for name, text in (("with", index), ("without", INDEX)):
        (bundle / "index.md").write_text(text)
        engine = create_engine(f"sqlite:///{tmp_path / name}.db")
        Base.metadata.create_all(bind=engine)
        copy = MemoryService(tmp_path / f"{name}-memory", engine)
        report = copy.import_memories("okf", bundle, "global", "skip", False)
        assert (report.imported, report.rejected, report.see_also_dropped) == (2, 0, 0)
        assert not report.errors and not report.warnings
        records = asyncio.run(copy.recall(scope="global", limit=100))
        stores.append({r.key: (r.content, r.kind, r.tags) for r in records})
    assert stores[0] == stores[1] and set(stores[0]) == {"other", "status"}
    assert "incomplete" not in str(stores[0])


def test_a_second_export_leaves_the_index_with_an_incomplete_history_alone(
    service, monkeypatch, tmp_path
):
    store(service, "Archived.", kind="state")
    store(service, "Older visible.")
    settings_service.set_memory_setting("state.replace", False)
    path = Path(store(service, "Current.").file_path)
    damage_marker(path, "count")
    out = tmp_path / "out"
    assert KEPT not in export(service, monkeypatch, out, "--include-history")
    index = (out / "index.md").read_bytes()
    assert b"## History may be incomplete" in index
    assert KEPT in export(service, monkeypatch, out, "--include-history")
    assert (out / "index.md").read_bytes() == index


@pytest.mark.parametrize("prune", [(), ("--prune",)], ids=["keep", "prune"])
@pytest.mark.parametrize("scope", ["global", "session", "agent"])
def test_a_later_export_without_history_still_names_the_incomplete_file(
    service, monkeypatch, tmp_path, caplog, scope, prune
):
    def save(text, name):
        context = {"session_name": name, "agent_profile": name}
        saved = service.store(
            text, scope=scope, key=f"status-{name}", kind="state", terminal_context=context
        )
        return Path(asyncio.run(saved).file_path)

    for text in ("Archived.", "Older visible.", "Current."):
        settings_service.set_memory_setting("state.replace", text != "Current.")
        bad, _ = save(text, "bad"), save(text, "good")
    intact = bad.read_text()
    damage_marker(bad, "count")
    flags = ("--scope", scope, "--include-private")
    folder = "" if scope == "global" else "bad/"
    out = tmp_path / "out"
    history_file = out / "history" / folder / "status-bad.md"

    export(service, monkeypatch, out, *flags, "--include-history")
    index, partial = (out / "index.md").read_bytes(), history_file.read_bytes()
    assert b"Older visible." in partial and b"Archived." not in partial

    caplog.clear()
    output = export(service, monkeypatch, out, *flags, *prune)
    assert "  history may be incomplete: 1\n" in output
    assert f"  '{folder}status-bad.md': line " in output and KEPT in output
    assert "okf_export_unreadable_state_history key=status-bad" in caplog.text
    assert history_file.read_bytes() == partial
    assert (out / "index.md").read_bytes() == index
    section = index.decode().split("\n## History may be incomplete\n")[1]
    assert f"* `{folder}status-bad.md`: line " in section and "status-good" not in section

    # A target without a history file has nothing that can be incomplete.
    caplog.clear()
    for name in ("fresh", "fresh.tar.gz", "fresh.tar.gz"):
        output = export(service, monkeypatch, tmp_path / name, *flags)
        assert "may be incomplete" not in output
    _, files = read_bundle(tmp_path / "fresh.tar.gz", tmp_path / "unpacked")
    for text in (files["index.md"], (tmp_path / "fresh" / "index.md").read_bytes()):
        assert b"may be incomplete" not in text
    assert "okf_export_unreadable_state_history" not in caplog.text

    bad.write_text(intact)
    output = export(service, monkeypatch, out, *flags, *prune, "--include-history")
    assert "may be incomplete" not in output
    assert b"may be incomplete" not in (out / "index.md").read_bytes()
    assert b"Archived." in history_file.read_bytes()


def test_a_note_skipped_for_a_secret_is_not_also_named_for_its_history(
    service, monkeypatch, tmp_path
):
    store(service, "Archived.", kind="state")
    path = Path(store(service, "Key AKIA" + "ABCDEFGHIJKLMNOP").file_path)
    damage_marker(path, "count")
    output = export(service, monkeypatch, tmp_path / "out", "--include-history")
    assert "skipped 'status'" in output and "may be incomplete" not in output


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
    texts = [entry["content"] for entry in history(service)["history"]]
    assert texts == ["Text 3.", "Text 2.", "Text 3.", "Text 2.", "Text 1.", "Text 0."]


def test_state_append_does_not_search_old_live_text(service):
    store(service, "oldarchived", kind="state")
    store(service, "oldvisible\n## 2001-01-01T00:00:00Z\nbody heading")
    settings_service.set_memory_setting("state.replace", False)
    store(service, "Current.")
    for mode in ("metadata", "bm25", "hybrid"):
        assert asyncio.run(service.recall("oldvisible", scope="global", search_mode=mode)) == []
    assert history(service)["history"][1]["content"].startswith("oldvisible\n## 2001")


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
    # The archive is base64, so its words alone can't show that the raw line leaked.
    leaks = marker_parts(Path(update.file_path))
    assert not any(leak in path.read_text() for leak in leaks for path in files)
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
    assert "cao-state-history" not in text and text.count("\n## ") == 4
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


def test_a_fact_with_an_archive_shows_all_its_visible_entries(service):
    from cli_agent_orchestrator.services.memory_content_links import extract_content_link_targets
    from cli_agent_orchestrator.services.memory_entities import extract_mentions

    store(service, "Archived oldunique.", kind="state")
    store(service, "Current stateunique.")
    store(service, "Known factunique. [[fact-link]] PR #1234", kind="fact")
    saved = store(service, "Waiting newunique.", kind="state")
    assert saved.kind == "fact" and saved.not_replaced
    for mode in ("metadata", "bm25", "hybrid"):
        for word in ("stateunique", "factunique", "newunique"):
            rows = asyncio.run(service.recall(word, scope="global", search_mode=mode))
            assert [(row.key, row.content) for row in rows] == [("status", "Waiting newunique.")]
        assert asyncio.run(service.recall("oldunique", scope="global", search_mode=mode)) == []
    text = Path(saved.file_path).read_text()
    assert extract_content_link_targets(text, service._sanitize_key) == ["fact-link"]
    assert extract_mentions(text, {}) == {"pr:1234": "content"}


def test_undo_of_an_undo_across_kinds_archives_nothing(service, monkeypatch):
    settings_service.set_memory_setting("supersede.auto", True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    store(service, "Archived.", kind="state")
    store(service, "Waiting.")
    version = version_from(store(service, "Known.", kind="fact"))
    texts = ["Known.", "Waiting.", "Archived."]
    for text, kind in (("Waiting.", "state"), ("Known.", "fact"), ("Waiting.", "state")):
        undo = asyncio.run(service.restore("status", scope="global", version=version))
        assert undo["restored"] == "previous_version" and undo["metadata_restored"]
        version = re.search(r"version='([^']+)'", undo["reverse_undo"]).group(1)
        texts.insert(0, text)
        [note] = asyncio.run(service.recall(scope="global"))
        assert (note.content, note.kind) == (text, kind)
        assert [entry["content"] for entry in history(service)["history"]] == texts
        visible = Path(note.file_path).read_text()
        assert visible.count("\n## ") == len(texts) - 1 and "Known." in visible


def test_undo_of_a_fact_with_an_archive_needs_automatic_supersede(service, monkeypatch):
    settings_service.set_memory_setting("supersede.auto", True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    store(service, "Archived.", kind="state")
    store(service, "Waiting.")
    store(service, "First fact.", kind="fact")
    saved = store(service, "Second fact.")
    before = Path(saved.file_path).read_bytes()
    settings_service.set_memory_setting("supersede.auto", False)
    undo = asyncio.run(service.restore("status", scope="global", version=version_from(saved)))
    assert undo.get("error_kind") == "disabled"
    assert Path(saved.file_path).read_bytes() == before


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
    texts = [entry["content"].splitlines()[-1] for entry in history(service)["history"]]
    assert texts == ["Progress.", "Known."]


def test_compaction_leaves_a_state_note_without_an_archive_alone(service, monkeypatch):
    from unittest.mock import Mock

    from cli_agent_orchestrator.services import wiki_compiler

    settings_service.set_memory_setting("state.replace", False)
    path = Path(store(service, "Waiting.", kind="state").file_path)
    before = path.read_bytes()
    assert b"cao-state-history" not in before
    settings_service.set_memory_setting("state.replace", True)
    compile_article = Mock(side_effect=AssertionError("compiler received a state note"))
    monkeypatch.setattr(wiki_compiler, "compile", compile_article)
    assert asyncio.run(service.compact(key="status"))["status"] == "refused:state_history"
    compile_article.assert_not_called()
    assert path.read_bytes() == before


def test_recall_logs_a_note_it_can_not_read(service, caplog):
    path = Path(store(service, "Waiting.", kind="state").file_path)
    path.write_bytes(b"\xff")
    assert asyncio.run(service.recall(scope="global")) == []
    assert "Recall skipped an unreadable note" in caplog.text and str(path) in caplog.text


def test_state_archive_blocks_both_compile_paths_when_setting_is_off(service, monkeypatch):
    from unittest.mock import Mock

    from cli_agent_orchestrator.services import wiki_compiler

    schedule = Mock()
    compile_article = Mock(side_effect=AssertionError("compiler received a state archive"))
    monkeypatch.setattr(service, "_schedule_background_compile", schedule)
    monkeypatch.setattr(wiki_compiler, "compile", compile_article)
    store(service, "Archived.", kind="state")
    store(service, "Current.")
    settings_service.set_memory_setting("state.replace", False)
    fact = store(service, "Now a fact.", kind="fact")
    schedule.assert_not_called()
    path = Path(fact.file_path)
    before = path.read_bytes()
    assert asyncio.run(service.compact(key="status"))["status"] == "refused:state_history"
    compile_article.assert_not_called()
    assert path.read_bytes() == before


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("damage", ["space", "count", "indent", "heading"])
def test_damaged_archive_marker_blocks_both_compile_paths(service, monkeypatch, enabled, damage):
    from unittest.mock import Mock

    from cli_agent_orchestrator.services import wiki_compiler

    store(service, "Archived.", kind="state")
    second = store(service, "Current.")
    path = Path(second.file_path)
    damaged = damage_marker(path, damage)
    before = path.read_bytes()
    settings_service.set_memory_setting("state.replace", enabled)

    compile_article = Mock(side_effect=AssertionError("compiler received a damaged state archive"))
    schedule = Mock()
    monkeypatch.setattr(wiki_compiler, "compile", compile_article)
    monkeypatch.setattr(service, "_schedule_background_compile", schedule)
    assert asyncio.run(service.compact(key="status"))["status"] == "refused:state_history"
    assert path.read_bytes() == before
    compile_article.assert_not_called()

    # A save to an ordinary kind appends without replacing the damaged archive.
    store(service, "Now a fact.", kind="fact")
    schedule.assert_not_called()
    appended = path.read_bytes()
    assert damaged in appended.decode()
    assert asyncio.run(service.compact(key="status"))["status"] == "refused:state_history"
    assert path.read_bytes() == appended
    compile_article.assert_not_called()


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


def test_first_replacement_archives_each_entry_of_a_windows_file(service):
    settings_service.set_memory_setting("state.replace", False)
    store(service, "First é\nline", kind="state", _background_compile=False)
    saved = store(service, "Second 雪\n\nline", _background_compile=False)
    path = Path(saved.file_path)
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    settings_service.set_memory_setting("state.replace", True)
    update = store(service, "Current.")
    assert [entry["content"] for entry in history(service)["history"]] == [
        "Current.",
        "Second 雪\r\n\r\nline",
        "First é\r\nline",
    ]
    asyncio.run(service.restore("status", scope="global", version=version_from(update)))
    assert history(service)["history"][0]["content"] == "Second 雪\r\n\r\nline"


@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "above, below",
    [
        (["# Deploy status"], []),
        (["# status", "# Second title"], []),
        (["# status"], ["# Notes"]),
        (["# status", ""], ["", "# Rollout scope: staging type: none", "", "# More"]),
        (["# Rollout scope: staging type: none"], []),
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
        return [
            line for line in lines if not re.match("<!-- (memory-version|cao-state-hist)", line)
        ]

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


def test_an_indented_title_with_a_comment_is_not_read_as_scope_or_type(service):
    first = store(service, "First.", kind="state")
    path = Path(first.file_path)
    path.write_text(" # Rollout <!-- scope: staging type: none -->\n" + path.read_text())
    for filters in ({}, {"memory_type": first.memory_type}):
        [memory] = asyncio.run(service.recall(scope="global", **filters))
        assert (memory.scope, memory.memory_type) == (first.scope, first.memory_type)


@pytest.mark.parametrize("form", ["version", "compiled"])
def test_first_replacement_of_a_windows_file_archives_no_header(service, form):
    settings_service.set_memory_setting("state.replace", False)
    path = Path(store(service, "First.", kind="state", _background_compile=False).file_path)
    header, _, entry = path.read_text(encoding="utf-8").partition("\n## ")
    line = {
        "version": '<!-- memory-version: {"version":"v","type":"reference","tags":""} -->',
        "compiled": f"<!-- cao-compiled: {entry[:20]} entries=1 -->",
    }[form]
    text = f"{header.rstrip()}\n{line}\n\n## {entry}\n## 2026-01-02T00:00:00Z\nSecond.\n"
    path.write_bytes(text.replace("\n", "\r\n").encode())
    settings_service.set_memory_setting("state.replace", True)
    store(service, "Current.")
    archived = [entry["content"] for entry in history(service)["history"][1:]]
    if form == "version":
        assert archived == ["Second.", "First."]
    else:  # one compiled text, as in a file with LF
        assert archived == ["First.\r\n\r\n## 2026-01-02T00:00:00Z\r\nSecond."]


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
