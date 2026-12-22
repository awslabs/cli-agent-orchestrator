"""Detached git worktrees for evolution candidates, kept inside one base folder."""

import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path

# Bound on each git call, so a stalled git command cannot hold the lock for ever.
GIT_TIMEOUT_S = 30.0
# Any candidate can write hooks and config into the source repo's shared .git folder. These
# keep git from running hooks, an fsmonitor, a pager or an ssh command from there.
_GIT_GUARDS = (
    "-c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.sshCommand=false -c core.pager=cat"
).split()
# The only variables git gets from the caller, so no credential reaches anything that
# candidate config might still start.
_GIT_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL")


class WorktreeError(RuntimeError):
    """A candidate path is unsafe, git failed or timed out, or a candidate changed the source repo."""


def _git(repo: Path, *args: str, extra: dict[str, str] | None = None) -> str:
    """Run one git command in ``repo``, in a session of its own, bounded by :data:`GIT_TIMEOUT_S`.

    Git runs without hooks, fsmonitor, pager, ssh command, system or global config, and
    gets only ``PATH``, ``HOME``, ``LANG`` and ``LC_ALL`` from the caller's environment.

    :param repo: folder to run git in.
    :param args: git arguments.
    :param extra: more variables for git, such as ``GIT_INDEX_FILE``.
    :returns: the command's stdout, decoded as file names are.
    :raises WorktreeError: if git exits non-zero or times out. The whole session is
        killed afterwards in every case, so nothing that git started runs on.
    """
    env = {key: os.environ[key] for key in _GIT_ENV_KEEP if key in os.environ}
    env |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
    with subprocess.Popen(
        ["git", *_GIT_GUARDS, "-C", str(repo), *args],
        env=env | (extra or {}),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=GIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise WorktreeError(
                f"git {' '.join(args)}: timed out after {GIT_TIMEOUT_S} s"
            ) from None
        finally:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    if proc.returncode:
        raise WorktreeError(f"git {' '.join(args)}: {stderr.decode(errors='replace').strip()}")
    return os.fsdecode(stdout)


def _fill(path: Path) -> str:
    """Write the files and index of a new checkout, as ``git worktree add`` would.

    Git cannot switch filter drivers off, and any candidate can plant one in the shared
    ``.git`` folder. So the files come from an empty repo that borrows the source repo's
    objects and nothing else: no config, attributes file or hook of the source repo applies,
    and git writes each file as it is stored.

    :param path: a checkout that ``git worktree add --no-checkout`` made.
    :returns: the commit that it checked out.
    :raises WorktreeError: if git fails.
    """
    where = ("rev-parse", "--path-format=absolute", "--git-path", "index", "--git-path", "objects")
    index, objects, fmt, commit = _git(path, *where, "--show-object-format", "HEAD").splitlines()
    with _empty_repo(objects, fmt) as empty:
        work = ("--git-dir", empty, "--work-tree", ".")
        _git(path, *work, "read-tree", "--reset", "-u", commit, extra={"GIT_INDEX_FILE": index})
    return commit


@contextmanager
def _empty_repo(objects: str, fmt: str) -> Iterator[str]:
    """Make an empty bare repo that borrows the source repo's objects and nothing else.

    It has no config, attributes or hooks of its own, so a git command that uses it as
    ``--git-dir`` runs nothing that a candidate planted in the shared ``.git`` folder: no
    filter, diff driver, fsmonitor or hook.

    :param objects: absolute path of the source repo's object folder.
    :param fmt: object format of the source repo, such as ``sha1``.
    :returns: a context manager that yields the repo's path and deletes the repo on exit.
    """
    with tempfile.TemporaryDirectory() as empty:
        _git(Path(empty), "init", "-q", "--bare", f"--object-format={fmt}")
        Path(empty, "objects", "info", "alternates").write_text(f"{objects}\n")
        yield empty


def _lstat(path: str | Path, dir_fd: int | None = None) -> os.stat_result | None:
    """Stat ``path`` without following a symlink.

    :param path: path to stat, relative to ``dir_fd`` if one is given.
    :param dir_fd: descriptor of an open folder, or ``None``.
    :returns: its status, or ``None`` if nothing is there.
    """
    try:
        return os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


class WorktreeManager:
    """Create and remove candidate worktrees of one source repo under one base folder.

    Git keeps each checkout locked with a reason unique to this manager. So ``git worktree
    prune`` leaves it alone, and cleanup can tell its record from a record that another
    checkout left at the same path. The manager holds the base folder open until
    :meth:`close`, so use it in a ``with`` block.

    :param repo: a path in the source repo.
    :param base: folder for the candidate worktrees, made if missing. It must not
        overlap the source repo, so no candidate lands in its working tree.
    :raises WorktreeError: if ``repo`` is not in a git repo or ``base`` overlaps it.
    """

    # Class-wide: two managers may share a repo, and git keeps worktree metadata per repo.
    _lock = threading.RLock()

    def __init__(self, repo: Path, base: Path) -> None:
        """Find the source repo root and open the base folder; the class lists the parameters."""
        self.repo = Path(_git(Path(repo), "rev-parse", "--show-toplevel").strip()).resolve()
        self.base = Path(base).resolve()
        if self.base.is_relative_to(self.repo) or self.repo.is_relative_to(self.base):
            raise WorktreeError(f"worktree base {self.base} overlaps the source repo {self.repo}")
        self.base.mkdir(parents=True, exist_ok=True)
        self._live: dict[Path, int] = {}
        self._commits: dict[Path, str] = {}  # the commit that each live checkout came from
        self._owner = f"evolution candidate {uuid.uuid4().hex}"
        # Open descriptors pin the inodes of the base folder and of each live checkout, so a
        # folder made later at one of their paths can never pass for it. Opened last, so a
        # failed start leaves nothing open.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        self._base_fd: int | None = os.open(self.base, flags)

    def __enter__(self) -> "WorktreeManager":
        """Start a ``with`` block that closes the manager at its end.

        :returns: the manager.
        """
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the manager at the end of the ``with`` block, as :meth:`close` does."""
        self.close()

    def close(self) -> None:
        """Release the base folder. Another call does nothing.

        :raises WorktreeError: if a checkout is still live. The base folder then stays
            pinned, so :meth:`remove` can still delete the checkout.
        """
        with self._lock:
            if self._live:
                raise WorktreeError(f"worktrees still live: {sorted(map(str, self._live))}")
            if self._base_fd is not None:
                os.close(self._base_fd)
                self._base_fd = None

    def head(self) -> str:
        """Name the commit that the source ``HEAD`` points at now.

        :returns: the full commit id.
        :raises WorktreeError: if git fails, as in a repo without a commit.
        """
        return _git(self.repo, "rev-parse", "--verify", "HEAD^{commit}").strip()

    def create(self, name: str, commit: str = "HEAD") -> Path:
        """Add a detached worktree of ``commit`` at ``base/name``; no branch is made.

        Git writes its files from the source repo's objects alone, so no filter driver runs,
        not even one of your own such as Git LFS. If git fails after it made the checkout, as
        when it times out, the checkout is removed again before the error is raised. Only a
        record with this manager's lock reason is removed, so a record that another checkout
        left there stays. Nothing is added, written, adopted or removed unless the base folder
        is still the one this manager made; a checkout that git made in a replacement stays
        for recovery.

        :param name: new entry directly in the base folder.
        :param commit: commit to check out, such as one that :meth:`head` named.
        :returns: the worktree path.
        :raises WorktreeError: if the manager is closed, the base folder is not the one it
            made, the path is outside the base, the base itself, nested, or already on disk or
            in git's records, or if git fails.
        """
        path = (self.base / name).resolve()
        with self._lock:
            self._check_base()
            if path.parent != self.base or os.path.lexists(path) or path in self._registered():
                raise WorktreeError(f"unsafe candidate path {name!r} for base {self.base}")
            try:
                add = ("add", "--no-checkout", "--lock", "--reason", self._owner, "--detach")
                _git(self.repo, "worktree", *add, str(path), commit)
                self._check_base()  # before git writes files at the path
                checked_out = _fill(path)
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                self._live[path] = os.open(path.name, flags, dir_fd=self._check_base())
                self._commits[path] = checked_out
            except BaseException:
                if self._owned(path):
                    self._check_base()  # raises if the base folder was replaced: keep it all
                    _git(self.repo, "worktree", "remove", "--force", "--force", str(path))
                raise
        return path

    def remove(self, path: Path) -> None:
        """Remove a worktree that :meth:`create` made, even if dirty, locked or damaged.

        Nothing is touched unless the base folder is still the one this manager made. The
        checkout is deleted only while the folder at ``path`` is still the one git made; a
        symlink there is dropped without being followed, and any other entry is left in
        place. Git's record of the checkout goes with it. Once the folder is gone, though,
        a record at that path without this manager's lock reason stays, as it may belong to
        another checkout. The path stays tracked until removal succeeds.

        :param path: a path that :meth:`create` returned and that is not removed yet.
        :raises WorktreeError: if this manager did not create the path, the base folder or
            the entry at the path is not the one it made, or git fails or still records
            the checkout afterwards.
        """
        with self._lock:
            if path not in self._live:
                raise WorktreeError(f"{path} is not a candidate worktree of this manager")
            self._delete(path, self._live[path])
            os.close(self._live.pop(path))
            del self._commits[path]

    def diff(self, path: Path, target: str) -> str:
        """Diff the target file of a live checkout against the commit that it came from.

        The diff holds ``target`` alone, and no other tracked file may differ from the commit;
        files that git does not track, such as ``__pycache__``, are left out. Git runs from an
        empty repo that borrows the source objects, as when it wrote the checkout, so nothing
        planted in the shared ``.git`` folder runs or shapes the diff. The diff is taken
        against the checkout's commit, so a commit made in the checkout hides nothing.

        :param path: a path that :meth:`create` returned and that is not removed yet.
        :param target: the file to diff, relative to the checkout; it may be new or deleted.
        :returns: the diff of the target, binary changes included, decoded as file names are;
            empty if it did not change.
        :raises WorktreeError: as :meth:`_borrowed` does, if git fails, or if a tracked file
            other than ``target`` changed.
        """
        with self._borrowed(path) as (git, commit):
            git("read-tree", commit)
            git("add", "--update")  # tracked files only, deletions included
            if os.path.lexists(path / target):
                git("add", "--", target)  # a new target, too
            changed = git("diff", "--cached", "--name-only", "-z", "--no-renames", commit)
            if others := sorted(set(changed.split("\0")) - {"", target}):
                raise WorktreeError(f"{path}: tracked files other than {target} changed: {others}")
            return git("diff", "--cached", "--binary", commit, "--", target)

    def apply(self, path: Path, patch: Path) -> None:
        """Apply a patch file that holds a :meth:`diff` to a live checkout, with git run as there.

        :param path: a path that :meth:`create` returned and that is not removed yet.
        :param patch: the patch file; a relative path is taken from the current folder.
        :raises WorktreeError: as :meth:`_borrowed` does, or if the patch does not apply, as
            one with a path outside the checkout does not.
        """
        with self._borrowed(path) as (git, _):
            git("apply", str(Path(patch).resolve()))

    @contextmanager
    def _borrowed(self, path: Path) -> Iterator[tuple[Callable[..., str], str]]:
        """Run git on a live checkout through an empty repo that borrows the source objects.

        :param path: a path that :meth:`create` returned and that is not removed yet.
        :returns: a context manager that yields a git runner for the checkout with an index
            of its own and literal pathspecs, and the commit that the checkout came from.
        :raises WorktreeError: if this manager did not create the path, or the base folder or
            the folder at the path is not the one it made.
        """
        with self._lock:
            if path not in self._live:
                raise WorktreeError(f"{path} is not a candidate worktree of this manager")
            found = _lstat(path.name, self._check_base())
            if found is None or not os.path.samestat(found, os.fstat(self._live[path])):
                raise WorktreeError(f"{path} is not the checkout this manager made")
            where = ("rev-parse", "--path-format=absolute", "--git-path", "objects")
            objects, fmt = _git(self.repo, *where, "--show-object-format").splitlines()
            with _empty_repo(objects, fmt) as empty:
                index = {"GIT_INDEX_FILE": str(Path(empty, "index"))}
                work = ("--git-dir", empty, "--work-tree", ".", "--literal-pathspecs")
                yield partial(_git, path, *work, extra=index), self._commits[path]

    def _delete(self, path: Path, fd: int) -> None:
        """Delete the checkout at ``path`` and git's record of it, as :meth:`remove` describes.

        :param path: path of a live checkout.
        :param fd: open descriptor of the folder that git made there.
        :raises WorktreeError: as :meth:`remove` does.
        """
        base, name = self._check_base(), path.name
        found = _lstat(name, base)
        if found is not None and stat.S_ISLNK(found.st_mode):
            # A symlink swapped in for the checkout: drop it, never follow it.
            os.unlink(name, dir_fd=base)
            found = None
        if found is None:
            if not self._owned(path):
                return  # the folder is gone, and a record at its path may be another checkout's
        elif not os.path.samestat(found, os.fstat(fd)):
            raise WorktreeError(f"{path} is not the checkout this manager made; left in place")
        elif (dotgit := _lstat(".git", fd)) is None or not stat.S_ISREG(dotgit.st_mode):
            shutil.rmtree(name, dir_fd=base)  # verified as ours, but git refuses it without .git
        # Forced twice, as the checkout is locked. With the folder there, git first checks that
        # its .git file points back to the record; with the folder gone, git clears the record.
        _git(self.repo, "worktree", "remove", "--force", "--force", str(path))
        if path in self._registered():
            raise WorktreeError(f"git still records {path} after removing it")

    def _check_base(self) -> int:
        """Check that the base folder path still names the folder this manager opened.

        :returns: the open descriptor of that folder.
        :raises WorktreeError: if the manager is closed, or the folder was moved, deleted or
            replaced.
        """
        if self._base_fd is None:
            raise WorktreeError("this worktree manager is closed")
        here = _lstat(self.base)
        if here is None or not os.path.samestat(here, os.fstat(self._base_fd)):
            raise WorktreeError(
                f"{self.base} is not the base folder this manager made; left in place"
            )
        return self._base_fd

    @contextmanager
    def candidate(self, name: str, commit: str = "HEAD") -> Iterator[Path]:
        """Yield a fresh candidate worktree and remove it on every exit path.

        A candidate shares refs and config with the source repo, so on exit this also
        checks that the source branch, ``HEAD`` and remotes are unchanged. The check
        reports a change; it does not undo it.

        :param name: worktree name, as for :meth:`create`.
        :param commit: commit to check out, as for :meth:`create`.
        :returns: a context manager that yields the worktree path.
        :raises WorktreeError: as :meth:`create` and :meth:`remove` do, or on exit if the
            source repo changed.
        """
        before = self._source_state()
        path = self.create(name, commit)
        try:
            yield path
        finally:
            self.remove(path)
            if self._source_state() != before:
                raise WorktreeError(f"candidate {name!r} changed the source repo HEAD or remotes")

    def _registered(self) -> dict[Path, list[str]]:
        """Read the worktrees that git records for the source repo.

        :returns: each worktree path, the main one included, with the other lines of its
            record, such as ``locked <reason>``.
        """
        records = _git(self.repo, "worktree", "list", "--porcelain", "-z").split("\0\0")
        return {
            Path(lines[0].removeprefix("worktree ")): lines[1:]
            for lines in (record.split("\0") for record in records)
            if lines[0].startswith("worktree ")
        }

    def _owned(self, path: Path) -> bool:
        """Tell whether git records ``path`` locked with this manager's reason.

        :param path: worktree path.
        :returns: ``True`` only if the record at ``path`` is provably this manager's.
        """
        return f"locked {self._owner}" in self._registered().get(path, [])

    def _source_state(self) -> tuple[str, str, str]:
        """Read what a candidate must not change in the source repo.

        :returns: the checked-out ref, the ``HEAD`` commit and the remotes.
        """
        return (
            _git(self.repo, "rev-parse", "--symbolic-full-name", "HEAD"),
            _git(self.repo, "rev-parse", "HEAD"),
            _git(self.repo, "remote", "-v"),
        )
