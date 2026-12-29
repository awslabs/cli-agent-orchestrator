"""One kernel lock per Kiro terminal that is still initializing (issue #1133).

A ``kiro_cli`` row reads ``identity_verified = false`` from its insert until the
process that created it has checked the pane's header. If that process dies in
between, the row stays false for good. A restarted server has to tell such a row
from one whose creator is still at work, and the creator can be another process:
``cao schedule run`` creates terminals in the CLI.

Mechanism
---------
The creator takes ``fcntl.flock(LOCK_EX | LOCK_NB)`` on
``$CAO_HOME_DIR/init-locks/<terminal_id>.lock`` before the row exists and holds
the descriptor until its init ends. ``flock`` for the reasons given in
``utils/server_lock.py``: the kernel drops it however the holder dies, and the
close-on-exec descriptor is not inherited by a spawned tmux server or provider.
So a held lock proves a live creator, and a lock that can be taken proves there
is none.

A missing file proves nothing (the creator may run a CAO version without this
module), so :func:`try_take` reports it apart from a free lock. For the same
reason a creator that stops without a verdict leaves its file behind. The file is
removed only under its lock, once nobody can need it: the check passed, the
runtime was reclaimed, or the row is gone.

Files are opened relative to a directory descriptor, with ``O_NOFOLLOW`` on both,
and must be regular files that this user owns.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import stat
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from cli_agent_orchestrator.constants import CAO_HOME_DIR

logger = logging.getLogger(__name__)

# Read at call time, not import time, so tests can redirect it, as
# ``server_lock.SERVER_LOCK_FILE`` is.
INIT_LOCK_DIR: Path = CAO_HOME_DIR / "init-locks"

# A create takes its lock before it writes its row, so a file without a row can
# belong to a create that is just starting. ``prune`` leaves recent files alone.
PRUNE_MIN_AGE_SECONDS = 24 * 60 * 60

_SUFFIX = ".lock"
# CAO's own ids are 8 hex characters. This accepts any plain token, and nothing
# that could name another directory: no separator, no dot.
_SAFE_TERMINAL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class InitLockState(Enum):
    """What :func:`try_take` learned about a terminal's creator."""

    TAKEN = "taken"  # the lock was free, so no creator is alive; the caller holds it now
    HELD = "held"  # a live process holds it
    MISSING = "missing"  # there is no lock file, which proves nothing
    UNKNOWN = "unknown"  # it could not be read or locked, which proves nothing


class InitLock:
    """A held init lock. ``release()`` is idempotent."""

    def __init__(self, terminal_id: str, fd: int) -> None:
        self.terminal_id = terminal_id
        self._fd: Optional[int] = fd

    def release(self, *, remove: bool = False) -> None:
        """Drop the lock. With ``remove``, unlink the file first, while it is still held."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if remove:
                _unlink(self.terminal_id)
        finally:
            os.close(fd)


_held: Dict[str, InitLock] = {}
_held_guard = threading.Lock()


def _file_name(terminal_id: str) -> str:
    if not isinstance(terminal_id, str) or not _SAFE_TERMINAL_ID.fullmatch(terminal_id):
        raise ValueError(f"not a terminal id: {terminal_id!r}")
    return terminal_id + _SUFFIX


def _open_dir() -> int:
    """Open the lock directory without following a symlink; owner-only, or raise."""
    fd = os.open(INIT_LOCK_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise PermissionError(f"{INIT_LOCK_DIR} is owned by another user")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_and_lock(terminal_id: str, *, create: bool) -> int:
    """Return a locked descriptor. ``BlockingIOError`` means another holder."""
    name = _file_name(terminal_id)
    # O_NONBLOCK: a FIFO planted at the path must not hang the open.
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    dir_fd = _open_dir()
    try:
        fd = os.open(name, flags | (os.O_CREAT if create else 0), 0o600, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise PermissionError(f"init lock {name} is not a regular file of this user")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.fstat(fd).st_nlink != 1:
            # Removed between the open and the lock: this inode guards nothing.
            raise OSError(f"init lock {name} was removed or linked while it was opened")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _unlink(terminal_id: str) -> None:
    """Best effort: a file left behind is harmless, and ``prune`` retries it."""
    try:
        dir_fd = _open_dir()
        try:
            os.unlink(_file_name(terminal_id), dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove the init lock of terminal %s: %s", terminal_id, exc)


def acquire(terminal_id: str) -> None:
    """Hold this terminal's init lock until :func:`release`, or until this process dies.

    Any ``OSError`` propagates: a create that cannot announce itself must not
    write a row that a sweep would then judge without evidence.
    """
    _file_name(terminal_id)
    INIT_LOCK_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = InitLock(terminal_id, _open_and_lock(terminal_id, create=True))
    with _held_guard:
        previous = _held.get(terminal_id)
        _held[terminal_id] = lock
    if previous is not None:
        previous.release()


def release(terminal_id: str, *, remove: bool = False) -> None:
    """Release the lock :func:`acquire` took here. A no-op when there is none.

    Pass ``remove`` only when the init reached a verdict. Otherwise the file must
    stay: it is what tells the next sweep that the creator is gone.
    """
    with _held_guard:
        lock = _held.pop(terminal_id, None)
    if lock is not None:
        lock.release(remove=remove)


def try_take(terminal_id: str) -> Tuple[InitLockState, Optional[InitLock]]:
    """Take a terminal's init lock if its creator is gone. Never blocks, creates or raises.

    The second item is the held lock for ``TAKEN`` and ``None`` otherwise.
    """
    try:
        return InitLockState.TAKEN, InitLock(terminal_id, _open_and_lock(terminal_id, create=False))
    except BlockingIOError:
        return InitLockState.HELD, None
    except FileNotFoundError:
        return InitLockState.MISSING, None
    except (OSError, ValueError) as exc:
        logger.warning("Could not check the init lock of terminal %s: %s", terminal_id, exc)
        return InitLockState.UNKNOWN, None


def discard(terminal_id: str) -> None:
    """Remove the file of a terminal whose row is gone, unless a process holds it."""
    _, lock = try_take(terminal_id)
    if lock is not None:
        lock.release(remove=True)


def prune(is_settled: Callable[[str], bool]) -> int:
    """Remove old files whose lock is free and whose terminal ``is_settled``.

    Returns how many were removed. A file that cannot be judged is kept.
    """
    try:
        dir_fd = _open_dir()
    except FileNotFoundError:
        return 0
    cutoff = time.time() - PRUNE_MIN_AGE_SECONDS
    candidates = []
    try:
        for name in os.listdir(dir_fd):
            terminal_id = name.removesuffix(_SUFFIX)
            if terminal_id == name or not _SAFE_TERMINAL_ID.fullmatch(terminal_id):
                continue
            try:
                modified = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mtime
            except OSError:
                continue
            if modified < cutoff:
                candidates.append(terminal_id)
    finally:
        os.close(dir_fd)

    removed = 0
    for terminal_id in candidates:
        _, lock = try_take(terminal_id)
        if lock is None:
            continue
        settled = False
        try:
            settled = is_settled(terminal_id)
        except Exception as exc:  # noqa: BLE001 — an unreadable row keeps its file
            logger.warning("Kept the init lock of terminal %s: %s", terminal_id, exc)
        finally:
            lock.release(remove=settled)
        removed += int(settled)
    return removed
