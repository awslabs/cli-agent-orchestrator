"""Wiki Healer tests (Phase 4 U1).

Covers the locked decisions and design invariants:

- Dry-run default mutates NOTHING (no file, no DB).
- Each of the 3 fixes (orphan_page, contradiction, stale_claim) applied.
- poison_frequency gated behind --apply AND --aggressive (dual gate).
- graph_density never mutates / never reported.
- lint_error bookkeeping rows ignored.
- caps / truncation reported, no silent drops.
- audit event emitted per applied mutation + one heal_run_completed.
- SQL-row-authoritative behaviour for contradiction / poison.
- concurrency lock (.heal.lock) raises HealConflictError.
"""

from __future__ import annotations

import asyncio
import dataclasses
import fcntl
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import Base, MemoryMetadataModel
from cli_agent_orchestrator.services import audit_log, settings_service, wiki_healer
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.wiki_healer import (
    STALE_CLAIM_PRESTRIP_PARAGRAPH_MAX_BYTES,
    HealConflictError,
    _parse_stale_identifier,
    _strip_stale_paragraph,
    heal,
)
from cli_agent_orchestrator.services.wiki_lint import _make_issue


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db_engine(tmp_path):
    db_path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return engine


@pytest.fixture
def svc(tmp_path, db_engine):
    return MemoryService(base_dir=tmp_path, db_engine=db_engine)


@pytest.fixture
def audit_base(tmp_path, monkeypatch):
    """Redirect audit log writes to a tmp dir so we can assert on emitted events."""
    base = tmp_path / "audit-base"
    base.mkdir()
    monkeypatch.setattr(audit_log, "MEMORY_BASE_DIR", base)
    return base


def _read_audit(base: Path) -> str:
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    p = base / "logs" / "memory" / f"{date_str}.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _store(svc, key, content="body content here", *, scope="global", tags="t"):
    return _run(
        svc.store(content=content, scope=scope, memory_type="reference", key=key, tags=tags)
    )


def _row(svc, key, scope="global", scope_id=None):
    with svc._get_db_session() as db:
        q = db.query(MemoryMetadataModel).filter(
            MemoryMetadataModel.key == key,
            MemoryMetadataModel.scope == scope,
            (
                MemoryMetadataModel.scope_id == scope_id
                if scope_id is not None
                else MemoryMetadataModel.scope_id.is_(None)
            ),
        )
        return q.first()


def _make_orphan(svc, key, content="orphan body", *, scope="global", scope_id=None):
    """Create a TRUE orphan: a wiki file on disk with NO SQLite row and NO
    index entry. This is the only input the orphan healer should ever delete —
    a key that still has a row/index line in this scope is a live memory and is
    refused by the defensive re-check (cross-project collision safety)."""
    wiki_path = svc.get_wiki_path(scope, scope_id, key)
    wiki_path.parent.mkdir(parents=True, exist_ok=True)
    wiki_path.write_text(content, encoding="utf-8")
    return wiki_path


# ===========================================================================
# Strip algorithm unit tests
# ===========================================================================


class TestStripAlgorithm:
    def test_parse_file_identifier(self):
        assert _parse_stale_identifier("file not found: src/config.py") == "src/config.py"

    def test_parse_symbol_identifier(self):
        assert _parse_stale_identifier("symbol not found in source: MY_FUNC") == "MY_FUNC"

    def test_parse_unknown_returns_none(self):
        assert _parse_stale_identifier("something else entirely") is None

    def test_strip_first_matching_paragraph(self):
        content = (
            "First paragraph fine.\n"
            "Still fine.\n"
            "\n"
            "This one mentions src/config.py and is stale.\n"
            "\n"
            "Last paragraph fine.\n"
        )
        new, pre = _strip_stale_paragraph(content, "src/config.py")
        assert pre is not None
        assert "src/config.py" in pre
        assert "src/config.py" not in new
        assert "First paragraph fine." in new
        assert "Last paragraph fine." in new

    def test_strip_stops_at_first_match(self):
        content = "para one foo\n\npara two foo\n"
        new, pre = _strip_stale_paragraph(content, "foo")
        # First paragraph stripped, second remains.
        assert "para one" not in new
        assert "para two foo" in new

    def test_word_boundary_no_partial_match(self):
        content = "we reconfigured the system here\n"
        new, pre = _strip_stale_paragraph(content, "config")
        assert pre is None  # "config" inside "reconfigured" must NOT match
        assert new == content

    def test_no_match_returns_unchanged(self):
        content = "nothing relevant here\n"
        new, pre = _strip_stale_paragraph(content, "absent.py")
        assert pre is None
        assert new == content

    def test_relative_dotslash_path_matches(self):
        # P2a: a leading "./" used to defeat the \b anchor — the detector emits
        # this path form, so the healer must be able to strip it.
        content = "intro\n\nrefers to ./src/gone.py which vanished\n\noutro\n"
        new, pre = _strip_stale_paragraph(content, "./src/gone.py")
        assert pre is not None
        assert "./src/gone.py" not in new
        assert "intro" in new and "outro" in new

    def test_absolute_path_matches(self):
        # P2a: a leading "/" likewise defeated \b.
        content = "intro\n\ngone: /tmp/repo/src/gone.py now missing\n\noutro\n"
        new, pre = _strip_stale_paragraph(content, "/tmp/repo/src/gone.py")
        assert pre is not None
        assert "/tmp/repo/src/gone.py" not in new

    def test_trailing_period_path_matches(self):
        # A sentence-final period after the path must NOT block the match.
        content = "the file lived at src/gone.py.\n"
        new, pre = _strip_stale_paragraph(content, "src/gone.py")
        assert pre is not None

    def test_path_substring_does_not_match(self):
        # P2a guard: a path that is only a SUFFIX of a longer path token must
        # not match (boundaries are path-aware, not absent).
        content = "this is about mysrc/gone.py only\n"
        new, pre = _strip_stale_paragraph(content, "src/gone.py")
        assert pre is None
        assert new == content


# ===========================================================================
# Dry-run: mutates nothing
# ===========================================================================


class TestDryRun:
    def test_dry_run_no_file_or_db_mutation(self, svc, audit_base):
        _store(svc, "orphan-one")
        wiki_path = svc.get_wiki_path("global", None, "orphan-one")
        assert wiki_path.exists()

        issues = [_make_issue(issue_type="orphan_page", key="orphan-one", description="orphan")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=False, svc=svc))

        assert report.apply is False
        assert report.dry_run_summary is not None
        assert all(a.status == "planned" for a in report.actions)
        # Nothing deleted.
        assert wiki_path.exists()
        assert _row(svc, "orphan-one") is not None

    def test_dry_run_emits_only_run_completed(self, svc, audit_base):
        _store(svc, "orphan-one")
        issues = [_make_issue(issue_type="orphan_page", key="orphan-one")]
        _run(heal(issues, scope="global", scope_id=None, apply=False, svc=svc))
        log = _read_audit(audit_base)
        assert "[heal_run_completed]" in log
        assert "[orphan_pruned]" not in log
        assert "apply=false" in log


# ===========================================================================
# orphan_page fix
# ===========================================================================


class TestOrphanFix:
    def test_dry_run_skips_approved_before_caps(self, svc, audit_base, monkeypatch):
        listed = _make_orphan(svc, "listed-orphan")
        ordinary = _make_orphan(svc, "ordinary-orphan")
        monkeypatch.setattr(
            settings_service, "get_approved_note_rulings", lambda: ["listed-orphan"]
        )
        monkeypatch.setitem(wiki_healer.ISSUE_CAPS, "orphan_page", 1)
        issues = [
            _make_issue(issue_type="orphan_page", key="listed-orphan"),
            _make_issue(issue_type="orphan_page", key="ordinary-orphan"),
        ]

        plan = _run(heal(issues, scope="global", scope_id=None, apply=False, svc=svc))
        assert [(action.key, action.status) for action in plan.actions] == [
            ("listed-orphan", "skipped"),
            ("ordinary-orphan", "planned"),
        ]
        assert plan.total_suppressed == 0
        assert listed.exists() and ordinary.exists()

        applied = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert [(action.key, action.status) for action in applied.actions] == [
            ("listed-orphan", "skipped"),
            ("ordinary-orphan", "applied"),
        ]

    def test_dry_run_skips_when_approval_settings_unreadable(self, svc, audit_base, monkeypatch):
        def unreadable():
            raise ValueError("invalid settings")

        monkeypatch.setattr(settings_service, "get_approved_note_rulings", unreadable)
        report = _run(
            heal(
                [_make_issue(issue_type="orphan_page", key="listed-orphan")],
                scope="global",
                scope_id=None,
                apply=False,
                svc=svc,
            )
        )
        assert report.actions[0].status == "skipped"
        assert "approval settings unavailable" in report.actions[0].description

    def test_unreadable_approval_settings_skip_heal(self, svc, audit_base, monkeypatch, tmp_path):
        wiki_path = _make_orphan(svc, "listed-orphan")
        settings_file = tmp_path / "home" / "settings.json"
        settings_file.parent.mkdir()
        settings_file.write_text("{")
        monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
        report = _run(
            heal(
                [_make_issue(issue_type="orphan_page", key="listed-orphan")],
                scope="global",
                scope_id=None,
                apply=True,
                svc=svc,
            )
        )
        assert wiki_path.exists()
        assert report.actions[0].status == "skipped"

    def test_approved_key_is_not_healed(self, svc, audit_base, monkeypatch):
        wiki_path = _make_orphan(svc, "listed-orphan")
        monkeypatch.setattr(
            settings_service,
            "get_memory_injection_v2_settings",
            lambda: {"note_rulings": ["listed-orphan"]},
        )
        monkeypatch.setattr(
            settings_service, "get_approved_note_rulings", lambda: ["listed-orphan"]
        )
        report = _run(
            heal(
                [_make_issue(issue_type="orphan_page", key="listed-orphan")],
                scope="global",
                scope_id=None,
                apply=True,
                svc=svc,
            )
        )
        assert wiki_path.exists()
        assert report.actions[0].status == "skipped"

    def test_orphan_applied_deletes_everything(self, svc, audit_base):
        wiki_path = _make_orphan(svc, "stale-orphan")
        assert wiki_path.exists()
        assert _row(svc, "stale-orphan") is None  # true orphan — no SQLite row

        issues = [_make_issue(issue_type="orphan_page", key="stale-orphan")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))

        assert report.apply is True
        assert len(report.actions) == 1
        assert report.actions[0].status == "applied"
        assert report.actions[0].issue_type == "orphan_pruned"
        assert report.actions[0].description == "deleted stale-orphan.md"  # it had no row or entry
        assert not wiki_path.exists()
        assert _row(svc, "stale-orphan") is None

        log = _read_audit(audit_base)
        assert "[orphan_pruned]" in log
        assert "key=stale-orphan" in log

    def test_orphan_with_live_row_is_refused(self, svc, audit_base):
        # Cross-project collision safety: run_lint(scope="project") returns
        # orphans across ALL containers, but LintIssue carries no scope_id, so
        # the healer reconstructs the path in the CURRENT container. A key that
        # is a LIVE memory here (SQLite row present) must NOT be deleted even
        # though some other project flagged the same key as an orphan.
        _store(svc, "shared-key")
        wiki_path = svc.get_wiki_path("global", None, "shared-key")
        assert wiki_path.exists()
        assert _row(svc, "shared-key") is not None

        issues = [_make_issue(issue_type="orphan_page", key="shared-key")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))

        assert report.actions[0].status == "skipped"
        assert "not orphaned" in report.actions[0].description
        # Live memory untouched.
        assert wiki_path.exists()
        assert _row(svc, "shared-key") is not None
        assert "[orphan_pruned]" not in _read_audit(audit_base)

    def test_orphan_missing_file_is_no_repair(self, svc, audit_base):
        """The file can go between lint and heal. The report and the audit then claim nothing."""
        issues = [_make_issue(issue_type="orphan_page", key="ghost")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert report.actions[0].status == "skipped"
        assert "already absent" in report.actions[0].description
        assert not svc.get_index_path("global", None).exists()
        log = _read_audit(audit_base)
        assert "[orphan_pruned]" not in log
        assert "0 actions applied" in log


# ===========================================================================
# contradiction fix (SQL-row authoritative)
# ===========================================================================


class TestContradictionFix:
    def test_keeps_newer_forgets_older(self, svc, audit_base):
        _store(svc, "older")
        _store(svc, "newer")
        # Force the timestamps so "newer" wins regardless of clock resolution.
        with svc._get_db_session() as db:
            old_row = db.query(MemoryMetadataModel).filter_by(key="older").first()
            new_row = db.query(MemoryMetadataModel).filter_by(key="newer").first()
            old_row.updated_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
            new_row.updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
            db.commit()

        older_path = svc.get_wiki_path("global", None, "older")
        newer_path = svc.get_wiki_path("global", None, "newer")

        issues = [
            _make_issue(
                issue_type="contradiction",
                key="older",
                related_key="newer",
                description="they disagree",
            )
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))

        assert report.actions[0].status == "applied"
        # Loser (older) gone; winner (newer) kept.
        assert not older_path.exists()
        assert newer_path.exists()
        assert _row(svc, "older") is None
        assert _row(svc, "newer") is not None

        log = _read_audit(audit_base)
        assert "[contradiction_resolved]" in log
        assert "winner_key=newer" in log
        assert "loser_key=older" in log

    def test_sql_authoritative_skip_when_row_missing(self, svc, audit_base):
        # Only one of the two rows exists in DB → SKIP (trust DB, not payload).
        _store(svc, "only-one")
        issues = [_make_issue(issue_type="contradiction", key="only-one", related_key="phantom")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert report.actions[0].status == "skipped"
        # Nothing forgotten.
        assert _row(svc, "only-one") is not None

    def test_same_second_tie_is_deterministic_keep_smaller_key(self, svc, audit_base):
        # Equal updated_at → deterministic tiebreak keeps the lexicographically
        # smaller key ("alpha"), regardless of which side is key_a/related_key.
        _store(svc, "alpha")
        _store(svc, "bravo")
        same = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with svc._get_db_session() as db:
            for k in ("alpha", "bravo"):
                db.query(MemoryMetadataModel).filter_by(key=k).first().updated_at = same
            db.commit()

        # Present the pair "loser-order" (bravo as key_a) to prove order doesn't decide.
        issues = [_make_issue(issue_type="contradiction", key="bravo", related_key="alpha")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))

        assert report.actions[0].status == "applied"
        assert _row(svc, "alpha") is not None  # smaller key survives the tie
        assert _row(svc, "bravo") is None
        assert "winner_key=alpha" in _read_audit(audit_base)


# ===========================================================================
# stale_claim fix
# ===========================================================================


class TestStaleClaimFix:
    @pytest.mark.parametrize("damage", ["", " "], ids=["readable", "damaged"])
    def test_state_history_is_unchanged(self, svc, audit_base, damage):
        settings_service.set_memory_setting("state.replace", True)
        _run(svc.store("Was waiting.", scope="global", key="status", kind="state"))
        _store(svc, "status", "Read src/gone.py for the current status.")
        path = svc.get_wiki_path("global", None, "status")
        text = path.read_text()
        [marker] = [line for line in text.splitlines() if "cao-state-history" in line]
        path.write_text(text.replace(marker, marker + damage))
        before = path.read_bytes()
        issues = [
            _make_issue(
                issue_type="stale_claim", key="status", description="file not found: src/gone.py"
            )
        ]
        result = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert result.actions[0].status == "skipped"
        assert result.actions[0].description.startswith("state history: line ")
        assert path.read_bytes() == before

    def test_body_tag_marker_cannot_turn_ordinary_note_into_import(self, svc, audit_base):
        body = (
            "See gone/thing.py here.\n\n"
            + "<"
            + "!-- x | tags: provider-import -->"
            + "\n\nOrdinary guidance."
        )
        _run(
            svc.store(
                body,
                scope="global",
                key="ordinary",
                tags="a\nb",
                terminal_context={"provider": "claude_code"},
            )
        )
        issue = _make_issue(
            issue_type="stale_claim",
            key="ordinary",
            description="file not found: gone/thing.py",
            severity="error",
        )
        report = _run(heal([issue], scope="global", scope_id=None, apply=True, svc=svc))
        assert report.actions[0].status == "applied"
        assert "provider-import" not in svc._tags_from_file(
            svc.get_wiki_path("global", None, "ordinary").read_text()
        ).split(",")
        assert "provider-import" not in _row(svc, "ordinary").tags.split(",")
        _run(
            svc.store(
                "Agent correction",
                scope="global",
                key="ordinary",
                tags="mine",
                terminal_context={"provider": "codex"},
            )
        )
        assert _row(svc, "ordinary").source_provider == "codex"
        assert _row(svc, "ordinary").tags == "mine"

    def test_strips_paragraph_and_rewrites(self, svc, audit_base):
        body = (
            "Intro paragraph that is fine.\n"
            "\n"
            "This refers to src/gone.py which no longer exists.\n"
            "\n"
            "Closing paragraph that is fine.\n"
        )
        _store(svc, "article-x", content=body)
        wiki_path = svc.get_wiki_path("global", None, "article-x")

        issues = [
            _make_issue(
                issue_type="stale_claim",
                key="article-x",
                description="file not found: src/gone.py",
                severity="error",
            )
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))

        assert report.actions[0].status == "applied"
        assert report.actions[0].pre_strip_paragraph is not None
        assert "src/gone.py" in report.actions[0].pre_strip_paragraph

        new_content = wiki_path.read_text(encoding="utf-8")
        assert "src/gone.py" not in new_content
        assert "Intro paragraph" in new_content
        assert "Closing paragraph" in new_content

        log = _read_audit(audit_base)
        assert "[stale_claim_pruned]" in log
        assert "stale_identifier=src/gone.py" in log

    def test_unparseable_description_skipped(self, svc, audit_base):
        _store(svc, "article-y", content="some body\n")
        issues = [
            _make_issue(issue_type="stale_claim", key="article-y", description="weird format")
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert report.actions[0].status == "skipped"

    def test_skipped_no_match_emits_no_mutation_audit(self, svc, audit_base):
        # P3: a parseable finding whose stale id is NOT present in the article is
        # a no-op — nothing is mutated. It must NOT emit a stale_claim_pruned
        # event (a mutation event narrating a non-mutation breaks invariant #7).
        _store(svc, "article-nm", content="this article only mentions other.py here\n")
        issues = [
            _make_issue(
                issue_type="stale_claim",
                key="article-nm",
                description="file not found: missing/ghost.py",
            )
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert report.actions[0].status == "skipped"
        assert "[stale_claim_pruned]" not in _read_audit(audit_base)

    def test_dry_run_does_not_count_unparseable_as_actionable(self, svc, audit_base):
        # The "related_keys references missing key:" stale_claim sub-type has no
        # paragraph to strip; the dry-run plan must show it skipped, not planned,
        # and must not advertise it in the "Would apply N" count.
        issues = [
            _make_issue(
                issue_type="stale_claim",
                key="article-q",
                description="related_keys references missing key: gone-topic",
            )
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=False, svc=svc))
        assert report.actions[0].status == "skipped"
        assert "Would apply 0 of 1" in (report.dry_run_summary or "")

    def test_pre_strip_size_capped(self, svc, audit_base):
        huge_para = "src/gone.py " + ("X" * (STALE_CLAIM_PRESTRIP_PARAGRAPH_MAX_BYTES + 500))
        body = f"intro\n\n{huge_para}\n\noutro\n"
        _store(svc, "article-z", content=body)
        issues = [
            _make_issue(
                issue_type="stale_claim",
                key="article-z",
                description="file not found: src/gone.py",
            )
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        pre = report.actions[0].pre_strip_paragraph
        assert pre is not None
        assert pre.endswith("[…truncated]")


# ===========================================================================
# poison_frequency dual gate
# ===========================================================================


class TestPoisonGate:
    def _seed_poison(self, svc):
        _store(svc, "poisoned")
        with svc._get_db_session() as db:
            row = db.query(MemoryMetadataModel).filter_by(key="poisoned").first()
            row.access_count = 999
            db.commit()

    def test_apply_without_aggressive_skips_poison(self, svc, audit_base):
        self._seed_poison(svc)
        issues = [_make_issue(issue_type="poison_frequency", key="poisoned")]
        report = _run(
            heal(issues, scope="global", scope_id=None, apply=True, aggressive=False, svc=svc)
        )
        # Not even reported.
        assert report.actions == []
        assert int(_row(svc, "poisoned").access_count) == 999
        assert "[poison_access_zeroed]" not in _read_audit(audit_base)

    def test_dry_run_aggressive_does_not_mutate(self, svc, audit_base):
        self._seed_poison(svc)
        issues = [_make_issue(issue_type="poison_frequency", key="poisoned")]
        report = _run(
            heal(issues, scope="global", scope_id=None, apply=False, aggressive=True, svc=svc)
        )
        # apply=False → poison gated out entirely (dual gate needs apply too).
        assert report.actions == []
        assert int(_row(svc, "poisoned").access_count) == 999

    def test_apply_and_aggressive_zeroes(self, svc, audit_base):
        self._seed_poison(svc)
        issues = [_make_issue(issue_type="poison_frequency", key="poisoned")]
        report = _run(
            heal(issues, scope="global", scope_id=None, apply=True, aggressive=True, svc=svc)
        )
        assert report.actions[0].status == "applied"
        assert int(_row(svc, "poisoned").access_count) == 0
        log = _read_audit(audit_base)
        assert "[poison_access_zeroed]" in log
        assert "access_count_was=999" in log


# ===========================================================================
# Audit emitted only AFTER a successful commit (rollback drops the audit)
# ===========================================================================


class TestAuditAfterCommit:
    def _force_commit_failure(self, svc, monkeypatch):
        """Wrap _get_db_session so the returned session's commit() raises."""
        real_get = svc._get_db_session

        def _patched():
            db = real_get()
            monkeypatch.setattr(db, "commit", _raise_commit)
            return db

        def _raise_commit():
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(svc, "_get_db_session", _patched)

    def test_poison_rollback_emits_no_audit_and_keeps_count(self, svc, audit_base, monkeypatch):
        # poison_frequency's ONLY side effect is the in-session DB write. A
        # commit failure must roll it back AND leave no false audit record.
        _store(svc, "poisoned")
        with svc._get_db_session() as db:
            db.query(MemoryMetadataModel).filter_by(key="poisoned").first().access_count = 999
            db.commit()

        self._force_commit_failure(svc, monkeypatch)
        issues = [_make_issue(issue_type="poison_frequency", key="poisoned")]
        report = _run(
            heal(issues, scope="global", scope_id=None, apply=True, aggressive=True, svc=svc)
        )

        assert report.actions[0].status == "error"
        # Row reverted by rollback — count never zeroed.
        assert int(_row(svc, "poisoned").access_count) == 999
        # And crucially: NO mutation audit recorded for the rolled-back write.
        log = _read_audit(audit_base)
        assert "[poison_access_zeroed]" not in log
        # P2b: poison is DB-only — a rollback fully restores it, so there is no
        # persisted on-disk change and NO partial-mutation event is warranted.
        assert "[heal_partial_mutation]" not in log

    def test_orphan_rollback_emits_no_mutation_audit(self, svc, audit_base, monkeypatch):
        _make_orphan(svc, "orphan-rb")
        self._force_commit_failure(svc, monkeypatch)
        issues = [_make_issue(issue_type="orphan_page", key="orphan-rb")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))

        assert report.actions[0].status == "error"
        assert "[orphan_pruned]" not in _read_audit(audit_base)

    def test_orphan_rollback_after_fs_mutation_emits_partial_audit(
        self, svc, audit_base, monkeypatch
    ):
        # P2b: the orphan healer unlinks the file + rewrites the index BEFORE the
        # batch commit. If the commit then fails, the DB rolls back but the file
        # is already gone — that irreversible change must still be auditable.
        wiki_path = _make_orphan(svc, "orphan-fs")
        self._force_commit_failure(svc, monkeypatch)
        issues = [_make_issue(issue_type="orphan_page", key="orphan-fs")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))

        assert report.actions[0].status == "error"
        # Filesystem mutation persisted despite the DB rollback...
        assert not wiki_path.exists()
        log = _read_audit(audit_base)
        # ...so a heal_partial_mutation event records it, and the normal
        # mutation event (which described rolled-back DB state) is NOT emitted.
        assert "[heal_partial_mutation]" in log
        assert "key=orphan-fs" in log
        assert "[orphan_pruned]" not in log

    def test_successful_commit_still_emits_audit(self, svc, audit_base):
        # Control: the happy path still emits the mutation audit (post-commit).
        _make_orphan(svc, "orphan-ok")
        issues = [_make_issue(issue_type="orphan_page", key="orphan-ok")]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert report.actions[0].status == "applied"
        assert "[orphan_pruned]" in _read_audit(audit_base)


# ===========================================================================
# Cross-container safety (P1): a finding from project B must never be applied
# to a same-key memory in project A.
# ===========================================================================


class TestCrossContainerGuard:
    def _seed_two_projects(self, svc, key, *, access_a=12, access_b=999):
        """Two PROJECT rows sharing one key under different scope_id."""
        now = datetime.now(timezone.utc)
        with svc._get_db_session() as db:
            for sid, ac in (("project_a", access_a), ("project_b", access_b)):
                db.add(
                    MemoryMetadataModel(
                        key=key,
                        scope="project",
                        scope_id=sid,
                        memory_type="reference",
                        file_path=str(svc.get_wiki_path("project", sid, key)),
                        tags="",
                        updated_at=now,
                        created_at=now,
                        access_count=ac,
                    )
                )
            db.commit()

    def test_poison_finding_from_other_project_is_filtered(self, svc, audit_base):
        # The reproduced P1 blocker: a poison_frequency finding tagged with
        # project B's scope_id must NOT zero project A's same-key row when heal
        # runs for project A.
        self._seed_two_projects(svc, "shared-key")
        issue = _make_issue(
            issue_type="poison_frequency",
            key="shared-key",
            description="access_count=999",
            scope_id="project_b",
        )
        report = _run(
            heal(
                [issue],
                scope="project",
                scope_id="project_a",
                apply=True,
                aggressive=True,
                svc=svc,
            )
        )
        # Filtered before reaching a healer — no action produced.
        assert all(a.status != "applied" for a in report.actions)
        # Both rows untouched.
        assert (
            int(_row(svc, "shared-key", scope="project", scope_id="project_a").access_count) == 12
        )
        assert (
            int(_row(svc, "shared-key", scope="project", scope_id="project_b").access_count) == 999
        )
        assert "[poison_access_zeroed]" not in _read_audit(audit_base)

    def test_matching_scope_id_still_applies(self, svc, audit_base):
        # Control: a finding tagged with the TARGET scope_id still applies.
        self._seed_two_projects(svc, "shared-key")
        issue = _make_issue(
            issue_type="poison_frequency",
            key="shared-key",
            description="access_count=12",
            scope_id="project_a",
        )
        report = _run(
            heal(
                [issue],
                scope="project",
                scope_id="project_a",
                apply=True,
                aggressive=True,
                svc=svc,
            )
        )
        assert report.actions[0].status == "applied"
        assert int(_row(svc, "shared-key", scope="project", scope_id="project_a").access_count) == 0
        # Project B is the bystander — never touched.
        assert (
            int(_row(svc, "shared-key", scope="project", scope_id="project_b").access_count) == 999
        )

    def test_contradiction_finding_from_other_project_is_filtered(self, svc, audit_base):
        # contradiction re-reads rows by (key, scope, target scope_id); a finding
        # from another container must be dropped before that re-read.
        self._seed_two_projects(svc, "key-a")
        self._seed_two_projects(svc, "key-b")
        issue = _make_issue(
            issue_type="contradiction",
            key="key-a",
            related_key="key-b",
            description="they conflict",
            scope_id="project_b",
        )
        report = _run(heal([issue], scope="project", scope_id="project_a", apply=True, svc=svc))
        assert all(a.status != "applied" for a in report.actions)
        # Project A's rows both survive (nothing forgotten).
        assert _row(svc, "key-a", scope="project", scope_id="project_a") is not None
        assert _row(svc, "key-b", scope="project", scope_id="project_a") is not None

    def test_stale_claim_finding_from_other_project_is_filtered(self, svc, audit_base):
        # A stale_claim finding from project B must not strip project A's article.
        wiki_path = svc.get_wiki_path("project", "project_a", "doc")
        wiki_path.parent.mkdir(parents=True, exist_ok=True)
        body = "intro\n\nrefers to src/gone.py here\n\noutro\n"
        wiki_path.write_text(body, encoding="utf-8")
        issue = _make_issue(
            issue_type="stale_claim",
            key="doc",
            description="file not found: src/gone.py",
            scope_id="project_b",
        )
        report = _run(heal([issue], scope="project", scope_id="project_a", apply=True, svc=svc))
        assert all(a.status != "applied" for a in report.actions)
        # Article A untouched — the stale paragraph is still present.
        assert wiki_path.read_text(encoding="utf-8") == body


# ===========================================================================
# Skipped no-ops must not consume the cap budget
# ===========================================================================


class TestSkippedDoesNotConsumeCap:
    def test_skipped_stale_claim_does_not_eat_cap(self, svc, audit_base, monkeypatch):
        # Cap stale_claim at 1. An unparseable (skipped) issue ordered first must
        # NOT consume that single slot — the real fix after it should still apply.
        monkeypatch.setitem(wiki_healer.ISSUE_CAPS, "stale_claim", 1)
        _store(svc, "real-article", content="intro\n\nrefers to src/gone.py here\n\noutro\n")
        issues = [
            _make_issue(issue_type="stale_claim", key="bogus", description="weird format"),
            _make_issue(
                issue_type="stale_claim",
                key="real-article",
                description="file not found: src/gone.py",
            ),
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        statuses = {a.key: a.status for a in report.actions}
        assert statuses["bogus"] == "skipped"
        assert statuses["real-article"] == "applied"  # not crowded out by the skip
        assert report.truncated_by_type.get("stale_claim", 0) == 0

    def test_dry_run_skipped_does_not_eat_cap(self, svc, audit_base, monkeypatch):
        monkeypatch.setitem(wiki_healer.ISSUE_CAPS, "stale_claim", 1)
        _store(svc, "real-article", content="intro\n\nrefers to src/gone.py here\n\noutro\n")
        issues = [
            _make_issue(issue_type="stale_claim", key="bogus", description="weird format"),
            _make_issue(
                issue_type="stale_claim",
                key="real-article",
                description="file not found: src/gone.py",
            ),
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=False, svc=svc))
        statuses = {a.key: a.status for a in report.actions}
        assert statuses["bogus"] == "skipped"
        assert statuses["real-article"] == "planned"
        assert report.truncated_by_type.get("stale_claim", 0) == 0


# ===========================================================================
# graph_density flag-only + lint_error ignored
# ===========================================================================


class TestFilterRules:
    def test_graph_density_never_mutates(self, svc, audit_base):
        _store(svc, "popular")
        issues = [_make_issue(issue_type="graph_density", key="popular", description="hot")]
        report = _run(
            heal(issues, scope="global", scope_id=None, apply=True, aggressive=True, svc=svc)
        )
        assert report.actions == []
        assert _row(svc, "popular") is not None

    def test_lint_error_rows_ignored(self, svc, audit_base):
        issues = [
            _make_issue(
                issue_type="lint_error", key="run_lint", description="lint_run_completed: 5/5"
            ),
            _make_issue(issue_type="lint_error", key="orphan_page", description="truncated"),
        ]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert report.actions == []


# ===========================================================================
# Caps / truncation reporting
# ===========================================================================


class TestCaps:
    def test_per_type_cap_reported(self, svc, audit_base, monkeypatch):
        # Shrink the orphan cap so we can exercise truncation cheaply.
        monkeypatch.setitem(wiki_healer.ISSUE_CAPS, "orphan_page", 2)
        for i in range(5):
            _make_orphan(svc, f"orphan-{i}")
        issues = [_make_issue(issue_type="orphan_page", key=f"orphan-{i}") for i in range(5)]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert len([a for a in report.actions if a.status == "applied"]) == 2
        assert report.truncated_by_type.get("orphan_page") == 3
        assert report.total_suppressed == 3
        log = _read_audit(audit_base)
        assert "truncation_breakdown=orphan_page:3" in log

    def test_run_level_cap_reported(self, svc, audit_base, monkeypatch):
        monkeypatch.setattr(wiki_healer, "MAX_HEAL_ACTIONS", 2)
        for i in range(4):
            _make_orphan(svc, f"orphan-{i}")
        issues = [_make_issue(issue_type="orphan_page", key=f"orphan-{i}") for i in range(4)]
        report = _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        assert len(report.actions) == 2
        assert report.truncated_run_level == 2
        assert report.total_suppressed == 2


# ===========================================================================
# Concurrency lock
# ===========================================================================


class TestLock:
    def test_conflict_when_lock_held(self, svc, audit_base):
        lock_path = wiki_healer._heal_lock_path(svc, "global", None)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            _store(svc, "orphan-one")
            issues = [_make_issue(issue_type="orphan_page", key="orphan-one")]
            with pytest.raises(HealConflictError):
                _run(heal(issues, scope="global", scope_id=None, apply=True, svc=svc))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_no_lock_for_dry_run(self, svc, audit_base):
        # Even with the lock held, a dry-run must not require it.
        lock_path = wiki_healer._heal_lock_path(svc, "global", None)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            _store(svc, "orphan-one")
            issues = [_make_issue(issue_type="orphan_page", key="orphan-one")]
            report = _run(heal(issues, scope="global", scope_id=None, apply=False, svc=svc))
            assert report.apply is False
            assert report.actions[0].status == "planned"
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


# ===========================================================================
# The note's own lock: heal and a save never change one note at the same time
# ===========================================================================


def _note_lock_path(note: Path) -> Path:
    return note.parent / f".{note.stem}.lock"


def _lock_is_free(lock: Path) -> bool:
    with open(lock, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True  # closing releases it


@contextmanager
def _held_by_another_process(note: Path):
    """Another process holds the lock ``store`` takes while it writes ``note``."""
    code = (
        "import fcntl, sys; handle = open(sys.argv[1], 'w'); "
        "fcntl.flock(handle, fcntl.LOCK_EX); print(flush=True); sys.stdin.read()"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code, str(_note_lock_path(note))],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == "\n"
        yield
    finally:
        holder.communicate(timeout=30)


def _save_when_heal_calls(monkeypatch, target, name, svc, key):
    """The first time heal calls ``target.name``, save to ``key`` on another thread.

    The call then waits briefly for that save: it finishes at once if nothing
    holds the note, and stays blocked until heal lets go if heal holds its lock.
    """
    real = getattr(target, name)
    saver = MemoryService(base_dir=svc.base_dir, db_engine=svc._db_engine)
    threads: list = []

    def hooked(*args, **kwargs):
        result = real(*args, **kwargs)
        if not threads:
            save = threading.Thread(target=_store, args=(saver, key, "NEW TEXT"), daemon=True)
            threads.append(save)
            threads[0].start()
            threads[0].join(timeout=2)
        return result

    monkeypatch.setattr(target, name, hooked)
    return threads


def _finish(threads):
    """The save heal held up must go through once heal is done."""
    threads[0].join(timeout=30)
    assert not threads[0].is_alive(), "the save is still waiting for the note"


def _older_and_newer(svc, older="older", newer="newer"):
    """Two notes where ``older`` is the one a contradiction heal deletes."""
    _store(svc, older)
    _store(svc, newer)
    with svc._get_db_session() as db:
        for key, year in ((older, 2020), (newer, 2021)):
            row = db.query(MemoryMetadataModel).filter_by(key=key).one()
            row.updated_at = datetime(year, 1, 1, tzinfo=timezone.utc)
        db.commit()
    return _make_issue(issue_type="contradiction", key=older, related_key=newer)


def _stale(key, path="src/gone.py"):
    return _make_issue(issue_type="stale_claim", key=key, description=f"file not found: {path}")


def _free_at_each_strip(monkeypatch, *notes):
    """Each time heal rewrites a stale claim: which of these notes' locks are free."""
    free: list = []
    real = wiki_healer._strip_stale_paragraph

    def strip(*args):
        free.append([_lock_is_free(_note_lock_path(note)) for note in notes])
        return real(*args)

    monkeypatch.setattr(wiki_healer, "_strip_stale_paragraph", strip)
    return free


def _note_and_issue(svc, kind, key):
    """A note called ``key`` that heal would change for ``kind``, and the issue for it."""
    if kind == "orphan_page":
        _make_orphan(svc, key)
        issue = _make_issue(issue_type=kind, key=key)
    elif kind == "contradiction":
        issue = _older_and_newer(svc, key, f"{key}-newer")
    else:
        _store(svc, key, "See src/gone.py.")
        issue = _stale(key)
    return svc.get_wiki_path("global", None, key), issue


def _apply(svc, *issues):
    return _run(heal(list(issues), scope="global", scope_id=None, apply=True, svc=svc)).actions


class TestNoteLock:
    @pytest.mark.parametrize("kind", ["orphan_page", "contradiction", "stale_claim"])
    def test_busy_note_is_skipped_and_reported(self, kind, svc, audit_base):
        key = "busy"
        note, issue = _note_and_issue(svc, kind, key)
        before = note.read_bytes(), _row(svc, key) is None

        with _held_by_another_process(note):
            [action] = _apply(svc, issue)

        assert action.status == "skipped"
        assert action.description == f"{key} is being written; not healed"
        assert (note.read_bytes(), _row(svc, key) is None) == before
        assert f"[{wiki_healer._ACTION_TYPE[kind]}]" not in _read_audit(audit_base)

    @pytest.mark.parametrize("keys", [("alpha", "bravo", "charlie"), ("bravo",)])
    @pytest.mark.parametrize("kind", ["orphan_page", "contradiction", "stale_claim"])
    def test_note_whose_lock_cannot_be_opened_is_skipped_alone(self, kind, keys, svc, audit_base):
        made = {key: _note_and_issue(svc, kind, key) for key in keys}
        before = {key: note.read_bytes() for key, (note, _issue) in made.items()}
        lock = _note_lock_path(made["bravo"][0])
        lock.unlink(missing_ok=True)
        lock.mkdir()  # not even root can open this for writing

        actions = _apply(svc, *(issue for _note, issue in made.values()))

        assert [a.status for a in actions] == [
            "skipped" if key == "bravo" else "applied" for key in keys
        ]
        assert actions[keys.index("bravo")].description == (
            "bravo could not be locked (lock open failed: IsADirectoryError); not healed"
        )
        for key, (note, _issue) in made.items():
            assert (note.exists() and note.read_bytes() == before[key]) is (key == "bravo")
        assert (_row(svc, "bravo") is None) is (kind == "orphan_page")

    def test_lock_folder_that_cannot_be_made_is_a_reason_too(self, tmp_path):
        (tmp_path / "file").write_text("")

        why = wiki_healer._lock_note(tmp_path / "file" / "bravo.md", SimpleNamespace(info={}))

        assert why == "bravo could not be locked (lock open failed: FileExistsError); not healed"

    def test_each_stale_claim_frees_its_note_before_the_next(self, svc, audit_base, monkeypatch):
        notes = [_note_and_issue(svc, "stale_claim", key)[0] for key in ("one", "two")]
        free = _free_at_each_strip(monkeypatch, *notes)

        actions = _apply(svc, _stale("one"), _stale("two"))

        assert [a.status for a in actions] == ["applied", "applied"]
        assert free == [[False, True], [True, False]]

    def test_save_during_stale_claim_rewrite_is_kept(self, svc, audit_base, monkeypatch):
        _store(svc, "claim", "See src/gone.py.")
        savers = _save_when_heal_calls(
            monkeypatch, wiki_healer, "_strip_stale_paragraph", svc, "claim"
        )

        [action] = _apply(svc, _stale("claim"))
        _finish(savers)

        text = svc.get_wiki_path("global", None, "claim").read_text()
        assert action.status == "applied"
        assert "NEW TEXT" in text
        assert "src/gone.py" not in text

    def test_save_during_orphan_delete_is_kept(self, svc, audit_base, monkeypatch):
        _make_orphan(svc, "back")
        savers = _save_when_heal_calls(monkeypatch, wiki_healer, "_index_has_key", svc, "back")

        _apply(svc, _make_issue(issue_type="orphan_page", key="back"))
        _finish(savers)

        assert "NEW TEXT" in svc.get_wiki_path("global", None, "back").read_text()
        assert _row(svc, "back") is not None

    def test_loser_saved_before_its_lock_is_taken_is_kept(self, svc, audit_base, monkeypatch):
        issue = _older_and_newer(svc)
        savers = _save_when_heal_calls(monkeypatch, wiki_healer, "_note_path", svc, "older")

        [action] = _apply(svc, issue)
        _finish(savers)

        assert action.status == "skipped"
        assert action.description == "older changed while heal was reading it; not healed"
        assert "NEW TEXT" in svc.get_wiki_path("global", None, "older").read_text()
        assert _row(svc, "older") is not None

    @pytest.mark.parametrize("gone", ["older", "newer"])
    def test_row_gone_before_the_lock_is_taken_deletes_nothing(
        self, gone, svc, audit_base, monkeypatch
    ):
        issue = _older_and_newer(svc)
        real = wiki_healer._note_path

        def drop_row(*args):
            with svc._get_db_session() as db:
                db.query(MemoryMetadataModel).filter_by(key=gone).delete()
                db.commit()
            return real(*args)

        monkeypatch.setattr(wiki_healer, "_note_path", drop_row)

        [action] = _apply(svc, issue)

        assert action.status == "skipped"
        assert action.description.startswith(f"{gone} ")
        assert svc.get_wiki_path("global", None, "older").exists()

    @pytest.mark.parametrize("loser", ["older", "Old.Note"])
    def test_loser_is_kept_if_the_winner_is_saved_meanwhile(
        self, svc, audit_base, monkeypatch, loser
    ):
        """The new text of the winner may no longer contradict the loser."""
        issue = _older_and_newer(svc)
        if loser != "older":  # a row whose key no note can have
            with svc._get_db_session() as db:
                db.query(MemoryMetadataModel).filter_by(key="older").update(
                    {"key": loser, "updated_at": datetime(2020, 1, 1, tzinfo=timezone.utc)}
                )
                db.commit()
            issue = dataclasses.replace(issue, key=loser)
        savers = _save_when_heal_calls(monkeypatch, wiki_healer, "is_cao_key", svc, "newer")

        [action] = _apply(svc, issue)
        _finish(savers)

        assert (action.status, action.related_key) == ("skipped", loser)
        assert action.description.startswith("newer changed ")
        assert _row(svc, loser) is not None
        assert svc.get_wiki_path("global", None, "older").exists()
        assert "NEW TEXT" in svc.get_wiki_path("global", None, "newer").read_text()
        assert "[contradiction_resolved]" not in _read_audit(audit_base)

    @pytest.mark.parametrize("indexed", [False, True])
    def test_loser_whose_key_names_no_file_still_loses_its_row(self, svc, audit_base, indexed):
        """The report and the audit name the index entry only if there was one."""
        _older_and_newer(svc)
        index = svc.get_index_path("global", None)
        if indexed:
            index.write_text(index.read_text().replace("older", "___"))
        with svc._get_db_session() as db:
            db.query(MemoryMetadataModel).filter_by(key="older").update(
                {"key": "___", "updated_at": datetime(2020, 1, 1, tzinfo=timezone.utc)}
            )
            db.commit()
        issue = _make_issue(issue_type="contradiction", key="___", related_key="newer")

        [action] = _apply(svc, issue)

        assert action.status == "applied"
        what = "only its database row and index entry:" if indexed else "only its database row:"
        assert what in action.description
        assert what in _read_audit(audit_base)
        assert action.fs_mutated is indexed
        assert "[___]" not in index.read_text()
        assert _row(svc, "___") is None
        assert _row(svc, "newer") is not None

    def test_two_claims_on_one_note_are_both_healed(self, svc, audit_base, monkeypatch):
        _store(svc, "claims", "See src/one.py.\n\nSee src/two.py.")
        free = _free_at_each_strip(monkeypatch, svc.get_wiki_path("global", None, "claims"))

        actions = _apply(svc, _stale("claims", "src/one.py"), _stale("claims", "src/two.py"))

        assert [a.status for a in actions] == ["applied", "applied"]
        assert free == [[False], [False]]  # locked again for the second claim

    @pytest.mark.parametrize("commit_fails", [False, True])
    @pytest.mark.parametrize("kind", ["orphan_page", "contradiction"])
    def test_note_lock_is_held_until_the_commit_then_freed(
        self, kind, commit_fails, svc, audit_base, monkeypatch
    ):
        note, issue = _note_and_issue(svc, kind, "held")
        lock = _note_lock_path(note)
        free_at_commit: list = []
        real_get = svc._get_db_session

        def patched():
            db = real_get()
            real_commit = db.commit

            def commit():
                free_at_commit.append(_lock_is_free(lock))
                if commit_fails:
                    raise RuntimeError("simulated commit failure")
                real_commit()

            monkeypatch.setattr(db, "commit", commit)
            return db

        monkeypatch.setattr(svc, "_get_db_session", patched)

        _apply(svc, issue)

        assert free_at_commit.count(False) == 1  # each issue type commits; one of them is ours
        assert _lock_is_free(lock)


# ===========================================================================
# Forget and heal both take the note's lock: neither may wait for the other for ever
# ===========================================================================


# A stored key and the note that its cleaned-up form names. A save cuts a long key at
# 60 characters, so the second one can come from an ordinary save.
_NEIGHBOURS = [("my--key", "my-key"), ("a" * 59 + "-", "a" * 59)]


@pytest.mark.parametrize("key,neighbour", _NEIGHBOURS, ids=["double-hyphen", "cut-at-hyphen"])
class TestHealTakesTheKeyAsStored:
    """A finding names one stored note. Heal changes that note, and never its neighbour."""

    @staticmethod
    def _note(svc, key, content, year):
        _run(
            svc.store(
                content=content, scope="global", memory_type="reference", key=key, _exact_key=True
            )
        )
        with svc._get_db_session() as db:
            db.query(MemoryMetadataModel).filter_by(key=key).update(
                {"updated_at": datetime(year, 1, 1, tzinfo=timezone.utc)}
            )
            db.commit()
        return svc.get_wiki_path("global", None, key)

    @staticmethod
    def _indexed(svc, key):
        return f"[{key}](" in svc.get_index_path("global", None).read_text(encoding="utf-8")

    @pytest.mark.parametrize("neighbour_year", [2019, 2020, 2022])
    def test_contradiction_deletes_the_loser_itself(
        self, svc, audit_base, key, neighbour, neighbour_year
    ):
        """The neighbour wins if it is the newest of the two, and is not involved otherwise."""
        loser = self._note(svc, key, "the older one", 2020)
        kept = self._note(svc, neighbour, "keep me", neighbour_year)
        kept_text = kept.read_text(encoding="utf-8")
        winner = neighbour if neighbour_year == 2022 else "other"
        self._note(svc, "other", "the newer one", 2021)

        [action] = _apply(svc, _make_issue(issue_type="contradiction", key=key, related_key=winner))

        assert (action.status, action.key, action.related_key) == ("applied", winner, key)
        assert kept.read_text(encoding="utf-8") == kept_text
        assert _row(svc, neighbour) is not None and self._indexed(svc, neighbour)
        assert not loser.exists()
        assert _row(svc, key) is None and not self._indexed(svc, key)

    def test_an_approved_neighbour_survives(self, svc, audit_base, monkeypatch, key, neighbour):
        """The approval check only sees the keys of the finding."""
        kept = self._note(svc, neighbour, "a standing rule", 2020)
        loser = self._note(svc, key, "the older one", 2020)
        self._note(svc, "other", "the newer one", 2021)
        monkeypatch.setattr(
            settings_service, "get_approved_note_rulings", lambda: frozenset({neighbour})
        )

        _apply(svc, _make_issue(issue_type="contradiction", key=key, related_key="other"))

        assert kept.exists()
        assert not loser.exists()

    @pytest.mark.parametrize("approved", ["loser", "winner"])
    def test_an_approved_note_of_the_finding_is_kept(
        self, svc, audit_base, monkeypatch, key, neighbour, approved
    ):
        """The approval is checked for the stored key, which is the note that would go.

        This pins existing behavior.
        """
        loser = self._note(svc, key, "the older one", 2020)
        winner = self._note(svc, neighbour, "the newer one", 2021)
        rule = key if approved == "loser" else neighbour
        monkeypatch.setattr(settings_service, "get_approved_note_rulings", lambda: [rule])

        [action] = _apply(
            svc, _make_issue(issue_type="contradiction", key=key, related_key=neighbour)
        )

        assert action.status == "skipped"
        assert "approved standing rule" in action.description
        assert loser.exists() and winner.exists()

    def test_orphan_deletes_the_file_of_the_finding(self, svc, audit_base, key, neighbour):
        """The neighbour is an orphan too, so nothing else would protect it."""
        orphan, kept = _make_orphan(svc, key), _make_orphan(svc, neighbour)

        [action] = _apply(svc, _make_issue(issue_type="orphan_page", key=key))

        assert (action.status, action.key) == ("applied", key)
        assert kept.exists()
        assert not orphan.exists()
        assert f"key={key} " in _read_audit(audit_base)

    def test_stale_claim_changes_the_note_of_the_finding(self, svc, audit_base, key, neighbour):
        note = self._note(svc, key, "Keep this.\n\nSee src/gone.py.", 2020)
        kept = self._note(svc, neighbour, "Also src/gone.py.", 2020)
        kept_text = kept.read_text(encoding="utf-8")

        [action] = _apply(svc, _stale(key))

        assert (action.status, action.key) == ("applied", key)
        assert kept.read_text(encoding="utf-8") == kept_text
        text = note.read_text(encoding="utf-8")
        assert "Keep this." in text and "src/gone.py" not in text


@pytest.mark.parametrize("kind", ["orphan_page", "contradiction", "stale_claim"])
def test_a_stored_key_of_hyphens_is_healed(kind, svc, audit_base):
    """``---`` is a valid stored key, although nothing is left of it when it is cleaned up."""
    if kind == "orphan_page":
        note = _make_orphan(svc, "---")
        issue = _make_issue(issue_type="orphan_page", key="---")
    else:
        text = "Keep this.\n\nSee src/gone.py."
        _run(
            svc.store(
                content=text, scope="global", memory_type="reference", key="---", _exact_key=True
            )
        )
        note = svc.get_wiki_path("global", None, "---")
        issue = _stale("---")
    if kind == "contradiction":
        _store(svc, "newer")
        with svc._get_db_session() as db:
            db.query(MemoryMetadataModel).filter_by(key="---").update(
                {"updated_at": datetime(2020, 1, 1, tzinfo=timezone.utc)}
            )
            db.commit()
        issue = _make_issue(issue_type="contradiction", key="---", related_key="newer")

    [action] = _apply(svc, issue)

    assert action.status == "applied"
    if kind == "stale_claim":
        assert "Keep this." in note.read_text() and "src/gone.py" not in note.read_text()
    else:
        assert not note.exists()


@pytest.mark.parametrize("kind", ["orphan_page", "contradiction", "stale_claim"])
def test_a_note_whose_file_leads_outside_the_store_is_named_as_such(kind, svc, audit_base):
    """Its key is valid, so the report must not blame the key. The outside file stays."""
    note, issue = _note_and_issue(svc, kind, "linked")
    outside = svc.base_dir.parent / "outside.md"
    note.rename(outside)
    note.symlink_to(outside)
    text = outside.read_text(encoding="utf-8")

    [action] = _apply(svc, issue)

    assert action.status == ("applied" if kind == "contradiction" else "skipped")
    assert "the path of its file is not allowed" in action.description
    assert "no note can have this key" not in action.description
    assert outside.read_text(encoding="utf-8") == text
    if kind == "contradiction":
        assert "the path of its file is not allowed" in _read_audit(audit_base)


@pytest.mark.parametrize("kind", ["orphan_page", "contradiction", "stale_claim"])
def test_a_key_that_no_note_can_have_changes_no_other_note(kind, svc, audit_base):
    """The cleaned-up form of ``Old.Note`` is the key of a real note."""
    kept, issue = _note_and_issue(svc, kind, "oldnote")
    kept_text = kept.read_text(encoding="utf-8")
    if kind == "contradiction":
        with svc._get_db_session() as db:
            db.add(
                MemoryMetadataModel(
                    key="Old.Note",
                    memory_type="reference",
                    scope="global",
                    file_path="Old.Note.md",
                    updated_at=datetime(2019, 1, 1, tzinfo=timezone.utc),
                )
            )
            db.commit()

    [action] = _apply(svc, dataclasses.replace(issue, key="Old.Note"))

    assert kept.read_text(encoding="utf-8") == kept_text
    # The contradiction's loser still loses its row, as before.
    assert action.status == ("applied" if kind == "contradiction" else "skipped")
    assert _row(svc, "Old.Note") is None


class TestHealAndForget:
    @pytest.mark.parametrize("first", ["forget", "heal"])
    def test_forget_and_heal_never_wait_for_each_other(self, first, svc, audit_base, monkeypatch):
        """Whichever holds the note first, the other gives up or finishes in bounded time.

        Forget waits at most MEMORY_FORGET_LOCK_TIMEOUT_SECONDS for the note, then says
        busy; heal never waits for a note. So neither can block the other for ever.
        """
        from cli_agent_orchestrator.services import memory_service as memory_service_module
        from cli_agent_orchestrator.services.memory_service import MemoryNoteBusyError

        monkeypatch.setattr(memory_service_module, "MEMORY_FORGET_LOCK_TIMEOUT_SECONDS", 0.3)
        key = "shared"
        _store(svc, key, "See src/gone.py.")
        note = svc.get_wiki_path("global", None, key)
        paused, release = threading.Event(), threading.Event()
        results: dict = {}

        def forget():
            try:
                results["forget"] = _run(forgetter.forget(key, "global")).action
            except MemoryNoteBusyError:
                results["forget"] = "busy"

        def heal_once():
            results["heal"] = [(a.status, a.description) for a in _apply(svc, _stale(key))]

        forgetter = MemoryService(base_dir=svc.base_dir, db_engine=svc._db_engine)
        if first == "forget":
            real_update_index = forgetter._update_index

            def pause_in_forget(*args, **kwargs):
                paused.set()
                assert release.wait(30)
                return real_update_index(*args, **kwargs)

            forgetter._update_index = pause_in_forget  # forget now holds the note's lock
            holder, other = threading.Thread(target=forget, daemon=True), heal_once
        else:
            real_strip = wiki_healer._strip_stale_paragraph

            def pause_in_heal(*args):
                paused.set()
                assert release.wait(30)
                return real_strip(*args)

            monkeypatch.setattr(wiki_healer, "_strip_stale_paragraph", pause_in_heal)
            holder, other = threading.Thread(target=heal_once, daemon=True), forget

        holder.start()
        assert paused.wait(30), "the first operation never took the note's lock"
        second = threading.Thread(target=other, daemon=True)
        second.start()
        second.join(timeout=10)
        assert not second.is_alive(), "the second operation waited for the first for ever"
        release.set()
        holder.join(timeout=30)
        assert not holder.is_alive(), "the first operation never finished"

        if first == "forget":
            assert results["forget"] == "deleted"
            assert results["heal"] == [("skipped", f"{key} is being written; not healed")]
        else:
            assert results["forget"] == "busy"
            assert [status for status, _ in results["heal"]] == ["applied"]
            assert note.exists()
            assert _run(forgetter.forget(key, "global")).action == "deleted"
        assert _lock_is_free(_note_lock_path(note))
