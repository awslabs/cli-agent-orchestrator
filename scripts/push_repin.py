#!/usr/bin/env python3
"""Push a repin commit to ``main``, or find that ``main`` already holds it or an equal one.

    bash scripts/with_deploy_key.sh python3 scripts/push_repin.py \
        --commit SHA --base SHA --remote URL

``push-repin`` in ``repin-agent-plugin.yml`` runs this with the release key, on the commit that
``verify_release_bundle.py`` accepted. The push names the commit that ``main`` must still be at
(``--force-with-lease``), so it is refused if ``main`` moved in either direction.

Two runs that overlap build the same repin on the same base. The first one lands, and the push
of the second is refused although nothing is left to do. A push can also land and fail all the
same, if the connection drops before GitHub's reply. So after a push that fails, this fetches
``main`` and succeeds if both of these hold:

- ``main`` is on top of the base, so it was not reset to an older commit;
- ``main`` and the repin commit hold the same files under ``REPIN_PATHS``. The bundle check
  lets a repin change files only there, and at least one. So a commit after the base has
  already made exactly this change.

Anything else, a fetch that fails included, fails as the push did. It compares git objects and
never reads git's messages. Stdlib only: the key job installs nothing.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence

import release_commit
import release_preflight


def _git(root: Path, *args: str) -> int:
    """Run git with its output in the job's log, and return its exit status."""
    return subprocess.run(["git", "-C", str(root), *args]).returncode


def main_holds_the_repin(root: Path, commit: str, base: str, remote: str) -> bool:
    if _git(root, "fetch", "--quiet", "--no-tags", remote, release_commit.BRANCH_REF) != 0:
        return False
    if _git(root, "merge-base", "--is-ancestor", base, "FETCH_HEAD") != 0:
        return False
    same = ("diff-tree", "--quiet", "--ignore-submodules=none", commit, "FETCH_HEAD", "--")
    # With its trailing slash, a path matches only a folder, not a file or symlink in its place.
    paths = [path.rstrip("/") for path in release_preflight.REPIN_PATHS]
    return _git(root, *same, *paths) == 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Push a repin commit, unless main has it.")
    parser.add_argument("--commit", required=True, help="the full SHA to push")
    parser.add_argument("--base", required=True, help="the full SHA main must be at")
    parser.add_argument("--remote", required=True)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    # An empty source in a refspec would delete main.
    for sha in (args.commit, args.base):
        if not release_commit.COMMIT.fullmatch(sha):
            print(f"::error::refusing to push: {sha!r} is not a full commit SHA")
            return 1
    ref = release_commit.BRANCH_REF
    lease = f"--force-with-lease={ref}:{args.base}"
    pushed = _git(args.repo_root, "push", "--atomic", lease, args.remote, f"{args.commit}:{ref}")
    if pushed == 0:
        return 0
    if main_holds_the_repin(args.repo_root, args.commit, args.base, args.remote):
        print("::notice::main already holds this repin or an equal one")
        return 0
    print("::error::the push failed, and main does not hold an equal repin")
    return pushed


if __name__ == "__main__":
    sys.exit(main())
