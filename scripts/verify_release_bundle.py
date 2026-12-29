#!/usr/bin/env python3
"""Check the one commit that a job without the release key asks the key job to push.

    python3 scripts/verify_release_bundle.py release --bundle FILE --base SHA \
        --version X.Y.Z --bump patch|minor|major
    python3 scripts/verify_release_bundle.py repin --bundle FILE --base SHA

``release.yml``, ``repin-agent-plugin.yml`` and ``release-key-proof.yml`` make a commit in a
job that has no key and hand it over as a git bundle. The job with the key runs this from
its own checkout of ``main`` before it pushes. The bundle is untrusted: anything that ran in
the first job may have written it. This reads it as data. It never checks the commit out, so
no file from the bundle reaches the working tree, and it writes no ref.

It refuses a bundle unless all of these hold:

- it is intact, holds exactly the refs named below, and needs only the checked-out commit;
- it carries one commit, whose only parent is the checked-out commit;
- the author, the committer and the whole message are what the workflow sets;
- the commit changes only allowed files, with no mode change, symlink or submodule;
- its tree, and the checked-out commit's, are what git writes for the files they hold. So
  neither has an empty directory or an odd mode such as 100664, which no diff shows.

============  ===============================  =============================================
mode          refs                             allowed changes
============  ===============================  =============================================
``release``   ``HEAD`` and ``refs/tags/vX``,   edits to ``RELEASE_FILES`` and deletions of
              both at the commit               changelog fragments that are regular files
                                               (``release_commit.py``)
``repin``     ``HEAD``                         regular files under ``REPIN_PATHS``, added,
                                               edited or deleted (``release_preflight.py``)
============  ===============================  =============================================

For a release, the tag, ``--version`` and ``pyproject.toml`` in the commit must also be the
version that ``--bump`` makes from the checked-out commit, by the rule in ``bump_version.py``.

It does not judge what is inside the allowed files (docs/RELEASING.md, "What the bundle
check does not cover"). On success it writes ``commit=<sha>`` to ``$GITHUB_OUTPUT``, and the
push names that commit. Stdlib only: the key job installs nothing.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import bump_version
import release_commit
import release_preflight

SHA = re.compile(r"[0-9a-f]{40}")
REF_LINE = re.compile(r"([0-9a-f]{40}) (\S+)")
SIGNATURE = "# v2 git bundle"
#: All that index-pack prints. A SHA-256 repository prints 64 digits and is refused, as
#: REF_LINE and the v2 bundle format refuse its commits.
PACK_ADDED = re.compile(rb"(?:pack|keep)\t([0-9a-f]{40})\n")
ABSENT = "000000"
REGULAR_FILES = ("100644", "100755")
SPECIAL_MODES = {"120000": "a symlink", "160000": "a submodule"}


class Refused(RuntimeError):
    pass


@dataclass(frozen=True)
class Change:
    old_mode: str
    new_mode: str
    path: str


@dataclass(frozen=True)
class Rules:
    """What differs between a release and a repin."""

    refs: Tuple[str, ...]
    message: str
    identity: Tuple[str, str]
    allows: Callable[[Change], bool]


def _git(root: Path, *args: str, stdin: bytes = b"", env: Optional[Dict[str, str]] = None) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(root), *args], input=stdin, capture_output=True, env=env
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise Refused(f"git {args[0]} failed: {detail}")
    return result.stdout


def _version_at(root: Path, commit: str) -> str:
    text = _git(root, "cat-file", "blob", f"{commit}:pyproject.toml")
    try:
        return str(tomllib.loads(text.decode("utf-8"))["project"]["version"])
    except (ValueError, KeyError, TypeError) as exc:
        raise Refused(f"cannot read the version in pyproject.toml at {commit}: {exc}") from exc


def _read_bundle(root: Path, bundle: Path) -> Tuple[List[str], List[Tuple[str, str]], bytes]:
    """The commits the bundle needs, its (ref, sha) pairs, and its pack."""
    try:
        _git(root, "bundle", "verify", str(bundle.resolve()))
    except Refused as exc:
        raise Refused(f"the bundle is not valid here: {exc}") from exc
    header, _, pack = bundle.read_bytes().partition(b"\n\n")
    signature, *lines = header.decode("utf-8", "replace").split("\n")
    if signature != SIGNATURE:
        raise Refused(f"the bundle starts with {signature!r}, not {SIGNATURE!r}")
    needs = [line[1:].split(" ", 1)[0] for line in lines if line.startswith("-")]
    refs = []
    for line in lines:
        if line.startswith("-"):
            continue
        match = REF_LINE.fullmatch(line)
        if match is None:
            raise Refused(f"the bundle header has an unexpected line {line!r}")
        refs.append((match.group(2), match.group(1)))
    return needs, refs, pack


def _commits_in_pack(root: Path, pack: bytes) -> List[str]:
    """Add the pack to the object store, and list its commits.

    ``--strict`` runs git's object checks and fails if anything the pack refers to is
    missing. The objects stay unreachable: only a push that names the commit sends them.
    """
    try:
        added = _git(root, "index-pack", "--stdin", "--fix-thin", "--strict", stdin=pack)
    except Refused as exc:
        raise Refused(f"the bundle's objects are damaged: {exc}") from exc
    # index-pack may echo bytes that follow the pack after the name; those are refused here.
    # It echoes only what is left in its read buffer, so it can also ignore them silently.
    # Either way they are never stored, used or pushed.
    printed = PACK_ADDED.fullmatch(added)
    if printed is None:
        raise Refused(
            f"something follows the pack in the bundle: index-pack printed {added[:200]!r}"
        )
    name = printed.group(1).decode()
    index = (
        root / _git(root, "rev-parse", "--git-path", f"objects/pack/pack-{name}.idx").decode()[:-1]
    )
    listed = _git(root, "show-index", stdin=index.read_bytes()).decode().splitlines()
    names = "".join(f"{line.split()[1]}\n" for line in listed)
    types = _git(root, "cat-file", "--batch-check", stdin=names.encode()).decode().splitlines()
    return [line.split()[0] for line in types if line.split()[1] == "commit"]


def _check_commit(root: Path, commit: str, base: str, rules: Rules) -> None:
    raw = _git(root, "cat-file", "commit", commit).decode("utf-8", "surrogateescape")
    header, _, message = raw.partition("\n\n")
    fields = [line.partition(" ")[::2] for line in header.split("\n")]
    parents = [value for key, value in fields if key == "parent"]
    if len(parents) != 1:
        raise Refused(f"commit {commit} has {len(parents)} parents, not one")
    if parents != [base]:
        raise Refused(f"the parent of commit {commit} is {parents[0]}, not the base {base}")
    if [key for key, _ in fields] != ["tree", "parent", "author", "committer"]:
        raise Refused(f"commit {commit} has unexpected headers: {[key for key, _ in fields]}")
    who = "{} <{}>".format(*rules.identity)
    for role, value in fields[2:]:
        if not re.fullmatch(re.escape(who) + r" [0-9]+ [+-][0-9]{4}", value):
            raise Refused(f"the {role} of commit {commit} is {value!r}, not {who!r}")
    if message != f"{rules.message}\n":
        raise Refused(f"the message of commit {commit} is {message!r}, not {rules.message!r}")


def _check_tree(root: Path, commit: str) -> None:
    """Refuse a tree that holds more than ``diff-tree -r`` shows.

    That lists files only, and shows 100664 as 100644. So this builds the tree again from its
    files, in an empty index. ``read-tree`` would not do: it keeps the original trees, and
    ``write-tree`` then returns them.
    """
    entries = _git(root, "ls-tree", "-r", "-z", "--full-tree", commit)
    with tempfile.TemporaryDirectory() as folder:
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(folder, "index")}
        _git(root, "update-index", "-z", "--index-info", stdin=entries, env=env)
        rebuilt = _git(root, "write-tree", env=env)
    if rebuilt != _git(root, "rev-parse", f"{commit}^{{tree}}"):
        raise Refused(
            f"the tree of commit {commit} holds something that git diff does not show: "
            "an empty directory, or a mode that git does not write"
        )


def _changes(root: Path, base: str, commit: str) -> List[Change]:
    options = ("-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none")
    raw = _git(root, "diff-tree", *options, base, commit).decode("utf-8", "surrogateescape")
    parts = raw.split("\0")[:-1]
    changes = []
    for entry, path in zip(parts[::2], parts[1::2]):
        old_mode, new_mode, *_ = entry.lstrip(":").split(" ")
        changes.append(Change(old_mode, new_mode, path))
    return changes


def _check_changes(changes: List[Change], rules: Rules) -> None:
    if not changes:
        raise Refused("the commit changes nothing")
    for change in changes:
        old, new, path = change.old_mode, change.new_mode, change.path
        if new in SPECIAL_MODES:
            raise Refused(f"{path!r} is {SPECIAL_MODES[new]}")
        if ABSENT not in (old, new) and old != new:
            raise Refused(f"the mode of {path!r} changes from {old} to {new}")
        if not rules.allows(change):
            action = {old: "adds", new: "deletes"}.get(ABSENT, "changes")
            raise Refused(f"the commit {action} {path!r}, which it may not")


def _release_allows(change: Change) -> bool:
    if change.new_mode == ABSENT:
        fragment = release_commit.FRAGMENT_PATH.fullmatch(change.path) is not None
        return fragment and change.old_mode in REGULAR_FILES
    return change.old_mode != ABSENT and change.path in release_commit.RELEASE_FILES


def _repin_allows(change: Change) -> bool:
    mode = change.old_mode if change.new_mode == ABSENT else change.new_mode
    return change.path.startswith(release_preflight.REPIN_PATHS) and mode in REGULAR_FILES


def _expected_version(root: Path, base: str, part: str) -> str:
    """The version a release must have, worked out here and not taken from the first job."""
    # bump() takes anything it does not know for a patch.
    if part not in release_preflight.BUMPS:
        raise Refused(f"the bump is {part!r}, not one of {release_preflight.BUMPS}")
    old = _version_at(root, base)
    if not release_commit.VERSION.fullmatch(old):
        raise Refused(f"the version at the base {base} is {old!r}, not MAJOR.MINOR.PATCH")
    return bump_version.bump(part, old)


def release_rules(root: Path, base: str, version: str, part: str) -> Rules:
    expected = _expected_version(root, base, part)
    if version != expected:
        raise Refused(f"a {part} release from the base {base} is {expected}, not {version!r}")
    return Rules(
        refs=("HEAD", f"refs/tags/v{version}"),
        message=release_commit.MESSAGE.format(version=version),
        identity=(release_commit.BOT_NAME, release_commit.BOT_EMAIL),
        allows=_release_allows,
    )


def repin_rules(root: Path, base: str) -> Rules:
    return Rules(
        refs=("HEAD",),
        message=release_preflight.REPIN_SUBJECT.format(tag=f"v{_version_at(root, base)}"),
        identity=release_preflight.REPIN_AUTHOR,
        allows=_repin_allows,
    )


def verify(root: Path, bundle: Path, base: str, version: Optional[str], part: str = "") -> str:
    """The commit to push. ``version`` is None for a repin, which has no bump."""
    head = _git(root, "rev-parse", "HEAD").decode().strip()
    if base != head:
        raise Refused(f"the bundle was built on {base!r}, but {head} is checked out")
    if version is None:
        rules = repin_rules(root, base)
    else:
        rules = release_rules(root, base, version, part)

    needs, refs, pack = _read_bundle(root, bundle)
    names = sorted(name for name, _ in refs)
    if names != sorted(rules.refs):
        raise Refused(f"the bundle holds the refs {names}, not exactly {sorted(rules.refs)}")
    commit = dict(refs)["HEAD"]
    for name, sha in refs:
        if sha != commit:
            raise Refused(f"{name} is at {sha}, not at the commit {commit}")
    if needs != [base]:
        raise Refused(f"the bundle is built on {needs}, not on the base {base}")

    # The base can be in the pack too: --fix-thin adds what a delta was made from.
    commits = [sha for sha in _commits_in_pack(root, pack) if sha != base]
    if commits != [commit]:
        raise Refused(f"the bundle carries {len(commits)} new commits, not only {commit}")
    _check_commit(root, commit, base, rules)
    # The base too: a commit that puts an odd mode there right changes a file unseen.
    for checked in (base, commit):
        _check_tree(root, checked)
    _check_changes(_changes(root, base, commit), rules)
    if version is not None:
        written = _version_at(root, commit)
        if written != version:
            raise Refused(f"pyproject.toml says {written!r} at {commit}, not {version!r}")
    return commit


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check a bundle before the key job pushes it.")
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("release", "repin"):
        options = modes.add_parser(mode)
        options.add_argument("--bundle", type=Path, required=True)
        options.add_argument("--base", required=True, help="the commit it was built on")
        options.add_argument("--repo-root", type=Path, default=Path.cwd())
        if mode == "release":
            options.add_argument("--version", required=True, help="the first job's, e.g. 2.5.5")
            options.add_argument("--bump", required=True, help="the preflight's bump")
    args = parser.parse_args(argv)
    try:
        release = (args.version, args.bump) if args.mode == "release" else (None, "")
        commit = verify(args.repo_root, args.bundle, args.base, *release)
    except Refused as exc:
        # On one line: text from the bundle must not start a line that the runner would read
        # as a workflow command.
        print("::error::refusing to push: " + " ".join(str(exc).split()))
        return 1
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as file:
            file.write(f"commit={commit}\n")
    print(f"the bundle holds one allowed commit on {args.base}: {commit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
