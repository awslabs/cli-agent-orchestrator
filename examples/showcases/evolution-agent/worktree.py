"""Detached git worktrees for evolution candidates, kept inside one base folder."""

import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class WorktreeError(RuntimeError):
    """A candidate path is unsafe, git failed, or a candidate changed the source repo."""


def _git(repo: Path, *args: str) -> str:
    """Run one git command in ``repo``.

    :param repo: folder to run git in.
    :param args: git arguments.
    :returns: the command's stdout.
    :raises WorktreeError: if git exits non-zero.
    """
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if proc.returncode:
        raise WorktreeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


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
        self._live: set[Path] = set()

    def create(self, name: str) -> Path:
        """Add a detached worktree of the source ``HEAD`` at ``base/name``; no branch is made.

        :param name: new entry directly in the base folder.
        :returns: the worktree path.
        :raises WorktreeError: if the path is outside the base, the base itself, nested,
            or already exists, or if git fails.
        """
        path = (self.base / name).resolve()
        with self._lock:
            if path.parent != self.base or os.path.lexists(path):
                raise WorktreeError(f"unsafe candidate path {name!r} for base {self.base}")
            _git(self.repo, "worktree", "add", "--detach", str(path), "HEAD")
            self._live.add(path)
        return path

    def remove(self, path: Path) -> None:
        """Remove a worktree that :meth:`create` made, even if dirty, locked or damaged.

        Git metadata is pruned afterwards in every case.

        :param path: a path that :meth:`create` returned and that is not removed yet.
        :raises WorktreeError: if this manager did not create the path, or git fails.
        """
        with self._lock:
            if path not in self._live:
                raise WorktreeError(f"{path} is not a candidate worktree of this manager")
            self._live.remove(path)
            try:
                if path.is_symlink():  # the candidate swapped its folder for a link: never follow
                    path.unlink()
                # Forced twice, so a candidate that locked its worktree cannot block cleanup.
                _git(self.repo, "worktree", "remove", "--force", "--force", str(path))
            except WorktreeError:
                if not path.is_dir():
                    raise
                shutil.rmtree(path)  # git refuses a folder whose .git file the candidate deleted
            finally:
                _git(self.repo, "worktree", "prune")

    @contextmanager
    def candidate(self, name: str) -> Iterator[Path]:
        """Yield a fresh candidate worktree and remove it on every exit path.

        A candidate shares refs and config with the source repo, so on exit this also
        checks that the source branch, ``HEAD`` and remotes are unchanged.

        :param name: worktree name, as for :meth:`create`.
        :returns: a context manager that yields the worktree path.
        :raises WorktreeError: as :meth:`create` does, or on exit if the source repo changed.
        """
        before = self._source_state()
        path = self.create(name)
        try:
            yield path
        finally:
            self.remove(path)
            if self._source_state() != before:
                raise WorktreeError(f"candidate {name!r} changed the source repo HEAD or remotes")

    def _source_state(self) -> tuple[str, str, str]:
        """Read what a candidate must not change in the source repo.

        :returns: the checked-out ref, the ``HEAD`` commit and the remotes.
        """
        return (
            _git(self.repo, "rev-parse", "--symbolic-full-name", "HEAD"),
            _git(self.repo, "rev-parse", "HEAD"),
            _git(self.repo, "remote", "-v"),
        )
