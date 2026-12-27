#!/usr/bin/env python3
"""Show that ``assign(..., use_worktree=true)`` isolates two workers.

Runs against a temporary Git repository and the credential-free ``mock_cli``
provider, and exits non-zero at the first check that fails. ``mock_cli`` only
echoes its input, so this script stands in for the agents: it calls
``cao agent assign`` as the lead, and commits and reports as each worker.

Needs a running cao-server that can find ``mock_cli``; see README.md.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROVIDER = "mock_cli"
WORKERS = ("alpha", "beta")
TIMEOUT_SECONDS = 60


class ExampleError(Exception):
    """A command or a check failed."""


def check(ok: bool, claim: str) -> None:
    if not ok:
        raise ExampleError(f"check failed: {claim}")
    print(f"  ok: {claim}", flush=True)


def run(*command: str, terminal: str | None = None, fails: bool = False) -> str:
    """Run ``command`` and return its stdout; ``terminal`` is the CAO terminal it acts as."""
    # An inherited GIT_DIR would point the git commands at another repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("CAO_TERMINAL_ID", None)
    if terminal:
        env["CAO_TERMINAL_ID"] = terminal
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=TIMEOUT_SECONDS
    )
    if (result.returncode != 0) != fails:
        raise ExampleError(
            f"{' '.join(command)} exited {result.returncode}\n{result.stdout}{result.stderr}"
        )
    return result.stdout.strip()


def git(directory: Path, *args: str) -> str:
    return run("git", "-C", str(directory), *args)


def assign(lead: str, name: str, directory: Path, fails: bool = False) -> dict[str, Any]:
    """The CLI form of ``assign("worktree_worker", ..., use_worktree=true)``."""
    output = run(
        *("cao", "agent", "assign", "worktree_worker", f"Add {name}.txt and commit it."),
        *("--use-worktree", "--working-directory", str(directory), "--json"),
        terminal=lead,
        fails=fails,
    )
    return dict(json.loads(output))


def wait_until_ready(worker: str) -> None:
    """Wait until the worker has received its task."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        status = json.loads(run("cao", "agent", "status", worker, "--json"))["status"]
        if status == "completed":
            return
        if status == "error":
            break
        time.sleep(0.5)
    raise ExampleError(f"worker {worker} did not become ready (is mock_cli on cao-server's PATH?)")


def worker_ids(session: str) -> list[str]:
    """The workers that cao-server has in ``session``."""
    status = json.loads(run("cao", "session", "status", session, "--workers", "--json"))
    return [worker["id"] for worker in status["workers"]]


def create_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet")
    git(repo, "config", "user.name", "CAO example")
    git(repo, "config", "user.email", "example@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("Fixture repository\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "--quiet", "-m", "Initial commit")
    return repo


def work_as(worker: str, name: str, lead: str, worktree: Path) -> str:
    """Do what worktree_worker.md asks of a real agent: commit, then report."""
    (worktree / f"{name}.txt").write_text(f"Written by {name}\n", encoding="utf-8")
    git(worktree, "add", f"{name}.txt")
    git(worktree, "commit", "--quiet", "-m", f"Add {name}.txt")
    commit = git(worktree, "rev-parse", "HEAD")
    report = "\n".join(
        (
            f"terminal: {worker}",
            f"worktree: {git(worktree, 'rev-parse', '--show-toplevel')}",
            f"branch: {git(worktree, 'branch', '--show-current')}",
            f"commit: {commit}",
        )
    )
    run("cao", "agent", "send-message", report, "--to", lead, terminal=worker)
    print(f"{name} reported:\n{report}", flush=True)
    return commit


def demonstrate(root: Path, session: str, lead: str, repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD")

    print("\n1. Assign two workers, with an uncommitted file in the main checkout", flush=True)
    draft = repo / "draft.txt"
    draft.write_text("Not committed\n", encoding="utf-8")
    ids = {name: assign(lead, name, repo)["terminal_id"] for name in WORKERS}
    trees = {name: repo / ".cao" / "worktrees" / ids[name] for name in WORKERS}
    for worker in ids.values():
        wait_until_ready(worker)
    listed = git(repo, "worktree", "list", "--porcelain").splitlines()
    for name in WORKERS:
        check(
            f"worktree {trees[name]}" in listed,
            f"{name} has its own checkout, .cao/worktrees/{ids[name]}",
        )
        check(
            git(trees[name], "branch", "--show-current") == f"cao/{ids[name]}",
            f"{name} is on its own branch, cao/{ids[name]}",
        )
        check(git(trees[name], "rev-parse", "HEAD") == base, f"{name} starts at the main HEAD")
        check(not (trees[name] / draft.name).exists(), f"{name} does not get {draft.name}")
    draft.unlink()

    print("\n2. Each worker commits and reports", flush=True)
    commits = {name: work_as(ids[name], name, lead, trees[name]) for name in WORKERS}
    check(not (trees["beta"] / "alpha.txt").exists(), "beta does not see alpha's file")
    check(not (trees["alpha"] / "beta.txt").exists(), "alpha does not see beta's file")
    check(git(repo, "rev-parse", "HEAD") == base, "the main branch has not moved")
    check(git(repo, "status", "--porcelain") == "", "the main checkout is clean")

    print("\n3. Merge alpha's commit; CAO never does this for you", flush=True)
    git(repo, "merge", "--quiet", "--no-edit", commits["alpha"])
    check((repo / "alpha.txt").is_file(), "alpha.txt is in the main checkout")
    check(not (repo / "beta.txt").exists(), "beta.txt is not")

    print("\n4. Delete both workers; beta still has an uncommitted file", flush=True)
    (trees["beta"] / "scratch.txt").write_text("Not committed\n", encoding="utf-8")
    for name in WORKERS:
        run("cao", "agent", "cancel", ids[name], "--delete")
        check(not trees[name].exists(), f"{name}'s worktree is gone, with anything uncommitted")
    branches = git(repo, "branch", "--format=%(refname:short) %(objectname)").splitlines()
    check(
        not any(line.startswith(f"cao/{ids['alpha']} ") for line in branches),
        "alpha's merged branch is deleted",
    )
    check(
        f"cao/{ids['beta']} {commits['beta']}" in branches,
        "beta's unmerged branch is kept, with its commit",
    )

    print("\n5. Assign a worker outside a Git repository", flush=True)
    plain = root / "not-a-repo"
    plain.mkdir()
    before = worker_ids(session)
    refused = assign(lead, "gamma", plain, fails=True)
    check(refused["success"] is False and "400" in refused["message"], "CAO refuses with a 400")
    check(worker_ids(session) == before, "no worker is created")
    check(not any(plain.iterdir()), "nothing is written to the directory")


def main() -> int:
    session = f"cao-worktree-{os.getpid()}"
    root = Path(tempfile.mkdtemp(prefix="cao-worktree-")).resolve()
    try:
        for profile in ("worktree_lead", "worktree_worker"):
            run("cao", "install", str(HERE / f"{profile}.md"), "--provider", PROVIDER)
        repo = create_repo(root)
        run(
            *("cao", "launch", "--agents", "worktree_lead", "--provider", PROVIDER),
            *("--headless", "--auto-approve", "--session-name", session),
            *("--working-directory", str(repo)),
        )
        status = json.loads(run("cao", "session", "status", session, "--json"))
        demonstrate(root, session, status["conductor"]["id"], repo)
    except (ExampleError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"\nFAILED: {exc}", file=sys.stderr)
        return 1
    finally:
        # A launch that failed or timed out may still have created the session.
        try:
            run("cao", "shutdown", "--session", session)
        except (ExampleError, OSError, subprocess.TimeoutExpired):
            pass
        shutil.rmtree(root, ignore_errors=True)
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
