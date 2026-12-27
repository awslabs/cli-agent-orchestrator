"""The table of the Hermes host's shelf runtimes, one per data directory, and the one owner of each.

Hermes can load the host's modules more than once in one process: it imports the dashboard API
file under one module name and the plugin package (which serves the same calls as RPC methods)
under another. Each copy would keep its own table and start its own poller on the same data
directory. So this file is not imported as part of either copy: ``plugin_api`` loads it once per
process under one fixed name (``plugin_api.RUNTIMES_MODULE``), and every copy reads that one module:
one table, one poller and one ledger per data directory. The name is not one of the
``hermes_dashboard_plugin_cao-shelf*`` names Hermes drops and loads again when it remounts the
plugin's API (``hermes_cli/web_server_plugin_remount.py`` ``api_module_names``), so a remount keeps
the table and the locks this process holds. Hermes only: Kiro Crew's server (``http.App``) builds
its own runtime and takes no lock.

One process owns a data directory at a time (``own``): before ``runtime_for`` builds a runtime, the
process takes an exclusive, non-blocking OS lock on ``<data dir>/owner.lock`` and keeps the file
open for its whole life (a build that raises gives it up). Another process that serves a call for
that directory (a standalone ``hermes dashboard`` or ``hermes serve`` beside the gateway) cannot
take it, builds nothing, and refuses the call with ``runtime_elsewhere``. It tries again at each call, so
it serves once the owner has exited. The OS drops the lock when the owner exits, a crash too, so a
lock file left behind does not block. Within one process the lock is taken once per directory (a
second ``flock`` on another descriptor of the same file would conflict with the first). The lock
file names its owner (pid, kind, since when) for the refusal's text. Network file systems may not
honour the lock.

The host builds the runtime and decides the key; ``runtime_for`` holds the table, its lock and the
directory's lock. ``WARNED`` holds the keys of the warnings the host logs once per process (under
``RUNTIMES_LOCK``), for the same reason: every copy of the host's modules sees one set.

Fork: a child made by ``fork`` closes every lock file it inherited (its copy would keep the lock
after the owner exits) and starts with an empty table and new locks. Taking a directory's lock
(open, lock, publish in ``_OWNED``) runs under ``_OWN_LOCK``, a lock of its own, which the fork
handlers hold across the fork: so no thread is between opening a lock file and publishing it when
the process forks, and the child closes every one. The handlers never take ``RUNTIMES_LOCK``: it
is held while a host builds a runtime, and a build may fork (a thread pool, a subprocess), so the
forking thread would wait for itself, and any other fork for a whole build. A child whose
``RUNTIMES_LOCK`` was held by another thread gets a new one instead, and so does the ``localhost``
resolver's lock (``cao_shelf.cao.reset_resolver_after_fork``). The lock file is opened
``O_CLOEXEC`` too (Python's default), so a program a subprocess runs gets no copy.
"""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any, Callable, Dict, Set, TypeVar

# plugin_api put shelf-core on sys.path before it loaded this file
from cao_shelf.cao import reset_resolver_after_fork
from cao_shelf.errors import OWNER_ELSEWHERE_MESSAGE, OWNER_LOCK_FAILED_MESSAGE, ShelfError

RUNTIMES_LOCK = threading.Lock()
RUNTIMES: Dict[Path, Any] = {}
WARNED: Set[str] = set()

OWNER_FILE = "owner.lock"
# Held while a directory's lock is taken and published, and across a fork: never while a runtime
# builds. Under it: _OWNED, the open lock file of each data directory this process owns.
_OWN_LOCK = threading.Lock()
_OWNED: Dict[Path, IO[bytes]] = {}

T = TypeVar("T")
# a lock file that is a link is not followed (POSIX); no program a subprocess runs gets a copy
_POSIX_FLAGS = 0 if sys.platform == "win32" else os.O_NOFOLLOW | os.O_CLOEXEC
_FLAGS = os.O_RDWR | os.O_CREAT | _POSIX_FLAGS
# msvcrt.locking's errors when another process holds the byte
_WIN_BUSY = frozenset({errno.EACCES, errno.EDEADLK})


def _lock(fd: int) -> bool:
    """Take the exclusive lock on the open file ``fd`` without waiting; False if another has it.
    Any other failure raises its ``OSError``."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            # byte 0 only: the owner's record after it stays readable by the refused process
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in _WIN_BUSY:
                return False
            raise
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _owner_text(path: Path) -> str:
    """The refusal's text, naming the owner the lock file records when it can be read."""
    try:
        with open(path, "rb") as f:
            f.seek(1)
            record = json.loads(f.read().decode("utf-8"))
        pid = int(record["pid"])
        kind = str(record.get("kind") or "")[:40]
        since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(record["since"])))
        who = f" (pid {pid}{', ' + kind if kind else ''}, since {since})"
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        who = ""
    return OWNER_ELSEWHERE_MESSAGE.format(owner=who)


def _lock_failed(exc: OSError) -> ShelfError:
    """The refusal when the lock file cannot be opened or locked for another reason than
    another owner: it names the OS error (``ENOLCK: No locks available``)."""
    name = errno.errorcode.get(exc.errno or 0, "")
    text = exc.strerror or type(exc).__name__
    error = f"{name}: {text}" if name else text
    return ShelfError("runtime_elsewhere", OWNER_LOCK_FAILED_MESSAGE.format(error=error))


def own(data: Path, kind: str = "") -> bool:
    """Make this process the one owner of the data directory ``data``, or refuse
    (``runtime_elsewhere``) while another process owns it or the lock cannot be taken. Taken once
    per directory per process: asked again, it returns at once. ``kind`` names this process in the
    lock file (``hermes gateway``, ``hermes dashboard``). True when this call took the lock."""
    with _OWN_LOCK:
        return _own(data.resolve(), kind)


def _give_up(data: Path) -> None:
    """Give up this process's lock of ``data``: another process can own it."""
    with _OWN_LOCK:
        f = _OWNED.pop(data.resolve(), None)
        if f is not None:
            f.close()


def _own(key: Path, kind: str) -> bool:
    if key in _OWNED:
        return False
    key.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = key / OWNER_FILE
    try:
        fd = os.open(path, _FLAGS, 0o600)
    except OSError as exc:
        raise _lock_failed(exc) from None
    try:
        locked = _lock(fd)
    except OSError as exc:
        os.close(fd)
        raise _lock_failed(exc) from None
    if not locked:
        os.close(fd)
        raise ShelfError("runtime_elsewhere", _owner_text(path))
    f = _OWNED[key] = os.fdopen(fd, "r+b", buffering=0)
    record = {"pid": os.getpid(), "kind": kind, "since": time.time()}
    try:
        # byte 0 (a newline) is the one Windows locks; the record follows it
        f.write(b"\n" + json.dumps(record).encode("utf-8") + b"\n")
        f.truncate()
    except OSError:  # the record only names the owner in a refusal; the lock is what counts
        pass
    return True


def runtime_for(key: Path, build: Callable[[Path], T], kind: Callable[[], str] = str) -> T:
    """The runtime of the data directory ``key`` (resolved), built once per process by
    ``build(key)`` after this process took the directory's lock; refused (``runtime_elsewhere``),
    with nothing built, while another process owns it. ``kind()`` names this process (``own``),
    asked only when the lock is to be taken. A build that raises publishes nothing and gives up the
    lock this call took (Copilot 5065981814), so another process can own the directory; the host's
    build starts its poller last, so nothing of it runs then."""
    with RUNTIMES_LOCK:
        built = RUNTIMES.get(key)
        if built is None:
            took = own(key, kind())
            try:
                built = RUNTIMES[key] = build(key)
            except BaseException:
                if took:
                    _give_up(key)
                raise
        return built


def release_for_tests() -> None:
    """Forget every runtime and give up every directory's lock (the host stops its pollers)."""
    with RUNTIMES_LOCK, _OWN_LOCK:
        RUNTIMES.clear()
        for f in _OWNED.values():
            f.close()
        _OWNED.clear()


def _forked() -> None:
    """In a child made by ``fork``: its copies of the lock files would keep the lock after this
    process exits, and it runs none of this process's runtimes. ``_OWN_LOCK`` was held across the
    fork, so every lock file this process had opened is in ``_OWNED``. Another thread that held
    ``RUNTIMES_LOCK`` (a build) is not in the child and would never release it: new locks; the
    ``localhost`` resolver's lock too (``cao_shelf.cao``, ``loopback_numbers``)."""
    global RUNTIMES_LOCK, _OWN_LOCK
    for f in _OWNED.values():
        try:
            f.close()
        except OSError:  # pragma: no cover - closing a descriptor the child inherited
            pass
    _OWNED.clear()
    RUNTIMES.clear()
    RUNTIMES_LOCK = threading.Lock()
    _OWN_LOCK = threading.Lock()
    reset_resolver_after_fork()


def _before_fork() -> None:
    _OWN_LOCK.acquire()


def _after_fork_in_parent() -> None:
    _OWN_LOCK.release()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork, after_in_parent=_after_fork_in_parent, after_in_child=_forked
    )
