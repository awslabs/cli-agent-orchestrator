"""SC-7 / U6 — stable project identity resolver tests.

Covers:
- **AC1** — Same git remote at two paths resolves to the same project_id.
- **AC2** — Directory rename does not orphan memories.
- **AC3** — Non-git directory falls back to SHA256[:12].
- **AC4** — ``plan_project_dir_migration`` is dry-run only.
- Source 1 — explicit override (env + settings.json memory.project_id).
- Helper coverage for ``_normalize_git_remote`` and override validation.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.clients.database import (
    Base,
    get_project_id_by_alias,
    list_aliases_for_project,
)
from cli_agent_orchestrator.services.memory_service import (
    MemoryService,
    ProjectIdentityResolutionError,
    _git_remote_identity,
    _normalize_git_remote,
    _validate_project_id_override,
    resolve_project_id,
)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _make_engine(db_path: Path) -> Any:
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return engine


def _make_svc(base_dir: Path, db_path: Path) -> MemoryService:
    engine = _make_engine(db_path)
    return MemoryService(base_dir=base_dir, db_engine=engine)


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the global SessionLocal at a test DB so alias writes land there."""
    db_path = tmp_path / "test.db"
    from cli_agent_orchestrator.clients import database as db_mod

    engine = _make_engine(db_path)
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(db_mod, "SessionLocal", TestSession, raising=True)
    return db_path


@pytest.fixture
def clear_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure explicit-override source is empty for tests targeting git/hash."""
    monkeypatch.delenv("CAO_PROJECT_ID", raising=False)

    def _no_override() -> dict:
        return {"enabled": True, "flush_threshold": 0.85}

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        _no_override,
        raising=True,
    )


@pytest.fixture(autouse=True)
def isolate_ssh_hostname_cache() -> Any:
    from cli_agent_orchestrator.services import memory_service
    from cli_agent_orchestrator.services.memory_service import _successful_ssh_hostname

    _successful_ssh_hostname.cache_clear()
    memory_service._ssh_failed_until.clear()
    yield
    _successful_ssh_hostname.cache_clear()
    memory_service._ssh_failed_until.clear()


def _init_repo(path: Path, remote_url: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", remote_url],
        cwd=path,
        check=True,
        capture_output=True,
    )


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True, timeout=2)
        return True
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


pytestmark = pytest.mark.skipif(not _git_available(), reason="git executable required for U6 tests")


# ---------------------------------------------------------------------------
# AC1 — same remote at two paths → same project_id
# ---------------------------------------------------------------------------


def test_ac1_same_git_remote_at_two_paths_resolves_same_project_id(
    tmp_path: Path, isolated_db: Path, clear_overrides: None
) -> None:
    remote = "git@github.com:acme/widgets.git"
    main = tmp_path / "main"
    worktree = tmp_path / "wt"
    _init_repo(main, remote)
    _init_repo(worktree, remote)

    svc = _make_svc(tmp_path / "mem", isolated_db)
    id_main = svc.resolve_scope_id("project", {"cwd": str(main)})
    id_wt = svc.resolve_scope_id("project", {"cwd": str(worktree)})

    assert id_main is not None
    assert id_main == id_wt

    main_hash = hashlib.sha256(os.path.realpath(main).encode()).hexdigest()[:12]
    wt_hash = hashlib.sha256(os.path.realpath(worktree).encode()).hexdigest()[:12]
    assert get_project_id_by_alias(main_hash) == id_main
    assert get_project_id_by_alias(wt_hash) == id_main


def test_credentialed_remote_url_is_not_persisted_as_alias(
    tmp_path: Path, isolated_db: Path, clear_overrides: None
) -> None:
    """A remote URL with embedded credentials must never reach the alias table.

    Git remotes commonly look like ``https://user:token@host/org/repo.git``.
    Resolving project identity records aliases, but the raw URL (and therefore
    the secret) must not be persisted — only the auth-stripped canonical id
    and the cwd-hash. See Copilot PR #262 HIGH finding.
    """
    secret = "s3cr3t-token"
    remote = f"https://alice:{secret}@github.com/acme/widgets.git"
    repo = tmp_path / "repo"
    _init_repo(repo, remote)

    svc = _make_svc(tmp_path / "mem", isolated_db)
    canonical = svc.resolve_scope_id("project", {"cwd": str(repo)})

    # Canonical id is auth-stripped.
    assert canonical == "github-com-acme-widgets"
    assert secret not in canonical

    # No alias row anywhere holds the raw URL, the secret, or kind=git_remote.
    aliases = list_aliases_for_project(canonical)
    assert all(a["kind"] != "git_remote" for a in aliases), "git_remote alias must not be recorded"
    for a in aliases:
        assert secret not in a["alias"], "credential leaked into alias value"
        assert remote not in a["alias"], "raw remote URL leaked into alias value"

    # Only the cwd-hash alias is recorded, and it still resolves correctly.
    cwd_hash = hashlib.sha256(os.path.realpath(repo).encode()).hexdigest()[:12]
    assert get_project_id_by_alias(cwd_hash) == canonical


# ---------------------------------------------------------------------------
# AC2 — rename keeps memories recallable
# ---------------------------------------------------------------------------


def test_ac2_rename_keeps_memories_recallable_via_alias(
    tmp_path: Path, isolated_db: Path, clear_overrides: None
) -> None:
    remote = "https://example.com/acme/renameable.git"
    before = tmp_path / "before"
    _init_repo(before, remote)

    svc = _make_svc(tmp_path / "mem", isolated_db)
    _run(
        svc.store(
            content="remembered across a rename",
            scope="project",
            memory_type="project",
            terminal_context={"cwd": str(before)},
            key="rename-key",
        )
    )

    after = tmp_path / "after"
    before.rename(after)

    hits = _run(
        svc.recall(
            scope="project",
            terminal_context={"cwd": str(after)},
            query="rename-key",
        )
    )
    assert any(h.key == "rename-key" for h in hits), hits


# ---------------------------------------------------------------------------
# AC3 — non-git falls back to cwd-hash
# ---------------------------------------------------------------------------


def test_ac3_non_git_falls_back_to_cwd_hash(
    tmp_path: Path, isolated_db: Path, clear_overrides: None
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    svc = _make_svc(tmp_path / "mem", isolated_db)
    scope_id = svc.resolve_scope_id("project", {"cwd": str(plain)})

    expected = hashlib.sha256(os.path.realpath(plain).encode()).hexdigest()[:12]
    assert scope_id == expected


# ---------------------------------------------------------------------------
# AC4 — dry-run migration planner
# ---------------------------------------------------------------------------


def test_ac4_plan_project_dir_migration_dry_run_actions(
    tmp_path: Path, isolated_db: Path, clear_overrides: None
) -> None:
    base = tmp_path / "mem"
    svc = _make_svc(base, isolated_db)
    canonical = "github-com-acme-widgets"
    alias = "deadbeefcafe"

    # Case 1: alias dir absent → none.
    plan = svc.plan_project_dir_migration(canonical, alias)
    assert plan["action"] == "none"
    assert plan["dry_run"] is True

    # Case 2: alias dir has content, canonical absent → rename.
    (base / alias / "wiki" / "project").mkdir(parents=True)
    (base / alias / "wiki" / "project" / "note.md").write_text("x")
    plan = svc.plan_project_dir_migration(canonical, alias)
    assert plan["action"] == "rename"
    assert "wiki/project/note.md" in plan["files"]
    assert (base / alias / "wiki" / "project" / "note.md").exists()
    assert not (base / canonical).exists()

    # Case 3: both exist with content → merge.
    (base / canonical / "wiki" / "project").mkdir(parents=True)
    (base / canonical / "wiki" / "project" / "other.md").write_text("y")
    plan = svc.plan_project_dir_migration(canonical, alias)
    assert plan["action"] == "merge"

    # Case 4: canonical exists empty → conflict.
    empty_alias = "0" * 12
    (base / empty_alias).mkdir()
    plan = svc.plan_project_dir_migration(canonical, empty_alias)
    assert plan["action"] == "conflict"


# ---------------------------------------------------------------------------
# Source 1 — explicit override (env + settings)
# ---------------------------------------------------------------------------


def test_explicit_project_id_from_env_wins_over_git(
    tmp_path: Path, isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path / "repo", "git@github.com:someone/else.git")
    monkeypatch.setenv("CAO_PROJECT_ID", "my-canonical-id")

    svc = _make_svc(tmp_path / "mem", isolated_db)
    scope_id = svc.resolve_scope_id("project", {"cwd": str(tmp_path / "repo")})

    assert scope_id == "my-canonical-id"
    aliases = list_aliases_for_project("my-canonical-id")
    kinds = {a["kind"] for a in aliases}
    assert "cwd_hash" in kinds


def test_explicit_project_id_from_settings_when_env_absent(
    tmp_path: Path,
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """settings.json ``memory.project_id`` is used when the env var is unset."""
    monkeypatch.delenv("CAO_PROJECT_ID", raising=False)

    def _settings() -> dict:
        return {"enabled": True, "flush_threshold": 0.85, "project_id": "from-settings"}

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        _settings,
        raising=True,
    )

    svc = _make_svc(tmp_path / "mem", isolated_db)
    scope_id = svc.resolve_scope_id("project", {"cwd": str(tmp_path / "plain")})

    assert scope_id == "from-settings"


# ---------------------------------------------------------------------------
# Alias uniqueness — an alias maps to exactly one canonical project_id
# ---------------------------------------------------------------------------


def test_alias_upserts_to_single_project_id(isolated_db: Path) -> None:
    """Re-recording an alias for a new project_id repoints it, never duplicates.

    A cwd-hash first resolved via an explicit override and later via its git
    remote must end up mapping to exactly one canonical id, so reverse lookups
    are deterministic.
    """
    from cli_agent_orchestrator.clients.database import record_project_alias

    alias = "deadbeefcafe"

    # First resolution maps the cwd-hash to an override-supplied id.
    record_project_alias("override-id", alias, "cwd_hash")
    assert get_project_id_by_alias(alias) == "override-id"

    # Later, the same cwd resolves via its git remote: the alias repoints.
    record_project_alias("github-com-acme-widgets", alias, "cwd_hash")
    assert get_project_id_by_alias(alias) == "github-com-acme-widgets"

    # Exactly one mapping exists for the alias — no duplicate rows.
    old = [a for a in list_aliases_for_project("override-id") if a["alias"] == alias]
    new = [a for a in list_aliases_for_project("github-com-acme-widgets") if a["alias"] == alias]
    assert old == []
    assert len(new) == 1


# ---------------------------------------------------------------------------
# _normalize_git_remote shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("git@github.com:acme/widgets.git", "github-com-acme-widgets"),
        ("https://github.com/acme/widgets.git", "github-com-acme-widgets"),
        ("https://github.com/acme/widgets/", "github-com-acme-widgets"),
        ("https://user:token@git.example.com/a/b.git", "git-example-com-a-b"),
        ("ssh://git@gitlab.com/org/repo", "gitlab-com-org-repo"),
        ("", "unknown"),
    ],
)
def test_normalize_git_remote_produces_safe_stable_id(url: str, expected: str) -> None:
    assert _normalize_git_remote(url) == expected


# ---------------------------------------------------------------------------
# Defensive — git unavailable / non-repo cwd
# ---------------------------------------------------------------------------


def test_git_remote_identity_returns_none_for_non_repo(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _git_remote_identity(plain) is None


def test_resolver_survives_filenotfound_on_git(
    tmp_path: Path, isolated_db: Path, clear_overrides: None
) -> None:
    (tmp_path / "plain").mkdir()
    svc = _make_svc(tmp_path / "mem", isolated_db)
    with patch(
        "cli_agent_orchestrator.services.memory_service.subprocess.run",
        side_effect=FileNotFoundError("git not installed"),
    ):
        scope_id = svc.resolve_scope_id("project", {"cwd": str(tmp_path / "plain")})
    expected = hashlib.sha256(os.path.realpath(tmp_path / "plain").encode()).hexdigest()[:12]
    assert scope_id == expected


# ---------------------------------------------------------------------------
# Alias bookkeeping is opportunistic
# ---------------------------------------------------------------------------


def test_record_alias_swallows_db_error_without_breaking_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("db exploded")

    monkeypatch.setattr(
        "cli_agent_orchestrator.clients.database.record_project_alias",
        _boom,
        raising=True,
    )
    monkeypatch.setenv("CAO_PROJECT_ID", "stable-id")

    svc = MemoryService(base_dir=tmp_path / "mem")
    scope_id = svc.resolve_scope_id("project", {"cwd": str(tmp_path)})
    assert scope_id == "stable-id"


# ---------------------------------------------------------------------------
# Override validation — reject, don't sanitize
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    ["has/slash", "has space", "has\x00null", "!@#$", "a" * 129, ""],
)
def test_validate_project_id_override_rejects_bad_input(bad_value: str) -> None:
    with pytest.raises(ValueError):
        _validate_project_id_override(bad_value)


@pytest.mark.parametrize(
    "good_value",
    ["my-project", "acme.widgets", "CamelCase_123", "a", "a" * 128],
)
def test_validate_project_id_override_accepts_whitelist(good_value: str) -> None:
    assert _validate_project_id_override(good_value) == good_value


# ---------------------------------------------------------------------------
# resolve_project_id raises when all sources fail
# ---------------------------------------------------------------------------


def test_resolve_project_id_raises_when_all_sources_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CAO_PROJECT_ID", raising=False)

    def _no_override() -> dict:
        return {"enabled": True, "flush_threshold": 0.85}

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        _no_override,
        raising=True,
    )
    with pytest.raises(ProjectIdentityResolutionError):
        resolve_project_id(None)


# ---------------------------------------------------------------------------
# Legacy cwd-hash dir remains searchable via alias
# ---------------------------------------------------------------------------


def test_legacy_cwd_hash_dir_remains_searchable_after_alias_recorded(
    tmp_path: Path, isolated_db: Path, clear_overrides: None
) -> None:
    base = tmp_path / "mem"
    base.mkdir()
    repo = tmp_path / "repo"
    _init_repo(repo, "https://example.com/acme/legacy.git")

    svc = _make_svc(base, isolated_db)

    canonical = svc.resolve_scope_id("project", {"cwd": str(repo)})
    assert canonical is not None

    legacy_hash = hashlib.sha256(os.path.realpath(repo).encode()).hexdigest()[:12]
    assert legacy_hash != canonical

    legacy_wiki_dir = base / legacy_hash / "wiki" / "project"
    legacy_wiki_dir.mkdir(parents=True)
    (base / canonical).mkdir()

    dirs = svc._get_search_dirs("project", {"cwd": str(repo)})
    dir_names = {d.name for d in dirs}
    assert legacy_hash in dir_names
    assert canonical in dir_names


def test_v2_ssh_alias_and_https_share_project_and_notes(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.services import memory_service

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    original_run = memory_service.subprocess.run

    def ssh_host(command, **kwargs):
        if command[:2] == ["ssh", "-G"]:
            return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")
        return original_run(command, **kwargs)

    monkeypatch.setattr(memory_service.subprocess, "run", ssh_host)
    alias_repo = tmp_path / "alias"
    web_repo = tmp_path / "web"
    ssh_repo = tmp_path / "ssh"
    _init_repo(alias_repo, "git@github-work:acme/widgets.git")
    _init_repo(web_repo, "https://github.com/acme/widgets.git")
    _init_repo(ssh_repo, "ssh://git@github.com/Acme/Widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    assert (
        resolve_project_id(alias_repo)
        == resolve_project_id(web_repo)
        == resolve_project_id(ssh_repo)
    )
    assert resolve_project_id(alias_repo) == "github-com-acme-widgets"
    assert (
        memory_service._canonical_remote_id("SSH://git@GITHUB-WORK/Acme/Widgets.GIT")
        == "github-com-acme-widgets"
    )
    from cli_agent_orchestrator.clients.database import list_project_spellings

    assert {"ssh:github-work-acme-widgets", "https:github-com-acme-widgets"} <= set(
        list_project_spellings("github-com-acme-widgets")
    )
    old = svc.base_dir / "github-work-acme-widgets"
    old.mkdir(parents=True)
    assert old in svc._get_search_dirs("project", {"cwd": str(web_repo)})


def test_v2_port_443_ssh_and_https_share_project(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.services import memory_service, settings_service

    monkeypatch.setattr(
        settings_service,
        "get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    original_run = memory_service.subprocess.run
    ssh_calls = []

    def ssh_host(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["ssh", "-G"]:
            ssh_calls.append(command[2])
            return subprocess.CompletedProcess(command, 0, "hostname ssh.github.com\n", "")
        return original_run(command, **kwargs)

    monkeypatch.setattr(memory_service.subprocess, "run", ssh_host)
    scp_repo = tmp_path / "scp"
    uri_repo = tmp_path / "uri"
    web_repo = tmp_path / "web"
    _init_repo(scp_repo, "git@github.com:acme/widgets.git")
    _init_repo(uri_repo, "ssh://git@github.com/acme/widgets.git")
    _init_repo(web_repo, "https://github.com/acme/widgets.git")
    assert {resolve_project_id(repo) for repo in (scp_repo, uri_repo, web_repo)} == {
        "github-com-acme-widgets"
    }
    assert ssh_calls == []


def test_v2_dotless_ssh_alias_joins_https_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_agent_orchestrator.services import memory_service

    ssh_calls = []

    def ssh_host(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        ssh_calls.append(command[2])
        return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")

    monkeypatch.setattr(memory_service.subprocess, "run", ssh_host)
    assert memory_service._canonical_remote_id("git@github-work:acme/widgets.git") == (
        memory_service._canonical_remote_id("https://github.com/acme/widgets.git")
    )
    assert ssh_calls == ["github-work"]


def test_v2_dotted_ssh_alias_is_not_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_agent_orchestrator.services import memory_service

    ssh_calls = []

    def ssh_host(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        ssh_calls.append(command[2])
        return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")

    monkeypatch.setattr(memory_service.subprocess, "run", ssh_host)
    assert memory_service._canonical_remote_id("git@gh.work:acme/widgets.git") == (
        "gh-work-acme-widgets"
    )
    assert ssh_calls == []


def test_v2_no_git_gains_remote_and_split_restores_search(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import (
        list_project_joins,
        list_project_paths,
        split_project_join,
    )

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    svc = _make_svc(tmp_path / "memory", isolated_db)
    local_id = resolve_project_id(plain)
    (svc.base_dir / local_id).mkdir(parents=True)
    _init_repo(plain, "https://github.com/acme/widgets.git")
    canonical = resolve_project_id(plain)
    assert canonical == "github-com-acme-widgets"
    assert svc.base_dir / local_id in svc._get_search_dirs("project", {"cwd": str(plain)})
    joins = list_project_joins(canonical)
    assert len(joins) == 1
    assert os.path.realpath(plain) in list_project_paths(local_id)
    split_project_join(joins[0]["id"])
    assert svc.base_dir / local_id not in svc._get_search_dirs("project", {"cwd": str(plain)})


def test_v2_set_url_and_fork_are_not_joined_automatically(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_project_joins

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    repo = tmp_path / "repo"
    fork = tmp_path / "fork"
    _init_repo(repo, "https://github.com/acme/widgets.git")
    _init_repo(fork, "https://github.com/other/widgets.git")
    assert resolve_project_id(repo) != resolve_project_id(fork)
    assert "github-com-acme-widgets" not in {
        item["source_id"] for item in list_project_joins(resolve_project_id(fork))
    }
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/newowner/widgets.git"],
        cwd=repo,
        capture_output=True,
        check=True,
    )
    new_id = resolve_project_id(repo)
    assert "github-com-acme-widgets" not in {
        item["source_id"] for item in list_project_joins(new_id)
    }
    assert "github-com-other-widgets" not in {
        item["source_id"] for item in list_project_joins(new_id)
    }


def test_v2_existing_alias_stays_exactly_intact_through_join_and_split(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_project_joins, split_project_join

    repo = tmp_path / "repo"
    _init_repo(repo, "https://github.com/acme/widgets.git")
    old_id = resolve_project_id(repo)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    note_file = svc.base_dir / old_id / "wiki" / "project" / "old-note.md"
    note_file.parent.mkdir(parents=True)
    original_bytes = b"# Original project note\n\r\nDo not rewrite this file.\n"
    note_file.write_bytes(original_bytes)
    cwd_hash = hashlib.sha256(os.path.realpath(repo).encode()).hexdigest()[:12]
    previous = list_aliases_for_project(old_id)
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/newowner/widgets.git"],
        cwd=repo,
        capture_output=True,
        check=True,
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    new_id = resolve_project_id(repo)
    join = next(item for item in list_project_joins(new_id) if item["source_id"] == old_id)
    assert note_file.read_bytes() == original_bytes
    assert list_aliases_for_project(old_id) == previous
    assert get_project_id_by_alias(cwd_hash) == old_id
    split_project_join(join["id"])
    resolve_project_id(repo)
    assert list_aliases_for_project(old_id) == previous
    assert note_file.read_bytes() == original_bytes
    assert not any(item["source_id"] == old_id for item in list_project_joins(new_id))


def test_v2_disabled_preserves_legacy_remote_and_no_join(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_project_joins

    repo = tmp_path / "repo"
    _init_repo(repo, "git@github-work:acme/widgets.git")
    from cli_agent_orchestrator.services import memory_service

    original_run = memory_service.subprocess.run

    def only_git(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command[:2] != ["ssh", "-G"]
        return original_run(command, **kwargs)

    monkeypatch.setattr(memory_service.subprocess, "run", only_git)
    assert resolve_project_id(repo) == "github-work-acme-widgets"
    assert list_project_joins("github-com-acme-widgets") == []


def test_v2_failed_ssh_lookup_does_not_guess_a_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_agent_orchestrator.services import memory_service

    monkeypatch.setattr(
        memory_service.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, "hostname github.com\n", "invalid SSH configuration"
        ),
    )
    assert (
        memory_service._canonical_remote_id("git@github-work:acme/widgets.git")
        == "github-work-acme-widgets"
    )


def test_v2_invalid_flag_keeps_legacy_resolution(
    tmp_path: Path, isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAO_PROJECT_ID", raising=False)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": "invalid"},
    )
    repo = tmp_path / "repo"
    _init_repo(repo, "git@github-work:acme/widgets.git")
    assert resolve_project_id(repo) == "github-work-acme-widgets"


def test_v2_recall_and_injection_from_second_remote_spelling(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_project_joins, split_project_join

    repo = tmp_path / "alias"
    reader = tmp_path / "web"
    _init_repo(repo, "git@github-work:acme/widgets.git")
    _init_repo(reader, "https://github.com/acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _run(
        svc.store(
            content="Project context shared through proven remote identity",
            scope="project",
            memory_type="project",
            key="identity-test-note",
            terminal_context={"cwd": str(repo)},
        )
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    from cli_agent_orchestrator.services import memory_service

    original_run = memory_service.subprocess.run

    def ssh_host(command, **kwargs):
        if command[:2] == ["ssh", "-G"]:
            return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")
        return original_run(command, **kwargs)

    monkeypatch.setattr(memory_service.subprocess, "run", ssh_host)
    resolve_project_id(repo)
    context = {"cwd": str(reader)}
    hits = _run(svc.recall(query="identity-test-note", scope="project", terminal_context=context))
    assert {hit.key for hit in hits} == {"identity-test-note"}
    assert "identity-test-note" in svc.get_memory_context(context)
    receipt = next(
        join
        for join in list_project_joins(resolve_project_id(reader))
        if join["source_id"] == "github-work-acme-widgets"
    )
    split_project_join(receipt["id"])
    assert (
        _run(svc.recall(query="identity-test-note", scope="project", terminal_context=context))
        == []
    )
    assert "identity-test-note" not in svc.get_memory_context(context)
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory

    linked = CliRunner().invoke(memory, ["project", "link", receipt["id"]])
    assert linked.exit_code == 0, linked.output
    hits = _run(svc.recall(query="identity-test-note", scope="project", terminal_context=context))
    assert {hit.key for hit in hits} == {"identity-test-note"}
    assert "identity-test-note" in svc.get_memory_context(context)


def test_v2_join_event_records_link_and_split(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import (
        ProjectJoinEventModel,
        SessionLocal,
        link_project_join,
        list_project_joins,
        split_project_join,
    )

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    repo = tmp_path / "checkout"
    _init_repo(repo, "https://example.com/acme/widgets.git")
    join_id = list_project_joins(resolve_project_id(repo))[0]["id"]
    assert split_project_join(join_id)
    assert link_project_join(join_id)
    with SessionLocal() as session:
        assert [
            row.action
            for row in session.query(ProjectJoinEventModel)
            .filter_by(join_id=join_id)
            .order_by(ProjectJoinEventModel.id)
            .all()
        ] == ["join", "split", "link"]


def test_v2_cli_which_list_split(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory
    from cli_agent_orchestrator.clients.database import list_project_joins

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    repo = tmp_path / "repo"
    _init_repo(repo, "https://github.com/acme/widgets.git")
    monkeypatch.chdir(repo)
    runner = CliRunner()
    which = runner.invoke(memory, ["which"])
    assert which.exit_code == 0, which.output
    assert "github-com-acme-widgets" in which.output
    assert os.path.realpath(repo) in which.output
    join = list_project_joins("github-com-acme-widgets")[0]
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service",
        lambda: _make_svc(tmp_path / "memory", isolated_db),
    )
    listed = runner.invoke(memory, ["project", "list"])
    assert listed.exit_code == 0, listed.output
    assert join["id"] in listed.output
    split = runner.invoke(memory, ["project", "split", join["id"]])
    assert split.exit_code == 0, split.output
    assert list_project_joins("github-com-acme-widgets") == []


def test_v2_display_name_keeps_hyphenated_repository_name(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import get_project_display_name

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    repo = tmp_path / "checkout"
    _init_repo(repo, "https://example.com/acme/cli-agent-orchestrator.git")
    project_id = resolve_project_id(repo)
    assert get_project_display_name(project_id) == "cli-agent-orchestrator"


def test_v2_database_failure_does_not_block_canonical_identity(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients import database

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    repo = tmp_path / "checkout"
    _init_repo(repo, "https://example.com/acme/widgets.git")

    def unavailable(*args: Any) -> None:
        raise OSError("database unavailable")

    for name in (
        "record_project_display_name",
        "get_or_record_project_path",
        "record_project_spelling",
        "record_project_join",
        "get_project_join_target",
        "get_project_id_by_alias",
    ):
        monkeypatch.setattr(database, name, unavailable)
    assert resolve_project_id(repo) == "example-com-acme-widgets"


def test_v2_ssh_hostname_cached_for_process(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.services import memory_service

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    repo = tmp_path / "checkout"
    _init_repo(repo, "git@github-work:acme/widgets.git")
    original_run = memory_service.subprocess.run
    ssh_calls = []

    def count_ssh(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["ssh", "-G"]:
            ssh_calls.append(command)
            return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")
        return original_run(command, **kwargs)

    monkeypatch.setattr(memory_service.subprocess, "run", count_ssh)
    assert resolve_project_id(repo) == "github-com-acme-widgets"
    assert resolve_project_id(repo) == "github-com-acme-widgets"
    assert len(ssh_calls) == 1


def test_identity_cli_reports_missing_tables(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory
    from cli_agent_orchestrator.clients import database

    engine = database.SessionLocal.kw["bind"]
    database.Base.metadata.tables["project_identity_joins"].drop(bind=engine)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    for arguments in (["which"], ["project", "list"]):
        result = runner.invoke(memory, arguments)
        assert result.exit_code != 0
        assert "cao init" in result.output
        assert "cao-server" in result.output


def test_v2_cli_link_reactivates_only_undone_receipt(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory
    from cli_agent_orchestrator.clients.database import list_project_joins

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    repo = tmp_path / "checkout"
    _init_repo(repo, "https://example.com/acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    project_id = resolve_project_id(repo)
    join = list_project_joins(project_id)[0]
    source_dir = svc.base_dir / join["source_id"]
    source_dir.mkdir(parents=True)
    (source_dir / "index.md").write_text("legacy note", encoding="utf-8")
    context = {"cwd": str(repo)}
    assert source_dir in svc._get_search_dirs("project", context)
    runner = CliRunner()
    active = runner.invoke(memory, ["project", "link", join["id"]])
    assert active.exit_code != 0 and "already active" in active.output
    assert runner.invoke(memory, ["project", "split", join["id"]]).exit_code == 0
    assert source_dir not in svc._get_search_dirs("project", context)
    unknown = runner.invoke(memory, ["project", "link", "not-a-receipt"])
    assert unknown.exit_code != 0 and "Unknown" in unknown.output
    linked = runner.invoke(memory, ["project", "link", join["id"]])
    assert linked.exit_code == 0, linked.output
    assert source_dir in svc._get_search_dirs("project", context)


def test_v2_bad_join_and_alias_do_not_hide_remaining_search_dirs(
    tmp_path: Path,
    isolated_db: Path,
    clear_overrides: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from cli_agent_orchestrator.clients import database

    repo = tmp_path / "checkout"
    _init_repo(repo, "https://example.com/acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    source_dir = svc.base_dir / "good-source"
    alias_dir = svc.base_dir / "good-alias"
    other_kind_dir = svc.base_dir / "other-kind"
    for directory in (source_dir, alias_dir, other_kind_dir):
        directory.mkdir(parents=True)

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": True}},
    )
    monkeypatch.setattr(
        database,
        "list_project_joins",
        lambda target: [{"source_id": "../invalid-source"}, {"source_id": "good-source"}],
    )
    monkeypatch.setattr(
        database,
        "list_aliases_for_project",
        lambda target: (
            [
                {"alias": "../invalid-alias", "kind": "cwd_hash"},
                {"alias": "good-alias", "kind": "cwd_hash"},
                {"alias": "other-kind", "kind": "git_remote"},
            ]
            if target == "good-source"
            else []
        ),
    )

    with caplog.at_level("DEBUG", logger="cli_agent_orchestrator.services.memory_service"):
        dirs = svc._get_search_dirs("project", {"cwd": str(repo)})
    assert source_dir in dirs
    assert alias_dir in dirs
    assert other_kind_dir not in dirs
    assert "invalid-source" not in caplog.text
    assert "invalid-alias" not in caplog.text


# ---------------------------------------------------------------------------
# Round 7: review findings r3-r6 (second remote change, delete, CLI, ssh -G, ports)
# ---------------------------------------------------------------------------


def _enable_identity(monkeypatch: pytest.MonkeyPatch, enabled: bool = True) -> None:
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_memory_settings",
        lambda: {"project_identity": {"enabled": enabled}},
    )


def _set_url(repo: Path, url: str) -> None:
    subprocess.run(
        ["git", "remote", "set-url", "origin", url], cwd=repo, capture_output=True, check=True
    )


def _cwd_hash(path: Path) -> str:
    return hashlib.sha256(os.path.realpath(path).encode()).hexdigest()[:12]


def test_second_remote_change_hides_every_earlier_identity_but_list_all_finds_them(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, "https://github.com/a/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    id_a = resolve_project_id(repo)
    folder = _cwd_hash(repo)
    for name in (id_a, "github-com-b-widgets", "github-com-c-widgets", folder):
        (svc.base_dir / name).mkdir(parents=True)
    context = {"cwd": str(repo)}

    _set_url(repo, "https://github.com/b/widgets.git")
    assert resolve_project_id(repo) == "github-com-b-widgets"
    names_b = {d.name for d in svc._get_search_dirs("project", context)}
    assert "github-com-b-widgets" in names_b
    assert not ({id_a, folder} & names_b)

    _set_url(repo, "https://github.com/c/widgets.git")
    assert resolve_project_id(repo) == "github-com-c-widgets"
    names_c = {d.name for d in svc._get_search_dirs("project", context)}
    assert "github-com-c-widgets" in names_c
    assert not ({id_a, "github-com-b-widgets", folder} & names_c)
    all_names = {d.name for d in svc._get_search_dirs("project", context, scan_all=True)}
    assert {id_a, "github-com-b-widgets", folder} <= all_names


def _joined_note_setup(tmp_path: Path, isolated_db: Path, monkeypatch: pytest.MonkeyPatch):
    from cli_agent_orchestrator.services import memory_service

    original_run = memory_service.subprocess.run

    def ssh_host(command, **kwargs):
        if command[:2] == ["ssh", "-G"]:
            return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")
        return original_run(command, **kwargs)

    alias_repo = tmp_path / "alias"
    web_repo = tmp_path / "web"
    _init_repo(alias_repo, "git@github-work:acme/widgets.git")
    _init_repo(web_repo, "https://github.com/acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _run(
        svc.store(
            content="Stored under the old spelling",
            scope="project",
            memory_type="project",
            key="joined-note",
            terminal_context={"cwd": str(alias_repo)},
        )
    )
    _enable_identity(monkeypatch)
    monkeypatch.setattr(memory_service.subprocess, "run", ssh_host)
    resolve_project_id(alias_repo)
    return svc, web_repo


def test_forget_through_a_join_leaves_the_joined_note_in_place(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, web_repo = _joined_note_setup(tmp_path, isolated_db, monkeypatch)
    context = {"cwd": str(web_repo)}
    note = svc.base_dir / "github-work-acme-widgets" / "wiki" / "project" / "joined-note.md"
    assert note.exists()
    hits = _run(svc.recall(query="joined-note", scope="project", terminal_context=context))
    assert {hit.key for hit in hits} == {"joined-note"}
    before = note.read_bytes()
    result = _run(svc.forget(key="joined-note", scope="project", terminal_context=context))
    assert result.action == "absent"
    assert note.read_bytes() == before
    assert {
        hit.key
        for hit in _run(svc.recall(query="joined-note", scope="project", terminal_context=context))
    } == {"joined-note"}


def test_cli_delete_through_a_join_keeps_note_and_explains(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory

    svc, web_repo = _joined_note_setup(tmp_path, isolated_db, monkeypatch)
    note = svc.base_dir / "github-work-acme-widgets" / "wiki" / "project" / "joined-note.md"
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", lambda: svc
    )
    monkeypatch.chdir(web_repo)
    result = CliRunner().invoke(memory, ["delete", "joined-note", "--yes"])
    assert result.exit_code != 0
    assert "Memory 'joined-note' not found in scope 'project'." in result.output
    assert "joined project" in result.output and "owns it" in result.output
    assert note.exists()
    other = CliRunner().invoke(memory, ["delete", "joined-note", "--scope", "global", "--yes"])
    assert "joined project" not in other.output


def _vault_mapping_project(monkeypatch: pytest.MonkeyPatch, root: Path, scope_id: str) -> None:
    from cli_agent_orchestrator.services import settings_service
    from cli_agent_orchestrator.services.vault.config import (
        FolderMapping,
        VaultConfig,
        VaultSpec,
    )

    root.mkdir()
    config = VaultConfig(
        enabled=True,
        vaults=[
            VaultSpec(
                id="join-test",
                root=str(root),
                managed_folder="CAO",
                mappings=[
                    FolderMapping(folder="Project", scope="project", scope_id=scope_id),
                    FolderMapping(folder="CAO", scope="global", writable=True),
                ],
            )
        ],
    )
    monkeypatch.setattr(settings_service, "get_vault_config", lambda: config)


def test_vault_mapped_joined_source_is_not_injected_or_recalled(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, web_repo = _joined_note_setup(tmp_path, isolated_db, monkeypatch)
    context = {"cwd": str(web_repo)}
    note = svc.base_dir / "github-work-acme-widgets" / "wiki" / "project" / "joined-note.md"
    assert resolve_project_id(web_repo) == "github-com-acme-widgets"
    assert "joined-note" in svc.get_memory_context(context)
    _vault_mapping_project(monkeypatch, tmp_path / "vault", "github-work-acme-widgets")

    assert note.exists()
    assert "joined-note" not in svc.get_memory_context(context)
    assert _run(svc.recall(query="joined-note", scope="project", terminal_context=context)) == []


def test_unmapped_joined_source_is_still_injected_when_vault_is_on(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, web_repo = _joined_note_setup(tmp_path, isolated_db, monkeypatch)
    context = {"cwd": str(web_repo)}
    _vault_mapping_project(monkeypatch, tmp_path / "vault", "github-com-other-elsewhere")

    assert "joined-note" in svc.get_memory_context(context)
    hits = _run(svc.recall(query="joined-note", scope="project", terminal_context=context))
    assert {hit.key for hit in hits} == {"joined-note"}


def test_project_list_skips_quarantine_folder(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory

    svc = _make_svc(tmp_path / "memory", isolated_db)
    (svc.base_dir / ".quarantine").mkdir(parents=True)
    (svc.base_dir / "real-project").mkdir()
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", lambda: svc
    )
    result = CliRunner().invoke(memory, ["project", "list"])
    assert result.exit_code == 0, result.output
    assert "real-project" in result.output
    assert ".quarantine" not in result.output


def test_split_and_link_report_missing_tables_with_hint(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory
    from cli_agent_orchestrator.clients import database

    _enable_identity(monkeypatch)
    engine = database.SessionLocal.kw["bind"]
    database.Base.metadata.tables["project_identity_joins"].drop(bind=engine)
    monkeypatch.chdir(tmp_path)
    for arguments in (["project", "split", "any-id"], ["project", "link", "any-id"]):
        result = CliRunner().invoke(memory, arguments)
        assert result.exit_code != 0
        assert "cao init" in result.output and "cao-server" in result.output


def test_split_and_link_refuse_when_setting_is_off_and_leave_rows_unchanged(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory
    from cli_agent_orchestrator.clients.database import (
        list_all_project_joins,
        split_project_join,
    )

    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, "https://example.com/acme/widgets.git")
    resolve_project_id(repo)
    join_id = list_all_project_joins()[0]["id"]
    _enable_identity(monkeypatch, enabled=False)
    before = list_all_project_joins()
    runner = CliRunner()
    split = runner.invoke(memory, ["project", "split", join_id])
    assert split.exit_code != 0
    assert "Enable memory.project_identity.enabled before" in split.output
    assert list_all_project_joins() == before
    _enable_identity(monkeypatch)
    assert split_project_join(join_id)
    _enable_identity(monkeypatch, enabled=False)
    before = list_all_project_joins()
    link = runner.invoke(memory, ["project", "link", join_id])
    assert link.exit_code != 0
    assert "Enable memory.project_identity.enabled before" in link.output
    assert list_all_project_joins() == before


def test_get_search_dirs_ignores_joins_while_setting_is_off(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, "https://example.com/acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    project_id = resolve_project_id(repo)
    from cli_agent_orchestrator.clients.database import list_project_joins, record_project_join

    source = "old-spelling-id"
    assert record_project_join(project_id, source, "remote_spelling")
    assert source in {j["source_id"] for j in list_project_joins(project_id)}
    (svc.base_dir / source).mkdir(parents=True)
    context = {"cwd": str(repo)}
    assert svc.base_dir / source in svc._get_search_dirs("project", context)
    _enable_identity(monkeypatch, enabled=False)
    assert svc.base_dir / source not in svc._get_search_dirs("project", context)


def test_which_and_list_say_joins_are_not_searched_while_setting_is_off(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory
    from cli_agent_orchestrator.clients.database import record_project_join

    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, "https://example.com/acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    project_id = resolve_project_id(repo)
    source = "old-spelling-id"
    assert record_project_join(project_id, source, "remote_spelling")
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", lambda: svc
    )
    monkeypatch.chdir(repo)
    runner = CliRunner()
    on = runner.invoke(memory, ["which"])
    assert source in on.output and "not searched" not in on.output
    _enable_identity(monkeypatch, enabled=False)
    which = runner.invoke(memory, ["which"])
    assert which.exit_code == 0, which.output
    assert source not in which.output
    assert "not searched" in which.output
    listed = runner.invoke(memory, ["project", "list"])
    assert listed.exit_code == 0, listed.output
    assert "not searched" in listed.output


# --- ssh -G failure cache (r3 F5, r4 F7, r6 F4) ---


def test_ssh_hostname_failed_lookup_is_retried_only_after_the_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cli_agent_orchestrator.services import memory_service

    now = [1000.0]
    monkeypatch.setattr(memory_service, "_ssh_clock", lambda: now[0], raising=False)
    memory_service._ssh_failed_until.clear()
    calls = []

    def lookup(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, 2)
        return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")

    monkeypatch.setattr(memory_service.subprocess, "run", lookup)
    assert memory_service._ssh_hostname("github-work") == "github-work"
    now[0] += 30
    assert memory_service._ssh_hostname("github-work") == "github-work"
    assert len(calls) == 1
    now[0] += 31
    assert memory_service._ssh_hostname("github-work") == "github.com"
    assert len(calls) == 2


def test_failed_ssh_lookup_records_no_join(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_all_project_joins
    from cli_agent_orchestrator.services import memory_service

    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, "git@github-work:acme/widgets.git")
    original_run = memory_service.subprocess.run
    state = {"ok": True}

    def ssh(command, **kwargs):
        if command[:2] == ["ssh", "-G"]:
            if state["ok"]:
                return subprocess.CompletedProcess(command, 0, "hostname github.com\n", "")
            raise subprocess.TimeoutExpired(command, 2)
        return original_run(command, **kwargs)

    monkeypatch.setattr(memory_service.subprocess, "run", ssh)
    assert resolve_project_id(repo) == "github-com-acme-widgets"
    joins_before = list_all_project_joins()
    memory_service._successful_ssh_hostname.cache_clear()
    memory_service._ssh_failed_until.clear()
    state["ok"] = False
    assert resolve_project_id(repo) == "github-work-acme-widgets"
    assert list_all_project_joins() == joins_before
    assert not any(j["project_id"] == "github-work-acme-widgets" for j in joins_before)
    assert not any(j["project_id"] == "github-work-acme-widgets" for j in list_all_project_joins())


# --- ssh:// with a port (r5 F5, r6 F1) ---


def test_ssh_uri_with_port_shares_project_with_https_when_enabled(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_project_joins

    _enable_identity(monkeypatch)
    ported = tmp_path / "ported"
    web = tmp_path / "web"
    _init_repo(ported, "ssh://git@gitlab.example.com:2222/g/r.git")
    _init_repo(web, "https://gitlab.example.com/g/r.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    old_dir = svc.base_dir / "gitlab-example-com-2222-g-r"
    old_dir.mkdir(parents=True)
    assert resolve_project_id(ported) == resolve_project_id(web) == "gitlab-example-com-g-r"
    joins = list_project_joins("gitlab-example-com-g-r")
    assert any(
        j["source_id"] == "gitlab-example-com-2222-g-r" and j["kind"] == "remote_spelling"
        for j in joins
    )
    assert old_dir in svc._get_search_dirs("project", {"cwd": str(web)})


def test_https_port_is_kept_when_enabled(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, "https://gitlab.example.com:8443/g/r.git")
    assert resolve_project_id(repo) == "gitlab-example-com-8443-g-r"


def test_ssh_uri_with_port_is_unchanged_when_setting_is_off(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_all_project_joins

    _enable_identity(monkeypatch, enabled=False)
    repo = tmp_path / "repo"
    _init_repo(repo, "ssh://git@gitlab.example.com:2222/g/r.git")
    assert resolve_project_id(repo) == "gitlab-example-com-2222-g-r"
    assert list_all_project_joins() == []


# --- shared CAO_PROJECT_ID override (r5 F6) ---


def test_shared_override_alias_is_claimed_by_the_first_repository_only(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import list_all_project_joins

    repo_one = tmp_path / "one"
    repo_two = tmp_path / "two"
    _init_repo(repo_one, "https://github.com/acme/one.git")
    _init_repo(repo_two, "https://github.com/acme/two.git")
    monkeypatch.setenv("CAO_PROJECT_ID", "shared-notes")
    resolve_project_id(repo_one)
    resolve_project_id(repo_two)
    monkeypatch.delenv("CAO_PROJECT_ID")
    _enable_identity(monkeypatch)
    id_one = resolve_project_id(repo_one)
    id_two = resolve_project_id(repo_two)
    claims = [j for j in list_all_project_joins() if j["source_id"] == "shared-notes"]
    assert [(c["project_id"], c["kind"]) for c in claims] == [(id_one, "known_path")]
    assert id_one != id_two


# ---------------------------------------------------------------------------
# A folder whose remote is another repository does not join its old project
# ---------------------------------------------------------------------------

_REPO_A = "https://github.com/acme/widgets.git"
_REPO_B = "https://github.com/unrelated/gadgets.git"
_ID_A = "github-com-acme-widgets"
_ID_B = "github-com-unrelated-gadgets"
_SKIP_LOGGER = "cli_agent_orchestrator.services.memory_service"


@pytest.fixture(autouse=True)
def isolate_skipped_join_warnings() -> Any:
    from cli_agent_orchestrator.services import memory_service

    warned = getattr(memory_service, "_warned_skipped_joins", set())
    warned.clear()
    yield
    warned.clear()


def _all_joins() -> list[dict[str, Any]]:
    from cli_agent_orchestrator.clients.database import list_all_project_joins

    return list_all_project_joins()


def _known_path_receipts() -> list[tuple[str, str, bool]]:
    return [
        (join["source_id"], join["project_id"], join["undone"])
        for join in _all_joins()
        if join["kind"] == "known_path"
    ]


def _join_actions(join_id: str) -> list[str]:
    from cli_agent_orchestrator.clients.database import ProjectJoinEventModel, SessionLocal

    with SessionLocal() as session:
        return [
            row.action
            for row in session.query(ProjectJoinEventModel)
            .filter_by(join_id=join_id)
            .order_by(ProjectJoinEventModel.id)
        ]


def _store_note(svc: MemoryService, repo: Path, key: str = "note-of-a") -> None:
    _run(
        svc.store(
            content=f"Body of {key}",
            scope="project",
            memory_type="project",
            key=key,
            terminal_context={"cwd": str(repo)},
        )
    )


def _sees(svc: MemoryService, repo: Path, key: str = "note-of-a") -> bool:
    """Whether recall and injection find the note; both must agree."""
    context = {"cwd": str(repo)}
    recalled = key in {
        hit.key for hit in _run(svc.recall(query=key, scope="project", terminal_context=context))
    }
    injected = key in svc.get_memory_context(context)
    assert recalled == injected
    return recalled


def _reclone(repo: Path, url: str) -> None:
    import shutil

    shutil.rmtree(repo)
    _init_repo(repo, url)


def _memory_cli(
    monkeypatch: pytest.MonkeyPatch, svc: MemoryService, repo: Path, *arguments: str
) -> str:
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands.memory import memory

    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.memory._get_memory_service", lambda: svc
    )
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(memory, list(arguments))
    assert result.exit_code == 0, result.output
    return result.output


def _fake_ssh(monkeypatch: pytest.MonkeyPatch) -> dict[str, Optional[str]]:
    """Answer ``ssh -G`` from ``state['hostname']``; None makes the lookup fail."""
    from cli_agent_orchestrator.services import memory_service

    original_run = memory_service.subprocess.run
    state: dict[str, Optional[str]] = {"hostname": "github.com"}

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["ssh", "-G"]:
            if state["hostname"] is None:
                raise subprocess.TimeoutExpired(command, 2)
            return subprocess.CompletedProcess(command, 0, f"hostname {state['hostname']}\n", "")
        return original_run(command, **kwargs)

    monkeypatch.setattr(memory_service.subprocess, "run", run)
    return state


def _forget_ssh_lookups() -> None:
    from cli_agent_orchestrator.services import memory_service

    memory_service._successful_ssh_hostname.cache_clear()
    memory_service._ssh_failed_until.clear()


def test_unrelated_repository_cloned_into_an_old_path_is_not_joined(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    assert _sees(svc, repo)

    _reclone(repo, _REPO_B)
    assert not _sees(svc, repo)
    assert resolve_project_id(repo) == _ID_B
    assert _known_path_receipts() == [(_ID_A, _ID_B, True)]
    receipt = next(join for join in _all_joins() if join["kind"] == "known_path")
    assert _join_actions(receipt["id"]) == ["skip"]
    listed = _memory_cli(monkeypatch, svc, repo, "project", "list")
    assert [line for line in listed.splitlines() if "known_path" in line] == [
        f"  {receipt['id']}  {_ID_A}  known_path  undone"
    ]

    # A itself is untouched: a new clone of it at the same path finds its note.
    _reclone(repo, _REPO_A)
    assert _sees(svc, repo)


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:acme/widgets.git",
        "ssh://git@github.com/acme/widgets",
        "https://github.com/acme/widgets",
    ],
)
def test_same_remote_in_another_url_form_stays_one_project(
    tmp_path: Path,
    isolated_db: Path,
    clear_overrides: None,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    _set_url(repo, url)
    assert resolve_project_id(repo) == _ID_A
    assert _sees(svc, repo)
    assert _known_path_receipts() == []


def test_dotless_alias_whose_lookup_failed_first_is_joined_once_it_succeeds(
    tmp_path: Path,
    isolated_db: Path,
    clear_overrides: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _enable_identity(monkeypatch)
    ssh = _fake_ssh(monkeypatch)
    ssh["hostname"] = None
    repo = tmp_path / "repo"
    _init_repo(repo, "git@github-work:acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    assert resolve_project_id(repo) == "github-work-acme-widgets"

    ssh["hostname"] = "github.com"
    _forget_ssh_lookups()
    assert resolve_project_id(repo) == _ID_A
    assert _sees(svc, repo)
    assert not any(join["undone"] for join in _all_joins())
    assert "was not joined" not in caplog.text


def test_same_written_remote_is_joined_when_its_ssh_alias_resolves_differently(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    ssh = _fake_ssh(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, "git@github-work:acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    assert resolve_project_id(repo) == _ID_A

    ssh["hostname"] = "github-work"  # the Host entry is gone; the remote is unchanged
    _forget_ssh_lookups()
    assert resolve_project_id(repo) == "github-work-acme-widgets"
    assert _sees(svc, repo)
    assert _known_path_receipts() == [(_ID_A, "github-work-acme-widgets", False)]


def test_ported_ssh_remote_recorded_with_the_setting_off_is_still_joined(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch, enabled=False)
    repo = tmp_path / "repo"
    _init_repo(repo, "ssh://git@gitlab.example.com:2222/g/r.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    assert resolve_project_id(repo) == "gitlab-example-com-2222-g-r"
    _enable_identity(monkeypatch)
    assert resolve_project_id(repo) == "gitlab-example-com-g-r"
    assert _sees(svc, repo)
    assert not any(join["undone"] for join in _all_joins())


def test_folder_that_loses_its_remote_records_no_new_join(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    resolve_project_id(repo)
    before = _all_joins()
    subprocess.run(["git", "remote", "remove", "origin"], cwd=repo, capture_output=True, check=True)
    assert resolve_project_id(repo) == _cwd_hash(repo)
    assert _all_joins() == before


def test_folder_that_gains_a_remote_still_joins_its_own_notes(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    _init_repo(repo, _REPO_A)
    assert resolve_project_id(repo) == _ID_A
    assert _sees(svc, repo)
    assert _known_path_receipts() == [(_cwd_hash(repo), _ID_A, False)]


def test_renamed_remote_is_joined_only_by_the_link_command(
    tmp_path: Path,
    isolated_db: Path,
    clear_overrides: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    _set_url(repo, "https://github.com/new-owner/widgets.git")
    new_id = "github-com-new-owner-widgets"
    assert not _sees(svc, repo)
    assert _known_path_receipts() == [(_ID_A, new_id, True)]
    join_id = next(join["id"] for join in _all_joins() if join["kind"] == "known_path")
    assert f"cao memory project link {join_id}" in caplog.text
    assert "note-of-a" in _memory_cli(monkeypatch, svc, repo, "list", "--all")

    linked = _memory_cli(monkeypatch, svc, repo, "project", "link", join_id)
    assert linked == f"Linked: {_ID_A} into {new_id} ({join_id})\n"
    assert _sees(svc, repo)
    # Resolving again keeps the user's link, silently.
    caplog.clear()
    from cli_agent_orchestrator.services import memory_service

    memory_service._warned_skipped_joins.clear()
    assert resolve_project_id(repo) == new_id
    assert _sees(svc, repo)
    assert "was not joined" not in caplog.text

    split = _memory_cli(monkeypatch, svc, repo, "project", "split", join_id)
    assert split == f"Split: {_ID_A} from {new_id} ({join_id})\n"
    assert not _sees(svc, repo)
    assert _join_actions(join_id) == ["skip", "link", "split"]
    assert "note-of-a" in _memory_cli(monkeypatch, svc, repo, "list", "--all")


@pytest.mark.parametrize("change", ["origin_switched", "cloned_into_old_path"])
def test_fork_in_an_old_folder_stays_its_own_project(
    tmp_path: Path,
    isolated_db: Path,
    clear_overrides: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: str,
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    fork = "https://github.com/me/widgets.git"
    if change == "origin_switched":
        _set_url(repo, fork)
    else:
        _reclone(repo, fork)
    assert not _sees(svc, repo)
    assert _known_path_receipts() == [(_ID_A, "github-com-me-widgets", True)]
    assert "was not joined" in caplog.text


def test_path_owned_by_an_override_id_is_still_joined(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    monkeypatch.setenv("CAO_PROJECT_ID", "my-override")
    _store_note(svc, repo)
    monkeypatch.delenv("CAO_PROJECT_ID")
    assert resolve_project_id(repo) == _ID_A
    assert _sees(svc, repo)
    assert ("my-override", _ID_A, False) in [
        (join["source_id"], join["project_id"], join["undone"]) for join in _all_joins()
    ]


def test_history_from_the_setting_off_is_joined_even_for_another_repository(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Known limit: the legacy alias row does not say whether A came from a remote."""
    _enable_identity(monkeypatch, enabled=False)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    _reclone(repo, _REPO_B)
    _enable_identity(monkeypatch)
    assert _sees(svc, repo)
    assert _known_path_receipts() == [(_ID_A, _ID_B, False)]


def test_skipped_join_is_warned_and_recorded_once_without_the_url(
    tmp_path: Path,
    isolated_db: Path,
    clear_overrides: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    _reclone(repo, "https://user:s3cret@github.com/unrelated/gadgets.git")
    with caplog.at_level("DEBUG", logger=_SKIP_LOGGER):
        for _ in range(3):
            resolve_project_id(repo)
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == _SKIP_LOGGER and record.levelname == "WARNING"
    ]
    (join_id,) = [join["id"] for join in _all_joins() if join["kind"] == "known_path"]
    assert len(warnings) == 1
    for absent in (_ID_A, _ID_B, str(repo), "s3cret", "user:", "://", "Body of"):
        assert absent not in caplog.text
    assert f"cao memory project link {join_id}" in warnings[0]
    # The log names the receipt; `project list` shows the projects.
    assert "cao memory project list" in warnings[0]
    assert "only if" in warnings[0]
    assert _join_actions(join_id) == ["skip"]


def test_skipped_join_does_not_take_over_the_folder_hash_notes(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed ssh lookup leaves the folder hash unclaimed, so B could take it."""
    _enable_identity(monkeypatch)
    _fake_ssh(monkeypatch)["hostname"] = None
    repo = tmp_path / "repo"
    repo.mkdir()
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _init_repo(repo, "git@github-work:acme/widgets.git")
    resolve_project_id(repo)
    assert _all_joins() == []
    folder_dir = svc.base_dir / _cwd_hash(repo)
    folder_dir.mkdir(parents=True)

    _reclone(repo, _REPO_B)
    assert resolve_project_id(repo) == _ID_B
    assert folder_dir not in svc._get_search_dirs("project", {"cwd": str(repo)})
    assert [(j["source_id"], j["kind"], j["undone"]) for j in _all_joins()] == [
        ("github-work-acme-widgets", "known_path", True)
    ]


def test_unreadable_spellings_neither_join_nor_record_a_skip(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients import database

    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    resolve_project_id(repo)
    before = _all_joins()
    _reclone(repo, _REPO_B)

    def unavailable(*args: Any) -> None:
        raise OSError("database unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(database, "list_project_spellings", unavailable)
        assert resolve_project_id(repo) == _ID_B
    assert _all_joins() == before
    assert resolve_project_id(repo) == _ID_B
    assert _known_path_receipts() == [(_ID_A, _ID_B, True)]


def test_third_repository_in_one_folder_gets_a_warning_but_no_receipt(
    tmp_path: Path,
    isolated_db: Path,
    clear_overrides: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One receipt per source: A's receipt names B, so C has nothing to link."""
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    _reclone(repo, _REPO_B)
    resolve_project_id(repo)
    caplog.clear()
    _reclone(repo, "https://github.com/third/thing.git")
    assert not _sees(svc, repo)
    assert _known_path_receipts() == [(_ID_A, _ID_B, True)]
    assert "was not joined" in caplog.text
    for absent in (_ID_A, _ID_B, "github-com-third-thing", str(repo)):
        assert absent not in caplog.text
    assert "cao memory list --all" in caplog.text
    assert "cao memory project link" not in caplog.text
    (join_id,) = [join["id"] for join in _all_joins() if join["kind"] == "known_path"]
    assert join_id in caplog.text and "cao memory project list" in caplog.text


def test_split_made_by_the_user_is_kept_when_the_folder_resolves_again(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cli_agent_orchestrator.clients.database import record_project_join, split_project_join

    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    _init_repo(repo, _REPO_A)
    resolve_project_id(repo)
    join_id = record_project_join(_ID_B, _ID_A, "known_path")
    assert join_id and split_project_join(join_id)
    _reclone(repo, _REPO_B)
    resolve_project_id(repo)
    assert _known_path_receipts() == [(_ID_A, _ID_B, True)]
    assert _join_actions(join_id) == ["join", "split"]


def test_skip_receipt_blocks_a_later_receipt_for_the_same_old_project(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Known limit: after B's skip, a real rename of A in another clone has no receipt."""
    _enable_identity(monkeypatch)
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    _init_repo(repo, _REPO_A)
    _init_repo(other, _REPO_A)
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    resolve_project_id(other)
    _reclone(repo, _REPO_B)
    resolve_project_id(repo)
    assert _sees(svc, other)
    _set_url(other, "https://github.com/new-owner/widgets.git")
    assert not _sees(svc, other)
    assert _known_path_receipts() == [(_ID_A, _ID_B, True)]


def test_skip_receipt_blocks_a_later_spelling_join_of_the_same_old_id(
    tmp_path: Path, isolated_db: Path, clear_overrides: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Known limit: an ID recorded while ssh -G failed keeps B's undone receipt."""
    _enable_identity(monkeypatch)
    ssh = _fake_ssh(monkeypatch)
    ssh["hostname"] = None
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    for path in (repo, other):
        _init_repo(path, "git@github-work:acme/widgets.git")
    svc = _make_svc(tmp_path / "memory", isolated_db)
    _store_note(svc, repo)
    _reclone(repo, _REPO_B)
    resolve_project_id(repo)

    ssh["hostname"] = "github.com"
    _forget_ssh_lookups()
    assert resolve_project_id(other) == _ID_A
    assert not _sees(svc, other)
    assert _known_path_receipts() == [("github-work-acme-widgets", _ID_B, True)]
    assert "note-of-a" in _memory_cli(monkeypatch, svc, other, "list", "--all")
