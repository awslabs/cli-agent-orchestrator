import asyncio
import errno
import os
import re
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import (
    Base,
    MemoryMetadataModel,
    MemoryRelationshipModel,
)
from cli_agent_orchestrator.services.memory_archive import get_backend
from cli_agent_orchestrator.services.memory_archive.claude_code_auto_memory import _tokens
from cli_agent_orchestrator.services.memory_eligibility import EligibilityRequest, MemoryIdentity
from cli_agent_orchestrator.services.memory_provider_import_policy import (
    PROVIDER_IMPORT_MARKER,
    CuratorImportSource,
)
from cli_agent_orchestrator.services.memory_service import MemoryService


@pytest.fixture
def svc(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'notes.db'}")
    Base.metadata.create_all(engine)
    return MemoryService(base_dir=tmp_path / "store", db_engine=engine)


@pytest.fixture
def source(tmp_path):
    folder = tmp_path / "provider"
    folder.mkdir()
    return folder


def note(source, key, body, header="name: Sample\ndescription: Example\ntype: feedback"):
    (source / f"{key}.md").write_text(f"---\n{header}\n---\n{body}\n", encoding="utf-8")


def import_notes(svc, source, dry_run=False):
    return get_backend("claude_code_auto_memory")(svc).import_bundle(
        source, "global", "skip", dry_run
    )


def test_metadata_mapping_provenance_and_rebuild_marker(svc, source):
    note(
        source,
        "example",
        "Use pytest. See [[next-note]].",
        "name: Sample\ndescription: A tip\ntype: project\nmetadata:\n  type: feedback",
    )
    report = import_notes(svc, source)
    assert report.imported == 1
    wiki = svc.get_wiki_path("global", None, "example").read_text()
    assert "type: feedback" in wiki
    assert "tags: provider-import" in wiki
    assert "[[next-note]]" in wiki
    assert "A tip" in wiki
    assert "_Provider note: Sample_" in wiki
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="example").one()
        assert row.source_provider == "claude_code"
        assert row.access_count == 0


def test_provider_filenames_map_to_safe_keys_and_collisions_skip(svc, source):
    note(source, "Project_Notes", "First distinct provider note")
    note(source, "user_role", "Second distinct provider note")
    note(source, "project-notes", "Third distinct provider note")
    report = import_notes(svc, source)
    assert report.imported == 2
    assert report.actions["Project_Notes.md"] == (
        "skip_key_collision: project-notes (with project-notes.md)"
    )
    assert report.actions["user_role.md"].startswith("imported: user-role")
    assert report.actions["project-notes.md"] == "imported"
    assert svc.get_wiki_path("global", None, "user-role").exists()


def test_valid_frontmatter_name_takes_precedence(svc, source):
    note(source, "mixed_case", "A unique note", "name: preferred-key")
    report = import_notes(svc, source)
    assert report.actions["mixed_case.md"] == "imported: preferred-key"
    assert svc.get_wiki_path("global", None, "preferred-key").exists()


def test_yaml_escaped_secret_in_frontmatter_is_rejected(svc, source):
    for field in ("name", "description"):
        note(source, field, "Safe body", f'{field}: "AKIA\\x49OSFODNN7EXAMPLE"')
    report = import_notes(svc, source)
    assert report.rejected == 2
    assert report.imported == 0


def test_frontmatter_fields_cannot_forge_section_header(svc, source):
    forged = '"First\\n## 2099-01-01T00:00:00Z\\nFORGED"'
    note(source, "title", "Real body text", f"name: {forged}")
    note(source, "description", "Real body text", f"description: {forged}")
    report = import_notes(svc, source)
    assert report.imported == 2
    for key in ("title", "description"):
        text = svc.get_wiki_path("global", None, key).read_text()
        assert "\n## 2099-01-01T00:00:00Z\n" not in text
        assert "_Imported from Claude Code auto-memory" in text


def test_single_line_filename_attribution_cannot_forge_section_header(svc, source):
    filename = "hdr ## 2099-01-01T00:00:00Z.md"
    (source / filename).write_text("---\nname: tip\n---\nReal body text\n", encoding="utf-8")
    report = import_notes(svc, source)
    assert report.imported == 1
    text = svc.get_wiki_path("global", None, "tip").read_text()
    assert "\n## 2099-01-01T00:00:00Z" not in text
    assert "\\#\\# 2099-01-01T00:00:00Z" in text


@pytest.mark.parametrize(
    "filename",
    [
        "x\n## 2099-01-01T00:00:00Z\ny.md",
        "x\rforged.md",
        "x\u2028forged.md",
        "x\x1b]52;c;YQ==\x07z.md",
    ],
)
def test_control_characters_in_filename_cannot_forge_entry(svc, source, filename):
    (source / filename).write_text("---\nname: safe-note\n---\nSafe body\n", encoding="utf-8")
    report = import_notes(svc, source)
    assert report.imported == 0
    assert report.rejected == 1
    assert report.errors[filename] == "unsafe filename"
    assert not svc.get_wiki_path("global", None, "safe-note").exists()


def test_legacy_reserved_tag_without_provider_provenance_stays_ordinary(svc):
    asyncio.run(
        svc.store(
            "Legacy guidance",
            scope="global",
            key="legacy",
            tags="provider-import",
            _allow_provider_import=True,
        )
    )
    context = {"terminal_id": "synthetic-terminal", "cwd": str(Path(svc.base_dir))}
    assert "Legacy guidance" in svc.get_memory_context(context)
    asyncio.run(
        svc.store(
            "Corrected guidance",
            scope="global",
            key="legacy",
            tags="mine",
            terminal_context={"provider": "codex"},
        )
    )
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="legacy").one()
        assert row.source_provider == "codex"
        assert row.tags == "mine"
    assert "Corrected guidance" in svc.get_memory_context(context)


def test_import_eligibility_db_failure_logs_content_free_warning(svc, source, monkeypatch, caplog):
    from cli_agent_orchestrator.services.memory_provider_import_policy import (
        eligible_for_start_note,
    )

    note(source, "fresh", "Synthetic guidance")
    import_notes(svc, source)
    memory = asyncio.run(svc.recall(scope="global", scan_all=True, record_access=False))[0]

    def broken_session():
        raise RuntimeError("sensitive synthetic sentinel")

    monkeypatch.setattr(svc, "_get_db_session", broken_session)
    assert eligible_for_start_note(svc, memory) is False
    assert "provider_import_eligibility_lookup_failed" in caplog.text
    assert "sensitive synthetic sentinel" not in caplog.text

    assert eligible_for_start_note(svc, memory) is False
    assert caplog.text.count("provider_import_eligibility_lookup_failed") == 1


@pytest.mark.parametrize(
    "source_text, expected_key",
    [
        (
            "---\r\nname: crlf-note\r\ndescription: CRLF guidance\r\n---\r\nBody text\r\n",
            "crlf-note",
        ),
        ("--- \nname: whitespace-note\n--- \nBody text\n", "whitespace-note"),
        ("---- horizontal rule\nBody text\n", "valid"),
        ("--- \r\nname: valid\r\n--- \r\nBody text\n", "valid"),
    ],
)
def test_frontmatter_boundary_variants_are_accepted(svc, source, source_text, expected_key):
    (source / "valid.md").write_text(source_text, encoding="utf-8")
    report = import_notes(svc, source)
    assert report.imported == 1
    assert report.rejected == 0
    assert "Body text" in svc.get_wiki_path("global", None, expected_key).read_text()


def test_hardlink_is_rejected(svc, source, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("Synthetic external note", encoding="utf-8")
    os.link(outside, source / "inside.md")
    report = import_notes(svc, source)
    assert report.rejected == 1
    assert report.imported == 0


def test_fifo_is_rejected_without_blocking(svc, source):
    os.mkfifo(source / "pipe.md")
    report = import_notes(svc, source)
    assert report.rejected == 1
    assert report.imported == 0


def test_invalid_utf8_error_does_not_echo_input(svc, source):
    (source / "bad.md").write_bytes(b"\xff")
    report = import_notes(svc, source)
    assert report.rejected == 1
    assert report.errors["bad.md"] == "unreadable file"


def test_non_scalar_type_does_not_expand_aliases(svc, source):
    note(
        source,
        "alias",
        "Useful body",
        "type: &sequence [feedback, project]\nmetadata:\n  type: *sequence",
    )
    report = import_notes(svc, source)
    assert report.imported == 1
    assert "type: reference" in svc.get_wiki_path("global", None, "alias").read_text()


def test_nul_bytes_are_rejected(svc, source):
    note(source, "binary", "NUL\x00byte")
    assert import_notes(svc, source).errors["binary.md"] == "NUL byte in file"


def test_missing_frontmatter_defaults_and_malformed_rejected(svc, source):
    (source / "plain.md").write_text("Plain useful note", encoding="utf-8")
    (source / "broken.md").write_text("---\nname: [broken\n---\nsecret?", encoding="utf-8")
    report = import_notes(svc, source)
    assert report.imported == 1
    assert report.rejected == 1
    assert "broken.md" in report.errors
    assert "type: reference" in svc.get_wiki_path("global", None, "plain").read_text()


def test_dry_run_never_writes_store_or_database(svc, source, tmp_path):
    note(source, "example", "Useful information")
    before = (tmp_path / "notes.db").read_bytes()
    report = import_notes(svc, source, dry_run=True)
    assert report.imported == 1 and report.dry_run
    assert not svc.get_wiki_path("global", None, "example").exists()
    assert (tmp_path / "notes.db").read_bytes() == before


@pytest.mark.parametrize(
    "error", [OSError(errno.ENOSPC, "synthetic secret"), PermissionError("synthetic secret")]
)
def test_store_oserror_reports_class_without_content(svc, source, monkeypatch, error):
    note(source, "failed", "Synthetic useful content")

    async def failed_store(*args, **kwargs):
        raise error

    monkeypatch.setattr(svc, "store", failed_store)
    report = import_notes(svc, source)
    assert report.rejected == 1
    assert type(error).__name__ in report.errors["failed.md"]
    assert "synthetic secret" not in report.errors["failed.md"]


@pytest.mark.parametrize("step", ["_update_index", "_upsert_metadata"])
def test_partly_saved_note_counts_as_imported_and_import_continues(svc, source, monkeypatch, step):
    bodies = {"a": "Use tabs in Go", "half-saved": "Release on Mondays", "z": "Ask about keys"}
    for key, body in bodies.items():
        note(source, key, body, "type: reference")
    real_step = getattr(svc, step)

    def failing_step(*args, **kwargs):
        if "half-saved" in (kwargs.get("key"), *args):
            raise OSError("synthetic secret")
        return real_step(*args, **kwargs)

    monkeypatch.setattr(svc, step, failing_step)
    report = import_notes(svc, source)

    assert (report.imported, report.rejected) == (3, 0)
    assert list(report.warnings) == ["half-saved.md"]
    assert "cao memory repair --apply" in report.warnings["half-saved.md"]
    assert "synthetic secret" not in report.warnings["half-saved.md"]
    for key, body in bodies.items():
        assert body in svc.get_wiki_path("global", None, key).read_text(encoding="utf-8")


def test_unreadable_provider_file_keeps_read_error_label(svc, source, monkeypatch):
    note(source, "unreadable", "Synthetic useful content")
    real_open = os.open

    def refuse_read(path, *args, **kwargs):
        if path == "unreadable.md":
            raise PermissionError("synthetic secret")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", refuse_read)
    assert import_notes(svc, source).errors["unreadable.md"] == "unreadable file"


def test_secret_scanned_for_all_scopes(svc, source):
    note(source, "bad", "-----BEGIN PRIVATE KEY-----")
    note(source, "clean", "Good clean content")
    report = import_notes(svc, source)
    assert report.rejected == 1 and report.imported == 1
    assert "pem_private_key" in report.errors["bad.md"]
    assert not svc.get_wiki_path("global", None, "bad").exists()


def test_symlink_refused_without_reading_target(svc, source, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("Outside private data", encoding="utf-8")
    (source / "outside.md").symlink_to(outside)
    report = import_notes(svc, source)
    assert report.rejected == 1
    assert not svc.get_wiki_path("global", None, "outside").exists()


def test_skip_same_key_and_reimport_idempotent(svc, source):
    asyncio.run(svc.store("Original note", scope="global", key="same"))
    path = svc.get_wiki_path("global", None, "same")
    original = path.read_bytes()
    note(source, "same", "A new different note")
    first = import_notes(svc, source)
    second = import_notes(svc, source)
    assert first.skipped_conflict == second.skipped_conflict == 1
    assert path.read_bytes() == original


def test_similar_content_is_flagged_without_new_note(svc, source):
    asyncio.run(
        svc.store(
            "Repeated synthetic guide for programming and testing an application safely",
            scope="global",
            key="old",
        )
    )
    note(
        source, "new", "Repeated synthetic guide for programming and testing an application safely"
    )
    report = import_notes(svc, source)
    assert report.skipped_conflict == 1
    assert "old" in report.actions["new.md"]


@pytest.mark.parametrize(
    "bodies",
    [
        ("git 提交信息要写清楚原因", "不要对 git 主分支强制推送", "不要跳过 git 钩子"),
        ("Описывай причину изменений в git", "Не переписывай историю git", "Не пропускай хуки git"),
        # "Push to git" and "Don't push to git". The last words differ only after a combining mark.
        ("git கிளைக்கு நேரடியாக புஷ் செய்", "git கிளைக்கு நேரடியாக புஷ் செய்யாதே"),
    ],
    ids=["chinese", "russian", "tamil"],
)
def test_different_notes_in_a_non_latin_script_are_all_imported(svc, source, bodies):
    for number, body in enumerate(bodies):
        note(source, f"rule-{number}", body)
    report = import_notes(svc, source)
    assert report.actions == {f"rule-{number}.md": "imported" for number in range(len(bodies))}


# This test and the two after it also pass without word comparison in every script.
# They pin what that must not change.
@pytest.mark.parametrize(
    "rule, opposite",
    [
        (
            "Всегда отправляй изменения прямо в главную ветку",
            "Не всегда отправляй изменения прямо в главную ветку",
        ),
        (
            "बदलाव सीधे मुख्य शाखा में पुश करो",
            "बदलाव सीधे मुख्य शाखा में पुश मत करो",
        ),
    ],
    ids=["russian", "hindi"],
)
def test_a_rule_and_its_opposite_without_an_english_word_are_both_imported(
    svc, source, rule, opposite
):
    header = "name: Sample\ntype: feedback"  # no description: "Example" is an English word
    note(source, "a-rule", rule, header)
    note(source, "b-rule", opposite, header)
    report = import_notes(svc, source)
    assert report.actions == {"a-rule.md": "imported", "b-rule.md": "imported"}


def test_similar_content_in_a_non_latin_script_is_still_flagged(svc, source):
    body = "Всегда запускай тесты git перед тем как отправить изменения в общую ветку"
    note(source, "a-rule", body)
    note(source, "b-rule", body + " проекта")
    report = import_notes(svc, source)
    assert report.actions == {"a-rule.md": "imported", "b-rule.md": "skip_similar: a-rule"}


def test_an_emoji_mark_is_not_a_word():
    assert _tokens("🚀\ufe0f Ship ✅\ufe0f") == {"ship"}


def test_words_are_not_cut_at_their_vowel_signs():
    # The Tamil word has a spacing mark (Mc) and a nonspacing one (Mn), the Hindi
    # word a spacing one, the Thai word two nonspacing ones.
    assert _tokens("செய் काम ที่") == {"செய்", "काम", "ที่"}


def test_bounds_and_index(svc, source):
    note(source, "MEMORY", "An index, not a note")
    (source / "huge.md").write_bytes(b"x" * (128 * 1024 + 1))
    nested = source / "nested"
    nested.mkdir()
    note(nested, "nested", "Ignore nested content")
    report = import_notes(svc, source)
    assert report.rejected == 1
    assert "huge.md" in report.errors
    assert not svc.get_wiki_path("global", None, "MEMORY").exists()
    assert not svc.get_wiki_path("global", None, "nested").exists()


def test_maximum_number_of_files(svc, source):
    for index in range(501):
        note(source, f"a-{index:03d}", f"Unique synthetic lesson number {index:03d}")
    report = import_notes(svc, source, dry_run=True)
    assert report.parsed == 500
    assert report.rejected == 0
    assert report.skipped_limit == 1


def test_synthetic_twenty_one_note_parse_and_duplicate_share(svc, source):
    for index in range(20):
        note(
            source,
            {0: "Lesson_00", 1: "lesson_01"}.get(index, f"lesson-{index:02d}"),
            f"Unique lesson {index:02d} for separate workflow {index:02d}",
        )
    note(source, "lesson-z-duplicate", "Unique lesson 00 for separate workflow 00")
    (source / "MEMORY.md").write_text("Index", encoding="utf-8")
    report = import_notes(svc, source, dry_run=True)
    assert report.parsed == 21
    assert report.imported == 20
    assert report.duplicates == 1
    assert report.actions["MEMORY.md"] == "skip_index"
    assert report.actions["Lesson_00.md"] == "would_import: lesson-00"
    assert report.actions["lesson_01.md"] == "would_import: lesson-01"


def test_symlink_source_directory_is_refused(svc, source, tmp_path):
    (tmp_path / "linked").symlink_to(source, target_is_directory=True)
    backend = get_backend("claude_code_auto_memory")(svc)
    with pytest.raises(ValueError, match="directory"):
        backend.import_bundle(tmp_path / "linked", "global", "skip", False)


def test_invalid_scope_conflict_and_path(svc, source, tmp_path):
    backend = get_backend("claude_code_auto_memory")(svc)
    with pytest.raises(ValueError, match="conflict"):
        backend.import_bundle(source, "global", "replace", False)
    with pytest.raises(ValueError, match="scope"):
        backend.import_bundle(source, "agent", "skip", False)
    with pytest.raises(ValueError, match="directory"):
        backend.import_bundle(tmp_path / "missing", "global", "skip", False)


def test_unimported_start_note_output_is_unchanged(svc, source):
    asyncio.run(svc.store("Ordinary guidance", scope="global", key="ordinary"))
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    expected = re.sub(
        r'generated="[^"]+"', 'generated="TIMESTAMP"', svc.get_memory_context(context)
    )
    assert (
        expected
        == '<cao-memory generated="TIMESTAMP">\n## Context from CAO Memory\n- [global] ordinary: Ordinary guidance\n</cao-memory>'
    )
    assert "Ordinary guidance" in expected
    note(source, "fresh", "Provider-only guidance")
    import_notes(svc, source)
    assert (
        re.sub(r'generated="[^"]+"', 'generated="TIMESTAMP"', svc.get_memory_context(context))
        == expected
    )


def test_unused_import_cannot_expand_from_related_primary(svc, source):
    asyncio.run(svc.store("Ordinary guidance", scope="global", key="ordinary"))
    note(source, "fresh", "Provider-only guidance")
    import_notes(svc, source)
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="ordinary").update({"related_keys": "fresh"})
        db.commit()
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    assert "Ordinary guidance" in svc.get_memory_context(context)
    assert "Provider-only guidance" not in svc.get_memory_context(context)


def test_import_eligibility_fails_closed_when_database_unavailable(svc, source, monkeypatch):
    from cli_agent_orchestrator.services.memory_provider_import_policy import (
        eligible_for_start_note,
    )

    note(source, "fresh", "Provider-only guidance")
    import_notes(svc, source)
    path = svc.get_wiki_path("global", None, "fresh")
    memory = svc._parse_wiki_file(path, path.read_text(), {"key": "fresh", "scope": "global"})
    assert memory is not None

    def unavailable():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(svc, "_get_db_session", unavailable)
    assert not eligible_for_start_note(svc, memory)


def test_ordinary_store_cannot_claim_or_remove_import_tag(svc, source):
    with pytest.raises(ValueError, match="reserved"):
        asyncio.run(svc.store("Ordinary", scope="global", key="ordinary", tags=" Provider-Import "))
    asyncio.run(svc.store("Ordinary", scope="global", key="unimported"))
    with pytest.raises(ValueError, match="reserved"):
        asyncio.run(svc.store("Changed", scope="global", key="unimported", tags="provider-import"))
    note(source, "fresh", "Imported guidance")
    import_notes(svc, source)
    updated = asyncio.run(svc.store("Updated", scope="global", key="fresh", tags=""))
    assert "provider-import" in updated.tags.split(",")


def test_ordinary_update_preserves_imported_tag_and_provenance(svc, source):
    note(source, "fresh", "Imported guidance")
    import_notes(svc, source)
    updated = asyncio.run(
        svc.store(
            "Updated guidance",
            scope="global",
            key="fresh",
            tags="other",
            terminal_context={"provider": "codex", "terminal_id": "worker-test"},
        )
    )
    assert "provider-import" in updated.tags.split(",")
    path = svc.get_wiki_path("global", None, "fresh")
    assert "Updated guidance" in path.read_text()
    assert "tags: provider-import,other -->" in path.read_text()
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="fresh").one()
        assert row.source_provider == "claude_code"
        assert row.source_terminal_id is None


def test_imported_update_can_be_undone_without_losing_tag(svc, source, monkeypatch):
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_auto_supersede_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    note(source, "fresh", "Imported guidance")
    import_notes(svc, source)
    updated = asyncio.run(svc.store("Updated guidance", scope="global", key="fresh"))
    assert len(updated.superseded) == 1
    version = re.search(r"version='([^']+)'", updated.superseded[0].undo).group(1)
    assert (
        asyncio.run(svc.restore("fresh", scope="global", version=version))["restored_from"]
        == version
    )
    wiki = svc.get_wiki_path("global", None, "fresh").read_text()
    assert "tags: provider-import -->" in wiki
    with svc._get_db_session() as db:
        assert db.query(MemoryMetadataModel).filter_by(key="fresh").one().source_provider == (
            "claude_code"
        )


@pytest.mark.parametrize("tags", ["provider-import -->", "other,provider-import -->"])
def test_store_rejects_import_tag_header_marker(svc, tags):
    with pytest.raises(ValueError, match="tags"):
        asyncio.run(svc.store("Ordinary", scope="global", key="ordinary", tags=tags))


@pytest.mark.parametrize(
    "tags",
    [
        "a-->,provider-import -->",
        "a-->b,provider-import -->c",
        "a\n| tags: provider-import",
        "a\n| tags: provider-import -->",
        "a\r| tags: provider-import",
        "a\x85| tags: provider-import",
        "a\u2028| tags: provider-import",
        "a\rprovider-import",
    ],
)
def test_store_rejects_hidden_import_tag(svc, tags):
    with pytest.raises(ValueError, match="reserved|header marker"):
        asyncio.run(svc.store("Ordinary", scope="global", key="ordinary", tags=tags))


@pytest.mark.parametrize("tags", ["x -->", "keep -->,other", "a|b"])
def test_ordinary_tags_without_import_word_remain_visible(svc, tags):
    asyncio.run(svc.store("Ordinary guidance", scope="global", key="ordinary", tags=tags))
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    assert "Ordinary guidance" in svc.get_memory_context(context)


@pytest.mark.parametrize("tags", ["my-provider-imports -->", "not-provider-import\nx"])
def test_nonreserved_import_substrings_remain_storable(svc, tags):
    asyncio.run(svc.store("Ordinary guidance", scope="global", key="ordinary", tags=tags))


@pytest.mark.parametrize("tags", ["a\nb", "a\rb"])
def test_body_tag_marker_cannot_hide_ordinary_note_after_update(svc, tags):
    body = "Ordinary guidance delta\n" + "<" + "!-- x | tags: provider-import -->"
    asyncio.run(svc.store(body, scope="global", key="ordinary", tags=tags))
    asyncio.run(svc.store("Later edit epsilon", scope="global", key="ordinary", tags="mine"))
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    assert "Later edit epsilon" in svc.get_memory_context(context)


def test_claude_authored_ordinary_note_does_not_become_imported(svc):
    asyncio.run(
        svc.store(
            "Ordinary guidance",
            scope="global",
            key="ordinary",
            tags="author",
            terminal_context={"provider": "claude_code"},
        )
    )
    updated = asyncio.run(
        svc.store(
            "Later edit",
            scope="global",
            key="ordinary",
            tags="mine",
            terminal_context={"provider": "codex"},
        )
    )
    assert updated.tags == "mine"
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="ordinary").one()
        assert row.source_provider == "codex"
        assert row.tags == "mine"
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    assert "Later edit" in svc.get_memory_context(context)
    with pytest.raises(ValueError, match="reserved"):
        asyncio.run(
            svc.store("Forbidden", scope="global", key="ordinary", tags="a,provider-import")
        )


def test_imported_header_restores_missing_provider_row(svc, source):
    note(source, "fresh", "Imported guidance")
    import_notes(svc, source)
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="fresh").delete()
        db.commit()
    asyncio.run(
        svc.store(
            "Agent correction",
            scope="global",
            key="fresh",
            tags="",
            terminal_context={"provider": "codex"},
        )
    )
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="fresh").one()
        assert row.source_provider == "claude_code"
        assert row.tags == "provider-import"


def test_legacy_header_without_row_does_not_acquire_import_provenance(svc):
    asyncio.run(
        svc.store(
            "Legacy note",
            scope="global",
            key="legacy",
            tags="provider-import",
            _allow_provider_import=True,
        )
    )
    path = svc.get_wiki_path("global", None, "legacy")
    path.write_text(path.read_text().replace("<" + "!-- source-provider: claude_code -->\n", ""))
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="legacy").delete()
        db.commit()
    updated = asyncio.run(
        svc.store(
            "Ordinary edit",
            scope="global",
            key="legacy",
            tags="mine",
            terminal_context={"provider": "codex"},
        )
    )
    assert updated.tags == "mine"
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="legacy").one()
        assert row.tags == "mine"
        assert row.source_provider == "codex"


@pytest.mark.parametrize("tags", ["x\ny", "x\u2028y", "x -->"])
def test_imported_update_refuses_header_breaks_and_keeps_provenance(svc, source, tags):
    note(source, "fresh", "Imported guidance")
    import_notes(svc, source)
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    with pytest.raises(ValueError, match="tags"):
        asyncio.run(
            svc.store(
                "Agent correction",
                scope="global",
                key="fresh",
                tags=tags,
                terminal_context={"provider": "codex"},
            )
        )
    path = svc.get_wiki_path("global", None, "fresh")
    assert "tags: provider-import -->" in path.read_text()
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="fresh").one()
        assert row.source_provider == "claude_code"
        assert "provider-import" in row.tags.split(",")
    assert "Imported guidance" not in svc.get_memory_context(context)
    updated = asyncio.run(
        svc.store(
            "Second edit",
            scope="global",
            key="fresh",
            tags="",
            terminal_context={"provider": "codex"},
        )
    )
    assert "provider-import" in updated.tags.split(",")
    assert "tags: provider-import -->" in path.read_text()
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="fresh").one()
        assert row.source_provider == "claude_code"
        assert "provider-import" in row.tags.split(",")
    assert "Second edit" not in svc.get_memory_context(context)


def test_imported_row_retains_tag_when_header_loses_it(svc, source):
    note(source, "fresh", "Imported guidance")
    import_notes(svc, source)
    path = svc.get_wiki_path("global", None, "fresh")
    path.write_text(path.read_text().replace("tags: provider-import -->", "tags: other -->", 1))
    updated = asyncio.run(
        svc.store(
            "Agent correction",
            scope="global",
            key="fresh",
            tags="",
            terminal_context={"provider": "codex"},
        )
    )
    assert "provider-import" in updated.tags.split(",")
    assert "tags: provider-import -->" in path.read_text()
    with svc._get_db_session() as db:
        assert db.query(MemoryMetadataModel).filter_by(key="fresh").one().source_provider == (
            "claude_code"
        )


def test_spaced_filename_key(svc, source):
    note(source, "Foo Bar", "Distinct note")
    report = import_notes(svc, source)
    assert report.actions["Foo Bar.md"] == "imported: foo-bar"


def test_file_limit_reports_all_skipped_entries(svc, source):
    for index in range(502):
        note(source, f"note-{index:03d}", f"Distinct note {index:03d}")
    report = import_notes(svc, source, dry_run=True)
    assert not report.errors
    assert report.skipped_limit == 2
    assert report.imported + report.rejected + report.skipped_limit == 502


def test_index_does_not_consume_candidate_limit(svc, source, monkeypatch):
    from cli_agent_orchestrator.services.memory_archive import claude_code_auto_memory

    monkeypatch.setattr(claude_code_auto_memory, "MAX_FILES", 5)
    note(source, "MEMORY", "Index")
    for index in range(7):
        note(source, f"note-{index:03d}", f"Distinct note {index:03d}")
    report = import_notes(svc, source, dry_run=True)
    assert report.parsed == report.imported == 5
    assert report.skipped_limit == 2
    assert report.rejected == 0
    assert report.imported + report.rejected + report.skipped_limit == 7


def test_exact_filename_wins_collision_and_dry_run_matches(svc, source):
    note(source, "FOO_BAR", "An unrelated note from first source")
    note(source, "foo-bar", "An unrelated note from second source")
    preview = import_notes(svc, source, dry_run=True)
    actual = import_notes(svc, source)
    assert preview.actions["foo-bar.md"] == "would_import"
    assert actual.actions["foo-bar.md"] == "imported"
    assert (
        preview.actions["FOO_BAR.md"]
        == actual.actions["FOO_BAR.md"]
        == ("skip_key_collision: foo-bar (with foo-bar.md)")
    )
    assert preview.duplicates == actual.duplicates == 0


def test_exact_ascii_slug_wins_over_lossy_unicode_filename(svc, source):
    note(source, "Café", "A distinct provider note")
    note(source, "caf", "Another distinct provider note")
    preview = import_notes(svc, source, dry_run=True)
    actual = import_notes(svc, source)
    assert preview.actions["caf.md"] == "would_import"
    assert actual.actions["caf.md"] == "imported"
    assert (
        preview.actions["Café.md"]
        == actual.actions["Café.md"]
        == ("skip_key_collision: caf (with caf.md)")
    )


def test_native_db_key_without_wiki_file_still_blocks_import(svc, source):
    asyncio.run(svc.store("Unrelated existing note", scope="global", key="missing"))
    svc.get_wiki_path("global", None, "missing").unlink()
    note(source, "missing", "A distinct provider note")
    assert import_notes(svc, source).actions["missing.md"] == "skip_same_key"


def test_import_skips_note_created_after_precheck(svc, source, monkeypatch):
    note(source, "raced", "Provider guidance that must not replace native content")
    original_store = svc.store

    async def create_race_note(*args, **kwargs):
        await original_store("Existing native guidance", scope="global", key="raced", tags="native")
        return await original_store(*args, **kwargs)

    monkeypatch.setattr(svc, "store", create_race_note)
    report = import_notes(svc, source)
    assert report.imported == 0
    assert report.skipped_conflict == 1
    assert report.actions["raced.md"] == "skip_same_key"
    saved = svc.get_wiki_path("global", None, "raced").read_text(encoding="utf-8")
    assert "Existing native guidance" in saved
    assert "Provider guidance that must not replace native content" not in saved
    assert "provider-import" not in saved


def test_wikilink_creates_existing_p4_content_edge(svc, source, monkeypatch):
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_content_links_enabled", lambda: True)
    asyncio.run(svc.store("Destination", scope="global", key="target"))
    note(source, "source", "See [[target]] in this note")
    import_notes(svc, source)
    with svc._get_db_session() as db:
        edges = db.query(MemoryRelationshipModel).filter_by(source_key="source").all()
        assert [(edge.target_key, edge.origin) for edge in edges] == [("target", "content_link")]


def test_import_is_absent_from_start_notes_until_used(svc, source):
    note(source, "fresh", "Provider-only guidance")
    import_notes(svc, source)
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    assert "Provider-only guidance" not in svc.get_memory_context(context)
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="fresh").update({"access_count": 1})
        db.commit()
    assert "Provider-only guidance" in svc.get_memory_context(context)


@pytest.mark.parametrize("kind", ["unused", "recalled", "legacy", "related"])
def test_v2_provider_import_uses_provenance_and_access(svc, source, kind):
    context = {"terminal_id": "test-terminal", "cwd": str(svc.base_dir), "provider": "codex"}
    if kind == "legacy":
        asyncio.run(
            svc.store(
                "Synthetic legacy deployment guidance",
                scope="global",
                key="legacy-deployment",
                tags="provider-import",
                _allow_provider_import=True,
            )
        )
        wiki = svc.get_wiki_path("global", None, "legacy-deployment")
        wiki.write_text(
            wiki.read_text(encoding="utf-8").replace(PROVIDER_IMPORT_MARKER + "\n", ""),
            encoding="utf-8",
        )
        phrase = "Synthetic legacy deployment guidance"
        key = "legacy-deployment"
    else:
        phrase = "Synthetic imported deployment guidance"
        key = "imported-deployment"
        note(source, "imported-deployment", phrase)
        assert import_notes(svc, source).imported == 1
        if kind == "related":
            asyncio.run(svc.store("Ordinary deployment guidance", scope="global", key="ordinary"))
            with svc._get_db_session() as db:
                db.query(MemoryMetadataModel).filter_by(key="ordinary").update(
                    {"related_keys": key}
                )
                db.commit()
        if kind == "recalled":
            memories = asyncio.run(svc.recall(query=phrase, scope="global"))
            assert any(memory.key == "imported-deployment" for memory in memories)
            with svc._get_db_session() as db:
                assert (
                    db.query(MemoryMetadataModel)
                    .filter_by(key="imported-deployment")
                    .one()
                    .access_count
                    == 1
                )

    block = svc.get_memory_context_v2(
        context, "ordinary" if kind == "related" else "deployment guidance"
    )
    if kind == "related":
        assert "ordinary:" in block
        assert f"{key} [related]:" not in block
        memories = asyncio.run(svc.recall(query=phrase, scope="global"))
        assert any(memory.key == key for memory in memories)
        assert f"{key} [related]:" in svc.get_memory_context_v2(context, "ordinary")
        return
    assert (f"{key}:" in block) is (kind != "unused")


def test_legacy_provider_tag_without_marker_is_ordinary(svc):
    asyncio.run(
        svc.store(
            "Synthetic legacy provider note",
            scope="global",
            key="legacy-tag",
            tags="provider-import",
            _allow_provider_import=True,
        )
    )
    path = svc.get_wiki_path("global", None, "legacy-tag")
    path.write_text(
        path.read_text(encoding="utf-8").replace(PROVIDER_IMPORT_MARKER + "\n", ""),
        encoding="utf-8",
    )
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="legacy-tag").one()
        row.source_provider = "claude_code"
        db.commit()
    context = {"terminal_id": "test-terminal", "cwd": str(svc.base_dir)}
    assert "Synthetic legacy provider note" in svc.get_memory_context(context)
    asyncio.run(
        svc.store("Updated ordinary legacy note", scope="global", key="legacy-tag", tags="notes")
    )
    assert "tags: notes" in path.read_text(encoding="utf-8").split("\n## ", 1)[0]
    assert "provider-import" not in path.read_text(encoding="utf-8").split("\n## ", 1)[0]


def test_curator_recall_keeps_unused_imports_out_of_first_message(svc, source):
    note(source, "unused", "Synthetic unused curator guidance")
    assert import_notes(svc, source).imported == 1
    asyncio.run(svc.store("Synthetic ordinary curator guidance", scope="global", key="ordinary"))
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="ordinary").update({"related_keys": "unused"})
        db.commit()

    curator = {"agent_profile": "memory_manager", "terminal_id": "curator-test"}

    def curate(query, *, include_related=False):
        recalled = asyncio.run(
            svc.recall(
                query=query,
                scope="global",
                terminal_context=curator,
                include_related=include_related,
            )
        )
        return "\n".join(memory.content for memory in recalled)

    assert "Synthetic unused curator guidance" not in curate("Synthetic unused curator guidance")
    assert "Synthetic ordinary curator guidance" in curate(
        "Synthetic ordinary curator guidance", include_related=True
    )
    assert "Synthetic unused curator guidance" not in curate(
        "Synthetic ordinary curator guidance", include_related=True
    )
    with svc._get_db_session() as db:
        assert db.query(MemoryMetadataModel).filter_by(key="unused").one().access_count == 0
        assert db.query(MemoryMetadataModel).filter_by(key="ordinary").one().access_count == 1
    assert any(
        memory.key == "unused"
        for memory in asyncio.run(
            svc.recall(query="Synthetic unused curator guidance", scope="global")
        )
    )
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="unused").update({"last_accessed_at": None})
        db.commit()
    assert "Synthetic unused curator guidance" in curate("Synthetic unused curator guidance")
    with svc._get_db_session() as db:
        assert db.query(MemoryMetadataModel).filter_by(key="unused").one().access_count == 1


def test_curator_missing_rowless_file_excludes_only_that_candidate(svc, tmp_path, monkeypatch):
    for key in ("stale", "ordinary-one", "ordinary-two"):
        asyncio.run(svc.store("Synthetic curator ordinary guidance", scope="global", key=key))
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="stale").delete()
        db.commit()

    original_path = svc.get_wiki_path

    def missing_path(scope, scope_id, key):
        if key == "stale":
            return tmp_path / "gone.md"
        return original_path(scope, scope_id, key)

    monkeypatch.setattr(svc, "get_wiki_path", missing_path)
    context = {"agent_profile": "memory_manager", "terminal_id": "curator-test"}
    request = EligibilityRequest.from_context("curated_recall", context)
    identities = [
        MemoryIdentity(key, "global", None, "native")
        for key in ("stale", "ordinary-one", "ordinary-two")
    ]
    assert CuratorImportSource(svc).excluded(request, identities) == {
        identities[0]: "lookup-failed"
    }
    recalled = asyncio.run(svc.recall(scope="global", terminal_context=context, limit=3))
    assert {memory.key for memory in recalled} == {"ordinary-one", "ordinary-two"}


def test_curator_db_query_failure_excludes_every_native_candidate(svc, monkeypatch):
    for key in ("ordinary-one", "ordinary-two"):
        asyncio.run(svc.store("Synthetic curator ordinary guidance", scope="global", key=key))
    identities = [
        MemoryIdentity(key, "global", None, "native") for key in ("ordinary-one", "ordinary-two")
    ]

    def unavailable_db():
        raise RuntimeError("synthetic database outage")

    monkeypatch.setattr(svc, "_get_db_session", unavailable_db)
    request = EligibilityRequest.from_context("curated_recall", None)
    assert CuratorImportSource(svc).excluded(request, identities) == {
        identity: "lookup-failed" for identity in identities
    }


def test_curator_rowless_import_remains_excluded(svc, source):
    note(source, "rowless-import", "Synthetic rowless imported guidance")
    assert import_notes(svc, source).imported == 1
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="rowless-import").delete()
        db.commit()
    identity = MemoryIdentity("rowless-import", "global", None, "native")
    request = EligibilityRequest.from_context("curated_recall", None)
    assert CuratorImportSource(svc).excluded(request, [identity]) == {identity: "unused-import"}


def test_curator_rowless_ordinary_does_not_read_note(svc, monkeypatch):
    asyncio.run(svc.store("Synthetic ordinary rowless guidance", scope="global", key="rowless"))
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="rowless").delete()
        db.commit()
    note_path = svc.get_wiki_path("global", None, "rowless")
    original_read = Path.read_text

    def guarded_read(path, *args, **kwargs):
        if path == note_path:
            raise AssertionError("ordinary rowless note body must not be read")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read)
    identity = MemoryIdentity("rowless", "global", None, "native")
    request = EligibilityRequest.from_context("curated_recall", None)
    assert CuratorImportSource(svc).excluded(request, [identity]) == {}


def test_project_import_enters_start_note_after_explicit_recall(svc, source, tmp_path):
    note(source, "project-tip", "Project-only synthetic guidance")
    project = tmp_path / "synthetic-project"
    project.mkdir()
    context = {"terminal_id": "test-terminal", "cwd": str(project)}
    report = get_backend("claude_code_auto_memory")(svc).import_bundle(
        source, "project", "skip", False, terminal_context=context
    )
    assert report.imported == 1
    assert "Project-only synthetic guidance" not in svc.get_memory_context(context)
    recalled = asyncio.run(
        svc.recall(
            query="Project-only synthetic guidance", scope="project", terminal_context=context
        )
    )
    assert any(memory.key == "project-tip" for memory in recalled)
    assert "Project-only synthetic guidance" in svc.get_memory_context(context)


def test_project_alias_import_uses_file_container_identity(svc, source, tmp_path, monkeypatch):
    monkeypatch.delenv("CAO_PROJECT_ID", raising=False)
    project = tmp_path / "synthetic-project-alias"
    project.mkdir()
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True)
    context = {"terminal_id": "test-terminal", "cwd": str(project)}
    legacy_id = svc.resolve_scope_id("project", context)
    note(source, "alias-tip", "Recalled legacy import guidance")
    note(source, "shared", "Unused legacy import guidance")
    assert (
        get_backend("claude_code_auto_memory")(svc)
        .import_bundle(source, "project", "skip", False, terminal_context=context)
        .imported
        == 2
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(project),
            "remote",
            "add",
            "origin",
            "https://example.invalid/synthetic/repo.git",
        ],
        check=True,
    )
    canonical_id = svc.resolve_scope_id("project", context)
    assert canonical_id != legacy_id
    assert "Recalled legacy import guidance" not in svc.get_memory_context(context)
    recalled = asyncio.run(
        svc.recall(
            query="Recalled legacy import guidance", scope="project", terminal_context=context
        )
    )
    assert any(memory.key == "alias-tip" for memory in recalled)
    assert "Recalled legacy import guidance" in svc.get_memory_context(context)

    asyncio.run(
        svc.store(
            "Ordinary canonical project guidance",
            scope="project",
            key="shared",
            terminal_context=context,
        )
    )
    asyncio.run(
        svc.recall(
            query="Ordinary canonical project guidance", scope="project", terminal_context=context
        )
    )
    assert "Unused legacy import guidance" not in svc.get_memory_context(context)


def test_dry_run_and_real_import_agree_on_cross_tier_rejections(svc, source, monkeypatch):
    note(source, "allowed", "Distinct allowed synthetic guidance")
    note(source, "blocked", "Distinct blocked synthetic guidance")
    original_check = svc._assert_no_cross_tier_collision

    def check_collision(key, scope, scope_id, *, target_source_kind):
        if key == "blocked":
            raise ValueError("cross-tier collision")
        return original_check(key, scope, scope_id, target_source_kind=target_source_kind)

    monkeypatch.setattr(svc, "_assert_no_cross_tier_collision", check_collision)
    preview = import_notes(svc, source, dry_run=True)
    assert not svc.get_wiki_path("global", None, "allowed").exists()
    result = import_notes(svc, source)
    preview_data, result_data = asdict(preview), asdict(result)
    preview_data.pop("dry_run")
    result_data.pop("dry_run")
    preview_data["actions"] = {
        name: action.replace("would_import", "imported")
        for name, action in preview_data["actions"].items()
    }
    assert preview_data == result_data
    assert result.imported == result.rejected == 1
    assert result.errors == {"blocked.md": "cross-tier collision"}


def test_dry_run_and_real_import_reject_disabled_memory(svc, source, monkeypatch):
    from cli_agent_orchestrator.services import memory_service
    from cli_agent_orchestrator.services.memory_service import MemoryDisabledError

    note(source, "disabled", "Synthetic disabled memory")
    monkeypatch.setattr(memory_service, "_is_memory_enabled", lambda: False)
    for dry_run in (True, False):
        with pytest.raises(MemoryDisabledError):
            import_notes(svc, source, dry_run=dry_run)
    assert not svc.get_wiki_path("global", None, "disabled").exists()


@pytest.mark.parametrize(
    ("settings", "expected_error"),
    [
        ('{"memory": {"injection": {"note_rulings": ["approved"]}}}', "approved standing rule"),
        ("{", "approval settings"),
    ],
)
def test_import_dry_run_matches_approved_rule_refusal(
    svc, source, tmp_path, monkeypatch, settings, expected_error
):
    from cli_agent_orchestrator.services import settings_service

    note(source, "approved", "Imported rule proposal")
    settings_file = tmp_path / "home" / "settings.json"
    settings_file.parent.mkdir()
    settings_file.write_text(settings)
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)

    preview = import_notes(svc, source, dry_run=True)
    actual = import_notes(svc, source)
    assert preview.imported == actual.imported == 0
    assert preview.rejected == actual.rejected == 1
    assert expected_error in preview.errors["approved.md"]
    assert preview.errors == actual.errors
    assert not svc.get_wiki_path("global", None, "approved").exists()


def test_repair_restores_import_provenance_without_exposing_unused_note(svc, source):
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    note(source, "repair-tip", "Repaired synthetic provider guidance")
    assert import_notes(svc, source).imported == 1
    asyncio.run(
        svc.store(
            "Ordinary marker guidance",
            scope="global",
            key="ordinary-marker",
            tags="ordinary",
            _allow_provider_import=True,
        )
    )
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter(
            MemoryMetadataModel.key.in_(["repair-tip", "ordinary-marker"])
        ).delete(synchronize_session=False)
        db.commit()
    repair = MemoryReconciliationService(svc.base_dir, svc._db_engine)
    assert repair.apply().counts["repaired"] == 2
    with svc._get_db_session() as db:
        imported = db.query(MemoryMetadataModel).filter_by(key="repair-tip").one()
        ordinary = db.query(MemoryMetadataModel).filter_by(key="ordinary-marker").one()
        assert imported.source_provider == "claude_code"
        assert imported.access_count == 0
        assert ordinary.source_provider is None
    context = {"terminal_id": "test-terminal", "cwd": str(Path(svc.base_dir))}
    assert "Repaired synthetic provider guidance" not in svc.get_memory_context(context)
    recalled = asyncio.run(svc.recall(query="Repaired synthetic provider guidance", scope="global"))
    assert any(memory.key == "repair-tip" for memory in recalled)
    assert "Repaired synthetic provider guidance" in svc.get_memory_context(context)


def test_repair_tag_without_marker_is_not_provider_provenance(svc):
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    asyncio.run(
        svc.store(
            "Synthetic note without source marker",
            scope="global",
            key="tag-only",
            tags="provider-import",
            _allow_provider_import=True,
        )
    )
    path = svc.get_wiki_path("global", None, "tag-only")
    path.write_text(
        path.read_text(encoding="utf-8").replace(PROVIDER_IMPORT_MARKER + "\n", ""),
        encoding="utf-8",
    )
    assert PROVIDER_IMPORT_MARKER not in path.read_text(encoding="utf-8")
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="tag-only").delete()
        db.commit()
    assert MemoryReconciliationService(svc.base_dir, svc._db_engine).apply().counts["repaired"] == 1
    with svc._get_db_session() as db:
        assert db.query(MemoryMetadataModel).filter_by(key="tag-only").one().source_provider is None


@pytest.mark.parametrize("model_drops_marker", [False, True])
def test_compiled_import_repair_keeps_quiet_provenance(
    svc, source, monkeypatch, model_drops_marker
):
    from cli_agent_orchestrator.services import wiki_compiler
    from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService

    note(source, "compiled-tip", "Synthetic compiled provider guidance")
    assert import_notes(svc, source).imported == 1
    path = svc.get_wiki_path("global", None, "compiled-tip")
    original = path.read_text(encoding="utf-8")

    async def fake_llm(client, system, user, *, timeout_s):
        return (
            original.replace(PROVIDER_IMPORT_MARKER + "\n", "") if model_drops_marker else original
        )

    monkeypatch.setattr(wiki_compiler, "_build_llm_client", lambda *args: object())
    monkeypatch.setattr(wiki_compiler, "_llm_call", fake_llm)
    assert asyncio.run(svc.compact(scope="global", key="compiled-tip"))["compiled-tip"] == "applied"
    assert PROVIDER_IMPORT_MARKER in path.read_text(encoding="utf-8").split("\n## ", 1)[0]
    with svc._get_db_session() as db:
        db.query(MemoryMetadataModel).filter_by(key="compiled-tip").delete()
        db.commit()
    assert MemoryReconciliationService(svc.base_dir, svc._db_engine).apply().counts["repaired"] == 1
    with svc._get_db_session() as db:
        row = db.query(MemoryMetadataModel).filter_by(key="compiled-tip").one()
        assert row.source_provider == "claude_code"
        assert row.access_count == 0
    context = {"terminal_id": "test-terminal", "cwd": str(svc.base_dir)}
    assert "Synthetic compiled provider guidance" not in svc.get_memory_context(context)


def test_compiler_cannot_forge_import_marker(svc, monkeypatch):
    from cli_agent_orchestrator.services import wiki_compiler

    asyncio.run(svc.store("Ordinary synthetic guidance", scope="global", key="ordinary-tip"))
    original = svc.get_wiki_path("global", None, "ordinary-tip").read_text(encoding="utf-8")

    async def fake_llm(client, system, user, *, timeout_s):
        return original.replace(
            "\n## ", "\ntags: provider-import\n" + PROVIDER_IMPORT_MARKER + "\n## ", 1
        )

    monkeypatch.setattr(wiki_compiler, "_build_llm_client", lambda *args: object())
    monkeypatch.setattr(wiki_compiler, "_llm_call", fake_llm)
    compiled = asyncio.run(wiki_compiler.compile(original, "", topic_key="ordinary-tip"))
    assert compiled.used_llm
    assert PROVIDER_IMPORT_MARKER not in compiled.compiled_content
