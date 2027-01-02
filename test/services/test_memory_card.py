"""Cards for recall: short, in order, and made only from the text the caller already has."""

from __future__ import annotations

import asyncio
import builtins
import json
import random
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from test.security.redos_analysis import CountingStr, count_steps
from test.services.test_memory_vault_exact_key import (  # noqa: F401
    LONG_NAME,
    engine,
    open_vault,
)
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from cli_agent_orchestrator.models.memory import Memory, recall_wire_dict
from cli_agent_orchestrator.services import settings_service

SEED = 20261222
AT = datetime(2026, 5, 4, 3, 2, 1, tzinfo=timezone.utc)
SENTENCE = "Turn the brass valve before you open the copper one."
LONG = " ".join(f"part{n}" for n in range(60))


def _cards(notes: list[Memory], misled: Optional[list[bool]] = None) -> list[dict[str, Any]]:
    """The function under test, imported late so a missing one fails its own test only."""
    from cli_agent_orchestrator.services.memory_card import memory_cards

    return memory_cards(notes, misled or [False] * len(notes))


def _note(content: str = SENTENCE, key: str = "brass-valve", **fields: Any) -> Memory:
    defaults: dict[str, Any] = {
        "id": "00000000-0000-0000-0000-000000000001",
        "memory_type": "reference",
        "scope": "global",
        "file_path": f"/invented/{key}.md",
        "created_at": AT,
        "updated_at": AT,
        "edited_at": AT,
        "match": {"mode": "bm25", "terms": [], "rank_reason": "listing"},
    }
    return Memory(key=key, content=content, **{**defaults, **fields})


def _card(content: str = SENTENCE, **fields: Any) -> dict[str, Any]:
    [card] = _cards([_note(content, **fields)])
    return card


def _lesson(content: str, **fields: Any) -> dict[str, Any]:
    return _card(content, memory_type="feedback", **fields)


def _size(cards: list[dict[str, Any]]) -> int:
    from cli_agent_orchestrator.services.memory_card import NEXT_STEP

    reply = {"success": True, "cards": cards, "next": NEXT_STEP}
    return len(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


# -- the fields ------------------------------------------------------------------------


def test_a_short_note_is_shown_whole():
    assert _card() == {
        "key": "brass-valve",
        "scope": "global",
        "type": "reference",
        "date": "2026-05-04",
        "gist": SENTENCE,
        "whole": True,
    }


def test_no_notes_give_no_cards():
    assert _cards([]) == []


def test_the_date_is_the_latest_edit():
    old = AT - timedelta(days=40)

    assert _card(created_at=old, updated_at=old, edited_at=AT)["date"] == "2026-05-04"
    assert _card(updated_at=AT, edited_at=None)["date"] == "2026-05-04"


def test_status_kind_and_related_show_only_when_they_say_something():
    class NoteWithKind(Memory):
        """The note as #1640 returns it."""

        kind: Optional[str] = None

    plain = _note()
    marked = NoteWithKind(**{**dict(plain), "kind": "state"})
    marked.is_related = True

    assert _cards([marked])[0].items() >= {"kind": "state", "related": True}.items()
    assert _card(lifecycle_status="superseded")["status"] == "superseded"
    assert _card(status="superseded")["status"] == "superseded"
    assert not {"status", "kind", "related"} & set(_card(lifecycle_status="active"))


def test_matched_lists_only_words_the_card_does_not_show():
    terms = ["brass", "copper", "hidden", "x" * 40, "third", "fourth"]
    match = {"mode": "bm25", "terms": terms, "rank_reason": "bm25 match"}

    # "brass" is in the key, "copper" in the gist.
    card = _card(f"{SENTENCE}\n{LONG.capitalize()} hidden {'x' * 40} third fourth", match=match)
    assert card["gist"] == SENTENCE
    assert card["matched"] == ["hidden", "x" * 24, "third"]

    assert "matched" not in _card(match={**match, "terms": ["BRASS", "Copper"]})
    in_key = _card(
        f"{SENTENCE}\nIron {LONG} too.", key="iron", match={**match, "terms": ["iron", "too"]}
    )
    assert "ron" not in in_key["gist"]
    assert in_key["matched"] == ["too"]
    assert "matched" not in _card(match=None)


# -- which text becomes the gist ---------------------------------------------------------


def test_a_compiled_note_shows_its_newest_entry_and_never_a_heading():
    content = (
        "### Entry 2026-03-01T00:00:00Z\n\nThe middle one.\n\n"
        "### Entry 2026-04-01T00:00Z\n\nThe newest one.\n\n"
        "### Entry 2026-01-01T00:00:00Z\n\nThe oldest one.\n"
    )

    card = _card(content)

    assert card["gist"] == "The newest one."
    assert "whole" not in card  # there are older entries


def test_entries_of_the_same_minute_are_told_apart():
    first, second = "### Entry 2026-04-01T00:00", "### Entry 2026-04-01T00:00"

    assert _card(f"{first}Z\nOne.\n{second}:30Z\nTwo.")["gist"] == "Two."
    assert _card(f"{first}:30Z\nOne.\n{second}Z\nTwo.")["gist"] == "One."
    assert _card(f"{first}Z\nOne.\n{second}Z\nTwo.")["gist"] == "Two."


def test_text_above_the_first_entry_comes_first():
    content = "## Summary\n\nThe summary.\n\n### Entry 2026-04-01T00:00:00Z\n\nThe entry.\n"

    assert _card(content)["gist"] == "The summary."


def test_a_heading_alone_above_the_first_entry_is_no_text():
    content = "## Summary\n\n### Entry 2026-04-01T00:00:00Z\n\nThe entry.\n"

    assert _card(content)["gist"] == "The entry."


def test_headings_comments_rules_and_dates_are_skipped_and_lines_joined():
    content = (
        "# A title\n<!-- hidden\nremark -->\n2026-04-01\n**2026-04-01T10:00Z**\n---\n* * *\n"
        "Turn the brass\nvalve first.\n\n## Why\n\nIt leaks."
    )

    card = _card(content)

    assert card["gist"] == "Turn the brass valve first. It leaks."
    assert "whole" not in card  # the headings are text the card doesn't show


def test_a_note_without_prose_shows_its_first_line():
    assert _card("\n\n## Only a title\n\n## Another\n")["gist"] == "Only a title"


def test_an_empty_note_has_no_gist():
    card = _lesson(" \n")

    assert not {"gist", "whole"} & set(card)


def test_control_and_invisible_characters_are_dropped():
    card = _card("Turn\x07 the\u200b bra\u202ess\tvalve\u3164.\ud800\x1b")

    assert card["gist"] == "Turn the brass valve."
    assert card["whole"] is True


# -- how it is cut -----------------------------------------------------------------------


def test_whole_sentences_are_kept_while_they_fit():
    first, second = "A" + "a" * 58 + ".", "B" + "b" * 58 + "."  # 60 + 1 + 60 characters

    assert _card(f"{first} {second[:-2]}. {LONG.capitalize()}")["gist"] == f"{first} {second[:-2]}."
    card = _card(f"{first} {second}")
    assert card["gist"] == first  # 121 characters do not fit in 120
    assert "whole" not in card


def test_a_long_sentence_is_cut_at_a_word_and_marked():
    for content, limit in ((LONG, 120), ("w" * 300, 120), ("w" * 119 + " more", 120)):
        gist = _card(content)["gist"]
        assert gist.endswith("…") and len(gist) <= limit
        assert content.startswith(gist[:-1])
        assert content[len(gist) - 1] == " " or " " not in gist
    assert "whole" not in _card(LONG)
    # A word that ends right where the mark goes stays whole.
    assert _card("word " * 60)["gist"] == "word " * 23 + "word…"


def test_a_lesson_gets_more_room_than_other_notes():
    assert 120 < len(_lesson(LONG)["gist"]) <= 160
    assert len(_card(LONG)["gist"]) <= 120


@pytest.mark.parametrize(
    "start", ["1. Open", "12. Open", "Use a cap, e.g. brass,", "Run v2.0 here"]
)
def test_these_dots_do_not_end_a_sentence(start):
    assert _card(f"{start} {LONG}")["gist"].startswith(f"{start} part0")


def test_a_sentence_may_end_with_a_quote_or_a_full_width_stop():
    assert _card(f'Say "open." {LONG.capitalize()}')["gist"] == 'Say "open."'
    assert _card("先开黄铜阀。" + "再" * 200)["gist"] == "先开黄铜阀。"


# -- lessons -----------------------------------------------------------------------------


def test_a_lesson_shows_when_it_applies():
    card = _lesson("Open the brass valve first. Applies when: two valves share a pipe.")

    assert card["gist"] == "Open the brass valve first."
    assert card["applies"] == "two valves share a pipe."
    assert card["whole"] is True


def test_only_lessons_split_off_that_clause():
    content = "Open it. Applies when: two valves share a pipe."

    assert _card(content) == {**_card(), "gist": content}


def test_a_long_clause_is_cut_and_the_note_is_not_whole():
    card = _lesson(f"Open it. Applies when: {LONG}")

    assert card["applies"].endswith("…") and len(card["applies"]) <= 100
    assert "whole" not in card
    more = _lesson("Open it. Applies when: two valves share a pipe. Then close it.")
    assert more["applies"] == "two valves share a pipe."
    assert "whole" not in more


FACT = "The copper valve leaks when the brass one is shut."
MORE = "It was seen twice in one week by the night crew. "
DO = "open the brass valve first."


@pytest.mark.parametrize(
    "advice",
    [
        f"How to apply: {DO}",
        f"**How to apply (every shift):** {DO}",
        f"- **How to apply:** {DO}",
        f"How to apply:\n\n- {DO}",
        f"**Rule:** {DO}",
        f"What to do: {DO}",
        f"What to do instead: {DO}",
        f"Do this instead: {DO}",
        f"Fix: {DO}",
        f"Workaround (for now): {DO}",
    ],
)
def test_a_lesson_shows_its_topic_and_the_line_that_says_what_to_do(advice):
    card = _lesson(f"{FACT} {MORE}{MORE}\n\n{advice}\nMore of it.")

    assert card["gist"].startswith(f"{FACT} … {DO}")
    assert "whole" not in card
    assert _card(f"{FACT} {MORE}{MORE}\n\n{advice}")["gist"].startswith(f"{FACT} It was")


@pytest.mark.parametrize(
    "advice",
    [
        *("Never shut both valves.", "Always open one valve.", "Don't shut both valves."),
        *("Do not shut both.", "Use the brass key.", "Run the pump dry.", "Ask the night crew."),
        *("Check the brass one.", "Keep one valve open.", "Prefer the brass one."),
        *("Avoid the copper one.", "Only shut one valve.", "Before a test, open both."),
        *("Make sure one is open.", "First open the brass one."),
        *("The crew must open one.", "A crew should open one.", "Crews never shut both."),
        *("Crews always open one.", "Crews don't shut both.", "Crews do not shut both."),
        *("If it leaks, open both.", "When it leaks, open both.", "After a leak, open both."),
        *("For a leak, open both.", "In a leak, open both.", "Whenever it leaks, open both."),
        *("- Use the brass key.", "2. Use the brass key.", "(2) Use the brass key."),
        "**Use** the brass key.",
    ],
)
def test_without_a_label_a_sentence_that_tells_you_what_to_do_is_shown(advice):
    card = _lesson(f"{FACT} {MORE}{MORE}{advice} {MORE}")

    assert card["gist"].startswith(f"{FACT} … {advice.lstrip('-(2.) *')}")
    # As the first sentence it already leads.
    first = _lesson(f"{advice} {MORE}{MORE}{MORE}Use the red key.")["gist"]
    assert first.startswith(advice) and "red key" not in first


@pytest.mark.parametrize(
    "fact",
    [
        "The crew can never alarm.",
        "It must have been open.",
        "The user should be told.",
        *(f"{word} must have been open." for word in ("This", "That", "They", "These")),
        *(f"When both leak, {word} may stop." for word in ("an", "it", "this", "that")),
        *(f"When both leak, {word} may stop." for word in ("they", "there")),
        "If both leak, the crew may leave.",
        "When both leak, a crew may leave.",
        "When both leak, Git may stop.",
        "When both leak, the crew may leave, so nobody is there.",
        "When both leak, `make` may stop.",
        "The fix in the valve: a seal.",
        "The user's rule: none.",
        "Fix that failed: shut both.",
        "Rule we dropped: shut both.",
        "Runs of the pump failed.",
        "The pump runs and checks itself.",
    ],
)
def test_a_sentence_that_only_describes_is_not_taken_for_advice(fact):
    text = f"{FACT} {MORE}{MORE}{fact} {MORE}"

    assert _lesson(text)["gist"] == f"{FACT} {MORE}{MORE}".strip()
    # The same rule holds for the first sentence.
    assert "red key" in _lesson(f"{fact} {MORE}{MORE}{MORE}Use the red key.")["gist"]


def test_the_clearest_advice_wins():
    how, fix = "How to apply: open both.", "Fix: a new seal."
    use, must, when = "Use the brass key.", "A crew must wait.", "If it leaks, stay."

    def gist(*parts: str) -> str:
        return _lesson(f"{FACT} {MORE}{MORE}" + " ".join(parts) + f" {MORE}")["gist"]

    assert gist(when, must, use, fix, how).startswith(f"{FACT} … open both.")
    assert gist(when, must, use, fix).startswith(f"{FACT} … a new seal.")
    assert gist(when, must, use).startswith(f"{FACT} … {use}")
    assert gist(when, must).startswith(f"{FACT} … {must}")
    # A first sentence that is an order stays. One that only sounds like one yields to a label.
    rest = f"{MORE}{MORE}{MORE}"
    for order in (use, "Never wait.", "Always wait.", "Don't wait.", "Do a test."):
        assert _lesson(f"{order} {rest}{how}")["gist"].startswith(f"{order} It was")
    assert _lesson(f"{must} {rest}{how}")["gist"] == f"{must} … open both."
    assert _lesson(f"{when} {rest}{how}")["gist"] == f"{when} … open both."
    assert _lesson(f"{must} {rest}{fix} {use}")["gist"].startswith(must)
    assert _lesson(f"{when} {rest}{fix} {use}")["gist"].startswith(when)


def test_the_topic_gives_way_to_the_advice():
    def gist(topic: str, advice: str) -> str:
        return _lesson(f"{topic} {MORE}{MORE}\nHow to apply: {advice} {MORE}")["gist"]

    topic = "Copper valves " + "often " * 30 + "leak."
    assert gist(topic, "Open it.").startswith("Copper valves often")
    assert re.fullmatch(r"Copper valves (often )*often… Open it\..*", gist(topic, "Open it."))
    assert len(gist(topic, "Open it.").split("…")[0]) < 60
    assert gist("c" * 200 + ".", "Open it.").startswith("c" * 59 + "… Open it.")
    # Under 40 characters are no topic. The advice is never cut to make room.
    long = "Open " + "o" * 111 + "."  # 117 characters
    assert gist(topic, long + ".").startswith(long)
    assert gist(topic, long) == f"Copper valves often often often often… {long}"
    assert (
        gist("Valves leak.", "Open " + "o" * 139 + ".") == "Valves leak. … Open " + "o" * 139 + "."
    )
    assert gist("Valves leak.", "Open " + "o" * 140 + ".") == "Open " + "o" * 140 + "."
    cut = gist("Valves leak.", f"Open {LONG}")
    assert cut.startswith("Open part0") and cut.endswith("…") and len(cut) <= 160


@pytest.mark.parametrize(
    "title", ["Lesson (2026-05-04): ", "Lessons from the leak. ", "Note, May: ", "Pitfall: "]
)
def test_a_title_is_not_the_topic(title):
    text = f"{title}{FACT} {MORE}{MORE}How to apply: {DO}"

    assert _lesson(text)["gist"] == f"{FACT} … {DO}"
    kept = f"{title}Never shut both valves."
    assert _lesson(f"{kept} {MORE}{MORE}{MORE}How to apply: {DO}")["gist"].startswith(kept)


def test_no_gap_is_shown_where_nothing_is_left_out():
    assert _lesson(f"{FACT} Use the brass key. {MORE}{MORE}")["gist"] == (
        f"{FACT} Use the brass key. {MORE}".strip()
    )
    assert (
        _lesson(f"先开黄铜阀。Use the brass key. {LONG.capitalize()}")["gist"]
        == "先开黄铜阀。 Use the brass key."
    )
    # A label inside the first sentence leaves no topic before it.
    assert _lesson(f"- Fix: {DO} {MORE}{MORE}{MORE}")["gist"].startswith(DO)


def test_a_lesson_that_starts_with_the_clause_keeps_a_gist():
    card = _lesson("Applies when: two valves share a pipe. Open the brass one first.")
    assert (card["applies"], card["gist"], card["whole"]) == (
        "two valves share a pipe.",
        "Open the brass one first.",
        True,
    )

    only = _lesson("Applies when: two valves share a pipe.")
    assert only["gist"] == "Applies when: two valves share a pipe."
    assert "applies" not in only


def test_a_clause_in_the_newest_entry_counts_when_the_summary_has_none():
    content = (
        "The summary.\n\n### Entry 2026-04-01T00:00:00Z\n\nNew. Applies when: it leaks.\n\n"
        "### Entry 2026-01-01T00:00:00Z\n\nOld. Applies when: never.\n"
    )

    card = _lesson(content)

    assert (card["gist"], card["applies"]) == ("The summary.", "it leaks.")
    card = _lesson(content.replace("summary.", "summary. Applies when: it drips."))
    assert (card["gist"], card["applies"]) == ("The summary.", "it drips.")


# -- whole and open_with -------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [{"earlier_entries": 1}, {"content_truncated": True}, {"match": None}],
    ids=["earlier_entries", "content_truncated", "entries_not_counted"],
)
def test_a_note_with_more_behind_it_is_not_whole(fields):
    card = _card(**fields)

    assert card["gist"] == SENTENCE
    assert "whole" not in card


def test_open_with_names_what_a_plain_open_would_miss():
    old = {"mode": "bm25", "terms": [], "rank_reason": "historical match"}

    assert _card(match=old)["open_with"] == "include_history=true"
    assert "open_with" not in _card("w" * 8000)
    assert _card("w" * 8001)["open_with"] == "max_chars=8001"
    assert _card("w" * 100_001)["open_with"] == "max_chars=100000"
    # The latest entry is shown first and would use up max_chars=8001 alone.
    both = _card("w" * 8001, match=old)["open_with"]
    assert both == "include_history=true, max_chars=100000" and len(both) <= 60


# -- two notes with one name -----------------------------------------------------------------


def test_a_note_that_its_key_does_not_open_is_sent_as_full_text():
    text = f"## Title\n\n{LONG}\n"
    terms = {"mode": "bm25", "terms": ["title"], "rank_reason": "historical match"}
    older = _note(text, updated_at=AT - timedelta(days=1), file_path="/other/a.md", match=terms)
    older.lifecycle_status, older.is_related = "superseded", True
    newer = _note(text)

    for order in ([older, newer], [newer, older]):
        cards = _cards(order, [note is older for note in order])
        by_path = dict(zip([note.file_path for note in order], cards))
        assert by_path["/other/a.md"] == {
            "key": "brass-valve",
            "scope": "global",
            "type": "reference",
            "date": "2026-05-04",
            "content": text,
            "status": "superseded",
            "related": True,
        }
        assert "content" not in by_path[newer.file_path]


def test_every_card_of_a_vault_note_leads_to_that_note(open_vault):
    """Also where the vault stores a key that ``memory_get`` would rewrite in a native note."""
    texts = {
        LONG_NAME: "Brass valve first.",
        "Double": "---\ncao: {key: my--key}\n---\nValve with a double hyphen.",
        "Single": "---\ncao: {key: my-key}\n---\nValve with a single hyphen.",
    }
    service = open_vault(texts)

    async def cards_and_notes():
        found = await service.recall(query="valve", scope="global", include_v2_fields=True)
        cards = _cards(found, await service.misled_by_key(found))
        opened = [await service.get_memory(c["key"], scope=c["scope"]) for c in cards]
        return found, cards, opened

    found, cards, opened = asyncio.run(cards_and_notes())

    assert len(cards) == 3 and sum("--" in card["key"] for card in cards) == 2
    assert [note["content"] for note in opened] == [note.content for note in found]
    assert not [card for card in cards if "content" in card]


@pytest.fixture
def project_notes(tmp_path, monkeypatch, isolated_memory_db):
    """A real store whose project ``main`` also reads the older directory ``alias``."""
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.services.memory_service import MemoryService

    monkeypatch.setattr(settings_service, "get_compile_mode", lambda: "append")
    aliases = {"main": [{"kind": "cwd_hash", "alias": "alias"}]}
    monkeypatch.setattr(database, "list_aliases_for_project", lambda name: aliases.get(name, []))
    service = MemoryService(base_dir=tmp_path / "memory", db_engine=isolated_memory_db)
    monkeypatch.setattr(
        service,
        "resolve_scope_id",
        lambda scope, context: context["project"] if scope == "project" else None,
    )

    def store(key: str, text: str, project: str = "main", year: Optional[int] = None) -> Path:
        note = asyncio.run(
            service.store(text, scope="project", key=key, terminal_context={"project": project})
        )
        path = Path(note.file_path)
        if year:
            dated = re.sub(r"\b20\d\d-(?=\d\d-\d\dT)", f"{year}-", path.read_text("utf-8"))
            path.write_text(dated, encoding="utf-8")
        return path

    def recall(**fields: Any) -> list[Memory]:
        fields = {"scope": "project", "record_access": False, **fields}
        return asyncio.run(service.recall(terminal_context={"project": "main"}, **fields))

    def misled(notes: list[Memory]) -> list[bool]:
        return asyncio.run(service.misled_by_key(notes, {"project": "main"}))

    return SimpleNamespace(service=service, store=store, recall=recall, misled=misled)


def test_only_the_note_that_its_key_opens_leads_to_itself(project_notes):
    project_notes.store("shared", "Brass valve.", "alias", year=2020)
    project_notes.store("shared", "Iron valve.")
    project_notes.store("alone", "Copper valve.", "alias")
    found = {note.content: note for note in project_notes.recall(query=None)}

    assert set(found) == {"Brass valve.", "Iron valve.", "Copper valve."}
    for text, misled in {
        "Brass valve.": True,
        "Iron valve.": False,
        "Copper valve.": False,
    }.items():
        assert project_notes.misled([found[text]]) == [misled], text  # whatever else was found
    assert project_notes.misled(list(found.values())) == [t == "Brass valve." for t in found]


@pytest.mark.parametrize(
    ("key", "misled"), [("my--key", False), ("Old_Note", False), ("___", True)]
)
def test_a_hand_made_note_can_lead_to_its_exact_key(project_notes, key, misled):
    """Main opens hand-made files by exact key when sanitizing leaves a usable key."""
    path = project_notes.store("some-note", "Brass valve.")
    path.rename(path.with_name(f"{key}.md"))
    index = path.parent.parent / "index.md"
    index.write_text(index.read_text("utf-8").replace("some-note", key), encoding="utf-8")

    [note] = project_notes.recall(query=None)

    assert note.key == key and project_notes.misled([note]) == [misled]


def test_a_note_replaced_after_the_search_does_not_lead_to_the_new_one(project_notes):
    """Same key, same file, another note. An update keeps the ID, so it is still the same note."""
    project_notes.store("shared", "Brass valve.")
    found = project_notes.recall(query=None)
    project_notes.store("shared", "More about the brass valve.")
    assert project_notes.misled(found) == [False]

    asyncio.run(
        project_notes.service.forget("shared", "project", terminal_context={"project": "main"})
    )
    project_notes.store("shared", "Iron pulley.")

    assert [note.file_path for note in project_notes.recall(query=None)] == [found[0].file_path]
    assert project_notes.misled(found) == [True]


def test_the_check_reads_each_index_once_and_only_the_notes_with_that_key(
    project_notes, monkeypatch
):
    for number in range(12):
        project_notes.store(f"note-{number}", "Brass valve.", "alias" if number % 2 else "main")
    found = project_notes.recall(query=None, limit=5)
    parsed: list[Path] = []
    loaded: list[str] = []
    service = project_notes.service
    parse, load = service._parse_index, service._load_related_memory
    monkeypatch.setattr(service, "_parse_index", lambda path: (parsed.append(path), parse(path))[1])
    monkeypatch.setattr(
        service,
        "_load_related_memory",
        lambda key, *a, **k: (loaded.append(key), load(key, *a, **k))[1],
    )
    monkeypatch.setattr(service, "_increment_access_count", lambda _: pytest.fail("no one read it"))

    assert project_notes.misled([*found, found[0]]) == [False] * 6

    assert len(parsed) == len(set(parsed)) == 2
    assert sorted(loaded) == sorted(note.key for note in found)


# -- size ------------------------------------------------------------------------------------


def _list(count: int, content: str = LONG, **fields: Any) -> list[Memory]:
    return [_note(content, key=f"note-{n:03d}", **fields) for n in range(count)]


@pytest.mark.parametrize("count", [1, 10, 100])
def test_every_note_stays_and_in_order(count):
    notes = _list(count)
    for number, note in enumerate(notes):  # dates that would sort another way
        note.updated_at = note.edited_at = AT + timedelta(days=(number * 7) % 11)

    cards = _cards(notes)

    assert [card["key"] for card in cards] == [note.key for note in notes]
    assert all({"key", "scope", "type", "date"} <= set(card) for card in cards)
    assert _size(cards) <= 2400 + 110 * max(0, count - 10)
    assert all("gist" in card for card in cards[:3])


def test_gists_are_given_in_rank_order_until_the_next_one_does_not_fit():
    notes = _list(14)
    notes[13].content = "Short."  # would still fit, but its turn never comes

    cards = _cards(notes)

    shown = ["gist" in card for card in cards]
    assert shown == sorted(shown, reverse=True) and 3 < sum(shown) < 14
    left_out = cards[sum(shown)]
    gist = _card(LONG)["gist"]
    target = 2400 + 4 * 110
    assert _size(cards) <= target < _size(cards) + len(f',"gist":"{gist}"'.encode())
    assert "gist" not in left_out


def test_a_short_list_has_the_whole_target_too():
    cards = _cards([_note(LONG, key=f"note-{n}" + "-long" * 7) for n in range(9)])

    assert 2400 - 110 < _size(cards) <= 2400
    assert all("gist" in card for card in cards)


def test_the_target_counts_bytes_not_characters():
    wide = _cards(_list(10, content="阀" * 110))

    assert _size(wide) <= 2400
    assert sum("gist" in card for card in wide) < 10
    assert all("gist" in card for card in _cards(_list(10, content="v" * 90)))


def test_lessons_and_the_first_three_keep_their_gist_past_the_target():
    notes = _list(10, content="阀" * 300)
    lesson = f"{LONG} Applies when: {LONG}"
    notes += [_note(lesson, key=f"lesson-{n}", memory_type="feedback") for n in range(20)]

    cards = _cards(notes)

    assert _size(cards) > 2400 + 20 * 110
    assert ["gist" in card for card in cards] == [True] * 3 + [False] * 7 + [True] * 20
    assert all("applies" in card for card in cards[10:])


# -- nothing but the given text ----------------------------------------------------------------


def test_only_the_given_text_is_used(tmp_path, monkeypatch):
    path = tmp_path / "note.md"
    path.write_text("AKIA-not-redacted on disk", encoding="utf-8")
    note = _note("The key is [REDACTED:aws_key].", file_path=str(path), source_kind="vault")
    note._history_source = "An older entry the caller did not get."
    note.source_path = "Vault/Secret Folder.md"
    before = note.model_copy(deep=True)

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a card must not read a file")

    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(Path, "open", refuse)
    [card] = _cards([note])

    assert card["gist"] == "The key is [REDACTED:aws_key]."
    text = json.dumps(card)
    assert "AKIA" not in text and "older entry" not in text and "Secret Folder" not in text
    assert note == before


def _plain(text: str) -> str:
    """The text without invisible characters, written apart from the code under test."""
    kept = [c for c in text if c.isspace() or unicodedata.category(c) not in ("Cc", "Cf", "Cs")]
    return "".join(kept)


def _random_note(rng: random.Random, number: int) -> Memory:
    pool = [
        "valve",
        "brass",
        "e.g.",
        "v2.0",
        "阀门。",
        "pi\u200bpe",
        "Über",
        "Open",
        "x" * 45,
        "🔧",
    ]
    words = pool + [f"w{rng.randrange(10**6)}" for _ in range(6)]

    def prose() -> str:
        parts = [rng.choice(words) + rng.choice(["", "", "", ".", "!"]) for _ in range(40)]
        return " ".join(parts[: rng.choice([1, 4, 12, 40])]) + rng.choice([".", "", "\n"])

    blocks = [
        lambda: prose(),
        lambda: f"## {prose()}",
        lambda: f"### Entry 2026-0{rng.randint(1, 9)}-01T0{rng.randint(0, 9)}:00:00Z\n\n{prose()}",
        lambda: f"<!-- {rng.choice(words)}\n -->",
        lambda: rng.choice(["---", "2026-01-02", "", "***"]),
        lambda: f"{prose()} Applies when: {prose()}",
        lambda: f"{rng.choice(['**How to apply:** ', '- Fix: ', 'Never ', 'Lesson: '])}{prose()}",
        lambda: "w " * rng.choice([10, 10, 10, 10, 4100]),
    ]
    content = "\n".join(rng.choice(blocks)() for _ in range(rng.choice([1, 1, 2, 5])))
    updated = AT - timedelta(days=rng.randrange(3))
    return _note(
        content,
        key=f"note-{rng.choice([number, number, number, 1])}",
        id=f"id-{number}",
        file_path=f"/invented/{number}.md",
        memory_type=rng.choice(["feedback", "feedback", "project", "reference", "user"]),
        scope=rng.choice(["global", "project", "agent"]),
        created_at=updated,
        updated_at=updated,
        edited_at=updated,
        earlier_entries=rng.choice([0, 0, 3]),
        content_truncated=rng.random() < 0.1,
        lifecycle_status=rng.choice([None, None, "superseded"]),
        is_related=rng.random() < 0.1,
        match={
            "mode": "bm25",
            "terms": [t for t in rng.sample(words, 4) if t.lower() in content.lower()],
            "rank_reason": rng.choice(["bm25 match", "historical match"]),
        },
    )


@pytest.mark.parametrize(
    "text",
    [
        "a <!-- b --> c <!-- d",
        "<!--> a --> b",
        "<!-- a <!-- b --> c --> d",
        "--> a <!-- b\nc --> d",
        "<!----> a <!---> b --> c",
        "no comment",
    ],
)
def test_comments_are_removed_as_before(text):
    from cli_agent_orchestrator.services.memory_card import _without_comments

    assert _without_comments(text) == re.sub(r"<!--.*?-->", "", text, flags=re.S)


def test_random_comments_are_removed_as_before():
    from cli_agent_orchestrator.services.memory_card import _without_comments

    rng = random.Random(SEED)
    for _ in range(3000):
        text = "".join(
            rng.choices(["<!--", "-->", "-", ">", "<!", "a", "\n"], k=rng.randint(0, 12))
        )
        assert _without_comments(text) == re.sub(r"<!--.*?-->", "", text, flags=re.S)


class _Work:
    """Counts the steps of every pattern and ``str.find``, so machine speed doesn't matter."""

    def __init__(self) -> None:
        self.steps = 0

    def add(self, steps: int) -> None:
        self.steps += steps


class _CountedPattern:
    """A compiled pattern that adds the steps of each use to ``work``."""

    def __init__(self, real: re.Pattern[str], work: _Work) -> None:
        self._real, self._work = real, work

    def __getattr__(self, name: str) -> Any:
        mode = {"split": "finditer", "sub": "finditer"}.get(name, name)

        def use(*args: Any, **kwargs: Any) -> Any:
            text, start = (args[1], 0) if name == "sub" else (*args, 0)[:2]
            self._work.add(count_steps(self._real, text[start:], mode, budget=10**7))
            return getattr(self._real, name)(*args, **kwargs)

        return use


class _CountedRe:
    """The ``re`` module for patterns that are written where they are used."""

    def __init__(self, work: _Work) -> None:
        self._work = work

    def __getattr__(self, name: str) -> Any:
        def use(pattern: str, *args: Any, flags: int = 0, **kwargs: Any) -> Any:
            counted = _CountedPattern(re.compile(pattern, flags), self._work)
            return getattr(counted, name)(*args, **kwargs)

        return use


def _steps(piece: str, size: int, memory_type: str) -> int:
    """The work of one card for a note of ``size`` characters."""
    from cli_agent_orchestrator.services import memory_card

    work = _Work()
    note = _note(memory_type=memory_type)
    note.content = CountingStr((piece * size)[:size], work)
    with pytest.MonkeyPatch.context() as patch:
        for name, value in list(vars(memory_card).items()):
            if isinstance(value, re.Pattern):
                patch.setattr(memory_card, name, _CountedPattern(value, work))
        patch.setattr(memory_card, "re", _CountedRe(work))
        memory_card.memory_cards([note], [False])
    return work.steps


def _growth(piece: str, memory_type: str) -> float:
    """How much more work a note of four times the size is: 4 if linear, 16 if quadratic."""
    small = _steps(piece, 500, memory_type)
    assert small >= 500  # every character was looked at, so the count is real
    return _steps(piece, 2000, memory_type) / small


@pytest.mark.parametrize("memory_type", ["feedback", "reference"])
@pytest.mark.parametrize(
    "piece",
    [
        "<!-- ",
        "<!-- a --> ",
        "# ",
        "- ",
        "* ",
        "*_",
        ". ",
        '."',
        "Rule: ",
        "fix (a ",
        "applies when: ",
    ]
    + ["1", "1. ", "2026-", "never ", "if a, ", "### Entry ", "a", "\n", "\u200b"],
)
def test_a_large_note_takes_no_longer_than_its_size(memory_type, piece):
    assert _growth(piece, memory_type) < 6


def test_the_growth_check_catches_a_quadratic_pattern(monkeypatch):
    from cli_agent_orchestrator.services import memory_card

    # Each "applies when" looks for an end that never comes.
    monkeypatch.setattr(memory_card, "_APPLIES", re.compile(r"applies when: .*end"))

    assert _growth("applies when: ", "feedback") > 10


LABELS = {"status", "kind", "open_with", "related", "whole"}


def test_random_lists_agree_with_the_full_reply():
    rng = random.Random(SEED)
    seen: set[str] = set()
    joined = 0
    for _ in range(3000):
        size = rng.choice([1, 2, 5, 10, 13])
        notes = [_random_note(rng, number) for number in range(size)]
        full = [recall_wire_dict(note, include_v2_fields=True) for note in notes]

        cards = _cards(notes, [rng.random() < 0.05 for _ in notes])

        assert len(cards) == size
        for rank, (card, wire) in enumerate(zip(cards, full)):
            seen |= set(card)
            assert (card["key"], card["scope"], card["type"]) == (
                wire["key"],
                wire["scope"],
                wire["memory_type"],
            )
            assert wire["edited_at"].startswith(card["date"])
            assert "content" not in card or card["content"] == wire["content"]
            text = _plain(wire["content"])
            for field in ("gist", "applies"):
                position = 0
                for word in card.get(field, "").replace("…", " ").split():
                    position = text.find(word, position)
                    assert position >= 0, (field, word)
                    position += len(word)
            for word in card.get("matched", []):
                assert word.lower() in text.lower()
                assert word.lower() not in f"{card['key']} {card.get('gist', '')}".lower()
            must_show = card["type"] == "feedback" or rank < 3
            if must_show and re.sub(r"<!--.*?-->", "", text, flags=re.S).strip():
                assert card.get("gist") or card.get("content")
            joined += "… " in card.get("gist", "")
            assert len(card.get("gist", "")) <= (160 if card["type"] == "feedback" else 120)
            assert len(card.get("applies", "")) <= 100
            assert "applies" not in card or card["type"] == "feedback"
            if "whole" in card:
                shown = re.findall(r"\w+", f"{card['gist']} {card.get('applies', '')}")
                bare = re.sub(
                    r"<!--.*?-->|(?m:^### Entry .*$|^\d{4}-\d\d-\d\d$)", "", text, flags=re.S
                )
                assert set(re.findall(r"\w+", bare)) <= set(shown) | {"Applies", "when"}
            assert set(card) <= {
                *("key", "scope", "type", "date", "gist", "applies", "matched", "content"),
                *LABELS,
            }
    assert joined > 100  # a topic, a gap and the advice
    # The lists reached every kind of card but ``kind``, which needs #1640.
    assert seen >= {"gist", "applies", "matched", "content", "whole", "status", "open_with"}
