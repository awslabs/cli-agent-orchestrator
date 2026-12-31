"""``vault migrate --delete-source`` takes originals out of the store without destroying them."""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from test.fixtures.vault_factory import build_vault_fixture
from test.services.vault import test_vault_migration_lifecycle as lifecycle
from test.services.vault.test_vault_migrate import _migrate, _store, svc  # noqa: F401

import pytest

from cli_agent_orchestrator.cli.commands.memory import _fixture_findings
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import (
    MemoryMetadataModel,
    MemoryRelationshipModel,
    VaultMigrationReceiptModel,
)
from cli_agent_orchestrator.services import memory_doctor, memory_service, settings_service
from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
from cli_agent_orchestrator.services.memory_relationship_service import MemoryRelationshipService
from cli_agent_orchestrator.services.memory_service import _topic_lock
from cli_agent_orchestrator.services.vault import migrate, reconcile, scan
from cli_agent_orchestrator.services.vault.binding import VaultBinding
from cli_agent_orchestrator.services.vault.config import FolderMapping, VaultConfig

DELETE = {"apply": True, "delete_source": True, "confirm_delete_source": True}
ALL = {"scope": "global", "scan_all": True}
LATER = "\n## 2026-01-01T00:00:00Z\nAdded later.\n"


def path_of(svc, key, scope="global"):  # noqa: F811
    return svc.get_wiki_path(scope, None, key)


def set_aside(svc, key):  # noqa: F811
    result = asyncio.run(
        svc.forget(key, scope="global", target="native", set_aside_if=lambda _note: True)
    )
    return Path(result.paths[0])


def readers(svc, key):  # noqa: F811
    """Who still finds this note, by name."""
    MemoryReconciliationService(svc.base_dir, svc._db_engine).apply()
    names = {
        mode: [note.key for note in asyncio.run(svc.recall("zebraword", search_mode=mode, **ALL))]
        for mode in ("metadata", "bm25", "hybrid")
    }
    names["index"] = [key] if key in svc.get_index_path("global", None).read_text() else []
    names["doctor"] = [path.stem for _, path in memory_doctor._topic_files(svc.base_dir)]
    return {name for name, found in names.items() if key in found}


def test_nothing_reads_a_note_that_is_set_aside(svc):  # noqa: F811
    longest = "k" * 60
    _store(svc, longest, "zebraword")
    before = path_of(svc, longest).read_bytes()
    assert readers(svc, longest) == {"metadata", "bm25", "hybrid", "index", "doctor"}

    aside = set_aside(svc, longest)

    assert readers(svc, longest) == set()
    assert _fixture_findings(svc.base_dir) == []
    assert aside.name.startswith(f"{longest}.md.moved-") and aside.read_bytes() == before


def test_the_move_names_the_new_file(tmp_path, svc):  # noqa: F811
    _store(svc, "note", "Some text.")
    before = path_of(svc, "note").read_bytes()
    report = _migrate(svc, build_vault_fixture(tmp_path), **DELETE)
    aside = Path(report.set_aside["note"])
    assert aside.parent == path_of(svc, "note").parent and aside.read_bytes() == before
    assert report.deleted_source == 1 and not path_of(svc, "note").exists()


def test_a_note_set_aside_twice_leaves_two_files(tmp_path, svc, monkeypatch):  # noqa: F811
    class SameSecond(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, tzinfo=tz)

    files = []
    for text in ("First life.", "Second life."):
        _store(svc, "note", text)
        with monkeypatch.context() as clock:
            clock.setattr(memory_service, "datetime", SameSecond)
            files.append(set_aside(svc, "note"))
    assert [path.name for path in files] == [
        "note.md.moved-20260101T000000Z",
        "note.md.moved-20260101T000000Z-2",
    ]
    assert "First life." in files[0].read_text() and "Second life." in files[1].read_text()


def test_later_saves_under_the_same_key_do_not_touch_the_file(tmp_path, svc):  # noqa: F811
    _store(svc, "note", "Old zebraword.")
    aside = set_aside(svc, "note")
    before = aside.read_bytes()

    for scope in ("global", "federated"):
        for text in ("New zebraword.", "Newer zebraword."):
            asyncio.run(svc.store(text, scope=scope, key="note"))
        [note] = asyncio.run(svc.recall("zebraword", scope=scope))
        assert "Newer" in note.content and "Old" not in path_of(svc, "note", scope).read_text()
        asyncio.run(svc.forget("note", scope=scope))
        assert not path_of(svc, "note", scope).exists()
    assert aside.read_bytes() == before


def test_a_save_just_before_the_lock_keeps_the_note_active(
    tmp_path, svc, monkeypatch  # noqa: F811
):
    _store(svc, "note", "Original.")
    source, real = path_of(svc, "note"), svc.forget

    async def forget_after_a_save(*args, **kwargs):
        with _topic_lock(source), source.open("a", encoding="utf-8") as note:
            note.write(LATER)
        return await real(*args, **kwargs)

    monkeypatch.setattr(svc, "forget", forget_after_a_save)
    report = _migrate(svc, build_vault_fixture(tmp_path), **DELETE)

    assert "changed during the move" in report.source_kept["note"]
    assert (report.deleted_source, report.set_aside, report.failed) == (0, {}, 0)
    assert source.read_text(encoding="utf-8").endswith("Added later.\n")


def test_an_edit_of_the_vault_note_during_the_move_keeps_the_original(tmp_path, svc):  # noqa: F811
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Only copy.")

    def edit_then_refresh(path):
        Path(path).write_text(Path(path).read_text().replace("Only copy.", "Edited."))
        reconcile.reconcile(fixture.vault, apply=True)

    report = _migrate(svc, fixture, refresh=edit_then_refresh, **DELETE)

    assert "changed during the move" in report.source_kept["note"]
    assert "Only copy." in path_of(svc, "note").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "line",
    [
        "<!-- id: A note about the incident timeline -->",
        "<!-- cao-kind: fact -->",
        "<!-- source-provider: claude_code -->",
        "# note",
    ],
)
def test_a_line_that_only_looks_like_the_header_moves(tmp_path, svc, line):  # noqa: F811
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Dated text.")
    source = path_of(svc, "note")
    source.write_text(source.read_text().replace("\n## ", f"\n{line}\n\n## ", 1))

    assert _migrate(svc, fixture, **DELETE).migrated == 1

    body = (fixture.root / "CAO" / "note.md").read_text(encoding="utf-8").split("---\n", 2)[2]
    assert body.startswith(f"{line}\n\n## ") and "| scope: global |" not in body


def test_several_version_lines_of_cao_do_not_move(tmp_path, svc):  # noqa: F811
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Dated text.")
    source = path_of(svc, "note")
    version = '<!-- memory-version: {"version":"v","type":"reference","tags":""} -->\n'
    source.write_text(source.read_text().replace("-->\n", "-->\n" + version * 2, 1))
    assert _migrate(svc, fixture, apply=True).migrated == 1
    assert "memory-version" not in (fixture.root / "CAO" / "note.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("intro", ["An introduction.\n", "# My heading\nAn introduction.\n"])
def test_a_version_line_that_a_save_puts_near_own_text_does_not_move(
    tmp_path, svc, monkeypatch, intro  # noqa: F811
):
    monkeypatch.setenv("CAO_MEMORY_SUPERSEDE_AUTO", "true")
    monkeypatch.setenv("CAO_MEMORY_COMPILE_MODE", "append")
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "First text.")
    source = path_of(svc, "note")
    source.write_text(source.read_text().replace("\n## ", f"\n{intro}\n## ", 1))
    _store(svc, "note", "Second text.")
    assert "-->\n\n" in source.read_text() and "<!-- memory-version: " in source.read_text()

    assert _migrate(svc, fixture, **DELETE).migrated == 1

    body = (fixture.root / "CAO" / "note.md").read_text(encoding="utf-8").split("---\n", 2)[2]
    assert body.startswith(f"{intro}\n## ") and "<!--" not in body
    assert "First text." in body and "Second text." in body


@pytest.mark.parametrize("dated", [True, False])
def test_a_dry_run_names_a_note_that_is_too_long(tmp_path, svc, dated):  # noqa: F811
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Dated text.")
    source = path_of(svc, "note")
    text = source.read_text() + LATER + "a" * fixture.vault.max_note_bytes
    if not dated:
        text = text.replace("\n## ", "\n## On ")
    source.write_bytes(text.replace("\n", "\r\n").encode())
    before = source.read_bytes()

    planned = _migrate(svc, fixture)
    applied = _migrate(svc, fixture, **DELETE)

    assert (planned.source_kept, planned.errors) == (applied.source_kept, applied.errors)
    assert "note" in (planned.source_kept if dated else planned.errors)
    assert source.read_bytes() == before


def test_a_rerun_with_delete_source_says_that_the_original_stays(tmp_path, svc):  # noqa: F811
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Some text.")
    assert _migrate(svc, fixture, apply=True).source_kept == {}

    report = _migrate(svc, fixture, **DELETE)
    assert "already_migrated" in report.source_kept["note"]
    assert _migrate(svc, fixture).source_kept == report.source_kept
    assert _migrate(svc, fixture, apply=True).source_kept == {}

    assert path_of(svc, "note").exists()


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("linked", ["file", "folder"])
def test_a_linked_file_is_not_moved(tmp_path, svc, linked, apply):  # noqa: F811
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Some text.")
    source = path_of(svc, "note")
    link = source if linked == "file" else source.parent
    target = link.with_name("elsewhere" + link.suffix)
    link.rename(target)
    link.symlink_to(target)
    kwargs = DELETE if apply else {}

    report = _migrate(svc, fixture, **kwargs)

    assert "a symbolic link is not moved" in report.errors["note"]
    assert link.is_symlink() and "Some text." in source.read_text(encoding="utf-8")
    assert not (fixture.root / "CAO" / "note.md").exists()


def test_a_link_to_an_earlier_note_moves_with_its_own_note(tmp_path, svc):  # noqa: F811
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "a-target", "First.")
    _store(svc, "z-source", "Second.")
    relationships = MemoryRelationshipService()
    relationships.create("global", None, "z-source", "a-target", "relates_to", "human")

    report = _migrate(svc, fixture, relationship_service=relationships, **DELETE)

    assert (report.deleted_source, report.failed) == (2, 0)
    assert "to: a-target" in (fixture.root / "CAO" / "z-source.md").read_text(encoding="utf-8")


def test_a_failed_index_update_puts_the_original_back(tmp_path, svc, monkeypatch):  # noqa: F811
    _store(svc, "note", "Some text.")
    source = path_of(svc, "note")
    before = source.read_bytes()

    def disk_full(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(svc, "_update_index", disk_full)
    report = _migrate(svc, build_vault_fixture(tmp_path), **DELETE)

    assert (report.deleted_source, report.set_aside) == (0, {})
    assert report.errors == {"note": "disk full"}
    assert source.read_bytes() == before and not list(source.parent.glob("*.moved-*"))
    with svc._get_db_session() as db:
        assert db.query(MemoryMetadataModel).filter_by(key="note", source_kind="native").count()


@pytest.mark.parametrize("taken", [True, False])
def test_the_way_back_never_overwrites_a_new_file(tmp_path, svc, monkeypatch, taken):  # noqa: F811
    """A program that ignores the lock can write the note while CAO puts it back."""
    _store(svc, "note", "Original.")
    source, link = path_of(svc, "note"), os.link
    before = source.read_bytes()

    def failing_link(target, name):
        if not taken:
            raise PermissionError("no hard links here")
        source.write_bytes(b"A new note.")
        link(target, name)

    def disk_full(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(os, "link", failing_link)
    monkeypatch.setattr(svc, "_update_index", disk_full)
    report = _migrate(svc, build_vault_fixture(tmp_path), **DELETE)

    [aside] = source.parent.glob("note.md.moved-*")
    assert aside.read_bytes() == before
    assert report.errors == {"note": f"disk full. The original is now in {aside}"}
    assert (source.read_bytes() if taken else source.exists()) == (
        b"A new note." if taken else False
    )


def test_an_edit_of_the_vault_note_after_it_is_indexed_keeps_the_original(
    tmp_path, svc, monkeypatch  # noqa: F811
):
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Only copy.")
    vault_note, real = fixture.root / "CAO" / "note.md", svc.forget

    async def forget_after_an_edit(*args, **kwargs):
        vault_note.write_text(vault_note.read_text().replace("Only copy.", "Edited."))
        return await real(*args, **kwargs)

    monkeypatch.setattr(svc, "forget", forget_after_an_edit)
    report = _migrate(svc, fixture, **DELETE)

    assert "changed during the move" in report.source_kept["note"]
    assert path_of(svc, "note").exists() and report.set_aside == {}


@pytest.mark.parametrize("form", ["crlf", "bom"])
def test_an_unchanged_note_with_crlf_or_a_bom_moves_completely(tmp_path, svc, form):  # noqa: F811
    _store(svc, "note", "Small text.")
    source, fixture = path_of(svc, "note"), build_vault_fixture(tmp_path)
    before = source.read_bytes()
    before = before.replace(b"\n", b"\r\n") if form == "crlf" else b"\xef\xbb\xbf" + before
    source.write_bytes(before)

    report = _migrate(svc, fixture, **DELETE)

    assert (report.deleted_source, report.source_kept, report.errors) == (1, {}, {})
    assert Path(report.set_aside["note"]).read_bytes() == before
    assert b"Small text." in (fixture.root / "CAO" / "note.md").read_bytes()


@pytest.mark.parametrize("swap", ["link", "too long", "deleted", "not text"])
def test_a_vault_note_that_the_vault_would_not_read_keeps_the_original(
    tmp_path, svc, monkeypatch, swap  # noqa: F811
):
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "Only copy.")
    vault_note, real = fixture.root / "CAO" / "note.md", svc.forget

    async def forget_after_a_swap(*args, **kwargs):
        if swap == "link":
            vault_note.symlink_to(vault_note.rename(tmp_path / "elsewhere.md"))
        elif swap == "deleted":
            vault_note.unlink()
        elif swap == "not text":
            vault_note.write_bytes(vault_note.read_bytes() + b"\xff")
        else:
            vault_note.write_bytes(vault_note.read_bytes() + b"x" * 2**20)
        return await real(*args, **kwargs)

    monkeypatch.setattr(svc, "forget", forget_after_a_swap)
    report = _migrate(svc, fixture, **DELETE)

    assert "changed during the move" in report.source_kept["note"]
    assert path_of(svc, "note").exists() and report.set_aside == {}


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("allowed", [False, True])
def test_the_move_checks_the_file_the_same_way_as_the_scan(
    tmp_path, svc, monkeypatch, allowed, opened  # noqa: F811
):
    fixture = build_vault_fixture(tmp_path)
    for mapping in fixture.vault.mappings:
        mapping.allow_hardlinks = allowed
    _store(svc, "note", "Only copy.")
    vault_note, real = fixture.root / "CAO" / "note.md", svc.forget

    read = scan._read_stable_utf8

    def read_after_a_change(*args, **kwargs):
        os.link(vault_note, tmp_path / "elsewhere.md")
        return read(*args, **kwargs)

    async def forget_after_a_change(*args, **kwargs):
        if opened:  # the first look at the file is already over
            monkeypatch.setattr(scan, "_read_stable_utf8", read_after_a_change)
        else:
            os.link(vault_note, tmp_path / "elsewhere.md")
        return await real(*args, **kwargs)

    monkeypatch.setattr(svc, "forget", forget_after_a_change)
    report = _migrate(svc, fixture, **DELETE)

    assert (report.deleted_source, "note" in report.source_kept) == (int(allowed), not allowed)
    assert path_of(svc, "note").exists() is not allowed


@pytest.mark.parametrize("options", [{}, {"apply": True}, DELETE])
def test_a_note_file_made_by_hand_is_named_if_it_is_not_moved(tmp_path, svc, options):  # noqa: F811
    _store(svc, "oldnote", "Stored text.")
    source = path_of(svc, "oldnote")
    texts = {}
    for name in ("Old_Note", "old--note", "own-note"):
        path = source.with_name(f"{name}.md")
        path.write_text(source.read_text().replace("Stored text.", f"By hand: {name}."))
        texts[path] = path.read_bytes()
    text = source.with_name("own-note.md").read_text().replace("# oldnote", "# own-note")
    source.with_name("own-note.md").write_text(text)
    texts[source.with_name("own-note.md")] = text.encode()
    fixture = build_vault_fixture(tmp_path)

    report = _migrate(svc, fixture, **options)

    assert set(report.source_kept) == {"Old_Note", "old--note", "own-note"}
    assert all("no database row" in why for why in report.source_kept.values())
    assert {path: path.read_bytes() for path in texts} == texts
    assert report.migrated == bool(options)

    MemoryReconciliationService(svc.base_dir, svc._db_engine).apply()
    report = _migrate(svc, fixture, **DELETE)
    assert {"Old_Note", "old--note"} <= set(report.source_kept)
    assert "own-note" in report.set_aside and "own-note" not in report.source_kept
    assert b"By hand: own-note." in (fixture.root / "CAO" / "own-note.md").read_bytes()


def test_the_list_of_files_made_by_hand_is_from_the_right_folder(tmp_path, svc):  # noqa: F811
    """Also if a note called ``any`` is a link to a file in another folder."""
    _store(svc, "note", "Stored text.")
    asyncio.run(svc.store("Other text.", scope="federated", key="other"))
    folder = path_of(svc, "note").parent
    (folder / "Old_Note.md").write_text("By hand.")
    (folder / "any.md").symlink_to(path_of(svc, "other", "federated"))
    report = _migrate(svc, build_vault_fixture(tmp_path))
    assert set(report.source_kept) == {"Old_Note", "any"}


@pytest.mark.parametrize("options", [{}, {"apply": True}, DELETE])
def test_notes_in_an_old_folder_of_the_project_are_named_with_their_path(
    tmp_path, svc, monkeypatch, options  # noqa: F811
):
    monkeypatch.setattr(database, "SessionLocal", svc._get_db_session)
    database.record_project_alias("new-name", "0123456789ab", "cwd_hash")
    database.record_project_alias("new-name", "no-folder", "cwd_hash")
    for key, project in (("early", "0123456789ab"), ("later", "new-name")):
        monkeypatch.setattr(svc, "resolve_scope_id", lambda *_args, _id=project: _id)
        asyncio.run(svc.store("Some text.", scope="project", key=key))
    early = svc.get_wiki_path("project", "0123456789ab", "early")
    by_hand = early.with_name("Old_Note.md")
    by_hand.write_text("By hand.")
    texts = {path: path.read_bytes() for path in (early, by_hand)}
    fixture = build_vault_fixture(tmp_path)
    mapping = FolderMapping(folder="CAO", scope="project", scope_id="new-name", writable=True)
    fixture.vault.mappings[:] = [mapping]

    report = migrate.migrate_scope(
        svc,
        fixture.vault,
        VaultBinding.from_spec(fixture.vault, mapping, "project", "new-name"),
        scope="project",
        scope_id="new-name",
        refresh=lambda _path: reconcile.reconcile(fixture.vault, apply=True),
        **options,
    )

    assert set(report.source_kept) == {str(early), str(by_hand)}
    present = str(svc.get_wiki_path("project", "new-name", "later").parent)
    assert all(present in why for why in report.source_kept.values())
    assert {path: path.read_bytes() for path in texts} == texts
    assert (report.migrated, report.failed) == (int(bool(options)), 0)


@pytest.mark.parametrize("exists", [True, False])
def test_a_save_that_waited_while_its_scope_was_mapped_is_refused(tmp_path, monkeypatch, exists):
    state = lifecycle._lifecycle(tmp_path, monkeypatch)
    if exists:
        lifecycle._store(state, "First text.")
    source = state.service.get_wiki_path("global", None, "migrated")
    before = source.read_bytes() if exists else None
    flock = memory_service.fcntl.flock

    def map_the_scope_then_lock(fd, operation):
        if operation == memory_service.fcntl.LOCK_EX:
            state.config["value"] = VaultConfig(enabled=True, vaults=[state.vault])
        return flock(fd, operation)

    monkeypatch.setattr(memory_service.fcntl, "flock", map_the_scope_then_lock)
    with pytest.raises(ValueError, match="mapped to a vault meanwhile. Save it again"):
        lifecycle._store(state, "Late text.")
    assert (source.read_bytes() if source.exists() else None) == before

    assert lifecycle._store(state, "Late text.", key="other").source_kind == "vault"


def test_a_save_logs_a_warning_about_the_vault_settings_once(svc, caplog):  # noqa: F811
    for _ in range(2):
        caplog.clear()
        _store(svc, "note", "Some text.")
        assert caplog.text.count("exceeds the injection scope budget") == 1


def test_a_save_is_refused_if_the_first_read_saw_settings_that_did_not_last(
    tmp_path, svc, monkeypatch  # noqa: F811
):
    """The scope is mapped before and after the first read, but not during it."""
    vault = VaultConfig(enabled=True, vaults=[build_vault_fixture(tmp_path).vault])
    mapped = json.dumps({"memory": {"vault": vault.model_dump(mode="json")}})
    settings_service.SETTINGS_FILE.write_text(mapped)
    reads, real = [], settings_service.get_vault_config

    def read():
        reads.append(1)
        if len(reads) > 1:
            return real()
        settings_service.SETTINGS_FILE.write_text("{}")
        try:
            return real()
        finally:
            settings_service.SETTINGS_FILE.write_text(mapped)

    monkeypatch.setattr(settings_service, "get_vault_config", read)
    with pytest.raises(ValueError, match="mapped to a vault meanwhile. Save it again"):
        _store(svc, "note", "Late text.")
    assert not path_of(svc, "note").exists()


def test_a_move_can_be_rolled_back_after_the_file_is_renamed_back(tmp_path, monkeypatch):
    state = lifecycle._lifecycle(tmp_path, monkeypatch)
    lifecycle._store(state, "retained native bytes")
    lifecycle._store(state, "target bytes", key="target")
    edge = MemoryRelationshipService().create(
        "global", None, "migrated", "target", "relates_to", "human"
    )
    state.config["value"] = VaultConfig(enabled=True, vaults=[state.vault])
    report = lifecycle.migrate.migrate_scope(
        state.service, state.vault, state.binding, scope="global", scope_id=None, **DELETE
    )
    assert report.deleted_source == 2, report
    with state.session() as db:
        assert db.get(MemoryRelationshipModel, edge.id).status == "superseded"
        receipt_id = (
            db.query(VaultMigrationReceiptModel).filter_by(cao_key="migrated").one().receipt_id
        )
    repair = MemoryReconciliationService(state.service.base_dir, state.service._db_engine)
    assert repair.reconcile(receipt_id=receipt_id).records[0].status == "skipped"

    aside = Path(report.set_aside["migrated"])
    aside.rename(aside.with_name("migrated.md"))
    assert not repair.apply().has_unresolved
    [record] = repair.reconcile(apply=True, receipt_id=receipt_id).records

    assert record.status == "repaired", record
    with state.session() as db:
        assert db.get(MemoryRelationshipModel, edge.id).status == "active"
        assert db.get(VaultMigrationReceiptModel, receipt_id).status == "rolled_back"
        assert (
            db.query(MemoryMetadataModel).filter_by(key="migrated", source_kind="native").count()
            == 1
        )
    state.config["value"] = VaultConfig(enabled=False)
    [note] = asyncio.run(state.service.recall("retained", scope="global"))
    assert note.key == "migrated" and note.source_kind == "native"
