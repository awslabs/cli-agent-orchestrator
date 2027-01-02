"""The private folder of one proposal: a small git folder with the commits that would go out.

It lies in CAO's home and only its owner can enter it. The outgoing commits are copied. Older history
is borrowed from the clone, so without the clone the copy can't be measured any more, until
``cao act status ID --online`` has fetched the history of the base branch into it. While the clone is
there, that command fetches only what the saved base lacks, and the copy still needs the clone.

Whoever makes a folder holds a lock on it until the proposal is saved. Only :func:`sweep` removes
one: if nobody has locked it and no proposal waits for it. A link is never followed below CAO's home.
"""

import fcntl
import os
import re
import secrets
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from cli_agent_orchestrator.services.actions.git_facts import LocalRepository
from cli_agent_orchestrator.services.actions.rules import is_workplace, workplace_folder

_ID = re.compile(r"[0-9a-f]{8}")
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def snapshot_path(workplace: str, action_id: str) -> Path:
    return workplace_folder(workplace) / "actions" / action_id


def _open_in(folder: int, name: str) -> int:
    """The folder ``name`` in an open one. A link is an error."""
    if stat.S_ISLNK(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
        raise OSError(f"{name} in CAO's folder for proposals is a link; put a folder there")
    return os.open(name, _FOLDER, dir_fd=folder)


@contextmanager
def _opened(*names: str, make: bool = False) -> Iterator[int]:
    """The folder with these names, one in the other, in CAO's home. A link is an error."""
    home = workplace_folder("x").parent.parent
    if make:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in names:
            if make:
                with suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=folder)
            inner = _open_in(folder, name)
            os.close(folder)
            folder = inner
        yield folder
    finally:
        os.close(folder)


@contextmanager
def open_copy(workplace: str, action_id: str) -> Iterator[tuple[Path, Callable[[], None]]]:
    """Where a copy is, if there is no link on the way or in it. No sweep removes it meanwhile.

    The function that comes with it raises an error if another folder is there by now.
    """
    path = snapshot_path(workplace, action_id)
    with _opened("act", workplace, "actions", action_id) as folder:
        fcntl.flock(folder, fcntl.LOCK_SH)
        if any(inside.is_symlink() for inside in path.rglob("*")):
            raise OSError(f"something in the copy of {action_id} is a link; reject the proposal")

        def check() -> None:
            with suppress(FileNotFoundError):
                if os.path.samestat(os.fstat(folder), os.stat(path)):
                    return
            raise OSError(f"the copy of {action_id} was replaced while CAO used it; try again")

        yield path, check


def why_left(workplace: str, action_id: str) -> str | None:
    """Why the copy of an ended proposal is still there. None if it isn't."""
    try:
        with _opened("act", workplace, "actions", action_id) as folder:  # As the sweep opens it.
            names = set(os.listdir(folder))
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        return "it isn't a folder, so CAO doesn't remove it. Remove it yourself"
    except PermissionError as error:
        why = f"it can't be read ({error.strerror}), so CAO doesn't remove it"
        return f"{why}. Give your user access to this path, or remove it yourself"
    except OSError as error:
        return f"it can't be read ({error.strerror or error}); the next command tries again"
    if names - {".git"}:
        why = "CAO doesn't remove it, because something else is in the folder, too"
        return f"{why}. Move that away, or remove the folder yourself"
    return "it is in use or can't be removed; the next command tries again"


@contextmanager
def create_snapshot(
    clone: LocalRepository, workplace: str, is_used: Callable[[str], bool]
) -> Iterator[str]:
    """The id of a new locked folder that borrows the objects of ``clone``.

    No proposal has the id yet. The folder of one that waits can be gone, and isn't ours to fill.
    """
    while is_used(action_id := secrets.token_hex(4)):
        pass
    with _opened("act", workplace, "actions", make=True) as parent:
        fcntl.flock(parent, fcntl.LOCK_EX)  # So no sweep sees the folder before it is locked.
        os.mkdir(action_id, 0o700, dir_fd=parent)
        lock = os.open(action_id, _FOLDER, dir_fd=parent)
        fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        git = snapshot_path(workplace, action_id) / ".git"
        git.mkdir()
        borrowed = os.fsencode(clone.lend_to(git))
        if b"\n" in borrowed:
            raise OSError("the path of the clone has a line break")
        for name in ("info", "pack"):
            (git / "objects" / name).mkdir(parents=True)
        (git / "objects" / "info" / "alternates").write_bytes(borrowed + b"\n")
        yield action_id
    finally:
        os.close(lock)


def _is_left_over(folder: int) -> bool:
    """Whether an open folder has the form of a copy, and nobody works on it."""
    try:
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return set(os.listdir(folder)) <= {".git"}


def sweep(is_waiting: Callable[[str, str], bool]) -> None:
    """Remove the copies of proposals that don't wait any more, or were never saved."""
    skipped = (FileNotFoundError, NotADirectoryError, PermissionError)
    with suppress(FileNotFoundError), _opened("act") as act:
        for workplace in filter(is_workplace, os.listdir(act)):
            with suppress(*skipped), _opened("act", workplace, "actions") as parent:
                # What is listed was locked by its maker, or is complete.
                fcntl.flock(parent, fcntl.LOCK_EX)
                names = os.listdir(parent)
                fcntl.flock(parent, fcntl.LOCK_UN)
                for name in filter(_ID.fullmatch, names):
                    with suppress(*skipped):
                        folder = _open_in(parent, name)
                        try:
                            # Asked with the lock held: its maker saves before it lets go.
                            if _is_left_over(folder) and not is_waiting(workplace, name):
                                # Empty the folder that was checked. Another can have its name now.
                                shutil.rmtree(".", ignore_errors=True, dir_fd=folder)
                                with suppress(OSError):
                                    os.rmdir(name, dir_fd=parent)
                        finally:
                            os.close(folder)
