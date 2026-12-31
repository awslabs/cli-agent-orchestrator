"""Tests for ``scripts/push_repin.py``: push a repin, or find that ``main`` already holds it.

test_release_handoff.py runs it inside the ``push-repin`` job, on repins that the workflow
makes. These tests run the script alone, on real repositories, for what that job does not
reach: a value that is not a full SHA, a push whose reply is lost, and a ``main`` that differs
from the repin only in what a path is.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from test.scripts.test_release_commit import _env
from test.scripts.test_release_preflight import rp as release_preflight
from typing import Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "push_repin.py"
ROOTS = [path.rstrip("/") for path in release_preflight.REPIN_PATHS]


class World:
    """A bare 'origin' at the base commit, and a clone of it."""

    def __init__(self, tmp: Path) -> None:
        self.env = _env(tmp)
        self.origin, self.clone = tmp / "origin.git", tmp / "clone"
        self.run("git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.run("git", "init", "-q", "-b", "main", str(self.clone))
        for root in ROOTS:
            self.write(f"{root}/pin.json", "1.0.0\n")
        # git can be told to skip a submodule in every comparison.
        ignored = '[submodule "s"]\n\tpath = agent-plugin\n\turl = ./s\n\tignore = all\n'
        self.write(".gitmodules", ignored)
        self.base = self.commit("chore: init")
        self.git("push", "-q", str(self.origin), "HEAD:refs/heads/main")

    def run(self, *argv: str) -> str:
        return subprocess.run(
            argv, env=self.env, capture_output=True, text=True, check=True
        ).stdout.strip()

    def git(self, *args: str) -> str:
        return self.run("git", "-C", str(self.clone), *args)

    def write(self, path: str, text: str) -> None:
        (self.clone / path).parent.mkdir(parents=True, exist_ok=True)
        (self.clone / path).write_text(text, encoding="utf-8")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def repin(self) -> str:
        self.write("agent-plugin/pin.json", "1.0.1\n")
        return self.commit("chore(agent-plugin): repin packages to v1.0.1")

    def main(self) -> str:
        return self.run("git", "-C", str(self.origin), "rev-parse", "refs/heads/main")

    def push_repin(self, commit: str, base: str) -> "subprocess.CompletedProcess[str]":
        argv = [sys.executable, str(SCRIPT), "--commit", commit, "--base", base]
        argv += ["--remote", str(self.origin), "--repo-root", str(self.clone)]
        return subprocess.run(argv, env=self.env, capture_output=True, text=True)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


NOT_A_FULL_SHA = {
    "empty": lambda sha: "",
    "12-digits": lambda sha: sha[:12],
    "39-digits": lambda sha: sha[:39],
    "newline-ended": lambda sha: f"{sha}\n",
}


@pytest.mark.parametrize("argument", ["commit", "base"])
@pytest.mark.parametrize("change", NOT_A_FULL_SHA.values(), ids=NOT_A_FULL_SHA)
def test_anything_but_a_full_sha_is_refused(
    world: World, argument: str, change: Callable[[str], str]
) -> None:
    """An empty source, as in ``:refs/heads/main``, would delete ``main``."""
    shas = {"commit": world.repin(), "base": world.base}
    shas[argument] = change(shas[argument])
    result = world.push_repin(**shas)
    assert result.returncode == 1
    assert f"refusing to push: {shas[argument]!r} is not a full commit SHA" in result.stdout
    assert world.main() == world.base


def test_a_push_that_landed_without_a_reply_is_green(world: World) -> None:
    """GitHub moved ``main``, and then the connection dropped, so git reports a failure."""
    hook = world.origin / "hooks" / "post-receive"
    hook.write_text("#!/bin/sh\nkill -9 $PPID\n", encoding="utf-8")
    hook.chmod(0o755)
    commit = world.repin()
    result = world.push_repin(commit, world.base)
    assert result.returncode == 0, result.stderr
    assert world.main() == commit
    assert result.stdout == "::notice::main already holds this repin or an equal one\n"


@pytest.mark.parametrize("root", ROOTS)
@pytest.mark.parametrize("kind", ["nothing", "file", "symlink"])
def test_a_whole_root_that_the_repin_deleted_is_compared(
    world: World, root: str, kind: str
) -> None:
    """``main`` made the same change, and may have put something else in the root's place."""
    world.git("rm", "-q", "-r", root)
    commit = world.commit("chore(agent-plugin): repin packages to v1.0.1")
    path = world.clone / root
    path.parent.mkdir(exist_ok=True)
    if kind == "file":
        path.write_text("not a folder\n", encoding="utf-8")
    elif kind == "symlink":
        path.symlink_to("elsewhere")
    world.write("README.md", "so that main is another commit\n")
    landed = world.commit("fix: landed meanwhile")
    world.git("push", "-q", str(world.origin), f"{landed}:refs/heads/main")
    result = world.push_repin(commit, world.base)
    if kind == "nothing":
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert result.returncode != 0, result.stdout
        assert "main does not hold an equal repin" in result.stdout
    assert world.main() == landed


def test_a_submodule_in_the_place_of_a_deleted_root_is_compared(world: World) -> None:
    """Its ``ignore = all`` in ``.gitmodules`` would leave it out of the comparison."""
    world.git("rm", "-q", "-r", "agent-plugin")
    commit = world.commit("chore(agent-plugin): repin packages to v1.0.1")
    world.git("update-index", "--add", "--cacheinfo", f"160000,{world.base},agent-plugin")
    world.git("commit", "-q", "-m", "fix: landed meanwhile")
    landed = world.git("rev-parse", "HEAD")
    world.git("push", "-q", str(world.origin), f"{landed}:refs/heads/main")
    result = world.push_repin(commit, world.base)
    assert result.returncode != 0, result.stdout
    assert "main does not hold an equal repin" in result.stdout
    assert world.main() == landed
