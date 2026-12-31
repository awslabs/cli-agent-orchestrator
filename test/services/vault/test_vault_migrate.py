"""Tests for dry-run-first native-to-vault migration."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from test.fixtures.vault_factory import build_vault_fixture

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from cli_agent_orchestrator.clients.database import Base, MemoryMetadataModel, VaultNoteModel
from cli_agent_orchestrator.services.memory_kind import set_kind
from cli_agent_orchestrator.services.memory_relationship_service import (
    MemoryRelationshipService,
    RelationshipDTO,
)
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.vault import migrate
from cli_agent_orchestrator.services.vault import reconcile as reconcile_module
from cli_agent_orchestrator.services.vault import vault_lock
from cli_agent_orchestrator.services.vault.binding import VaultBinding
from cli_agent_orchestrator.services.vault.parser import parse_note
from cli_agent_orchestrator.utils import atomic_file


class _Relationships:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    def list_relationships(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.rows


@pytest.fixture
def svc(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(reconcile_module, "SessionLocal", Session)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.memory_relationship_service.SessionLocal",
        Session,
    )
    monkeypatch.setattr(reconcile_module, "_replace_vault_edges", lambda _notes, **_kwargs: None)
    monkeypatch.setattr(reconcile_module, "_clear_stale_vault_edges", lambda *_args: None)
    monkeypatch.setattr(reconcile_module, "_emit_audit_events", lambda *_args: None)
    lock_dir = tmp_path / "locks"
    monkeypatch.setattr(atomic_file, "LOCK_DIR", lock_dir)
    monkeypatch.setattr(vault_lock, "LOCK_DIR", lock_dir)
    service = MemoryService(base_dir=tmp_path / "memory", db_engine=engine)
    monkeypatch.setattr(migrate, "MEMORY_BASE_DIR", service.base_dir)
    return service


def _binding(fixture) -> VaultBinding:
    mapping = next(mapping for mapping in fixture.vault.mappings if mapping.writable)
    return VaultBinding(
        scope=mapping.scope,
        scope_id=mapping.scope_id,
        vault_id=fixture.vault.id,
        root=fixture.vault.root,
        mapping=mapping,
    )


def _store(svc, key, content="native content", *, tags=""):
    return asyncio.run(
        svc.store(
            content=content,
            scope="global",
            memory_type="reference",
            key=key,
            tags=tags,
        )
    )


def _migrate(svc, fixture, **kwargs):
    defaults = {
        "scope": "global",
        "scope_id": None,
        "relationship_service": _Relationships(),
        "refresh": lambda _path: reconcile_module.reconcile(fixture.vault, apply=True),
    }
    defaults.update(kwargs)
    return migrate.migrate_scope(svc, fixture.vault, _binding(fixture), **defaults)


def test_dry_run_performs_no_write_row_change_or_commit(tmp_path, svc, monkeypatch) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "dry-run")
    commits = []
    original_commit = Session.commit

    def record_commit(self):
        commits.append(self)
        return original_commit(self)

    monkeypatch.setattr(Session, "commit", record_commit)
    writes = []
    monkeypatch.setattr(migrate, "write_managed_note", lambda **kwargs: writes.append(kwargs))
    with svc._get_db_session() as db:
        before = db.query(MemoryMetadataModel).count()

    report = _migrate(svc, fixture)

    with svc._get_db_session() as db:
        after = db.query(MemoryMetadataModel).count()
    assert report.dry_run is True
    assert report.planned == 1
    assert writes == []
    assert before == after == 1
    assert commits == []
    assert not (fixture.root / "CAO" / "dry-run.md").exists()


def test_delete_source_requires_apply_and_second_confirmation(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)

    with pytest.raises(ValueError, match=r"--delete-source requires --apply"):
        _migrate(svc, fixture, delete_source=True)
    with pytest.raises(ValueError, match=r"--delete-source requires --confirm-delete-source"):
        _migrate(svc, fixture, apply=True, delete_source=True)


@pytest.mark.parametrize(
    "pattern, replacement",
    [
        (r"$", r""),
        (r" -->$", r" --> "),
        (r"(history: \S+) \d+", r"\1 invalid"),
        (r"(history: \S+) \d+", r"\1 0"),
        (r"\S+ -->$", r"! -->"),
        (r"^", r"  "),
        (r"^", r"## Notes\n"),
    ],
    ids=["readable", "space", "count", "zero", "archive", "indent", "heading"],
)
def test_retyped_state_history_stays_in_the_native_file(
    tmp_path, svc, pattern, replacement
) -> None:
    from cli_agent_orchestrator.services import settings_service

    fixture = build_vault_fixture(tmp_path)
    settings_service.set_memory_setting("state.replace", True)
    asyncio.run(svc.store("Was waiting.", scope="global", key="status", kind="state"))
    _store(svc, "status", "Now running.")
    asyncio.run(svc.store("A known fact.", scope="global", key="status", kind="fact"))
    path = svc.get_wiki_path("global", None, "status")
    text = path.read_text(encoding="utf-8")
    [marker] = [line for line in text.splitlines() if "cao-state-history" in line]
    path.write_text(text.replace(marker, re.sub(pattern, replacement, marker)), encoding="utf-8")
    before = path.read_bytes()
    report = _migrate(svc, fixture, apply=True, delete_source=True, confirm_delete_source=True)
    assert list(report.errors) == ["status"]
    assert report.errors["status"].startswith("vault migration cannot preserve state history: line")
    assert report.deleted_source == report.migrated == 0
    assert path.read_bytes() == before


def test_confirmed_delete_source_removes_native_only_after_a_successful_write(
    tmp_path, svc
) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "delete-me")

    report = _migrate(
        svc,
        fixture,
        apply=True,
        delete_source=True,
        confirm_delete_source=True,
    )

    assert report.migrated == 1
    assert report.deleted_source == 1
    assert not svc.get_wiki_path("global", None, "delete-me").exists()
    assert (fixture.root / "CAO" / "delete-me.md").exists()


@pytest.mark.parametrize("kind", [None, "state"], ids=["ordinary", "state"])
def test_delete_source_keeps_a_note_whose_file_name_is_not_its_stored_key(
    tmp_path, svc, kind, monkeypatch
) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "my-key", "single hyphen")
    single = svc.get_wiki_path("global", None, "my-key")
    # Only a file made by hand can have this name: the store sanitises keys.
    double = single.with_name("my--key.md")
    double_text = single.read_text(encoding="utf-8").replace("single hyphen", "double hyphen")
    double.write_text(set_kind(double_text, kind), encoding="utf-8")
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="my-key").one()
        values = {
            column.key: getattr(row, column.key)
            for column in MemoryMetadataModel.__table__.columns
            if column.key != "id"
        }
        values.update(key="my--key", file_path=str(double))
        db.add(MemoryMetadataModel(id="hand-made", **values))
        db.commit()

    read_snapshot = migrate._read_native_snapshot

    def read_only_valid_key(memory_service, row):
        assert row.key == "my-key", "a key outside its stored form must never reach the reader"
        return read_snapshot(memory_service, row)

    monkeypatch.setattr(migrate, "_read_native_snapshot", read_only_valid_key)
    report = _migrate(svc, fixture, apply=True, delete_source=True, confirm_delete_source=True)

    assert (report.planned, report.migrated, report.deleted_source, report.failed) == (2, 1, 1, 1)
    assert report.errors == {"my--key": "native key is not in its stored form; rename the file"}
    assert double.read_text(encoding="utf-8") == set_kind(double_text, kind)
    migrated = fixture.root / "CAO" / "my-key.md"
    assert "single hyphen" in migrated.read_text(encoding="utf-8")


@pytest.mark.parametrize("delete_source", [False, True])
@pytest.mark.parametrize(
    "heading, edited",
    [
        (r"^## (\S+)$", r"## \1 checked by hand"),
        (r"^## (\S+)$", r"## Overview"),
        (r"^## (\S+)$", r"Read this first.\n\n## \1"),
    ],
    ids=["remark", "renamed", "text-above"],
)
def test_text_above_the_first_dated_entry_moves_too(
    tmp_path, svc, heading, edited, delete_source
) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "edited", "First text.")
    source = svc.get_wiki_path("global", None, "edited")
    text = re.sub(heading, edited, source.read_text(encoding="utf-8"), count=1, flags=re.M)
    source.write_text(text, encoding="utf-8")
    _store(svc, "edited", "Second text.")
    authored = source.read_text(encoding="utf-8").split("-->\n", 1)[1].lstrip("\n")
    assert authored.startswith(("## ", "Read this first."))

    report = _migrate(
        svc, fixture, apply=True, delete_source=delete_source, confirm_delete_source=delete_source
    )

    assert (report.migrated, report.failed, report.lossy_fields) == (1, 0, {})
    moved = (fixture.root / "CAO" / "edited.md").read_text(encoding="utf-8")
    assert moved.endswith(authored)
    assert "First text." in moved and "Second text." in moved
    assert source.exists() is not delete_source


def test_header_lines_of_cao_do_not_move(tmp_path, svc) -> None:
    """Pins the note body as it was before text above the first entry moved too."""
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "plain", "Only text.")
    source = svc.get_wiki_path("global", None, "plain")
    header, entries = source.read_text(encoding="utf-8").split("-->\n", 1)
    source.write_text(
        header
        + "-->\n<!-- cao-kind: fact -->\n"
        + '<!-- memory-version: {"version":"v","type":"reference","tags":""} -->\n'
        + "<!-- source-provider: claude_code -->\n"
        + "<!-- cao-compiled: 2026-01-01T00:00:00Z entries=1 -->\n"
        + entries,
        encoding="utf-8",
    )

    assert _migrate(svc, fixture, apply=True).migrated == 1

    moved = (fixture.root / "CAO" / "plain.md").read_text(encoding="utf-8")
    assert "<!--" not in moved and "# plain\n" not in moved
    assert moved.endswith(entries.lstrip("\n"))


@pytest.mark.parametrize("line_end", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    "above, heading",
    [("", ""), ("", " checked by hand"), ("\nRead this first.\n", "")],
    ids=["as-saved", "edited-heading", "text-above"],
)
def test_the_history_line_of_a_former_state_note_does_not_move(
    tmp_path, svc, above, heading, line_end
) -> None:
    """The line without earlier texts stays behind; every visible text moves."""
    from cli_agent_orchestrator.services import settings_service

    fixture = build_vault_fixture(tmp_path)
    settings_service.set_memory_setting("state.replace", True)
    asyncio.run(svc.store("First text.", scope="global", key="status", kind="state"))
    asyncio.run(svc.store("Second text.", scope="global", key="status", kind="fact"))
    settings_service.set_memory_setting("state.replace", False)
    for text in ("Second text.", "Third text."):
        asyncio.run(svc.store(text, scope="global", key="status", kind="fact"))
    source = svc.get_wiki_path("global", None, "status")
    text = source.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^(## \S+)$", lambda match: match[1] + heading, text, count=1)
    text = text.replace("\n<!-- cao-state-history:", above + "\n<!-- cao-state-history:", 1)
    source.write_bytes(text.replace("\n", line_end).encode())
    entries = text[text.index("\n## ") + 1 :].replace("\n", line_end)

    report = _migrate(svc, fixture, apply=True)

    assert (report.migrated, report.errors) == (1, {})
    moved = (fixture.root / "CAO" / "status.md").read_bytes().decode()
    assert "cao-state-history" not in moved and "<!--" not in moved
    assert moved.endswith(entries)
    assert ("Read this first." in moved) is bool(above)
    assert all(f"{word} text." in moved for word in ("First", "Second", "Third"))


def test_text_above_the_first_entry_that_does_not_fit_is_a_named_loss(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "long", "Second text.")
    source = svc.get_wiki_path("global", None, "long")
    above = "-->\n\n" + "a" * (fixture.vault.max_note_bytes + 1) + "\n"
    text = source.read_text(encoding="utf-8")
    source.write_text(text.replace("-->\n", above, 1), encoding="utf-8")

    assert _migrate(svc, fixture).lossy_fields["long"]["append_only_section_history"] == 2


def test_delete_source_targets_native_memory_not_the_new_vault_note(
    tmp_path, monkeypatch, svc
) -> None:
    """Migration must not deindex the vault destination it just published."""
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault import reader
    from cli_agent_orchestrator.services.vault import reconcile as reconcile_module
    from cli_agent_orchestrator.services.vault.config import VaultConfig

    fixture = build_vault_fixture(tmp_path)
    engine = svc._db_engine
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(reconcile_module, "SessionLocal", Session)
    monkeypatch.setattr(reader, "SessionLocal", Session)
    monkeypatch.setattr(reconcile_module, "_replace_vault_edges", lambda _notes, **_kwargs: None)
    monkeypatch.setattr(reconcile_module, "_clear_stale_vault_edges", lambda *_args: None)
    monkeypatch.setattr(reconcile_module, "_emit_audit_events", lambda *_args: None)
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: VaultConfig(enabled=False))
    _store(svc, "native-source")
    native_path = svc.get_wiki_path("global", None, "native-source")

    config = VaultConfig(enabled=True, vaults=[fixture.vault])
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)
    report = _migrate(
        svc,
        fixture,
        apply=True,
        delete_source=True,
        confirm_delete_source=True,
        refresh=lambda _path: reconcile_module.reconcile(fixture.vault, apply=True),
    )

    assert report.deleted_source == 1
    assert not native_path.exists()
    with Session() as db:
        note = db.query(VaultNoteModel).filter_by(cao_key="native-source").one()
        assert note.status == "indexed"


def test_migration_reports_each_named_lossy_field(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    memory = _store(svc, "lossy", content="first")
    source = svc.get_wiki_path("global", None, "lossy")
    source.write_text(
        "# lossy\n<!-- id: native | scope: global | type: reference | tags:  -->\n\n"
        "## 2025-01-01T00:00:00Z\n" + ("a" * 3900) + "\n\n## 2025-01-02T00:00:00Z\nsecond\n",
        encoding="utf-8",
    )
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key=memory.key).one()
        row.access_count = 2
        row.last_accessed_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
        row.last_compiled_at = datetime(2025, 1, 2, tzinfo=timezone.utc)
        row.source_provider = "provider"
        row.source_terminal_id = "terminal"
        row.related_keys = "other"
        db.commit()

    report = _migrate(svc, fixture)

    assert set(report.lossy_fields["lossy"]) == {
        "access_count",
        "last_accessed_at",
        "last_compiled_at",
        "source_provider",
        "source_terminal_id",
        "related_keys",
        "append_only_section_history",
    }


@pytest.mark.parametrize("apply", [False, True])
def test_migration_refuses_all_writes_when_any_note_is_state(
    tmp_path, svc, apply, monkeypatch
) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "ordinary")
    asyncio.run(svc.store("PRIVATE_STATE_CONTENT", scope="global", key="state-note", kind="state"))
    asyncio.run(svc.store("OTHER_PRIVATE_STATE", scope="global", key="second-state", kind="state"))
    monkeypatch.setattr(
        migrate,
        "write_managed_note",
        lambda **_kwargs: pytest.fail(
            "a state note must refuse the whole migration before writing"
        ),
    )

    with pytest.raises(ValueError) as refused:
        _migrate(svc, fixture, apply=apply)

    assert "state-note" in str(refused.value)
    assert "second-state" in str(refused.value)
    assert "PRIVATE_STATE_CONTENT" not in str(refused.value)
    assert "OTHER_PRIVATE_STATE" not in str(refused.value)
    assert "remove" in str(refused.value).lower() or "exclude" in str(refused.value).lower()
    assert not (fixture.root / "CAO" / "ordinary.md").exists()
    assert not (fixture.root / "CAO" / "state-note.md").exists()
    with svc._get_db_session() as db:
        assert db.query(VaultNoteModel).count() == 0


def test_migration_reports_non_state_kind_loss(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    asyncio.run(svc.store("durable fact", scope="global", key="fact-note", kind="fact"))

    dry_run = _migrate(svc, fixture)
    applied = _migrate(svc, fixture, apply=True)

    assert dry_run.lossy_fields["fact-note"]["kind"] == 1
    assert applied.lossy_fields["fact-note"]["kind"] == 1
    assert applied.migrated == 1


def test_typed_relationships_are_written_to_cao_links_and_round_trip(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "linked", tags="one,two")
    _store(svc, "target")
    relationships = MemoryRelationshipService()
    relationships.create(
        "global",
        None,
        "linked",
        "target",
        "relates_to",
        "human",
        confidence=0.75,
    )
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(
            key="target",
            scope="global",
            source_kind="native",
        ).one().source_kind = "vault"
        db.commit()

    report = _migrate(svc, fixture, apply=True, relationship_service=relationships)

    text = (fixture.root / "CAO" / "linked.md").read_text(encoding="utf-8")
    parsed = parse_note(
        text,
        max_frontmatter_bytes=fixture.vault.max_frontmatter_bytes,
        secret_gate="reject",
    )
    assert report.migrated == 1
    assert parsed.cao["links"] == [
        {
            "to": "target",
            "type": "relates_to",
            "status": "active",
            "origin": "human",
            "confidence": 0.75,
        }
    ]
    assert parsed.frontmatter["tags"] == ["one", "two"]


def test_cao_links_reemit_authored_origin_instead_of_vault_ownership(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "linked")
    _store(svc, "target")
    relationships = MemoryRelationshipService()
    relationships.create(
        "global",
        None,
        "linked",
        "target",
        "relates_to",
        "human",
        attributes={"authored_origin": "compiler"},
    )
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(
            key="target",
            scope="global",
            source_kind="native",
        ).one().source_kind = "vault"
        db.commit()

    _migrate(svc, fixture, apply=True, relationship_service=relationships)

    parsed = parse_note(
        (fixture.root / "CAO" / "linked.md").read_text(encoding="utf-8"),
        max_frontmatter_bytes=fixture.vault.max_frontmatter_bytes,
        secret_gate="reject",
    )
    assert parsed.cao["links"][0]["origin"] == "compiler"


def test_default_apply_keeps_native_row_when_vault_projection_is_refreshed(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "coexists")
    report = _migrate(svc, fixture, apply=True)

    with svc._get_db_session() as db:
        rows = (
            db.query(MemoryMetadataModel)
            .filter_by(key="coexists", scope="global")
            .order_by(MemoryMetadataModel.source_kind)
            .all()
        )
    assert report.migrated == 1
    assert [row.source_kind for row in rows] == ["native", "vault"]


def test_dry_run_and_apply_report_the_same_already_migrated_skip(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "coexists")
    first = _migrate(svc, fixture, apply=True)
    assert first.migrated == 1

    dry_run = _migrate(svc, fixture)
    applied = _migrate(svc, fixture, apply=True)

    expected = {"coexists": "already_migrated"}
    assert dry_run.skipped_vault_authoritative == expected
    assert applied.skipped_vault_authoritative == expected
    assert dry_run.migrated == applied.migrated == 0


def test_secret_bearing_item_is_reported_while_later_items_migrate(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "credential", content="password: hunter2sixteen")
    _store(svc, "ordinary", content="ordinary migration body")

    report = _migrate(svc, fixture, apply=True)

    assert report.migrated == 1
    assert report.failed == 1
    assert "credential" in report.errors
    assert "note matched credential pattern" in report.errors["credential"]
    assert (fixture.root / "CAO" / "ordinary.md").exists()
    assert not (fixture.root / "CAO" / "credential.md").exists()


def _link_rows(source, count):
    return [
        RelationshipDTO(
            id=str(index),
            scope="global",
            scope_id=None,
            source_key=source,
            target_key=f"target-{index}",
            type="relates_to",
            origin="human",
            status="active",
            confidence=None,
            rank=None,
            attributes=None,
            source_updated_at=None,
            created_at=None,
            updated_at=None,
        )
        for index in range(count)
    ]


def test_more_than_maximum_links_is_reported_without_silent_truncation(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "many-links")
    rows = _link_rows("many-links", 65)

    report = _migrate(svc, fixture, relationship_service=_Relationships(rows))

    assert report.lossy_fields["many-links"]["cao.links"] == 1


class _LinksOf(_Relationships):
    def list_relationships(self, *args, source_key, **kwargs):
        return [row for row in self.rows if row.source_key == source_key]


@pytest.mark.parametrize(
    "case, reason",
    [
        ("too-long", "the last 2 part(s) of its text do not fit"),
        ("links", "it has 1 link(s) more"),
        ("kind", "cannot keep its kind"),
    ],
)
def test_delete_source_leaves_a_note_that_would_lose_content(tmp_path, svc, case, reason) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "complete", "Complete text.")
    asyncio.run(
        svc.store(
            "First text.", scope="global", key="partial", kind="fact" if case == "kind" else None
        )
    )
    source = svc.get_wiki_path("global", None, "partial")
    if case == "too-long":
        with source.open("a", encoding="utf-8") as note:
            note.write("\n## 2026-01-02T00:00:00Z\n" + "a" * fixture.vault.max_note_bytes + "\n")
            note.write("\n## 2026-01-03T00:00:00Z\nNewest text.\n")
    with svc._get_db_session() as db:  # what almost every note has must not keep its original
        db.query(MemoryMetadataModel).update({"access_count": 2, "source_provider": "provider"})
        db.commit()
    before = source.read_bytes()
    links = _LinksOf(_link_rows("partial", 65) if case == "links" else ())

    dry_run = _migrate(svc, fixture, relationship_service=links)
    report = _migrate(
        svc,
        fixture,
        apply=True,
        delete_source=True,
        confirm_delete_source=True,
        relationship_service=links,
    )

    assert dry_run.source_kept == report.source_kept
    assert list(report.source_kept) == ["partial"]
    assert reason in report.source_kept["partial"]
    assert "the original stays" in report.source_kept["partial"]
    assert (report.planned, report.migrated, report.deleted_source, report.failed) == (2, 1, 1, 0)
    assert source.read_bytes() == before
    assert not (fixture.root / "CAO" / "partial.md").exists()
    assert not svc.get_wiki_path("global", None, "complete").exists()
    assert "Complete text." in (fixture.root / "CAO" / "complete.md").read_text(encoding="utf-8")


def test_a_note_that_was_too_long_moves_once_it_fits(tmp_path, svc) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "partial", "First text.")
    source = svc.get_wiki_path("global", None, "partial")
    short = source.read_text(encoding="utf-8")
    source.write_text(
        short + "\n## 2026-01-02T00:00:00Z\n" + "a" * fixture.vault.max_note_bytes + "\n",
        encoding="utf-8",
    )
    delete = {"apply": True, "delete_source": True, "confirm_delete_source": True}
    assert _migrate(svc, fixture, **delete).migrated == 0

    source.write_text(short, encoding="utf-8")
    report = _migrate(svc, fixture, **delete)

    assert (report.migrated, report.deleted_source, report.source_kept) == (1, 1, {})
    assert not source.exists()


def test_without_delete_source_a_note_that_does_not_fit_still_moves_in_part(tmp_path, svc) -> None:
    """Pins the plain move: it names the loss, and the original is there anyway."""
    fixture = build_vault_fixture(tmp_path)
    asyncio.run(svc.store("A fact.", scope="global", key="partial", kind="fact"))

    report = _migrate(svc, fixture, apply=True)

    assert (report.migrated, report.source_kept) == (1, {})
    assert report.lossy_fields["partial"]["kind"] == 1
    assert svc.get_wiki_path("global", None, "partial").exists()


@pytest.mark.parametrize("when", ["unreadable", "changed"])
def test_delete_source_keeps_an_original_it_has_not_read_completely(tmp_path, svc, when) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "note", "First text.")
    source = svc.get_wiki_path("global", None, "note")

    def add_text_to_the_original(_path):
        with source.open("a", encoding="utf-8") as note:
            note.write("\n## 2026-01-02T00:00:00Z\nAdded meanwhile.\n")
        reconcile_module.reconcile(fixture.vault, apply=True)

    kwargs = {"refresh": add_text_to_the_original}
    if when == "unreadable":
        source.write_bytes(source.read_bytes() + b"\xff\n")
        kwargs = {}

    report = _migrate(
        svc, fixture, apply=True, delete_source=True, confirm_delete_source=True, **kwargs
    )

    assert report.deleted_source == 0
    assert source.exists()
    if when == "changed":
        assert "Added meanwhile." in source.read_text(encoding="utf-8")
        assert "changed during the move" in report.source_kept["note"]
    else:
        assert list(report.errors) == ["note"]


def test_native_source_guard_raises_its_own_error(tmp_path, svc, monkeypatch) -> None:
    fixture = build_vault_fixture(tmp_path)
    _store(svc, "guarded")
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    monkeypatch.setattr(migrate, "MEMORY_BASE_DIR", svc.base_dir)
    monkeypatch.setattr(
        svc,
        "get_wiki_path",
        lambda *_args, **_kwargs: outside,
    )

    report = _migrate(svc, fixture, apply=True)

    assert report.failed == 1
    assert report.errors["guarded"] == "native migration source escapes memory base"
