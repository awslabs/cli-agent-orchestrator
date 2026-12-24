"""The local git connector: the ``git_contains@1`` leaf, its reader and its evaluation.

Every repository is a real one made with ``git init`` under pytest's base temp. Nothing here uses
the network: the only remote is a ``file://`` promisor for the partial-clone case.
"""

import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

MISSING = "0123456789abcdef0123456789abcdef01234567"


def _clean_environment(home: Path) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        {
            "HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "file",
        }
    )
    return environment


@pytest.fixture
def git_home(tmp_path, monkeypatch):
    """A private HOME, so neither the tests nor the reader see the developer's git config."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    return home


def git(directory: Path, *args: str, home: Path, check: bool = True) -> str:
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(directory),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=local",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        text=True,
        env=_clean_environment(home),
        check=check,
    )
    return completed.stdout.strip()


def make_repo(path: Path, home: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main", home=home)
    return commit(path, "first", home)


def commit(path: Path, message: str, home: Path) -> str:
    git(path, "commit", "-q", "--allow-empty", "-m", message, home=home)
    return git(path, "rev-parse", "HEAD", home=home)


def leaf(commit_sha: str, repo: str = ".", **fields) -> dict:
    return {"kind": "git_contains@1", "repo": repo, "commit": commit_sha, **fields}


def read(directory: Path, commit_sha: str, ref: str = "main"):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    return git_facts.read_contains(str(directory), commit_sha, ref)


@pytest.fixture
def store(tmp_path, monkeypatch, git_home):
    from cli_agent_orchestrator.services.backlog import migration, refresh

    root = tmp_path / "work"
    root.mkdir()
    database = tmp_path / "backlog.sqlite3"
    migration.migrate(database)
    monkeypatch.setattr(refresh, "_mirror_enabled", lambda: False)
    engine = refresh.RefreshCoordinator(database)
    engine.register("demo", str(root))
    return database, engine, root


def enqueue(engine, kind, suffix=None, **fields):
    from cli_agent_orchestrator.services.backlog.models import LOCAL_OPERATOR, parse_intent

    return engine.enqueue(
        "demo", suffix or kind, parse_intent({"kind": kind, **fields}), LOCAL_OPERATOR
    )


def add_and_approve(engine, check, key="one"):
    receipt = enqueue(engine, "add", f"add-{key}", key=key, title="One", check=check)
    enqueue(engine, "approve", f"approve-{key}", key=key)
    engine.refresh("demo")
    return engine.request("demo", receipt["request_id"])


def item(engine):
    found = engine.list_items("demo")["items"][0]
    return found["state"], found["rule"], found["check_result"]


# --- the leaf and its validation -------------------------------------------------------------


def test_the_backlog_accepts_the_leaf_and_tasks_keep_the_core_kinds(tmp_path):
    from cli_agent_orchestrator.services.backlog import facts
    from cli_agent_orchestrator.services.done_checks import (
        BACKLOG_KINDS,
        CORE_KINDS,
        validate_check,
    )

    assert CORE_KINDS == frozenset({"artifact_present@1", "person_accepted@1"})
    assert BACKLOG_KINDS == CORE_KINDS | {"git_contains@1", "pr_merged@1", "ci_green@1"}
    assert facts.validated_hash(leaf(MISSING), str(tmp_path)) is not None
    with pytest.raises(ValueError, match="unsupported check kind"):
        validate_check(leaf(MISSING), tmp_path)


@pytest.mark.parametrize(
    "ref", ["main", "feat/1648-git", "release/1.2", "a_b", "x.y", "refsx/a", "x/refs/y", "HEADS"]
)
def test_branch_names_that_pass(tmp_path, ref):
    from cli_agent_orchestrator.services.backlog import facts

    assert facts.validated_hash(leaf(MISSING, ref=ref), str(tmp_path)) is not None


@pytest.mark.parametrize(
    "ref",
    [
        "-x",
        "--upload-pack=x",
        "a..b",
        "a@{1}",
        "@",
        "x.lock",
        "a/.hidden",
        "/main",
        "main/",
        "a//b",
        "main.",
        "with space",
        "tab\tname",
        "nul\x00",
        "a~1",
        "a^",
        "a:b",
        "refs/heads/main",
        "refs/tags/v1",
        "HEAD",
        "",
        "x" * 201,
        7,
    ],
)
def test_branch_names_that_refuse(tmp_path, ref):
    from cli_agent_orchestrator.services.backlog import facts

    assert facts.validated_hash(leaf(MISSING), str(tmp_path)) is not None
    assert facts.validated_hash(leaf(MISSING, ref=ref), str(tmp_path)) is None


@pytest.mark.parametrize(
    "commit_sha",
    ["0123456", MISSING.upper(), MISSING[:-1], MISSING + "0", "f" * 64, "g" * 40, None],
)
def test_short_or_malformed_commits_refuse(tmp_path, commit_sha):
    from cli_agent_orchestrator.services.backlog import facts

    assert facts.validated_hash(leaf(MISSING), str(tmp_path)) is not None
    assert facts.validated_hash(leaf(commit_sha), str(tmp_path)) is None


@pytest.mark.parametrize(
    "extra",
    [{"path": "x"}, {"sha256": "a" * 64}, {"remote": "origin"}, {"fetch": True}],
)
def test_unknown_fields_refuse(tmp_path, extra):
    from cli_agent_orchestrator.services.backlog import facts

    assert facts.validated_hash(leaf(MISSING), str(tmp_path)) is not None
    assert facts.validated_hash({**leaf(MISSING), **extra}, str(tmp_path)) is None
    missing_repo = {"kind": "git_contains@1", "commit": MISSING}
    assert facts.validated_hash(missing_repo, str(tmp_path)) is None


@pytest.mark.parametrize(
    "repo", ["..", "../x", "a/../..", "/abs", "a//b", "a/./b", "", "./", "a\x00b", "a\nb"]
)
def test_repo_paths_that_escape_or_are_malformed_refuse(tmp_path, repo):
    from cli_agent_orchestrator.services.backlog import facts

    (tmp_path / "a" / "b").mkdir(parents=True)
    assert facts.validated_hash(leaf(MISSING, repo="a/b"), str(tmp_path)) is not None
    assert facts.validated_hash(leaf(MISSING, repo=repo), str(tmp_path)) is None


def test_a_repo_symlinked_out_of_the_root_is_refused_at_add(store, tmp_path, git_home):
    _, engine, root = store
    outside = make_repo(tmp_path / "outside", git_home)
    (root / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    rejected = add_and_approve(engine, leaf(outside, repo="link"))
    assert (rejected["status"], rejected["reason"]) == ("rejected", "invalid_check")
    assert engine.list_items("demo")["items"] == []


def test_a_repo_symlinked_inside_the_root_is_accepted_at_add_and_reads_unknown(store, git_home):
    _, engine, root = store
    first = make_repo(root / "real", git_home)
    (root / "link").symlink_to(root / "real", target_is_directory=True)
    accepted = add_and_approve(engine, leaf(first, repo="link"))
    assert accepted["status"] == "applied"
    assert item(engine) == ("unknown", "source_unavailable", "unknown")


def test_the_wire_model_carries_the_leaf_and_refuses_unknown_fields():
    from pydantic import ValidationError

    from cli_agent_orchestrator.services.backlog.models import parse_intent

    intent = parse_intent({"kind": "add", "key": "one", "title": "One", "check": leaf(MISSING)})
    assert intent.check.model_dump(exclude_none=True) == leaf(MISSING)
    with pytest.raises(ValidationError):
        parse_intent(
            {"kind": "add", "key": "one", "title": "One", "check": {**leaf(MISSING), "x": 1}}
        )
    with pytest.raises(ValidationError):
        parse_intent({"kind": "add", "key": "one", "title": "One", "check": leaf("0123456")})


# --- the fact reader -------------------------------------------------------------------------


def test_contains_true_and_false(tmp_path, git_home):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    git(repo, "switch", "-q", "-c", "side", home=git_home)
    side = commit(repo, "side", git_home)
    head = git(repo, "rev-parse", "main", home=git_home)
    assert read(repo, first) == {"ref_head": head, "contains": True}
    assert read(repo, side) == {"ref_head": head, "contains": False}
    assert read(repo, side, "side") == {"ref_head": side, "contains": True}


def test_a_commit_missing_from_the_repo_is_not_yet(tmp_path, git_home):
    repo = tmp_path / "repo"
    make_repo(repo, git_home)
    assert read(repo, MISSING) == {"commit_present": False}


def test_a_tag_tree_or_blob_object_is_unknown_and_tags_are_not_peeled(tmp_path, git_home):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    git(repo, "tag", "-a", "v1", "-m", "v1", home=git_home)
    tag = git(repo, "rev-parse", "v1", home=git_home)
    assert tag != first
    assert git(repo, "cat-file", "-t", tag, home=git_home) == "tag"
    tree = git(repo, "rev-parse", "HEAD^{tree}", home=git_home)
    (repo / "file.txt").write_text("blob\n")
    blob = git(repo, "hash-object", "-w", "file.txt", home=git_home)
    for sha in (tag, tree, blob):
        assert read(repo, sha) is None
    assert read(repo, first)["contains"] is True


def test_an_unknown_ref_or_an_unreadable_repo_is_unknown(tmp_path, git_home):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert read(repo, first, "nope") is None
    assert read(plain, first) is None
    assert read(tmp_path / "absent", first) is None


def test_only_the_exact_branch_ref_is_read(tmp_path, git_home):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    git(repo, "switch", "-q", "-c", "side", home=git_home)
    side = commit(repo, "side", git_home)
    git(repo, "switch", "-q", "main", home=git_home)
    git(repo, "branch", "-q", "-D", "side", home=git_home)
    git(repo, "update-ref", "refs/tags/refs/heads/rel", side, home=git_home)
    git(repo, "update-ref", "refs/remotes/refs/heads/rel2", side, home=git_home)
    for decoy in ("rel", "rel2"):
        # A revision lookup would resolve the decoy through git's DWIM rules.
        assert git(repo, "rev-parse", "--verify", f"refs/heads/{decoy}", home=git_home) == side
        assert read(repo, side, decoy) is None
    assert read(repo, first) == {"ref_head": first, "contains": True}


def test_a_cat_file_failure_other_than_absent_is_unknown(tmp_path, git_home, monkeypatch):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    real = shutil.which("git")
    assert real is not None
    fake = tmp_path / "failing-git"
    fake.mkdir()
    script = fake / "git"
    # Every call goes to the real git, except that ``cat-file -e`` answers a fatal 128.
    script.write_text(
        '#!/bin/sh\nfor arg in "$@"; do [ "$arg" = "-e" ] && exit 128; done\n' f'exec {real} "$@"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    assert read(repo, first) is None
    assert read(repo, MISSING) is None


def test_git_missing_from_path_is_unknown(tmp_path, git_home, monkeypatch):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    empty = tmp_path / "no-git"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert read(repo, first) is None


def test_a_git_timeout_is_unknown_and_bounded(tmp_path, git_home, monkeypatch):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    fake = tmp_path / "slow-git"
    fake.mkdir()
    script = fake / "git"
    # An absolute sleep: PATH below holds only the fake git. The read is None with or without a
    # timeout, since the fake never answers "commit": only the elapsed-time bound shows that the
    # timeout fired.
    sleep = shutil.which("sleep")
    assert sleep is not None
    script.write_text(f"#!/bin/sh\n{sleep} 5\necho {MISSING}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake))
    monkeypatch.setattr(git_facts, "GIT_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    assert read(tmp_path, MISSING) is None
    assert time.monotonic() - started < 4


def test_repo_fsmonitor_and_hook_scripts_never_run(tmp_path, git_home):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    marker = tmp_path / "ran"
    script = tmp_path / "script.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n")
    script.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("reference-transaction", "post-checkout", "post-index-change", "pre-auto-gc"):
        for directory in (hooks, repo / ".git" / "hooks"):
            target = directory / name
            target.write_text(script.read_text())
            target.chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(script), home=git_home)
    git(repo, "config", "core.hooksPath", str(hooks), home=git_home)
    assert read(repo, first)["contains"] is True
    assert read(repo, MISSING) == {"commit_present": False}
    assert not marker.exists()


def test_every_git_call_has_the_fixed_safe_prefix(tmp_path, git_home, monkeypatch):
    from cli_agent_orchestrator.utils import git as git_runner

    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    calls = []
    real = git_runner.subprocess.Popen

    def spy(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return real(argv, **kwargs)

    monkeypatch.setattr(git_runner.subprocess, "Popen", spy)
    assert read(repo, first)["contains"] is True
    assert len(calls) == 4
    assert calls[0][0][8:] == [
        "show-ref",
        "--verify",
        "--hash",
        "--end-of-options",
        "refs/heads/main",
    ]
    for argv, kwargs in calls:
        assert argv[:8] == [
            "git",
            "-C",
            str(repo),
            "--no-optional-locks",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
        ]
        assert "shell" not in kwargs
        environment = kwargs["env"]
        assert environment["GIT_TERMINAL_PROMPT"] == "0"
        assert environment["GIT_ALLOW_PROTOCOL"] == "none"
        assert environment["GIT_NO_LAZY_FETCH"] == "1"
        assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
        assert environment["GIT_CEILING_DIRECTORIES"] == str(tmp_path)


def test_inherited_git_variables_are_not_honoured(tmp_path, git_home, monkeypatch):
    repo = tmp_path / "repo"
    make_repo(repo, git_home)
    other = tmp_path / "other"
    make_repo(other, git_home)
    elsewhere = commit(other, "only in other", git_home)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.fsmonitor=/bin/false'")
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(other / ".git" / "objects"))
    assert read(repo, elsewhere) == {"commit_present": False}


def test_a_plain_folder_inside_an_outer_repo_is_not_read_as_that_repo(tmp_path, git_home):
    outer = tmp_path / "outer"
    first = make_repo(outer, git_home)
    (outer / "plain").mkdir()
    assert read(outer, first)["contains"] is True
    assert read(outer / "plain", first) is None


def test_a_partial_clone_never_fetches_a_missing_commit(tmp_path, git_home):
    origin = tmp_path / "origin"
    make_repo(origin, git_home)
    (origin / "file.txt").write_text("blob\n")
    git(origin, "add", "file.txt", home=git_home)
    commit(origin, "with a blob", git_home)
    git(origin, "config", "uploadpack.allowFilter", "true", home=git_home)
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true", home=git_home)
    clone = tmp_path / "clone"
    git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        f"file://{origin}",
        str(clone),
        home=git_home,
    )
    later = commit(origin, "only on the promisor", git_home)
    assert read(clone, later) == {"commit_present": False}
    environment = {**_clean_environment(git_home), "GIT_ALLOW_PROTOCOL": "none"}
    still_missing = subprocess.run(
        ["git", "-C", str(clone), "cat-file", "-e", later],
        capture_output=True,
        env=environment,
    )
    assert still_missing.returncode != 0


# --- evaluation ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("facts", "result"),
    [
        ({"ref_head": MISSING, "contains": True}, "pass"),
        ({"ref_head": MISSING, "contains": False}, "fail"),
        ({"commit_present": False}, "fail"),
        (None, "unknown"),
        ({}, "unknown"),
        ({"contains": "yes"}, "unknown"),
        ({"commit_present": None}, "unknown"),
        ({"exists": True}, "unknown"),
        ([], "unknown"),
    ],
)
def test_evaluation_is_tri_state(facts, result):
    from cli_agent_orchestrator.services.done_checks import evaluate_facts

    assert evaluate_facts(leaf(MISSING), facts) == result


def test_combinators_mix_git_and_artifact_leaves():
    from cli_agent_orchestrator.services.done_checks import evaluate_facts

    git_leaf = leaf(MISSING)
    artifact = {"kind": "artifact_present@1", "path": "out"}
    on_main = {"ref_head": MISSING, "contains": True}
    absent = {"exists": False}
    assert evaluate_facts({"all": [git_leaf, artifact]}, [on_main, absent]) == "fail"
    assert evaluate_facts({"any": [git_leaf, artifact]}, [on_main, absent]) == "pass"
    assert evaluate_facts({"any": [git_leaf, artifact]}, [None, absent]) == "unknown"


# --- through the backlog engine --------------------------------------------------------------


def test_a_commit_on_main_latches_done(store, git_home):
    _, engine, root = store
    first = make_repo(root, git_home)
    assert add_and_approve(engine, leaf(first))["status"] == "applied"
    assert item(engine) == ("done", "check_passed", "pass")


def test_a_side_branch_commit_is_not_yet_until_main_has_it(store, git_home):
    _, engine, root = store
    make_repo(root, git_home)
    git(root, "switch", "-q", "-c", "side", home=git_home)
    side = commit(root, "side work", git_home)
    git(root, "switch", "-q", "main", home=git_home)
    add_and_approve(engine, leaf(side))
    assert item(engine) == ("ready", "eligible", "fail")
    git(root, "merge", "-q", "--ff-only", "side", home=git_home)
    engine.refresh("demo")
    assert item(engine) == ("done", "check_passed", "pass")


def test_a_missing_commit_leaves_the_item_ready_not_unknown(store, git_home):
    _, engine, root = store
    make_repo(root, git_home)
    add_and_approve(engine, leaf(MISSING))
    assert item(engine) == ("ready", "eligible", "fail")


def test_an_unknown_ref_reads_unknown_and_blocks_readiness(store, git_home):
    _, engine, root = store
    first = make_repo(root, git_home)
    add_and_approve(engine, leaf(first, ref="nope"))
    assert item(engine) == ("unknown", "source_unavailable", "unknown")


def test_a_subrepo_and_a_symlink_swapped_in_after_approval(store, tmp_path, git_home):
    _, engine, root = store
    inner = make_repo(root / "sub", git_home)
    add_and_approve(engine, leaf(inner, repo="sub"))
    assert item(engine) == ("done", "check_passed", "pass")

    make_repo(root / "in", git_home)
    add_and_approve(engine, leaf(MISSING, repo="in"), key="two")
    two = next(found for found in engine.list_items("demo")["items"] if found["key"] == "two")
    assert (two["state"], two["rule"], two["check_result"]) == ("ready", "eligible", "fail")
    outside = tmp_path / "outside"
    make_repo(outside, git_home)
    (root / "in").rename(tmp_path / "parked")
    (root / "in").symlink_to(outside, target_is_directory=True)
    engine.refresh("demo")
    two = next(found for found in engine.list_items("demo")["items"] if found["key"] == "two")
    assert (two["state"], two["rule"]) == ("unknown", "invalid_check")


def _workplace(engine):
    from cli_agent_orchestrator.services.backlog import store as backlog_store
    from cli_agent_orchestrator.services.backlog.migration import connect

    with connect(engine.database, "read") as connection:
        return backlog_store.workplace(connection, "demo")


@pytest.mark.parametrize("column", ["root_device", "root_inode"])
def test_a_replaced_root_reads_unknown_for_a_git_leaf(store, git_home, column):
    from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

    database, engine, root = store
    make_repo(root, git_home)
    git(root, "switch", "-q", "-c", "side", home=git_home)
    side = commit(root, "side work", git_home)
    git(root, "switch", "-q", "main", home=git_home)
    add_and_approve(engine, leaf(side))
    assert item(engine) == ("ready", "eligible", "fail")
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(f"UPDATE backlog_workplaces SET {column}={column}+1")
    git(root, "merge", "-q", "--ff-only", "side", home=git_home)
    engine.refresh("demo")
    assert item(engine) == ("unknown", "source_unavailable", "unknown")


def test_the_read_walk_refuses_a_symlinked_repo_component(store, tmp_path, git_home):
    from cli_agent_orchestrator.services.backlog import facts

    _, engine, root = store
    outside = make_repo(tmp_path / "outside", git_home)
    (root / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    (root / "nest").mkdir()
    (root / "nest" / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    workplace = _workplace(engine)
    assert facts.read_git(leaf(outside, repo="link"), workplace) is None
    assert facts.read_git(leaf(outside, repo="nest/link"), workplace) is None
    # A symlinked middle component: only the no-follow walk refuses it, because a path stat
    # follows every component but the last.
    deep = make_repo(tmp_path / "outside" / "deep", git_home)
    assert facts.read_git(leaf(deep, repo="link/deep"), workplace) is None
    inner = make_repo(root / "nest" / "inner", git_home)
    assert facts.read_git(leaf(inner, repo="nest/inner"), workplace)["contains"] is True
    head = make_repo(root, git_home)
    assert facts.read_git(leaf(head), workplace) == {"ref_head": head, "contains": True}


def test_the_worker_task_check_keeps_only_artifact_leaves():
    from cli_agent_orchestrator.services.backlog.tasks import derived_check

    artifact = {"kind": "artifact_present@1", "path": "out"}
    person = {"kind": "person_accepted@1", "who": "local-operator", "ask": "Accept?"}
    assert derived_check(leaf(MISSING)) is None
    assert derived_check({"all": [leaf(MISSING), artifact]}) == artifact
    assert derived_check({"any": [leaf(MISSING), person]}) is None
    assert derived_check({"all": [artifact, {"any": [leaf(MISSING), artifact]}]}) == {
        "all": [artifact, artifact]
    }


def test_task_records_still_refuse_the_kind(tmp_path, monkeypatch):
    from cli_agent_orchestrator import constants
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    with pytest.raises(ValueError, match="unsupported check kind"):
        task_service.approve(task["id"], actor="owner", check=leaf(MISSING))
    assert task_service.get(task["id"])["state"] == "draft"


# --- a colon in the ceiling path (bot F2) ----------------------------------------------------


def _spy_run_git(monkeypatch):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    calls = []
    real = git_facts.run_git

    def spy(args, **kwargs):
        calls.append(list(args))
        return real(args, **kwargs)

    monkeypatch.setattr(git_facts, "run_git", spy)
    return calls


def test_a_path_separator_in_the_ceiling_reads_unknown_and_runs_no_git(
    tmp_path, git_home, monkeypatch
):
    # Git splits GIT_CEILING_DIRECTORIES on the path separator, so no ceiling would apply.
    colon = tmp_path / f"a{os.pathsep}b" / "repo"
    first = make_repo(colon, git_home)
    plain = tmp_path / "ab" / "repo"
    plain_first = make_repo(plain, git_home)
    calls = _spy_run_git(monkeypatch)
    assert read(colon, first) is None
    assert calls == []
    assert read(plain, plain_first) == {"ref_head": plain_first, "contains": True}
    assert len(calls) == 4


def test_a_path_separator_in_the_repo_name_itself_is_not_the_ceiling(
    tmp_path, git_home, monkeypatch
):
    named = tmp_path / f"x{os.pathsep}y"
    first = make_repo(named, git_home)
    assert read(named, first) == {"ref_head": first, "contains": True}


@pytest.mark.parametrize("repo", ["a{sep}b", "a{sep}b/c", "x/y{sep}z", "{sep}"])
def test_a_path_separator_in_a_git_repo_path_refuses(tmp_path, repo):
    from pydantic import ValidationError

    from cli_agent_orchestrator.services.backlog.models import parse_intent
    from cli_agent_orchestrator.services.done_checks import (
        BACKLOG_KINDS,
        valid_repo_path,
        validate_check,
    )

    repo = repo.format(sep=os.pathsep)
    (tmp_path / repo).mkdir(parents=True)
    assert not valid_repo_path(repo)
    with pytest.raises(ValueError, match="invalid git repo path"):
        validate_check(leaf(MISSING, repo=repo), tmp_path, BACKLOG_KINDS)
    with pytest.raises(ValidationError):
        parse_intent(
            {"kind": "add", "key": "one", "title": "One", "check": leaf(MISSING, repo=repo)}
        )


# --- one git time budget per refresh (bot F1) ------------------------------------------------


class _Clock:
    """A monotonic clock that only moves when a fake git call says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _fake_git(monkeypatch, sha: str, step: float = 1.0):
    """Every git call takes ``step`` seconds of the fake clock and answers as if ``sha`` is on main."""
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    clock = _Clock()
    calls = []

    def fake(args, **kwargs):
        args = list(args)
        calls.append((args, kwargs["timeout"]))
        clock.now += step
        output = {"show-ref": sha}.get(args[0], "commit" if args[:2] == ["cat-file", "-t"] else "")
        return subprocess.CompletedProcess(["git", *args], 0, f"{output}\n", "")

    monkeypatch.setattr(git_facts, "run_git", fake)
    monkeypatch.setattr(time, "monotonic", clock)
    return clock, calls


def _timeouts(calls) -> list[float]:
    return [timeout for _args, timeout in calls]


def test_the_refresh_budget_equals_the_lock_wait():
    from cli_agent_orchestrator.services.backlog import refresh
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    assert git_facts.GIT_REFRESH_BUDGET_SECONDS == refresh.REFRESH_WAIT_SECONDS


def test_each_git_call_is_bounded_by_the_time_left(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    _clock, calls = _fake_git(monkeypatch, MISSING)
    spent = git_facts.GitBudget(2.5)
    assert git_facts.read_contains(str(tmp_path), MISSING, "main", budget=spent) is None
    assert _timeouts(calls) == [2.5, 1.5, 0.5]
    calls.clear()
    ample = git_facts.GitBudget(100)
    found = git_facts.read_contains(str(tmp_path), MISSING, "main", budget=ample)
    assert found == {"ref_head": MISSING, "contains": True}
    assert _timeouts(calls) == [git_facts.GIT_TIMEOUT_SECONDS] * 4


@pytest.mark.parametrize("fit", [0, 1, 2, 3])
def test_a_spent_budget_runs_no_more_git_and_reads_unknown(tmp_path, monkeypatch, fit):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    # ``fit`` reads fit in the budget; the next one finds no time left. Each stop point would
    # otherwise give a different answer: no head, commit_present False, no type, contains False.
    _clock, calls = _fake_git(monkeypatch, MISSING)
    budget = git_facts.GitBudget(fit)
    assert git_facts.read_contains(str(tmp_path), MISSING, "main", budget=budget) is None
    assert len(calls) == fit


def test_a_git_call_that_times_out_is_taken_from_the_budget(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.done_checks import git as git_facts
    from cli_agent_orchestrator.utils.git import GitFailure

    clock, calls = _fake_git(monkeypatch, MISSING)

    def hang(args, **kwargs):
        clock.now += kwargs["timeout"]
        return GitFailure("timeout", TimeoutError())

    monkeypatch.setattr(git_facts, "run_git", hang)
    budget = git_facts.GitBudget(8)
    assert git_facts.read_contains(str(tmp_path), MISSING, "main", budget=budget) is None
    assert budget.remaining == 3


def test_no_budget_reads_as_before(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    _clock, calls = _fake_git(monkeypatch, MISSING, step=100.0)
    assert git_facts.read_contains(str(tmp_path), MISSING, "main") == {
        "ref_head": MISSING,
        "contains": True,
    }
    assert _timeouts(calls) == [git_facts.GIT_TIMEOUT_SECONDS] * 4


def test_leaves_past_the_budget_read_unknown_and_the_item_is_unknown(store, monkeypatch):
    from cli_agent_orchestrator.services.backlog import facts
    from cli_agent_orchestrator.services.done_checks import evaluate_facts
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    _, engine, root = store
    for name in ("r1", "r2", "r3"):
        (root / name).mkdir()
    spec = {"all": [leaf(MISSING, repo=name) for name in ("r1", "r2", "r3")]}
    workplace = _workplace(engine)
    _clock, calls = _fake_git(monkeypatch, MISSING)
    observed = facts.read_check(spec, workplace, True, budget=git_facts.GitBudget(5))
    assert observed == [{"ref_head": MISSING, "contains": True}, None, None]
    # The first leaf takes four reads, the second gets one read with the second left, the third none.
    assert _timeouts(calls) == [5, 4, 3, 2, 1]
    assert evaluate_facts(spec, observed) == "unknown"
    calls.clear()
    assert facts.read_check(spec, workplace, True) == [{"ref_head": MISSING, "contains": True}] * 3
    assert len(calls) == 12


def test_one_refresh_stops_spending_git_time_after_the_budget(store, git_home, monkeypatch):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    _, engine, root = store
    for key in ("one", "two", "three"):
        sha = make_repo(root / key, git_home)
        add_and_approve(engine, leaf(sha, repo=key), key=key)
    assert {found["state"] for found in engine.list_items("demo")["items"]} == {"done"}
    # Done items are final, so add three more that are not done yet and read only those.
    for key in ("four", "five", "six"):
        make_repo(root / key, git_home)
        add_and_approve(engine, leaf(MISSING, repo=key), key=key)
    monkeypatch.setattr(git_facts, "GIT_REFRESH_BUDGET_SECONDS", 6.0)
    _clock, calls = _fake_git(monkeypatch, MISSING)
    engine.refresh("demo")
    # One budget for the whole refresh: four reads for one item and two for the next, then none.
    assert _timeouts(calls) == [5, 5, 4, 3, 2, 1]
    states = sorted(
        (found["state"], found["rule"])
        for found in engine.list_items("demo")["items"]
        if found["key"] in ("four", "five", "six")
    )
    assert states == [
        ("done", "check_passed"),
        ("unknown", "source_unavailable"),
        ("unknown", "source_unavailable"),
    ]


def test_time_outside_git_calls_is_not_taken_from_the_budget(store, git_home, monkeypatch):
    from cli_agent_orchestrator.services.backlog import facts

    _, engine, root = store
    make_repo(root, git_home)
    artifact = {"kind": "artifact_present@1", "path": "out"}
    add_and_approve(engine, {"all": [artifact, leaf(MISSING), artifact, leaf(MISSING)]})
    clock, calls = _fake_git(monkeypatch, MISSING)

    def slow_artifact(spec, workplace):
        clock.now += 10
        return {"exists": True, "size": 1, "sha256": "a" * 64}

    monkeypatch.setattr(facts, "read_artifact", slow_artifact)
    engine.refresh("demo")
    # The first leaf takes four of the five seconds. The second gets the one left, however long
    # the artifacts around it took.
    assert _timeouts(calls) == [5, 4, 3, 2, 1]


@pytest.mark.parametrize("failure", ["conflict", "locked"])
def test_a_retried_refresh_shares_one_budget(store, git_home, monkeypatch, failure):
    from cli_agent_orchestrator.services.backlog import refresh

    _, engine, root = store
    make_repo(root, git_home)
    add_and_approve(engine, leaf(MISSING))
    _clock, calls = _fake_git(monkeypatch, MISSING)
    attempts = []

    def fail_the_first_write(slug):
        attempts.append(slug)
        if len(attempts) == 1:
            if failure == "conflict":
                raise refresh.RefreshConflict
            raise sqlite3.OperationalError("database is locked")

    engine.pause_before_write = fail_the_first_write
    engine.refresh("demo")
    assert len(attempts) == 2
    assert _timeouts(calls) == [5, 4, 3, 2, 1]
    calls.clear()
    # The next refresh starts with a full budget again.
    engine.pause_before_write = None
    engine.refresh("demo")
    assert _timeouts(calls)[0] == 5


def test_both_rounds_of_the_start_pre_pass_share_one_budget(store, git_home, monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh

    _, engine, root = store
    make_repo(root, git_home)
    # The absent artifact keeps the item open, so the second round reads the git leaf again.
    add_and_approve(engine, {"all": [leaf(MISSING), {"kind": "artifact_present@1", "path": "out"}]})
    _clock, calls = _fake_git(monkeypatch, MISSING)

    def conflict(*args):
        raise refresh.RefreshConflict

    monkeypatch.setattr(engine, "_reserve", conflict)
    status, body = engine._reserve_with_prepass("demo", "request", None, None, 1)
    assert (status, body["reason"]) == (409, "busy")
    assert _timeouts(calls) == [5, 4, 3, 2, 1]


# --- why a git leaf is unknown ---------------------------------------------------------------


def _noted(call) -> tuple:
    """Run ``call`` and return its result and the reason codes it noted."""
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    with git_facts.collect_unknown_reasons() as reasons:
        result = call()
    return result, sorted(reasons)


def _script_git(tmp_path, monkeypatch, body: str) -> None:
    fake = tmp_path / "script-git"
    fake.mkdir()
    script = fake / "git"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake))


def test_a_decided_read_notes_nothing(tmp_path, git_home):
    repo = tmp_path / "repo"
    first = make_repo(repo, git_home)
    found, reasons = _noted(lambda: read(repo, first))
    assert (found["contains"], reasons) == (True, [])
    assert _noted(lambda: read(repo, MISSING)) == ({"commit_present": False}, [])


def test_an_unknown_read_notes_a_fixed_reason(tmp_path, git_home):
    repo = tmp_path / "private-repo"
    first = make_repo(repo, git_home)
    tree = git(repo, "rev-parse", "HEAD^{tree}", home=git_home)
    separated = tmp_path / f"private{os.pathsep}dir" / "repo"
    assert _noted(lambda: read(repo, first, "private-branch")) == (None, ["show_ref_exit_128"])
    assert _noted(lambda: read(repo, tree)) == (None, ["not_a_commit"])
    assert _noted(lambda: read(separated, first)) == (None, ["path_separator"])


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ('echo "private words" >&2; exit 129', "show_ref_exit_129"),
        ("echo private-words", "bad_output"),
        (f'case "$*" in *show-ref*) echo {MISSING};; *) exit 128;; esac', "cat_file_exit_128"),
        (
            f'case "$*" in *show-ref*) echo {MISSING};; *merge-base*) exit 128;; '
            '*" -t "*) echo commit;; esac',
            "merge_base_exit_128",
        ),
    ],
)
def test_a_failing_git_notes_which_read_failed(tmp_path, monkeypatch, body, reason):
    _script_git(tmp_path, monkeypatch, body)
    assert _noted(lambda: read(tmp_path, MISSING)) == (None, [reason])


def test_git_missing_or_too_slow_notes_its_reason(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    empty = tmp_path / "no-git"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert _noted(lambda: read(tmp_path, MISSING)) == (None, ["unavailable"])
    sleep = shutil.which("sleep", path=os.defpath)
    assert sleep is not None
    _script_git(tmp_path, monkeypatch, f"{sleep} 5")
    monkeypatch.setattr(git_facts, "GIT_TIMEOUT_SECONDS", 0.2)
    assert _noted(lambda: read(tmp_path, MISSING)) == (None, ["timeout"])


def test_a_spent_budget_notes_its_reason(tmp_path):
    from cli_agent_orchestrator.services.done_checks import git as git_facts

    spent = git_facts.GitBudget(0)
    found = _noted(lambda: git_facts.read_contains(str(tmp_path), MISSING, "main", budget=spent))
    assert found == (None, ["budget_spent"])


def test_a_repo_the_walk_refuses_notes_its_reason(store, tmp_path, git_home):
    from dataclasses import replace

    from cli_agent_orchestrator.services.backlog import facts

    _, engine, root = store
    outside = make_repo(tmp_path / "outside", git_home)
    (root / "private-link").symlink_to(tmp_path / "outside", target_is_directory=True)
    workplace = _workplace(engine)
    linked = leaf(outside, repo="private-link")
    assert _noted(lambda: facts.read_check(linked, workplace, True)) == (None, ["repo_unreachable"])
    replaced = replace(workplace, root_inode=workplace.root_inode + 1)
    assert _noted(lambda: facts.read_check(leaf(outside), replaced, True)) == (
        None,
        ["root_replaced"],
    )
    gone = replace(workplace, root=str(tmp_path / "private-gone"))
    assert _noted(lambda: facts.read_check(leaf(outside), gone, True)) == (None, ["read_failed"])


# --- the line names the item and is logged only when its reasons change -----------------------

PREFIX = "Backlog git check unknown: "


def _lines(caplog) -> list[str]:
    """Every such warning so far: a fixture's refresh logs in the setup phase."""
    return [
        record.getMessage().removeprefix(PREFIX)
        for record in [*caplog.get_records("setup"), *caplog.records]
        if record.levelname == "WARNING" and record.getMessage().startswith(PREFIX)
    ]


def _line(reason: str, key: str = "one", workplace: str = "demo") -> str:
    return f"workplace={workplace} item={key} reason={reason}"


def _without_git(tmp_path, monkeypatch) -> None:
    empty = tmp_path / "no-git"
    empty.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))


@pytest.fixture
def absent_branch(store, git_home, caplog):
    """An approved item whose branch does not exist, after its first refresh."""
    _, engine, root = store
    make_repo(root, git_home)
    add_and_approve(engine, leaf(MISSING, ref="side"))
    return engine, root


def test_the_same_unknown_result_is_logged_once(absent_branch, caplog):
    engine, _root = absent_branch
    engine.refresh("demo")
    engine.refresh("demo")
    assert _lines(caplog) == [_line("show_ref_exit_128")]


def test_a_changed_reason_is_logged_again(absent_branch, tmp_path, caplog, monkeypatch):
    engine, _root = absent_branch
    _without_git(tmp_path, monkeypatch)
    engine.refresh("demo")
    engine.refresh("demo")
    assert _lines(caplog) == [_line("show_ref_exit_128"), _line("unavailable")]


def test_the_same_failure_after_a_normal_read_is_logged_again(absent_branch, git_home, caplog):
    engine, root = absent_branch
    git(root, "branch", "-q", "side", home=git_home)
    engine.refresh("demo")
    assert item(engine) == ("ready", "eligible", "fail")
    git(root, "branch", "-q", "-D", "side", home=git_home)
    engine.refresh("demo")
    assert _lines(caplog) == [_line("show_ref_exit_128")] * 2


def test_each_item_is_named_with_all_its_reasons(store, git_home, caplog):
    _, engine, root = store
    make_repo(root, git_home)
    tree = git(root, "rev-parse", "HEAD^{tree}", home=git_home)
    both = {"all": [leaf(MISSING, ref="side"), leaf(tree)]}
    add_and_approve(engine, leaf(MISSING, ref="side"))
    add_and_approve(engine, both, key="kit:two/x")
    engine.refresh("demo")
    assert _lines(caplog) == [
        _line("show_ref_exit_128"),
        _line("not_a_commit,show_ref_exit_128", key="kit:two/x"),
    ]


def test_the_line_names_the_key_and_no_path_ref_or_sha(store, git_home, caplog):
    _, engine, root = store
    sha = make_repo(root / "private-repo", git_home)
    add_and_approve(engine, leaf(sha, repo="private-repo", ref="private-branch"))
    assert _lines(caplog) == [_line("show_ref_exit_128")]
    for private in ("private", sha, str(root)):
        assert private not in caplog.text


def test_the_same_key_in_two_workplaces_is_logged_for_each(
    absent_branch, tmp_path, git_home, caplog
):
    from cli_agent_orchestrator.services.backlog.models import LOCAL_OPERATOR, parse_intent

    engine, _root = absent_branch
    other = tmp_path / "other-work"
    make_repo(other, git_home)
    engine.register("other", str(other))
    for request, body in (
        ("add", {"key": "one", "title": "One", "check": leaf(MISSING, ref="side")}),
        ("approve", {"key": "one"}),
    ):
        engine.enqueue("other", request, parse_intent({"kind": request, **body}), LOCAL_OPERATOR)
    engine.refresh("other")
    engine.refresh("demo")
    assert _lines(caplog) == [
        _line("show_ref_exit_128"),
        _line("show_ref_exit_128", workplace="other"),
    ]


def test_a_retried_refresh_logs_the_result_once(absent_branch, tmp_path, caplog, monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh

    engine, _root = absent_branch
    _without_git(tmp_path, monkeypatch)
    attempts = []

    def conflict_once(slug):
        attempts.append(slug)
        if len(attempts) == 1:
            raise refresh.RefreshConflict

    engine.pause_before_write = conflict_once
    engine.refresh("demo")
    assert len(attempts) == 2
    assert _lines(caplog) == [_line("show_ref_exit_128"), _line("unavailable")]


def test_a_result_that_was_never_committed_is_not_logged(
    absent_branch, tmp_path, caplog, monkeypatch
):
    from cli_agent_orchestrator.services.backlog import refresh

    engine, _root = absent_branch
    _without_git(tmp_path, monkeypatch)

    def conflict(slug):
        raise refresh.RefreshConflict

    engine.pause_before_write = conflict
    with pytest.raises(refresh.RefreshConflict):
        engine.refresh("demo")
    assert _lines(caplog) == [_line("show_ref_exit_128")]


def test_both_start_pre_pass_rounds_log_the_result_once(
    absent_branch, tmp_path, caplog, monkeypatch
):
    from cli_agent_orchestrator.services.backlog import refresh

    engine, _root = absent_branch
    _without_git(tmp_path, monkeypatch)

    def conflict(*args):
        raise refresh.RefreshConflict

    monkeypatch.setattr(engine, "_reserve", conflict)
    engine._reserve_with_prepass("demo", "request", None, None, 1)
    assert _lines(caplog) == [_line("show_ref_exit_128"), _line("unavailable")]


def test_an_unread_leaf_is_not_a_recovery(store, git_home, caplog):
    _, engine, root = store
    make_repo(root, git_home)

    def observe(generation, health):
        enqueue(
            engine,
            "observe_source",
            f"observe-{generation}",
            source_key="feed",
            source_generation=generation,
            source_health=health,
        )
        engine.refresh("demo")

    observe(1, "healthy")
    enqueue(
        engine,
        "add",
        key="one",
        title="One",
        check=leaf(MISSING, ref="side"),
        source_key="feed",
    )
    enqueue(engine, "approve", key="one")
    engine.refresh("demo")
    observe(2, "degraded")
    observe(3, "healthy")
    assert _lines(caplog) == [_line("show_ref_exit_128")]


def test_a_cancelled_item_is_forgotten(absent_branch):
    engine, _root = absent_branch
    assert len(engine._git_unknown["demo"]) == 1
    enqueue(engine, "cancel", key="one")
    engine.refresh("demo")
    assert engine._git_unknown["demo"] == {}
