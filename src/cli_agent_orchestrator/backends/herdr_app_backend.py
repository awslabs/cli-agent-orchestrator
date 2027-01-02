"""HerdrAppBackend: TerminalBackend on herdr-core, shown in the Herdr app.

Each CAO session is one Herdr space and each CAO terminal one tab. Placement
uses the app's documented labels (herdr-app defaults/AGENTS.md: "A terminal
with those labels shows up there ... An id Herdr doesn't know becomes a new
space or tab"). Names are set with a version-checked write to the core's
``herdr-app`` layout document, the only place they live.
"""

import copy
import hashlib
import itertools
import logging
import os
import secrets
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple

from cli_agent_orchestrator.backends.base import (
    HistoryUnavailableError,
    InputNotSentError,
    TerminalBackend,
    TerminalBackendError,
    TerminalCleanupOutcome,
    TerminalCleanupResult,
    TerminalNotFoundError,
    TerminalReplyTimeoutError,
    answer_wanted,
    only_looking,
)
from cli_agent_orchestrator.clients.hc_rpc import (
    CALLER_CORE_ENV,
    HcNotSentError,
    HcProtocolError,
    HcRpcClient,
    HcRpcError,
    hc_binary,
    hc_env,
)
from cli_agent_orchestrator.constants import HC_READ_MAX_LINES
from cli_agent_orchestrator.models.terminal import TerminalStatus

logger = logging.getLogger(__name__)

LAYOUT_DOC = "herdr-app"
DOC_WRITE_ATTEMPTS = 5
DOC_RETRY_DELAY_S = 0.1
MANAGED = {"cao.managed": "1"}
# How many workers a terminal waits on (open delegation edges); absent when none.
WAITING_LABEL = "cao.waiting"
# Keys a caller of create_session/create_window may not set through extra_labels:
# placement (herdr.*), CAO's own identity labels, and the label CAO keeps current.
RESERVED_LABEL_KEYS = frozenset(
    {"cao.managed", "cao.home", "cao.terminal_id", "cao.session", "cao.window", WAITING_LABEL}
)
RPC_TIMEOUT_S = 10.0
# A label write is best-effort and the sweep repairs a missed one, so its RPCs
# give up well before RPC_TIMEOUT_S.
WAITING_RPC_TIMEOUT_S = 2.0
# The most a terminal's cao.waiting shows: the window reads 1 to 999 only.
WAITING_MAX = 999
# herdr-core error kinds that answer terminal.send before typing anything: a
# send waiting on a fresh terminal's output gives `unavailable` (see the
# comment above INPUT_TIMEOUT_S), and bad parameters are rejected before
# input.rs types. A missing terminal has nothing to type into.
_NOTHING_TYPED_KINDS = frozenset({"unavailable", "invalid_params", "not_found"})
# herdr-core types terminal.send and terminal.keys only once 3 s have passed
# since a person's last key in that terminal (HC_QUIET_MS; no wait if nobody
# typed), and terminal.send also waits for their unfinished draft (up to 60 s
# after that key, HC_DRAFT_MS). During a terminal's first 10 s a send also waits
# up to 5 s for its output to settle (else `unavailable`, nothing typed), and
# after typing it waits up to 5 s for an agent that reports status to start
# before it answers (input.rs type_in, settle, send_message). 90 s covers it.
INPUT_TIMEOUT_S = 90.0
# herdr-core scrolls a full-screen app to read its history, and holds the terminal's input
# queue until the view is back: up to about 502 s for 500 lines, also when the caller is
# gone (stitch.rs put_back). Reads, sends and keys wait behind it. So a history read without
# an answer marks the terminal: no history read and no input, for at most this long.
HISTORY_MARK_MAX_S = 600.0
# The pause before each try that finds out if history reads work again. Only one is under
# way at a time: it waits behind the stuck read.
HISTORY_TRY_EVERY_S = 5.0
# After a hang, whoever needs the history or types goes before those who only look: otherwise
# a slow read of theirs could set the mark again and again. Longer than the inbox sweep (30 s).
HISTORY_FIRST_S = 45.0
# One history read may take about 25 s without a hang. Those who go first wait that long.
HISTORY_SLOW_READ_S = 30.0
# hc key names for characters that are not their own name (hc 0.1.21).
_CHAR_KEY_NAMES = {" ": "space"}

# No "error": herdr-core keeps a terminal at `error` after a failed turn while
# the agent is back at its prompt (seen live with kiro-cli 3.3.0), and ERROR
# makes terminal_service refuse every later input. Unmapped, the provider's
# screen analysis decides, as on the herdr TUI backend.
HC_STATUS_TO_TERMINAL_STATUS: Dict[str, TerminalStatus] = {
    "working": TerminalStatus.PROCESSING,
    "blocked": TerminalStatus.WAITING_USER_ANSWER,
    "done": TerminalStatus.COMPLETED,
    "idle": TerminalStatus.IDLE,
}


def cao_home_label() -> str:
    """This server's identity among cao-servers sharing a core: the first 16 hex
    of the SHA-256 of its resolved CAO home directory (``CAO_HOME_DIR``). Two
    servers with different homes have separate databases, so neither may see,
    reconcile, or kill the other's terminals."""
    from cli_agent_orchestrator import constants

    home = Path(constants.CAO_HOME_DIR).resolve()
    return hashlib.sha256(str(home).encode("utf-8")).hexdigest()[:16]


def space_id_for(session_name: str) -> str:
    """Stable Herdr space id for a CAO session (no storage needed)."""
    return "sp" + hashlib.sha256(f"cao:{session_name}".encode("utf-8")).hexdigest()[:32]


def _is_reserved_label(key: str) -> bool:
    """Whether ``extra_labels`` may not set ``key``: placement or CAO identity."""
    return key.startswith("herdr.") or key in RESERVED_LABEL_KEYS


def _terminals_in(node: Any) -> List[str]:
    """Terminal addresses in a tab's split tree."""
    if not isinstance(node, dict):
        return []
    content = node.get("content")
    found = [content["terminal"]] if isinstance(content, dict) and "terminal" in content else []
    for child in node.get("children") or []:
        found.extend(_terminals_in(child))
    return found


def _is_provider_session_key(key: str) -> bool:
    """Provider-session variables (``CLAUDECODE``, ``CODEX_*``...) of the process
    that starts the core. Every terminal inherits the core's environment, and
    these make an agent CLI think it is nested in another session. Same prefixes
    and allowlist tmux keeps out of its sessions; the operator's own ``PATH`` and
    friends stay."""
    from cli_agent_orchestrator.clients.tmux import TmuxClient

    if key in TmuxClient._BLOCKED_PREFIX_ALLOWLIST:
        return False
    return key.startswith(TmuxClient._BLOCKED_ENV_PREFIXES)


def _goes_last() -> bool:
    return only_looking.get() and not answer_wanted.get()


class _Line:
    """One terminal's turn for a history read or for input. ``stuck`` is the mark."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._busy = False
        self.stuck = False
        self.wanted = False  # somebody who doesn't only look was refused
        self.terminal_id: Optional[str] = None  # CAO's id, known once it was marked
        self._first_until = 0.0

    def take(self, timeout: float) -> bool:
        """Wait for the turn, or raise. True in the time after a hang (``HISTORY_FIRST_S``)."""
        looking = _goes_last()
        if only_looking.get():
            timeout = 0
        with self._cond:
            self._cond.wait_for(lambda: self.stuck or not self._busy, timeout)
            first = time.monotonic() < self._first_until
            if self.stuck or self._busy or (looking and first):
                self.wanted = self.wanted or (self.stuck and not looking)
                raise HistoryUnavailableError()
            self._busy = True
            return first

    def mark(self, terminal_id: Optional[str]) -> None:
        with self._cond:
            self.terminal_id = terminal_id
            self.stuck, self.wanted = True, not _goes_last()
            self._cond.notify_all()

    def free(self, after_hang: bool = False) -> None:
        with self._cond:
            if after_hang and self.wanted:
                self._first_until = time.monotonic() + HISTORY_FIRST_S
            self._busy = self.stuck = False
            self._cond.notify_all()


class HerdrAppBackend(TerminalBackend):
    """TerminalBackend for the Herdr app (herdr-core)."""

    def __init__(
        self,
        herdr_app_session: str = "cao",
        client: Optional[HcRpcClient] = None,
        input_client_factory: Optional[Callable[[], HcRpcClient]] = None,
        read_client_factory: Optional[Callable[[], HcRpcClient]] = None,
    ) -> None:
        self._session = herdr_app_session
        self._client = client
        # Input gets one connection per terminal address, opened on first use.
        # herdr-core answers a plain connection one request at a time and can
        # hold terminal.send for up to 60 s while a person has a draft in that
        # terminal (input.rs ``type_in``); the core itself queues input per
        # terminal, so a connection per terminal is the most concurrency it
        # offers. On one shared connection, a draft in terminal A would hold
        # input to every other terminal. An injected ``client`` with no factory
        # (tests) doubles as every terminal's input client and is never closed.
        if input_client_factory is None and client is None:
            input_client_factory = lambda: HcRpcClient(self._session)  # noqa: E731
        # History reads have connections of their own, each used by one read at a
        # time, so a read that hangs holds no other terminal.
        if read_client_factory is None and client is None:
            read_client_factory = lambda: HcRpcClient(self._session)  # noqa: E731
        self._read_factory = read_client_factory
        self._readers: List[HcRpcClient] = []  # idle ones
        self._lines: Dict[str, _Line] = {}
        self._input_factory = input_client_factory
        self._inputs: Dict[str, Tuple[HcRpcClient, int]] = {}
        self._input_epoch = itertools.count()
        self._input_lock = threading.Lock()
        self._home = cao_home_label()
        self._managed = {**MANAGED, "cao.home": self._home}
        self._waiting_failing = False  # inside a run of failed cao.waiting writes
        self._connect()

    def _connect(self) -> None:
        from cli_agent_orchestrator.backends.factory import ConfigurationError

        if self._client is None:
            self._client = HcRpcClient(self._session)
            self._client.start_server(drop_env=_is_provider_session_key)
        try:
            self._client.hello()
        except HcProtocolError as exc:
            raise ConfigurationError(str(exc)) from exc

    @property
    def herdr_app_session(self) -> str:
        return self._session

    @property
    def home_label(self) -> str:
        """Value of this server's ``cao.home`` label."""
        return self._home

    def _call(self, method: str, _timeout: float = RPC_TIMEOUT_S, **params: Any) -> Any:
        assert self._client is not None
        return self._client.call(method, params, timeout=_timeout)

    def _input(self, address: str) -> HcRpcClient:
        """Terminal ``address``'s input connection, opened on first use."""
        if self._input_factory is None:
            assert self._client is not None
            return self._client
        with self._input_lock:
            entry = self._inputs.get(address)
            if entry is None:
                entry = (self._input_factory(), next(self._input_epoch))
                self._inputs[address] = entry
            return entry[0]

    def _input_call(self, address: str, method: str, **params: Any) -> Any:
        return self._input(address).call(
            method, {"terminal": address, **params}, timeout=INPUT_TIMEOUT_S
        )

    def release_input(self, address: str) -> None:
        """Close terminal ``address``'s input connection, if one is open.

        Safe while a call is in flight on it: that call fails as lost, and
        herdr-core cancels a send still waiting on a draft (server.rs).
        """
        with self._input_lock:
            entry = self._inputs.pop(address, None)
            self._lines.pop(address, None)
        if entry is not None:
            entry[0].close()

    def _prune_inputs(self, live: Set[str], epoch: int) -> None:
        """Close input connections of terminals that are no longer live.

        ``live`` is a listing that started after ``epoch`` was taken. Only
        connections opened before that are judged: an address CAO types into
        was listed live before its connection opened, so one missing from a
        later listing has ended. A newer connection may belong to a terminal
        created after the listing began, and is left for the next pass.
        """
        with self._input_lock:
            gone = [a for a, (_, at) in self._inputs.items() if at < epoch and a not in live]
        for address in gone:
            self.release_input(address)

    def close_inputs(self) -> None:
        """Close every input and idle read connection (server shutdown). Later use opens new ones."""
        with self._input_lock:
            addresses = list(self._inputs)
            readers, self._readers = self._readers, []
        for reader in readers:
            reader.close()
        for address in addresses:
            self.release_input(address)

    def input_connection_count(self) -> int:
        """Open per-terminal input connections (each one an ``hc connect`` child)."""
        with self._input_lock:
            return len(self._inputs)

    # --- Environment and creation ---

    def _env(
        self, terminal_id: str, session_name: str, extra_env: Optional[Dict[str, str]]
    ) -> Dict[str, str]:
        """Same policy as HerdrBackend._build_env_args, as a dict (values travel as JSON)."""
        from cli_agent_orchestrator.clients.tmux import TmuxClient
        from cli_agent_orchestrator.utils.mcp_resolution import cao_server_env

        env: Dict[str, str] = dict(cao_server_env())
        for key, value in (extra_env or {}).items():
            if TmuxClient._is_blocked_env_key(key):
                logger.warning("Dropping forwarded env var with blocked key: %s", key)
                continue
            if len(value.encode("utf-8")) >= TmuxClient._MAX_ENV_VALUE_BYTES:
                logger.warning("Dropping forwarded env var %s -- exceeds byte cap", key)
                continue
            env[key] = value
        env["CAO_TERMINAL_ID"] = terminal_id  # identity last, so it always wins
        env["CAO_SESSION_NAME"] = session_name
        env["HISTFILE"] = "/dev/null"
        return env

    def _run_terminal(
        self,
        session_name: str,
        window_name: str,
        terminal_id: str,
        working_directory: Optional[str],
        window_shell: Optional[str],
        extra_env: Optional[Dict[str, str]],
        extra_labels: Optional[Mapping[str, str]] = None,
    ) -> str:
        cwd = working_directory or os.getcwd()
        if not os.path.isdir(cwd):
            raise ValueError(f"working_directory does not exist: {cwd}")
        labels: Dict[str, str] = {
            "herdr.space": space_id_for(session_name),
            "herdr.tab": "tb" + secrets.token_hex(16),
            **self._managed,
            "cao.terminal_id": terminal_id,
            "cao.session": session_name,
            "cao.window": window_name,
        }
        for key, value in (extra_labels or {}).items():
            if _is_reserved_label(key):
                logger.warning("Ignoring reserved extra label %s", key)
                continue
            labels[key] = value
        params: Dict[str, Any] = {
            "name": f"cao-{terminal_id}",
            "no_parent": True,
            "no_notify": True,
            "cwd": cwd,
            "env": self._env(terminal_id, session_name, extra_env),
            "labels": labels,
        }
        if window_shell:
            params["line"] = window_shell
        try:
            self._call("terminal.run", **params)
        except HcRpcError as exc:
            raise TerminalBackendError(f"could not start terminal {terminal_id}: {exc}") from exc
        self.sync_layout_names()
        return window_name

    def create_session(
        self,
        session_name: str,
        window_name: str,
        terminal_id: str,
        working_directory: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        *,
        extra_labels: Optional[Mapping[str, str]] = None,
    ) -> str:
        return self._run_terminal(
            session_name,
            window_name,
            terminal_id,
            working_directory,
            None,
            extra_env,
            extra_labels=extra_labels,
        )

    def create_window(
        self,
        session_name: str,
        window_name: str,
        terminal_id: str,
        working_directory: Optional[str] = None,
        window_shell: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        *,
        extra_labels: Optional[Mapping[str, str]] = None,
    ) -> str:
        return self._run_terminal(
            session_name,
            window_name,
            terminal_id,
            working_directory,
            window_shell,
            extra_env,
            extra_labels=extra_labels,
        )

    def restore_session_env(self, session_name: str, key: str, launch_value: str) -> None:
        """Each terminal gets its own env, so later windows never inherit a first-window value."""
        return None

    # --- Layout document ---

    def update_layout(self, mutate: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]) -> bool:
        """Read-mutate-write the layout doc with version checks. ``mutate`` returns None for no write."""
        for attempt in range(DOC_WRITE_ATTEMPTS):
            current = self._call("doc.get", name=LAYOUT_DOC)
            value = current.get("value")
            if not isinstance(value, dict) or not isinstance(value.get("spaces"), list):
                return False  # app never wrote it, or a shape we don't know
            new_value = mutate(copy.deepcopy(value))
            if new_value is None:
                return False
            try:
                self._call("doc.set", name=LAYOUT_DOC, value=new_value, version=current["version"])
                return True
            except HcRpcError as exc:
                if exc.kind != "conflict":
                    raise
                if attempt + 1 < DOC_WRITE_ATTEMPTS:
                    time.sleep(DOC_RETRY_DELAY_S)
        logger.warning("herdr-app: could not name spaces after %d conflicts", DOC_WRITE_ATTEMPTS)
        return False

    def _creation_order(self, sessions: Iterable[str]) -> Dict[str, int]:
        """CAO terminal id -> tab rank: grouped by parent, then creation order.

        The app inserts an adopted tab after the space's selected tab (herdr-app
        ``Model::add_tab``), so new workers pile up next to the conductor. CAO
        puts each terminal right after its parent's group (the terminal that
        created it, ``caller_id``), siblings in creation order. A terminal whose
        parent is not in the session is a top-level entry, in creation order.
        Unreadable registry: no ordering.
        """
        from cli_agent_orchestrator.clients.database import (
            get_terminal_metadata,
            list_terminals_by_session,
        )

        rank: Dict[str, int] = {}
        try:
            for session in sessions:
                ids = [str(r["id"]) for r in list_terminals_by_session(session)]  # oldest first
                in_session = set(ids)
                children: Dict[Optional[str], List[str]] = {}
                for tid in ids:
                    caller = (get_terminal_metadata(tid) or {}).get("caller_id")
                    parent = str(caller) if caller and str(caller) in in_session else None
                    children.setdefault(parent, []).append(tid)
                stack = list(reversed(children.get(None, [])))
                while stack:  # depth-first, pre-order
                    tid = stack.pop()
                    if tid in rank:
                        continue
                    rank[tid] = len(rank)
                    stack.extend(reversed(children.get(tid, [])))
                for tid in ids:  # a parent cycle would leave some unvisited
                    rank.setdefault(tid, len(rank))
        except Exception as exc:  # noqa: BLE001 - ordering is cosmetic
            logger.debug("herdr-app: no tab ordering this pass: %s", exc)
            return {}
        return rank

    def sync_layout_names(self) -> None:
        """Name every CAO space and tab after its CAO session and window, and put
        CAO's tabs in creation order (new ones at the end). Never raises."""
        try:
            epoch = next(self._input_epoch)
            live = self._list()
            # This listing is fresh: drop input connections of terminals
            # that ended without CAO killing them (no other path sees those).
            self._prune_inputs({str(t["address"]) for t in live}, epoch)
            spaces = {
                space_id_for(t["labels"]["cao.session"]): t["labels"]["cao.session"] for t in live
            }
            windows = {t["address"]: t["labels"]["cao.window"] for t in live}
            terminal_ids = {t["address"]: t["labels"].get("cao.terminal_id") for t in live}
            rank = self._creation_order(spaces.values())

            def tab_rank(tab: Any) -> Optional[int]:
                """This server's rank of a tab, or None for a tab it does not own."""
                ranks = [
                    rank[terminal_ids[a]]
                    for a in _terminals_in(tab.get("root") if isinstance(tab, dict) else None)
                    if terminal_ids.get(a) in rank
                ]
                return min(ranks) if ranks else None

            def mutate(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                changed = False
                for space in doc["spaces"]:
                    if not isinstance(space, dict) or space.get("id") not in spaces:
                        continue
                    if space.get("name") != spaces[space["id"]]:
                        space["name"] = spaces[space["id"]]
                        changed = True
                    for tab in space.get("tabs") or []:
                        owned = [windows[a] for a in _terminals_in(tab.get("root")) if a in windows]
                        if owned and tab.get("name") != owned[0]:
                            tab["name"] = owned[0]
                            changed = True
                    tabs = space.get("tabs")
                    if rank and isinstance(tabs, list):
                        # Reorder this server's tabs among the slots they already
                        # hold. Tabs it does not own (a person's own tab, another
                        # cao-server's) stay where they are, so two servers sharing
                        # a space reach a fixed point instead of undoing each other.
                        slots = [i for i, tab in enumerate(tabs) if tab_rank(tab) is not None]
                        mine = sorted((tabs[i] for i in slots), key=lambda tab: tab_rank(tab) or 0)
                        ordered = list(tabs)
                        for i, tab in zip(slots, mine):
                            ordered[i] = tab
                        if ordered != tabs:
                            space["tabs"] = ordered
                            changed = True
                return doc if changed else None

            self.update_layout(mutate)
        except Exception as exc:  # noqa: BLE001 - naming must never fail a caller
            logger.warning("herdr-app: could not name spaces and tabs: %s", exc)

    # --- Lookup ---

    def _list(self, **labels: str) -> List[Dict[str, Any]]:
        return list(self._call("terminal.list", labels={**self._managed, **labels})["terminals"])

    def _terminal(self, session_name: str, window_name: str) -> Dict[str, Any]:
        found = self._list(**{"cao.session": session_name, "cao.window": window_name})
        if not found:
            raise TerminalNotFoundError(
                f"{session_name}:{window_name}", "no live herdr-core terminal"
            )
        return found[0]

    def _address(self, session_name: str, window_name: str) -> str:
        return str(self._terminal(session_name, window_name)["address"])

    def kill_address(self, address: str) -> None:
        """Kill and remove one herdr-core terminal; a missing one is fine."""
        self.release_input(address)  # first: a held send ends instead of typing
        for method in ("terminal.kill", "terminal.rm"):
            try:
                self._call(method, terminal=address)
            except HcRpcError as exc:
                if exc.kind != "not_found":
                    raise

    def list_managed(self, include_finished: bool = False) -> List[Dict[str, Any]]:
        """This server's CAO terminals in this core (used by the inbox service).

        Live ones only, unless ``include_finished``: then also the records the
        core keeps for finished terminals (``terminal.list`` with ``all``).
        """
        if not include_finished:
            return self._list()
        return list(self._call("terminal.list", labels=dict(self._managed), all=True)["terminals"])

    def set_waiting_counts(self, counts: Mapping[str, int], *, complete: bool = False) -> None:
        """Set ``cao.waiting`` on this server's terminals to their wait counts.

        A count above 0 is written as a decimal string, at most 999; 0 removes
        the label, so a terminal that waits on nothing carries none. A label that
        already holds the wanted value is not written. An id with no live terminal
        is skipped. With ``complete``, a terminal missing from ``counts`` waits on
        nothing, so a stale label is removed: this is the sweep that repairs a
        missed update. Only terminals of this server's ``cao.home`` are read or
        changed.

        Best-effort: a failed listing is logged and ends the pass; so does a write
        that timed out, lost its connection or never left, because the core is not
        answering and the next sweep writes the rest. A write the core refused
        (``HcRpcError``) is logged and the rest go on. Each RPC gives up after
        ``WAITING_RPC_TIMEOUT_S``. The first failure of a run of failures is a
        warning, the later ones are debug, and a pass without a failure ends the run.

        Thread Safety:
            Safe to call from several threads, but two overlapping calls can
            leave the older count last; ``delegation_callback_service`` calls
            it from one place at a time and reads each count just before the call.
        """
        if not counts and not complete:
            return
        failed = False
        try:
            live = list(
                self._call("terminal.list", WAITING_RPC_TIMEOUT_S, labels=dict(self._managed))[
                    "terminals"
                ]
            )
        except TerminalBackendError as exc:
            self._waiting_failed(f"could not list terminals to set {WAITING_LABEL}: {exc}")
            return
        for terminal in live:
            labels = terminal.get("labels") or {}
            terminal_id = str(labels.get("cao.terminal_id", ""))
            if terminal_id in counts:
                wanted = min(counts[terminal_id], WAITING_MAX)
            elif complete:
                wanted = 0
            else:
                continue
            value = str(wanted) if wanted > 0 else ""
            if labels.get(WAITING_LABEL, "") == value:
                continue
            try:
                self._call(
                    "terminal.label",
                    WAITING_RPC_TIMEOUT_S,
                    terminal=terminal["address"],
                    labels={WAITING_LABEL: value},
                )
            except HcRpcError as exc:
                # The core answered and refused this terminal (it is gone, say); the rest may work.
                self._waiting_failed(f"could not set {WAITING_LABEL} on {terminal_id}: {exc}")
                failed = True
            except TerminalBackendError as exc:
                # A write that timed out, lost its connection or never left: the core is not
                # answering, and each further write would cost another timeout and another
                # reconnect. Leave the rest to the next sweep.
                self._waiting_failed(
                    f"could not set {WAITING_LABEL} on {terminal_id}: {exc}; "
                    "the core is not answering, the rest is left to the next sweep"
                )
                return
        if not failed:
            self._waiting_failing = False

    def _waiting_failed(self, message: str) -> None:
        """Log a failed label RPC: a warning to start a run of failures, debug after."""
        log = logger.debug if self._waiting_failing else logger.warning
        log("herdr-app: %s", message)
        self._waiting_failing = True

    # --- Sessions and windows ---

    def session_exists(self, session_name: str) -> bool:
        try:
            return self.session_exists_strict(session_name)
        except TerminalBackendError:
            return False

    def session_exists_strict(self, session_name: str) -> bool:
        return bool(self._list(**{"cao.session": session_name}))

    def list_sessions(self) -> List[Dict[str, str]]:
        try:
            names = sorted({t["labels"]["cao.session"] for t in self._list()})
        except TerminalBackendError:
            return []
        return [{"id": n, "name": n, "status": "active"} for n in names]

    def kill_window(self, session_name: str, window_name: str) -> bool:
        try:
            address = self._address(session_name, window_name)
        except TerminalNotFoundError:
            return False
        self.kill_address(address)
        return True

    def kill_session(self, session_name: str) -> bool:
        terminals = self._list(**{"cao.session": session_name})
        if not terminals:
            return False
        for t in terminals:
            self.kill_address(t["address"])
        if self._list(**{"cao.session": session_name}):
            return False
        sp = space_id_for(session_name)
        try:
            # Another cao-server (other CAO home) may use the same session name
            # and so the same space; leave the space to whoever is still in it.
            if self._call("terminal.list", labels={"herdr.space": sp})["terminals"]:
                return True
        except HcRpcError as exc:
            logger.warning("herdr-app: kept space for %s, lookup failed: %s", session_name, exc)
            return True

        def drop_space(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            kept = [s for s in doc["spaces"] if not (isinstance(s, dict) and s.get("id") == sp)]
            if len(kept) == len(doc["spaces"]):
                return None
            doc["spaces"] = kept
            return doc

        try:
            self.update_layout(drop_space)
        except Exception as exc:  # noqa: BLE001 - the session is gone either way
            logger.warning("herdr-app: could not remove space for %s: %s", session_name, exc)
        return True

    def cleanup_terminal_exact(
        self,
        terminal_id: str,
        session_name: Optional[str] = None,
        window_name: Optional[str] = None,
        *,
        close: bool = True,
    ) -> TerminalCleanupResult:
        try:
            found = self._list(**{"cao.terminal_id": terminal_id})
        except TerminalBackendError as exc:
            return TerminalCleanupResult(TerminalCleanupOutcome.UNKNOWN, f"lookup failed: {exc}")
        if not found:
            return TerminalCleanupResult(TerminalCleanupOutcome.ABSENT)
        if len(found) > 1:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN, f"{len(found)} terminals carry {terminal_id}"
            )
        if not close:
            return TerminalCleanupResult(TerminalCleanupOutcome.STILL_PRESENT)
        try:
            self.kill_address(found[0]["address"])
            gone = not self._list(**{"cao.terminal_id": terminal_id})
        except TerminalBackendError as exc:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN, f"close not confirmed: {exc}"
            )
        return TerminalCleanupResult(
            TerminalCleanupOutcome.DELETED if gone else TerminalCleanupOutcome.STILL_PRESENT
        )

    # --- Input ---

    _KEY_NAMES = {
        "enter": "enter",
        "escape": "esc",
        "c-c": "ctrl+c",
        "c-d": "ctrl+d",
        "c-u": "ctrl+u",
    }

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
        try:
            address = self._address(session_name, window_name)
        except TerminalNotFoundError:
            raise
        except TerminalBackendError as exc:
            raise InputNotSentError(f"could not find the terminal to type into: {exc}") from exc
        with self._typing(address):
            self._type(address, keys, enter_count, pre_write_hook)

    @contextmanager
    def _typing(self, address: str) -> Iterator[None]:
        """Keep input to ``address`` and its history reads apart.

        Input that waited in the core behind a read that hangs would end as "may have been
        typed", and a key would go in later (only ``terminal.send`` can be cancelled).
        """
        line = self._line(address)
        line.take(INPUT_TIMEOUT_S)
        try:
            yield
        finally:
            line.free()

    def _type(
        self,
        address: str,
        keys: str,
        enter_count: int,
        pre_write_hook: Optional[Callable[[], None]],
    ) -> None:
        if enter_count <= 0:
            # hc has no paste-without-Enter; short menu answers go key by key.
            if len(keys) > 64 or not keys.isprintable():
                raise TerminalBackendError(
                    "herdr-app can only type up to 64 printable characters without Enter"
                )
            if keys:
                # hc rejects shifted punctuation as key names (invalid_params,
                # nothing typed), which surfaces as a TerminalBackendError.
                names = [_CHAR_KEY_NAMES.get(ch, ch) for ch in keys]
                if pre_write_hook is not None:
                    pre_write_hook()
                self._input_call(address, "terminal.keys", keys=names)
            return
        # force: CAO's own delivery gates decide when to type, as on tmux.
        # ``submit_delay`` can't be honored: terminal.send has no gap parameter
        # (hc 0.1.21 schema), and herdr-core presses Enter PASTE_GAP (200 ms)
        # after the paste unless a template file sets paste_gap_ms (input.rs).
        # Inbox deliveries catch a swallowed Enter instead
        # (event_inbox_confirms_submit).
        #
        # ``pre_write_hook`` runs here, immediately before the one call that
        # types: hc pastes and presses Enter inside terminal.send, so there is
        # no later point this backend can offer (#709).
        if pre_write_hook is not None:
            pre_write_hook()
        try:
            self._input_call(address, "terminal.send", text=keys, force=True)
        except HcNotSentError as exc:
            raise InputNotSentError(str(exc)) from exc
        except HcRpcError as exc:
            if exc.kind in _NOTHING_TYPED_KINDS:
                raise InputNotSentError(str(exc)) from exc
            raise
        for _ in range(enter_count - 1):
            self._input_call(address, "terminal.keys", keys=["enter"])

    def send_special_key(self, session_name: str, window_name: str, key: str) -> None:
        lowered = (key or "enter").lower()
        name = self._KEY_NAMES.get(lowered, lowered)
        address = self._address(session_name, window_name)
        with self._typing(address):
            self._input_call(address, "terminal.keys", keys=[name])

    # --- Output ---

    @property
    def max_history_lines(self) -> int:
        return HC_READ_MAX_LINES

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
        """terminal.read returns plain text (screen plus ``lines`` of history).

        ``input_pane`` is ignored: ``send_keys`` types into the terminal that is read here.

        Raises ``HistoryUnavailableError`` when a history read gets no answer, and at once
        while the terminal is marked; for ``only_looking`` also while another read or input runs. ``visible_only`` still works: the core doesn't scroll.
        """
        if visible_only:
            lines = 0
        elif full_history:
            lines = HC_READ_MAX_LINES
        else:
            lines = min(tail_lines or 500, HC_READ_MAX_LINES)
        terminal = self._terminal(session_name, window_name)
        address = str(terminal["address"])
        if lines == 0:
            result = self._call("terminal.read", terminal=address, lines=0)
        else:
            labels = terminal.get("labels") or {}
            result = self._read_history(address, lines, labels.get("cao.terminal_id"))
            # Other reasons for only the screen can last as long as the program runs (it takes
            # no mouse wheel, say), so an answer is still taken from it there.
            works = result.get("how") == "screen" and result.get("why") == "working"
            if works and answer_wanted.get() and not only_looking.get():
                raise HistoryUnavailableError(
                    "The agent is working, so CAO can read only its screen"
                )
        return str(result.get("text", ""))

    def history_unavailable(self, terminal_id: str, wanted: bool = False) -> bool:
        with self._input_lock:
            lines = list(self._lines.values())
        # Asked for every terminal of a page, so without a call to the core.
        line = next((ln for ln in lines if ln.stuck and ln.terminal_id == terminal_id), None)
        if line is not None and wanted:
            line.wanted = True
        return line is not None

    def _line(self, address: str) -> _Line:
        with self._input_lock:
            return self._lines.setdefault(address, _Line())

    def _read_history(self, address: str, lines: int, terminal_id: Optional[str]) -> Dict[str, Any]:
        line = self._line(address)
        first = line.take(RPC_TIMEOUT_S)
        try:
            result = self._reader_call(
                address, lines, HISTORY_SLOW_READ_S if first else RPC_TIMEOUT_S
            )
        except TerminalReplyTimeoutError as exc:
            line.mark(terminal_id)
            logger.warning(
                "herdr-app: no answer to a history read of terminal %s; until one works, CAO "
                "shows only its screen and types nothing into it",
                address,
            )
            threading.Thread(
                target=self._wait_for_history, args=(address, line), daemon=True
            ).start()
            raise HistoryUnavailableError(str(exc)) from exc
        except BaseException:
            line.free()
            raise
        line.free()
        return result

    def _wait_for_history(self, address: str, line: _Line) -> None:
        end = time.monotonic() + HISTORY_MARK_MAX_S
        why, works = "the time limit is over", False
        try:
            while (left := end - time.monotonic() - HISTORY_TRY_EVERY_S) > 0:
                time.sleep(HISTORY_TRY_EVERY_S)
                try:
                    # One line scrolls little. An answer with ``why`` (the agent works) is
                    # no proof: the core gave the screen without waiting for the queue.
                    if not self._reader_call(address, 1, left).get("why"):
                        why, works = "a history read works again", True
                        return
                except HcRpcError as exc:
                    if exc.kind == "not_found":
                        why = "it is gone"
                        return
                except TerminalBackendError as exc:
                    logger.debug("herdr-app: history of %s still unreadable: %s", address, exc)
        finally:
            line.free(after_hang=works)
            logger.info("herdr-app: terminal %s is no longer marked: %s", address, why)

    def _reader_call(self, address: str, lines: int, timeout: float) -> Dict[str, Any]:
        params = {"terminal": address, "lines": lines}
        if self._read_factory is None:  # an injected client (tests) does everything
            assert self._client is not None
            return dict(self._client.call("terminal.read", params, timeout=timeout))
        with self._input_lock:
            reader = self._readers.pop() if self._readers else None
        if reader is None:
            reader = self._read_factory()
        try:
            return dict(reader.call("terminal.read", params, timeout=timeout))
        finally:
            with self._input_lock:
                self._readers.append(reader)

    def get_pane_working_directory(self, session_name: str, window_name: str) -> Optional[str]:
        t = self._terminal(session_name, window_name)
        return (t.get("foreground") or {}).get("cwd") or t.get("cwd")

    def get_pane_current_command(self, session_name: str, window_name: str) -> Optional[str]:
        return (self._terminal(session_name, window_name).get("foreground") or {}).get("name")

    # --- Status ---

    def supports_event_inbox(self) -> bool:
        return True

    def event_inbox_confirms_submit(self) -> bool:
        # HerdrAppInboxService delivers in a worker thread (asyncio.to_thread),
        # and herdr-core's fixed 200 ms paste-to-Enter gap (input.rs PASTE_GAP)
        # is shorter than some providers' paste_submit_delay, so a swallowed
        # Enter must be caught and resent here.
        return True

    def get_native_status(self, session_name: str, window_name: str) -> Optional[TerminalStatus]:
        try:
            status = self._terminal(session_name, window_name).get("status")
        except TerminalBackendError:
            return None
        state = status.get("state") if isinstance(status, dict) else None
        return HC_STATUS_TO_TERMINAL_STATUS.get(state) if isinstance(state, str) else None

    def get_pane_id(self, terminal_id: str, session_name: str = "", window_name: str = "") -> str:
        found = self._list(**{"cao.terminal_id": terminal_id})
        if not found:
            raise TerminalNotFoundError(terminal_id, "no live herdr-core terminal")
        return str(found[0]["address"])

    # --- Attach ---

    def attach_session(self, session_name: str) -> None:
        found = self._list(**{"cao.session": session_name})
        if not found:
            raise TerminalNotFoundError(session_name, "no live herdr-core terminal")
        hc = hc_binary()
        os.execvpe(hc, [hc, "attach", str(found[0]["address"])], hc_env(self._session))

    def prepare_web_attach(self, session_name: str, window_name: str) -> List[str]:
        # The browser PTY inherits cao-server's environment (api/main.py), so
        # the variables that would point hc at the caller's core are unset here.
        unset = [arg for key in CALLER_CORE_ENV for arg in ("-u", key)]
        return [
            "env",
            *unset,
            f"HC_SESSION={self._session}",
            hc_binary(),
            "attach",
            self._address(session_name, window_name),
        ]

    # --- Pipe-pane: event inbox instead ---

    def pipe_pane(self, session_name: str, window_name: str, file_path: str) -> None:
        return None

    def stop_pipe_pane(self, session_name: str, window_name: str) -> None:
        return None
