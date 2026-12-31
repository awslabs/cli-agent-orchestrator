"""Whatever deletes, moves or rewrites a note first looks for a state archive in it."""

import asyncio
import re
from test.fixtures.vault_factory import build_vault_fixture
from test.services.vault.test_vault_migrate import _migrate, svc  # noqa: F401

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands import memory as memory_commands
from cli_agent_orchestrator.clients.database import MemoryMetadataModel
from cli_agent_orchestrator.services import audit_log, settings_service, wiki_compiler, wiki_healer
from cli_agent_orchestrator.services.memory_archive.okf import OkfArchiveBackend
from cli_agent_orchestrator.services.memory_kind import set_kind
from cli_agent_orchestrator.services.memory_reconciliation import MemoryReconciliationService
from cli_agent_orchestrator.services.memory_state import archive_hint, has_state_archive
from cli_agent_orchestrator.services.wiki_lint import LintIssue

MARKER = re.compile(r"(?m)^<!-- cao-state-history: .*$")
# How a person or an older command can leave the archive line of a real state note.
ARCHIVES = {
    "top": lambda line: line,
    "indented": lambda line: "  " + line,
    "below-a-date": lambda line: "## 1999-01-01T00:00:00Z\n" + line,
    "crlf": lambda line: line,
    "cr": lambda line: line,
    "tab": lambda line: "\t" + line,
    "code-block": lambda line: f"```md\n{line}\n```",
    "open-code-block": lambda line: f"```md\n{line}",
    "space-after": lambda line: line + " ",
    "bad-count": lambda line: re.sub(r"(history: \S+) \d+", r"\1 x", line),
    "bad-archive": lambda line: re.sub(r"\S+ -->$", "! -->", line),
    "no-end": lambda line: line.removesuffix(" -->"),
}
READABLE = {"top", "crlf", "open-code-block"}
LINE_ENDS = {"crlf": "\r\n", "cr": "\r"}
MENTION = "The line `<!-- cao-state-history: … -->` holds the archive."
EXAMPLE = "An example:\n\n```md\n<!-- cao-state-history: … -->\n```"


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
    """A retyped note with an archived text, or an ordinary note with ``form`` as its text."""
    if form not in ARCHIVES:
        save(service, f"Guide for src/gone.py.\n\n{form}")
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
    path.write_bytes(text.replace("\n", LINE_ENDS.get(form, "\n")).encode())
    return path


def as_state(path):
    """Make the note a state note, because a save replaces the text of no other kind."""
    text = path.read_bytes().decode()
    if "<!-- cao-kind: fact -->" in text:
        text = text.replace("<!-- cao-kind: fact -->", "<!-- cao-kind: state -->")
    else:
        text = set_kind(text, "state")
    path.write_bytes(text.encode())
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


@pytest.mark.parametrize("caller", CALLERS)
def test_a_note_that_mentions_the_line_is_ordinary(service, monkeypatch, tmp_path, caller):
    path = note_with(service, MENTION, dated=caller is not add_heading)
    before = path.read_bytes()
    caller(service, monkeypatch, path, tmp_path)
    assert not path.exists() or path.read_bytes() != before


@pytest.mark.parametrize("form", ARCHIVES)
def test_a_state_save_never_buries_an_archive(service, form):
    path = as_state(note_with(service, form))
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
@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("form", sorted(set(ARCHIVES) - READABLE))
def test_a_save_that_does_not_replace_keeps_the_archive(service, form, replace, supersede):
    """The note is a fact, or replacement is off: the text is added, the damaged line stays."""
    path = note_with(service, form)
    [line] = MARKER.findall(re.sub(r"(?m)^[ \t]+", "", path.read_text()))
    if form == "bad-archive":  # CAO can still read the lengths in this line and updates them
        line = " ! -->"
    settings_service.set_memory_setting("state.replace", replace)
    settings_service.set_memory_setting("supersede.auto", supersede)
    save(service, "Next.", kind="state")
    text = path.read_text()
    assert line in text and text.endswith("\nNext.\n")
    assert "Current, see src/gone.py." in text


def test_a_repaired_line_makes_the_whole_history_readable_again(service):
    path = as_state(note_with(service, "space-after"))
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
    "text, line",
    [
        ("{m}", 1),
        ("~~~\n{m}\n~~~\n", 2),
        ("````\n```\n{m}\n````\n", 3),
        ("```\r\n{m}\r\n```\r\n", 2),
        ("```\ncode\n```\n{m}\n", 4),
        ("```\n{m}\n", 2),
        ("1. Step\n\n    ```\n    {m}\n    ```\n", 4),
        ("## 2026-01-01T00:00:00Z\n\ttext\n\t{m}\n", 3),
        ("one\rtwo\r \t{m}\rthree\r", 3),
        ("> {m}\n", None),
        ("see {m}\n", None),
        ("`{m}`\n", None),
    ],
)
def test_the_rule_for_the_line(text, line):
    text = text.replace("{m}", "<!-- cao-state-history: 2026-01-01T00:00:00Z 0  W10= -->")
    assert has_state_archive(text) is (line is not None)
    if line:
        assert archive_hint(text).startswith(f"line {line} of the note")


@pytest.mark.parametrize("order", [1, -1], ids=["empty-last", "empty-first"])
def test_more_than_one_history_line_counts_as_unreadable(service, tmp_path, order):
    path = note_with(service, "top")
    [line] = MARKER.findall(path.read_text())
    empty = "<!-- cao-state-history: 2026-01-01T00:00:00Z 0  W10= -->"
    path.write_text(path.read_text().replace(line, "\n".join([line, empty][::order])))
    before = path.read_bytes()

    moved = _migrate(service, build_vault_fixture(tmp_path), apply=True)
    assert moved.migrated == 0 and "cannot preserve state history" in moved.errors["note"]
    exported = OkfArchiveBackend(service).export_bundle(
        "global", None, tmp_path / "out", True, False
    )
    assert list(exported.incomplete_history) == ["note.md"]
    as_state(path)
    with pytest.raises(ValueError, match="can't read its earlier texts"):
        save(service, "Next.", kind="state")
    assert MARKER.findall(path.read_text()) == MARKER.findall(before.decode())


def test_every_refusal_names_the_line_and_the_way_out(service, monkeypatch, tmp_path):
    path = note_with(service, EXAMPLE)
    ordinary = path.read_bytes()
    [number] = [
        n for n, line in enumerate(path.read_text().split("\n"), 1) if line.startswith("<!-- cao-s")
    ]
    hint = f"line {number} of the note starts with"
    monkeypatch.setattr(memory_commands, "_get_memory_service", lambda: service)
    compacted = CliRunner().invoke(memory_commands.memory, ["compact", "--key", "note"])
    moved = _migrate(service, build_vault_fixture(tmp_path))
    as_state(path)  # the kind has a line of its own, so the archive line is one further down
    with pytest.raises(ValueError) as refused:
        save(service, "Next.", kind="state")
    path.write_bytes(ordinary)
    saved = str(refused.value).replace(f"line {number + 1} ", f"line {number} ")
    for text in (compacted.output, moved.errors["note"], saved):
        assert hint in text and "put it inside a sentence or remove it" in text

    path.write_text(path.read_text().replace("<!-- cao-s", "Like this: <!-- cao-s"))
    assert _migrate(service, build_vault_fixture(tmp_path / "again"), apply=True).migrated == 1


def test_a_code_block_in_a_later_save_cannot_hide_a_damaged_archive(service, monkeypatch):
    path = note_with(service, "open-code-block")
    path.write_text(path.read_text().replace(" -->\n", " --> \n"))
    settings_service.set_memory_setting("state.replace", False)
    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "llm")
    compiled = []
    monkeypatch.setattr(service, "_schedule_background_compile", lambda **k: compiled.append(k))
    asyncio.run(service.store("Try:\n\n```\nexample\n```", scope="global", key="note"))
    assert has_state_archive(path.read_text()) and compiled == []
