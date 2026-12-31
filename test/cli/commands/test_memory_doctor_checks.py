"""Contract for the read-only ``cao memory doctor --check`` reports (#1329, P18 diagnose).

Every test builds a synthetic memory home and SQLite database under ``tmp_path``
with made-up notes. The checks must only read: one test hashes every file under
the memory home and the database before and after a full run.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import sqlite3
import tracemalloc
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import combinations, zip_longest
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine

from cli_agent_orchestrator.cli.commands import memory as command_module
from cli_agent_orchestrator.cli.commands.memory import memory
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import cleanup_service, memory_doctor
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Store:
    """A synthetic memory home plus a real-schema SQLite database."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home = tmp_path / "cao-home"
        self.base = self.home / "memory"
        self.base.mkdir(parents=True)
        self.db_path = self.home / "db" / "cli-agent-orchestrator.db"
        self.db_path.parent.mkdir(parents=True)
        engine = create_engine(f"sqlite:///{self.db_path}")
        database.Base.metadata.create_all(bind=engine)
        engine.dispose()
        self._index: dict[Path, dict[str, list[str]]] = {}
        monkeypatch.setattr(command_module, "MEMORY_BASE_DIR", self.base)
        monkeypatch.setattr(command_module, "DATABASE_FILE", self.db_path)

    # -- notes ---------------------------------------------------------------

    def note(
        self,
        key: str,
        *,
        scope: str = "global",
        scope_id: str | None = None,
        memory_type: str = "project",
        title: str | None = None,
        body: str = "",
        dates: tuple[str, ...] | None = None,
        tags: str = "",
        index_updated: str | None = "auto",
        in_index: bool = True,
        db: bool = True,
        access_count: int = 0,
        last_accessed: str | None = None,
    ) -> Path:
        dates = (_stamp(1),) if dates is None else dates
        container = scope_id if scope == "project" else "global"
        wiki = self.base / container / "wiki"
        if scope in ("session", "agent"):
            relative = f"{scope}/{scope_id}/{key}.md"
        else:
            relative = f"{scope}/{key}.md"
        path = wiki / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"<!-- id: {uuid.uuid4()} | scope: {scope} | type: {memory_type} | tags: {tags} -->",
            "",
            f"# {title or key}",
            "",
        ]
        if dates:
            for stamp in dates:
                lines += [f"## {stamp}", body, ""]
        else:
            lines += [body, ""]
        path.write_text("\n".join(lines), encoding="utf-8")
        if in_index:
            updated = (
                (dates[-1] if dates else "unknown") if index_updated == "auto" else index_updated
            )
            entry = f"- [{key}]({relative}) — type:{memory_type} tags: ~10tok updated:{updated}"
            self._index.setdefault(wiki / "index.md", {}).setdefault(scope, []).append(entry)
            self._flush_index(wiki / "index.md")
        if db:
            created = dates[0] if dates else None
            self.sql(
                "insert into memory_metadata (id, key, memory_type, scope, scope_id, "
                "source_kind, file_path, tags, created_at, updated_at, access_count, "
                "last_accessed_at) values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(uuid.uuid4()),
                    key,
                    memory_type,
                    scope,
                    scope_id,
                    "native",
                    str(path),
                    tags,
                    created,
                    created,
                    access_count,
                    last_accessed,
                ),
            )
        return path

    def raw_index_line(self, container: str, scope: str, line: str) -> None:
        index = self.base / container / "wiki" / "index.md"
        self._index.setdefault(index, {}).setdefault(scope, []).append(line)
        self._flush_index(index)

    def _flush_index(self, index: Path) -> None:
        index.parent.mkdir(parents=True, exist_ok=True)
        out = ["# CAO Memory Index", ""]
        for scope, entries in self._index[index].items():
            out += [f"## {scope}", *entries, ""]
        index.write_text("\n".join(out), encoding="utf-8")

    # -- database and audit log ---------------------------------------------

    def sql(self, statement: str, params: tuple = ()) -> None:
        with closing_transaction(sqlite3.connect(self.db_path)) as connection:
            connection.execute(statement, params)

    def vault_row(self, key: str, *, scope: str = "global", access_count: int = 0) -> None:
        """A metadata row the vault reconciler owns: it has no topic file here."""
        self.sql(
            "insert into memory_metadata (id, key, memory_type, scope, scope_id, "
            "source_kind, file_path, tags, created_at, updated_at, access_count, "
            "last_accessed_at) values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid.uuid4()),
                key,
                "reference",
                scope,
                None,
                "vault",
                f"/vault/{key}.md",
                "",
                _stamp(2),
                _stamp(2),
                access_count,
                _stamp(1) if access_count else None,
            ),
        )

    def edge(self, source: str, target: str, *, kind: str = "supersedes", scope: str = "global"):
        self.sql(
            "insert into memory_relationships (id, scope, scope_id, source_key, target_key, "
            "type, origin, status) values (?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), scope, "", source, target, kind, "human", "active"),
        )

    def audit(self, day: str, lines: list[str]) -> Path:
        path = self.base / "logs" / "memory" / f"{day}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        return path


@pytest.fixture
def store(tmp_path, monkeypatch) -> Store:
    return Store(tmp_path, monkeypatch)


def _run(*args: str) -> dict:
    result = CliRunner().invoke(memory, ["doctor", *args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _text(*args: str) -> str:
    result = CliRunner().invoke(memory, ["doctor", *args])
    assert result.exit_code == 0, result.output
    return result.output


# =============================================================================
# The command shape
# =============================================================================


def test_doctor_without_a_check_names_both_kinds(store):
    result = CliRunner().invoke(memory, ["doctor"])

    assert result.exit_code != 0
    assert "--fixtures" in result.output and "--check" in result.output


def test_apply_is_refused_with_a_read_only_check(store, tmp_path):
    result = CliRunner().invoke(
        memory, ["doctor", "--check", "state", "--apply", "--backup", str(tmp_path / "b")]
    )

    assert result.exit_code != 0
    assert "--apply" in result.output
    assert not (tmp_path / "b").exists()


def test_unknown_check_is_refused(store):
    result = CliRunner().invoke(memory, ["doctor", "--check", "nonsense"])

    assert result.exit_code != 0


def test_all_runs_every_check_and_says_it_is_read_only(store):
    store.note("alpha-note", body="some words here")

    report = _run("--check", "all")

    assert report["read_only"] is True
    assert set(report["checks"]) == {"state", "families", "expiry", "recall", "usage"}


def test_empty_store_and_missing_database_report_zero_and_write_nothing(tmp_path, monkeypatch):
    base = tmp_path / "home" / "memory"
    db_path = tmp_path / "home" / "db" / "cli-agent-orchestrator.db"
    monkeypatch.setattr(command_module, "MEMORY_BASE_DIR", base)
    monkeypatch.setattr(command_module, "DATABASE_FILE", db_path)

    report = _run("--check", "all")

    assert report["store"]["notes"] == 0
    assert report["store"]["db"] == "missing"
    assert report["store"]["relationships"] == "missing"
    assert report["checks"]["state"]["candidates"] == 0
    assert report["checks"]["families"]["text_pairs"] == 0
    assert report["checks"]["usage"]["returned"]["notes"] is None
    assert not base.exists()
    assert not db_path.exists()
    assert not db_path.parent.exists()


def _snapshot(*roots: Path) -> dict[str, tuple[str, int, int]]:
    """Content hash, size and modification time of every path: a rewrite with the same
    bytes still moves the modification time, so it counts as a write too."""
    files: dict[str, tuple[str, int, int]] = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            stat = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
            files[str(path)] = (digest, stat.st_size, stat.st_mtime_ns)
    return files


def test_checks_write_nothing_under_the_memory_home_or_the_database(store, tmp_path):
    store.note(
        "conductor-resume-one", body="resume the queue after the restart", dates=(_stamp(30),)
    )
    store.note("conductor-resume-two", body="resume the queue after the restart today")
    store.note(
        "old-project-note",
        scope="project",
        scope_id="proj-a",
        dates=(_stamp(400),),
    )
    store.raw_index_line("global", "global", "- [broken](global/broken.md) — garbage")
    store.audit(
        "2026-01-02",
        ["- 2026-01-02T00:00:00Z [memory_recalled] query=x session_id=s1 result_bytes=10 — `r`"],
    )
    store.sql(
        "insert into memory_briefing_records (terminal_id, record_json, created_at) values (?,?,?)",
        ("t1", json.dumps({"briefed": [{"key": "conductor-resume-one"}]}), _stamp(0)),
    )
    before = _snapshot(store.home)
    sample = tmp_path / "outside" / "sample.csv"

    _run("--check", "all", "--sample-out", str(sample))
    _text("--check", "all")

    assert _snapshot(store.home) == before
    assert sample.exists()


# =============================================================================
# Check 1: state notes
# =============================================================================


def test_state_notes_use_the_state_tags_first_then_the_word_rule(store):
    store.note("conductor-resume-a", dates=(_stamp(20),), access_count=2, last_accessed=_stamp(3))
    store.note("weekly-notes", title="Handoff for the night shift", dates=(_stamp(10),))
    store.note("plain-lesson", tags="lesson,kind=state", dates=(_stamp(5),))
    store.note("unrelated-lesson", body="the status of the build was pending")

    report = _run("--check", "state")["checks"]["state"]

    by_key = {note["key"]: note for note in report["notes"]}
    assert set(by_key) == {"conductor-resume-a", "weekly-notes", "plain-lesson"}
    assert by_key["plain-lesson"]["source"] == "tag"
    assert by_key["plain-lesson"]["matched"] == ["kind=state"]
    assert by_key["conductor-resume-a"]["source"] == "word_rule"
    assert by_key["conductor-resume-a"]["matched"] == ["resume"]
    assert by_key["weekly-notes"]["matched"] == ["handoff"]
    assert by_key["conductor-resume-a"]["age_days"] == 20
    assert by_key["conductor-resume-a"]["last_read"].startswith(_stamp(3)[:10])
    assert by_key["weekly-notes"]["last_read"] is None
    assert report["candidates"] == 3
    assert report["by_source"] == {"tag": 1, "word_rule": 2}
    assert report["dry_run"] is True


def test_a_note_tagged_state_is_a_candidate_without_a_state_word(store):
    """The injection rule's state tags mark a note as state; key and title need no word."""
    store.note("night-shift-notes", tags="state")
    store.note("weekly-digest", tags="review, Kind = State")
    store.note("header-only", tags="kind:state", db=False)
    store.note("plain-fact", tags="lesson,kind=fact")

    report = _run("--check", "state")["checks"]["state"]
    text = _text("--check", "state")

    by_key = {note["key"]: note for note in report["notes"]}
    assert set(by_key) == {"night-shift-notes", "weekly-digest", "header-only"}
    assert {k: n["source"] for k, n in by_key.items()} == dict.fromkeys(by_key, "tag")
    assert by_key["night-shift-notes"]["matched"] == ["state"]
    assert by_key["weekly-digest"]["matched"] == ["kind = state"]
    assert by_key["header-only"]["matched"] == ["kind:state"]
    assert report["by_source"] == {"tag": 3, "word_rule": 0}
    assert "(tag 3, word rule 0)" in text


def test_state_word_list_is_overridable(store):
    store.note("conductor-resume-a")
    store.note("shift-baton-b")

    report = _run("--check", "state", "--state-words", "baton")["checks"]["state"]

    assert [note["key"] for note in report["notes"]] == ["shift-baton-b"]
    assert report["words"] == ["baton"]


def test_state_note_with_no_dates_has_unknown_age(store):
    store.note("night-handoff", dates=(), db=False)

    report = _run("--check", "state")["checks"]["state"]

    assert report["notes"][0]["age_days"] is None
    assert report["notes"][0]["last_read"] is None


def test_state_note_reports_a_newer_note_of_the_same_family(store):
    store.note("night-restart-handoff-one", dates=(_stamp(40),))
    store.note("night-restart-handoff-two", dates=(_stamp(2),))
    store.note("lonely-status", dates=(_stamp(9),))
    store.note("edge-pending-old", dates=(_stamp(1),))
    store.note("replacement-note", dates=(_stamp(50),))
    store.edge("replacement-note", "edge-pending-old")

    report = _run("--check", "state")
    notes = {n["key"]: n for n in report["checks"]["state"]["notes"]}

    assert report["store"]["relationships"] == "ok"
    assert report["checks"]["state"]["newer_in_family_unknown"] == 0
    assert "unknown" not in _text("--check", "state")
    assert notes["night-restart-handoff-one"]["newer_in_family"] is True
    assert notes["night-restart-handoff-one"]["newer_keys"] == ["night-restart-handoff-two"]
    assert notes["night-restart-handoff-two"]["newer_in_family"] is False
    assert notes["lonely-status"]["newer_in_family"] is False
    # A supersedes edge names the newer note whatever the dates say.
    assert notes["edge-pending-old"]["newer_in_family"] is True
    assert notes["edge-pending-old"]["newer_keys"] == ["replacement-note"]


def test_a_failed_relationships_read_shows_unknown_not_no_newer_note(store):
    store.note("night-restart-handoff-one", dates=(_stamp(40),))
    store.note("night-restart-handoff-two", dates=(_stamp(2),))
    store.note("lonely-status", dates=(_stamp(9),))
    store.note("edge-pending-old", dates=(_stamp(1),))
    store.note("replacement-note", dates=(_stamp(50),))
    store.edge("replacement-note", "edge-pending-old")
    # The other tables still read; only the edge read fails.
    store.sql("alter table memory_relationships rename to memory_relationships_gone")

    report = _run("--check", "state")
    text = _text("--check", "state")

    state = report["checks"]["state"]
    notes = {n["key"]: n for n in state["notes"]}
    # A family pair is evidence without the edges; the rest is unknown, not false.
    assert notes["edge-pending-old"]["newer_in_family"] is None
    assert notes["night-restart-handoff-one"]["newer_in_family"] is True
    assert report["store"]["db"] == "ok"
    assert report["store"]["relationships"] == "unreadable"
    assert notes["lonely-status"]["newer_in_family"] is None
    assert notes["night-restart-handoff-two"]["newer_in_family"] is None
    assert state["with_newer_in_family"] == 1
    assert state["newer_in_family_unknown"] == 3
    assert "3 unknown (the supersedes edges could not be read)" in text


def test_a_family_pair_without_a_date_to_compare_shows_unknown(store):
    """No dated section and no database creation time: the pair cannot be compared,
    so the note shows unknown, not no; an edge still says newer."""
    store.note("night-handoff-undated", title="Docker rebuild", body=_SHARED, dates=())
    store.note("night-handoff-dated", title="Docker rebuild", body=_SHARED, dates=(_stamp(3),))
    other = "rotate the signing key every week on the release host"
    store.note("plan-undated-edge", title="Key rotation", body=other, dates=())
    store.note("replacement-note", title="Unrelated", body="lunch menu", dates=(_stamp(50),))
    store.edge("replacement-note", "plan-undated-edge")
    store.note("plan-rotation-twin", title="Key rotation", body=other, dates=(_stamp(4),))
    store.note("lonely-pending", title="Lonely", body="nothing alike", dates=())

    report = _run("--check", "state")
    text = _text("--check", "state")

    state = report["checks"]["state"]
    notes = {n["key"]: n["newer_in_family"] for n in state["notes"]}
    assert report["store"]["relationships"] == "ok"
    assert notes == {
        "night-handoff-undated": None,
        "night-handoff-dated": None,
        "plan-undated-edge": True,
        "plan-rotation-twin": None,
        "lonely-pending": False,
    }
    assert state["newer_in_family_unknown"] == 3
    assert state["with_newer_in_family"] == 1
    assert "3 unknown (a family pair has no date to compare)" in text


def test_a_family_pair_where_both_notes_are_undated_shows_unknown(store):
    """Neither note of a pair has a date: neither can be called newer, so both show
    unknown, as does a third undated twin of the same text."""
    store.note("night-handoff-first", title="Docker rebuild", body=_SHARED, dates=())
    store.note("night-handoff-second", title="Docker rebuild", body=_SHARED, dates=())
    store.note("night-handoff-twin", title="Docker rebuild", body=_SHARED, dates=())
    store.note("lonely-pending", title="Lonely", body="nothing alike", dates=())

    report = _run("--check", "state")
    text = _text("--check", "state")

    state = report["checks"]["state"]
    notes = {n["key"]: n["newer_in_family"] for n in state["notes"]}
    assert report["store"]["relationships"] == "ok"
    assert notes == {
        "night-handoff-first": None,
        "night-handoff-second": None,
        "night-handoff-twin": None,
        "lonely-pending": False,
    }
    assert state["newer_in_family_unknown"] == 3
    assert state["with_newer_in_family"] == 0
    assert "3 unknown (a family pair has no date to compare)" in text


def test_a_note_without_a_row_never_takes_another_scopes_row(store):
    store.note("deploy-status", db=False)
    store.note(
        "deploy-status", scope="project", scope_id="proj", access_count=7, last_accessed=_stamp(1)
    )

    notes = {n["scope"]: n for n in _run("--check", "state")["checks"]["state"]["notes"]}

    assert notes["global"]["access_count"] is None
    assert notes["global"]["last_read"] is None
    assert notes["project"]["access_count"] == 7
    assert notes["project"]["last_read"] is not None


# =============================================================================
# Check 2: families
# =============================================================================

_SHARED = "rebuild the docker image before running the integration tests on the build host"


def test_families_pair_by_title_and_body_not_by_key(store):
    store.note("aaa-first", title="Docker image rebuild", body=_SHARED)
    store.note("zzz-second", title="Docker image rebuild", body=_SHARED + " again")
    store.note(
        "kiro-crew-note-one", title="Rotate the signing key", body="weekly key rotation steps"
    )
    store.note("kiro-crew-note-two", title="Lunch menu", body="pasta and salad on fridays")

    report = _run("--check", "families")["checks"]["families"]

    text_keys = {tuple(pair["keys"]) for pair in report["pairs"] if pair["text_score"] >= 0.4}
    assert text_keys == {("aaa-first", "zzz-second")}
    assert report["text_pairs"] == 1
    assert report["key_prefix_pairs"] == 1
    assert report["both_signals"] == 0
    assert report["false_match_rate"] == "needs labels"


def test_families_ignore_a_title_that_only_repeats_the_key(store):
    # CAO writes every new topic with the title ``# <key>``: that title is the key.
    store.note("release-train-checklist-host-mac", body="coffee")
    store.note("release-train-checklist-host-linux", body="pasta")
    store.note("zebra-crossing", body=_SHARED)
    store.note("quantum-ledger", body=_SHARED)

    report = _run("--check", "families")["checks"]["families"]

    scores = {tuple(pair["keys"]): pair["text_score"] for pair in report["pairs"]}
    assert scores[("release-train-checklist-host-linux", "release-train-checklist-host-mac")] == 0
    assert scores[("quantum-ledger", "zebra-crossing")] == 1.0
    assert report["text_pairs"] == 1
    assert report["both_signals"] == 0


def test_family_pair_counts_follow_the_threshold(store):
    store.note("one-note", title="alpha beta gamma delta", body="epsilon zeta eta theta")
    store.note("two-note", title="alpha beta gamma delta", body="iota kappa lambda mu")

    low = _run("--check", "families", "--family-threshold", "0.3")["checks"]["families"]
    high = _run("--check", "families", "--family-threshold", "0.6")["checks"]["families"]

    assert low["text_pairs"] == 1
    assert high["text_pairs"] == 0
    assert low["text_pairs_by_threshold"]["0.3"] == 1
    assert low["text_pairs_by_threshold"]["0.6"] == 0


def test_families_never_pair_across_scopes(store):
    store.note("same-a", title="Docker image rebuild", body=_SHARED)
    store.note(
        "same-b", scope="project", scope_id="proj", title="Docker image rebuild", body=_SHARED
    )

    assert _run("--check", "families")["checks"]["families"]["text_pairs"] == 0


def _bare_note(
    key: str, tokens: frozenset[str], *, group=("global", None), name=""
) -> memory_doctor.Note:
    return memory_doctor.Note(
        key=key,
        scope=group[0],
        scope_id=group[1],
        memory_type="project",
        path=Path(name or f"{key}.md"),
        title="",
        first_lines=[],
        dated_entries=[],
        text_tokens=tokens,
    )


def _brute_force_pairs(
    notes: list[memory_doctor.Note], options: memory_doctor.Options
) -> list[memory_doctor.Pair]:
    """candidate_pairs as it was before the index: score every pair in a scope group."""
    floor = min(min(memory_doctor.FAMILY_THRESHOLD_LADDER), options.family_threshold)
    groups: dict[tuple[str, str], list[memory_doctor.Note]] = defaultdict(list)
    for note in notes:
        groups[note.group].append(note)
    pairs = []
    for members in groups.values():
        members.sort(key=lambda n: n.key)
        for a, b in combinations(members, 2):
            score = memory_doctor._jaccard(a.text_tokens, b.text_tokens)
            prefix = memory_doctor._shared_prefix(a.key, b.key)
            if score >= floor or prefix >= options.key_prefix_tokens:
                pairs.append(memory_doctor.Pair(a, b, score, prefix))
    pairs.sort(key=lambda p: (-p.text_score, p.a.scope, p.a.scope_id or "", p.a.key, p.b.key))
    return pairs


def _random_notes(seed: int, count: int) -> list[memory_doctor.Note]:
    """Several scopes, a small shared vocabulary (so scores land on the ladder's
    values exactly), empty token sets, keys that share leading tokens, keys that
    start with '-' and keys that repeat within a scope."""
    rng = random.Random(seed)
    vocab = [f"w{i}" for i in range(24)]
    groups = [("global", None), ("project", "p1"), ("session", "s1"), ("agent", "a1")]
    notes: list[memory_doctor.Note] = []
    for i in range(count):
        if notes and rng.random() < 0.12:
            key = rng.choice(notes).key
        else:
            key = "-".join(
                rng.choice(("ops", "deploy", "night", "kiro")) for _ in range(rng.randint(1, 5))
            )
            key = "-" + key if rng.random() < 0.1 else key
        size = rng.choice((0, 0, 1, 2, 3, 4, 5, 8, 10, 15, 20))
        tokens = frozenset(rng.sample(vocab, size))
        notes.append(_bare_note(key, tokens, group=rng.choice(groups), name=f"n{i}.md"))
    return notes


def _as_rows(pairs: list[memory_doctor.Pair]) -> list[tuple]:
    return [(p.a.path, p.b.path, p.text_score, p.key_prefix) for p in pairs]


@pytest.mark.parametrize("seed", range(12))
def test_candidate_pairs_match_scoring_every_pair(seed):
    """The index only skips pairs that cannot qualify: same pairs, scores and order."""
    notes = _random_notes(seed, 70)
    thresholds = (*memory_doctor.FAMILY_THRESHOLD_LADDER, 0.25, 0.45, 0.7, 1.0, 1e-9, 0.0)
    for threshold in thresholds:
        for prefix_tokens in (0, 1, 2, 3, 5):
            options = memory_doctor.Options(
                family_threshold=threshold, key_prefix_tokens=prefix_tokens
            )
            expected = _as_rows(_brute_force_pairs(list(notes), options))

            assert _as_rows(memory_doctor.candidate_pairs(list(notes), options)) == expected, (
                threshold,
                prefix_tokens,
            )


def test_candidate_pairs_score_far_fewer_pairs_than_every_pair(monkeypatch):
    """No note shares its own words, and every note carries the same two common words:
    no pair reaches 0.2, yet every pair shares a token. Only the real pairs are scored."""
    count = 120
    common = frozenset({"common", "words"})
    notes = [
        _bare_note(f"solo{i}-note", frozenset(f"t{i}x{j}" for j in range(18)) | common)
        for i in range(count)
    ]
    twin = frozenset({"rebuild", "docker", "image", "host"})
    notes += [_bare_note("twin-a", twin), _bare_note("twin-b", twin)]
    notes += [
        _bare_note("ops-night-shift-a", frozenset()),
        _bare_note("ops-night-shift-b", frozenset()),
    ]
    calls = []
    real = memory_doctor._jaccard

    def counting(a, b):
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr(memory_doctor, "_jaccard", counting)
    pairs = memory_doctor.candidate_pairs(list(notes), memory_doctor.Options())

    every = len(notes) * (len(notes) - 1) // 2
    keys = {(p.a.key, p.b.key) for p in pairs}
    assert keys == {("twin-a", "twin-b"), ("ops-night-shift-a", "ops-night-shift-b")}
    assert len(calls) <= len(notes), (len(calls), every)
    calls.clear()
    assert _as_rows(_brute_force_pairs(list(notes), memory_doctor.Options())) == _as_rows(pairs)
    assert len(calls) == every


def test_candidate_index_pairs_come_row_by_row_without_holding_every_pair():
    """Notes under 10 words index every word, so 600 notes that share one word make
    every pair a candidate (179,700). They come one row at a time, in combinations
    order, so the peak allocation stays near the size of the word index: about
    0.74 MB here, against 21.8 MB when every pair was held in one set."""
    count = 600
    members = [
        _bare_note(f"n{i:03d}", frozenset({"cao", *(f"u{i}x{j}" for j in range(6))}))
        for i in range(count)
    ]
    tracemalloc.start()
    try:
        pairs = memory_doctor._group_candidates(members, 0.2, 3)
        matched = sum(
            1 for got, want in zip_longest(pairs, combinations(range(count), 2)) if got == want
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert matched == count * (count - 1) // 2
    assert peak < 4_000_000, peak


def _family_store(store: Store, count: int) -> None:
    for i in range(count):
        store.note(f"note-{i}-a", title=f"topic {i} docker image", body=_SHARED + f" {i}")
        store.note(f"note-{i}-b", title=f"topic {i} docker image", body=_SHARED + f" {i}")


def test_family_sample_is_seeded_and_written_where_asked(store, tmp_path):
    _family_store(store, 3)
    first = tmp_path / "s1.csv"
    second = tmp_path / "s2.csv"

    one = _run("--check", "families", "--sample", "4", "--sample-out", str(first))
    _run("--check", "families", "--sample", "4", "--sample-out", str(second))

    rows = list(csv.DictReader(first.open(encoding="utf-8")))
    assert len(rows) == 4
    assert first.read_bytes() == second.read_bytes()
    assert {"pair_id", "key_a", "key_b", "label"} <= set(rows[0])
    assert all(row["label"] == "" for row in rows)
    assert one["checks"]["families"]["sample"] == {"path": str(first), "size": 4, "seed": 0}


def test_family_sample_path_inside_the_memory_home_is_refused(store):
    _family_store(store, 1)
    target = store.base / "sample.csv"

    result = CliRunner().invoke(
        memory, ["doctor", "--check", "families", "--sample-out", str(target)]
    )

    assert result.exit_code != 0
    assert not target.exists()


def test_family_sample_is_written_owner_only_and_never_overwrites(tmp_path):
    target = tmp_path / "out" / "sample.csv"
    previous = os.umask(0)
    try:
        memory_doctor.write_sample(target, [])
    finally:
        os.umask(previous)

    assert target.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        memory_doctor.write_sample(target, [])
    assert target.read_text(encoding="utf-8").startswith("pair_id,")


_FORMULA_STARTS = {"eq": "=", "plus": "+", "minus": "-", "at": "@"}


def test_family_sample_quotes_free_text_cells_a_spreadsheet_would_run(store, tmp_path):
    for name, char in _FORMULA_STARTS.items():
        store.note(f"csv-cell-probe-{name}", title=f"{char}HYPERLINK(1)", body=f"{char}2+3 cells")
    store.note("csv-cell-probe-plain", title="Plain title", body="plain body")
    sample = tmp_path / "sample.csv"

    _run("--check", "families", "--sample-out", str(sample))

    rows = list(csv.DictReader(sample.open(encoding="utf-8", newline="")))
    cells: dict[str, set[str]] = {}
    for row in rows:
        for side in ("a", "b"):
            key = row[f"key_{side}"]
            cells.setdefault(key, set()).update({row[f"title_{side}"], row[f"lines_{side}"]})
    for name, char in _FORMULA_STARTS.items():
        assert cells[f"csv-cell-probe-{name}"] == {f"'{char}HYPERLINK(1)", f"'{char}2+3 cells"}
    assert cells["csv-cell-probe-plain"] == {"Plain title", "plain body"}
    # These keys start with no formula character, so their cells are as written.
    labelled = _run("--check", "families", "--labels", str(sample))["checks"]["families"]
    assert labelled["false_match_rate"]["stale_labels"] == 0
    assert labelled["false_match_rate"]["unlabelled"] == len(rows)
    # A note's lines are stripped, so a leading tab or CR reaches a cell only by other text.
    for char in ("=", "+", "-", "@", "\t", "\r"):
        assert memory_doctor._csv_cell(f"{char}1") == f"'{char}1"
    assert memory_doctor._csv_cell("a=1") == "a=1"


def test_family_sample_quotes_keys_and_scope_ids_and_reads_them_back(store, tmp_path):
    """A key or scope id may start with '-'. The sample quotes it like the text cells,
    and --labels takes the quote off again, so the labelled pair still matches its notes."""
    store.note("-lead-probe", body=_SHARED)
    store.note("lead-probe-twin", body=_SHARED)
    store.note("-sess-probe", scope="session", scope_id="-s1", body=_SHARED)
    store.note("sess-probe-twin", scope="session", scope_id="-s1", body=_SHARED)
    sample = tmp_path / "sample.csv"

    _run("--check", "families", "--sample-out", str(sample))

    rows = list(csv.DictReader(sample.open(encoding="utf-8", newline="")))
    by_scope = {row["scope"]: row for row in rows}
    assert set(by_scope) == {"global", "session"}
    assert (by_scope["global"]["key_a"], by_scope["global"]["key_b"]) == (
        "'-lead-probe",
        "lead-probe-twin",
    )
    assert by_scope["session"]["scope_id"] == "'-s1"
    assert by_scope["session"]["key_a"] == "'-sess-probe"
    for row in rows:
        row["label"] = "same"
    labels = tmp_path / "labels.csv"
    with labels.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    rate = _run("--check", "families", "--labels", str(labels))["checks"]["families"][
        "false_match_rate"
    ]

    assert rate["stale_labels"] == 0
    assert rate["labelled"] == 2
    assert rate["text"]["same"] == 2


@pytest.mark.parametrize("text", ["-x", "=1", "'-x", "'", "''", "'plain", "plain", "", "a-b"])
def test_csv_cell_quote_is_taken_off_exactly(text):
    """Reading a written cell gives the text back, a leading quote of its own included."""
    assert memory_doctor._csv_uncell(memory_doctor._csv_cell(text)) == text


def test_csv_cell_the_writer_did_not_quote_is_read_as_it_is():
    """A cell the writer did not produce (a spreadsheet dropped a quote, or an older
    sample) keeps its leading quote or formula character."""
    assert memory_doctor._csv_uncell("'plain") == "'plain"
    assert memory_doctor._csv_uncell("-x") == "-x"


def test_labels_give_a_false_match_rate_and_skip_pairs_that_no_longer_exist(store, tmp_path):
    _family_store(store, 2)
    sample = tmp_path / "sample.csv"
    _run("--check", "families", "--sample", "30", "--sample-out", str(sample))
    rows = list(csv.DictReader(sample.open(encoding="utf-8")))
    assert len(rows) >= 2
    rows[0]["label"] = "different"
    for row in rows[1:]:
        row["label"] = "same"
    gone = dict(rows[0], pair_id="deadbeef", key_a="vanished-a", key_b="vanished-b", label="same")
    labels = tmp_path / "labels.csv"
    with labels.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows([*rows, gone])

    report = _run("--check", "families", "--labels", str(labels))["checks"]["families"]

    rate = report["false_match_rate"]
    assert rate["stale_labels"] == 1
    assert rate["labelled"] == len(rows)
    assert rate["text"]["different"] == 1
    assert rate["text"]["rate"] == pytest.approx(1 / len(rows))
    assert "needs labels" not in _text("--check", "families", "--labels", str(labels))


def test_no_labels_says_needs_labels_in_text(store):
    _family_store(store, 1)

    assert "false-match rate: needs labels" in _text("--check", "families")


def _pair(key_a: str, key_b: str, *, text: bool, prefix: bool) -> memory_doctor.Pair:
    def note(key: str) -> memory_doctor.Note:
        return memory_doctor.Note(
            key=key,
            scope="global",
            scope_id=None,
            memory_type="project",
            path=Path(f"{key}.md"),
            title=key,
            first_lines=[],
            dated_entries=[],
        )

    return memory_doctor.Pair(note(key_a), note(key_b), 0.9 if text else 0.1, 3 if prefix else 0)


def _sample_options(size: int, seed: int = 0) -> memory_doctor.Options:
    return memory_doctor.Options(
        family_threshold=0.5, key_prefix_tokens=2, sample_size=size, sample_seed=seed
    )


def _mixed_pairs(text: int, prefix: int) -> list[memory_doctor.Pair]:
    pairs = [_pair(f"text-{i}-a", f"text-{i}-b", text=True, prefix=False) for i in range(text)]
    pairs += [_pair(f"kp-{i}-a", f"kp-{i}-b", text=False, prefix=True) for i in range(prefix)]
    return pairs


def test_family_sample_takes_every_text_pair_first_then_key_prefix_pairs():
    pairs = _mixed_pairs(2, 40)
    text_ids = {p.pair_id for p in pairs[:2]}

    rows = memory_doctor._sample_rows(pairs, _sample_options(30))

    assert len(rows) == 30
    assert {row["pair_id"] for row in rows[:2]} == text_ids
    assert all(row["signal"] == "key_prefix" for row in rows[2:])


def test_family_sample_with_more_text_pairs_than_its_size_holds_only_text_pairs():
    pairs = _mixed_pairs(35, 40)
    text_ids = {p.pair_id for p in pairs[:35]}

    rows = memory_doctor._sample_rows(pairs, _sample_options(30))

    assert len(rows) == 30
    assert len({row["pair_id"] for row in rows}) == 30
    assert {row["pair_id"] for row in rows} <= text_ids
    assert all(row["signal"] == "text" for row in rows)


def test_family_sample_seed_changes_only_the_random_part():
    pairs = _mixed_pairs(2, 40)

    first = memory_doctor._sample_rows(pairs, _sample_options(10, seed=0))
    again = memory_doctor._sample_rows(list(reversed(pairs)), _sample_options(10, seed=0))
    others = [memory_doctor._sample_rows(pairs, _sample_options(10, seed=s)) for s in (1, 2, 3)]

    assert first == again
    for other in others:
        assert other[:2] == first[:2]
        assert all(row["signal"] == "key_prefix" for row in other[2:])
    assert any(other[2:] != first[2:] for other in others)


def test_family_sample_counts_a_pair_with_both_signals_as_a_text_pair():
    both = _pair("both-a", "both-b", text=True, prefix=True)
    pairs = [both, *_mixed_pairs(0, 40)]

    rows = memory_doctor._sample_rows(pairs, _sample_options(5))

    assert rows[0]["pair_id"] == both.pair_id
    assert rows[0]["signal"] == "text+key_prefix"
    assert all(row["signal"] == "key_prefix" for row in rows[1:])


# =============================================================================
# Check 3: notes that never expire by accident
# =============================================================================


def test_expiry_reads_retention_from_the_code(store, monkeypatch):
    monkeypatch.setitem(cleanup_service.SCOPE_RETENTION_DAYS, "project", 5)
    store.note("young-project", scope="project", scope_id="p", dates=(_stamp(3),))
    store.note("older-project", scope="project", scope_id="p", dates=(_stamp(7),))
    store.note(
        "kept-feedback",
        scope="project",
        scope_id="p",
        memory_type="feedback",
        dates=(_stamp(70),),
    )

    report = _run("--check", "expiry")["checks"]["expiry"]

    assert report["retention_days"]["project"] == 5
    assert report["overdue"]["project"] == 1
    assert [n["key"] for n in report["overdue_notes"]] == ["older-project"]
    assert report["expiry_last_run"] == "unknown"


@pytest.mark.parametrize("project", ["global", "federated"])
def test_expiry_keeps_project_identity_in_shared_containers(store, project, monkeypatch):
    monkeypatch.setitem(cleanup_service.SCOPE_RETENTION_DAYS, "project", 90)
    store.note("old", scope="project", scope_id=project, dates=(_stamp(365),))
    store.note("bad", scope="project", scope_id=project, index_updated="2026-13-45")

    report = _run("--check", "expiry")["checks"]["expiry"]

    assert report["overdue_notes"][0]["scope_id"] == project
    assert report["unparsable_notes"][0]["scope_id"] == project
    assert report["not_in_index_notes"] == []


def test_expiry_finds_overdue_session_notes(store):
    store.note("chat-scratch", scope="session", scope_id="s-1", dates=(_stamp(20),))
    store.note("chat-fresh", scope="session", scope_id="s-1", dates=(_stamp(2),))

    report = _run("--check", "expiry")["checks"]["expiry"]

    assert report["overdue"]["session"] == 1
    assert report["overdue_notes"][0]["scope_id"] == "s-1"


def test_expiry_reports_project_notes_as_not_subject_to_expiry(store):
    store.note("old-project", scope="project", scope_id="p", dates=(_stamp(400),))
    store.note("bad-date", scope="project", scope_id="p", index_updated="2026-13-45")

    report = _run("--check", "expiry")["checks"]["expiry"]
    lines = _text("--check", "expiry").splitlines()

    assert report["retention_days"]["project"] is None
    assert "project" not in report["overdue"]
    assert report["overdue_notes"] == []
    assert report["unparsable_subject_to_expiry"] == 0
    (line,) = [text for text in lines if text.startswith("expiry:")]
    assert line.startswith(
        "expiry: retention from code: session 14 d; overdue (not yet expired): session 0; "
    )
    assert "project" not in line and "None" not in line


def test_expiry_lists_unparsable_dates_missing_index_lines_and_untimestamped_notes(store):
    store.note("bad-date", scope="project", scope_id="p", index_updated="2026-13-45")
    store.note("no-heading", dates=(), index_updated="2026-01-01T00:00:00Z")
    store.note("not-indexed", in_index=False)
    store.raw_index_line("global", "global", "- [mangled](global/mangled.md) — type:x")

    report = _run("--check", "expiry")["checks"]["expiry"]

    assert report["unparsable_index_dates"] == 1
    assert report["unparsable_notes"][0]["key"] == "bad-date"
    assert report["index_lines_not_parsed"] == 1
    assert report["not_in_index"] == 1
    assert report["not_in_index_notes"][0]["key"] == "not-indexed"
    assert report["no_timestamp"] == 1
    assert report["no_timestamp_notes"][0]["key"] == "no-heading"
    assert report["overdue"] == {"session": 0}


def test_an_unreadable_topic_file_is_counted_apart_from_notes_with_no_timestamp(store, monkeypatch):
    locked = store.note("locked-note")
    store.note("no-heading", dates=())
    refuse = [True]
    real_open = Path.open

    def guarded_open(self, mode="r", *args, **kwargs):
        if mode.startswith("r") and refuse[0] and self == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    report = _run("--check", "expiry")["checks"]["expiry"]
    text = _text("--check", "expiry")

    assert report["unreadable"] == 1
    assert report["unreadable_notes"] == [
        {"key": "locked-note", "scope": "global", "scope_id": None}
    ]
    assert report["no_timestamp"] == 1
    assert [n["key"] for n in report["no_timestamp_notes"]] == ["no-heading"]
    assert "notes with no timestamp 1; unreadable notes 1;" in text
    refuse[0] = False
    assert "unreadable notes" not in _text("--check", "expiry")
    assert _run("--check", "expiry")["checks"]["expiry"]["unreadable"] == 0


def test_expiry_keeps_the_previous_scope_at_an_unknown_index_heading(store):
    """The sweep ignores a ``## `` heading that names no scope and keeps reading the
    entries below it under the previous scope; the doctor reads the index the same way."""
    store.note("first-global")
    store.note("under-pinned", in_index=False)
    store.raw_index_line(
        "global",
        "Pinned",
        "- [under-pinned](global/under-pinned.md) — type:project tags: ~10tok updated:2026-13-45",
    )
    store.note("chat-fresh", scope="session", scope_id="s-1", dates=(_stamp(2),))
    store.note("old-chat", scope="session", scope_id="s-1", dates=(_stamp(20),), in_index=False)
    store.raw_index_line(
        "global",
        "Archive",
        f"- [old-chat](session/s-1/old-chat.md) — type:project tags: ~10tok updated:{_stamp(20)}",
    )
    index = store.base / "global" / "wiki" / "index.md"
    swept = cleanup_service._find_expired_entries(index, NOW)

    report = _run("--check", "expiry")["checks"]["expiry"]

    assert [(e["key"], e["scope"]) for e in swept] == [("old-chat", "session")]
    assert [(n["key"], n["scope"]) for n in report["overdue_notes"]] == [("old-chat", "session")]
    assert report["not_in_index_notes"] == []
    assert report["unparsable_notes"] == [
        {
            "key": "under-pinned",
            "scope": "global",
            "scope_id": None,
            "type": "project",
            "subject_to_expiry": False,
        }
    ]


# =============================================================================
# Check 4: recall cost and repeats
# =============================================================================


def test_recall_without_size_or_session_fields_is_not_measurable(store):
    store.audit(
        "2026-01-02",
        [
            "- 2026-01-02T00:00:00Z [memory_recalled] scope=project — `second`",
            "- 2026-01-02T00:00:01Z [memory_stored] scope=global — `stored`",
        ],
    )

    report = _run("--check", "recall")["checks"]["recall"]
    text = _text("--check", "recall")

    assert report["recall_events"] == 1
    assert report["result_bytes"] == "not measurable from the audit log"
    assert report["repeats"] == "not measurable from the audit log"
    assert "result bytes: not measurable from the audit log" in text


def test_recall_bytes_and_repeats_when_the_log_has_them(store):
    lines = [
        f"- 2026-01-02T00:00:0{i}Z [memory_recalled] query={q} result_bytes={b} "
        f"session_id={s} — `r`"
        for i, (q, b, s) in enumerate(
            [("a", 100, "s1"), ("a", 200, "s1"), ("b", 300, "s1"), ("a", 400, "s2")]
        )
    ]
    store.audit("2026-01-02", lines)

    report = _run("--check", "recall")["checks"]["recall"]

    assert report["result_bytes"]["median"] == 250
    assert report["result_bytes"]["p90"] == 400
    assert report["repeats"]["repeated"] == 1
    assert report["repeats"]["share"] == pytest.approx(0.25)


def test_recall_with_no_audit_log_says_events_are_not_measurable(store):
    report = _run("--check", "recall")["checks"]["recall"]

    assert report["recall_events"] == "not measurable from the audit log"
    assert report["result_bytes"] == "not measurable from the audit log"


def test_recall_events_are_not_measurable_when_the_log_has_no_recall_lines(store):
    """CAO writes no [memory_recalled] event, so a real log gives no count, not a measured 0."""
    store.audit(
        "2026-01-02",
        [
            "- 2026-01-02T00:00:00Z [memory_stored] scope=global — `x`",
            "- 2026-01-02T00:00:01Z [memory_compiled] scope=global — `y`",
        ],
    )

    report = _run("--check", "recall")["checks"]["recall"]
    text = _text("--check", "recall")

    assert report["audit_files"] == 1
    assert report["recall_events"] == "not measurable from the audit log"
    assert "recall: events not measurable from the audit log;" in text


def test_save_counts_come_from_files_and_db_and_say_both_when_they_differ(store):
    store.note("two-saves", dates=(_stamp(3), _stamp(2)))
    store.note("file-only", db=False)
    store.audit(
        "2026-01-02",
        ["- 2026-01-02T00:00:00Z [memory_stored] scope=global — `x`"] * 9,
    )

    saves = _run("--check", "recall")["checks"]["recall"]["saves"]
    text = _text("--check", "recall")

    assert saves["files"] == {"notes": 2, "entries": 3}
    assert saves["db"]["metadata_rows"] == 1
    assert saves["differ"] is True
    assert "audit" not in json.dumps(saves)
    assert "files 2 notes" in text and "db 1 rows" in text


def test_vault_rows_are_not_counted_as_native_notes(store):
    """Vault rows have no topic file under the memory home; the doctor counts native rows only."""
    store.note("conductor-resume-shared")
    store.note("read-once", access_count=1)
    store.vault_row("conductor-resume-shared", access_count=7)
    store.vault_row("vault-only", access_count=3)

    report = _run("--check", "state", "--check", "recall", "--check", "usage")["checks"]
    text = _text("--check", "recall")

    saves = report["recall"]["saves"]
    assert saves["db"]["metadata_rows"] == 2
    assert saves["differ"] is False
    assert "(they differ)" not in text
    assert report["usage"]["returned"] == {"notes": 1, "never": 1, "access_sum": 1}
    (state,) = report["state"]["notes"]
    assert state["key"] == "conductor-resume-shared"
    assert state["access_count"] == 0
    assert state["last_read"] is None


# =============================================================================
# Check 5: handed out vs returned vs opened
# =============================================================================


def test_usage_counts_briefed_and_returned_and_opened_is_not_measurable(store):
    store.note("read-often", access_count=4)
    store.note("read-once", access_count=1)
    store.note("never-read")
    store.sql(
        "insert into memory_briefing_records (terminal_id, record_json, created_at) values (?,?,?)",
        (
            "t1",
            json.dumps({"briefed": [{"key": "read-often"}, {"key": "never-read"}]}),
            _stamp(0),
        ),
    )
    store.sql(
        "insert into memory_briefing_records (terminal_id, record_json, created_at) values (?,?,?)",
        ("t2", json.dumps({"briefed": [{"key": "read-often"}]}), _stamp(0)),
    )

    report = _run("--check", "usage")["checks"]["usage"]
    text = _text("--check", "usage")

    assert report["briefed"] == {"records": 2, "items": 3, "distinct_keys": 2, "unreadable": 0}
    assert report["returned"] == {"notes": 2, "never": 1, "access_sum": 5}
    assert report["opened"] == {"status": "not measurable yet", "count": None}
    assert "opened: not measurable yet" in text


def _switch_usage_receipts(value: bool) -> None:
    from cli_agent_orchestrator.services import settings_service

    settings_service.set_memory_setting("usage_receipt.enabled", value)


def _usage_event(store, kind: str, *notes: tuple, days: float = 0, **fields) -> None:
    created = (NOW - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S.000000")
    with closing_transaction(sqlite3.connect(store.db_path)) as connection:
        event_id = connection.execute(
            "insert into memory_usage_events "
            "(kind, terminal_id, origin, query_mark, result_bytes, result_count, outcome, "
            "created_at) values (?,?,?,?,?,?,?,?)",
            (
                kind,
                fields.get("terminal", "abcdef12"),
                fields.get("origin", "local"),
                fields.get("mark"),
                fields.get("size"),
                fields.get("count", 1),
                "ok",
                created,
            ),
        ).lastrowid
        for position, (key, scope, scope_id, source_kind) in enumerate(notes, start=1):
            connection.execute(
                "insert into memory_usage_notes "
                "(event_id, position, key, scope, scope_id, source_kind) values (?,?,?,?,?,?)",
                (event_id, position, key, scope, scope_id, source_kind),
            )


def test_usage_reports_opened_notes_from_the_receipts(store):
    from cli_agent_orchestrator.services.memory_usage_receipt import stored_scope_id

    _switch_usage_receipts(True)
    store.note("kept")
    store.note("in-session", scope="session", scope_id="blue-session")
    store.note("in-project", scope="project", scope_id="proj-1")
    _usage_event(store, "opened", ("kept", "global", None, "native"), days=3)
    _usage_event(store, "opened", ("kept", "global", None, "native"), origin="remote")
    _usage_event(
        store,
        "opened",
        ("in-session", "session", stored_scope_id("session", "blue-session"), "native"),
    )
    _usage_event(store, "opened", ("in-project", "project", "proj-1", "native"))
    _usage_event(store, "opened", ("kept", "project", "proj-1", "native"))  # no such note
    _usage_event(store, "opened", ("in-vault", "global", None, "vault"))  # not checked
    _usage_event(store, "opened", ("", "global", None, "native"))  # forgotten
    _usage_event(store, "gap", count=4)
    _usage_event(store, "gap", count=1)
    _usage_event(store, "recall_served", ("kept", "global", None, "native"), days=9)

    opened = _run("--check", "usage")["checks"]["usage"]["opened"]
    text = _text("--check", "usage")

    assert opened == {
        "status": "measured",
        "count": 7,
        "notes": 5,
        "remote": 1,
        "forgotten": 1,
        "missing": 1,
        "lost": 5,
        "since": _stamp(3),
    }
    assert (
        f"opened: 7 times, 5 notes, since {_stamp(3)} (1 from remote nodes, 1 of forgotten notes, "
        "1 notes no longer exist, at least 5 receipts of any kind lost; not counted: "
        "cao memory show, "
        "the web page, memory_related and memory_map)" in text
    )


def test_usage_opened_is_zero_only_when_receipts_are_on(store):
    store.note("kept")
    unmeasured = {"status": "not measurable yet", "count": None}
    assert _run("--check", "usage")["checks"]["usage"]["opened"] == unmeasured

    _switch_usage_receipts(True)
    opened = _run("--check", "usage")["checks"]["usage"]["opened"]
    assert (opened["status"], opened["count"], opened["since"]) == ("measured", 0, None)
    assert "opened: 0 times, 0 notes (" in _text("--check", "usage")

    _usage_event(store, "opened", ("kept", "global", None, "native"))
    _switch_usage_receipts(False)  # what was recorded still counts
    assert _run("--check", "usage")["checks"]["usage"]["opened"]["count"] == 1

    store.sql("drop table memory_usage_notes")
    store.sql("drop table memory_usage_events")
    _switch_usage_receipts(True)
    assert _run("--check", "usage")["checks"]["usage"]["opened"] == unmeasured


def test_usage_with_an_unreadable_briefing_record_still_reports(store):
    store.note("read-once", access_count=1)
    store.sql(
        "insert into memory_briefing_records (terminal_id, record_json, created_at) values (?,?,?)",
        ("t1", "{not json", _stamp(0)),
    )

    report = _run("--check", "usage")["checks"]["usage"]

    assert report["briefed"]["records"] == 1
    assert report["briefed"]["unreadable"] == 1
    assert report["returned"]["notes"] == 1


def test_entry_timestamps_follow_the_recall_parser_heading_rule(store):
    """#1859: a heading is an entry only when it starts with its timestamp."""
    store.note("time-later", dates=(), body="## Status (2026-01-02T03:04:05Z)\nbody text")
    store.note("entry-word", dates=(), body="## Entry 2026-01-02T03:04:05Z\nbody text")
    store.note("minute-stamp", dates=(), body="### 2026-01-02T03:04Z note\nbody text")

    report = _run("--check", "expiry", "--check", "recall")["checks"]

    untimed = {n["key"] for n in report["expiry"]["no_timestamp_notes"]}
    assert untimed == {"time-later", "entry-word"}
    assert report["recall"]["saves"]["files"] == {"notes": 3, "entries": 1}


# =============================================================================
# Refusal and error paths
# =============================================================================


def _invoke(*args: str):
    return CliRunner().invoke(memory, ["doctor", *args])


def test_fixtures_and_a_check_together_are_refused(store):
    store.note("alpha-note")

    result = _invoke("--fixtures", "--check", "state")

    assert result.exit_code == 2
    assert "Run --fixtures and --check separately." in result.output
    assert "DRY-RUN" not in result.output and "state notes" not in result.output


def test_sample_out_without_the_families_check_is_refused(store, tmp_path):
    _family_store(store, 1)
    target = tmp_path / "sample.csv"

    result = _invoke("--check", "state", "--sample-out", str(target))

    assert result.exit_code == 2
    assert "--sample-out needs --check families (or all)." in result.output
    assert not target.exists()


def test_sample_out_naming_an_existing_file_is_refused_and_leaves_it(store, tmp_path):
    _family_store(store, 1)
    target = tmp_path / "sample.csv"
    target.write_text("keep me\n", encoding="utf-8")

    result = _invoke("--check", "families", "--sample-out", str(target))

    assert result.exit_code == 2
    assert "--sample-out must name a new file." in result.output
    assert target.read_text(encoding="utf-8") == "keep me\n"


def test_sample_out_inside_the_database_folder_is_refused(store):
    _family_store(store, 1)
    target = store.db_path.parent / "sample.csv"

    result = _invoke("--check", "families", "--sample-out", str(target))

    assert result.exit_code == 2
    assert "outside the memory home and the database folder" in result.output
    assert not target.exists()


def test_a_sample_that_cannot_be_written_is_an_error_not_a_traceback(store, tmp_path):
    """The sample's folder is a regular file: making the folder fails (as root too)."""
    _family_store(store, 1)
    blocker = tmp_path / "afile"
    blocker.write_text("not a folder\n", encoding="utf-8")
    target = blocker / "sample.csv"

    result = _invoke("--check", "families", "--sample-out", str(target))

    assert result.exit_code == 1, result.output
    assert "Error: cannot write the sample:" in result.output
    assert not target.exists()
    assert blocker.read_text(encoding="utf-8") == "not a folder\n"


def _labels_file(tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "labels.csv"
    if kind == "not-utf8":
        path.write_bytes(b"key_a,key_b,label\n\xff\xfe,b,same\n")
    elif kind == "malformed":
        # One cell over the csv module's field limit: the reader raises csv.Error.
        path.write_text("key_a,key_b,label\n" + "x" * 200_000 + ",b,same\n", encoding="utf-8")
    else:
        path.write_text("key_a,key_b,label\na,b,same\n", encoding="utf-8")
        real_open = Path.open

        def refusing_open(self, *args, **kwargs):
            if self == path:
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", refusing_open)
    return path


@pytest.mark.parametrize("kind", ["not-utf8", "malformed", "unreadable"])
def test_a_labels_file_that_cannot_be_read_is_an_input_error(store, tmp_path, monkeypatch, kind):
    _family_store(store, 1)
    labels = _labels_file(tmp_path, kind, monkeypatch)

    result = _invoke("--check", "families", "--labels", str(labels))

    assert result.exit_code == 1
    assert f"cannot read labels file {labels}" in result.output
    assert isinstance(result.exception, SystemExit)  # a clean refusal, not a traceback


@pytest.mark.parametrize("missing", ["key_a", "key_b", "label"])
def test_a_labels_file_without_a_needed_column_is_an_input_error(store, tmp_path, missing):
    _family_store(store, 1)
    columns = [c for c in ("pair_id", "scope", "key_a", "key_b", "signal", "label") if c != missing]
    labels = tmp_path / "labels.csv"
    with labels.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerow({c: "same" if c == "label" else "note-0-a" for c in columns})

    result = _invoke("--check", "families", "--labels", str(labels))

    assert result.exit_code == 1
    assert "labels file needs key_a, key_b and label columns" in result.output


@pytest.mark.parametrize("failure", ["not-a-database", "open-fails"])
def test_an_unreadable_database_is_reported_as_unreadable(store, monkeypatch, failure):
    store.note("night-handoff", access_count=3)
    if failure == "not-a-database":
        store.db_path.write_bytes(b"this is not an sqlite file\n" * 64)
    else:

        def refuse(_path):
            raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(memory_doctor, "_connect_read_only", refuse)

    report = _run("--check", "state", "--check", "recall", "--check", "usage")
    text = _text("--check", "recall")

    assert report["store"]["db"] == "unreadable"
    assert report["store"]["relationships"] == "unreadable"
    assert report["checks"]["recall"]["saves"]["db"]["metadata_rows"] is None
    assert report["checks"]["recall"]["saves"]["differ"] is False
    assert report["checks"]["usage"]["returned"]["notes"] is None
    assert report["checks"]["state"]["notes"][0]["access_count"] is None
    assert "db=unreadable" in text and "db n/a rows" in text


def test_a_compiled_topic_counts_only_canonical_entry_headings(store):
    """A cao-compiled topic splits on exact ``## <ISO>`` headings only, as recall does."""
    path = store.note("compiled-topic", dates=())
    header = path.read_text(encoding="utf-8").splitlines()[0]
    path.write_text(
        "\n".join(
            [
                header,
                "<!-- cao-compiled: 2026-01-03T00:00:00Z entries=2 -->",
                "",
                "# compiled-topic",
                "",
                "## 2026-01-02T03:04:05Z",
                "first entry",
                "",
                "## 2026-01-01T03:04:05Z (edited)",
                "body text, not an entry, in a compiled topic",
                "",
            ]
        ),
        encoding="utf-8",
    )
    legacy = store.note("legacy-topic", dates=())
    legacy.write_text(
        legacy.read_text(encoding="utf-8") + "## 2026-01-01T03:04:05Z (edited)\nan entry\n",
        encoding="utf-8",
    )

    report = _run("--check", "recall", "--check", "expiry")["checks"]

    assert report["recall"]["saves"]["files"] == {"notes": 2, "entries": 2}
    assert report["expiry"]["no_timestamp"] == 0


def test_unparsable_index_dates_count_only_the_ones_expiry_would_reach(store):
    store.note("bad-session", scope="session", scope_id="s", index_updated="2026-13-45")
    store.note("bad-project", scope="project", scope_id="p", index_updated="2026-13-45")
    store.note(
        "bad-feedback",
        scope="session",
        scope_id="s",
        memory_type="feedback",
        index_updated="yesterday",
    )
    store.note("bad-global", index_updated="2026-01-01")

    report = _run("--check", "expiry")["checks"]["expiry"]

    flags = {n["key"]: n["subject_to_expiry"] for n in report["unparsable_notes"]}
    assert flags == {
        "bad-session": True,
        "bad-project": False,
        "bad-feedback": False,
        "bad-global": False,
    }
    assert report["unparsable_index_dates"] == 4
    assert report["unparsable_subject_to_expiry"] == 1


def test_recall_reports_the_receipts_beside_the_audit_log(store):
    _switch_usage_receipts(True)
    store.audit(
        "2026-01-02",
        ["- 2026-01-02T00:00:00Z [memory_recalled] query=a result_bytes=9 session_id=s — `r`"],
    )
    recalls = [
        # (terminal, origin, mark, size, count)
        ("abcdef12", "local", "m1", 100, 2),
        ("abcdef12", "local", "m1", 200, 1),  # asked again
        ("abcdef12", "local", "m1", 300, 1),  # and again
        ("abcdef12", "local", "m2", 400, 0),
        ("12345678", "local", "m1", 500, 1),  # another terminal
        ("abcdef12", "remote", "m1", 600, 0),  # only a claim to be that terminal
        (None, "local", None, 700, 0),  # no mark, so never a repeat
        (None, "local", None, 800, 1),
    ]
    for number, (terminal, origin, mark, size, count) in enumerate(recalls):
        fields = {"terminal": terminal, "origin": origin, "mark": mark, "size": size}
        _usage_event(store, "recall_served", days=number, count=count, **fields)
    _usage_event(store, "opened", ("kept", "global", None, "native"), days=30, size=9000)
    _usage_event(store, "gap", count=4)

    report = _run("--check", "recall")["checks"]["recall"]
    text = _text("--check", "recall")

    assert report["recall_events"] == 1  # the log's own count, not added to the receipts
    assert report["result_bytes"]["median"] == 9
    assert report["receipts"] == {
        "status": "measured",
        "recalls": 8,
        "empty": {"recalls": 3, "share": 3 / 8},
        "result_bytes": {"events_with_size": 8, "median": 450, "p90": 800},
        "repeats": {"with_mark": 6, "repeated": 2, "share": 2 / 6},
        "remote": 1,
        "lost": 4,
        "since": _stamp(7),
    }
    assert (
        f"recall receipts: 8 recalls since {_stamp(7)}; result bytes: median 450, p90 800; "
        "empty: 38% (3 of 8); repeats within a terminal: at least 33% (2 of 6); "
        "1 from remote nodes; at least 4 receipts of any kind lost" in text
    )


def test_a_large_median_size_prints_as_plain_digits(store):
    """Both recall lines: the receipts and the audit log. ``:g`` printed 1.23457e+06."""
    _switch_usage_receipts(True)
    for size in (1_234_567, 1_234_568):
        _usage_event(store, "recall_served", terminal="ab12cd34", origin="local", size=size)
    store.audit(
        "2026-01-02",
        [
            f"- 2026-01-02T00:00:0{i}Z [memory_recalled] query=q result_bytes={size} "
            "session_id=s1 — `r`"
            for i, size in enumerate((2_345_678, 2_345_679))
        ],
    )

    text = _text("--check", "recall")

    assert "result bytes: median 1234567.5, p90 1234568;" in text  # receipts
    assert "median 2345678.5, p90 2345679" in text  # audit log
    assert "e+0" not in text


def test_recall_receipts_are_measured_only_when_there_can_be_some(store):
    unmeasured = {"status": "not measurable yet", "recalls": None}
    assert _run("--check", "recall")["checks"]["recall"]["receipts"] == unmeasured
    assert "recall receipts: not measurable yet" in _text("--check", "recall")

    _switch_usage_receipts(True)
    receipts = _run("--check", "recall")["checks"]["recall"]["receipts"]
    assert (receipts["status"], receipts["recalls"], receipts["since"]) == ("measured", 0, None)
    assert (receipts["empty"], receipts["result_bytes"], receipts["repeats"]) == (None, None, None)
    assert (
        "recall receipts: 0 recalls; result bytes: n/a; empty: n/a; "
        "repeats within a terminal: n/a; 0 from remote nodes" in _text("--check", "recall")
    )

    _usage_event(store, "recall_served", count=0)
    _switch_usage_receipts(False)  # what was recorded still counts
    receipts = _run("--check", "recall")["checks"]["recall"]["receipts"]
    assert (receipts["recalls"], receipts["empty"]["share"]) == (1, 1.0)

    store.sql("drop table memory_usage_events")
    _switch_usage_receipts(True)
    assert _run("--check", "recall")["checks"]["recall"]["receipts"] == unmeasured
