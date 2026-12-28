"""Find and stop the processes that own a CAO-managed private CLI home.

A provider that gives each terminal its own home directory (Grok's
``GROK_HOME``, Kiro's per-launch ``KIRO_HOME``) can only delete that directory
once nothing can write into it again. Killing the terminal's window is not
enough: a CLI can leave children behind (Grok's updater, Kiro's chat and MCP
processes) that keep writing for seconds after the pane is gone, and would
recreate a partial tree after the delete.

Ownership is read from each candidate process's environment, never from its
command line: the exact home path in the provider's env key is the capability
boundary, so an operator's own CLI process with another home is never touched.
A returned ``psutil.Process`` has already cached its creation time, and
``send_signal`` on that same object re-checks the PID/create-time identity
before signalling, so a PID reused between inspection and delivery is not hit.

Uncertainty is retained, not guessed: a same-user candidate whose identity or
environment cannot be read makes the caller keep the home for a later retry.
A process that is just starting a new program or ending is unreadable only for
a moment, so it is looked at again before it counts as uncertain.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Optional, Sequence, TypeVar

import psutil

logger = logging.getLogger(__name__)

# One inspection: a verified owner, ``False`` (not an owner), or ``None`` (uncertain).
Inspection = psutil.Process | Literal[False] | None

# The terminal id CAO gives every window's environment.
TERMINAL_ID_ENV = "CAO_TERMINAL_ID"

# Pauses before each new look at an uncertain process. Linux shows no executable,
# arguments or environment while a process starts a new program or ends: under 1 ms
# when measured on an idle host.
_LOOK_AGAIN_AFTER_SECONDS = (0.01, 0.04, 0.15)

_T = TypeVar("_T")


@dataclass(frozen=True)
class HomeOwners:
    """Which same-user processes may own a private home, and how to recognise them.

    ``possible_owner`` filters on the short process name before anything that
    can be protected is read. ``verified_owner``, when given, then checks the
    executable path and argv; ``None`` skips that step and trusts the name and
    the exact environment value alone.
    """

    env_key: str
    label: str
    possible_owner: Callable[[str], bool]
    verified_owner: Optional[Callable[[str, Sequence[str]], bool]] = None


def _zombie_is_gone(proc: psutil.Process, *, known: bool) -> bool:
    """Recheck a failed read without treating an unreadable status as evidence."""
    try:
        zombie = known or proc.status() == psutil.STATUS_ZOMBIE
    except psutil.ZombieProcess:
        zombie = True
    except psutil.Error:
        return False
    try:
        # On Linux another thread can start a new program between two reads. The PID then
        # lives on with one thread, so the process must still be a zombie after the count.
        return zombie and proc.num_threads() <= 1 and proc.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        # Collected meanwhile, or a zombie on macOS: there only an ended process is one,
        # and psutil has no count for it. Linux can count the threads of every zombie.
        return zombie
    except psutil.Error:
        return False


def inspect_home_process(
    pid: int, home: Path, owners: HomeOwners, *, terminal_id: Optional[str] = None
) -> Inspection:
    """Return a verified, PID-reuse-safe process whose ``owners.env_key`` is ``home``.

    With ``terminal_id``, a process whose ``CAO_TERMINAL_ID`` names another
    terminal is not an owner even when it carries ``home``: it belongs to that
    terminal's window. A process without ``CAO_TERMINAL_ID`` is judged by
    ``home`` alone.
    """

    proc: psutil.Process | None = None
    try:
        proc = psutil.Process(pid)
        # Seed psutil's pid+creation-time identity before examining the
        # process. Its send_signal() then refuses a PID reused between this
        # verification and delivery.
        proc.create_time()
        if proc.uids().effective != os.geteuid():
            return False
    except (psutil.AccessDenied, psutil.ZombieProcess) as exc:
        if proc is not None and _zombie_is_gone(proc, known=isinstance(exc, psutil.ZombieProcess)):
            return False
        # We cannot establish same-user ownership, so this can still be an
        # owner of the private home. Retain it for a later retry rather than
        # racing a live writer.
        logger.warning("Cannot inspect process %s before %s cleanup: %s", pid, owners.label, exc)
        return None
    except psutil.NoSuchProcess:
        return False
    except psutil.Error as exc:
        logger.warning("Cannot inspect process %s before %s cleanup: %s", pid, owners.label, exc)
        return None

    try:
        if not owners.possible_owner(proc.name().lower()):
            return False
        if proc.status() == psutil.STATUS_ZOMBIE:
            if _zombie_is_gone(proc, known=True):
                return False
            logger.warning(
                "Cannot rule out process %s before %s cleanup: "
                "its main thread has ended, but other threads may still run",
                pid,
                owners.label,
            )
            return None
        executable = proc.exe() if owners.verified_owner is not None else ""
        if owners.verified_owner is not None:
            cmdline = proc.cmdline()
            if not executable or not cmdline:
                logger.warning(
                    "Cannot inspect process %s before %s cleanup: "
                    "its executable or command line is empty",
                    pid,
                    owners.label,
                )
                return None
            if not owners.verified_owner(executable, cmdline):
                return False
        environ = proc.environ()
    except (psutil.AccessDenied, psutil.ZombieProcess) as exc:
        # A candidate can exit between the status and identity or environment reads.
        if _zombie_is_gone(proc, known=isinstance(exc, psutil.ZombieProcess)):
            return False
        logger.warning("Cannot inspect process %s before %s cleanup: %s", pid, owners.label, exc)
        return None
    except psutil.NoSuchProcess:
        return False
    except psutil.Error as exc:
        logger.warning("Cannot inspect process %s before %s cleanup: %s", pid, owners.label, exc)
        return None
    if not environ:
        if _zombie_is_gone(proc, known=False):
            return False
        # During exec a live process can briefly expose an empty environment;
        # that is no evidence it is not an owner.
        logger.warning(
            "Cannot inspect process %s before %s cleanup: environment is empty", pid, owners.label
        )
        return None
    if environ.get(owners.env_key) != str(home):
        return False
    if terminal_id is not None and environ.get(TERMINAL_ID_ENV, terminal_id) != terminal_id:
        return False
    return proc


def _look_until_certain(look: Callable[[], Optional[_T]]) -> Optional[_T]:
    """Repeat ``look`` while it is uncertain (``None``), for a fifth of a second at most.

    Every look judges the process anew, so this cannot rule out an owner: one that
    only started a new program is found by the next look.
    """
    result = look()
    for pause in _LOOK_AGAIN_AFTER_SECONDS:
        if result is not None:
            break
        time.sleep(pause)
        result = look()
    return result


def pids_using_home(
    home: Path,
    pid_uses_home: Callable[[int, Path], Optional[bool]],
    label: str,
) -> Optional[set[int]]:
    """Return the processes ``pid_uses_home`` says own ``home``; ``None`` when uncertain.

    This process is never a candidate: cleanup can run in the server, and a
    failed inspection must never turn into a signal to ourselves.
    """

    current_pid = os.getpid()
    pids: set[int] = set()
    try:
        process_ids = psutil.pids()
    except psutil.Error as exc:
        logger.warning(
            "Cannot enumerate processes before cleaning %s home %s: %s", label, home, exc
        )
        # A failed inspection is not evidence of an owner. Retain state for a
        # later retry.
        return None

    for pid in process_ids:
        if pid == current_pid:
            continue
        uses_home = _look_until_certain(lambda: pid_uses_home(pid, home))
        if uses_home is None:
            return None
        if uses_home:
            pids.add(pid)
    return pids


def stop_home_processes(
    home: Path,
    *,
    pids_using_home: Callable[[Path], Optional[set[int]]],
    inspect_home_process: Callable[[int, Path], Inspection],
    label: str,
    term_grace_seconds: float,
    kill_grace_seconds: float,
) -> bool:
    """SIGTERM, then SIGKILL, every owner of ``home``; True once none remains.

    Each signal goes through a fresh ``inspect_home_process``, so only a
    process that still owns the home at that moment is signalled. Any
    uncertainty, or an owner still alive after both graces, returns False: the
    caller keeps the home and its retry handle.
    """

    def stop(pids: set[int], sig: signal.Signals) -> bool:
        delivered = True
        for pid in pids:
            inspected: Inspection = _look_until_certain(lambda: inspect_home_process(pid, home))
            if inspected is None:
                delivered = False
                continue
            if inspected is False:
                continue
            try:
                inspected.send_signal(sig)
            except psutil.NoSuchProcess:
                continue
            except psutil.Error as exc:
                logger.warning("Cannot signal %s-home process %s for %s: %s", label, pid, home, exc)
                delivered = False
        return delivered

    def wait_gone(grace: float) -> Optional[bool]:
        deadline = time.monotonic() + grace
        remaining: Optional[set[int]] = set()
        while time.monotonic() < deadline:
            remaining = pids_using_home(home)
            if remaining is not None and not remaining:
                return True
            time.sleep(0.05)
        return None if remaining is None else False

    pids = pids_using_home(home)
    if pids is None:
        return False
    if not pids:
        return True
    logger.info("Stopping residual %s processes %s before cleanup of %s", label, sorted(pids), home)
    if not stop(pids, signal.SIGTERM):
        return False
    gone = wait_gone(term_grace_seconds)
    if gone is not False:
        return bool(gone)

    pids = pids_using_home(home)
    if pids is None:
        return False
    if not pids:
        return True
    logger.warning("%s-home processes did not exit after SIGTERM: %s", label, sorted(pids))
    if not stop(pids, signal.SIGKILL):
        return False
    gone = wait_gone(kill_grace_seconds)
    if gone is not False:
        return bool(gone)
    remaining = pids_using_home(home)
    logger.warning(
        "Retaining %s home %s because processes remain alive or cannot be inspected: %s",
        label,
        home,
        sorted(remaining) if remaining is not None else "unknown",
    )
    return False
