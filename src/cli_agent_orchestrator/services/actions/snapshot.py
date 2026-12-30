"""The private folder of one proposal: a small git folder with the commits that would go out.

It lies in CAO's home and only its owner can enter it. The outgoing commits are copied. Older history
is borrowed from the clone, so without the clone the copy can't be measured any more.

Whoever makes a folder holds a lock on it until the proposal is saved. A crash frees the lock. So a
folder without a waiting proposal that nobody has locked is left over, and :func:`sweep` removes it.
"""

import fcntl
import os
import secrets
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from cli_agent_orchestrator.services.actions.git_facts import LocalRepository
from cli_agent_orchestrator.services.actions.rules import workplace_folder


@dataclass
class Snapshot:
    id: str
    path: Path
    kept: bool = False
    """Set it once the proposal is saved. Otherwise the folder is removed."""


def snapshot_path(workplace: str, action_id: str) -> Path:
    return workplace_folder(workplace) / "actions" / action_id


def _lock(folder: Path) -> int | None:
    """An open descriptor that holds the lock, or None if someone else has it."""
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@contextmanager
def create_snapshot(clone: LocalRepository, workplace: str) -> Iterator[Snapshot]:
    """A new locked folder that borrows the objects of ``clone``."""
    action_id = secrets.token_hex(4)
    folder = snapshot_path(workplace, action_id)
    parents = (folder.parent.parent.parent, folder.parent.parent, folder.parent)
    for parent in parents:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(parent.is_symlink() for parent in parents):
        raise OSError("the folder for proposals is a link or in a linked folder")
    folder.mkdir(mode=0o700)
    snapshot, lock = Snapshot(action_id, folder), None
    try:
        lock = _lock(folder)
        if lock is None or not folder.exists():  # A sweep came between the two lines above.
            raise OSError("the folder for the proposal was removed; try again")
        git = folder / ".git"
        git.mkdir()
        borrowed = os.fsencode(clone.lend_to(git))
        if b"\n" in borrowed:
            raise OSError("the path of the clone has a line break")
        for name in ("info", "pack"):
            (git / "objects" / name).mkdir(parents=True)
        (git / "objects" / "info" / "alternates").write_bytes(borrowed + b"\n")
        yield snapshot
    finally:
        if not snapshot.kept:
            shutil.rmtree(folder, ignore_errors=True)
        if lock is not None:
            os.close(lock)


def remove(workplace: str, action_id: str) -> bool:
    """Remove the folder of a proposal that has ended. False if it is still there."""
    folder = snapshot_path(workplace, action_id)
    shutil.rmtree(folder, ignore_errors=True)
    return not folder.exists()


def sweep(is_waiting: Callable[[str], bool]) -> None:
    """Remove the folders of proposals that don't wait any more, or were never saved."""
    for folder in workplace_folder("x").parent.glob("*/actions/*"):
        if folder.parent.is_symlink() or folder.parent.parent.is_symlink():
            continue
        try:
            lock = _lock(folder)
        except OSError:  # Gone in the meantime, or not a folder of ours.
            continue
        if lock is None:
            continue
        try:
            # Asked with the lock held: its maker saves the proposal before it lets go.
            if not is_waiting(folder.name):
                shutil.rmtree(folder, ignore_errors=True)
        finally:
            os.close(lock)
