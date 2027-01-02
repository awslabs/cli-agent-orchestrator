"""Read the facts of an outward action from a local repository: no network, nothing written to it.

The one method here that writes, ``copy_outgoing``, is for CAO's own private folder. ``transport.py``
uses ``run`` to fetch into one.

Names are looked up in the repository. Everything else runs in an empty git folder that only
borrows its objects, so no local setting, attribute, hook, graft or replace ref can change what is
read. Every transport is refused, because a partial clone fetches missing objects on its own. A
read that fails raises :class:`Unmeasured`, so it can't become a zero.
"""

import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
from pathlib import Path
from typing import Any

from cli_agent_orchestrator.services.actions.models import (
    DiffFacts,
    Finding,
    HistoryFacts,
    Reason,
    Unmeasured,
)
from cli_agent_orchestrator.services.actions.text import find_patterns
from cli_agent_orchestrator.services.secret_gate import find_secret_matches
from cli_agent_orchestrator.utils.git import GitFailure, run_git, scrubbed_git_environment

GIT_TIMEOUT_SECONDS = 30.0
# The most one check reads. Past a limit the check says so and is incomplete, never silently short.
MAX_COMMITS = 2_000
MAX_OBJECT_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
RENAME_LIMIT = 1_000
_BATCH_BYTES = 8 * 1024 * 1024

# What a text scan doesn't cover. A person can look at a file, but not easily at commit data.
_OPAQUE = {
    "content_opaque": "some outgoing files are not plain UTF-8 text and were not fully scanned",
    "lfs_pointer": "a Git LFS pointer goes out; the file behind it was not looked at",
    "commit_opaque": "the data of an outgoing commit is not plain UTF-8 text",
}

_OID = re.compile(r"[0-9a-f]{40}")
_LFS_POINTER = b"version https://git-lfs.github.com/spec/"
_OPTIONS = (
    *("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"),
    *("-c", "core.commitGraph=false", "-c", "core.warnAmbiguousRefs=true"),
    *("-c", "core.attributesFile=/dev/null"),
)
_ENVIRONMENT = {
    "GIT_ALLOW_PROTOCOL": "",  # A list of what is allowed: empty, so nothing is.
    "GIT_NO_LAZY_FETCH": "1",
    # Names are looked up in the repository itself, where these two could turn HEAD~1 into another
    # commit.
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_GRAFT_FILE": os.devnull,
}


@dataclass(frozen=True)
class _Change:
    """One path that ``commit`` changes. ``oid`` is None if no file is there now."""

    commit: str
    path: str
    oid: str | None
    older: tuple[str, ...]
    """The file at this path in each parent that has one."""


def diff_options() -> list[str]:
    """How a change is compared, whatever git's defaults are. Also for the commands for a person."""
    renames = ["--find-renames=50%", f"-l{RENAME_LIMIT}", "--diff-algorithm=myers"]
    return [*renames, "--no-ext-diff", "--no-textconv", "--ignore-submodules=none"]


def is_oid(value: object) -> bool:
    return isinstance(value, str) and _OID.fullmatch(value) is not None


def is_branch_name(name: str, git: str = "git") -> bool:
    """Whether git accepts ``name`` as a short branch name. ``git`` is the program to run."""
    if not name or name.startswith(("-", "refs/")):
        return False
    outcome = run_git(
        ["check-ref-format", f"refs/heads/{name}"],
        prefix=(git,),
        env=scrubbed_git_environment(),
        timeout=GIT_TIMEOUT_SECONDS,
        output="bytes",
    )
    if isinstance(outcome, GitFailure):
        raise Unmeasured("git_failed", f"git did not check the branch name: {outcome.kind}")
    return outcome.returncode == 0


def _is_protected(path: str) -> bool:
    # What is in .github can change what CI may do.
    return path.startswith(".github/")


def _path(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def _fields(output: bytes) -> list[bytes]:
    """The parts of a NUL-terminated listing."""
    if output and not output.endswith(b"\0"):
        raise Unmeasured("git_failed", "git gave a listing that was cut off")
    return output.split(b"\0")[:-1]


def _text(content: bytes) -> tuple[str, str]:
    """The content as text, and the code of what a text scan leaves open, or an empty string."""
    if content.startswith(_LFS_POINTER):
        return content.decode("utf-8", "replace"), "lfs_pointer"
    try:
        return content.decode("utf-8"), "content_opaque" if b"\0" in content else ""
    except UnicodeDecodeError:
        return content.decode("utf-8", "replace"), "content_opaque"


def _matches(text: str) -> list[tuple[str, int, bytes]]:
    """Pattern, line and a digest of the matching lines, which tells equal matches."""
    return [
        (name, line, sha256(lines.encode("utf-8", "surrogatepass")).digest())
        for name, line, lines in find_secret_matches(text)
    ]


class LocalRepository:
    """The repository that holds ``directory``, for a ``with`` block. ``git`` is the program."""

    def __init__(self, directory: str, git: str = "git") -> None:
        self._directory = directory
        self._program = git
        self._scratch = tempfile.TemporaryDirectory(prefix="cao-act-")
        self._bytes_left = 0

    def __enter__(self) -> "LocalRepository":
        return self

    def __exit__(self, *_: object) -> None:
        self._scratch.cleanup()

    @cached_property
    def _borrowed(self) -> dict[str, str]:
        """The environment that reads this repository's objects from the empty git folder."""

        folder = Path(self._scratch.name)
        try:
            objects = self.lend_to(folder)
        except OSError:
            raise Unmeasured("git_failed", "a temporary git folder can't be made") from None
        return {
            "GIT_DIR": str(folder),
            "GIT_OBJECT_DIRECTORY": objects,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
        }

    def lend_to(self, folder: Path) -> str:
        """Make ``folder`` a git folder without settings, and return where the objects are here."""

        def location(name: str) -> str:
            args = ("rev-parse", "--path-format=absolute", "--git-path", name)
            return os.fsdecode(self._git(*args, here=True)[1][:-1])

        (folder / "refs").mkdir()
        (folder / "HEAD").write_text("ref: refs/heads/none\n")
        if self.shallow:
            shutil.copyfile(location("shallow"), folder / "shallow")
        return location("objects")

    def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        here: bool = False,
        options: Sequence[str] = (),
        environment: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[Any] | GitFailure:
        """Run git as ``_git`` does, with more options and environment, and return any outcome."""
        borrowed = {} if here else self._borrowed
        directory = self._directory if here else self._scratch.name
        return run_git(
            args,
            prefix=(self._program, "-C", directory, *_OPTIONS, *options),
            env=scrubbed_git_environment({**_ENVIRONMENT, **borrowed, **(environment or {})}),
            timeout=GIT_TIMEOUT_SECONDS if timeout is None else timeout,
            new_session=True,
            output="bytes",
            stdin=stdin,
            max_output=MAX_OUTPUT_BYTES,
        )

    def mark(self, oid: str) -> None:
        """Give a commit a name in the temporary folder, so that a fetch asks only for newer ones."""
        self._git("update-ref", "refs/cao/known", oid)

    def fetched(self) -> str:
        """The commit that the last fetch into ``refs/cao/fetched`` got."""
        return self._git("rev-parse", "--verify", "refs/cao/fetched")[1].decode("ascii").strip()

    def _git(
        self,
        *args: str,
        stdin: bytes | None = None,
        ok: Sequence[int] = (0,),
        here: bool = False,
    ) -> tuple[int, bytes, bytes]:
        """Run git on the borrowed objects, or ``here`` in the repository itself."""
        name = next(arg for arg in args if not arg.startswith("-"))
        outcome = self.run(args, stdin=stdin, here=here)
        if isinstance(outcome, GitFailure) and outcome.kind == "too_large":
            raise Unmeasured("scan_limit", "the change is too large to list")
        if isinstance(outcome, GitFailure):
            raise Unmeasured("git_failed", f"git {name} did not finish: {outcome.kind}")
        if outcome.returncode not in ok:
            detail = f"git {name} failed with exit code {outcome.returncode}. "
            raise Unmeasured("git_failed", detail + "Objects may be missing from this clone.")
        return outcome.returncode, outcome.stdout, outcome.stderr

    @cached_property
    def shallow(self) -> bool:
        """Whether older history is cut off here."""
        try:
            answer = self._git("rev-parse", "--is-shallow-repository", here=True)[1]
            return answer.strip() != b"false"
        except Unmeasured:
            raise Unmeasured("repository_unreadable", "git can't read a repository here") from None

    def resolve_head(self, selector: str) -> str:
        """The one commit that ``selector`` names now."""
        if not selector or selector.startswith("-") or not selector.isprintable():
            raise Unmeasured("revision_not_found", "a local revision is not a valid name")
        code, stdout, stderr = self._git(
            "rev-parse", "--verify", f"{selector}^{{commit}}", ok=(0, 128), here=True
        )
        if b"is ambiguous" in stderr:
            detail = "a local revision names more than one ref; give its full name or a commit id"
            raise Unmeasured("revision_ambiguous", detail)
        oid = stdout.decode("ascii", "replace").strip()
        if code != 0 or not is_oid(oid):
            raise Unmeasured("revision_not_found", "a local revision names no commit here")
        return oid

    def has_commit(self, oid: str) -> bool:
        return self._git("cat-file", "-e", f"{oid}^{{commit}}", ok=(0, 1, 128))[0] == 0

    def outgoing_commits(self, head: str, base: str) -> list[tuple[str, str]]:
        """The id and the first line of each commit that ``head`` has and ``base`` doesn't."""
        listed = self._git(
            *("rev-list", "--topo-order", "--no-commit-header", "--format=%H %s"), head, f"^{base}"
        )[1]
        lines = _path(listed).split("\n")[:-1]
        return [(line[:40], line[41:]) for line in lines]

    def copy_outgoing(self, head: str, base: str) -> None:
        """Copy these commits into this repository's own folder. Only for a private one: it writes.

        ``index-pack`` computes the id of every object again.
        """
        span = f"{head}\n^{base}\n".encode("ascii")
        pack = self._git("pack-objects", "--revs", "--stdout", "-q", stdin=span)[1]
        self._git("index-pack", "--stdin", stdin=pack)

    def is_ancestor(self, older: str, newer: str) -> bool | None:
        """None if a cut-off history can't show that ``older`` is not in ``newer``."""
        if self._git("merge-base", "--is-ancestor", older, newer, ok=(0, 1))[0] == 0:
            return True
        return None if self.shallow else False

    def measure_review_diff(self, base: str, head: str) -> DiffFacts:
        """Files and lines between ``head`` and the one merge base it has with ``base``."""
        found = self._git("merge-base", "--all", base, head, ok=(0, 1))[1].decode("ascii").split()
        if len(found) != 1:
            detail = f"the base and the head have {len(found)} merge bases, and one is needed"
            raise Unmeasured("merge_base_unclear", detail)
        # Attributes as committed, never as checked out. The option and not GIT_ATTR_SOURCE, because
        # a Git that is too old ignores the variable without a word, but stops at the option.
        attributes = f"--attr-source={head}"
        try:
            _, output, warnings = self._git(
                attributes,
                *("diff-tree", "-r", "-z", "--numstat", *diff_options(), found[0], head),
            )
        except Unmeasured:
            # 129 is any wrong use. Only if the option alone gives it, too, Git doesn't know it.
            if self._git(attributes, "version", ok=(0, 129))[0] == 129:
                detail = "files and lines were not counted: that needs Git 2.41 or newer"
                raise Unmeasured("git_too_old", detail) from None
            raise
        fields = iter(_fields(output))
        files, added, deleted = 0, 0, 0
        uncounted: list[str] = []
        protected: set[str] = set()
        for field in fields:
            plus, minus, name = field.split(b"\t", 2)
            # A rename has an empty name here, then its old and its new path.
            paths = [_path(name)] if name else [_path(next(fields)), _path(next(fields))]
            files += 1
            protected.update(filter(_is_protected, paths))
            if plus == b"-":
                uncounted.append(paths[-1])
            else:
                added, deleted = added + int(plus), deleted + int(minus)
        known = not uncounted
        return DiffFacts(
            files,
            added if known else None,
            deleted if known else None,
            tuple(uncounted),
            tuple(sorted(protected)),
            b"rename detection was skipped" in warnings,
        )

    def scan_outgoing_history(self, head: str, known: Sequence[str]) -> HistoryFacts:
        """Scan the commits, paths and files that ``head`` has and the ``known`` commits don't.

        A finding is what an outgoing commit adds, also if a later one removes it. Each new version
        of a file is scanned whole, and a match is left out only if the version it came from has
        the same matching lines. Without a sure earlier version, the match is a finding.
        """
        reasons: dict[str, Reason] = {}

        def incomplete(code: str, detail: str) -> None:
            reasons.setdefault(code, Reason(code, "incomplete", detail))

        self._bytes_left = MAX_TOTAL_BYTES
        span = [head, *(f"^{oid}" for oid in known)]
        listed = self._git("rev-list", "--topo-order", f"--max-count={MAX_COMMITS + 1}", *span)[1]
        commits = listed.decode("ascii").split()
        count: int | None = len(commits)
        if len(commits) > MAX_COMMITS:
            incomplete("scan_limit", f"only the newest {MAX_COMMITS} commits were scanned")
            commits, count = commits[:MAX_COMMITS], None
        changes = list(self._changes(commits[::-1]))  # The oldest commit first.
        files = dict.fromkeys(change.oid for change in changes if change.oid)

        findings: list[Finding] = []
        found: dict[str, list[tuple[str, int, bytes]]] = {}
        for oid, kind, content in self._contents([*commits, *files], incomplete):
            text, gap = _text(content)
            if gap:
                gap = "commit_opaque" if kind == "commit" else gap
                incomplete(gap, _OPAQUE[gap])
            if kind == "commit":
                names = sorted({name for name, _ in find_patterns(text)})
                findings += [Finding(name, "commit", oid) for name in names]
            else:
                found[oid] = _matches(text)

        # What a version without an outgoing commit holds was there before. That is only sure if
        # every outgoing commit was listed.
        sure = count is not None
        wanted = {old for change in changes if found.get(change.oid or "") for old in change.older}
        for oid, _, content in self._contents(sorted(wanted - found.keys()), lambda *_: None):
            found[oid] = _matches(_text(content)[0])

        before: Counter[tuple[str, bytes]] = Counter()
        made: set[str | None] = set()
        added_paths: set[str] = set()
        for change in changes:
            names = sorted({name for name, _ in find_patterns(change.path)})
            if not change.older or not sure:
                added_paths.add(change.path)
                findings += [Finding(name, "file_name", change.commit) for name in names]
            elif names and change.path not in added_paths:
                before[change.path, b""] = 1
            earlier: Counter[tuple[str, bytes]] = Counter()
            public: set[bytes] = set()
            for old in change.older:
                if sure or old in made:
                    earlier |= Counter((name, key) for name, _, key in found.get(old, ()))
                if old not in made:
                    public.update(key for _, _, key in found.get(old, ()))
            added: dict[int, str] = {}
            kept: dict[int, bytes] = {}
            # Equal lines are matched by number, not by place. A line that only moved within the file
            # was there before, so nothing new becomes public. One copy more is a finding; which of
            # the equal lines is the new one can't be told, so the last one is named.
            for name, line, key in found.get(change.oid or "", ()):
                if earlier[name, key] > 0:
                    earlier[name, key] -= 1
                    if key in public:
                        kept[line] = key
                else:
                    added.setdefault(line, name)
            for line, name in sorted(added.items()):
                findings.append(Finding(name, "file", change.commit, change.path, line))
            before |= Counter((change.path, kept[line]) for line in kept.keys() - added.keys())
            made.add(change.oid)
        protected = sorted({change.path for change in changes if _is_protected(change.path)})
        return HistoryFacts(
            count,
            tuple(protected),
            tuple(findings),
            sum(before.values()),
            tuple(reasons.values()),
        )

    def _changes(self, commits: list[str]) -> Iterator[_Change]:
        """Each path that a commit changes against its parents.

        ``-c`` lists of a merge only what differs from every parent, so merged work stays out.
        """
        if not commits:
            return
        output = self._git(
            *("diff-tree", "--stdin", "--root", "-r", "-c", "--raw", "-z"),
            *("--no-abbrev", "--no-renames", "--no-ext-diff", "--ignore-submodules=none"),
            stdin="".join(f"{oid}\n" for oid in commits).encode("ascii"),
        )[1]
        fields = iter(_fields(output))
        commit = ""
        for field in fields:
            if not field.startswith(b":"):
                commit = field.decode("ascii")
                continue
            # One colon per parent, then a mode for each parent and the new one, then the same
            # for the object ids. Only 100... and 120000 are files; 160000 is a submodule.
            parts = field.decode("ascii").lstrip(":").split(" ")
            size = len(parts) // 2
            versions = [
                oid if mode.startswith("1") and mode != "160000" else None
                for mode, oid in zip(parts[:size], parts[size:])
            ]
            older = tuple(oid for oid in versions[:-1] if oid)
            yield _Change(commit, _path(next(fields)), versions[-1], older)

    def _contents(
        self, oids: list[str], incomplete: Callable[[str, str], None]
    ) -> Iterator[tuple[str, str, bytes]]:
        """``(object id, type, content)`` of commits and files, within the size limits."""
        if not oids:
            return
        listing = self._git("cat-file", "--batch-check", stdin="\n".join(oids).encode("ascii"))[1]
        batch: list[str] = []
        batch_bytes = 0
        for line in listing.decode("ascii").splitlines():
            oid, kind, *rest = line.split(" ")
            if kind not in ("commit", "blob"):
                incomplete("objects_missing", "some outgoing content is not in this clone")
                continue
            size = int(rest[0])
            if size > MAX_OBJECT_BYTES or size > self._bytes_left:
                incomplete("scan_limit", "some outgoing content is too large to scan")
                continue
            if batch and batch_bytes + size > _BATCH_BYTES:
                yield from self._read_batch(batch)
                batch, batch_bytes = [], 0
            batch.append(oid)
            batch_bytes += size
            self._bytes_left -= size
        if batch:
            yield from self._read_batch(batch)

    def _read_batch(self, oids: list[str]) -> Iterator[tuple[str, str, bytes]]:
        output = self._git("cat-file", "--batch", stdin="\n".join(oids).encode("ascii"))[1]
        start = 0
        for _ in oids:
            end = output.index(b"\n", start)
            oid, kind, size = output[start:end].decode("ascii").split(" ")
            start = end + 1 + int(size) + 1
            yield oid, kind, output[end + 1 : start - 1]
