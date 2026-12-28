"""Turn recalled notes into cards: one short summary per note, in the same order (#1329).

Pure text work: no file, database, settings or network access. The input is what recall
already returned to this caller, after every filter, so a card can only show text the
caller was given.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Sequence

from cli_agent_orchestrator.models.memory import Memory
from cli_agent_orchestrator.services.memory_service import MemoryService

#: Goes once into every reply with cards. Its size counts towards the target. It must not send
#: an agent to a note whose card has ``content``: ``memory_get`` may open another note there.
NEXT_STEP = (
    "Cards are summaries. Open a note with memory_get(key=<key>, scope=<scope>) "
    "before you rely on it, unless whole is true or the card has content. "
    'If a note doesn\'t answer, open the next card, or recall with detail="full".'
)

# Decided 2026-12-23, up from 2,048: about half of ten results are lessons, whose gists always stay.
TARGET_BYTES = 2_400
TARGET_RESULTS = 10
EXTRA_RESULT_BYTES = 110
TOP_RESULTS = 3

LESSON_GIST_CHARS = 160
GIST_CHARS = 120
APPLIES_CHARS = 100
TOPIC_CHARS = range(40, 61)  # a lesson's topic, if it must be cut to fit before the advice
MATCHED_WORDS = 3
MATCHED_CHARS = 24
# ``memory_get``: what ``max_chars`` is by default, and the most it accepts.
GET_DEFAULT_CHARS = 8_000
GET_MOST_CHARS = 100_000

_TIME = r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?"
# The compiler writes every entry of a note as ``### Entry <time>``.
_ENTRY = re.compile(rf"^#+ +Entry +({_TIME})", re.MULTILINE)
_HEADING = re.compile(r"#+(?: |$)")
# Lines that say nothing by themselves: rules, lone dates and entry headings.
_SILENT = re.compile(rf"(?:[-*_=] *){{3,}}|\W*(?:Entry +)?{_TIME}\W*")
_APPLIES = re.compile(r"\bapplies when: *", re.IGNORECASE)
# A dot ends a sentence unless a small letter follows ("e.g. this") or it numbers a list ("1.").
_SENTENCE_END = re.compile(r"(?<!\b\d)(?<!\b\d\d)[.!?][\"')\]]*(?= +[^\sa-z])|[。！？]")
# What a lesson tells the reader to do. English only: other lessons show how they start.
_LABEL = r"(?i)(?:^|(?<=[.!?*_-] )|(?<=[*_]))(?:%s)(?: \([^()]*\))?:[*_]* *(?=\S)"
_ADVICE = re.compile(_LABEL % "how to apply|what to do(?: instead)?|do this instead|rule")
_FIX = re.compile(_LABEL % "fix|workaround")
_ORDER = re.compile(
    r"(?i)(?:never|always|don't|do|use|run|ask|check|keep|prefer|avoid|only|before|first|make sure)\b"
)
_DUTY = re.compile(
    r"(?i)(?!(?:it|this|that|they|these|the user)\b)"
    r".*(?<!can )\b(?:never|always|must|should|don't|do not)\b"
)
# "When it leaks, open it", but not "When it leaks, the pump stops".
_CASE = re.compile(
    r"(?i:if|when|whenever|after|for|in)\b[^,]*, (?!(?:the|an?|it|this|that|they|there)\b|[A-Z`])"
)
_MARKS = re.compile(r" *(?:[-*>] +|\(?\d+[.)] +|[*_]+)*")
_TITLE = re.compile(r"(?i)^(?:lesson|pitfall|note)s?\b[^:.]{0,60}[:.] +")
_UNUSUAL = re.compile(r"[^\x20-\x7e]")
# Letters by category, but nothing to see.
_BLANK_LETTERS = "\u115f\u1160\u3164\uffa0"


def _visible(match: re.Match[str]) -> str:
    char = match[0]
    if char.isspace():
        return " "
    hidden = unicodedata.category(char) in ("Cc", "Cf", "Cs") or char in _BLANK_LETTERS
    return "" if hidden else char


def _clean(text: str) -> str:
    """One line without control or invisible characters."""
    return " ".join(_UNUSUAL.sub(_visible, text).split())


def _without_comments(text: str) -> str:
    """The text without ``<!-- -->`` comments. One that never ends is kept as text."""
    kept, at = [], 0
    while (start := text.find("<!--", at)) >= 0 and (end := text.find("-->", start + 4)) >= 0:
        kept.append(text[at:start])
        at = end + 3
    return "".join(kept) + text[at:]


def _lines(text: str) -> list[str]:
    lines = (_clean(line) for line in text.splitlines())
    return [line for line in lines if line and not _SILENT.fullmatch(line)]


def _prose(text: str) -> str:
    return " ".join(line for line in _lines(text) if not _HEADING.match(line))


def _sources(content: str) -> list[str]:
    """The texts a gist may come from: above the first entry, then the newest entry."""
    parts = _ENTRY.split(content)  # [above, time, entry, time, entry, ...]
    # Later in the note wins between equal times. ``00:00Z`` sorts after ``00:00:30Z`` as text.
    entries = list(zip(parts[1::2], parts[2::2]))[::-1]
    newest = max(entries, key=lambda entry: entry[0].rstrip("Z"))[1] if entries else ""
    return [text for text in (_prose(parts[0]), _prose(newest)) if text]


def _shorten(text: str, limit: int) -> str:
    """As many whole sentences as fit, or else the first one cut at a word."""
    if len(text) <= limit:
        return text
    ends = [match.end() for match in _SENTENCE_END.finditer(text) if match.end() <= limit]
    if ends:
        return text[: ends[-1]]
    head = text[: limit - 1]
    if text[limit - 1] != " " and " " in head:
        head = head.rsplit(" ", 1)[0]
    return head.rstrip() + "…"


def _advice_at(text: str, sentences: Sequence[tuple[int, str]]) -> int:
    """Where a lesson starts to say what to do: 0 if at once, or if no words show it."""
    first = sentences[0][1]
    order, duty, case = _ORDER.match, _DUTY.match, _CASE.match
    if not order(first) and (label := _ADVICE.search(text)):
        return label.end()
    if order(first) or duty(first) or case(first):
        return 0
    if label := _FIX.search(text):
        return label.end()
    return next((at for says in (order, duty, case) for at, line in sentences if says(line)), 0)


def _lesson_gist(source: str) -> str:
    """The advice of a lesson, after its topic if there is room. A gap shows as ``…``."""
    text = _TITLE.sub("", source)
    ends = [0, *(match.end() for match in _SENTENCE_END.finditer(text)), len(text)]
    starts = [match.end() for end in ends[:-1] if (match := _MARKS.match(text, end))]
    sentences = [(at, text[at:end]) for at, end in zip(starts, ends[1:]) if at < end]
    at = _advice_at(text, sentences) if sentences else 0
    if not at:
        return _shorten(source, LESSON_GIST_CHARS)
    advice = _MARKS.sub("", text[at:], count=1)
    end = _SENTENCE_END.search(advice)
    room = LESSON_GIST_CHARS - (end.end() if end else len(advice)) - len(" … ")
    topic, after = sentences[0][1], sentences[0][0] + len(sentences[0][1])
    if after > at or room < min(len(topic), TOPIC_CHARS[0]):
        topic = ""
    elif len(topic) > room:
        topic = _shorten(topic, min(room, TOPIC_CHARS[-1])) + " "
    else:
        topic += " … " if re.search(r"\w", text[after:at]) else " "
    return topic + _shorten(advice, LESSON_GIST_CHARS - len(topic))


def _split_applies(source: str) -> tuple[str, str]:
    """``(conclusion, trigger)`` of a lesson. The trigger is empty if it names none."""
    match = _APPLIES.search(source)
    if match is None:
        return source, ""
    end = _SENTENCE_END.search(source, match.end())
    cut = end.end() if end else len(source)
    conclusion = source[: match.start()].strip() or source[cut:].strip()
    # A lesson that is nothing but its trigger keeps that as its gist.
    return (conclusion, source[match.end() : cut].strip()) if conclusion else (source, "")


def _summary(memory: Memory) -> dict[str, Any]:
    """The ``gist`` and, where they apply, ``applies`` and ``whole``."""
    content = _without_comments(memory.content)
    # A note that is all headings shows the first one.
    first_line = (_lines(content) or [_clean(content)])[0].lstrip("# ")
    sources = _sources(content) or [first_line]
    text, trigger, lesson = sources[0], "", memory.memory_type == "feedback"
    if lesson:
        text, trigger = _split_applies(sources[0])
        if not trigger:
            trigger = _split_applies(sources[-1])[1]
    if not text:
        return {}
    gist = _lesson_gist(text) if lesson else _shorten(text, GIST_CHARS)
    applies = _shorten(trigger, APPLIES_CHARS)
    summary: dict[str, Any] = {"gist": gist}
    if applies:
        summary["applies"] = applies
    # Whole means that every word of the note is on the card. Without ``match`` the note
    # was recalled without its entry count, so there may be more.
    everything = " ".join(_lines(content))
    if applies:
        everything = _APPLIES.sub("", everything, count=1)
    if (
        sorted(everything.split()) == sorted(f"{gist} {applies}".split())
        and memory.match is not None
        and memory.earlier_entries == 0
        and not memory.content_truncated
    ):
        summary["whole"] = True
    return summary


def _open_with(memory: Memory) -> str:
    """The extra ``memory_get`` arguments without which it would leave text out."""
    history = (memory.match or {}).get("rank_reason") == "historical match"
    arguments = ["include_history=true"] if history else []
    if len(memory.content) > GET_DEFAULT_CHARS:
        # History starts with the latest entry, which would use up its own length alone.
        most = GET_MOST_CHARS if history else min(len(memory.content), GET_MOST_CHARS)
        arguments.append(f"max_chars={most}")
    return ", ".join(arguments)


def _card(memory: Memory, summary: dict[str, Any]) -> dict[str, Any]:
    card: dict[str, Any] = {
        "key": memory.key,
        "scope": memory.scope,
        "type": memory.memory_type,
        "date": (memory.edited_at or memory.updated_at).strftime("%Y-%m-%d"),
        **summary,
    }
    visible = f"{memory.key} {summary.get('gist', '')}".lower()
    terms = [_clean(term) for term in (memory.match or {}).get("terms", [])]
    hidden = [term[:MATCHED_CHARS] for term in terms if term and term.lower() not in visible]
    status = memory.lifecycle_status or memory.status
    extras = {
        "matched": hidden[:MATCHED_WORDS],
        "status": status if status != "active" else None,
        "kind": getattr(memory, "kind", None),
        "related": memory.is_related,
        "open_with": _open_with(memory),
    }
    if "content" in summary:  # all of it is here, and memory_get would open another note
        del extras["matched"], extras["open_with"]
    return {**card, **{name: value for name, value in extras.items() if value}}


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _opens_another(memory: Memory, memories: Sequence[Memory]) -> bool:
    """Whether ``memory_get`` may open another note, or none, for this note's key.

    It takes the newest note with a key. It tries a vault note's key as it is, but it cleans
    the key of a native note first.
    """
    try:
        cleaned = MemoryService._sanitize_key(memory.key)
    except ValueError:  # nothing is left of it
        return True
    return (cleaned != memory.key and memory.source_kind != "vault") or any(
        (other.key, other.scope) == (memory.key, memory.scope)
        and other.file_path != memory.file_path
        and other.updated_at >= memory.updated_at
        for other in memories
    )


def memory_cards(memories: Sequence[Memory]) -> list[dict[str, Any]]:
    """One card per note, in the given order. No note is ever left out.

    Recall the notes with ``include_v2_fields=True``: the entry count, the match and the
    edit date come from there. The target covers the whole reply, ``NEXT_STEP`` included.
    Lessons and the first ``TOP_RESULTS`` notes get their gist even past it. The other
    gists follow in rank order until the next one does not fit.
    """
    cards: list[dict[str, Any]] = []
    waiting: list[tuple[int, dict[str, Any]]] = []
    for rank, memory in enumerate(memories):
        if _opens_another(memory, memories):
            summary: dict[str, Any] = {"content": memory.content}
        else:
            summary = _summary(memory)
            if rank >= TOP_RESULTS and memory.memory_type != "feedback":
                waiting.append((rank, _card(memory, summary)))
                summary = {}
        cards.append(_card(memory, summary))
    extra = max(0, len(memories) - TARGET_RESULTS) * EXTRA_RESULT_BYTES
    size = _size({"success": True, "cards": cards, "next": NEXT_STEP})
    for rank, card in waiting:
        size += _size(card) - _size(cards[rank])
        if size > TARGET_BYTES + extra:
            break
        cards[rank] = card
    return cards
