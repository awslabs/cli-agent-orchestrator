"""Security isolation tests for the per-worker Kimi runtime home.

Two findings live here:

**Login loss.** Workers used to get their own copy of ``credentials/``. Every
token refresh invalidates the previous refresh token, so a refresh in a worker
killed the operator's login. The login directories are now shared.

**Finding 2 (P3).** ``_copy_trust_tree`` did ``entries = sorted(scan, ...)``,
which materialised the *entire* source directory before :data:`MAX_TRUST_ENTRIES`
was applied. The record count was bounded but the enumeration, allocation and
scandir consumption were not.

All tests use ``tmp_path`` only; the real ``~/.kimi-code`` is never touched.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Dict

import pytest

from cli_agent_orchestrator.providers import kimi_runtime_home as mod
from cli_agent_orchestrator.providers.kimi_runtime_home import (
    MAX_TRUST_ENTRIES,
    TRUST_DIR_NAME,
    KimiCodeRuntimeHomeBuilder,
)


def _build(source: Path, temp: Path):
    return KimiCodeRuntimeHomeBuilder(source, temp).build()


def _rotate(home: Path, token: str) -> None:
    """Store a refreshed token the way Kimi does: temp file, then rename."""

    tmp = home / "credentials" / f"kimi-code.json.tmp.{token}"
    tmp.write_text(token)
    os.rename(tmp, home / "credentials" / "kimi-code.json")


class TestLoginIsShared:
    """A login has one valid copy, because a refresh invalidates the old token."""

    def _source(self, tmp_path: Path) -> Path:
        source = tmp_path / "src"
        (source / "credentials").mkdir(parents=True)
        (source / "credentials" / "kimi-code.json").write_text("t0")
        return source

    def test_refresh_reaches_the_operator_and_every_worker(self, tmp_path):
        source = self._source(tmp_path)
        a = _build(source, tmp_path / "a").home
        b = _build(source, tmp_path / "b").home

        for writer, token in ((a, "t1"), (source, "t2"), (b, "t3")):
            _rotate(writer, token)
            for reader in (source, a, b):
                assert (reader / "credentials" / "kimi-code.json").read_text() == token

    def test_refresh_lock_is_shared(self, tmp_path):
        """Kimi locks by creating the directory ``oauth/<name>.lock``."""

        source = self._source(tmp_path)
        a = _build(source, tmp_path / "a").home
        b = _build(source, tmp_path / "b").home

        (a / "oauth" / "kimi-code.lock").mkdir()

        for other in (source, b):
            with pytest.raises(FileExistsError):
                (other / "oauth" / "kimi-code.lock").mkdir()

    def test_first_login_in_a_worker_outlives_it(self, tmp_path):
        source = tmp_path / "src"
        source.mkdir()
        builder = KimiCodeRuntimeHomeBuilder(source, tmp_path / "temp")
        home = builder.build().home
        _rotate(home, "new-login")

        assert builder.cleanup() is True

        assert not home.exists()
        assert (source / "credentials" / "kimi-code.json").read_text() == "new-login"
        assert stat.S_IMODE(os.stat(source / "credentials").st_mode) == 0o700

    def test_login_is_not_shared_without_the_lock(self, tmp_path):
        source = self._source(tmp_path)
        (source / "oauth").write_text("not a directory")

        result = _build(source, tmp_path / "temp")

        assert result.skipped_dirs == ["credentials", "oauth"]
        assert not (result.home / "credentials").exists()
        assert (source / "credentials" / "kimi-code.json").read_text() == "t0"

    def test_missing_source_home_is_not_created(self, tmp_path):
        result = _build(tmp_path / "absent", tmp_path / "temp")

        assert not (tmp_path / "absent").exists()
        assert result.skipped_dirs == ["credentials", "oauth"]


class _CountingScandir:
    """Wrap a real ``os.scandir`` result and count pulled entries."""

    def __init__(self, inner, counter: Dict[str, int]) -> None:
        self._inner = inner
        self._iter = iter(inner)
        self._counter = counter

    def __iter__(self) -> "_CountingScandir":
        return self

    def __next__(self):
        entry = next(self._iter)
        self._counter["pulled"] += 1
        return entry

    def __enter__(self) -> "_CountingScandir":
        return self

    def __exit__(self, *exc: object) -> bool:
        self.close()
        return False

    def close(self) -> None:
        self._inner.close()


class TestTrustTraversalBudget:
    """Finding 2 — the budget must bound enumeration, not just processing."""

    def test_scandir_iterator_is_not_drained_past_the_budget(self, tmp_path, monkeypatch):
        """The exact reproduction: 10,000 entries, budget 4,096.

        Pre-fix the record count was bounded but ``sorted(scan)`` drained the
        whole directory, consuming all 10,000 iterator entries. The iterator
        itself must stop at the budget.
        """

        source = tmp_path / "src"
        source.mkdir()
        trust = source / TRUST_DIR_NAME
        trust.mkdir()
        total = 10_000
        for i in range(total):
            (trust / f"wd_{i:05d}").write_text("{}")

        counter = {"pulled": 0}
        real_scandir = os.scandir

        def counting_scandir(path, *args, **kwargs):
            return _CountingScandir(real_scandir(path, *args, **kwargs), counter)

        monkeypatch.setattr(mod.os, "scandir", counting_scandir)

        result = _build(source, tmp_path / "temp")

        assert result.trust_truncated is True
        assert len(result.trust_records) == MAX_TRUST_ENTRIES
        # The bound is the budget plus a single look-ahead entry used only to
        # detect that more work remains; it is emphatically not `total`.
        assert counter["pulled"] <= MAX_TRUST_ENTRIES + 1, counter["pulled"]

    def test_many_entries_are_not_fully_enumerated(self, tmp_path, monkeypatch):
        source = tmp_path / "src"
        source.mkdir()
        trust = source / TRUST_DIR_NAME
        trust.mkdir()
        total = MAX_TRUST_ENTRIES * 3 + 7
        for i in range(total):
            (trust / f"d{i:05d}").mkdir()

        counter: Dict[str, int] = {"pulled": 0}
        real_scandir = os.scandir

        def counting_scandir(path, *args, **kwargs):
            return _CountingScandir(real_scandir(path, *args, **kwargs), counter)

        monkeypatch.setattr(mod.os, "scandir", counting_scandir)

        result = _build(source, tmp_path / "temp")

        assert result.trust_truncated is True
        assert counter["pulled"] <= MAX_TRUST_ENTRIES + 1, counter["pulled"]

    def test_exact_budget_is_not_reported_as_truncated(self, tmp_path, monkeypatch):
        """Boundary preserved: exactly MAX entries is complete, not truncated."""

        source = tmp_path / "src"
        source.mkdir()
        trust = source / TRUST_DIR_NAME
        trust.mkdir()
        for i in range(MAX_TRUST_ENTRIES):
            (trust / f"f{i:05d}").write_text("{}")

        counter: Dict[str, int] = {"pulled": 0}
        real_scandir = os.scandir

        def counting_scandir(path, *args, **kwargs):
            return _CountingScandir(real_scandir(path, *args, **kwargs), counter)

        monkeypatch.setattr(mod.os, "scandir", counting_scandir)

        result = _build(source, tmp_path / "temp")

        assert result.trust_truncated is False
        assert len(result.trust_records) == MAX_TRUST_ENTRIES
        assert counter["pulled"] == MAX_TRUST_ENTRIES


class TestPreservedTreeSymlinkPolicy:
    """Finding 3 (P2) — a preserved tree keeps a user's links *and* their meaning.

    ``skills/`` and ``plugins/`` are ordinary preserved trees, so their symlinks
    are user semantics and are reproduced verbatim. That is correct only while the
    link still names the same target after the tree moves: the runtime home is a
    different directory, so a *relative* link that left the source home left the
    runtime home too and dangled — reproduced, a linked shared skills directory
    existed in the real home and did not exist for the worker. Absolute links are
    stable, and relative links inside the tree keep their text because the
    preserved structure resolves them the same way.
    """

    def test_external_relative_link_keeps_its_target(self, tmp_path):
        """The linked-in skill is readable from the runtime home."""

        source = tmp_path / "src"
        skills = source / "skills"
        skills.mkdir(parents=True)
        shared = tmp_path / "shared-skills"
        shared.mkdir()
        (shared / "SKILL.md").write_text("shared skill")
        # A link that leaves the source home, exactly as an operator would make it.
        (skills / "shared").symlink_to(os.path.relpath(shared, skills))

        result = _build(source, tmp_path / "temp")

        link = result.home / "skills" / "shared"
        assert link.is_symlink()
        assert link.exists(), "the linked skill must still resolve in the runtime home"
        assert (link / "SKILL.md").read_text() == "shared skill"

    def test_internal_relative_link_is_preserved_verbatim(self, tmp_path):
        """A link inside the tree keeps its relative text and still resolves."""

        source = tmp_path / "src"
        skills = source / "skills"
        skills.mkdir(parents=True)
        (skills / "SKILL.md").write_text("internal skill")
        (skills / "alias").symlink_to("SKILL.md")

        result = _build(source, tmp_path / "temp")

        link = result.home / "skills" / "alias"
        assert os.readlink(link) == "SKILL.md"
        assert link.read_text() == "internal skill"

    def test_absolute_link_keeps_its_target(self, tmp_path):
        source = tmp_path / "src"
        skills = source / "skills"
        skills.mkdir(parents=True)
        shared = tmp_path / "shared-skills"
        shared.mkdir()
        (shared / "SKILL.md").write_text("absolute skill")
        (skills / "shared").symlink_to(shared)

        result = _build(source, tmp_path / "temp")

        link = result.home / "skills" / "shared"
        assert os.readlink(link) == str(shared)
        assert link.exists()

    def test_a_link_that_already_dangled_does_not_abort_the_build(self, tmp_path):
        """Rebasing must not turn a source-side dangling link into a failure."""

        source = tmp_path / "src"
        skills = source / "skills"
        skills.mkdir(parents=True)
        (skills / "gone").symlink_to("nested/missing")

        result = _build(source, tmp_path / "temp")

        link = result.home / "skills" / "gone"
        assert result.home.is_dir()
        assert link.is_symlink()
        assert not link.exists()
