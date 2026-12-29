"""Whatever deletes, moves or rewrites a note first looks for a state archive in it."""

import asyncio
import re
from test.fixtures.vault_factory import build_vault_fixture
from test.services.vault.test_vault_migrate import _migrate, svc  # noqa: F401

import pytest

from cli_agent_orchestrator.clients.database import MemoryMetadataModel
from cli_agent_orchestrator.services import audit_log, settings_service, wiki_compiler, wiki_healer
from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
from cli_agent_orchestrator.services.memory_state import has_state_archive
from cli_agent_orchestrator.services.wiki_lint import LintIssue

MARKER = re.compile(r"(?m)^<!-- cao-state-history: .*$")
# How a person or an older command can leave the archive line of a real state note.
ARCHIVES = {
    "top": lambda line: line,
    "indented": lambda line: "  " + line,
    "below-a-date": lambda line: "## 1999-01-01T00:00:00Z\n" + line,
    "crlf": lambda line: line,
    "space-after": lambda line: line + " ",
    "bad-count": lambda line: re.sub(r"(history: \S+) \d+", r"\1 x", line),
    "bad-archive": lambda line: re.sub(r"\S+ -->$", "! -->", line),
    "no-end": lambda line: line.removesuffix(" -->"),
}
READABLE = {"top", "crlf"}
# Ordinary notes that only write about the line.
MENTIONS = {
    "fenced": "```md\n<!-- cao-state-history: 2026-01-01T00:00:00Z 0  W10= -->\n```",
    "prose": "The line `<!-- cao-state-history: … -->` holds the archive.",
}


@pytest.fixture
def service(svc, monkeypatch, tmp_path):  # noqa: F811
    settings_service.set_memory_setting("state.replace", True)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    monkeypatch.setattr(audit_log, "MEMORY_BASE_DIR", tmp_path / "audit")
    return svc


def save(service, text, kind=None):
    return asyncio.run(
        service.store(text, scope="global", key="note", kind=kind, _background_compile=False)
    )


def note_with(service, form, dated=True):
    """A retyped note with an archived text, or an ordinary note that shows the line."""
    if form in MENTIONS:
        save(service, f"Guide for src/gone.py.\n\n{MENTIONS[form]}", kind="fact")
    else:
        save(service, "Archived.", kind="state")
        save(service, "Waiting.")
        save(service, "Current, see src/gone.py.", kind="fact")
    path = service.get_wiki_path("global", None, "note")
    text = path.read_text(encoding="utf-8")
    if form in ARCHIVES:
        [line] = MARKER.findall(text)
        text = text.replace(line, ARCHIVES[form](line))
    if not dated:
        text = re.sub(r"(?m)^## \S+$", "## Status", text)
    path.write_bytes(text.replace("\n", "\r\n" if form == "crlf" else "\n").encode())
    return path


def compact(service, monkeypatch, path, tmp_path):
    text = re.sub(r"(?s)\n## .*", "\n## 2020-01-01T00:00:00Z\nCompiled.\n", path.read_text())

    async def compiled(*args, **kwargs):
        return wiki_compiler.CompileResult(text, True, None, 1)

    async def related(*args, **kwargs):
        return wiki_compiler.RelatedResult([], False, None, 1)

    monkeypatch.setattr(wiki_compiler, "compile", compiled)
    monkeypatch.setattr(wiki_compiler, "find_related", related)
    asyncio.run(service.compact(key="note"))


def heal(service, monkeypatch, path, tmp_path):
    finding = LintIssue("stale_claim", "note", description="file not found: src/gone.py")
    asyncio.run(wiki_healer.heal([finding], scope="global", scope_id=None, apply=True, svc=service))


def add_heading(service, monkeypatch, path, tmp_path):
    with service._get_db_session() as db:
        db.query(MemoryMetadataModel).delete()
        db.commit()
    MemoryReconciliationService(service.base_dir, service._db_engine).apply(add_headings=True)


def move(service, monkeypatch, path, tmp_path):
    fixture = build_vault_fixture(tmp_path)
    _migrate(service, fixture, apply=True, delete_source=True, confirm_delete_source=True)


CALLERS = [compact, heal, add_heading, move]


@pytest.mark.parametrize("form", ARCHIVES)
@pytest.mark.parametrize("caller", CALLERS)
def test_a_note_with_an_archive_is_left_alone(service, monkeypatch, tmp_path, caller, form):
    path = note_with(service, form, dated=caller is not add_heading)
    before = path.read_bytes()
    caller(service, monkeypatch, path, tmp_path)
    assert path.exists() and path.read_bytes() == before


@pytest.mark.parametrize("form", MENTIONS)
@pytest.mark.parametrize("caller", CALLERS)
def test_a_note_that_mentions_the_line_is_ordinary(service, monkeypatch, tmp_path, caller, form):
    path = note_with(service, form, dated=caller is not add_heading)
    before = path.read_bytes()
    caller(service, monkeypatch, path, tmp_path)
    assert not path.exists() or path.read_bytes() != before


@pytest.mark.parametrize("form", ARCHIVES)
def test_a_state_save_never_buries_an_archive(service, form):
    path = note_with(service, form)
    before = path.read_bytes()
    if form in READABLE:
        save(service, "Next.", kind="state")
        texts = asyncio.run(service.get_memory("note", scope="global", include_history=True))
        assert [entry["content"] for entry in texts["history"]][-1] == "Archived."
        return
    with pytest.raises(ValueError, match="memory.state.replace") as refused:
        save(service, "Next.", kind="state")
    assert "'note'" in str(refused.value) and "cao-state-history" in str(refused.value)
    assert path.read_bytes() == before


@pytest.mark.parametrize("supersede", [False, True])
@pytest.mark.parametrize("form", sorted(set(ARCHIVES) - READABLE))
def test_the_way_out_of_a_refused_save_keeps_the_archive(service, form, supersede):
    """With replacement off the text is added as an entry, and the damaged line stays."""
    path = note_with(service, form)
    [line] = MARKER.findall(path.read_text().replace("  <!--", "<!--"))
    if form == "bad-archive":  # CAO can still read the lengths in this line and updates them
        line = " ! -->"
    settings_service.set_memory_setting("state.replace", False)
    settings_service.set_memory_setting("supersede.auto", supersede)
    save(service, "Next.", kind="state")
    text = path.read_text()
    assert line in text and text.endswith("\nNext.\n")
    assert "Current, see src/gone.py." in text


def test_a_repaired_line_makes_the_whole_history_readable_again(service):
    path = note_with(service, "space-after")
    with pytest.raises(ValueError):
        save(service, "Next.", kind="state")
    path.write_text(path.read_text().replace("--> \n", "-->\n"))
    save(service, "Next.", kind="state")
    texts = asyncio.run(service.get_memory("note", scope="global", include_history=True))
    assert [entry["content"] for entry in texts["history"]] == [
        "Next.",
        "Current, see src/gone.py.",
        "Waiting.",
        "Archived.",
    ]


@pytest.mark.parametrize(
    "text, found",
    [
        ("~~~\n{m}\n~~~\n", False),
        ("````\n```\n{m}\n````\n", False),
        ("```\r\n{m}\r\n```\r\n", False),
        ("```\ncode\n```\n{m}\n", True),
        ("> {m}\n", False),
        ("see {m}\n", False),
        # An unclosed block can have swallowed the real line, so this stays protected.
        ("```\n{m}\n", True),
        ("## 2026-01-01T00:00:00Z\n\ttext\n\t{m}\n", True),
    ],
)
def test_the_rule_for_the_line(text, found):
    marker = "<!-- cao-state-history: 2026-01-01T00:00:00Z 0  W10= -->"
    assert has_state_archive(text.replace("{m}", marker)) is found
