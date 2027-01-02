#!/usr/bin/env python3
"""Commit and tag a release bump, and push the commit and the tag in ONE atomic push.

``release.yml`` runs the two halves in different jobs::

    release_commit.py commit --version X.Y.Z
    release_commit.py push --version X.Y.Z --commit SHA --base SHA --remote URL

``commit`` runs after ``bump_version.py`` and ``assert_release_version.py``, in a job without
the release key, and pushes nothing. ``push`` runs in the job with the key, on the commit that
``verify_release_bundle.py`` accepted.

WHY ATOMIC (review on PR #652, N2)
----------------------------------
The workflow used to run ``git push && git push --tags``. If the branch push landed and the
tag push then failed on a network blip, ``main`` carried an untagged bump commit. The next
scheduled run still saw the OLD tag as the previous release, derived a bump from the same
commits again, and released the version after the one that never got its tag (3.0.0 ->
4.0.0, skipping 3.0.0). ``git push --atomic`` asks the server to update both refs or
neither.

WHAT IS REFUSED BEFORE ANYTHING IS COMMITTED
--------------------------------------------
* A version that is not ``MAJOR.MINOR.PATCH``.
* Any changed tracked file outside the release files or valid fragment deletions. This commit is pushed to ``main``
  with the release deploy key, and both rulesets on ``main`` (``protect-main`` and ``branch
  protection``) list deploy keys as an ``always`` bypass actor; the key is write-enabled
  (read 2026-11-02). So it lands with no PR and no review, and may carry the bump and
  nothing else.
* A run with nothing staged: a bump that changed nothing is a bug upstream, not a release.

The push names the commit, both refs and the base: the commit that ``main`` must still be at
(``--force-with-lease``). So if ``main`` moved since the release SHA was checked out, in either
direction, the push is rejected, and because it is atomic the tag is rejected with it. A plain
push would accept a ``main`` that was reset to an older commit, and put back what the reset
removed. While ``main`` is at the base, this option would also let a commit that is not on top of
the base replace it. ``verify_release_bundle.py`` refuses such a commit, so run it first.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

RELEASE_FILES = (
    "pyproject.toml",
    "uv.lock",
    "CHANGELOG.md",
    ".devcontainer/features/cao/devcontainer-feature.json",
)
FRAGMENT_PATH = re.compile(
    r"changelog\.d/[1-9][0-9]*\.(?:Added|Changed|Deprecated|Removed|Fixed|Security)\.md\Z"
)
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
COMMIT = re.compile(r"[0-9a-f]{40}")
BRANCH_REF = "refs/heads/main"
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "github-actions[bot]@users.noreply.github.com"
#: The release commit's whole message. ``verify_release_bundle.py`` compares with it.
MESSAGE = "chore: release v{version}"


class Refused(RuntimeError):
    pass


def _git(root: Path, *args: str, env: Optional[Dict[str, str]] = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False, env=env
    )
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, ["git", *args], result.stdout, result.stderr
        )
    return result.stdout


def push_command(remote: str, version: str, commit: str, base: str) -> List[str]:
    """The one push: the release commit to main, if main is at base, and its tag, or neither."""
    lease = f"--force-with-lease={BRANCH_REF}:{base}"
    refs = [f"{commit}:{BRANCH_REF}", f"{commit}:refs/tags/v{version}"]
    return ["push", "--atomic", lease, remote, *refs]


def _check_version(version: str) -> None:
    if not VERSION.match(version):
        raise Refused(f"{version!r} is not a MAJOR.MINOR.PATCH version")


def commit_and_tag(root: Path, version: str) -> str:
    _check_version(version)
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    stray = []
    deletions = []
    position = 0
    while position < len(status):
        entry = status[position]
        position += 1
        if not entry:
            continue
        state, path = entry[:2], entry[3:]
        if "R" in state or "C" in state:
            position += 1
        if state == "??" and not path.startswith("changelog.d/"):
            continue
        if state in (" D", "D ") and FRAGMENT_PATH.fullmatch(path):
            if state == " D":
                deletions.append(path)
        elif path not in RELEASE_FILES or state == "??":
            stray.append(path)
    stray.sort()
    if stray:
        raise Refused(
            "the release commit may only carry the version bump; also changed: " + ", ".join(stray)
        )
    _git(root, "add", "--", *RELEASE_FILES)
    if deletions:
        _git(root, "add", "-A", "--", *deletions)
    if not _git(root, "diff", "--cached", "--name-only").strip():
        raise Refused("nothing to commit: the bump changed no release file")

    # Through the environment, which outranks any git config, so the release commit is the
    # bot's whatever the runner's config says.
    bot = {
        **os.environ,
        "GIT_AUTHOR_NAME": BOT_NAME,
        "GIT_AUTHOR_EMAIL": BOT_EMAIL,
        "GIT_COMMITTER_NAME": BOT_NAME,
        "GIT_COMMITTER_EMAIL": BOT_EMAIL,
    }
    _git(root, "commit", "-q", "-m", MESSAGE.format(version=version), env=bot)
    _git(root, "tag", f"v{version}")
    return _git(root, "rev-parse", "HEAD").strip()


def push(root: Path, version: str, commit: str, base: str, remote: str = "origin") -> None:
    _check_version(version)
    # An empty source in a refspec would delete the ref it names.
    for sha in (commit, base):
        if not COMMIT.fullmatch(sha):
            raise Refused(f"{sha!r} is not a full commit SHA")
    _git(root, *push_command(remote, version, commit, base))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Commit and tag a release, or push one.")
    commands = parser.add_subparsers(dest="command", required=True)
    commit_parser = commands.add_parser("commit", help="commit the bump and tag it; push nothing")
    push_parser = commands.add_parser("push", help="push a release commit and its tag")
    for command in (commit_parser, push_parser):
        command.add_argument("--version", required=True, help="the bumped version, e.g. 2.5.5")
        command.add_argument("--repo-root", type=Path, default=Path.cwd())
    push_parser.add_argument("--commit", required=True, help="the full SHA to push")
    push_parser.add_argument("--base", required=True, help="the full SHA main must be at")
    push_parser.add_argument("--remote", default="origin")
    args = parser.parse_args(argv)
    try:
        if args.command == "commit":
            sha = commit_and_tag(args.repo_root, args.version)
            print(f"committed {sha} and tagged it v{args.version}; nothing is pushed")
        else:
            push(args.repo_root, args.version, args.commit, args.base, args.remote)
            print(f"pushed v{args.version} and {BRANCH_REF} together at {args.commit}")
    except Refused as exc:
        print(f"::error::refusing to release: {exc}")
        return 1
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        print(f"::error::{' '.join(exc.cmd)} failed: {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
