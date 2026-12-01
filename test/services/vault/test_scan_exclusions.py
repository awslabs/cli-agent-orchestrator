import tempfile
import unicodedata
from pathlib import Path
from test.fixtures.vault_factory import build_vault_fixture

import pytest

from cli_agent_orchestrator.services.vault import boundary
from cli_agent_orchestrator.services.vault.boundary import (
    is_excluded_relpath,
    normalize_relpath,
    relpath_within_folder,
)
from cli_agent_orchestrator.services.vault.config import FolderMapping, VaultSpec
from cli_agent_orchestrator.services.vault.findings import FindingCode
from cli_agent_orchestrator.services.vault.scan import (
    MAX_TOTAL_SCAN_BYTES,
    SCAN_BYTE_BUDGET_EXCEEDED,
    SCAN_NOTE_LIMIT_EXCEEDED,
    scan_vault,
)


def test_canonical_boundary_helpers_normalize_and_match_components() -> None:
    assert normalize_relpath("Mapped\\Cafe\u0301\\Note.md") == "Mapped/Café/Note.md"
    assert relpath_within_folder("Mapped_2/Note.md", "Mapped_2")
    assert not relpath_within_folder("Mapped_20/Note.md", "Mapped_2")
    assert is_excluded_relpath("MAPPED/PRIVATE/Note.md", ("mapped/private/**",))
    assert is_excluded_relpath("Mapped/Café/Note.md", ("Mapped/Cafe\u0301/**",))
    assert is_excluded_relpath("Mapped/Cafe\u0301/Note.md", ("Mapped/Café/**",))
    assert is_excluded_relpath("Mapped/Private/Note.md", ("mapped\\private\\**",))
    assert is_excluded_relpath("Mapped/.OBSIDIAN/State.md", ())
    assert boundary.is_supported_relpath("Mapped/Café/Note.md")
    assert not boundary.is_supported_relpath("Mapped/\\weird.md")


@pytest.mark.parametrize("relpath", ("", "/absolute.md", ".", "..", "Mapped/../Note.md"))
def test_canonical_boundary_rejects_non_relative_component_paths(relpath: str) -> None:
    with pytest.raises(ValueError) as raised:
        normalize_relpath(relpath)
    assert str(raised.value) == "path must be a non-empty relative component path"
    if relpath:
        assert relpath not in str(raised.value)


def test_scan_refuses_unsupported_file_and_indexes_healthy_sibling(tmp_path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    (mapped / "\\weird.md").write_text("refused", encoding="utf-8")
    (mapped / "Healthy.md").write_text("healthy", encoding="utf-8")

    by_path = {note.vault_relpath: note for note in scan_vault(_global_vault(root)).notes}

    refused = by_path["Mapped/\\weird.md"]
    assert refused.status == "skipped"
    assert refused.text is None
    assert len(refused.findings) == 1
    assert refused.findings[0].code == FindingCode.PATH_ESCAPES_ROOT
    assert refused.findings[0].detail == "path is not a supported relative component path"
    assert refused.findings[0].severity == "warn"
    assert by_path["Mapped/Healthy.md"].status == "indexed"


def test_scan_prunes_unsupported_directory_and_indexes_healthy_sibling(tmp_path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    refused_dir = mapped / "\\refused"
    refused_dir.mkdir()
    (refused_dir / "Inner.md").write_text("must not be scanned", encoding="utf-8")
    (mapped / "Healthy.md").write_text("healthy", encoding="utf-8")

    by_path = {note.vault_relpath: note for note in scan_vault(_global_vault(root)).notes}

    assert set(by_path) == {"Mapped/\\refused", "Mapped/Healthy.md"}
    assert by_path["Mapped/\\refused"].status == "skipped"
    assert by_path["Mapped/\\refused"].findings[0].code == FindingCode.PATH_ESCAPES_ROOT
    assert by_path["Mapped/Healthy.md"].status == "indexed"


def test_factory_refuses_nonempty_root_and_creates_realistic_names(tmp_path):
    fixture = build_vault_fixture(tmp_path)

    assert (fixture.root / "Projects/CAO Design/Don't Panic.md").exists()
    assert (fixture.root / "Projects/CAO Design/Notes, drafts (v2).md").exists()
    assert (fixture.root / "Projects/CAO Design/Références.md").exists()
    try:
        build_vault_fixture(tmp_path)
    except ValueError as exc:
        assert str(exc) == "fixture root must be empty"
    else:
        raise AssertionError("factory accepted a non-empty root")


def test_factory_refuses_absolute_roots_and_symlinked_tmp_paths(tmp_path):
    with pytest.raises(ValueError, match="directly under tmp_path"):
        build_vault_fixture(tmp_path, root_name=str(Path(tempfile.gettempdir()) / "vault"))

    linked_tmp = tmp_path / "linked-tmp"
    target = tmp_path / "target"
    target.mkdir()
    try:
        linked_tmp.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable on this filesystem: {exc}")
    with pytest.raises(ValueError, match="must not be a symlink"):
        build_vault_fixture(linked_tmp)


def test_exclusions_are_applied_before_open_and_always_exclusions_are_unconditional(
    tmp_path, monkeypatch
):
    fixture = build_vault_fixture(tmp_path)
    opened: list[str] = []
    from cli_agent_orchestrator.services.vault import scan

    original_open = scan.os.open

    def tracked_open(path, *args, **kwargs):
        opened.append(str(path))
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(scan.os, "open", tracked_open)
    report = scan_vault(fixture.vault)

    assert all("Private/Secret.md" not in path for path in opened)
    assert all(".obsidian" not in path for path in opened)
    assert all(".trash" not in path for path in opened)
    assert all(".git" not in path for path in opened)
    assert all("_cao-private" not in path for path in opened)
    assert "Private/Secret.md" not in {note.vault_relpath for note in report.notes}
    assert "Projects/CAO Design/.obsidian/app.json" not in {
        note.vault_relpath for note in report.notes
    }
    assert "Projects/CAO Design/.trash/Deleted.md" not in {
        note.vault_relpath for note in report.notes
    }
    assert "Projects/CAO Design/.git/config" not in {note.vault_relpath for note in report.notes}
    assert "Projects/CAO Design/_cao-private.md" not in {
        note.vault_relpath for note in report.notes
    }


def test_exclusion_globs_match_root_case_insensitively_and_always_exclusions_anywhere(
    tmp_path,
):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    (mapped / "Drawing.excalidraw.md").write_text("drawing", encoding="utf-8")
    (mapped / "PRIVATE" / "Visible.md").parent.mkdir()
    (mapped / "PRIVATE" / "Visible.md").write_text("private", encoding="utf-8")
    (mapped / ".OBSIDIAN" / "State.md").parent.mkdir()
    (mapped / ".OBSIDIAN" / "State.md").write_text("state", encoding="utf-8")
    (mapped / "_CAO-note.md").write_text("private", encoding="utf-8")
    vault = _vault(root)
    vault.exclude = ["**/*.excalidraw.md", "mapped/private/**"]

    report = scan_vault(vault)

    assert report.notes == ()


def test_trailing_slash_directory_exclusions_match_nested_wildcard_and_double_star_paths() -> None:
    # Nested directory trailing-slash patterns must match both the directory
    # itself (for os.walk pruning) and every descendant without leaking into
    # sibling prefixes or unanchored subtrees.
    assert is_excluded_relpath("Mapped/Private", ("Mapped/Private/",), is_dir=True)
    assert is_excluded_relpath("MAPPED/PRIVATE/Secret.md", ("mapped/private/",))
    assert is_excluded_relpath("Mapped/Private/Sub/Deep.md", ("Mapped/Private/",))
    assert is_excluded_relpath("Mapped/Private/Secret.md", ("Mapped/Private///",))
    assert is_excluded_relpath("Mapped/Café/Secret.md", ("Mapped/Cafe\u0301/",))
    assert not is_excluded_relpath("Mapped/Private_Backup/Note.md", ("Mapped/Private/",))
    assert not is_excluded_relpath("Other/Mapped/Private/Note.md", ("Mapped/Private/",))

    # Leading **/-prefixed directory trailing-slash patterns must match at both
    # vault root and any nested depth.
    assert is_excluded_relpath("Private", ("**/Private/",), is_dir=True)
    assert is_excluded_relpath("Private/Secret.md", ("**/Private/",))
    assert is_excluded_relpath("Private/Secret.md", ("**/**/Private/",))
    assert is_excluded_relpath("A/B/Private", ("**/Private/",), is_dir=True)
    assert is_excluded_relpath("A/B/Private/C/Secret.md", ("**/Private/",))
    assert not is_excluded_relpath("A/MyPrivate/Secret.md", ("**/Private/",))
    assert not is_excluded_relpath("A/Private_Other/Secret.md", ("**/Private/",))

    # Wildcard directory trailing-slash patterns (single-segment and nested).
    assert is_excluded_relpath("Drafts-2026", ("Drafts*/",), is_dir=True)
    assert is_excluded_relpath("Mapped/Drafts-2026/Note.md", ("Drafts*/",))
    assert not is_excluded_relpath("Mapped/My-Drafts/Note.md", ("Drafts*/",))
    assert is_excluded_relpath("Mapped/2026-Private", ("Mapped/202*-Private/",), is_dir=True)
    assert is_excluded_relpath("Mapped/2026-Private/Secret.md", ("Mapped/202*-Private/",))

    # Degenerate slash-only pattern must not accidentally exclude everything.
    assert not is_excluded_relpath("Mapped/Healthy.md", ("/",))


@pytest.mark.parametrize("pattern", ["Archive [2024]/", "Mapped/Archive [2024]/"])
def test_trailing_slash_exclusions_match_literal_bracketed_directory_names(pattern: str) -> None:
    assert is_excluded_relpath("Mapped/Archive [2024]/Plan.md", (pattern,))


@pytest.mark.parametrize(
    ("relpath", "pattern"),
    [
        ("Mapped/Drafts-plan.md", "Drafts*/"),
        ("Mapped/Drafts-plan.md", "**/Drafts*/"),
        ("Mapped/Drafts-plan.md", "Mapped/*/"),
        ("Index.md", "*/"),
        ("Index.md", "**/"),
    ],
)
def test_trailing_slash_exclusions_ignore_note_basenames(relpath: str, pattern: str) -> None:
    assert not is_excluded_relpath(relpath, (pattern,))


def test_scan_prunes_nested_and_wildcard_trailing_slash_exclusions_before_open(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    (mapped / "Private" / "Sub").mkdir(parents=True)
    (mapped / "Private" / "Secret.md").write_text("secret", encoding="utf-8")
    (mapped / "Private" / "Sub" / "Deep.md").write_text("deep secret", encoding="utf-8")
    (mapped / "Drafts-2026").mkdir()
    (mapped / "Drafts-2026" / "Scratch.md").write_text("draft", encoding="utf-8")
    (mapped / "Private_Public").mkdir()
    (mapped / "Private_Public" / "Visible.md").write_text("visible", encoding="utf-8")
    (mapped / "Healthy.md").write_text("healthy", encoding="utf-8")
    (mapped / "Drafts-plan.md").write_text("plan", encoding="utf-8")

    vault = _vault(root)
    vault.exclude = ["Mapped/Private/", "**/Drafts*/"]

    opened: list[str] = []
    from cli_agent_orchestrator.services.vault import scan

    original_open = scan.os.open

    def tracked_open(path, *args, **kwargs):
        opened.append(str(path))
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(scan.os, "open", tracked_open)
    report = scan_vault(vault)

    assert all("Private/Secret.md" not in path for path in opened)
    assert all("Private/Sub/Deep.md" not in path for path in opened)
    assert all("Drafts-2026" not in path for path in opened)
    assert {note.vault_relpath for note in report.notes} == {
        "Mapped/Drafts-plan.md",
        "Mapped/Healthy.md",
        "Mapped/Private_Public/Visible.md",
    }


def test_fixture_parser_and_sync_refusals_are_reported_with_their_specific_codes(
    tmp_path,
):
    fixture = build_vault_fixture(tmp_path)

    report = scan_vault(fixture.vault)
    by_path = {note.vault_relpath: note for note in report.notes}

    assert by_path["Projects/CAO Design/Malformed.md"].findings[0].code == (
        FindingCode.FRONTMATTER_MALFORMED
    )
    assert by_path["Projects/CAO Design/Torn.sync-conflict-1.md"].findings[0].code == (
        FindingCode.SYNC_ARTIFACT_SKIPPED
    )


def test_real_sync_conflict_filename_patterns_are_skipped(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    (mapped / "A (conflicted copy 2024).md").write_text("conflict", encoding="utf-8")
    (mapped / ".~LOCK.Note.md").write_text("lock", encoding="utf-8")

    report = scan_vault(_vault(root))

    assert all(note.findings[0].code == FindingCode.SYNC_ARTIFACT_SKIPPED for note in report.notes)


def test_non_regular_markdown_entry_is_refused_before_open(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    fifo = mapped / "blocked.md"
    try:
        import os

        os.mkfifo(fifo)
    except (AttributeError, OSError) as exc:
        pytest.skip(f"FIFO unavailable: {exc}")
    from cli_agent_orchestrator.services.vault import scan

    monkeypatch.setattr(
        scan.os,
        "open",
        lambda *_args, **_kwargs: pytest.fail("non-regular entry reached open"),
    )

    report = scan_vault(_vault(root))

    assert report.notes[0].findings[0].code == FindingCode.NON_REGULAR_FILE_REFUSED


def test_per_note_and_total_byte_caps_refuse_before_open(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    (mapped / "Big.md").write_bytes(b"x" * 17)
    (mapped / "First.md").write_bytes(b"first")
    (mapped / "Second.md").write_bytes(b"second")
    vault = _vault(root, max_note_bytes=16)

    report = scan_vault(vault, max_total_bytes=6)
    by_path = {note.vault_relpath: note for note in report.notes}

    assert by_path["Mapped/Big.md"].findings[0].code == FindingCode.NOTE_TOO_LARGE
    assert by_path["Mapped/Second.md"].findings[0].code == SCAN_BYTE_BUDGET_EXCEEDED
    assert by_path["Mapped/Second.md"].findings[0].code == FindingCode.BYTE_BUDGET_EXCEEDED
    assert by_path["Mapped/Second.md"].findings[0].detail.endswith("1 candidates skipped")
    assert report.total_bytes_scanned <= 6 < MAX_TOTAL_SCAN_BYTES


def test_note_count_cap_stops_before_opening_another_candidate(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    (mapped / "First.md").write_text("first", encoding="utf-8")
    (mapped / "Second.md").write_text("second", encoding="utf-8")
    vault = _vault(root)
    vault.max_notes = 1

    report = scan_vault(vault)

    assert report.notes[-1].findings[0].code == SCAN_NOTE_LIMIT_EXCEEDED
    assert report.notes[-1].findings[0].detail.endswith("1 candidates skipped")


def test_total_byte_budget_cannot_be_disabled(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    (root / "Mapped").mkdir()

    with pytest.raises(ValueError, match="max_total_bytes must be between"):
        scan_vault(_vault(root), max_total_bytes=MAX_TOTAL_SCAN_BYTES + 1)


def test_missing_and_unreadable_mapping_folders_are_reported(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    (mapped / "Visible.md").write_text("visible", encoding="utf-8")
    vault = _vault(root)
    vault.mappings.insert(0, FolderMapping(folder="Missing", scope="agent", scope_id="missing"))
    from cli_agent_orchestrator.services.vault import scan

    original_walk = scan.os.walk

    def unreadable_walk(path, *args, **kwargs):
        if path == str(mapped):
            kwargs["onerror"](OSError(13, "permission denied", str(mapped)))
            return iter(())
        return original_walk(path, *args, **kwargs)

    monkeypatch.setattr(scan.os, "walk", unreadable_walk)
    report = scan_vault(vault)
    codes = {note.findings[0].code for note in report.notes}

    assert FindingCode.MAPPING_FOLDER_MISSING in codes
    assert FindingCode.MAPPING_FOLDER_UNREADABLE in codes


def test_disabled_mapping_is_omitted_while_enabled_mapping_is_scanned(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    (root / "Enabled").mkdir()
    (root / "Disabled").mkdir()
    (root / "Enabled" / "Note.md").write_text("enabled", encoding="utf-8")
    (root / "Disabled" / "Note.md").write_text("disabled", encoding="utf-8")
    vault = _vault(root)
    vault.mappings = [
        FolderMapping(
            folder="Enabled",
            scope="project",
            scope_id="enabled-project",
            writable=False,
        ),
        FolderMapping(
            folder="Disabled",
            scope="agent",
            scope_id="disabled-agent",
            index=False,
        ),
        FolderMapping(folder="CAO", scope="global", writable=True),
    ]

    report = scan_vault(vault)

    assert "Disabled/Note.md" not in {note.vault_relpath for note in report.notes}
    assert "Enabled/Note.md" in {note.vault_relpath for note in report.notes}


def test_bom_is_removed_before_text_and_both_hashes(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    content = "---\ncao:\n  key: bom\n---\nBody\n"
    (mapped / "BOM.md").write_text("\ufeff" + content, encoding="utf-8")
    (mapped / "Plain.md").write_text(content, encoding="utf-8")

    by_path = {note.vault_relpath: note for note in scan_vault(_vault(root)).notes}

    assert by_path["Mapped/BOM.md"].text == content
    assert by_path["Mapped/BOM.md"].content_sha256 == by_path["Mapped/Plain.md"].content_sha256
    assert (
        by_path["Mapped/BOM.md"].frontmatter_sha256 == by_path["Mapped/Plain.md"].frontmatter_sha256
    )


def test_nul_bytes_are_refused(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "CAO").mkdir()
    mapped = root / "Mapped"
    mapped.mkdir()
    (mapped / "Nul.md").write_bytes(b"before\x00after")

    report = scan_vault(_vault(root))

    assert report.notes[0].findings[0].code == FindingCode.NOTE_CONTAINS_NUL


def test_nfc_and_nfd_filesystems_produce_identical_report_ordering(tmp_path):
    reports = []
    for index, name in enumerate(
        (
            unicodedata.normalize("NFC", "Références"),
            unicodedata.normalize("NFD", "Références"),
        )
    ):
        root = tmp_path / f"vault-{index}"
        root.mkdir()
        (root / "CAO").mkdir()
        mapped = root / "Mapped"
        mapped.mkdir()
        for filename in ("Rat.md", "Rz.md", f"{name}.md"):
            (mapped / filename).write_text(filename, encoding="utf-8")
        reports.append(scan_vault(_vault(root)))

    assert [note.vault_relpath for note in reports[0].notes] == [
        note.vault_relpath for note in reports[1].notes
    ]


def _vault(root: Path, *, max_note_bytes: int = 4096) -> VaultSpec:
    return VaultSpec(
        id="scan-test",
        root=str(root),
        managed_folder="CAO",
        max_note_bytes=max_note_bytes,
        max_notes=100,
        max_frontmatter_bytes=1024,
        mappings=[
            FolderMapping(
                folder="Mapped",
                scope="project",
                scope_id="scan-project",
                writable=False,
            ),
            FolderMapping(folder="CAO", scope="global", writable=True),
        ],
    )


def _global_vault(root: Path) -> VaultSpec:
    return VaultSpec(
        id="scan-global-test",
        root=str(root),
        managed_folder="Mapped",
        mappings=[FolderMapping(folder="Mapped", scope="global", writable=True)],
    )
