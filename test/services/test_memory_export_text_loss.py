"""Regression tests for #1859: export drops the text above a timed heading.

A note with no canonical ``## <ISO-ts>Z`` entry heading whose body has a
heading with a time in it (``## Status (2026-01-02T03:04Z)``) used to export
from the end of that timestamp: everything above the heading was lost and
the body started with ``)``. Every fixture here is synthetic.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import frontmatter
import pytest
from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.services.memory_archive.okf import OkfArchiveBackend
from cli_agent_orchestrator.services.memory_service import MemoryService

DELTA_BODY_LINES = [
    "Delta summary paragraph. It sits above the status heading.",
    "",
    "## Status (2026-01-02T03:04Z)",
    "",
    "Delta status line one.",
    "Delta status line two.",
]
DELTA_BODY = "\n".join(DELTA_BODY_LINES)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _service(base: Path, name: str) -> MemoryService:
    engine = create_engine(
        f"sqlite:///{base / f'{name}.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    return MemoryService(base_dir=base / f"{name}-memory", db_engine=engine)


def _replace_body(svc: MemoryService, key: str, body: str) -> Path:
    """Keep the stored H1 and header comment; replace everything below them."""
    path = svc.get_wiki_path("global", None, key)
    head = path.read_text(encoding="utf-8").split("\n## ", 1)[0].rstrip("\n")
    path.write_text(f"{head}\n\n{body}\n", encoding="utf-8")
    return path


def _bundle_body(path: Path) -> tuple[dict[str, Any], list[str]]:
    post = frontmatter.loads(path.read_text(encoding="utf-8"))
    return post.metadata, post.content.splitlines()


@pytest.fixture
def round_trip(tmp_path: Path) -> dict[str, Any]:
    """Export a synthetic scope with history and import it into an empty home."""
    source = _service(tmp_path, "source")
    _run(
        source.store(
            content="placeholder",
            scope="global",
            key="rt-delta",
            occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
    )
    _replace_body(source, "rt-delta", DELTA_BODY)
    for when, text in (
        (datetime(2026, 3, 1, tzinfo=timezone.utc), "Eps first entry."),
        (datetime(2026, 6, 1, tzinfo=timezone.utc), "Eps second entry."),
    ):
        _run(source.store(content=text, scope="global", key="rt-eps", occurred_at=when))
    _run(source.store(content="Zeta links out.", scope="global", key="rt-zeta"))
    zeta = source.get_wiki_path("global", None, "rt-zeta")
    zeta.write_text(
        zeta.read_text(encoding="utf-8").rstrip("\n")
        + "\n\n## See Also\n- [rt-eps](../global/rt-eps.md)\n",
        encoding="utf-8",
    )

    dest = tmp_path / "bundle"
    export = OkfArchiveBackend(source).export_bundle("global", None, dest, True, False)
    assert export.exported == 3

    imported = _service(tmp_path, "imported")
    report = OkfArchiveBackend(imported).import_bundle(dest, "global", "skip", False)
    assert report.imported == 3
    recalled = {m.key: m for m in _run(imported.recall(scope="global", limit=10, scan_all=True))}
    return {"source": source, "dest": dest, "imported": imported, "recalled": recalled}


class TestRoundTrip:
    def test_bundle_keeps_every_line_above_and_in_the_timed_heading(self, round_trip):
        meta, lines = _bundle_body(round_trip["dest"] / "rt-delta.md")

        for line in DELTA_BODY_LINES:
            if line:
                assert line in lines
        assert ")" not in lines
        assert meta["description"] == "Delta summary paragraph."

    def test_import_keeps_every_body_line(self, round_trip):
        content = round_trip["recalled"]["rt-delta"].content.splitlines()
        wiki = (
            round_trip["imported"]
            .get_wiki_path("global", None, "rt-delta")
            .read_text(encoding="utf-8")
            .splitlines()
        )

        for line in DELTA_BODY_LINES:
            if line:
                assert line in content
                assert line in wiki
        assert ")" not in content

    def test_updated_date_survives(self, round_trip):
        meta, _ = _bundle_body(round_trip["dest"] / "rt-eps.md")

        assert meta["timestamp"] == datetime(2026, 6, 1, tzinfo=timezone.utc)
        assert round_trip["recalled"]["rt-eps"].updated_at == datetime(
            2026, 6, 1, tzinfo=timezone.utc
        )

    def test_created_is_never_later_than_updated(self, round_trip):
        # rt-delta has no entry heading and its file is written after its
        # store, so the file mtime is later than the index date (#1859 F4).
        meta, _ = _bundle_body(round_trip["dest"] / "rt-delta.md")
        recalled = {
            m.key: m
            for m in _run(round_trip["source"].recall(scope="global", limit=10, scan_all=True))
        }

        assert meta["created"] <= meta["timestamp"]
        assert meta["timestamp"] == datetime(2026, 1, 1, tzinfo=timezone.utc)
        assert recalled["rt-delta"].created_at <= recalled["rt-delta"].updated_at

    @pytest.mark.xfail(
        strict=True,
        reason="by design: import treats `created` as informational "
        "(docs/issues/345-okf-export-import/design.md:133)",
    )
    def test_created_date_is_carried(self, round_trip):
        assert round_trip["recalled"]["rt-eps"].created_at == datetime(
            2026, 3, 1, tzinfo=timezone.utc
        )

    @pytest.mark.xfail(
        strict=True,
        reason="by design: import does not read history/, history collapses "
        "(docs/issues/345-okf-export-import/design.md:277-278)",
    )
    def test_older_entries_are_carried(self, round_trip):
        assert (round_trip["dest"] / "history" / "rt-eps.md").exists()
        wiki = (
            round_trip["imported"]
            .get_wiki_path("global", None, "rt-eps")
            .read_text(encoding="utf-8")
        )
        assert "Eps first entry." in wiki

    @pytest.mark.xfail(
        strict=True,
        reason="by design: See-Also is export-only in PR 1 "
        "(docs/issues/345-okf-export-import/design.md:135)",
    )
    def test_see_also_link_is_carried(self, round_trip):
        _, lines = _bundle_body(round_trip["dest"] / "rt-zeta.md")
        assert "- [rt-eps](rt-eps.md)" in lines
        wiki = (
            round_trip["imported"]
            .get_wiki_path("global", None, "rt-zeta")
            .read_text(encoding="utf-8")
        )
        assert "rt-eps" in wiki


class TestDeriveDescription:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            (")\n\nDelta status line one.", "Delta status line one."),
            ("## Overview\n### Detail\n", ""),
            ("", ""),
            ("- [x](x.md)\n...\n--\nReal text here", "Real text here"),
            ("Plain first line. Second sentence.", "Plain first line."),
        ],
        ids=["leading-paren", "only-headings", "empty", "punctuation-lines", "unchanged"],
    )
    def test_never_returns_a_line_without_word_characters(self, body, expected):
        result = OkfArchiveBackend._derive_description(body)

        assert result == expected
        assert result == "" or re.search(r"\w", result)


def _topic(tmp_path: Path, key: str, body: str) -> Path:
    path = tmp_path / "global" / "wiki" / "global" / f"{key}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# {key}\n"
        f"<!-- id: {uuid.uuid4()} | scope: global | type: reference | tags: split -->\n"
        f"\n{body}\n",
        encoding="utf-8",
    )
    return path


def _split(tmp_path: Path, key: str, body: str) -> tuple[Any, Any, str]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'split.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    path = _topic(tmp_path, key, body)
    text = path.read_text(encoding="utf-8")
    entry = {
        "key": key,
        "scope": "global",
        "scope_id": None,
        "memory_type": "reference",
        "tags": "split",
        "updated_at": "2026-11-14T05:54:00Z",
        "relative_path": f"global/{key}.md",
    }
    memory, split = MemoryService(tmp_path, engine)._parse_wiki_file_with_split(path, text, entry)
    return memory, split, text


class TestSplit:
    def test_time_inside_a_heading_is_body_not_an_entry(self, tmp_path):
        memory, split, text = _split(tmp_path, "timed-heading", DELTA_BODY)

        assert memory is not None and split is not None
        assert split.latest_section == DELTA_BODY
        assert memory.content == DELTA_BODY
        assert split.history_range is None
        assert text[split.latest_start :].strip() == DELTA_BODY
        # No entry heading: the dates fall back to the index entry.
        assert memory.updated_at == datetime(2026, 11, 14, 5, 54, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        ("heading", "expected"),
        [
            ("## 2026-11-14T05:53Z", "body one"),
            ("### 2026-11-14T05:53Z", "body one"),
            ("## 2026-11-14T05:53Z (edited)", "(edited)\nbody one"),
        ],
        ids=["bare-minute", "bare-level-3", "time-first-with-note"],
    )
    def test_heading_that_starts_with_the_time_is_still_an_entry(self, tmp_path, heading, expected):
        memory, split, _ = _split(tmp_path, "lenient-entry", f"Preamble.\n{heading}\nbody one")

        assert memory is not None and split is not None
        assert memory.content == expected
        assert split.latest_section == expected
        assert memory.created_at == datetime(2026, 11, 14, 5, 53, tzinfo=timezone.utc)
        assert memory.updated_at == datetime(2026, 11, 14, 5, 53, tzinfo=timezone.utc)

    def test_two_lenient_entries_keep_their_history_range(self, tmp_path):
        body = "## 2026-11-13T01:00Z\nolder\n\n## 2026-11-14T05:53Z\nnewer"
        memory, split, text = _split(tmp_path, "lenient-two", body)

        assert memory is not None and split is not None
        assert split.latest_section == "newer"
        assert split.history_range is not None
        start, end = split.history_range
        assert text[start:end].strip() == "## 2026-11-13T01:00Z\nolder"
        assert memory.created_at == datetime(2026, 11, 13, 1, 0, tzinfo=timezone.utc)

    def test_canonical_note_is_unchanged(self, tmp_path):
        body = (
            "## 2026-01-01T00:00:00Z\nfirst\n\n"
            "## 2026-02-01T00:00:00Z\nIntro.\n## Status (2026-01-02T03:04Z)\ndetail"
        )
        memory, split, text = _split(tmp_path, "canonical", body)

        assert memory is not None and split is not None
        assert split.latest_section == "Intro.\n## Status (2026-01-02T03:04Z)\ndetail"
        assert memory.content == split.latest_section
        start, end = split.history_range
        assert text[start:end].strip() == "## 2026-01-01T00:00:00Z\nfirst"
        assert memory.created_at == datetime(2026, 1, 1, tzinfo=timezone.utc)
        assert memory.updated_at == datetime(2026, 2, 1, tzinfo=timezone.utc)


class TestImportReportCounters:
    """#1859 items 2 and 3: the import says when created dates and history are not carried."""

    @staticmethod
    def _bundle(tmp_path: Path, *, two_entries: bool, include_history: bool) -> Path:
        source = _service(tmp_path, "counters-source")
        dates = [datetime(2026, 3, 1, tzinfo=timezone.utc)]
        if two_entries:
            dates.append(datetime(2026, 6, 1, tzinfo=timezone.utc))
        for index, when in enumerate(dates):
            _run(
                source.store(
                    content=f"Counter entry {index}.",
                    scope="global",
                    key="rt-counter",
                    occurred_at=when,
                )
            )
        dest = tmp_path / "counter-bundle"
        OkfArchiveBackend(source).export_bundle("global", None, dest, include_history, False)
        return dest

    @staticmethod
    def _import_cli(tmp_path: Path, dest: Path, *extra: str) -> str:
        from unittest.mock import patch

        from click.testing import CliRunner

        from cli_agent_orchestrator.cli.commands.memory import import_cmd

        target = _service(tmp_path, "counters-target")
        with patch(
            "cli_agent_orchestrator.cli.commands.memory._get_memory_service",
            return_value=target,
        ):
            result = CliRunner().invoke(import_cmd, [str(dest), "--scope", "global", *extra])
        assert result.exit_code == 0, result.output
        return result.output

    def test_reports_created_and_history_not_carried(self, tmp_path):
        dest = self._bundle(tmp_path, two_entries=True, include_history=True)
        assert (dest / "history" / "rt-counter.md").exists()

        report = OkfArchiveBackend(_service(tmp_path, "counters-direct")).import_bundle(
            dest, "global", "skip", False
        )
        output = self._import_cli(tmp_path, dest)

        assert report.imported == 1
        assert report.created_not_carried == 1
        assert report.history_not_imported == 1
        assert "  created dates not carried: 1\n" in output
        assert "  history files not imported: 1\n" in output

    def test_dry_run_reports_the_same_counts(self, tmp_path):
        dest = self._bundle(tmp_path, two_entries=True, include_history=True)

        output = self._import_cli(tmp_path, dest, "--dry-run")

        assert "DRY RUN" in output
        assert "  created dates not carried: 1\n" in output
        assert "  history files not imported: 1\n" in output

    def test_no_lines_when_nothing_is_lost(self, tmp_path):
        dest = self._bundle(tmp_path, two_entries=False, include_history=False)

        report = OkfArchiveBackend(_service(tmp_path, "counters-direct")).import_bundle(
            dest, "global", "skip", False
        )
        output = self._import_cli(tmp_path, dest)

        assert report.imported == 1
        assert report.created_not_carried == 0
        assert report.history_not_imported == 0
        assert "created dates not carried" not in output
        assert "history files not imported" not in output


# The header line does not match the topic header shape (here the tags field is
# missing). Before #1859 the wide timed-heading match made such a note visible.
MALFORMED_HEADER = "<!-- id: {id} | scope: global | type: reference -->"
# The header line has the shape, but its type is not a MemoryType. Before #1859
# this raised a ValidationError out of recall; it must stay invisible, not raise.
INVALID_TYPE_HEADER = "<!-- id: {id} | scope: global | type: bogus | tags: hand -->"


def _bad_topic(path: Path, key: str, header: str, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {key}\n{header.format(id=uuid.uuid4())}\n\n{body}\n", encoding="utf-8")


def _parse(tmp_path: Path, key: str, header: str, body: str) -> tuple[Any, Any]:
    path = tmp_path / "global" / "wiki" / "global" / f"{key}.md"
    _bad_topic(path, key, header, body)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'bad.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    entry = {
        "key": key,
        "scope": "global",
        "scope_id": None,
        "memory_type": "reference",
        "tags": "split",
        "updated_at": "2026-11-14T05:54:00Z",
        "relative_path": f"global/{key}.md",
    }
    return MemoryService(tmp_path, engine)._parse_wiki_file_with_split(
        path, path.read_text(encoding="utf-8"), entry
    )


class TestHeaderInvalidTimedHeading:
    """#1859 F3: a note whose header line is not a topic header and whose only
    timed heading has the time later in it (``## Status (<ts>)``) was visible
    before the narrowing. It must stay visible and keep every body line."""

    def test_parse_keeps_the_whole_body(self, tmp_path):
        memory, split = _parse(tmp_path, "bad-header", MALFORMED_HEADER, DELTA_BODY)

        assert memory is not None and split is not None
        assert memory.content == DELTA_BODY
        assert split.latest_section == DELTA_BODY
        assert split.history_range is None
        assert memory.memory_type == "reference"

    def test_created_is_never_later_than_updated(self, tmp_path):
        # The file is written now; the index date is older (#1859 F4).
        memory, _ = _parse(tmp_path, "bad-dates", MALFORMED_HEADER, DELTA_BODY)

        assert memory is not None
        assert memory.updated_at == datetime(2026, 11, 14, 5, 54, tzinfo=timezone.utc)
        assert memory.created_at == memory.updated_at

    def test_without_any_timed_heading_it_stays_invisible(self, tmp_path):
        memory, split = _parse(
            tmp_path, "bad-plain", MALFORMED_HEADER, "Just text.\n## Notes\nMore."
        )

        assert memory is None and split is None

    def test_invalid_type_stays_invisible_without_raising(self, tmp_path):
        memory, split = _parse(tmp_path, "bad-type", INVALID_TYPE_HEADER, DELTA_BODY)

        assert memory is None and split is None

    def test_recall_export_and_import_keep_it_whole(self, tmp_path):
        source = _service(tmp_path, "bad-source")
        _run(source.store(content="placeholder", scope="global", key="rt-bad"))
        _bad_topic(
            source.get_wiki_path("global", None, "rt-bad"), "rt-bad", MALFORMED_HEADER, DELTA_BODY
        )

        recalled = {m.key: m for m in _run(source.recall(scope="global", limit=10, scan_all=True))}
        dest = tmp_path / "bad-bundle"
        export = OkfArchiveBackend(source).export_bundle("global", None, dest, True, False)
        imported = _service(tmp_path, "bad-imported")
        report = OkfArchiveBackend(imported).import_bundle(dest, "global", "skip", False)
        reimported = {
            m.key: m for m in _run(imported.recall(scope="global", limit=10, scan_all=True))
        }

        assert recalled["rt-bad"].content == DELTA_BODY
        assert export.exported == 1
        meta, lines = _bundle_body(dest / "rt-bad.md")
        assert not any(line.startswith("<!--") for line in lines)
        assert meta["description"] == "Delta summary paragraph."
        assert report.imported == 1
        content = reimported["rt-bad"].content.splitlines()
        for line in DELTA_BODY_LINES:
            if line:
                assert line in lines
                assert line in content
        assert ")" not in content
