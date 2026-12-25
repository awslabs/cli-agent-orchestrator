"""Read-only memory doctor checks (#1329, the diagnose step of P18).

Every check here only reads. Topic files, ``index.md`` files and the audit log
are opened for reading; the SQLite database is opened through a ``mode=ro`` URI,
so SQLite itself refuses any write. Nothing in this module creates, changes or
deletes a file under the memory home or next to the database. The one write the
doctor performs, the family labelling sample, happens in the CLI to a path the
operator names, and that path is refused when it is inside the memory home or
the database folder.

The checks:

- ``state``: notes that look like working state rather than lasting knowledge.
- ``families``: candidate pairs of notes about the same thing.
- ``expiry``: notes the expiry sweep will never reach, or has not reached yet.
- ``recall``: recall cost and repeats from the audit log, and save counts from
  the topic files and the database.
- ``usage``: notes handed out (briefed) vs returned (access counters) vs opened
  (usage receipts).
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from cli_agent_orchestrator.clients.schema_migrations import SchemaError
from cli_agent_orchestrator.services.memory_format import TOPIC_HEADER_RE, parse_index_entry
from cli_agent_orchestrator.services.memory_injection_v2 import STATE_TAGS

CHECK_NAMES: tuple[str, ...] = ("state", "families", "expiry", "recall", "usage")

# Defaults. The reasons are in the CLI help and docs/memory.md.
DEFAULT_STATE_WORDS: tuple[str, ...] = (
    "resume",
    "handoff",
    "status",
    "pending",
    "progress",
    "plan",
    "queue",
    "dispatched",
    "overnight",
    "final",
)
DEFAULT_FAMILY_THRESHOLD = 0.4
DEFAULT_FAMILY_LINES = 5
DEFAULT_KEY_PREFIX_TOKENS = 3
DEFAULT_SAMPLE_SIZE = 30
DEFAULT_SAMPLE_SEED = 0
FAMILY_THRESHOLD_LADDER: tuple[float, ...] = (0.2, 0.3, 0.4, 0.5, 0.6, 0.8)

NOT_MEASURABLE_AUDIT = "not measurable from the audit log"
NOT_MEASURABLE_YET = "not measurable yet"
NEEDS_LABELS = "needs labels"
UNKNOWN = "unknown"

# Audit-log field names that carry a recall's result size, its session and its
# query or key. CAO itself writes none of them today; an older or newer writer
# may, so the doctor measures whatever is present and says so when nothing is.
_SIZE_FIELDS: tuple[str, ...] = ("result_bytes", "bytes")
_SESSION_FIELDS: tuple[str, ...] = ("session_id", "session", "terminal_id")
_QUERY_FIELDS: tuple[str, ...] = ("query", "key", "keys")

_AUDIT_LINE_RE = re.compile(r"^- (?P<ts>\S+) \[(?P<event>[^\]]+)\](?P<rest>.*)$")
_AUDIT_FIELD_RE = re.compile(r"(?P<name>[a-z_][a-z0-9_]*)=(?P<value>(?:\\=|[^\s])*)")
_WORD_RE = re.compile(r"[a-z0-9]+")
_INDEX_SCOPES = ("global", "project", "session", "agent", "federated")

# Function words carry no topic. A short, generic English list keeps them from
# making unrelated notes look alike.
_STOPWORDS = frozenset(
    "a an and are as at be but by can do for from has have if in into is it its no not of "
    "on or so than that the then there these this to was we were what when which will with "
    "you your".split()
)


@dataclass
class Note:
    """One topic file, with the database row that matches it, if any."""

    key: str
    scope: str
    scope_id: Optional[str]
    memory_type: str
    path: Path
    title: str
    first_lines: list[str]
    dated_entries: list[datetime]
    header_tags: str = ""
    db: Optional[dict[str, Any]] = None
    text_tokens: frozenset[str] = field(default_factory=frozenset)
    # The topic file could not be read: it has no title, lines or dates to report.
    unreadable: bool = False

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.scope, self.scope_id or "", self.key)

    @property
    def group(self) -> tuple[str, str]:
        return (self.scope, self.scope_id or "")

    @property
    def tags(self) -> set[str]:
        """The note's tags as recall sees them: the database row's, else the topic header's."""
        raw = str(self.db.get("tags") or "") if self.db else self.header_tags
        return {part.strip().lower() for part in raw.split(",")}

    @property
    def newest(self) -> Optional[datetime]:
        if self.dated_entries:
            return max(self.dated_entries)
        created = _parse_db_time(self.db.get("created_at")) if self.db else None
        return created


@dataclass
class Options:
    state_words: tuple[str, ...] = DEFAULT_STATE_WORDS
    family_threshold: float = DEFAULT_FAMILY_THRESHOLD
    family_lines: int = DEFAULT_FAMILY_LINES
    key_prefix_tokens: int = DEFAULT_KEY_PREFIX_TOKENS
    sample_size: int = DEFAULT_SAMPLE_SIZE
    sample_seed: int = DEFAULT_SAMPLE_SEED
    labels: Optional[Path] = None


@dataclass
class Store:
    """Everything the checks read, loaded once."""

    base_dir: Path
    db_path: Path
    now: datetime
    notes: list[Note]
    db_status: str
    db_rows: list[dict[str, Any]]
    # None when the edges could not be read (no database, or a failed read).
    relationships: Optional[list[dict[str, Any]]]
    briefing_records: Optional[list[tuple[str, str]]]
    write_events: Optional[dict[str, int]]
    # Usage receipts of opened notes, grouped by note and origin, those of recalls, one row
    # each, and the receipts lost. None when the tables could not be read.
    opened_rows: Optional[list[dict[str, Any]]]
    served_rows: Optional[list[dict[str, Any]]]
    receipts_lost: int


class DoctorInputError(ValueError):
    """An operator-supplied input (labels file) cannot be read."""


# =============================================================================
# Loading (read-only)
# =============================================================================


def _parse_db_time(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tokens(text: str) -> list[str]:
    return [t for t in _WORD_RE.findall(text.lower()) if len(t) > 1 and t not in _STOPWORDS]


def _topic_files(base_dir: Path) -> Iterator[tuple[str, Path]]:
    """Yield ``(container, path)`` for every topic file under ``<container>/wiki``."""
    if not base_dir.is_dir():
        return
    for container in sorted(base_dir.iterdir()):
        if container.name.startswith(".") or container.name == "logs" or not container.is_dir():
            continue
        wiki = container / "wiki"
        if not wiki.is_dir():
            continue
        for path in sorted(wiki.rglob("*.md")):
            if path.name == "index.md" or path.is_symlink() or not path.is_file():
                continue
            yield container.name, path


def _identity_from_path(container: str, wiki: Path, path: Path) -> tuple[str, Optional[str]]:
    parts = path.relative_to(wiki).parts
    scope = parts[0] if len(parts) > 1 and parts[0] in _INDEX_SCOPES else "global"
    if scope in ("session", "agent") and len(parts) >= 3:
        return scope, parts[1]
    if scope == "project":
        return scope, container
    return scope, None


def _parse_stamp(stamp: str) -> Optional[datetime]:
    for layout in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%MZ"):
        try:
            return datetime.strptime(stamp, layout).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _entry_times(text: str, lenient: bool) -> list[datetime]:
    """Entry timestamps exactly as the recall parser finds them.

    The patterns are the memory service's own, so the doctor follows its rule: a
    compiled topic splits on canonical ``## <ISO>`` headings, any other topic on the
    legacy ``## <ISO>`` match; when that finds none and ``memory.parser.lenient`` is
    on, a heading of level 2 or deeper that starts with a minute- or
    second-precision timestamp counts. A heading whose time comes later, such as
    ``## Status (<ISO>)``, is body text, not an entry (#1859).
    """
    from cli_agent_orchestrator.services import memory_service as service

    preamble = text.split("\n## ", 1)[0].splitlines()
    compiled = any(service._COMPILED_MARKER_RE.fullmatch(line) for line in preamble)
    pattern = (
        service._CANONICAL_ENTRY_HEADING_RE if compiled else service._LEGACY_ENTRY_TIMESTAMP_RE
    )
    stamps = [m.group(1) for m in pattern.finditer(text)]
    if not stamps and not compiled and lenient:
        stamps = [m.group("timestamp") for m in service._LENIENT_ENTRY_HEADING_RE.finditer(text)]
    return [t for t in (_parse_stamp(s) for s in stamps) if t is not None]


def _read_note(container: str, path: Path, family_lines: int, lenient: bool) -> Note:
    wiki = path.parents[0]
    while wiki.name != "wiki":
        wiki = wiki.parent
    unreadable = False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
        unreadable = True
    scope, scope_id = _identity_from_path(container, wiki, path)
    memory_type = "project"
    header_tags = ""
    lines = text.splitlines()
    for line in lines[:5]:
        header = TOPIC_HEADER_RE.fullmatch(line)
        if header:
            scope = header.group("scope").strip() or scope
            memory_type = header.group("type").strip() or memory_type
            header_tags = header.group("tags")
            break
    title = ""
    body: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("<!--"):
            continue
        if stripped.startswith("# ") and not title and not body:
            title = stripped[2:].strip()
            continue
        if stripped.startswith("#"):
            continue
        body.append(stripped)
        if len(body) >= family_lines:
            break
    dated = _entry_times(text, lenient)
    note = Note(
        key=path.stem,
        scope=scope,
        scope_id=scope_id,
        memory_type=memory_type,
        path=path,
        title=title,
        first_lines=body,
        dated_entries=dated,
        header_tags=header_tags,
        unreadable=unreadable,
    )
    # CAO writes a new topic's title as ``# <key>``: such a title is the key, not text.
    text_title = "" if title == note.key else title
    note.text_tokens = frozenset(_tokens(" ".join([text_title, *body])))
    return note


def _connect_read_only(db_path: Path) -> sqlite3.Connection:
    from cli_agent_orchestrator.clients.schema_migrations import connect_checked

    connection = connect_checked(db_path, mode="ro")
    connection.row_factory = sqlite3.Row
    return connection


def _query(connection: sqlite3.Connection, sql: str) -> Optional[list[sqlite3.Row]]:
    try:
        return list(connection.execute(sql))
    except sqlite3.Error:
        return None


def load_store(base_dir: Path, db_path: Path, options: Options, now: datetime) -> Store:
    from cli_agent_orchestrator.services.settings_service import is_memory_parser_lenient

    lenient = is_memory_parser_lenient()
    notes = [_read_note(c, p, options.family_lines, lenient) for c, p in _topic_files(base_dir)]
    db_rows: list[dict[str, Any]] = []
    relationships: Optional[list[dict[str, Any]]] = None
    briefing: Optional[list[tuple[str, str]]] = None
    write_events: Optional[dict[str, int]] = None
    opened_rows: Optional[list[dict[str, Any]]] = None
    served_rows: Optional[list[dict[str, Any]]] = None
    receipts_lost = 0
    if not db_path.is_file():
        db_status = "missing"
    else:
        try:
            connection = _connect_read_only(db_path)
        except (sqlite3.Error, SchemaError):
            # A read-only diagnostic: a database this process may not use is reported,
            # not raised (a newer schema reads as unreadable here).
            db_status = "unreadable"
        else:
            try:
                # Vault rows have no topic file under the memory home; count native rows only.
                rows = _query(
                    connection, "select * from memory_metadata where source_kind = 'native'"
                )
                db_status = "ok" if rows is not None else "unreadable"
                db_rows = [dict(r) for r in rows or []]
                edge_rows = _query(
                    connection,
                    "select scope, scope_id, source_key, target_key, type, status "
                    "from memory_relationships",
                )
                if edge_rows is not None:
                    relationships = [dict(r) for r in edge_rows]
                brief_rows = _query(
                    connection, "select terminal_id, record_json from memory_briefing_records"
                )
                if brief_rows is not None:
                    briefing = [(r["terminal_id"], r["record_json"]) for r in brief_rows]
                event_rows = _query(
                    connection, "select op, count(*) as n from memory_write_events group by op"
                )
                if event_rows is not None:
                    write_events = {str(r["op"]): int(r["n"]) for r in event_rows}
                usage_rows = _query(
                    connection,
                    "select e.origin, n.key, n.scope, n.scope_id, n.source_kind, "
                    "count(*) as n, min(e.created_at) as first from memory_usage_events e "
                    "join memory_usage_notes n on n.event_id = e.id where e.kind = 'opened' "
                    "group by e.origin, n.key, n.scope, n.scope_id, n.source_kind",
                )
                if usage_rows is not None:
                    opened_rows = [dict(r) for r in usage_rows]
                recall_rows = _query(
                    connection,
                    "select origin, terminal_id, query_mark, result_count, result_bytes, "
                    "created_at from memory_usage_events where kind = 'recall_served'",
                )
                if recall_rows is not None:
                    served_rows = [dict(r) for r in recall_rows]
                lost_rows = _query(
                    connection,
                    "select sum(result_count) as n from memory_usage_events where kind = 'gap'",
                )
                if lost_rows:
                    receipts_lost = int(lost_rows[0]["n"] or 0)
            finally:
                connection.close()
    by_identity = {
        (str(r.get("scope")), str(r.get("scope_id") or ""), str(r.get("key"))): r for r in db_rows
    }
    for note in notes:
        note.db = by_identity.get(note.identity)
    return Store(
        base_dir=base_dir,
        db_path=db_path,
        now=now,
        notes=notes,
        db_status=db_status,
        db_rows=db_rows,
        relationships=relationships,
        briefing_records=briefing,
        write_events=write_events,
        opened_rows=opened_rows,
        served_rows=served_rows,
        receipts_lost=receipts_lost,
    )


# =============================================================================
# Families (used by the state check too)
# =============================================================================


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter) if inter else 0.0


def _shared_prefix(a: str, b: str) -> int:
    shared = 0
    for left, right in zip(a.split("-"), b.split("-")):
        if left != right:
            break
        shared += 1
    return shared


@dataclass
class Pair:
    a: Note
    b: Note
    text_score: float
    key_prefix: int

    @property
    def pair_id(self) -> str:
        raw = "\x1f".join([self.a.scope, self.a.scope_id or "", self.a.key, self.b.key])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def signals(self, threshold: float, prefix_tokens: int) -> list[str]:
        out = []
        if self.text_score >= threshold:
            out.append("text")
        if self.key_prefix >= prefix_tokens:
            out.append("key_prefix")
        return out


def _group_candidates(
    members: list[Note], floor: float, prefix_tokens: int
) -> Iterator[tuple[int, int]]:
    """Index pairs ``(i, j)``, ``i < j``, of the members that can make a family pair.

    The order is the order of ``combinations(members, 2)``. Every pair left out
    scores below ``floor`` and shares fewer than ``prefix_tokens`` leading key
    tokens, so scoring it could only drop it.

    Text uses prefix filtering. Two word sets with a Jaccard score of at least
    ``floor`` share at least ``floor * len(set)`` words, so with every set in
    one order (rarest word first) they share a word among each set's first
    ``len(set) - floor * len(set) + 1`` words. The order must be the same for
    every note, or two sets can miss the word they share. Only those words are
    indexed, so for notes of at least ``2 / floor`` words (10 when ``floor`` is
    0.2) a word that most notes hold rarely makes a candidate (shorter notes
    index every word). Rounding ``floor * len(set)`` down keeps the prefix long
    enough.

    The pairs come one row ``i`` at a time, so the extra memory is the word
    index and one row, not every candidate pair.
    """
    if floor <= 0 or prefix_tokens <= 0:
        return combinations(range(len(members)), 2)  # every pair qualifies
    return _candidate_rows(members, floor, prefix_tokens)


def _candidate_rows(
    members: list[Note], floor: float, prefix_tokens: int
) -> Iterator[tuple[int, int]]:
    frequency = Counter(token for note in members for token in note.text_tokens)
    prefixes: list[list[str]] = []
    postings: dict[str, list[int]] = defaultdict(list)
    for index, note in enumerate(members):
        ordered = sorted(note.text_tokens, key=lambda token: (frequency[token], token))
        shared = max(1, math.floor(floor * len(ordered)))
        prefix = ordered[: len(ordered) - shared + 1]
        prefixes.append(prefix)
        for token in prefix:
            postings[token].append(index)
    buckets: dict[tuple[str, ...], list[int]] = defaultdict(list)
    bucket_of: list[list[int]] = []
    for index, note in enumerate(members):
        parts = note.key.split("-")
        bucket = buckets[tuple(parts[:prefix_tokens])] if len(parts) >= prefix_tokens else []
        bucket.append(index)
        bucket_of.append(bucket)
    # Every postings list and bucket holds indexes in ascending order.
    for index, prefix in enumerate(prefixes):
        later: set[int] = set()
        for token in prefix:
            listed = postings[token]
            later.update(listed[bisect.bisect_right(listed, index) :])
        bucket = bucket_of[index]
        later.update(bucket[bisect.bisect_right(bucket, index) :])
        for other in sorted(later):
            yield index, other


def candidate_pairs(notes: list[Note], options: Options) -> list[Pair]:
    """Pairs in one scope that share text (title and first lines) or a key prefix.

    Text is compared on word sets; the key is a second, separate signal and
    never feeds the text score, so a title that only repeats the key (the
    ``# <key>`` title CAO writes) is left out. Pairs never cross scopes,
    because a family link (a ``supersedes`` edge) cannot cross scopes either.
    Only pairs that can qualify are scored (``_group_candidates``).
    """
    floor = min(min(FAMILY_THRESHOLD_LADDER), options.family_threshold)
    groups: dict[tuple[str, str], list[Note]] = defaultdict(list)
    for note in notes:
        groups[note.group].append(note)
    pairs: list[Pair] = []
    for members in groups.values():
        members.sort(key=lambda n: n.key)
        for i, j in _group_candidates(members, floor, options.key_prefix_tokens):
            a, b = members[i], members[j]
            score = _jaccard(a.text_tokens, b.text_tokens)
            prefix = _shared_prefix(a.key, b.key)
            if score >= floor or prefix >= options.key_prefix_tokens:
                pairs.append(Pair(a, b, score, prefix))
    pairs.sort(key=lambda p: (-p.text_score, p.a.scope, p.a.scope_id or "", p.a.key, p.b.key))
    return pairs


def _family_pairs(pairs: list[Pair], options: Options) -> list[Pair]:
    return [p for p in pairs if p.signals(options.family_threshold, options.key_prefix_tokens)]


_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")
_CELL_QUOTE = "'"
# Sample columns that ``--labels`` matches against the notes. They are quoted
# like the text cells (a key or scope id may start with '-'), so the reader
# takes the quote off them again.
_IDENTITY_FIELDS: tuple[str, ...] = ("scope", "scope_id", "key_a", "key_b")


def _csv_cell(text: str) -> str:
    """Text as a CSV cell a spreadsheet shows as text: a leading quote stops a formula.

    A text that starts with a quote of its own gets one more, so that
    ``_csv_uncell`` can take off exactly the quote added here.
    """
    return _CELL_QUOTE + text if text.startswith((*_FORMULA_STARTS, _CELL_QUOTE)) else text


def _csv_uncell(cell: str) -> str:
    """The inverse of ``_csv_cell``: drop the one quote it added and nothing else.

    A cell saved without that quote (a spreadsheet may drop it) is kept as it is.
    """
    if cell.startswith(_CELL_QUOTE) and cell[1:].startswith((*_FORMULA_STARTS, _CELL_QUOTE)):
        return cell[1:]
    return cell


def _sample_rows(pairs: list[Pair], options: Options) -> list[dict[str, str]]:
    """Text pairs first, then key-prefix pairs to fill the sample.

    Key-prefix pairs far outnumber text pairs in a real store, and the
    strong-match gate is about text matches, so the labels must cover them.
    """
    family = sorted(_family_pairs(pairs, options), key=lambda p: p.pair_id)
    text: list[Pair] = []
    rest: list[Pair] = []
    for pair in family:
        signals = pair.signals(options.family_threshold, options.key_prefix_tokens)
        (text if "text" in signals else rest).append(pair)
    rng = random.Random(options.sample_seed)
    if len(text) > options.sample_size:
        text = rng.sample(text, options.sample_size)
    chosen = text + rng.sample(rest, min(options.sample_size - len(text), len(rest)))
    rows = []
    for pair in chosen:
        rows.append(
            {
                "pair_id": pair.pair_id,
                "scope": _csv_cell(pair.a.scope),
                "scope_id": _csv_cell(pair.a.scope_id or ""),
                "key_a": _csv_cell(pair.a.key),
                "key_b": _csv_cell(pair.b.key),
                "signal": "+".join(
                    pair.signals(options.family_threshold, options.key_prefix_tokens)
                ),
                "text_score": f"{pair.text_score:.3f}",
                "key_prefix_tokens": str(pair.key_prefix),
                "title_a": _csv_cell(pair.a.title[:200]),
                "title_b": _csv_cell(pair.b.title[:200]),
                "lines_a": _csv_cell(" / ".join(pair.a.first_lines)[:300]),
                "lines_b": _csv_cell(" / ".join(pair.b.first_lines)[:300]),
                "label": "",
            }
        )
    return rows


SAMPLE_FIELDS: tuple[str, ...] = (
    "pair_id",
    "scope",
    "scope_id",
    "key_a",
    "key_b",
    "signal",
    "text_score",
    "key_prefix_tokens",
    "title_a",
    "title_b",
    "lines_a",
    "lines_b",
    "label",
)


def write_sample(path: Path, rows: list[dict[str, str]]) -> None:
    """Write the labelling sample. The caller has already checked the path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # The rows hold note excerpts: owner-only, like CAO's other private files.
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(SAMPLE_FIELDS))
        writer.writeheader()
        writer.writerows(rows)


def _read_labels(path: Path) -> list[dict[str, str]]:
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise DoctorInputError(f"cannot read labels file {path}: {exc}") from exc
    if rows and not {"key_a", "key_b", "label"} <= set(rows[0]):
        raise DoctorInputError("labels file needs key_a, key_b and label columns")
    for row in rows:
        for name in _IDENTITY_FIELDS:
            if row.get(name) is not None:
                row[name] = _csv_uncell(row[name])
    return rows


def _false_match_rate(store: Store, options: Options) -> Any:
    if options.labels is None:
        return NEEDS_LABELS
    rows = _read_labels(options.labels)
    present = {note.identity for note in store.notes}
    tally: dict[str, Counter[str]] = {"text": Counter(), "key_prefix": Counter()}
    stale = unlabelled = labelled = 0
    for row in rows:
        label = (row.get("label") or "").strip().lower()
        if label not in ("same", "different"):
            unlabelled += 1
            continue
        scope = row.get("scope") or "global"
        scope_id = row.get("scope_id") or ""
        if (scope, scope_id, row["key_a"]) not in present or (
            scope,
            scope_id,
            row["key_b"],
        ) not in present:
            stale += 1
            continue
        labelled += 1
        for signal in (row.get("signal") or "").split("+"):
            if signal in tally:
                tally[signal][label] += 1

    def rate(counter: Counter[str]) -> dict[str, Any]:
        total = counter["same"] + counter["different"]
        return {
            "labelled": total,
            "same": counter["same"],
            "different": counter["different"],
            "rate": (counter["different"] / total) if total else None,
        }

    return {
        "labelled": labelled,
        "unlabelled": unlabelled,
        "stale_labels": stale,
        "text": rate(tally["text"]),
        "key_prefix": rate(tally["key_prefix"]),
    }


def check_families(store: Store, options: Options, pairs: list[Pair]) -> dict[str, Any]:
    ladder = sorted(set(FAMILY_THRESHOLD_LADDER) | {options.family_threshold})
    by_threshold = {f"{t:g}": sum(1 for p in pairs if p.text_score >= t) for t in ladder}
    family = _family_pairs(pairs, options)
    text = [p for p in family if p.text_score >= options.family_threshold]
    key = [p for p in family if p.key_prefix >= options.key_prefix_tokens]
    both = [p for p in text if p.key_prefix >= options.key_prefix_tokens]
    return {
        "threshold": options.family_threshold,
        "lines": options.family_lines,
        "key_prefix_tokens": options.key_prefix_tokens,
        "notes_compared": len(store.notes),
        "text_pairs_by_threshold": by_threshold,
        "text_pairs": len(text),
        "key_prefix_pairs": len(key),
        "both_signals": len(both),
        "false_match_rate": _false_match_rate(store, options),
        "sample": None,
        "pairs": [
            {
                "pair_id": p.pair_id,
                "scope": p.a.scope,
                "scope_id": p.a.scope_id,
                "keys": [p.a.key, p.b.key],
                "text_score": round(p.text_score, 3),
                "key_prefix_tokens": p.key_prefix,
                "signals": p.signals(options.family_threshold, options.key_prefix_tokens),
            }
            for p in family
        ],
    }


# =============================================================================
# Check 1: state notes
# =============================================================================


def _state_match(note: Note, words: tuple[str, ...]) -> tuple[Optional[str], list[str]]:
    # The state tags are the injection rule's own, so the doctor cannot drift from it.
    tagged = sorted(note.tags & STATE_TAGS)
    if tagged:
        return ("tag", tagged)
    key_tokens = set(note.key.split("-"))
    title_tokens = set(_WORD_RE.findall(note.title.lower()))
    matched = [w for w in words if w in key_tokens or w in title_tokens]
    return ("word_rule", matched) if matched else (None, [])


def check_state(store: Store, options: Options, pairs: list[Pair]) -> dict[str, Any]:
    by_identity = {n.identity: n for n in store.notes}
    relatives: dict[tuple[str, str, str], set[tuple[str, str, str]]] = defaultdict(set)
    for pair in _family_pairs(pairs, options):
        relatives[pair.a.identity].add(pair.b.identity)
        relatives[pair.b.identity].add(pair.a.identity)
    superseded_by: dict[tuple[str, str, str], set[tuple[str, str, str]]] = defaultdict(set)
    edges_read = store.relationships is not None
    for edge in store.relationships or []:
        if edge.get("type") != "supersedes" or edge.get("status") != "active":
            continue
        scope, scope_id = str(edge.get("scope")), str(edge.get("scope_id") or "")
        superseded_by[(scope, scope_id, str(edge.get("target_key")))].add(
            (scope, scope_id, str(edge.get("source_key")))
        )
    notes_out = []
    by_type: Counter[str] = Counter()
    by_source: Counter[str] = Counter({"tag": 0, "word_rule": 0})
    for note in sorted(store.notes, key=lambda n: (n.scope, n.scope_id or "", n.key)):
        source, matched = _state_match(note, options.state_words)
        if source is None:
            continue
        newest = note.newest
        newer = sorted(k[2] for k in superseded_by.get(note.identity, set()) if k in by_identity)
        # A family pair where either note has no date cannot say which is newer.
        incomparable = False
        for other_id in relatives.get(note.identity, set()):
            other_newest = by_identity[other_id].newest
            if newest is None or other_newest is None:
                incomparable = True
            elif other_newest > newest:
                newer.append(other_id[2])
        newer = sorted(set(newer))
        last_read = _parse_db_time(note.db.get("last_accessed_at")) if note.db else None
        notes_out.append(
            {
                "key": note.key,
                "scope": note.scope,
                "scope_id": note.scope_id,
                "type": note.memory_type,
                "source": source,
                "matched": matched,
                "age_days": (store.now - newest).days if newest is not None else None,
                "last_read": _iso(last_read),
                "access_count": int(note.db.get("access_count") or 0) if note.db else None,
                # Unknown (None) when nothing says newer and either the edges were not
                # read or a family pair has no date to compare.
                "newer_in_family": (
                    True if newer else (None if incomparable or not edges_read else False)
                ),
                "newer_keys": newer[:5],
            }
        )
        by_type[note.memory_type] += 1
        by_source[source] += 1
    return {
        "dry_run": True,
        "words": list(options.state_words),
        "candidates": len(notes_out),
        "by_source": dict(by_source),
        "by_type": dict(sorted(by_type.items())),
        "with_newer_in_family": sum(1 for n in notes_out if n["newer_in_family"] is True),
        "newer_in_family_unknown": sum(1 for n in notes_out if n["newer_in_family"] is None),
        "never_read": sum(1 for n in notes_out if n["access_count"] == 0),
        "notes": notes_out,
    }


# =============================================================================
# Check 3: notes that never expire by accident
# =============================================================================


def check_expiry(store: Store) -> dict[str, Any]:
    # Read the rule from the expiry code itself so the doctor cannot drift from it.
    from cli_agent_orchestrator.services import cleanup_service

    retention = dict(cleanup_service.SCOPE_RETENTION_DAYS)
    permanent = sorted(cleanup_service.PERMANENT_MEMORY_TYPES)
    overdue: dict[str, int] = {scope: 0 for scope, days in retention.items() if days is not None}
    overdue_notes: list[dict[str, Any]] = []
    unparsable: list[dict[str, Any]] = []
    not_parsed = 0
    indexed: set[tuple[str, str, str]] = set()
    base = store.base_dir
    index_paths = sorted(base.glob("*/wiki/index.md")) if base.is_dir() else []
    for index_path in index_paths:
        container = index_path.parent.parent.name
        container_id = "" if container in ("global", "federated") else container
        try:
            content = index_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        current: Optional[str] = None
        for line in content.splitlines():
            if line.startswith("## "):
                # As the sweep does: a heading that names no scope leaves the
                # entries below it under the previous scope.
                section = line[3:].strip()
                if section in _INDEX_SCOPES:
                    current = section
                continue
            if current is None or not line.startswith("- ["):
                continue
            match = parse_index_entry(line)
            if match is None:
                not_parsed += 1
                continue
            parts = match.group("path").split("/")
            scope_id = parts[1] if len(parts) >= 3 and parts[0] in ("session", "agent") else None
            effective = scope_id or container_id
            indexed.add((current, effective, match.group("key")))
            try:
                datetime.strptime(match.group("updated"), "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                unparsable.append(
                    {
                        "key": match.group("key"),
                        "scope": current,
                        "scope_id": effective or None,
                        "type": match.group("type"),
                        "subject_to_expiry": retention.get(current) is not None
                        and match.group("type") not in permanent,
                    }
                )
        for entry in cleanup_service._find_expired_entries(index_path, store.now):
            scope_id = entry.get("scope_id") or container_id or None
            overdue[entry["scope"]] = overdue.get(entry["scope"], 0) + 1
            overdue_notes.append(
                {
                    "key": entry["key"],
                    "scope": entry["scope"],
                    "scope_id": scope_id,
                    "type": entry["memory_type"],
                }
            )
    not_in_index = [
        {"key": n.key, "scope": n.scope, "scope_id": n.scope_id}
        for n in store.notes
        if n.identity not in indexed
    ]
    unreadable = [
        {"key": n.key, "scope": n.scope, "scope_id": n.scope_id}
        for n in store.notes
        if n.unreadable
    ]
    # A file that could not be read has no dates to find: it is counted apart.
    no_timestamp = [
        {
            "key": n.key,
            "scope": n.scope,
            "scope_id": n.scope_id,
            "db_created": _iso(_parse_db_time(n.db.get("created_at"))) if n.db else None,
        }
        for n in store.notes
        if not n.dated_entries and not n.unreadable
    ]
    return {
        "retention_days": retention,
        "permanent_types": permanent,
        "clock": "index.md updated: stamp",
        "expiry_last_run": UNKNOWN,
        "runs": "at server start only",
        "overdue": overdue,
        "overdue_notes": overdue_notes,
        "unparsable_index_dates": len(unparsable),
        "unparsable_subject_to_expiry": sum(1 for u in unparsable if u["subject_to_expiry"]),
        "unparsable_notes": unparsable,
        "index_lines_not_parsed": not_parsed,
        "not_in_index": len(not_in_index),
        "not_in_index_notes": not_in_index,
        "no_timestamp": len(no_timestamp),
        "no_timestamp_notes": no_timestamp,
        "unreadable": len(unreadable),
        "unreadable_notes": unreadable,
    }


# =============================================================================
# Check 4: recall cost and repeats (audit log), save counts (files and DB)
# =============================================================================


def _audit_lines(base_dir: Path) -> Iterator[tuple[str, str, dict[str, str]]]:
    log_dir = base_dir / "logs" / "memory"
    if not log_dir.is_dir():
        return
    for path in sorted(log_dir.glob("*.md")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            handle = path.open("rb")
        except OSError:
            continue
        with handle:
            for raw in handle:
                if b"[memory_recalled]" not in raw:
                    continue
                line = raw.decode("utf-8", errors="replace").rstrip("\n")
                match = _AUDIT_LINE_RE.match(line)
                if match is None:
                    continue
                rest = match.group("rest").split(" — `", 1)[0]
                fields = {m.group("name"): m.group("value") for m in _AUDIT_FIELD_RE.finditer(rest)}
                yield match.group("ts"), match.group("event"), fields


def _first(fields: dict[str, str], names: Iterable[str]) -> Optional[str]:
    for name in names:
        if fields.get(name):
            return fields[name]
    return None


def _nearest_rank(values: list[int], share: float) -> int:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def _served_recalls(store: Store) -> dict[str, Any]:
    """Recalls from usage receipts; "not measurable yet" when none were kept."""
    from cli_agent_orchestrator.services.settings_service import is_memory_usage_receipt_enabled

    rows = store.served_rows
    if rows is None or not (rows or is_memory_usage_receipt_enabled()):
        return {"status": NOT_MEASURABLE_YET, "recalls": None}
    empty = sum(1 for r in rows if not r["result_count"])
    sizes = [int(r["result_bytes"]) for r in rows if r["result_bytes"] is not None]
    marks = [(r["origin"], r["terminal_id"], r["query_mark"]) for r in rows if r["query_mark"]]
    repeated = len(marks) - len(set(marks))
    first = min((str(r["created_at"]) for r in rows), default=None)
    return {
        "status": "measured",
        "recalls": len(rows),
        "empty": {"recalls": empty, "share": empty / len(rows)} if rows else None,
        "result_bytes": _sizes(sizes) if sizes else None,
        # A lower bound: a restarted process marks the same query differently. That is the
        # agent's CAO MCP server for a local recall and the owner's cao-server for a remote one.
        "repeats": (
            {"with_mark": len(marks), "repeated": repeated, "share": repeated / len(marks)}
            if marks
            else None
        ),
        "remote": sum(1 for r in rows if r["origin"] == "remote"),
        "lost": store.receipts_lost,
        "since": _iso(_parse_db_time(first)),
    }


def _median_text(value: float) -> str:
    """A median of byte counts as plain digits: an int, or one with ``.5``. ``:g`` gave 1.23457e+06."""
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"


def _served_text(served: dict[str, Any]) -> str:
    if served["recalls"] is None:
        return str(served["status"])
    size, empty, repeats = served["result_bytes"], served["empty"], served["repeats"]
    since = f" since {served['since']}" if served["since"] else ""
    return (
        f"{served['recalls']} recalls{since}; result bytes: "
        + (f"median {_median_text(size['median'])}, p90 {size['p90']}" if size else "n/a")
        + "; empty: "
        + (f"{empty['share']:.0%} ({empty['recalls']} of {served['recalls']})" if empty else "n/a")
        + "; repeats within a terminal: "
        + (
            f"at least {repeats['share']:.0%} ({repeats['repeated']} of {repeats['with_mark']})"
            if repeats
            else "n/a"
        )
        + f"; {served['remote']} from remote nodes; "
        f"at least {served['lost']} receipts of any kind lost"
    )


def _sizes(sizes: list[int]) -> dict[str, Any]:
    return {
        "events_with_size": len(sizes),
        "median": statistics.median(sizes),
        "p90": _nearest_rank(sizes, 0.9),
    }


def check_recall(store: Store) -> dict[str, Any]:
    events = 0
    sizes: list[int] = []
    with_session = 0
    repeated = 0
    seen: dict[str, set[str]] = defaultdict(set)
    files = 0
    log_dir = store.base_dir / "logs" / "memory"
    if log_dir.is_dir():
        files = sum(1 for p in log_dir.glob("*.md") if p.is_file() and not p.is_symlink())
    for _ts, event, fields in _audit_lines(store.base_dir):
        if event != "memory_recalled":
            continue
        events += 1
        size = _first(fields, _SIZE_FIELDS)
        if size is not None and size.isdigit():
            sizes.append(int(size))
        session = _first(fields, _SESSION_FIELDS)
        query = _first(fields, _QUERY_FIELDS)
        if session is not None and query is not None:
            with_session += 1
            if query in seen[session]:
                repeated += 1
            seen[session].add(query)
    result_bytes: Any = NOT_MEASURABLE_AUDIT
    if sizes:
        result_bytes = _sizes(sizes)
    repeats: Any = NOT_MEASURABLE_AUDIT
    if with_session:
        repeats = {
            "with_session_and_query": with_session,
            "repeated": repeated,
            "share": repeated / with_session,
        }
    file_notes = len(store.notes)
    entries = sum(len(n.dated_entries) for n in store.notes)
    db_rows = len(store.db_rows) if store.db_status == "ok" else None
    saves = {
        "files": {"notes": file_notes, "entries": entries},
        "db": {"metadata_rows": db_rows, "write_events": store.write_events},
        "differ": db_rows is not None and db_rows != file_notes,
    }
    return {
        "audit_files": files,
        # CAO itself writes no [memory_recalled] event today, so a log without one has no count to report.
        "recall_events": events or NOT_MEASURABLE_AUDIT,
        "result_bytes": result_bytes,
        "repeats": repeats,
        "receipts": _served_recalls(store),
        "saves": saves,
    }


# =============================================================================
# Check 5: handed out vs returned vs opened
# =============================================================================


def _opened_notes(store: Store) -> dict[str, Any]:
    """The opened count from usage receipts; "not measurable yet" when none were kept."""
    from cli_agent_orchestrator.services.memory_usage_receipt import stored_scope_id
    from cli_agent_orchestrator.services.settings_service import is_memory_usage_receipt_enabled

    rows = store.opened_rows
    if rows is None or not (rows or is_memory_usage_receipt_enabled()):
        return {"status": NOT_MEASURABLE_YET, "count": None}
    named = {(r["scope"], r["scope_id"], r["key"], r["source_kind"]) for r in rows if r["key"]}
    # Vault notes live outside the memory home, so only native ones can be checked.
    present = {
        (n.scope, stored_scope_id(n.scope, n.scope_id), n.key, "native") for n in store.notes
    }
    first = min((str(r["first"]) for r in rows), default=None)
    return {
        "status": "measured",
        "count": sum(int(r["n"]) for r in rows),
        "notes": len(named),
        "remote": sum(int(r["n"]) for r in rows if r["origin"] == "remote"),
        "forgotten": sum(int(r["n"]) for r in rows if not r["key"]),
        "missing": sum(1 for n in named if n[3] == "native" and n not in present),
        "lost": store.receipts_lost,
        "since": _iso(_parse_db_time(first)),
    }


def _opened_text(opened: dict[str, Any]) -> str:
    if opened["count"] is None:
        return str(opened["status"])
    since = f", since {opened['since']}" if opened["since"] else ""
    return (
        f"{opened['count']} times, {opened['notes']} notes{since} "
        f"({opened['remote']} from remote nodes, {opened['forgotten']} of forgotten notes, "
        f"{opened['missing']} notes no longer exist, at least {opened['lost']} receipts of any kind lost; "
        "not counted: cao memory show, the web page, memory_related and memory_map)"
    )


def check_usage(store: Store) -> dict[str, Any]:
    briefed: Optional[dict[str, int]] = None
    if store.briefing_records is not None:
        items = 0
        unreadable = 0
        keys: set[str] = set()
        for _terminal, record_json in store.briefing_records:
            try:
                record = json.loads(record_json)
                entries = record.get("briefed", []) if isinstance(record, dict) else []
            except (ValueError, TypeError, AttributeError):
                unreadable += 1
                continue
            for entry in entries if isinstance(entries, list) else []:
                key = entry.get("key") if isinstance(entry, dict) else entry
                if isinstance(key, str):
                    items += 1
                    keys.add(key)
        briefed = {
            "records": len(store.briefing_records),
            "items": items,
            "distinct_keys": len(keys),
            "unreadable": unreadable,
        }
    returned: dict[str, Optional[int]] = {"notes": None, "never": None, "access_sum": None}
    if store.db_status == "ok":
        counts = [int(r.get("access_count") or 0) for r in store.db_rows]
        returned = {
            "notes": sum(1 for c in counts if c > 0),
            "never": sum(1 for c in counts if c == 0),
            "access_sum": sum(counts),
        }
    return {
        "notes": len(store.notes),
        "briefed": briefed,
        "returned": returned,
        "opened": _opened_notes(store),
    }


# =============================================================================
# Entry point and text summary
# =============================================================================


def run_checks(
    base_dir: Path,
    db_path: Path,
    checks: Iterable[str],
    options: Options,
    *,
    now: Optional[datetime] = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Run the named checks. Returns the report and the family sample rows."""
    now = now or datetime.now(timezone.utc)
    selected = [c for c in CHECK_NAMES if c in set(checks)]
    store = load_store(base_dir, db_path, options, now)
    pairs = candidate_pairs(store.notes, options) if {"state", "families"} & set(selected) else []
    results: dict[str, Any] = {}
    sample: list[dict[str, str]] = []
    for name in selected:
        if name == "state":
            results[name] = check_state(store, options, pairs)
        elif name == "families":
            results[name] = check_families(store, options, pairs)
            sample = _sample_rows(pairs, options)
        elif name == "expiry":
            results[name] = check_expiry(store)
        elif name == "recall":
            results[name] = check_recall(store)
        elif name == "usage":
            results[name] = check_usage(store)
    report = {
        "doctor": "memory",
        "read_only": True,
        "now": _iso(now),
        "store": {
            "notes": len(store.notes),
            "db": store.db_status,
            "relationships": (
                "ok"
                if store.relationships is not None
                else ("unreadable" if store.db_status == "ok" else store.db_status)
            ),
        },
        "checks": results,
    }
    return report, sample


def _fmt_measure(value: Any, render: Any) -> str:
    return value if isinstance(value, str) else render(value)


def render_text(report: dict[str, Any]) -> list[str]:
    checks = report["checks"]
    lines = [
        f"memory doctor (read-only) notes={report['store']['notes']} db={report['store']['db']}"
    ]
    if "state" in checks:
        s = checks["state"]
        unknown = ""
        if report["store"]["relationships"] != "ok":
            unknown = (
                f", {s['newer_in_family_unknown']} unknown (the supersedes edges could not be read)"
            )
        elif s["newer_in_family_unknown"]:
            unknown = (
                f", {s['newer_in_family_unknown']} unknown (a family pair has no date to compare)"
            )
        lines.append(
            f"state notes (dry run): {s['candidates']} candidates "
            f"(tag {s['by_source']['tag']}, word rule {s['by_source']['word_rule']}); "
            f"{s['with_newer_in_family']} with a newer note in the family{unknown}; "
            f"{s['never_read']} never read"
        )
    if "families" in checks:
        f = checks["families"]
        ladder = ", ".join(f">={k}: {v}" for k, v in f["text_pairs_by_threshold"].items())
        rate = f["false_match_rate"]
        if isinstance(rate, str):
            rate_text = rate
        else:
            text_rate = rate["text"]["rate"]
            rate_text = (
                f"text {text_rate:.2f} of {rate['text']['labelled']} labelled"
                if text_rate is not None
                else "no labelled text pairs"
            ) + f" ({rate['stale_labels']} labels for pairs that no longer exist)"
        lines.append(
            f"families: text pairs {ladder}; at {f['threshold']:g}: {f['text_pairs']}; "
            f"key-prefix pairs ({f['key_prefix_tokens']} tokens): {f['key_prefix_pairs']} "
            f"(both signals: {f['both_signals']}); false-match rate: {rate_text}"
        )
        if f["sample"]:
            lines.append(f"family sample: {f['sample']['size']} pairs -> {f['sample']['path']}")
    if "expiry" in checks:
        e = checks["expiry"]
        rules = ", ".join(f"{k} {v} d" for k, v in e["retention_days"].items() if v is not None)
        overdue = ", ".join(f"{k} {v}" for k, v in e["overdue"].items())
        lines.append(
            f"expiry: retention from code: {rules}; overdue (not yet expired): {overdue}; "
            f"unparsable index dates {e['unparsable_index_dates']}; "
            f"index lines not parsed {e['index_lines_not_parsed']}; "
            f"notes not in an index {e['not_in_index']}; "
            f"notes with no timestamp {e['no_timestamp']}; "
            + (f"unreadable notes {e['unreadable']}; " if e["unreadable"] else "")
            + f"expiry last ran: {e['expiry_last_run']}"
        )
    if "recall" in checks:
        r = checks["recall"]
        size = _fmt_measure(
            r["result_bytes"], lambda v: f"median {_median_text(v['median'])}, p90 {v['p90']}"
        )
        repeats = _fmt_measure(
            r["repeats"],
            lambda v: f"{v['share']:.0%} ({v['repeated']} of {v['with_session_and_query']})",
        )
        saves = r["saves"]
        db_rows = saves["db"]["metadata_rows"]
        saves_text = (
            f"files {saves['files']['notes']} notes / {saves['files']['entries']} entries, "
            f"db {db_rows if db_rows is not None else 'n/a'} rows"
            + (" (they differ)" if saves["differ"] else "")
        )
        events = _fmt_measure(r["recall_events"], str)
        lines.append(f"recall: events {events}; result bytes: {size}")
        lines.append(f"recall repeats within a session: {repeats}")
        lines.append(f"recall receipts: {_served_text(r['receipts'])}")
        lines.append(f"saves: {saves_text}")
    if "usage" in checks:
        u = checks["usage"]
        b = u["briefed"]
        briefed = (
            f"{b['items']} items ({b['distinct_keys']} keys, {b['records']} records)"
            if b
            else "n/a"
        )
        ret = u["returned"]
        returned = (
            f"{ret['notes']} notes (access sum {ret['access_sum']}, never {ret['never']})"
            if ret["notes"] is not None
            else "n/a"
        )
        lines.append(
            f"usage: briefed {briefed}; returned {returned}; opened: {_opened_text(u['opened'])}"
        )
    return lines
