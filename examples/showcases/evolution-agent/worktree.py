"""Detached git worktrees for evolution candidates, kept inside one base folder."""

import os
import shutil
import signal
import stat
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

# Bound on each git call, hooks included, so a stalled hook cannot hold the lock for ever.
GIT_TIMEOUT_S = 30.0


class WorktreeError(RuntimeError):
    """A candidate path is unsafe, git failed or timed out, or a candidate changed the source repo."""


def _git(repo: Path, *args: str) -> str:
    """Run one git command in ``repo``, in a session of its own, bounded by :data:`GIT_TIMEOUT_S`.

    :param repo: folder to run git in.
    :param args: git arguments.
    :returns: the command's stdout, decoded as file names are.
    :raises WorktreeError: if git exits non-zero or times out. The whole session is
        killed afterwards in every case, so no hook that git started runs on.
    """
    with subprocess.Popen(
        ["git", "-C", str(repo), *args],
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


def _lstat(path: Path) -> os.stat_result | None:
    """Stat ``path`` without following a symlink.

    :param path: path to stat.
    :returns: its status, or ``None`` if nothing is there.
    """
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


class WorktreeManager:
    """Create and remove candidate worktrees of one source repo under one base folder.

    :param repo: a path in the source repo.
    :param base: folder for the candidate worktrees, made if missing. It must not
        overlap the source repo, so no candidate lands in its working tree.
    :raises WorktreeError: if ``repo`` is not in a git repo or ``base`` overlaps it.
    """

    # Class-wide: two managers may share a repo, and git keeps worktree metadata per repo.
    _lock = threading.RLock()

    def __init__(self, repo: Path, base: Path) -> None:
        """Find the source repo root and make the base folder; the class lists the parameters."""
        self.repo = Path(_git(Path(repo), "rev-parse", "--show-toplevel").strip()).resolve()
        self.base = Path(base).resolve()
        if self.base.is_relative_to(self.repo) or self.repo.is_relative_to(self.base):
            raise WorktreeError(f"worktree base {self.base} overlaps the source repo {self.repo}")
        self.base.mkdir(parents=True, exist_ok=True)
        self._base = os.lstat(self.base)
        # Each live checkout maps to an open descriptor of the folder that git made. It pins
        # the folder's inode, so a folder made later at the same path can never pass for it.
        self._live: dict[Path, int] = {}

    def create(self, name: str) -> Path:
        """Add a detached worktree of the source ``HEAD`` at ``base/name``; no branch is made.

        If git fails after it made the checkout, as when a hook fails or stalls, the
        checkout is removed again before the error is raised.

        :param name: new entry directly in the base folder.
        :returns: the worktree path.
        :raises WorktreeError: if the path is outside the base, the base itself, nested,
            or already exists, or if git fails.
        """
        path = (self.base / name).resolve()
        with self._lock:
            if path.parent != self.base or os.path.lexists(path):
                raise WorktreeError(f"unsafe candidate path {name!r} for base {self.base}")
            try:
                _git(self.repo, "worktree", "add", "--detach", str(path), "HEAD")
                self._live[path] = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except BaseException:
                # The path was free above, so a checkout that git lists there is this call's.
                if path in self._registered():
                    _git(self.repo, "worktree", "remove", "--force", "--force", str(path))
                raise
        return path

    def remove(self, path: Path) -> None:
        """Remove a worktree that :meth:`create` made, even if dirty, locked or damaged.

        The checkout is deleted only while the folder at ``path`` is still the one git
        made. A symlink there is dropped without being followed, a missing folder leaves
        only git metadata to clear, and any other entry is left in place. Git metadata is
        pruned afterwards in every case, and the path stays tracked until removal succeeds.

        :param path: a path that :meth:`create` returned and that is not removed yet.
        :raises WorktreeError: if this manager did not create the path, another entry took
            it, the base folder was replaced, or git fails.
        """
        with self._lock:
            if path not in self._live:
                raise WorktreeError(f"{path} is not a candidate worktree of this manager")
            try:
                self._delete(path, os.fstat(self._live[path]))
            finally:
                _git(self.repo, "worktree", "prune")
            os.close(self._live.pop(path))

    def _delete(self, path: Path, made: os.stat_result) -> None:
        """Delete the checkout at ``path`` if it is still the folder that ``made`` describes.

        :param path: path of a live checkout.
        :param made: status of the folder that git made there.
        :raises WorktreeError: if another entry took the path or the base folder changed,
            which leaves the entry in place, or if git fails.
        """
        found = _lstat(path)
        if found is not None and stat.S_ISLNK(found.st_mode):
            path.unlink()  # a symlink swapped in for the checkout: drop it, never follow it
            found = None
        if found is not None:
            base = os.lstat(self.base)
            if not (os.path.samestat(found, made) and os.path.samestat(base, self._base)):
                raise WorktreeError(f"{path} is not the checkout this manager made; left in place")
            dotgit = _lstat(path / ".git")
            if dotgit is None or not stat.S_ISREG(dotgit.st_mode):
                shutil.rmtree(path)  # verified as ours, but git refuses it without its .git file
                return
        elif path not in self._registered():
            return  # nothing on disk and no metadata: an earlier prune cleared it
        # Forced twice, so a candidate that locked its worktree cannot block cleanup.
        _git(self.repo, "worktree", "remove", "--force", "--force", str(path))

    @contextmanager
    def candidate(self, name: str) -> Iterator[Path]:
        """Yield a fresh candidate worktree and remove it on every exit path.

        A candidate shares refs and config with the source repo, so on exit this also
        checks that the source branch, ``HEAD`` and remotes are unchanged. The check
        reports a change; it does not undo it.

        :param name: worktree name, as for :meth:`create`.
        :returns: a context manager that yields the worktree path.
        :raises WorktreeError: as :meth:`create` and :meth:`remove` do, or on exit if the
            source repo changed.
        """
        before = self._source_state()
        path = self.create(name)
        try:
            yield path
        finally:
            self.remove(path)
            if self._source_state() != before:
                raise WorktreeError(f"candidate {name!r} changed the source repo HEAD or remotes")

    def _registered(self) -> set[Path]:
        """Read the worktree paths that git records for the source repo.

        :returns: the paths, the main worktree included.
        """
        records = _git(self.repo, "worktree", "list", "--porcelain", "-z").split("\0")
        return {Path(r.removeprefix("worktree ")) for r in records if r.startswith("worktree ")}

    def _source_state(self) -> tuple[str, str, str]:
        """Read what a candidate must not change in the source repo.

        :returns: the checked-out ref, the ``HEAD`` commit and the remotes.
        """
        return (
            _git(self.repo, "rev-parse", "--symbolic-full-name", "HEAD"),
            _git(self.repo, "rev-parse", "HEAD"),
            _git(self.repo, "remote", "-v"),
        )
