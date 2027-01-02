"""Simplified tmux client as module singleton."""

import logging
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from typing import Callable, Dict, FrozenSet, List, Optional, Tuple, TypeVar, Union

import libtmux
import psutil
from libtmux.constants import PaneDirection
from libtmux.exc import LibTmuxException, TmuxObjectDoesNotExist
from libtmux.pane import Pane
from libtmux.session import Session
from libtmux.window import Window

from cli_agent_orchestrator.backends.base import (
    TerminalCleanupOutcome,
    TerminalCleanupResult,
)
from cli_agent_orchestrator.constants import (
    BRACKETED_PASTE_INCOMPATIBLE_SHELLS,
    SESSION_PREFIX,
    TMUX_HISTORY_LIMIT,
    TMUX_HISTORY_LINES,
)
from cli_agent_orchestrator.utils import fifo_writer
from cli_agent_orchestrator.utils.forwarded_env import is_hijack_env_key
from cli_agent_orchestrator.utils.path_validation import (
    BLOCKED_SYSTEM_DIRECTORIES,
    resolve_and_validate_path,
)
from cli_agent_orchestrator.utils.terminal import validate_tmux_name

logger = logging.getLogger(__name__)

# A terminal that shares a window with siblings cannot be addressed by that
# window's name. Its name goes into a pane-scoped user option instead. A pane's
# own output cannot set one, unlike pane_title, which any TUI rewrites with an
# escape sequence — but this is NOT an authenticated identity: anything that can
# reach the tmux socket can set the mark or claim the name, and agents are not
# isolated from each other here. Treat it as a label, not a credential.
TERMINAL_MARK_OPTION = "@cao_terminal"

# The terminal's CAO terminal id, written at creation to the tmux object that
# owns the terminal: a pane-scoped option for a terminal sharing a host window,
# a window-scoped option for a terminal that IS its window. This is what makes
# teardown identity-first. TERMINAL_MARK_OPTION above carries the terminal NAME,
# which is reusable; this carries the id, which is not, so "the pane at the name
# I remember" and "the pane this terminal owns" stop being the same question.
# Same provenance caveat as the mark: an object that can reach the socket can
# set it, so it is a scope identifier, not a credential.
TERMINAL_ID_OPTION = "@cao_terminal_id"

# How a pane-mode window is re-arranged after each spawn, and the split that
# feeds it. The split direction is not separately configurable because
# ``select-layout`` overrides it — splitting sideways and then laying out
# ``even-vertical`` leaves stacked panes either way. It still has to match the
# layout's axis, because tmux refuses a split for want of room along the axis
# being split, not the one the layout settles on.
PANE_LAYOUTS: Dict[str, PaneDirection] = {
    "tiled": PaneDirection.Below,
    "even-vertical": PaneDirection.Below,
    "even-horizontal": PaneDirection.Right,
    "none": PaneDirection.Below,
}

# Leaves tmux's own split behaviour alone: each split halves the pane it came
# from, so the window fills after a handful of agents. Chosen by someone who
# arranges panes themselves, not a default.
NO_RELAYOUT = "none"

# Holds the most panes of the four, which is what a fleet needs.
DEFAULT_PANE_LAYOUT = "tiled"

# What a person reads off the window. tmux expands a user option inside a
# format, so the border can show the mark itself -- the one label an agent
# cannot overwrite, unlike pane_title, which a TUI rewrites on startup. Built
# from TERMINAL_MARK_OPTION so renaming the mark cannot leave the border
# silently reading an option nothing sets. A pane somebody split by hand has no
# mark, and falls back to its index rather than showing an empty border.
BORDER_STATUS_OPTION = "pane-border-status"
BORDER_FORMAT_OPTION = "pane-border-format"
BORDER_STATUS_TOP = "top"
BORDER_CAPTION_FORMAT = (
    " #{?" + TERMINAL_MARK_OPTION + ",#{" + TERMINAL_MARK_OPTION + "},#{pane_index}} "
)


class PaneSpawnUnavailable(RuntimeError):
    """This session cannot take another pane right now — spawn a window instead."""


_T = TypeVar("_T")


class TmuxLookupError(RuntimeError):
    """A tmux listing could not be read, so the answer is UNKNOWN — not "absent".

    libtmux >= 0.53.1 parses ``list-sessions`` / ``list-windows`` / ``list-panes``
    output with ``dict(zip(formats, values, strict=True))`` (``libtmux/neo.py``,
    ``parse_output``) against a fixed 125-name format list, stripping only ONE
    trailing empty field. Any row that yields fewer than 125 values — a
    session/window/pane that disappears mid-listing, or a trailing field this
    tmux build simply omits — raises ``ValueError('zip() argument 2 is shorter
    than argument 1')`` instead of degrading. Newer releases, 0.70.0 included,
    count the values first and raise ``LibTmuxException`` ("tmux output could not
    be parsed") for the same short row. Under load (many concurrent CAO sessions
    polling the same tmux server) that fires constantly: tmux stops expanding a
    format after 100 ms (``FORMAT_TIME_LIMIT`` in its ``format.c``) and prints
    what it has so far, with exit code 0.

    This exception exists so the failure cannot masquerade as a missing session.
    Everything else in this module signals a *genuine* absence with a plain
    ``ValueError`` (or ``None`` / ``False`` / ``[]`` for the query-style
    methods), so a caller that needs to tell "the session is really gone" from
    "we could not look" catches ``TmuxLookupError`` explicitly. It is
    deliberately NOT a subclass of ``ValueError``: an ``except ValueError``
    written for the not-found case must not swallow it.

    ``session_exists_strict`` raises it for a SECOND, unrelated cause: a
    ``list-sessions`` that tmux itself could not answer (an unreachable socket
    whose server may still be alive, a permission error, an unrecognised
    failure). Both causes mean the same thing to a caller — the answer is
    UNKNOWN — which is why they share one type. Session teardown turns it into a
    failed, re-runnable teardown with the registry left intact (#498), the
    fail-CLOSED direction.

    Treat it as transient and retryable — ``TmuxClient`` already repeats the
    read (``_LISTING_ATTEMPTS``) before raising.
    """


# ---------------------------------------------------------------------------
# stderr classification for ``session_exists_strict``.
#
# WARNING: THE WORDING BELOW IS TMUX-VERSION-DEPENDENT. The same injected
# failure does NOT produce the same message on every tmux: a socket path that is
# a regular file yields "Socket operation on non-socket" (ENOTSOCK) on tmux 3.7b
# but "no server running on <path>" (ECONNREFUSED) on tmux 3.2a. So do not grow
# these tables from one version's observed output, and do not write tests around
# a vector whose message tmux words ITSELF. The "error connecting to <path>
# (<strerror>)" messages are worded by the kernel's errno and are the portable
# ones. Wording we do not recognise raises, which is the safe direction.
# ---------------------------------------------------------------------------

# tmux got a definitive answer from the kernel ABOUT THE SOCKET PATH: the path
# resolved and nothing is listening on it (ECONNREFUSED). No server on the socket
# means no sessions on it, so this is a CONFIRMED absence. Treating it as an
# error instead would strand registry rows left by a long-dead server forever —
# ``delete_session`` would raise on every retry and never reconcile them.
_NO_SERVER_STDERR_MARKERS = ("no server running",)

# The socket path does not exist (ENOENT). On its own this is NOT an absence: a
# tmux server keeps serving its socket after the PATH has been unlinked — the
# classic cause is a tmp-cleaner / systemd-tmpfiles sweeping /tmp on a long-lived
# host, and the recovery is ``kill -USR1 <server-pid>``, which makes the server
# recreate the path. A never-created socket and an unlinked socket under a LIVE
# server produce byte-identical stderr, so no string matching can separate them;
# this marker is a confirmed absence only once ``_tmux_server_liveness`` says no
# tmux server is bound to the path.
_SOCKET_MISSING_STDERR_MARKERS = ("no such file or directory",)

# "error connecting to /tmp/tmux-1000/default (No such file or directory)".
# Greedy, anchored on the trailing "(<strerror>)", so socket paths that
# themselves contain " (" still parse.
_CONNECT_ERROR_PATH_PATTERN = re.compile(r"error connecting to (?P<path>.+) \([^()]*\)\s*$")

# Verdicts of ``_tmux_server_liveness``. UNKNOWN must be treated exactly like
# ALIVE by anything deciding whether a session can be declared gone.
_SERVER_ALIVE = "alive"
_SERVER_ABSENT = "absent"
_SERVER_UNKNOWN = "unknown"

# Which socket-table detector to prefer is a PLATFORM question, so it is read
# from a named module constant rather than from ``sys.platform`` at the call site:
# a test can then exercise another platform's ladder without mutating the real
# ``sys`` for everything else running in the process.
_HOST_PLATFORM = sys.platform

# The kernel's AF_UNIX socket table. Linux-only; absence of it is "cannot tell".
_PROC_NET_UNIX = "/proc/net/unix"

# macOS/BSD equivalent. ``-U`` selects AF_UNIX sockets only; ``-F n`` prints one
# field per line ("n<name>") so socket paths containing spaces survive, which
# column splitting would not guarantee. Deliberately NO other flags: ``-b``
# (avoid blocking kernel calls) suppresses the socket rows entirely on Linux lsof
# 4.94, and ``-n``/``-P`` only affect internet sockets, which ``-U`` excludes.
_LSOF_COMMAND = "lsof"
_LSOF_ARGUMENTS = ("-U", "-F", "n")
# lsof walks every process's descriptors, so on a busy host it is slow, and it
# can block on a hung mount. Teardown must not hang behind it: this bound is the
# whole reason the call is safe to make in that path. A timeout is "cannot tell"
# from THIS detector, so the ladder simply moves on.
_LSOF_TIMEOUT_SECONDS = 3.0
_PROCESS_LIST_TIMEOUT_SECONDS = 5.0
# Linux lsof decorates a unix socket's name with " type=STREAM" / " type=DGRAM";
# macOS lsof does not. Stripped so both platforms yield the bare bound path.
_LSOF_NAME_SUFFIX_PATTERN = re.compile(r"\s+type=\S+\s*$")


def _connect_error_socket_path(stderr_lines: List[str]) -> Optional[str]:
    """The socket path out of tmux's own "error connecting to ..." message.

    Taken from tmux rather than re-derived from libtmux/``TMUX_TMPDIR``, so the
    path we probe is exactly the one tmux failed to reach. ``None`` when no line
    has that shape — the caller must then fail CLOSED, since a "no such file or
    directory" from somewhere other than the connect (a missing config file, say)
    says nothing about the server.
    """
    for line in stderr_lines:
        match = _CONNECT_ERROR_PATH_PATTERN.search(line.strip())
        if match:
            return match.group("path")
    return None


def _bound_unix_socket_paths_via_proc() -> Optional[FrozenSet[str]]:
    """Bound AF_UNIX socket paths from the kernel's own table (Linux).

    Returns ``None`` when the table cannot be read — which is the NORMAL case off
    Linux, where ``/proc/net/unix`` simply does not exist. ``None`` means "this
    detector cannot tell", never "nothing is bound"; see
    ``_bound_unix_socket_paths`` for how the ladder handles that.
    """
    try:
        with open(_PROC_NET_UNIX, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return None

    paths = set()
    # Columns: Num RefCount Protocol Flags Type St Inode Path. The path is the
    # last column and is optional (unnamed sockets have none); maxsplit keeps
    # paths containing spaces intact. Line 0 is the header.
    for line in lines[1:]:
        columns = line.rstrip("\n").split(None, 7)
        if len(columns) == 8 and columns[7]:
            paths.add(columns[7])
    return frozenset(paths)


def _bound_unix_socket_paths_via_lsof() -> Optional[FrozenSet[str]]:
    """Bound AF_UNIX socket paths from ``lsof -U`` (macOS/BSD, and Linux backup).

    ``None`` when lsof is missing, times out, or produces nothing parsable — all
    "cannot tell", never "nothing is bound". In particular an EMPTY parse is
    reported as ``None`` rather than as an empty set: a host with no named unix
    socket anywhere is implausible, so an empty listing much more likely means
    lsof failed, and reading it as "nothing is bound" would fail OPEN.

    Like ``/proc/net/unix``, lsof keeps reporting the path after it has been
    unlinked, because the report comes from the process's open descriptor rather
    than from the filesystem. Verified on macOS by the reviewer of fixup 5 (lsof
    still named an unlinked private tmux socket) and re-verified here on Linux
    lsof 4.94.

    Nonzero exit is NOT treated as failure on its own: lsof routinely exits 1
    after warning about processes it could not fully inspect while still printing
    a complete-enough listing. The parse result is what decides.
    """
    try:
        result = subprocess.run(
            [_LSOF_COMMAND, *_LSOF_ARGUMENTS],
            capture_output=True,
            text=True,
            timeout=_LSOF_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        # FileNotFoundError (no lsof) and TimeoutExpired both land here.
        return None

    paths = set()
    for line in result.stdout.splitlines():
        # "-F n" emits one field per line, tagged by its first character: "p"
        # for the pid set, "n" for a name. Anything else is not a name.
        if not line.startswith("n"):
            continue
        name = line[1:]
        # Both forms, because the " type=STREAM" decoration is indistinguishable
        # from a socket path that genuinely ends that way. Keeping the undecorated
        # name as well means such a path still matches; the extra string can only
        # ever produce a spurious ALIVE, which is the fail-CLOSED direction.
        for candidate in (name, _LSOF_NAME_SUFFIX_PATTERN.sub("", name)):
            # Unnamed sockets render as "type=STREAM" alone, and lsof uses
            # "->0x..." / "socket" placeholders; only absolute paths are usable.
            if candidate.startswith("/"):
                paths.add(candidate)
    return frozenset(paths) or None


# The socket-table detectors, in the order they should be tried, per platform.
# Split out as a named seam so the non-Linux ladder is exercisable from a Linux
# test (and vice versa) instead of only on the platform that selects it.
def _socket_table_detectors(
    platform_name: Optional[str] = None,
) -> Tuple[Callable[[], Optional[FrozenSet[str]]], ...]:
    """Which socket-table detectors to try, most authoritative first.

    Linux prefers ``/proc/net/unix``: exact, pid-free and free of a subprocess.
    Everywhere else that file does not exist, so lsof leads — the alternative
    (fixup 5's behaviour) was that the whole tier reported "cannot tell" on every
    non-Linux host, which combined with fail-closed made ``session_exists_strict``
    raise unconditionally there and blocked teardown permanently.

    lsof is kept as a Linux backup too, for the case where ``/proc`` is not
    mounted in the namespace CAO runs in.
    """
    if platform_name is None:
        platform_name = _HOST_PLATFORM
    if platform_name.startswith("linux"):
        return (_bound_unix_socket_paths_via_proc, _bound_unix_socket_paths_via_lsof)
    return (_bound_unix_socket_paths_via_lsof,)


def _bound_unix_socket_paths() -> Optional[FrozenSet[str]]:
    """Every filesystem path an AF_UNIX socket is currently bound to.

    Returns ``None`` only when NO detector on this platform could answer.
    Callers MUST treat ``None`` as "cannot tell", never as "nothing is bound".

    This is the one piece of evidence that survives the failure
    ``session_exists_strict`` has to detect: the bound path stays visible after
    that path has been UNLINKED, and disappears when the owning process dies.
    tmux itself cannot tell us — its only channel to the server is the path that
    is gone.
    """
    for detector in _socket_table_detectors():
        paths = detector()
        if paths is not None:
            return paths
    return None


def _tmux_process_command_lines() -> Optional[List[str]]:
    """Command lines of running processes that mention tmux, via ``ps``.

    Last resort, for hosts where no socket table can be read at all (no
    ``/proc/net/unix`` AND no usable ``lsof``). Returns ``None`` if the
    process table cannot be listed at all. Deliberately coarse: it can prove
    "there is no tmux process anywhere" and it can prove "a tmux process names
    this socket path", but on a server started without an explicit ``-S``/``-L``
    the socket path does not appear in the argv at all, so a match failure is
    ambiguous rather than negative — see ``_tmux_server_liveness``.
    """
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=_PROCESS_LIST_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if "tmux" in line]


def _socket_path_aliases(socket_path: str) -> FrozenSet[str]:
    """``socket_path`` plus its fully resolved form.

    tmux reports the path it tried to connect to; a socket table may report the
    same socket under a resolved path instead (on macOS ``/tmp`` is a symlink to
    ``/private/tmp``). Comparing both forms can only ever turn a missed match into
    a match, i.e. ABSENT into ALIVE, which is the fail-CLOSED direction.
    """
    aliases = {socket_path}
    try:
        aliases.add(os.path.realpath(socket_path))
    except OSError:
        pass
    return frozenset(aliases)


def _tmux_server_liveness(socket_path: str) -> str:
    """Is a tmux server serving ``socket_path``, even if the path is unlinked?

    Returns ``_SERVER_ALIVE``, ``_SERVER_ABSENT`` (demonstrably none) or
    ``_SERVER_UNKNOWN``. Only ``_SERVER_ABSENT`` licenses concluding that a
    session is gone; the other two must fail CLOSED.

    The ladder, in order:

    1. **The socket table**, via ``_bound_unix_socket_paths`` — per platform,
       ``/proc/net/unix`` on Linux and ``lsof -U`` on macOS/BSD (see
       ``_socket_table_detectors``). Authoritative in BOTH directions: a live tmux
       server necessarily holds a bound AF_UNIX socket at its path, so
       path-not-listed is real evidence of absence, and the entry survives the
       path being unlinked. Verified on Linux 6.1 / tmux 3.2a for both detectors:
       listed while alive, still listed after the socket file is unlinked,
       unlisted the moment the server dies (also after a normal ``kill-server``,
       which leaves the socket FILE behind).
    2. **The process table** (``ps``), only if no socket-table detector could
       answer at all. Coarse by nature, so it answers ABSENT only when there is no
       tmux process anywhere, ALIVE when some tmux process names this exact path,
       and UNKNOWN for a tmux process it cannot attribute to the path — a server
       started without an explicit ``-S``/``-L`` (i.e. every real CAO server) does
       not carry its socket path in argv, so a match failure here is ambiguous,
       never negative.

    UNKNOWN when nothing in the ladder can be consulted. That case fails closed
    and must stay RARE: fixup 5 made it universal off Linux, which blocked
    teardown permanently there.
    """
    candidates = _socket_path_aliases(socket_path)

    bound_paths = _bound_unix_socket_paths()
    if bound_paths is not None:
        return _SERVER_ALIVE if candidates & bound_paths else _SERVER_ABSENT

    command_lines = _tmux_process_command_lines()
    if command_lines is None:
        return _SERVER_UNKNOWN
    if not command_lines:
        return _SERVER_ABSENT
    if any(candidate in command_line for command_line in command_lines for candidate in candidates):
        return _SERVER_ALIVE
    return _SERVER_UNKNOWN


# ── Browser terminal views ───────────────────────────────────────────────
#
# A tmux session has ONE current window, shared by every client attached to it.
# A browser terminal that ran ``attach-session -t <session>:<window>`` therefore
# switched the window for every other client on that session: two web panes on
# agents of the same session showed the same window, and an operator attached
# from a real terminal had their view flipped too.
#
# Each browser terminal instead gets its own throwaway "view" session holding
# only the agent's window, linked (not moved) with ``link-window``. Properties:
#   * independent: each view has its own current window, so panes never follow
#     each other and the agent's own session is not touched;
#   * self-closing: when the agent's window is killed it is unlinked from every
#     session, the view is left empty and tmux destroys it, so the browser sees
#     the connection close instead of being dropped onto some other agent;
#   * self-cleaning: ``destroy-unattached`` removes the view once its single
#     client (the WebSocket's PTY) goes away.
# Views are named WEB_VIEW_PREFIX + random hex, which does not start with
# SESSION_PREFIX, so session listings never report them as CAO sessions. They
# carry WEB_VIEW_OWNER_OPTION = the agent session's name, which is how
# ``kill_session`` finds and removes them first (a window still linked into a
# view would otherwise outlive its session).
WEB_VIEW_PREFIX = "caoweb-"
WEB_VIEW_OWNER_OPTION = "@cao_web_view_of"
_WEB_VIEW_PLACEHOLDER = "_cao_view_placeholder"


def is_web_view_session(name: Optional[str]) -> bool:
    return bool(name) and name.startswith(WEB_VIEW_PREFIX)  # type: ignore[union-attr]


def web_view_attach_argv(
    session_name: str,
    source_window: str,
    view_name: Optional[str] = None,
) -> List[str]:
    """tmux argv that attaches a fresh view session showing ``source_window``.

    ``source_window`` is a tmux window target (``session:window`` or ``@id``).
    A new session needs an initial window; a short-lived placeholder is created,
    replaced by the linked window, and killed before anything attaches. Bare
    ``;`` arguments separate tmux commands within the one invocation. If the
    link fails, tmux stops the sequence before attaching and the placeholder
    session exits with its ``sleep``.

    A view is a new session, so it starts from tmux's *global* options, not the
    agent session's. Two of those matter here and are set on the view itself:
      * ``mouse on``: what ``create_session`` sets on agent sessions (#546).
        Without it xterm.js turns wheel ticks into Up/Down keys, which walk the
        agent's prompt history or move a permission menu's selection.
      * ``detach-on-destroy on``: when the view is destroyed (its window was
        killed) the client exits instead of switching to another session, so
        "self-closing" holds whatever the operator's tmux.conf says.

    Pane spawn mode needs no pane selection here: the window holds every pane
    and tmux keeps one active pane per window, not per client, so the WebSocket
    handler selects the terminal's pane itself (see ``web_view_attach_plan``).
    Keeping the chain free of a pane target also means a pane that vanishes
    mid-attach cannot stop the chain after the view exists, which would have
    left the view behind without ``destroy-unattached``.
    """
    view = view_name or f"{WEB_VIEW_PREFIX}{uuid.uuid4().hex[:12]}"
    return [
        "tmux",
        "-u",
        "new-session",
        "-d",
        "-s",
        view,
        "-n",
        _WEB_VIEW_PLACEHOLDER,
        "sleep 60",
        ";",
        "set-option",
        "-t",
        view,
        WEB_VIEW_OWNER_OPTION,
        session_name,
        ";",
        "set-option",
        "-t",
        view,
        "mouse",
        "on",
        ";",
        "set-option",
        "-t",
        view,
        "detach-on-destroy",
        "on",
        ";",
        "link-window",
        "-s",
        source_window,
        "-t",
        f"{view}:",
        ";",
        "kill-window",
        "-t",
        f"{view}:{_WEB_VIEW_PLACEHOLDER}",
        ";",
        "attach-session",
        "-t",
        view,
        ";",
        # Only once attached: set on an unattached session it destroys it at once.
        "set-option",
        "-t",
        view,
        "destroy-unattached",
        "on",
    ]


def web_view_owner(
    name: Optional[str], read_owner: Callable[[str], Optional[str]]
) -> Optional[str]:
    """The agent session a session name stands for, seen from inside its pane.

    Inside an agent's pane, ``tmux display-message -p '#S'`` names the most
    recently active session holding the pane's window. While a browser view
    of that window is attached, that is the ``caoweb-*`` view, not the agent's
    session. Views carry their owner in WEB_VIEW_OWNER_OPTION; ``read_owner``
    reads it. Any other name is returned unchanged.
    """
    if not is_web_view_session(name):
        return name
    owner = read_owner(name)  # type: ignore[arg-type]
    return owner or None


def _require_cao_session_name(session_name: str, action: str) -> None:
    """Refuse a destructive tmux action on a session CAO did not create.

    CAO shares the operator's default tmux server, so a name reaching a kill
    here could be a personal session. Every session CAO creates starts with
    ``SESSION_PREFIX`` (``terminal_service.create_terminal`` prepends it), so
    the prefix is the ownership test. Raised as ``ValueError`` rather than
    returned as ``False``: callers read False as "not confirmed gone" and go
    on to re-check liveness, which would turn a refused kill into a confusing
    "session still alive" failure.
    """
    if not session_name.startswith(SESSION_PREFIX):
        raise ValueError(
            f"refusing to {action} tmux session {session_name!r}: CAO only acts on "
            f"sessions it created, and those start with {SESSION_PREFIX!r}"
        )


def _foreground_process_group(pid: int) -> Optional[int]:
    """Return the foreground process group of the controlling tty of ``pid``, or None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat_file:
            # After "pid (comm)": state ppid pgrp session tty_nr tpgid ...
            fields = stat_file.read().rsplit(b")", 1)[1].split()
        return int(fields[5])
    except (OSError, IndexError, ValueError):
        pass  # no procfs (macOS): ask ps
    try:
        result = subprocess.run(
            ["ps", "-o", "tpgid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return int(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _command_inside_pty_proxy(pane_pid: int) -> Optional[str]:
    """Return the name of the program that runs inside a PTY proxy, or None.

    A PTY proxy starts the real shell in a new session, on the inner tty. So
    the pane process is a proxy when one of its children is a shell in another
    session than the pane process. The program in the foreground of the inner
    tty is the answer, or the shell itself at its prompt. A background child of
    the shell (a prompt helper such as gitstatusd) is not.

    The session, not ``psutil.Process.terminal()``, identifies the inner tty:
    psutil reads the tty names once per process, so a cao-server that is
    already running does not see the tty of a pane that it opens later.

    Returns None when the pane process is not a proxy, or when the process
    table cannot be read. The caller then keeps the name that tmux reported.
    """
    try:
        session = os.getsid(pane_pid)
        descendants = psutil.Process(pane_pid).children(recursive=True)
    except (psutil.Error, OSError):
        return None

    by_parent: Dict[int, List[psutil.Process]] = {}
    for process in descendants:
        try:
            by_parent.setdefault(process.ppid(), []).append(process)
        except psutil.Error:
            continue  # exited during the scan

    def started(process: psutil.Process) -> float:
        try:
            return process.create_time()
        except psutil.Error:
            return 0.0

    shells = []
    for child in by_parent.get(pane_pid, []):
        try:
            if (
                os.getsid(child.pid) != session
                and child.name() in BRACKETED_PASTE_INCOMPATIBLE_SHELLS
            ):
                shells.append(child)
        except (psutil.Error, OSError):
            continue
    if not shells:
        return None
    shell = max(shells, key=started)

    try:
        shell_session = os.getsid(shell.pid)
        shell_name = shell.name()
    except (psutil.Error, OSError):
        return None
    jobs = []
    for child in by_parent.get(shell.pid, []):
        try:
            if os.getsid(child.pid) == shell_session:
                jobs.append((child, os.getpgid(child.pid)))
        except (psutil.Error, OSError):
            continue

    foreground = _foreground_process_group(shell.pid)
    if foreground is not None and foreground > 0:
        try:
            if foreground == os.getpgid(shell.pid):
                return shell_name
        except OSError:
            return None
        for child, group in jobs:
            if group == foreground:
                try:
                    return child.name()
                except psutil.Error:
                    return None
    # The foreground group is unknown: the newest job, or the shell at its prompt.
    if not jobs:
        return shell_name
    try:
        return max((child for child, _group in jobs), key=started).name()
    except psutil.Error:
        return None


class TmuxClient:
    """Simplified tmux client for basic operations."""

    # How long ``kill_session`` waits for tmux to actually reap the session
    # before giving up and reporting the kill unconfirmed. tmux's own reaping is
    # asynchronous with respect to ``kill-session`` returning, so a bound is
    # needed; 2s covers the observed lag with margin without stalling a teardown.
    _KILL_SESSION_VERIFY_TIMEOUT_SECONDS = 2.0
    _KILL_SESSION_VERIFY_INTERVAL_SECONDS = 0.2

    def __init__(self, pane_mode: bool = False) -> None:
        self.server = libtmux.Server()
        # Only pane mode has to ask tmux where a terminal is. Window mode keeps
        # building its targets from its arguments, as it always did.
        self.pane_mode = pane_mode

    # Pause before retrying a failed exit-empty set, long enough for a server
    # that was killed a moment earlier to finish exiting and drop its socket.
    _EXIT_EMPTY_RETRY_DELAY_S = 0.05

    def _set_server_exit_empty_off(self) -> None:
        """Keep the tmux server alive across a transient zero-session moment.

        By default tmux terminates its whole server process the instant the last
        session closes (``exit-empty on``). During a mass teardown — many sessions
        ending near-simultaneously — that races CAO creating the next session
        against the server vanishing: a momentary "no sessions" window tears the
        entire server down, taking every other session's panes with it at once
        (harness-control#845, the whole-server-death incident). ``exit-empty off``
        keeps the server up through an empty moment.

        This is the backend belt (HOME-independent, applies to whatever uid runs
        cao-server); a HOME ``.tmux.conf`` set is the ops-side complement. Set on
        every session-create rather than cached on the client: it is a cheap,
        idempotent server option, and setting it each time means it survives even
        if the tmux server is ever externally killed and recreated.

        ``server.cmd`` does NOT start a server for an arbitrary command — only
        commands like ``new-session`` that create something do. On a clean
        socket, ``set-option`` alone shells out to a tmux client that finds no
        server, prints ``error connecting ...`` to stderr and returns status 1;
        libtmux's ``tmux_cmd`` (0.51.x) captures that as a normal
        :class:`libtmux.common.tmux_cmd` result rather than raising, so a bare
        ``try/except`` around it never observes the failure. The option is then
        never actually in force until *something else* starts the server —
        typically the next ``new_session()`` call, which starts a fresh server
        with the tmux-default ``exit-empty on``. That gap was reported and
        reproduced against this exact code path (PR review, harness-control#845
        follow-up): after the very first ``create_session()`` on a clean
        socket, ``show-options -s exit-empty`` still read ``on``.

        Two single ``server.cmd()`` calls (``start-server`` then
        ``set-option``) do not close the gap either: with no sessions yet,
        the server tmux just started evaluates ``exit-empty on`` and exits
        again before the second, separate client process connects. The fix is
        to start the server and set the option in the SAME tmux invocation —
        ``start-server ; set-option ...`` — so the option is applied before
        tmux's own empty-check can tear the just-started server back down.
        ``;`` is passed as a literal argv token (no shell involved — libtmux's
        ``tmux_cmd`` calls ``subprocess.Popen`` with the argument list
        directly), which is exactly how tmux's own command-chaining syntax is
        meant to be invoked from code. This is idempotent against an
        already-running server (with or without existing sessions): tmux
        treats ``start-server`` there as a no-op and simply applies the
        ``set-option``.

        A nonzero result is retried once after a short pause. ``tmux
        kill-server`` returns before the old server process has exited, so a
        create right after an external kill can connect to that dying server,
        which drops the connection and exits: tmux prints ``server exited
        unexpectedly``, the option lands nowhere, and the ``new_session`` that
        follows starts a fresh server with the default ``exit-empty on``. By
        the retry the old socket is gone, so ``start-server`` starts the new
        server and sets the option in the same invocation.

        Best-effort: a failure here must never block a session launch. Because
        libtmux does not raise for this failure mode, the result's own
        ``returncode`` is checked explicitly rather than relying on a caught
        exception.
        """
        try:
            result = self.server.cmd("start-server", ";", "set-option", "-s", "exit-empty", "off")
            if result.returncode != 0:
                time.sleep(self._EXIT_EMPTY_RETRY_DELAY_S)
                result = self.server.cmd(
                    "start-server", ";", "set-option", "-s", "exit-empty", "off"
                )
        except Exception:
            logger.warning("failed to set tmux server option 'exit-empty off'", exc_info=True)
            return

        if result.returncode != 0:
            logger.warning(
                "failed to set tmux server option 'exit-empty off': %s",
                "; ".join(result.stderr) or f"tmux exited {result.returncode}",
            )

    def _read_server_history_limit(self) -> Optional[int]:
        """Read the shared server's current global ``history-limit``.

        ``start-server ; show-options`` in ONE invocation, for the reason
        :meth:`_set_server_exit_empty_off` documents: on a clean socket a bare
        ``show-options`` finds no server and fails, and the caller could not
        tell "nothing to preserve" from "could not tell". Starting the server
        first also sources the operator's ``.tmux.conf``, so a ``history-limit
        100000`` set there is read as the live value and preserved, instead of
        being overwritten by the ``set-option`` that follows ``start-server``.

        Returns ``None`` only when the read genuinely failed (nonzero exit, or
        output that is not ``history-limit <int>``). The caller then leaves
        the option alone: a failed read is not a licence to overwrite whatever
        a live server has.
        """
        try:
            result = self.server.cmd("start-server", ";", "show-options", "-g", "history-limit")
        except Exception:
            logger.warning("failed to read tmux option 'history-limit'", exc_info=True)
            return None
        if result.returncode != 0:
            logger.warning(
                "failed to read tmux option 'history-limit': %s",
                "; ".join(result.stderr) or f"tmux exited {result.returncode}",
            )
            return None
        for line in result.stdout or []:
            parts = line.split()
            if len(parts) == 2 and parts[0] == "history-limit":
                try:
                    return int(parts[1])
                except ValueError:
                    break
        logger.warning("unparseable tmux 'history-limit' output: %r", result.stdout)
        return None

    def _set_server_history_limit(self) -> None:
        """Raise the shared tmux server's global ``history-limit`` to CAO's floor.

        CAO does not run its own tmux server -- :meth:`__init__` opens a plain
        ``libtmux.Server()``, i.e. the operator's default shared server (see
        the module-level note on ``kill_session``) -- so this is a FLOOR: a
        value already at or above ``TMUX_HISTORY_LIMIT`` is left untouched,
        and a lower one (tmux's 2000 default, or an operator's own lower
        setting) IS raised. The option is global, so the operator's own new
        windows and sessions on that server get the floor too; panes that
        already exist keep the scrollback they have. An operator who wants a
        smaller floor sets ``CAO_TMUX_HISTORY_LIMIT`` (0 disables the raise);
        ``docs/tmux.md`` has the cost (about 38 MB of tmux memory for a pane
        that fills 50000 lines of 100 characters, allocated lazily as output
        arrives). If the current value cannot be read, nothing is set: a
        failed read on a live server must not become an overwrite.

        Why a floor at all: tmux keeps 2000 scrollback lines per pane by
        default -- shallower than the deepest rung of ``get_output``'s
        extraction escalation (5000 lines). Measured on tmux 3.2a against a
        pane that had printed 3000 lines: ``-S -1000`` returned 1023 lines,
        while BOTH ``-S -5000`` and ``-S -`` returned 2004, and the first
        ~1000 lines were simply gone. So on a default server the top of the
        ladder cannot reach further than the middle of it, and a long reply
        plus the full-screen redraw burst a TUI emits at the end of a turn can
        push the response marker out of scrollback -- the supervisor then gets
        a truncated reply or nothing, and the worker's pane is torn down right
        after (#728).

        Set before ``new_session``, and again from :meth:`create_window` and
        :meth:`create_pane`: the session those run against may never have had
        the floor raised (created before this fix, or by a different process),
        and whether an existing pane picks up a raised global at all depends
        on the tmux version: from 3.7 it does, for output that arrives
        afterwards ("When history-limit is changed, apply to existing panes",
        tmux CHANGES, issue 4705; measured on 3.4 and 3.8); before 3.7 it keeps
        the limit it was created with. Either way, lines a pane has already
        discarded at 2000 do not come back, so the raise has to be in place
        before the pane produces output -- that is, before it is created.

        Same ``start-server ; set-option`` single-invocation idiom as
        :meth:`_set_server_exit_empty_off`, and for the same reason: on a clean
        socket a bare ``set-option`` finds no server and lands nowhere. Kept as
        a separate invocation from that one so neither option's failure can
        swallow the other's. Retried once on a nonzero result for the same
        reason documented there (a create right after an external
        ``kill-server`` can reach the dying old server). Best-effort: a
        shallower scrollback degrades extraction, it does not prevent a
        launch.
        """
        current = self._read_server_history_limit()
        if current is None:
            # Already logged by the read. Leave a live server's value alone.
            return
        if current >= TMUX_HISTORY_LIMIT:
            return

        try:
            result = self.server.cmd(
                "start-server", ";", "set-option", "-g", "history-limit", str(TMUX_HISTORY_LIMIT)
            )
            if result.returncode != 0:
                time.sleep(self._EXIT_EMPTY_RETRY_DELAY_S)
                result = self.server.cmd(
                    "start-server",
                    ";",
                    "set-option",
                    "-g",
                    "history-limit",
                    str(TMUX_HISTORY_LIMIT),
                )
        except Exception:
            logger.warning("failed to set tmux option 'history-limit'", exc_info=True)
            return

        if result.returncode != 0:
            logger.warning(
                "failed to set tmux option 'history-limit %d': %s",
                TMUX_HISTORY_LIMIT,
                "; ".join(result.stderr) or f"tmux exited {result.returncode}",
            )

    # ── libtmux listing boundary ─────────────────────────────────────────
    #
    # Every read that makes libtmux shell out to `list-sessions` /
    # `list-windows` / `list-panes` goes through _read_listing() below, so a
    # transient parse failure (see TmuxLookupError) becomes a distinct,
    # retryable, non-fatal condition instead of a raw ValueError that reads
    # like "not found" one layer up.

    # Reads in total. tmux cuts a few percent of the rows short on a busy
    # machine, so one retry still fails often enough to break a long run.
    _LISTING_ATTEMPTS = 4

    # Short pause before each retry so the stall or mid-listing race (a pane or
    # session vanishing between tmux's enumeration and its output) has settled.
    # Deliberately tiny: get_history() is called from the FIFO pipe-liveness
    # watchdog loop, which must not be stalled by a slow retry.
    _LISTING_RETRY_DELAY_S = 0.05

    @staticmethod
    def _is_parse_failure(error: Exception) -> bool:
        """Whether libtmux raised ``error`` because it could not parse a row.

        Older libtmux raises the ``ValueError`` of a strict ``zip``; 0.70.0
        raises a plain ``LibTmuxException``, the type it also uses for every
        error tmux itself reports, so only the message tells the two apart.
        ``test_tmux_lookup_error.py`` pins that message against the installed
        libtmux.
        """
        return isinstance(error, ValueError) or (
            isinstance(error, LibTmuxException) and "could not be parsed" in str(error)
        )

    @classmethod
    def _read_listing(cls, description: str, read: Callable[[], _T]) -> _T:
        """Run one libtmux listing read, repeating it on a parse failure.

        ``read`` must contain nothing but libtmux attribute access / query
        calls, and may raise ``ValueError`` itself for a listing it can tell is
        incomplete. That invariant is what lets us classify *any* ``ValueError``
        escaping it as an unreadable listing rather than matching on
        CPython's ``zip()`` message text (which is not part of any contract).
        Callers therefore raise their own "not found" ``ValueError``s outside
        the callable, never inside it.

        Args:
            description: What was being read, for the log/error message.
            read: The libtmux read to perform.

        Returns:
            Whatever ``read`` returns.

        Raises:
            TmuxLookupError: ``_LISTING_ATTEMPTS`` reads in a row failed to parse.
        """
        attempt = 1
        while True:
            try:
                return read()
            except (ValueError, LibTmuxException) as error:
                if not cls._is_parse_failure(error):
                    raise
                if attempt >= cls._LISTING_ATTEMPTS:
                    raise TmuxLookupError(
                        f"Could not read tmux listing ({description}): {error}. "
                        f"The tmux server output failed to parse {attempt} times; this is "
                        "transient and says nothing about whether the target still exists."
                    ) from error
                logger.warning(
                    "tmux listing parse failed (%s): %s — retrying (%d/%d)",
                    description,
                    error,
                    attempt,
                    cls._LISTING_ATTEMPTS - 1,
                )
            attempt += 1
            time.sleep(cls._LISTING_RETRY_DELAY_S)

    # ``Server.sessions`` catches a parse failure itself and returns an EMPTY
    # list, so the two reads below never see the error. Both ask ``has-session``
    # before believing an absence: it answers through its exit code, which
    # leaves tmux no output to cut short.

    def _list_all_sessions(self) -> List[Session]:
        """Return every session on the server.

        Raises:
            TmuxLookupError: The session listing could not be read.
        """

        def read() -> List[Session]:
            sessions = list(self.server.sessions)
            if not sessions and self._has_session_via_cli():
                raise ValueError("no sessions listed, but tmux has some")
            return sessions

        return self._read_listing("list-sessions", read)

    def _find_session(self, session_name: str) -> Optional[Session]:
        """Return the named session, or None if it is genuinely absent.

        ``default=None`` is passed explicitly: libtmux's ``QueryList.get()``
        raises ``ObjectDoesNotExist`` when nothing matches and no default is
        given, and that exception type moved between libtmux releases
        (``libtmux._internal.query_list`` on 0.51, ``libtmux.exc`` on 0.62).
        Asking for ``None`` keeps genuine absence version-stable and keeps the
        ``if not session:`` checks below meaningful.

        Raises:
            TmuxLookupError: The session listing could not be read.
        """

        def read() -> Optional[Session]:
            session = self.server.sessions.get(session_name=session_name, default=None)
            if session is None and self._has_session_via_cli(session_name):
                raise ValueError("the session is not listed, but tmux has it")
            return session

        return self._read_listing(f"list-sessions for session '{session_name}'", read)

    def _find_window(
        self, session: Session, session_name: str, window_name: str
    ) -> Optional[Window]:
        """Return the named window in ``session``, or None if genuinely absent.

        Raises:
            TmuxLookupError: The window listing could not be parsed.
        """
        return self._read_listing(
            f"list-windows for '{session_name}:{window_name}'",
            lambda: session.windows.get(window_name=window_name, default=None),
        )

    def _find_active_pane(
        self, window: Window, session_name: str, window_name: str
    ) -> Optional[Pane]:
        """Return the window's active pane. ``Window.active_pane`` lists panes.

        Raises:
            TmuxLookupError: The pane listing could not be parsed.
        """
        return self._read_listing(
            f"list-panes for '{session_name}:{window_name}'",
            lambda: window.active_pane,
        )

    def _find_first_pane(self, window: Window, session_name: str, window_name: str) -> Pane:
        """Return the window's first pane. ``Window.panes`` lists panes.

        Raises:
            TmuxLookupError: The pane listing could not be parsed.
        """
        return self._read_listing(
            f"list-panes for '{session_name}:{window_name}'",
            lambda: window.panes[0],
        )

    def _find_marked_pane(
        self, session: Session, session_name: str, terminal_name: str
    ) -> Optional[Pane]:
        """Return the pane carrying ``terminal_name`` as its mark, or None.

        Raises:
            TmuxLookupError: The pane listing could not be parsed.
        """
        return self._read_listing(
            f"list-panes for '{session_name}' mark '{terminal_name}'",
            lambda: self._pane_carrying_mark(session, terminal_name),
        )

    @staticmethod
    def _pane_mark(pane: Pane) -> Optional[str]:
        """Return the mark set on THIS pane, or None when it carries none.

        Read through ``show-options -p`` rather than ``Pane.show_option``, for
        two reasons. That accessor RAISES for a pane carrying no mark instead
        of reporting absence, and every pane of an ordinary host window is in
        that state. It also hands back libtmux's CONVERTED value, so a terminal
        named ``123`` or ``on`` comes back as an int or a bool and stops
        matching its own name — names ``validate_tmux_name`` accepts.

        Without ``-A``, tmux lists only what this pane sets itself, so a mark
        on the window or on the server answers for the window or the server and
        never for its panes. Nothing is caught here: a lookup that fails for
        any other reason stays visible to the caller.
        """
        prefix = f"{TERMINAL_MARK_OPTION} "
        for line in pane.cmd("show-options", "-p").stdout or []:
            if line.startswith(prefix):
                # Names are [A-Za-z0-9_-] (validate_tmux_name), so the value
                # carries no space tmux would have had to quote.
                return line[len(prefix) :]
        return None

    @classmethod
    def _pane_carrying_mark(cls, session: Session, terminal_name: str) -> Optional[Pane]:
        """Return the pane whose own mark is ``terminal_name``.

        More than one is not supposed to happen — ``create_pane`` refuses a name
        already marked — so say so rather than picking one quietly.
        """
        matches = [pane for pane in session.panes if cls._pane_mark(pane) == terminal_name]
        if len(matches) > 1:
            logger.warning(
                f"{len(matches)} panes carry the mark '{terminal_name}'; using the first. "
                "A mark is a label, not an authenticated identity."
            )
        return matches[0] if matches else None

    def _resolve_pane(
        self,
        session: Session,
        session_name: str,
        terminal_name: str,
        *,
        first: bool = False,
        required: bool = False,
    ) -> Optional[Pane]:
        """Return the pane a terminal name addresses, in either spawn mode.

        A terminal spawned as a window is found by window name. One spawned as
        a pane shares its window's name with its siblings, so it is found by
        its mark instead. ``required`` raises only when neither exists -- a
        window present but unlistable stays None, as it did before.
        """
        window = self._find_window(session, session_name, terminal_name)
        if window is None:
            pane = self._find_marked_pane(session, session_name, terminal_name)
            if pane is None and required:
                raise ValueError(f"Window '{terminal_name}' not found in session '{session_name}'")
            return pane
        if first:
            return self._find_first_pane(window, session_name, terminal_name)
        return self._find_active_pane(window, session_name, terminal_name)

    def _send_target(self, session_name: str, terminal_name: str) -> str:
        """Return the ``-t`` argument that addresses a terminal.

        A terminal spawned as a window is its own ``session:window`` target. One
        spawned as a pane has to be addressed by pane id, because the window
        name it would otherwise use belongs to its siblings as well. Both
        halves are already validated by the caller, and a pane id carries no
        tmux target delimiters of its own.
        """
        window_target = f"{session_name}:{terminal_name}"
        if not self.pane_mode:
            # Window mode builds this target from its arguments and asks tmux
            # nothing, as it did before panes existed. A listing here would put
            # a round trip, and a new way to fail, on every send.
            return window_target
        try:
            session = self._find_session(session_name)
            if session is not None and (
                self._find_window(session, session_name, terminal_name) is None
            ):
                pane = self._find_marked_pane(session, session_name, terminal_name)
                if pane is not None and pane.pane_id:
                    return pane.pane_id
        except Exception as e:
            # A listing that will not read is not a reason to refuse delivery.
            # The window target names something absent in pane mode, so tmux
            # reports it rather than delivering the keys to the wrong agent.
            logger.warning(f"Could not resolve a pane for {window_target}: {e}")
        return window_target

    def _locate_web_view_pane(
        self, session_name: str, terminal_name: str
    ) -> Optional[Tuple[str, str]]:
        """``(window_id, pane_id)`` when the terminal lives as a pane, else None.

        None means the terminal has a window of its own, or is not there at all
        (the window target then makes tmux report it missing). A listing that
        will not read raises ``TmuxLookupError``: the caller decides whether that
        may degrade, because in pane mode "could not tell" must not become
        "needs no pane selected".
        """
        session = self._find_session(session_name)
        if session is None or self._find_window(session, session_name, terminal_name):
            return None
        pane = self._find_marked_pane(session, session_name, terminal_name)
        if pane is None or not pane.pane_id:
            return None
        window_id = self._read_listing(
            f"window of the pane marked '{terminal_name}' in '{session_name}'",
            lambda: pane.window.window_id,
        )
        return (window_id, pane.pane_id) if window_id else None

    def web_view_attach_command(self, session_name: str, terminal_name: str) -> List[str]:
        """``web_view_attach_argv`` for a terminal that may live as a pane.

        A terminal without a window of its own is a marked pane, so the view
        links the pane's window. A lookup that will not read falls back to the
        window target, which tmux reports as missing in pane mode. The browser
        path uses ``web_view_attach_plan`` instead, which also returns the pane.
        """
        try:
            located = self._locate_web_view_pane(session_name, terminal_name)
        except TmuxLookupError:
            located = None
        if located is None:
            return web_view_attach_argv(session_name, f"{session_name}:{terminal_name}")
        return web_view_attach_argv(session_name, located[0])

    def web_view_attach_plan(
        self, session_name: str, terminal_name: str
    ) -> Tuple[List[str], Optional[Tuple[str, str]]]:
        """The view argv and the ``(window_id, pane_id)`` its input must select.

        Both come from ONE lookup, so the pane the WebSocket handler selects is
        always the pane whose window the view links; a second lookup could
        disagree (the pane exits in between) and leave input unselected. The
        focus is None only for a terminal with a window of its own, whose view
        holds nothing else. Raises ``TmuxLookupError`` when tmux cannot be read.
        """
        located = self._locate_web_view_pane(session_name, terminal_name)
        if located is None:
            return web_view_attach_argv(session_name, f"{session_name}:{terminal_name}"), None
        return web_view_attach_argv(session_name, located[0]), located

    def escape_time_ms(self) -> Optional[int]:
        """The server's ``escape-time`` in milliseconds, or None if unreadable."""
        try:
            result = self.server.cmd("show-options", "-sv", "escape-time")
        except Exception as e:  # noqa: BLE001 — the caller has a safe default
            logger.warning(f"Could not read tmux escape-time: {e}")
            return None
        if result.returncode != 0 or not result.stdout:
            return None
        value = str(result.stdout[0]).strip()
        return int(value) if value.isdigit() else None

    def has_recent_client_input(
        self, session_name: str, terminal_name: str, within_seconds: float
    ) -> bool:
        """Whether a client that shows this terminal's pane sent input in ``within_seconds``.

        tmux notes the time of a key, a mouse event, an attach or a window switch,
        but not of what CAO pastes. The clients of every session are read, because a
        browser terminal is a client of its own session (``web_view_attach_argv``).

        Raises:
            ValueError: The terminal has no pane.
            TmuxLookupError: tmux could not be read.
        """
        result = self.server.cmd("list-clients", "-F", "#{client_activity} #{pane_id}")
        if result.returncode != 0:
            raise TmuxLookupError("; ".join(result.stderr) or "list-clients failed")
        # Read after the listing: a key pressed just before it is not in the future.
        now = time.time()
        recent = set()
        for client in result.stdout:
            activity, _, pane_id = client.partition(" ")
            if 0 <= now - int(activity) < within_seconds:
                recent.add(pane_id)
        return bool(recent) and self._pane_id(session_name, terminal_name) in recent

    def _pane_id(self, session_name: str, terminal_name: str) -> str:
        """Return the id of the pane that a paste to this terminal reaches.

        Raises:
            ValueError: The terminal has no pane.
            TmuxLookupError: tmux could not be read.
        """
        session = self._find_session(session_name)
        pane = self._resolve_pane(session, session_name, terminal_name) if session else None
        if pane is None or not pane.pane_id:
            raise ValueError(f"No pane found for {session_name}:{terminal_name}")
        return pane.pane_id

    def select_pane(self, pane_id: str) -> None:
        """Make ``pane_id`` the active pane of its window.

        ``pane_id`` must be a tmux-issued ``%N`` id; anything else is refused
        before it reaches tmux.
        """
        if not re.fullmatch(r"%\d+", pane_id or ""):
            raise ValueError(f"not a tmux pane id: {pane_id!r}")
        result = self.server.cmd("select-pane", "-t", pane_id)
        if result.returncode != 0:
            raise TmuxLookupError("; ".join(result.stderr) or f"select-pane {pane_id} failed")

    def kill_web_views(self, session_name: str) -> None:
        """Kill every browser view session showing a window of ``session_name``.

        Best effort: a failure is logged, never raised, because session teardown
        must still proceed. Views are matched on the owner option CAO set, not
        on their name alone, so nothing CAO did not create is touched.
        """
        try:
            result = self.server.cmd(
                "list-sessions", "-F", f"#{{session_name}}|#{{{WEB_VIEW_OWNER_OPTION}}}"
            )
        except Exception as e:  # noqa: BLE001 — teardown must not fail on this
            logger.warning(f"Could not list browser views of {session_name}: {e}")
            return
        if result.returncode != 0:
            return
        for line in result.stdout or []:
            name, sep, owner = line.partition("|")
            if sep and is_web_view_session(name) and owner == session_name:
                try:
                    self.server.cmd("kill-session", "-t", f"={name}")
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Could not kill browser view {name}: {e}")

    @staticmethod
    def _kill_via_cli(session_name: str, window_name: Optional[str] = None) -> bool:
        """Kill a session (or a single window) straight through the tmux CLI.

        Deliberately bypasses libtmux: no listing is parsed, so this still
        works when ``parse_output`` cannot read the server's output. That is
        what stops a launch aborted by a parse failure from leaving a live
        tmux session behind — the operator's retry would otherwise be blocked
        by "Session already exists" with no usable terminal to attach to.

        The target uses tmux's ``=`` exact-match prefix so a prefix collision
        can never kill a *different* session.

        Returns:
            True if tmux reported the kill succeeded, False otherwise.
        """
        try:
            target = f"={validate_tmux_name(session_name, 'session_name')}"
            if window_name is not None:
                target = f"{target}:{validate_tmux_name(window_name, 'window_name')}"
        except ValueError as e:
            logger.error("Cannot build tmux kill target: %s", e)
            return False

        command = "kill-window" if window_name is not None else "kill-session"
        try:
            result = subprocess.run(
                ["tmux", command, "-t", target],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as e:
            logger.error("Failed to run `tmux %s -t %s`: %s", command, target, e)
            return False

        if result.returncode == 0:
            logger.info("Killed %s via tmux CLI: %s", command.split("-")[1], target)
            return True
        logger.warning(
            "`tmux %s -t %s` failed (rc=%s): %s",
            command,
            target,
            result.returncode,
            (result.stderr or "").strip(),
        )
        return False

    @staticmethod
    def _has_session_via_cli(session_name: Optional[str] = None) -> Optional[bool]:
        """Parse-free ``tmux has-session`` probe used when a listing won't parse.

        Without a name it answers whether the server has any session at all.

        Returns:
            True/False when tmux answered, None when we could not even ask
            (invalid name, or the tmux binary is unavailable) — in which case
            the caller must keep reporting "unknown" rather than "gone".
        """
        command = ["tmux", "has-session"]
        if session_name is not None:
            try:
                command += ["-t", f"={validate_tmux_name(session_name, 'session_name')}"]
            except ValueError as e:
                logger.error("Cannot build tmux has-session target: %s", e)
                return None
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as e:
            logger.error("Failed to run `%s`: %s", " ".join(command), e)
            return None
        # tmux exits non-zero both for "no such session" and "no server
        # running"; both mean the session does not exist.
        return result.returncode == 0

    # Kept as an alias so existing callers/tests referencing the class
    # attribute keep working; the canonical policy lives in
    # utils/path_validation.py (shared with archive export/import, D5). This
    # names only the exact-match roots; the whole-subtree rules are
    # BLOCKED_SYSTEM_SUBTREES there, and the validator below applies both.
    _BLOCKED_DIRECTORIES = BLOCKED_SYSTEM_DIRECTORIES

    def _resolve_and_validate_working_directory(self, working_directory: Optional[str]) -> str:
        """Resolve and validate working directory.

        Delegates to the shared validator
        (``utils.path_validation.resolve_and_validate_path``) with its
        strictest settings: the directory must already exist and file
        targets are rejected — byte-identical to the pre-extraction
        behavior.

        **Allowed directories:**

        - Any real directory that is not a blocked system path
        - Paths outside ``~/`` are permitted (e.g., ``/Volumes/workplace``,
          ``/opt/projects``, NFS mounts)

        **Blocked (unsafe) directories:**

        - System directories: ``/``, ``/bin``, ``/sbin``, ``/usr/bin``,
          ``/usr/sbin``, ``/etc``, ``/var``, ``/tmp``, ``/dev``, ``/proc``,
          ``/sys``, ``/root``, ``/boot``, ``/lib``, ``/lib64``

        Args:
            working_directory: Optional directory path, defaults to current directory

        Returns:
            Canonicalized absolute path

        Raises:
            ValueError: If directory does not exist or is a blocked system path
        """
        if working_directory is None:
            working_directory = os.getcwd()

        return resolve_and_validate_path(
            working_directory,
            allow_create=False,
            allow_file=False,
            description="Working directory",
        )

    # Provider env vars that would cause "nested session" errors when CAO
    # itself runs inside a provider (e.g. Claude Code), unless explicitly
    # allow-listed for provider authentication (Bedrock, Vertex AI, Foundry).
    # Applied to BOTH inherited env and operator-supplied --env vars so a
    # forwarded ``CLAUDE_CODE_*`` cannot reintroduce nesting.
    _BLOCKED_ENV_PREFIXES = ("CLAUDE", "CODEX_", "__MISE_")
    _BLOCKED_PREFIX_ALLOWLIST = frozenset(
        {
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY",
            "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
            "CLAUDE_CODE_SKIP_VERTEX_AUTH",
            "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        }
    )
    # Per-var value cap (PR #246) — keeps the full tmux ``new-session -e`` /
    # ``new-window -e`` argv under the kernel argv limit on busy hosts.
    _MAX_ENV_VALUE_BYTES = 2048
    # Forwarded to every new session whatever their prefix.
    _ESSENTIAL_ENV_KEYS = frozenset(
        {
            "HOME",
            "PATH",
            "SHELL",
            "USER",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "TERM",
            "SSH_AUTH_SOCK",
            "DISPLAY",
            "XDG_RUNTIME_DIR",
            "QWEN_HOME",  # shared native auth/config; do not snapshot rotating tokens
            "QWEN_RUNTIME_DIR",  # separate session/runtime data without splitting auth
            "DO_NOT_TRACK",
        }
    )

    @classmethod
    def _is_blocked_env_key(cls, key: str) -> bool:
        """Return True if ``key`` must not reach the pane environment.

        Two classes: provider prefixes (nested-session hazard, allowlist
        applies) and the loader/shell/interpreter startup variables from
        ``utils.forwarded_env`` (``LD_PRELOAD``, ``BASH_ENV``, ``NODE_OPTIONS``,
        ...), whose value would run as the operator when the pane starts.
        The second class has no allowlist.
        """
        if is_hijack_env_key(key):
            return True
        if key in cls._BLOCKED_PREFIX_ALLOWLIST:
            return False
        return any(key.startswith(p) for p in cls._BLOCKED_ENV_PREFIXES)

    @classmethod
    def _merge_extra_env(
        cls, environment: Dict[str, str], extra_env: Optional[Dict[str, str]]
    ) -> None:
        """Merge operator-supplied env vars into ``environment`` in place.

        Mirrors the safety constraints applied to inherited env (blocked
        prefixes, 2048-byte value cap) so a malformed --env entry cannot
        slip past the validation that runs at the CLI boundary.
        """
        if not extra_env:
            return
        for key, value in extra_env.items():
            if cls._is_blocked_env_key(key):
                logger.warning("Dropping forwarded env var with blocked key: %s", key)
                continue
            if len(value.encode("utf-8")) >= cls._MAX_ENV_VALUE_BYTES:
                logger.warning(
                    "Dropping forwarded env var %s — value exceeds %d bytes",
                    key,
                    cls._MAX_ENV_VALUE_BYTES,
                )
                continue
            environment[key] = value

    @classmethod
    def _forwarded_server_env(cls) -> Dict[str, str]:
        """The slice of this process's environment every new session is given.

        Only essential env vars, to avoid tmux "command too long": the
        essential keys, the provider allowlist, and unblocked ``CAO_``,
        ``KIRO_``, ``MISE_`` and ``AWS_`` keys under the byte cap.
        ``create_session`` forwards it, and ``restore_session_env`` puts a key
        back from it, so the two cannot drift.
        """
        return {
            k: v
            for k, v in os.environ.items()
            if (
                k in cls._ESSENTIAL_ENV_KEYS
                or k in cls._BLOCKED_PREFIX_ALLOWLIST
                or (
                    not cls._is_blocked_env_key(k)
                    # The server's own terminal id, if it runs inside one, is
                    # never a new session's: each terminal gets its own.
                    and k != "CAO_TERMINAL_ID"
                    and k.startswith(("CAO_", "KIRO_", "MISE_", "AWS_"))
                    and len(v.encode("utf-8")) < cls._MAX_ENV_VALUE_BYTES
                )
            )
        }

    def create_session(
        self,
        session_name: str,
        window_name: str,
        terminal_id: str,
        working_directory: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> str:
        """Create detached tmux session with initial window and return window name."""
        try:
            # Ensure the server won't die on a transient empty moment during a
            # mass teardown (harness-control#845). Runs before new_session, and
            # starts the server if it isn't up yet.
            self._set_server_exit_empty_off()
            # Deepen scrollback BEFORE new_session: the session's first pane is
            # an agent terminal, and lines it discards at the 2000 default
            # before the raise do not come back (#728).
            self._set_server_history_limit()

            working_directory = self._resolve_and_validate_working_directory(working_directory)

            environment = self._forwarded_server_env()
            # Operator-forwarded vars (from ``cao launch --env``) merge AFTER
            # the inherited slice and override on key collision, so an
            # explicit ``--env AWS_REGION=us-west-2`` wins over the inherited
            # value. See issue #248.
            self._merge_extra_env(environment, extra_env)
            environment["CAO_TERMINAL_ID"] = terminal_id
            environment["HISTFILE"] = "/dev/null"  # agent launch commands are noise

            # Explicit 220x50 pane size avoids the default 80x24 that tmux
            # assigns to detached sessions. kiro-cli 2.1.x's TUI v2 fails to
            # repaint after a SIGWINCH from the attach-time resize (80x24 →
            # user's real terminal): the screen goes blank and input is
            # silently dropped. Starting at a larger size makes the attach
            # resize a no-op/shrink, which kiro handles correctly. All other
            # providers tolerate wider panes. See issue #216.
            try:
                session = self.server.new_session(
                    session_name=session_name,
                    window_name=window_name,
                    start_directory=working_directory,
                    detach=True,
                    environment=environment,
                    x=220,
                    y=50,
                )
            except (ValueError, IndexError, TmuxObjectDoesNotExist) as e:
                # new_session() builds its Session object from what tmux
                # printed, so it can fail to READ BACK a session tmux has
                # ALREADY created: a parse failure is a ValueError (see
                # TmuxLookupError), an empty `new-session -P` output is an
                # IndexError, and libtmux 0.51-0.53 list the sessions again
                # and raise TmuxObjectDoesNotExist when the new id is missing
                # (#1305). It is named explicitly because it is not a
                # LibTmuxException on those versions. tmux refusing a
                # duplicate name raises LibTmuxException (TmuxSessionExists,
                # or new-session's stderr) and must never land here: that
                # session belongs to someone else. So any of these three
                # means "our session may exist but we cannot see it".
                # Look it up first: tmux made it, so killing it would throw
                # away a good session over one unreadable reply.
                try:
                    created = self._find_session(session_name)
                except Exception as lookup_error:
                    logger.warning(f"Could not look up new session {session_name}: {lookup_error}")
                    created = None
                if created is None:
                    # Tear it down through the parse-free CLI: otherwise
                    # the caller's rollback never fires (it only knows the
                    # session was created once this method RETURNS) and the
                    # retry is blocked by "Session already exists" with a dead
                    # pane.
                    logger.error(
                        f"Could not read back new tmux session {session_name}: {e}. "
                        "Removing any session tmux created before re-raising"
                    )
                    # The kill also fails when there is nothing to kill, so ask
                    # tmux before telling the caller a retry is blocked.
                    removed = (
                        self._kill_via_cli(session_name)
                        or self._has_session_via_cli(session_name) is False
                    )
                    if not removed:
                        raise TmuxLookupError(
                            f"Could not read back new tmux session '{session_name}': {e}. "
                            "It could not be removed, so a retry with the same name may be "
                            f"refused; run `tmux kill-session -t '={session_name}'` first."
                        ) from e
                    raise TmuxLookupError(
                        f"Could not read back new tmux session '{session_name}': {e}. "
                        "Any partially created session has been removed; the launch "
                        "can be retried with the same name."
                    ) from e
                logger.warning(
                    f"Could not read back new tmux session {session_name}: {e}. "
                    "Found it with a second lookup"
                )
                session = created

            # Keep mouse-wheel input inside tmux. With mouse mode disabled,
            # tmux forwards wheel events to the foreground application as
            # Up/Down keys, which makes shells and agent TUIs navigate their
            # command history instead of entering copy mode to scroll output
            # (#546). This is a session option, so it does not change the
            # user's other tmux sessions or their global configuration.
            # Standard tmux trade-off: click-drag now makes a tmux selection
            # rather than the terminal's (Shift-drag reaches the native one).
            # The flip side -- a wheel-scrolled pane now routinely sits in
            # copy mode, where it consumes orchestrated keys (#654) -- is
            # handled by the mode-cancel guards in each send path below.
            # Best-effort on purpose: mouse-on is a scroll convenience, not a
            # precondition for a usable session, and this line sits after
            # new_session but outside the rollback guard below -- raising
            # here would orphan a perfectly good session and block relaunch
            # under the same name.
            try:
                session.set_option("mouse", "on")
            except Exception as mouse_error:
                logger.warning(
                    f"Could not enable mouse mode on session {session_name}: "
                    f"{mouse_error} — continuing without wheel scrolling."
                )

            # Some provider CLIs (e.g. claude_code) rename their own tmux
            # window directly -- via `tmux rename-window`, not a pty escape
            # sequence -- to show live status once they finish starting up
            # (observed: "tech-lead-<id>" -> "✳Claude Code"). This is
            # NOT gated by automatic-rename/allow-rename (both already off
            # by default here): those only stop escape-sequence-driven
            # renames from an unprivileged pane, not an explicit tmux command
            # from a process that has $TMUX. Every window lookup in this
            # codebase is keyed by the name CAO chose at creation time, so
            # that rename mid-startup makes the name vanish and callers see
            # "Window not found" even though the session and window are both
            # still alive (confirmed by direct observation: tmux list-windows
            # shows the renamed window present throughout). Fight back with a
            # window-renamed hook that renames it right back -- best-effort,
            # a failure here should not block getting a working session.
            try:
                hook_window = self._read_listing(
                    f"list-windows for the anti-rename hook of '{session_name}'",
                    lambda: session.windows[0],
                )
                original_window_id = hook_window.window_id
                if original_window_id is None:
                    raise RuntimeError("new window has no window_id")
                quoted_name = "'" + window_name.replace("'", "'\\''") + "'"
                hook_window.cmd(
                    "set-hook",
                    "-t",
                    original_window_id,
                    "window-renamed",
                    f"rename-window -t {original_window_id} {quoted_name}",
                )
            except Exception as rename_hook_error:
                logger.warning(
                    f"Could not install anti-rename hook on session {session_name}: "
                    f"{rename_hook_error} — window may be renamed by its own process."
                )

            logger.info(
                f"Created tmux session: {session_name} with window: {window_name} in directory: {working_directory}"
            )
            try:
                first_window = self._read_listing(
                    f"list-windows for new session '{session_name}'",
                    lambda: session.windows[0],
                )
                window_name_result = first_window.name
                if window_name_result is None:
                    raise ValueError(f"Window name is None for session {session_name}")
                # Stamp the owning terminal id on the window that owns this
                # terminal. This is what exact-identity teardown matches on: the
                # window NAME is reusable (a later terminal may take it), the id
                # is not. Like the pane mark in create_pane(), identity is part
                # of the creation contract, so a failure here takes the same
                # rollback path as an unreadable window -- an unidentifiable
                # terminal is one teardown can never safely prove ownership of.
                first_window.set_option(TERMINAL_ID_OPTION, terminal_id)
            except TmuxLookupError:
                # Same half-state, one step later: the session is up but we
                # cannot confirm its window. Use the parse-free CLI here too —
                # session.kill() would need the very listing that just failed.
                self._kill_via_cli(session_name)
                raise
            except Exception:
                # Any other post-creation failure: the session exists and this
                # method is about to raise, so nothing downstream will ever
                # learn it needs cleaning up. Kill it here.
                try:
                    session.kill()
                except Exception as kill_error:  # pragma: no cover - best effort
                    logger.warning(f"Failed to roll back session {session_name}: {kill_error}")
                raise
            return window_name_result
        except Exception as e:
            logger.error(f"Failed to create session {session_name}: {e}")
            raise

    def restore_session_env(self, session_name: str, key: str, launch_value: str) -> None:
        """Give the session back the ``key`` it would have had without ``launch_value``.

        ``new-session -e`` makes every ``create_session`` env entry session
        state, which every later window in the session inherits. The session's
        ``key`` is set back to what ``create_session`` forwards from this
        process's own environment, or removed (``set-environment -u``) when it
        forwards none. The first pane keeps the value it started with. Read
        back to confirm.

        Raises:
            ValueError: The session is gone, this process would forward
                ``launch_value`` itself, or tmux reports another value for ``key``.
        """
        expected = self._forwarded_server_env().get(key)
        if expected == launch_value:
            raise ValueError(f"this process's own {key} is the value private to the first window")
        session = self._find_session(session_name)
        if not session:
            raise ValueError(f"Session '{session_name}' not found")
        if expected is None:
            session.unset_environment(key)
        else:
            session.set_environment(key, expected)
        if session.show_environment().get(key) != expected:
            raise ValueError(
                f"tmux reports a {key} for session '{session_name}' other than the forwarded one"
            )

    def create_window(
        self,
        session_name: str,
        window_name: str,
        terminal_id: str,
        working_directory: Optional[str] = None,
        window_shell: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> str:
        """Create window in session and return window name.

        ``extra_env`` carries operator-forwarded vars from
        ``cao launch --env`` so workers spawned via ``assign`` / ``handoff`` /
        the web UI inherit the same context as the supervisor. See issue #248.
        """
        try:
            # The server's global history-limit may still be at tmux's 2000
            # default if this session predates the fix for #728 (or was
            # created by a different process entirely). Raise it before the
            # window exists so none of its output is discarded at 2000.
            self._set_server_history_limit()

            working_directory = self._resolve_and_validate_working_directory(working_directory)

            session = self._find_session(session_name)
            if not session:
                raise ValueError(f"Session '{session_name}' not found")

            window_env: dict[str, str] = {}
            self._merge_extra_env(window_env, extra_env)
            window_env["CAO_TERMINAL_ID"] = terminal_id
            window_env["HISTFILE"] = "/dev/null"  # agent launch commands are noise

            kwargs: dict = {
                "window_name": window_name,
                "start_directory": working_directory,
                "environment": window_env,
            }
            if window_shell:
                kwargs["window_shell"] = window_shell

            window = self._new_window(session, session_name, kwargs)
            # See create_session(): the window carries its terminal id so
            # teardown can prove ownership instead of trusting a reusable name.
            window.set_option(TERMINAL_ID_OPTION, terminal_id)

            # See the matching comment in create_session(): the provider CLI
            # can rename its own window directly via `tmux rename-window`,
            # which automatic-rename/allow-rename don't gate. Install the
            # same anti-rename hook here.
            try:
                new_window_id = window.window_id
                if new_window_id is None:
                    raise RuntimeError("new window has no window_id")
                quoted_name = "'" + window.name.replace("'", "'\\''") + "'"
                window.cmd(
                    "set-hook",
                    "-t",
                    new_window_id,
                    "window-renamed",
                    f"rename-window -t {new_window_id} {quoted_name}",
                )
            except Exception as rename_hook_error:
                logger.warning(
                    f"Could not install anti-rename hook on window '{window.name}' in "
                    f"session {session_name}: {rename_hook_error} — window may be "
                    "renamed by its own process."
                )

            logger.info(
                f"Created window '{window.name}' in session '{session_name}' in directory: {working_directory}"
            )
            window_name_result = window.name
            if window_name_result is None:
                raise ValueError(f"Window name is None for session {session_name}")
            return window_name_result
        except Exception as e:
            logger.error(f"Failed to create window in session {session_name}: {e}")
            raise

    def _new_window(self, session: Session, session_name: str, kwargs: dict) -> Window:
        """``session.new_window``, surviving an unreadable read-back.

        libtmux creates the window and then lists it to build its ``Window``.
        If that listing does not parse, the window exists and nobody owns it, so
        find it by the name it was given, skipping a window that already carries
        a terminal id. Any other failure is raised as it is.

        Raises:
            TmuxLookupError: The window could not be told apart from another of
                the same name, or its listing would not read.
        """
        try:
            return session.new_window(**kwargs)
        except (ValueError, LibTmuxException) as e:
            if not self._is_parse_failure(e):
                raise
            window_name = kwargs["window_name"]
            windows = self._read_listing(
                f"list-windows for new window '{session_name}:{window_name}'",
                lambda: [w for w in session.windows if w.name == window_name],
            )
            windows = [w for w in windows if self._read_scoped_option(w, "-w") is None]
            if len(windows) != 1:
                raise TmuxLookupError(
                    f"Could not read back new tmux window '{session_name}:{window_name}': {e}. "
                    f"{len(windows)} unclaimed windows carry that name"
                ) from e
            return windows[0]

    def _open_host_window(
        self,
        session: Session,
        session_name: str,
        host_window_name: str,
        working_directory: str,
        window_shell: Optional[str],
        pane_env: Dict[str, str],
    ) -> Pane:
        """Create the host window and return the pane the terminal runs in."""
        kwargs: dict = {
            "window_name": host_window_name,
            "start_directory": working_directory,
            "environment": pane_env,
        }
        if window_shell:
            kwargs["window_shell"] = window_shell
        window = self._new_window(session, session_name, kwargs)
        self._caption_panes(window, host_window_name)
        return self._find_first_pane(window, session_name, host_window_name)

    @staticmethod
    def _window_sets_own_border(window: Window) -> bool:
        """Whether this window carries a border setting of its own.

        Read the way ``_pane_mark`` reads a mark: through ``show-options``
        without ``-A``, so tmux's default does not answer for the window, and
        without libtmux's accessor, which raises for an option the window does
        not set.
        """
        prefix = f"{BORDER_STATUS_OPTION} "
        return any(
            line.startswith(prefix) for line in window.cmd("show-options", "-w").stdout or []
        )

    @staticmethod
    def _caption_panes(window: Window, host_window_name: str) -> None:
        """Caption each pane with its mark, unless the window sets its own border.

        Scoped to this window, and skipped for a window that already carries a
        border setting: that leaves one somebody arranged by hand alone, and it
        is also why a window CAO opened before captions existed gets them on
        the next spawn into it rather than never — the window outlives
        cao-server.

        Captions are cosmetic. A tmux that refuses the options must not cost
        the caller its terminal.
        """
        try:
            if TmuxClient._window_sets_own_border(window):
                return
            window.set_option(BORDER_STATUS_OPTION, BORDER_STATUS_TOP)
            window.set_option(BORDER_FORMAT_OPTION, BORDER_CAPTION_FORMAT)
        except Exception as e:
            logger.warning(f"Could not caption panes in window '{host_window_name}': {e}")

    @staticmethod
    def _split_host_window(
        host_window: Window,
        working_directory: str,
        window_shell: Optional[str],
        pane_env: Dict[str, str],
        pane_layout: str = DEFAULT_PANE_LAYOUT,
    ) -> Pane:
        """Split the host window and return the new pane, re-arranging what is there.

        A window only holds so many panes before tmux refuses for want of space,
        and it says so with a plain ``LibTmuxException``. That is a reason to put
        this terminal in a window of its own, not to fail the spawn. How many it
        holds depends on the layout, so the fallback fires sooner for some than
        for others.
        """
        kwargs: dict = {
            "start_directory": working_directory,
            "environment": pane_env,
            "direction": PANE_LAYOUTS[pane_layout],
        }
        if window_shell:
            kwargs["shell"] = window_shell
        try:
            pane = host_window.split(**kwargs)
        except LibTmuxException as e:
            # Not f"{e}": libtmux stringifies its whole tmux context dict, and
            # this lands in a warning on a path that fires once per spawn.
            raise PaneSpawnUnavailable(
                f"tmux has no room for another pane in '{host_window.name}'"
            ) from e
        # Successive splits halve the last pane and leave the window unreadable
        # past a handful of agents; a layout re-balances them.
        if pane_layout != NO_RELAYOUT:
            host_window.select_layout(pane_layout)
        return pane

    def create_pane(
        self,
        session_name: str,
        host_window_name: str,
        terminal_name: str,
        terminal_id: str,
        working_directory: Optional[str] = None,
        window_shell: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        pane_layout: str = DEFAULT_PANE_LAYOUT,
    ) -> str:
        """Split ``host_window_name`` and return the new terminal's name.

        The terminal's name is written to the pane's mark rather than to a
        window name, because its siblings share the window. Refusing a name
        already marked in this session keeps the mark unique, which is what
        every later lookup relies on.
        """
        try:
            if pane_layout not in PANE_LAYOUTS:
                # Checked here rather than at the split: the first terminal in a
                # session opens the host window instead of splitting it, and a bad
                # layout must not be accepted for one spawn and refused for the next.
                raise ValueError(
                    f"Unknown pane layout '{pane_layout}'; expected one of "
                    f"{', '.join(sorted(PANE_LAYOUTS))}"
                )
            # See create_window(): a session that predates the fix for #728
            # needs the floor raised before this pane exists as well.
            self._set_server_history_limit()

            working_directory = self._resolve_and_validate_working_directory(working_directory)

            session = self._find_session(session_name)
            if not session:
                raise ValueError(f"Session '{session_name}' not found")

            if self._find_marked_pane(session, session_name, terminal_name) is not None:
                raise ValueError(
                    f"Terminal '{terminal_name}' already exists in session '{session_name}'"
                )

            pane_env: dict[str, str] = {}
            self._merge_extra_env(pane_env, extra_env)
            pane_env["CAO_TERMINAL_ID"] = terminal_id
            pane_env["HISTFILE"] = "/dev/null"  # agent launch commands are noise

            host_window = self._find_window(session, session_name, host_window_name)
            if host_window is None:
                # Nothing in CAO ever creates the host window: session windows are
                # named after the profile that opened them. The first pane-mode
                # terminal makes it, and takes its first pane — otherwise the mode
                # would fall back to windows forever under its own defaults.
                pane = self._open_host_window(
                    session,
                    session_name,
                    host_window_name,
                    working_directory,
                    window_shell,
                    pane_env,
                )
            else:
                try:
                    pane = self._split_host_window(
                        host_window, working_directory, window_shell, pane_env, pane_layout
                    )
                finally:
                    # After the split is attempted, never before: a caption costs
                    # a row per pane, and how many panes a window holds is what
                    # decides whether this terminal fits or falls back to a window
                    # of its own -- cosmetics must not move a terminal. After the
                    # attempt that placement is already settled, so a full window
                    # still gets captions for the panes it does hold.
                    self._caption_panes(host_window, host_window_name)
            pane.set_option(TERMINAL_MARK_OPTION, terminal_name)
            # The mark above carries the terminal NAME, which siblings and later
            # terminals reuse. The id below is the identity teardown matches on.
            pane.set_option(TERMINAL_ID_OPTION, terminal_id)

            logger.info(
                f"Created pane '{terminal_name}' in window "
                f"'{session_name}:{host_window_name}' in directory: {working_directory}"
            )
            return terminal_name
        except Exception as e:
            logger.error(f"Failed to create pane in session {session_name}: {e}")
            raise

    # tmux >= 3.7 passes pasted buffer content through vis(3) sanitization
    # (hardening against bracket-end injection): raw ESC (0x1b) bytes loaded
    # into a buffer arrive in the pane as the literal two characters "^[".
    # Older tmux passes buffer bytes through unchanged. Cached per process —
    # the tmux server version cannot change under a running CAO server.
    _paste_buffer_sanitizes: Optional[bool] = None

    @classmethod
    def _tmux_sanitizes_paste_buffers(cls) -> bool:
        """Return True when this host's tmux (>= 3.7) vis(3)-sanitizes pasted buffers."""
        if cls._paste_buffer_sanitizes is None:
            try:
                out = subprocess.run(
                    ["tmux", "-V"], capture_output=True, text=True, check=True
                ).stdout
                match = re.search(r"(\d+)\.(\d+)", out)
                if match:
                    version = (int(match.group(1)), int(match.group(2)))
                    cls._paste_buffer_sanitizes = version >= (3, 7)
                else:
                    # "tmux master" / unparseable: assume a modern build that
                    # sanitizes. Raw content + -p never renders garbage on any
                    # version; a wrongly hand-crafted wrap on a sanitizing
                    # tmux does (issue #413), so this is the safe default.
                    cls._paste_buffer_sanitizes = True
            except Exception:
                cls._paste_buffer_sanitizes = True
        return cls._paste_buffer_sanitizes

    def _pane_is_bracketed_paste_incompatible(self, session_name: str, window_name: str) -> bool:
        """Whether the pane's live foreground command is a known shell.

        Used by ``send_keys(force_bracketed_paste=True)`` to avoid gluing
        bracketed-paste escape sequences onto a bare shell prompt that
        doesn't understand them (see BRACKETED_PASTE_INCOMPATIBLE_SHELLS'
        own docstring for the failure mode). Reuses the same
        ``#{pane_current_command}`` probe already trusted elsewhere in this
        codebase for an equivalent "has the TUI exited back to a shell?"
        check (``codex.py``/``kiro_cli.py``'s own ``shell_baseline``
        comparison in ``get_status()``).

        Fails closed to "compatible" (returns False) on any lookup failure
        or an unrecognized command name -- an unknown foreground process is
        assumed to be a real TUI expecting bracketed paste, preserving the
        existing behavior for every case this function can't positively
        rule out.
        """
        command = self.get_pane_current_command(session_name, window_name)
        return command is not None and command in BRACKETED_PASTE_INCOMPATIBLE_SHELLS

    def send_keys(
        self,
        session_name: str,
        window_name: str,
        keys: str,
        enter_count: int = 1,
        force_bracketed_paste: bool = False,
        submit_delay: float = 0.3,
        pre_write_hook: Optional[Callable[[], None]] = None,
    ) -> None:
        """Send keys to window using tmux paste-buffer for instant delivery.

        Uses load-buffer + paste-buffer instead of chunked send-keys to avoid
        slow character-by-character input and special character interpretation.
        Bracketed-paste framing keeps multi-line content as a single input
        rather than submitting on each newline; how it is applied depends on
        the tmux version (see force_bracketed_paste below).

        Args:
            session_name: Name of tmux session
            window_name: Name of window in session
            keys: Text to send
            enter_count: Number of Enter keys to send after pasting (default 1).
                Some TUIs enter multi-line mode after bracketed paste,
                requiring 2 Enters to submit.
            force_bracketed_paste: If True, guarantee bracketed-paste framing
                for message delivery to TUIs -- UNLESS the pane's live
                foreground command (per #{pane_current_command}) is a known
                shell (see BRACKETED_PASTE_INCOMPATIBLE_SHELLS), in which
                case the wrap is skipped entirely and the content is
                delivered as plain keystrokes instead. A bare shell doesn't
                understand the escape sequences and glues them onto the
                first token of the command, corrupting it -- the caller
                asking for bracketed delivery does not always know the
                target TUI has already exited (e.g. via its own `/exit`)
                and left the pane at a shell prompt, so this is checked
                fresh on every call rather than trusted from the caller's
                own intent.

                For a pane that IS running a real TUI, how the wrap is
                applied depends on the tmux version: on tmux < 3.7 this
                wraps the buffer in hand-crafted \x1b[200~...\x1b[201~
                markers and pastes with -r (no LF->CR conversion) —
                required because paste-buffer -p only emits markers when
                the pane enabled DECSET 2004, and some TUIs (e.g. kiro-cli)
                never do, so under -p their multi-line messages would
                submit per-line (#230). On tmux >= 3.7 the hand-crafted wrap
                is impossible: pasted buffer content passes through vis(3)
                sanitization (hardening against bracket-end injection),
                turning each raw ESC into the literal two characters "^["
                — hand-crafted markers render as visible "^[[200~" garbage
                in the receiving TUI (issue #413). There we paste raw
                content with -p, which emits genuine 0x1b markers
                conditionally on the pane's DECSET 2004 state; non-2004
                panes receive raw text and multi-line content submits
                per-line (tmux-sanctioned paste semantics — nothing better
                exists on >= 3.7 without -S, which is deliberately NOT used
                because it bypasses the vis(3) hardening and would let
                worker-authored message bytes smuggle control sequences
                into a receiving TUI). Do NOT set for shell commands sent
                to bash during initialization (bash 4.x would receive the
                literal escape sequences on tmux < 3.7).
            pre_write_hook: If given, called exactly once, after load-buffer
                has returned and immediately before paste-buffer. load-buffer
                only stores bytes in a tmux buffer and the leading cancel
                delivers nothing to the application, so this is the last
                point before the pane is written to (#709). It is not called
                when an earlier step raises. It must not raise: an exception
                propagates like any other failure here and nothing is pasted.
        """
        # Defence-in-depth: re-validate at the sink even though callers
        # validate at the API/MCP boundary. Both halves flow into a
        # tmux subprocess argument (-t target), and tmux itself parses
        # ':' / '.' as target delimiters, so any leak past upstream
        # validation could pivot to a different pane. Validating here
        # also clears the CodeQL py/command-line-injection data flow.
        validated_session = validate_tmux_name(session_name, "session_name")
        validated_window = validate_tmux_name(window_name, "window_name")
        target = self._send_target(validated_session, validated_window)
        buf_name = f"cao_{uuid.uuid4().hex[:8]}"
        try:
            # Log metadata only at INFO: the payload is the full launch
            # command / message, which can include MCP env values (API
            # tokens from a profile's mcpServers.env) and entire system
            # prompts. This matches send_keys_via_paste, which logs only
            # the text length at INFO. Full content additionally remains
            # available here at DEBUG for local delivery troubleshooting.
            logger.info(f"send_keys: {target} - keys length: {len(keys)}")
            logger.debug(f"send_keys: {target} - keys: {keys}")
            # A pane the user has wheel-scrolled sits in copy mode (routine
            # now that sessions enable mouse), and a pane in a mode consumes
            # send-keys through the mode's key table instead of delivering
            # them to the application: the submitting Enter below would be
            # eaten by copy mode while the pasted message sits unsubmitted
            # (#654, verified on tmux 3.4). Cancel any active mode first.
            # Unconditional on purpose -- when the pane is not in a mode the
            # command fails with "not in a mode" and delivers nothing, so no
            # pane-state pre-check is needed (and none would be race-free).
            subprocess.run(
                ["tmux", "send-keys", "-t", target, "-X", "cancel"],
                check=False,
                capture_output=True,
            )
            if force_bracketed_paste and self._pane_is_bracketed_paste_incompatible(
                validated_session, validated_window
            ):
                # The pane's live foreground command is a known shell (see
                # BRACKETED_PASTE_INCOMPATIBLE_SHELLS) -- it won't reliably
                # understand bracketed-paste escapes, so don't ask tmux to
                # add them, on ANY tmux version. Deliberately omitting -p
                # here too, not just the manual \x1b[200~ wrap used below
                # for a real TUI on tmux < 3.7: -p's own bracket-emitting
                # decision is driven by tmux's per-pane ?2004h tracking,
                # which can itself be stale (the very TUI that used to run
                # in this pane can leave it "on" without ever sending
                # ?2004l on exit) -- so -p is not a safe fallback here
                # either. Sending with no paste flag at all never adds
                # escape sequences regardless of that tracked state; \n
                # still becomes Enter (no -r), the correct behavior for a
                # plain shell prompt.
                buf_content = keys.encode()
                paste_args = []
            elif force_bracketed_paste and not self._tmux_sanitizes_paste_buffers():
                # A real TUI, tmux < 3.7: buffer bytes pass through
                # paste-buffer unmodified, so keep the legacy unconditional
                # wrap + -r (no LF->CR conversion). paste-buffer -p only
                # emits markers when the pane enabled DECSET 2004, and some
                # TUIs (e.g. kiro-cli) never do — under -p their multi-line
                # messages would submit per-line (#230). No pane-level
                # bracketed-paste state format exists on these versions
                # (verified empirically on 3.4), so the wrap stays
                # unconditional here.
                buf_content = b"\x1b[200~" + keys.encode() + b"\x1b[201~"
                paste_args = ["-r"]
            else:
                # Either force_bracketed_paste=False, or a real TUI on
                # tmux >= 3.7 which vis(3)-sanitizes pasted buffer content:
                # raw ESC bytes in the buffer would render as literal
                # "^[[200~" in the receiving TUI (issue #413). Load ONLY the
                # raw message bytes and let tmux emit genuine markers via
                # -p, conditionally on the pane's DECSET 2004 state. -S is
                # deliberately NOT used: it bypasses the vis(3) hardening.
                buf_content = keys.encode()
                paste_args = ["-p"]
            subprocess.run(
                ["tmux", "load-buffer", "-b", buf_name, "-"],
                input=buf_content,
                check=True,
            )
            # After load-buffer, not before it: load-buffer is a subprocess
            # round trip during which the pane can still emit, and a caller
            # sampling a boundary here must not leave that output outside it.
            if pre_write_hook is not None:
                pre_write_hook()
            subprocess.run(
                ["tmux", "paste-buffer", *paste_args, "-b", buf_name, "-t", target],
                check=True,
            )
            # Delay to let the TUI process the bracketed paste end sequence before
            # sending Enter. Without enough delay, some TUIs (e.g. the newest
            # Claude Code Ink renderer) swallow the Enter that immediately follows
            # paste-buffer, leaving the message unsubmitted. The duration is
            # provider-tunable via ``submit_delay`` (BaseProvider.paste_submit_delay).
            time.sleep(submit_delay)
            for i in range(enter_count):
                if i > 0:
                    # Delay between Enter presses for TUIs that need time to
                    # process the previous Enter (e.g., Ink adding a newline)
                    # before the next Enter triggers form submission.
                    time.sleep(0.5)
                # Re-cancel right before each submitting Enter: submit_delay
                # is up to 2s (claude_code's paste_submit_delay), and a wheel
                # scroll inside that window would put the pane back in copy
                # mode and eat the Enter -- the exact #654 stall the leading
                # cancel exists to prevent (text in the composer, submission
                # never fires, nothing raises).
                subprocess.run(
                    ["tmux", "send-keys", "-t", target, "-X", "cancel"],
                    check=False,
                    capture_output=True,
                )
                subprocess.run(
                    ["tmux", "send-keys", "-t", target, "Enter"],
                    check=True,
                )
            logger.debug(f"Sent keys to {target}")
        except Exception as e:
            logger.error(f"Failed to send keys to {target}: {e}")
            raise
        finally:
            subprocess.run(
                ["tmux", "delete-buffer", "-b", buf_name],
                check=False,
            )

    def send_keys_via_paste(self, session_name: str, window_name: str, text: str) -> None:
        """Send text to window via tmux paste buffer with bracketed paste mode.

        Uses tmux set-buffer + paste-buffer -p to send text as a bracketed paste,
        which bypasses TUI hotkey handling. Essential for Ink-based CLIs and
        other TUI apps where individual keystrokes may trigger hotkeys.

        After pasting, sends C-m (Enter) to submit the input.

        Args:
            session_name: Name of tmux session
            window_name: Name of window in session
            text: Text to paste into the pane
        """
        try:
            logger.info(
                f"send_keys_via_paste: {session_name}:{window_name} - text length: {len(text)}"
            )

            session = self._find_session(session_name)
            if not session:
                raise ValueError(f"Session '{session_name}' not found")

            pane = self._resolve_pane(session, session_name, window_name, required=True)
            if pane:
                buf_name = "cao_paste"

                # Punch through any active copy mode first -- keys sent to a
                # pane in a mode go to the mode's key table, not the
                # application, so the submitting C-m below would be eaten
                # (#654). Harmless "not in a mode" failure when there is none.
                pane.cmd("send-keys", "-X", "cancel")

                # Load text into tmux buffer
                self.server.cmd("set-buffer", "-b", buf_name, text)

                # Paste with bracketed paste mode (-p flag).
                # This wraps the text in \x1b[200~ ... \x1b[201~ escape sequences,
                # telling the TUI "this is pasted text" so it bypasses hotkey handling.
                pane.cmd("paste-buffer", "-p", "-b", buf_name)

                time.sleep(0.3)

                # Re-cancel before the submitting C-m for the same reason as
                # send_keys: a wheel scroll during the 0.3s sleep would put
                # the pane back in copy mode and eat the submission (#654).
                pane.cmd("send-keys", "-X", "cancel")

                # Send Enter to submit the pasted text
                pane.send_keys("C-m", enter=False)

                # Clean up the paste buffer
                try:
                    self.server.cmd("delete-buffer", "-b", buf_name)
                except Exception:
                    pass

                logger.debug(f"Sent text via paste to {session_name}:{window_name}")
        except Exception as e:
            logger.error(f"Failed to send text via paste to {session_name}:{window_name}: {e}")
            raise

    def send_special_key(self, session_name: str, window_name: str, key: str) -> None:
        """Send a tmux special key sequence (e.g., C-d, C-c) to a window.

        Unlike send_keys(), this sends the key as a tmux key name (not literal text)
        and does not append a carriage return. Used for control signals like Ctrl+D (EOF).

        Args:
            session_name: Name of tmux session
            window_name: Name of window in session
            key: Tmux key name (e.g., "C-d", "C-c", "Escape")
        """
        try:
            logger.info(f"send_special_key: {session_name}:{window_name} - key: {key}")

            session = self._find_session(session_name)
            if not session:
                raise ValueError(f"Session '{session_name}' not found")

            pane = self._resolve_pane(session, session_name, window_name, required=True)
            if pane:
                # Same copy-mode guard as the paste paths (#654): a control
                # key like C-c sent into an active mode is consumed by the
                # mode's key table and never reaches the application.
                pane.cmd("send-keys", "-X", "cancel")
                pane.send_keys(key, enter=False)
                logger.debug(f"Sent special key to {session_name}:{window_name}")
        except Exception as e:
            logger.error(f"Failed to send special key to {session_name}:{window_name}: {e}")
            raise

    def get_history(
        self,
        session_name: str,
        window_name: str,
        tail_lines: Optional[int] = None,
        strip_escapes: bool = False,
        full_history: bool = False,
        visible_only: bool = False,
        join_wrapped: bool = False,
        input_pane: bool = False,
    ) -> str:
        """Get window history.

        Args:
            session_name: Name of tmux session
            window_name: Name of window in session
            tail_lines: Number of lines to capture from end (default: TMUX_HISTORY_LINES).
                NOTE this maps to capture-pane ``-S -N``, which starts N lines of
                HISTORY above the viewport and then includes the viewport — it is
                "viewport plus N lines of scrollback", not a viewport bounded to N rows.
            strip_escapes: If True, capture plain text without ANSI escape sequences
            full_history: If True, capture entire scrollback buffer (overrides tail_lines)
            visible_only: If True, capture exactly the currently rendered viewport
                (``-S 0``) and nothing from scrollback (overrides tail_lines/full_history)
            join_wrapped: If True, rows that tmux soft-wrapped at the pane width
                come back rejoined into the logical line the program wrote
                (``capture-pane -J``). A one-line message a CLI printed is one
                row whatever the pane width, instead of N rows split at the
                exact column -- often inside a word, as with codex's config
                rejection at CAO's default 220 columns (#967). ``-J`` also keeps
                trailing spaces, which the default capture trims.
            input_pane: If True, return ``""`` when a paste would reach another pane
                than the one read here, and only then: a capture without text gives a
                line break. A window is read in its first pane, and typed into in its
                active one. They can differ when a person has split it.

        Raises:
            ValueError: The session or window is genuinely gone.
            TmuxLookupError: The tmux listing could not be parsed, so we cannot
                say whether it is gone. This is the hot path for the parse race
                — the FIFO pipe-liveness watchdog probes panes through here on
                every tick, from every concurrent CAO session. The distinction
                matters: the watchdog must not conclude a worker's pane has
                stopped producing output (and a supervisor must not conclude
                the worker finished) because a listing failed to parse.
        """
        try:
            session = self._find_session(session_name)
            if not session:
                raise ValueError(f"Session '{session_name}' not found")

            # Use cmd to run capture-pane with -e (escape sequences) and -p (print) flags
            pane = self._resolve_pane(session, session_name, window_name, first=True, required=True)
            if pane is None:
                raise ValueError(f"Window '{window_name}' not found in session '{session_name}'")
            if input_pane and pane.pane_id != self._pane_id(session_name, window_name):
                return ""
            if visible_only:
                # "-S 0" starts at the first line of the visible pane (default -E
                # already ends at its last line): the rendered viewport, no scrollback.
                flags = ["-p", "-S", "0"]
            elif full_history:
                # "-S -" captures from the start of the scrollback buffer
                flags = ["-p", "-S", "-"]
            else:
                lines = tail_lines if tail_lines is not None else TMUX_HISTORY_LINES
                flags = ["-p", "-S", f"-{lines}"]
            if join_wrapped:
                flags = ["-J"] + flags
            if not strip_escapes:
                flags = ["-e"] + flags
            result = pane.cmd("capture-pane", *flags)
            # Join all lines with newlines to get complete output
            text = "\n".join(result.stdout) if result.stdout else ""
            if input_pane and not text:
                return "\n"  # a blank screen, or a failed capture: libtmux does not raise
            return text
        except Exception as e:
            logger.error(f"Failed to get history from {session_name}:{window_name}: {e}")
            raise

    def list_sessions(self) -> List[Dict[str, str]]:
        """List all tmux sessions.

        Raises:
            TmuxLookupError: The listing could not be parsed. Deliberately NOT
                degraded to an empty list — "we could not read the tmux server"
                must never look like "there are no sessions".
        """

        try:
            sessions: List[Dict[str, str]] = []
            for session in self._list_all_sessions():
                # Check if session has attached clients
                is_attached = len(getattr(session, "attached_sessions", [])) > 0

                session_name = session.name if session.name is not None else ""
                sessions.append(
                    {
                        "id": session_name,
                        "name": session_name,
                        "status": "active" if is_attached else "detached",
                    }
                )
            return sessions
        except TmuxLookupError:
            raise
        except Exception as e:
            logger.error(f"Failed to list sessions: {e}")
            return []

    def get_session_windows(self, session_name: str) -> List[Dict[str, str]]:
        """Get all windows in a session.

        Returns an empty list when the session is genuinely absent.

        Raises:
            TmuxLookupError: The listing could not be parsed — not the same
                thing as a session with no windows.
        """
        try:
            session = self._find_session(session_name)
            if not session:
                return []

            def read() -> List[Dict[str, str]]:
                windows: List[Dict[str, str]] = []
                for window in session.windows:
                    window_name = window.name if window.name is not None else ""
                    windows.append({"name": window_name, "index": str(window.index)})
                return windows

            return self._read_listing(f"list-windows for session '{session_name}'", read)
        except TmuxLookupError:
            raise
        except Exception as e:
            logger.error(f"Failed to get windows for session {session_name}: {e}")
            return []

    def kill_session(self, session_name: str) -> bool:
        """Kill tmux session, returning True only once it is CONFIRMED gone.

        Dispatching the kill is not the same as the session being gone: tmux
        reaps asynchronously, so ``session.kill()`` can return while the session
        is still listed. Session teardown treats True as proof the session is
        gone and only then drops the matching registry rows, so an optimistic
        True is exactly what lets tmux and the registry diverge (#498). Hence the
        bounded verification poll below.

        Returns False for BOTH "no such session" and "kill dispatched but not
        confirmed gone within the verify bound"; callers that need to tell those
        apart re-check existence themselves (see ``services/session_service.py``).

        A listing parse failure does NOT return False here: "we could not look"
        is not "nothing to kill", and swallowing it is exactly how a failed
        launch leaves a live session that blocks the retry. The kill is retried
        through the parse-free tmux CLI instead — and then verified like any
        other, so the fallback cannot report an unconfirmed kill as success.
        """
        _require_cao_session_name(session_name, "kill")
        # A window still linked into a browser view survives kill-session, so
        # the agent would keep running behind a "deleted" session. Views first.
        self.kill_web_views(session_name)
        try:
            session = self._find_session(session_name)
            if session is None:
                return False
            self._read_listing(f"kill-session '{session_name}'", session.kill)
        except TmuxLookupError as e:
            logger.warning(
                f"tmux listing failed while killing session {session_name}: {e} — "
                "falling back to the tmux CLI"
            )
            if not self._kill_via_cli(session_name):
                return False
        except Exception as e:
            logger.error(f"Failed to kill session {session_name}: {e}")
            return False

        return self._confirm_session_gone(session_name)

    def _confirm_session_gone(self, session_name: str) -> bool:
        """Poll, bounded, until tmux confirms ``session_name`` is gone.

        Confirmation uses ``session_exists_strict``, not ``session_exists``: a
        transient tmux/socket error during the poll must NOT be misread as
        "session gone". The strict check raises ``TmuxLookupError`` on an
        unanswerable lookup, which returns False here — so a kill is never
        reported as confirmed while the session may still be alive.

        Returns True only on a CONFIRMED absence.
        """
        start = time.monotonic()
        deadline = start + self._KILL_SESSION_VERIFY_TIMEOUT_SECONDS
        while True:
            try:
                still_here = self.session_exists_strict(session_name)
            except TmuxLookupError as e:
                logger.error(
                    f"Could not confirm tmux session {session_name} is gone after "
                    f"kill_session: {e}"
                )
                return False
            if not still_here:
                logger.info(f"Killed tmux session: {session_name}")
                return True
            if time.monotonic() >= deadline:
                # Elapsed time helps diagnose a false negative: on a heavily
                # loaded host tmux can take longer than the bound to reap a
                # session that kill() did dispatch, so a caller re-run will
                # typically then see it gone.
                elapsed = time.monotonic() - start
                logger.error(
                    f"Tmux session {session_name} still exists {elapsed:.2f}s after kill_session"
                )
                return False
            time.sleep(self._KILL_SESSION_VERIFY_INTERVAL_SECONDS)

    def kill_window(self, session_name: str, window_name: str) -> bool:
        """Kill a specific tmux window within a session.

        Like ``kill_session``, a listing parse failure falls back to the
        parse-free tmux CLI rather than reporting "nothing to kill".
        """
        _require_cao_session_name(session_name, "kill a window in")
        try:
            session = self._find_session(session_name)
            if not session:
                return False
            window = self._find_window(session, session_name, window_name)
            if window is None:
                pane = self._find_marked_pane(session, session_name, window_name)
                if pane is None:
                    return False
                self._read_listing(f"kill-pane '{session_name}:{window_name}'", pane.kill)
                logger.info(f"Killed tmux pane: {session_name}:{window_name}")
                return True
            self._read_listing(f"kill-window '{session_name}:{window_name}'", window.kill)
            logger.info(f"Killed tmux window: {session_name}:{window_name}")
            return True
        except TmuxLookupError as e:
            logger.warning(
                f"tmux listing failed while killing window {session_name}:{window_name}: {e} — "
                "falling back to the tmux CLI"
            )
            return self._kill_via_cli(session_name, window_name)
        except Exception as e:
            logger.error(f"Failed to kill window {session_name}:{window_name}: {e}")
            return False

    # ── Exact-identity teardown ──────────────────────────────────────────
    #
    # `kill_window` above addresses its target by session/window NAME. Those
    # names are reused: a retained deferred-init tombstone routinely shares its
    # window name with a later, unrelated replacement, and killing "the window
    # called X" would destroy that replacement. The methods below match on the
    # terminal id stamped at creation instead, so teardown can answer "is THIS
    # terminal still there?" rather than "is something called that there?".

    @staticmethod
    def _read_scoped_option(target: Union[Window, Pane], scope: str) -> Optional[str]:
        """Read this target's own ``@cao_terminal_id`` (``-w``/``-p``), or None.

        Read through ``show-options`` rather than the libtmux accessor, for the
        same two reasons as ``_pane_mark``: that accessor RAISES for an object
        carrying no value, and it hands back CONVERTED values, so a terminal id
        that looks numeric (or like ``on``) stops matching itself. Without
        ``-A`` we see only what this object sets itself, so its window's or the
        session's value never answers for it.
        """
        prefix = f"{TERMINAL_ID_OPTION} "
        result = target.cmd("show-options", scope)
        if result.returncode != 0 or result.stderr:
            raise TmuxLookupError("Could not read exact terminal identity from tmux options")
        for line in result.stdout or []:
            if line.startswith(prefix):
                return str(line[len(prefix) :])
        return None

    def _sessions_for_identity_scan(self, session_name: Optional[str]) -> Optional[List[Session]]:
        """Sessions to search for a terminal id, or None when the hint is absent.

        ``None`` is the only "positively gone" answer here: it means the hinted
        session does not exist, so no pane inside it can carry the id.

        In libtmux 0.70.0, ``Server.sessions`` swallows
        ``(LibTmuxException, OSError)`` (re-raising ``TmuxCommandTimeout``, not
        ``ValueError``) and returns an empty ``QueryList``, which would make a
        failed ``list-sessions`` look identical to a dead server or gone session.
        (``Session.windows`` does not swallow exceptions.) Check
        ``_list_session_names_strict`` first (and re-check if libtmux comes back
        empty for a name tmux just listed) so a listing failure fails closed.

        Raises:
            TmuxLookupError: The session listing failed or could not be parsed.
        """
        names = self._list_session_names_strict("which tmux sessions exist")
        if session_name:
            if session_name not in names:
                return None
            session = self._find_session(session_name)
            if session is None:
                # Either the session vanished between calls or libtmux swallowed
                # a listing error. Re-check strictly rather than guessing absent.
                if session_name not in self._list_session_names_strict(
                    f"whether tmux session '{session_name}' exists"
                ):
                    return None
                raise TmuxLookupError(
                    f"tmux session '{session_name}' exists but could not be read via libtmux"
                )
            return [session]
        # Browser views link the agent's own window, so scanning them would find
        # the same terminal id twice and refuse the cleanup as ambiguous.
        expected = [name for name in names if not is_web_view_session(name)]
        if not expected:
            return []
        sessions = [
            session
            for session in self._list_all_sessions()
            if not is_web_view_session(session.name)
        ]
        if not sessions:
            remaining = [
                name
                for name in self._list_session_names_strict("which tmux sessions exist")
                if not is_web_view_session(name)
            ]
            if remaining:
                raise TmuxLookupError(
                    "tmux reported live session(s) but libtmux returned an empty session list"
                )
        return sessions

    def _scan_terminal_identity(
        self,
        sessions: List[Session],
        terminal_id: str,
        hint_window_name: Optional[str],
    ) -> Tuple[List[Tuple[str, Union[Window, Pane]]], bool]:
        """Find every tmux object in ``sessions`` carrying ``terminal_id``.

        Returns ``(matches, ambiguous)`` where ``matches`` are ``(kind, object)``
        pairs whose own ``@cao_terminal_id`` equals ``terminal_id``. More than
        one match means the id is ambiguous and must not be acted on.

        ``ambiguous`` is True when an object sits at the caller's
        ``hint_window_name`` while carrying NO terminal id at all — either a
        terminal created before the id was stamped, or a foreign object this
        backend cannot attribute. Absence is only provable when neither case
        holds, which is what keeps a pre-identity terminal from being reported
        as gone and torn down as if it were.

        Raises:
            TmuxLookupError: A listing needed for the scan could not be parsed.
        """
        matches: List[Tuple[str, Union[Window, Pane]]] = []
        ambiguous = False
        for session in sessions:
            windows = self._read_listing(
                "list-windows for an identity scan",
                lambda: list(session.windows),
            )
            for window in windows:
                window_id = self._read_scoped_option(window, "-w")
                if window_id == terminal_id:
                    matches.append(("window", window))
                elif window_id is None and hint_window_name and window.name == hint_window_name:
                    ambiguous = True
                panes = self._read_listing(
                    "list-panes for an identity scan",
                    lambda: list(window.panes),
                )
                for pane in panes:
                    pane_id = self._read_scoped_option(pane, "-p")
                    if pane_id == terminal_id:
                        matches.append(("pane", pane))
                    elif (
                        pane_id is None
                        and hint_window_name
                        and self._pane_mark(pane) == hint_window_name
                    ):
                        ambiguous = True
        return matches, ambiguous

    def cleanup_terminal_exact(
        self,
        terminal_id: str,
        session_name: Optional[str] = None,
        window_name: Optional[str] = None,
        *,
        close: bool = True,
    ) -> TerminalCleanupResult:
        """Close the exact tmux object owned by ``terminal_id`` and confirm it.

        Identity comes from the ``@cao_terminal_id`` option stamped at creation,
        never from the reusable session/window name, so a replacement that took
        over the old terminal's name is never touched. ``session_name`` and
        ``window_name`` only narrow the search and detect the pre-identity case.

        ``ABSENT`` needs positive proof: either the hinted session is gone, or a
        readable scan found no object carrying the id AND found nothing
        unattributed sitting at the hint. ``UNKNOWN`` covers an unreadable
        listing, an id that resolves to more than one live object, and a close
        that could not be confirmed. ``DELETED`` is returned only after the
        post-close scan confirms the id is gone.
        """
        if not terminal_id:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                "no terminal id to prove identity with",
            )

        try:
            sessions = self._sessions_for_identity_scan(session_name)
        except TmuxLookupError as e:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"could not list tmux sessions: {e}",
            )
        except Exception as e:  # noqa: BLE001 — an unreadable scan is not absence
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"could not list tmux sessions: {e}",
            )

        if sessions is None:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.ABSENT,
                f"session '{session_name}' is gone; no pane in it can carry {terminal_id}",
            )

        try:
            matches, ambiguous = self._scan_terminal_identity(sessions, terminal_id, window_name)
        except TmuxLookupError as e:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"could not read tmux identity for {terminal_id}: {e}",
            )
        except Exception as e:  # noqa: BLE001 — an unreadable scan is not absence
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"could not read tmux identity for {terminal_id}: {e}",
            )

        if len(matches) > 1:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"{len(matches)} tmux objects carry terminal id {terminal_id}; "
                "refusing to close an ambiguous identity",
            )
        if matches:
            kind, target = matches[0]
            if not close:
                return TerminalCleanupResult(
                    TerminalCleanupOutcome.STILL_PRESENT,
                    f"{kind} carrying {terminal_id} is present; close not requested",
                )
            try:
                self._read_listing(f"kill-{kind} for terminal {terminal_id}", target.kill)
            except TmuxLookupError as e:
                return TerminalCleanupResult(
                    TerminalCleanupOutcome.UNKNOWN,
                    f"could not close the {kind} carrying {terminal_id}: {e}",
                )
            except Exception as e:  # noqa: BLE001 — a close that raised has not happened
                return TerminalCleanupResult(
                    TerminalCleanupOutcome.STILL_PRESENT,
                    f"closing the {kind} carrying {terminal_id} failed: {e}",
                )
            try:
                after = self._sessions_for_identity_scan(session_name)
                remaining: List[Tuple[str, Union[Window, Pane]]] = []
                if after is not None:
                    remaining, _ = self._scan_terminal_identity(after, terminal_id, None)
            except Exception as e:  # noqa: BLE001 — closed, but unconfirmed is not DELETED
                return TerminalCleanupResult(
                    TerminalCleanupOutcome.UNKNOWN,
                    f"closed the {kind} carrying {terminal_id} but could not confirm "
                    f"it is gone: {e}",
                )
            if remaining:
                return TerminalCleanupResult(
                    TerminalCleanupOutcome.STILL_PRESENT,
                    f"{kind} carrying {terminal_id} is still present after the close",
                )
            return TerminalCleanupResult(
                TerminalCleanupOutcome.DELETED,
                f"closed the exact {kind} carrying {terminal_id}",
            )

        if ambiguous:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"no tmux object carries terminal id {terminal_id}, but "
                f"'{window_name}' is occupied by an object with no terminal id; "
                "cannot prove absence",
            )
        return TerminalCleanupResult(
            TerminalCleanupOutcome.ABSENT,
            f"no tmux object carries terminal id {terminal_id}",
        )

    def adopt_terminal_window(self, terminal_id: str, session_name: str, window_name: str) -> None:
        """Stamp ``terminal_id`` on the one window named ``window_name`` (#663).

        Recovery for a window an operator recreated by hand (for example after
        a reboot) for an existing terminal row: it runs the right agent but
        carries no ``@cao_terminal_id``, so exact identity cannot prove it is
        that terminal's and re-attach refuses it. The caller decides that it is
        (an explicit operator request); this only refuses what is provably
        wrong.

        Only window-spawned terminals can be adopted: a ``spawn_mode=pane``
        terminal's name is a pane mark, and that case is refused.

        Raises:
            ValueError: The session is gone, the name resolves to no window or
                to several, the name is a pane-spawned terminal's mark, the
                window or one of its panes already carries a different terminal
                id, or some object already carries ``terminal_id``.
            TmuxLookupError: A listing could not be read.
        """
        if not terminal_id:
            raise ValueError("no terminal id to stamp")
        session = self._find_session(session_name)
        if session is None:
            raise ValueError(f"Session '{session_name}' not found")
        all_sessions = self._sessions_for_identity_scan(None) or []
        carriers, _ = self._scan_terminal_identity(all_sessions, terminal_id, None)
        if carriers:
            raise ValueError(f"{len(carriers)} tmux object(s) already carry {terminal_id}")
        windows = self._read_listing(
            f"list-windows for adopting '{window_name}'",
            lambda: [w for w in session.windows if w.name == window_name],
        )
        if not windows and self._find_marked_pane(session, session_name, window_name):
            # spawn_mode=pane: the row's name is a pane mark, not a window
            # name, and adopting a pane is not supported.
            raise ValueError(
                f"'{window_name}' in '{session_name}' is a pane-spawned terminal; "
                "adopt supports window-spawned terminals only"
            )
        if len(windows) != 1:
            raise ValueError(
                f"expected exactly one window named '{window_name}' in '{session_name}', "
                f"found {len(windows)}"
            )
        window = windows[0]
        stamped = self._read_scoped_option(window, "-w")
        if stamped is not None:
            raise ValueError(f"window '{window_name}' already carries terminal id {stamped}")
        panes = self._read_listing(
            f"list-panes for adopting '{window_name}'", lambda: list(window.panes)
        )
        for pane in panes:
            pane_id = self._read_scoped_option(pane, "-p")
            if pane_id is not None:
                raise ValueError(f"a pane of '{window_name}' already carries terminal id {pane_id}")
        window.set_option(TERMINAL_ID_OPTION, terminal_id)
        logger.info(
            "Adopted window %s:%s for terminal %s (stamped %s)",
            session_name,
            window_name,
            terminal_id,
            TERMINAL_ID_OPTION,
        )

    def session_exists(self, session_name: str) -> bool:
        """Check if session exists.

        A listing parse failure must not answer False: callers use this both to
        decide a session is gone AND to guard against creating a duplicate, so
        a wrong False is the worst possible answer. On a parse failure we ask
        tmux directly (``has-session``), which needs no listing parse.

        Still LENIENT about everything else: any other lookup error collapses to
        False ("assume absent"). Fine for best-effort callers (status/UI, the
        duplicate-name guard), but NOT for teardown confirmation, where a
        transient socket error must not read as "gone" — use
        ``session_exists_strict`` there (#498).

        Raises:
            TmuxLookupError: The listing could not be parsed AND the direct
                probe could not answer either — genuinely unknown.
        """
        try:
            return self._find_session(session_name) is not None
        except TmuxLookupError:
            logger.warning(
                "tmux listing failed for session %s — probing with `tmux has-session`",
                session_name,
            )
            exists = self._has_session_via_cli(session_name)
            if exists is None:
                raise
            return exists
        except Exception:
            return False

    def session_exists_strict(self, session_name: str) -> bool:
        """Check if a session exists, RAISING when the lookup cannot be answered.

        Unlike ``session_exists``, this never collapses a query error into
        "absent": a live session returns True, a confirmed absence returns False,
        and an inability to tell raises ``TmuxLookupError`` — the only exception
        type this method lets out. Teardown depends on that third case existing —
        it deletes registry rows only once tmux is provably gone, so "couldn't
        tell" reaching it as False is precisely how rows get dropped from under a
        live session (#498).

        Why this does NOT go through ``self.server.sessions``: in libtmux
        0.70.0, ``Server.sessions`` swallows ``(LibTmuxException, OSError)``
        (re-raising ``TmuxCommandTimeout``, not ``ValueError``) and returns an
        empty ``QueryList``. (``Session.windows`` does not swallow exceptions.)
        A transient socket or tmux failure therefore yields an EMPTY QueryList,
        indistinguishable from a server with no sessions, and the lookup on it
        reports a clean absence. Any strict check built on that property fails
        OPEN by construction, no matter how its own exceptions are handled. So we
        issue the query ourselves through ``Server.cmd`` (which runs the tmux
        subprocess and exposes ``returncode``/``stderr`` without swallowing
        anything) and classify the outcome.

        **False is only ever returned on positive evidence of absence:**

        * exit 0 and the name is not in the list — the list is authoritative;
          membership is an exact string match against ``#{session_name}``, with no
          tmux target-syntax parsing involved, so no prefix or ``=``/``:`` quoting
          subtleties. Matches the old ``sessions.get(session_name=...)``.
        * the kernel refused the connection to the socket path (ECONNREFUSED,
          ``_NO_SERVER_STDERR_MARKERS``) — the path resolved and nothing is
          listening, so there is no server and therefore no session.
        * the socket path does NOT exist (ENOENT, ``_SOCKET_MISSING_STDERR_MARKERS``)
          **and** ``_tmux_server_liveness`` finds no tmux server bound to it. The
          extra check is load-bearing: a server keeps serving its socket after the
          path is unlinked (tmp-cleaners do this; ``kill -USR1 <pid>`` recovers),
          and that produces stderr byte-identical to a socket that never existed.
          Concluding absence from the message alone declared live sessions dead —
          the fail-open this check exists to prevent.

        Everything else raises: permission denied, a path that cannot be resolved
        at all (ENOTDIR, ENAMETOOLONG), an unrecognised message, a nonzero exit
        with no message, a missing socket whose server liveness cannot be
        established, or any unexpected exception from the tmux call itself.

        **What this does NOT guarantee.** The check reaches the server only
        through its socket PATH, so it cannot see a server the path no longer
        leads to:

        * If the path is unlinked and then re-created — by a second tmux server,
          or by an unrelated file or directory — ``list-sessions`` answers about
          the NEW object and reports the original server's sessions absent. (On
          tmux 3.2a a plain file at the path even yields ECONNREFUSED, i.e. the
          confirmed-absence branch above.) No check built on the socket path can
          detect that; it needs a server identity CAO does not record.
        * ``/proc/net/unix`` is per network namespace, so a server holding the
          unlinked socket from another netns reads as absent (it is also
          unreachable from here). The lsof detector has the analogous blind spot:
          unprivileged lsof cannot inspect other users' processes, so a socket
          bound by ANOTHER user's tmux server can read as absent. CAO's own
          server always runs as the same user.
        * Where no socket table can be read at all the liveness probe falls back
          to the process table and answers UNKNOWN for any tmux process it cannot
          attribute to the path. That fails CLOSED, but it means an unrelated
          tmux server can block reconciliation of a dead server's rows on such a
          host. This is now the rare case (no ``/proc/net/unix`` AND no usable
          ``lsof``); in fixup 5 it was every non-Linux host, which blocked
          teardown there permanently.
        * The stderr tables are tmux-version-dependent (see the comment on them).
          Wording from a build we do not recognise lands in the raise branch: a
          loud, non-destructive, re-runnable teardown FAILURE rather than a silent
          false success.

        Behaviour above measured on private sockets against tmux 3.2a / libtmux
        0.51.0 on Linux 6.1 (this repo's dev environment) with BOTH socket-table
        detectors, and, for the stderr wording, tmux 3.7b in fixup 4. The macOS
        lsof behaviour is the reviewer's measurement on macOS; no other BSD has
        been exercised.
        """
        try:
            return self._classify_session_lookup(session_name)
        except TmuxLookupError:
            raise
        except Exception as exc:
            # The tmux call itself can fail in ways that are not about the
            # session (no tmux binary, OSError spawning it). Callers handle
            # exactly one type, so translate rather than leak: both call sites
            # already turn TmuxLookupError into the fail-CLOSED outcome.
            raise TmuxLookupError(
                f"could not determine whether tmux session '{session_name}' exists: "
                f"the lookup itself failed with {type(exc).__name__}: {exc}"
            ) from exc

    def _list_session_names_strict(self, description: str) -> List[str]:
        """List live tmux session names, returning ``[]`` only on confirmed no-server.

        Uses ``Server.cmd`` directly because in libtmux 0.70.0,
        ``Server.sessions`` swallows ``(LibTmuxException, OSError)``
        (re-raising ``TmuxCommandTimeout``, not ``ValueError``) and returns an
        empty ``QueryList``. (``Session.windows`` does not swallow exceptions.)
        Raises ``TmuxLookupError`` whenever ``list-sessions`` fails without
        positive evidence that no server is listening.
        """
        result = self.server.cmd("list-sessions", "-F", "#{session_name}")

        if result.returncode == 0:
            return [str(line) for line in result.stdout]

        stderr_lines = [str(line) for line in result.stderr]
        stderr = " ".join(stderr_lines)
        lowered = stderr.lower()

        if any(marker in lowered for marker in _NO_SERVER_STDERR_MARKERS):
            return []

        if any(marker in lowered for marker in _SOCKET_MISSING_STDERR_MARKERS):
            socket_path = _connect_error_socket_path(stderr_lines)
            if socket_path is not None:
                liveness = _tmux_server_liveness(socket_path)
                if liveness == _SERVER_ABSENT:
                    return []
                verdict = (
                    "a tmux server is still bound to it"
                    if liveness == _SERVER_ALIVE
                    else "whether a tmux server is still bound to it cannot be "
                    "determined on this host"
                )
                raise TmuxLookupError(
                    f"could not determine {description}: the tmux socket {socket_path} "
                    f"is gone from the filesystem and {verdict}, so the session may be "
                    "alive. A tmp-cleaner unlinking the socket does this; "
                    "`kill -USR1 <server-pid>` makes the server recreate it."
                )

        raise TmuxLookupError(
            f"could not determine {description}: "
            f"list-sessions exited {result.returncode} "
            f"({stderr or 'no error output'})"
        )

    def _classify_session_lookup(self, session_name: str) -> bool:
        """``session_exists_strict`` without the exception normalisation."""
        return session_name in self._list_session_names_strict(
            f"whether tmux session '{session_name}' exists"
        )

    def get_pane_working_directory(self, session_name: str, window_name: str) -> Optional[str]:
        """Get the current working directory of a pane.

        Returns None when it cannot be determined — including on a listing
        parse failure. None already means "unknown" for this method (it is what
        an absent session/window returns too), so there is no "gone" claim to
        get wrong; the failure is logged rather than raised.
        """
        try:
            session = self._find_session(session_name)
            if not session:
                return None

            pane = self._resolve_pane(session, session_name, window_name)
            if pane:
                # Get pane_current_path from tmux
                result = pane.cmd("display-message", "-p", "#{pane_current_path}")
                if result.stdout:
                    return result.stdout[0].strip()
            return None
        except Exception as e:
            logger.error(f"Failed to get working directory for {session_name}:{window_name}: {e}")
            return None

    def get_pane_current_command(self, session_name: str, window_name: str) -> Optional[str]:
        """Get the current foreground command running in a pane.

        Returns None when it cannot be determined, including on a listing parse
        failure. Callers treat None as "the provider still runs":
        ``_pane_is_bracketed_paste_incompatible`` then assumes a real TUI, the
        pre-existing safe default, and the exit checks of the codex, kiro_cli,
        and omp providers find no shell. So there is no "gone" claim to get
        wrong here either.

        tmux names the foreground process of the pane's own tty. A shell
        startup file can replace that process with a PTY proxy, which runs the
        real shell on a second tty: the shell integration of Kiro CLI execs
        ``zsh (kiro-cli-term)`` from ``~/.zshrc``. tmux then reports ``zsh``
        for the life of the pane, whatever runs in it, and each caller reads
        "the provider exited to a shell". ``send_keys`` then drops the
        bracketed-paste wrap, so the TUI submits a multi-line message one line
        at a time, and the Codex provider reports ERROR. So when tmux reports a
        shell, look through a proxy to the program on the inner tty.
        """
        try:
            session = self._find_session(session_name)
            if not session:
                return None
            pane = self._resolve_pane(session, session_name, window_name)
            if pane:
                result = pane.cmd("display-message", "-p", "#{pane_current_command}\t#{pane_pid}")
                if result.stdout:
                    command, _, pane_pid = result.stdout[0].partition("\t")
                    command = command.strip()
                    pane_pid = pane_pid.strip()
                    if command in BRACKETED_PASTE_INCOMPATIBLE_SHELLS and pane_pid.isdigit():
                        return _command_inside_pty_proxy(int(pane_pid)) or command
                    return command
            return None
        except Exception as e:
            logger.error(f"Failed to get pane command for {session_name}:{window_name}: {e}")
            return None

    @staticmethod
    def _pipe_pane_command(file_path: str) -> str:
        """The ``pipe-pane -o`` command: our FIFO writer, not ``cat >> path``.

        ``cat >>`` opens the path with ``O_CREAT | O_APPEND`` and follows
        symlinks, so a symlink or regular file swapped in at the FIFO path
        received the pane's output. ``utils/fifo_writer.py`` opens with
        ``O_NOFOLLOW``, confirms the descriptor is a FIFO, and only then copies
        stdin into it. It is standard-library only, run by file path, and
        started with ``-I -S`` (isolated mode, no ``site``): nothing from the
        environment or a user site-packages is imported. tmux runs the command
        through ``sh -c`` on the same host as the server; measured that way the
        writer starts in ~37 ms against ~19 ms for ``cat``, about 15-20 ms more
        per pipe-pane attach or liveness re-arm. The interpreter running
        cao-server is the one to name, by absolute path; PATH does not matter.
        """
        interpreter = sys.executable or "python3"
        return " ".join(
            shlex.quote(part)
            for part in (interpreter, "-I", "-S", fifo_writer.__file__, str(file_path))
        )

    def pipe_pane(self, session_name: str, window_name: str, file_path: str) -> None:
        """Start piping pane output to the FIFO at ``file_path``.

        Args:
            session_name: Tmux session name
            window_name: Tmux window name
            file_path: Absolute path to the FIFO (must already exist as a FIFO;
                the writer refuses anything else at that path)

        Raises:
            ValueError: The session or window is genuinely gone.
            TmuxLookupError: The tmux listing could not be parsed. Raised rather
                than swallowed so the pipe-liveness watchdog's re-arm is retried
                instead of being recorded as a permanent failure.
        """
        try:
            session = self._find_session(session_name)
            if not session:
                raise ValueError(f"Session '{session_name}' not found")

            pane = self._resolve_pane(session, session_name, window_name, required=True)
            if pane:
                pane.cmd("pipe-pane", "-o", self._pipe_pane_command(file_path))
                logger.info(f"Started pipe-pane for {session_name}:{window_name} to {file_path}")
        except Exception as e:
            logger.error(f"Failed to start pipe-pane for {session_name}:{window_name}: {e}")
            raise

    def stop_pipe_pane(self, session_name: str, window_name: str) -> None:
        """Stop piping pane output.

        Args:
            session_name: Tmux session name
            window_name: Tmux window name

        Raises:
            ValueError: The session or window is genuinely gone.
            TmuxLookupError: The tmux listing could not be parsed.
        """
        try:
            session = self._find_session(session_name)
            if not session:
                raise ValueError(f"Session '{session_name}' not found")

            pane = self._resolve_pane(session, session_name, window_name, required=True)
            if pane:
                pane.cmd("pipe-pane")
                logger.info(f"Stopped pipe-pane for {session_name}:{window_name}")
        except Exception as e:
            logger.error(f"Failed to stop pipe-pane for {session_name}:{window_name}: {e}")
            raise


# Module-level singleton
tmux_client = TmuxClient()
