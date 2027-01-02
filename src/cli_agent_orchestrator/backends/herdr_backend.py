"""HerdrBackend — TerminalBackend implementation using the herdr CLI.

Herdr is a Rust-based terminal multiplexer with native agent-awareness.
This backend maps CAO operations to herdr CLI commands.

Design decisions:
- One herdr session, workspaces per CAO session (labeled cao-<name>)
- terminal_id is the stable identifier; pane_id is resolved before each operation
- Resolution cache with 5s TTL reduces redundant herdr pane list calls
- CAO_TERMINAL_ID and CAO_SESSION_NAME injected natively via ``--env`` at create
"""

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Tuple, cast

import psutil

from cli_agent_orchestrator.backends.base import (
    TerminalBackend,
    TerminalBackendError,
    TerminalCleanupOutcome,
    TerminalCleanupResult,
    TerminalNotFoundError,
)
from cli_agent_orchestrator.constants import (
    BRACKETED_PASTE_INCOMPATIBLE_SHELLS,
    HERDR_PANE_READ_MAX_LINES,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus

logger = logging.getLogger(__name__)

# herdr's four resolvable agent states. Shared by ``get_native_status`` (a
# poll) and ``HerdrInboxService`` (the event stream) so both read one mapping.
HERDR_AGENT_STATUS_TO_TERMINAL_STATUS: Dict[str, TerminalStatus] = {
    "working": TerminalStatus.PROCESSING,
    "blocked": TerminalStatus.WAITING_USER_ANSWER,
    "done": TerminalStatus.COMPLETED,
    "idle": TerminalStatus.IDLE,
}

# How long the browser terminal holds a trailing Escape before the next input
# frame may refocus herdr: herdr's client waits this long for the rest of an
# escape sequence before it delivers a lone Escape to the focused tab.
_HERDR_WEB_INPUT_ESCAPE_HOLD_S = 0.3
# Wait after a browser terminal moves herdr's focus to its tab, before its input
# is written (see HerdrBackend.focus_web_input).
_HERDR_WEB_FOCUS_SETTLE_S = 0.15
# Longest wait for the herdr session's focus lock, which a web view holds for
# one resize (nominally 2.5 s, up to about 4 s when every check finds another
# tab focused; see herdr_web_view._Sizer). Past it the input frame is dropped
# rather than sent while the focus may move.
_HERDR_WEB_FOCUS_LOCK_TIMEOUT_S = 5.0
_HERDR_WEB_FOCUS_LOCK_POLL_S = 0.02

# Herdr CLI subcommands that _run_herdr is allowed to invoke.
_HERDR_ALLOWED_SUBCOMMANDS = frozenset(
    {
        "workspace",
        "tab",
        "pane",
        "session",
        "api",
    }
)

# Pattern for safe structural argument values passed to herdr.  The goal is
# preventing argument injection (crafted --flags) under shell=False, NOT shell
# injection (which list-form subprocess already prevents).  Rejects control
# characters and NUL bytes; allows printable characters needed for filesystem
# paths, UUIDs, labels, and JSON snippets.
_SAFE_ARG_RE = re.compile(r"^[\w\-./: =,@(){}\[\]\"'\\~+#]+$", re.UNICODE)

# Flags that _run_herdr is allowed to pass to the herdr CLI.  Any argument
# starting with "--" that is not in this set is rejected to prevent argument
# injection (e.g. a crafted ``--session other`` overriding the backend's
# session selection).
_HERDR_ALLOWED_FLAGS = frozenset(
    {
        "--cwd",
        "--env",
        "--format",
        "--label",
        "--lines",
        "--pane",
        "--source",
        "--workspace",
    }
)


def herdr_arg_is_safe(value: str) -> bool:
    """True when ``value`` passes the herdr argument sanitizer (``_SAFE_ARG_RE``)."""
    return _SAFE_ARG_RE.fullmatch(value) is not None


def _sanitize_herdr_args(args: List[str]) -> List[str]:
    """Validate herdr CLI arguments and return a shallow copy.

    Checks that all structural arguments (subcommand, flags, identifiers) are
    safe before they reach subprocess.run().  Returns a new list so static
    analysis tools see the subprocess receiving values that passed through
    this validation gate rather than the original caller-provided references.

    herdr is invoked with shell=False (list form) so shell injection is not
    possible, but argument injection (e.g. injecting ``--session other``) could
    redirect commands to unintended targets.  This sanitizer ensures that:
    1. The first positional arg is a known herdr subcommand.
    2. All structural arguments match a safe character set.
    3. Any ``--flag`` is in the allowed set (``--session`` is excluded since
       ``_run_herdr`` injects it from a trusted instance attribute).
    Terminal input payloads (the text body of ``pane send-text`` / ``pane run``)
    are exempt because they are literal content typed into a terminal pane, not
    arguments that alter herdr's own behavior.
    """
    if not args:
        raise ValueError("herdr args must not be empty")
    subcommand = args[0]
    if subcommand not in _HERDR_ALLOWED_SUBCOMMANDS:
        raise ValueError(
            f"herdr subcommand '{subcommand}' not in allowlist: "
            f"{sorted(_HERDR_ALLOWED_SUBCOMMANDS)}"
        )
    # Determine how many args are structural (subcommand + action + flags/ids).
    # ``pane send-text <pane_id> <text>`` and ``pane run <pane_id> <cmd>``
    # carry a terminal-input / shell-command payload at index 3+ that is
    # exempt from validation (it is content, not an argument that alters
    # herdr's own routing or behavior).
    if len(args) >= 2 and args[0] == "pane" and args[1] in ("send-text", "run"):
        structural_args = args[:3]
    else:
        structural_args = args
    prev_was_env = False
    for arg in structural_args:
        if not _SAFE_ARG_RE.fullmatch(arg):
            # A rejected --env value may be a secret; redact it in the error.
            shown = _redact_env_values(["--env", arg])[1] if prev_was_env else repr(arg)
            raise ValueError(f"herdr argument contains unsafe characters: {shown}")
        if arg.startswith("--") and arg not in _HERDR_ALLOWED_FLAGS:
            raise ValueError(
                f"herdr flag '{arg}' not in allowlist: " f"{sorted(_HERDR_ALLOWED_FLAGS)}"
            )
        prev_was_env = arg == "--env"
    return list(args)


def _redact_env_values(args: List[str]) -> List[str]:
    """Return a display copy of herdr args with ``--env`` values redacted.

    Operator-forwarded env values may be secrets. Any token immediately
    following ``--env`` is reduced to ``KEY=<redacted>`` (or ``<redacted>`` if
    it has no ``=``), so a create failure/timeout or sanitizer rejection never
    surfaces the raw value in an exception, log, or HTTP error detail.
    """
    redacted: List[str] = []
    prev_was_env = False
    for arg in args:
        if prev_was_env:
            key = arg.split("=", 1)[0] if "=" in arg else ""
            redacted.append(f"{key}=<redacted>" if key else "<redacted>")
            prev_was_env = False
        else:
            redacted.append(arg)
            prev_was_env = arg == "--env"
    return redacted


# Cache TTL for pane_id resolution (seconds).
# Used by get_pane_id() (fast-path, reads the cache populated at create time) and
# _resolve_workspace_id(). _resolve_pane_id_from_window() never caches pane_ids —
# herdr renumbers panes on deletion, so it resolves the pane fresh every call.
_PANE_CACHE_TTL = 5.0

# Staleness bound for the durable pane_id map (seconds). Herdr public pane_ids
# are stable except across a full server restart, so a generous TTL is a cheap
# safety net: within it, map hits are instant; after it (or on a miss) a single
# `api snapshot` refresh rebuilds the whole map, self-healing a stale entry.
_PANE_ID_MAP_TTL = 30.0


class HerdrBackend(TerminalBackend):
    """TerminalBackend implementation using herdr CLI commands.

    Maps CAO concepts to herdr:
    - CAO session → herdr workspace (labeled cao-<name>)
    - CAO terminal/window → herdr tab within workspace
    - terminal_id → stable identifier stored in CAO DB
    - pane_id → compact ID resolved via herdr pane list before each operation
    """

    # A shell that runs a slow hook before the launch looks like one at its prompt.
    foreground_shows_start = False

    def __init__(
        self, send_delay_ms: int = 0, herdr_session: str = "cao", auto_start: bool = True
    ) -> None:
        """Initialize HerdrBackend.

        Args:
            send_delay_ms: Milliseconds to sleep between send-text and send-keys Enter.
                Configurable per-provider for bracketed paste timing.
            herdr_session: Name of the herdr session CAO operates in.
                Maps to ``herdr --session <name>``. Defaults to ``"cao"`` so CAO
                runs isolated from the user's personal herdr session.
            auto_start: Whether to start a missing herdr server. Defaults to true
                for backwards compatibility; disable when a service manager owns it.
        """
        self._send_delay_ms = send_delay_ms
        self._herdr_session = herdr_session
        self._auto_start = auto_start
        # Resolution cache: terminal_id → (pane_id, timestamp)
        self._pane_cache: Dict[str, tuple[str, float]] = {}
        # Durable map: terminal_id → pane_id, rebuilt from `api snapshot`.
        # Public IDs are stable except across a full herdr server restart.
        self._pane_id_map: Dict[str, str] = {}
        # Timestamp of the last successful map rebuild; bounds map staleness
        # against a herdr restart via _PANE_ID_MAP_TTL (0.0 => never built).
        self._pane_id_map_ts: float = 0.0
        # Workspace cache: session_name → (workspace_id, timestamp)
        self._workspace_cache: Dict[str, tuple[str, float]] = {}
        # The focus lock held for one web input turn (see focus_web_input).
        self._web_focus_lock_fd: Optional[int] = None
        self._web_focus_lock_missing_logged = False
        self._ensure_session_running()

    @property
    def herdr_session(self) -> str:
        """The herdr session name this backend operates in."""
        return self._herdr_session

    def _run_herdr(self, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
        """Run a herdr CLI command and return the result.

        Args:
            args: Command arguments (without 'herdr' prefix)
            check: If True, raise TerminalBackendError on non-zero exit

        Returns:
            CompletedProcess result

        Raises:
            TerminalBackendError: If check=True and command fails, or if args
                contain unsafe characters or unknown subcommands.
        """
        try:
            sanitized = _sanitize_herdr_args(args)
        except ValueError as e:
            raise TerminalBackendError(f"herdr argument validation failed: {e}") from e
        cmd = ["herdr", "--session", self._herdr_session] + sanitized
        # Build a redacted display form for error messages. Two sensitive
        # sources: send-text/run payloads (terminal input) and --env values
        # (operator-forwarded, potentially secret). Never let either reach an
        # exception, log, or HTTP error detail.
        has_payload = (
            len(sanitized) >= 3 and sanitized[0] == "pane" and sanitized[1] in ("send-text", "run")
        )
        if has_payload:
            cmd_display = cmd[:6] + ["<redacted>"]
        else:
            cmd_display = _redact_env_values(cmd)
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if check and result.returncode != 0:
                # stderr stays in the server log. The exception text travels to
                # API clients as an HTTP 500 detail, and herdr's stderr can name
                # local paths, socket locations and flags that a client has no
                # business seeing.
                logger.error(
                    "herdr command failed (exit %s): %s\nstderr: %s",
                    result.returncode,
                    " ".join(cmd_display),
                    result.stderr.strip(),
                )
                raise TerminalBackendError(
                    f"herdr command failed: {' '.join(cmd_display)} "
                    f"(exit {result.returncode}; stderr is in the cao-server log)"
                )
            return result
        except subprocess.TimeoutExpired as e:
            raise TerminalBackendError(f"herdr command timed out: {' '.join(cmd_display)}") from e
        except FileNotFoundError as e:
            raise TerminalBackendError(
                "herdr CLI not found. Install herdr to use terminal_backend='herdr'."
            ) from e

    def _parse_herdr_json(self, stdout: str) -> dict:
        """Parse herdr CLI JSON output, handling the envelope format.

        Herdr wraps responses in {"id":..., "result": {...}} envelopes.
        """
        data = json.loads(stdout)
        if isinstance(data, dict) and "result" in data:
            return cast(dict, data["result"])
        return cast(dict, data)

    def _resolve_workspace_id(self, session_name: str) -> str:
        """Resolve session_name (workspace label) to workspace ID.

        Uses _workspace_cache with the same TTL as pane cache.

        Args:
            session_name: CAO session name (used as workspace label)

        Returns:
            Workspace ID

        Raises:
            TerminalBackendError: If workspace not found
        """
        # Check cache
        if session_name in self._workspace_cache:
            workspace_id, cached_at = self._workspace_cache[session_name]
            if time.time() - cached_at < _PANE_CACHE_TTL:
                return workspace_id

        result = self._run_herdr(["workspace", "list"])
        try:
            data = self._parse_herdr_json(result.stdout)
            workspaces = data.get("workspaces", []) if isinstance(data, dict) else data
        except json.JSONDecodeError as e:
            raise TerminalBackendError(f"Failed to parse herdr workspace list output: {e}") from e

        for ws in workspaces:
            if ws.get("label") == session_name:
                ws_id = str(ws["workspace_id"])
                self._workspace_cache[session_name] = (ws_id, time.time())
                return ws_id

        raise TerminalBackendError(f"Workspace with label '{session_name}' not found")

    # --- Session lifecycle ---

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
        """Create a herdr workspace (= CAO session) with an initial tab."""
        import os

        working_directory = working_directory or os.getcwd()

        args = ["workspace", "create", "--label", session_name]
        if working_directory:
            args.extend(["--cwd", working_directory])
        # Inject CAO identity + operator-forwarded env natively via --env
        # (replaces the former shell ``export`` send-text injection).
        args.extend(self._build_env_args(terminal_id, session_name, extra_env))

        result = self._run_herdr(args)

        # Parse workspace ID and root tab_id from output for cache
        workspace_id = ""
        root_tab_id = ""
        try:
            ws_data = self._parse_herdr_json(result.stdout)
            root_pane = ws_data.get("root_pane", {})
            workspace_id = str(root_pane.get("workspace_id", ""))
            root_tab_id = str(root_pane.get("tab_id", ""))
            if workspace_id:
                self._workspace_cache[session_name] = (workspace_id, time.time())
        except (json.JSONDecodeError, KeyError):
            pass  # Non-fatal; we can resolve later

        # Parse root pane_id from the create response to seed the pane cache.
        new_pane_id = self._parse_new_pane_id(result.stdout)

        # Label the root tab so it shows the CAO window name in herdr TUI.
        if root_tab_id:
            self._run_herdr(["tab", "rename", root_tab_id, window_name], check=False)

        # Seed the pane cache so get_pane_id() keeps its fast path (formerly
        # seeded via the send-text env path). R4 will replace this cache with a
        # snapshot map.
        if new_pane_id:
            self._pane_cache[terminal_id] = (new_pane_id, time.time())

        logger.info(f"Created herdr workspace: {session_name} in {working_directory}")
        return window_name

    def restore_session_env(self, session_name: str, key: str, launch_value: str) -> None:
        """Nothing to restore: herdr's ``--env`` reaches only the pane it launches.

        Measured on herdr 0.9.3 (#1074, provisional): a workspace created with
        ``--env KEY=…`` gives ``KEY`` to its root pane only. Later tabs, with or
        without an ``--env`` of their own, and a split of that root pane start
        without it. herdr keeps no workspace environment, so a later tab gets
        exactly what it would have had without ``launch_value``: its own
        ``--env`` (``_build_env_args``) over the herdr server's environment.
        """
        logger.debug(f"restore_session_env({key}) is a no-op for herdr (session={session_name})")

    def _parse_workspace_list(self, stdout: str) -> List[Dict]:
        """Parse and validate ``herdr workspace list`` JSON output."""
        try:
            data = self._parse_herdr_json(stdout)
        except json.JSONDecodeError as e:
            raise TerminalBackendError(f"Failed to parse herdr workspace list output: {e}") from e
        if isinstance(data, dict):
            workspaces = data.get("workspaces")
        elif isinstance(data, list):
            workspaces = data
        else:
            workspaces = None
        if not isinstance(workspaces, list) or not all(isinstance(ws, dict) for ws in workspaces):
            raise TerminalBackendError("Unexpected herdr workspace list response shape")
        return workspaces

    def session_exists(self, session_name: str) -> bool:
        """Check if a workspace with the given label exists.

        Non-zero exit and malformed output collapse to False; timeout and
        missing-CLI errors from ``_run_herdr`` propagate as before.
        """
        result = self._run_herdr(["workspace", "list"], check=False)
        if result.returncode != 0:
            return False
        try:
            workspaces = self._parse_workspace_list(result.stdout)
        except TerminalBackendError:
            return False
        return any(ws.get("label") == session_name for ws in workspaces)

    def session_exists_strict(self, session_name: str) -> bool:
        """Check if a workspace with the given label exists, raising on lookup error."""
        result = self._run_herdr(["workspace", "list"], check=False)
        if result.returncode != 0:
            logger.error(
                "herdr workspace list failed (exit %s)\nstderr: %s",
                result.returncode,
                result.stderr.strip(),
            )
            raise TerminalBackendError(
                f"herdr workspace list failed (exit {result.returncode}; "
                "stderr is in the cao-server log)"
            )
        workspaces = self._parse_workspace_list(result.stdout)
        return any(ws.get("label") == session_name for ws in workspaces)

    def list_sessions(self) -> List[Dict[str, str]]:
        """List all herdr workspaces as sessions."""
        result = self._run_herdr(["workspace", "list"], check=False)
        if result.returncode != 0:
            return []
        try:
            data = self._parse_herdr_json(result.stdout)
            workspaces = data.get("workspaces", []) if isinstance(data, dict) else data
            return [
                {
                    "id": ws.get("label", str(ws.get("workspace_id", ""))),
                    "name": ws.get("label", str(ws.get("workspace_id", ""))),
                    "status": "active",
                }
                for ws in workspaces
            ]
        except (json.JSONDecodeError, KeyError):
            return []

    def kill_session(self, session_name: str) -> bool:
        """Close a herdr workspace by workspace_id (herdr only accepts id, not --label).

        Confirms the workspace is absent via ``session_exists_strict`` before
        returning True so a close that reports success without removing the
        workspace (or an unverifiable close) fails closed (#2241).
        """
        try:
            workspace_id = self._resolve_workspace_id(session_name)
        except TerminalBackendError:
            logger.warning(f"kill_session: workspace '{session_name}' not found")
            return False
        result = self._run_herdr(["workspace", "close", workspace_id], check=False)
        if result.returncode != 0:
            return False
        self._workspace_cache.pop(session_name, None)
        try:
            if self.session_exists_strict(session_name):
                logger.warning(
                    f"kill_session: workspace '{session_name}' still present after close"
                )
                return False
        except TerminalBackendError as e:
            logger.warning(f"kill_session: could not verify workspace '{session_name}' closed: {e}")
            return False
        logger.info(f"Killed herdr workspace: {session_name}")
        return True

    # --- Window/tab lifecycle ---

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
        """Create a new tab in the workspace."""
        import os

        working_directory = working_directory or os.getcwd()

        # Resolve workspace ID
        workspace_id = self._resolve_workspace_id(session_name)

        args = ["tab", "create", "--workspace", workspace_id, "--label", window_name]
        if working_directory:
            args.extend(["--cwd", working_directory])
        # Inject CAO identity + operator-forwarded env natively via --env
        # (replaces the former shell ``export`` send-text injection).
        args.extend(self._build_env_args(terminal_id, session_name, extra_env))

        result = self._run_herdr(args)

        # Parse the new pane_id directly from the create response
        new_pane_id = self._parse_new_pane_id(result.stdout)

        # Seed the pane cache so get_pane_id() keeps its fast path (formerly
        # seeded via the send-text env path). R4 will replace this cache with a
        # snapshot map.
        if new_pane_id:
            self._pane_cache[terminal_id] = (new_pane_id, time.time())

        if window_shell is not None and new_pane_id is not None:
            # Wait for shell startup before sending the initial command.
            time.sleep(0.5)
            try:
                self._run_herdr(["pane", "run", new_pane_id, window_shell])
            except TerminalBackendError as e:
                logger.warning(f"create_window: pane run failed for {new_pane_id} (non-fatal): {e}")

        logger.info(f"Created herdr tab in workspace {session_name}")
        return window_name

    def kill_window(self, session_name: str, window_name: str) -> bool:
        """Kill a pane by resolving session_name:window_name to its pane_id."""
        try:
            pane_id = self._resolve_pane_id_from_window(session_name, window_name)
        except TerminalBackendError:
            logger.warning(f"kill_window: could not resolve pane for {session_name}:{window_name}")
            return False

        result = self._run_herdr(["pane", "close", pane_id], check=False)

        if result.returncode == 0:
            logger.info(f"Killed herdr pane {pane_id} for {session_name}:{window_name}")
            return True
        return False

    def _fetch_identity_panes(self) -> Optional[List[Dict[str, object]]]:
        """One fresh ``api snapshot``'s panes, or None when it cannot be trusted.

        Identity decisions are only as good as the snapshot they read, so every
        way the read can fail answers None rather than a partial list: non-zero
        exit, a raising subprocess (timeout, missing binary, permissions),
        unparseable JSON, or a shape that is not a dict with a list of pane
        dicts. Never a cached snapshot, and never a label-derived one — a stale
        or guessed view is exactly what turns "I could not see it" into "it is
        gone".
        """
        try:
            result = self._run_herdr(["api", "snapshot"], check=False)
            if result.returncode != 0:
                return None
            data = self._parse_herdr_json(result.stdout)
            if not isinstance(data, dict):
                return None
            snapshot = data.get("snapshot", data)
            if not isinstance(snapshot, dict):
                return None
            panes = snapshot.get("panes")
            if not isinstance(panes, list):
                return None
            typed: List[Dict[str, object]] = []
            for pane in panes:
                if not isinstance(pane, dict):
                    return None
                typed.append(pane)
            return typed
        except (
            TerminalBackendError,
            subprocess.SubprocessError,
            OSError,
            json.JSONDecodeError,
            AttributeError,
            TypeError,
            KeyError,
        ):
            return None

    @staticmethod
    def _matching_panes(
        panes: List[Dict[str, object]], terminal_id: str
    ) -> Optional[List[Dict[str, object]]]:
        """Panes in a snapshot carrying ``terminal_id``, or None if malformed.

        A pane whose ``terminal_id`` is present but not a string is not an
        identity this code can compare, so the whole snapshot's identity is
        reported as malformed (None) rather than silently read as "no such
        terminal". Missing/empty ids are ordinary non-CAO panes and are simply
        not matches.
        """
        matches: List[Dict[str, object]] = []
        for pane in panes:
            value = pane.get("terminal_id")
            if value is not None and not isinstance(value, str):
                return None
            if value == terminal_id:
                matches.append(pane)
        return matches

    def cleanup_terminal_exact(
        self,
        terminal_id: str,
        session_name: Optional[str] = None,
        window_name: Optional[str] = None,
        *,
        close: bool = True,
    ) -> TerminalCleanupResult:
        """Close the exact herdr pane owned by ``terminal_id`` and confirm it.

        Identity comes from the pane's own ``terminal_id`` in a FRESH
        ``api snapshot``. The workspace/tab labels are deliberately not used:
        they are reusable, and a deferred-init tombstone routinely shares its
        session name (and tab label) with a later, unrelated replacement. A
        tombstone must never be torn down by label.

        Duplicate matches, a match with no usable ``pane_id``, or an
        unreadable/malformed snapshot all return ``UNKNOWN`` and close nothing.
        ``ABSENT`` is returned only when a trustworthy snapshot enumerates no
        pane carrying the id. A close is confirmed against a SECOND fresh
        snapshot: absence after the attempt is ``DELETED``, continued presence is
        ``STILL_PRESENT``, and an unconfirmable result is ``UNKNOWN``.

        KNOWN LIMITATION / TOCTOU: herdr exposes no atomic compare-and-close, so
        the pane is proven at snapshot time and closed by ``pane_id`` a moment
        later. If that pane dies and another is created reusing the same
        ``pane_id`` in between, the close can hit the replacement. The
        post-close snapshot is what the caller's verdict is based on, so the
        report stays truthful, but the window itself cannot be closed from here.
        That is why this path is used only for destructive teardown of a
        tombstone we already own, and why every uncertain answer stays retryable
        instead of being recorded as reclaimed.
        """
        if not terminal_id:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                "no terminal id to prove identity with",
            )

        panes = self._fetch_identity_panes()
        if panes is None:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                "herdr api snapshot unavailable or malformed; cannot prove "
                f"terminal identity for {terminal_id}",
            )

        matches = self._matching_panes(panes, terminal_id)
        if matches is None:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                "a herdr pane reports a non-string terminal id; the snapshot's "
                f"identity is untrustworthy, so absence of {terminal_id} cannot be proven",
            )
        if len(matches) > 1:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"{len(matches)} herdr panes report terminal id {terminal_id}; "
                "refusing to close an ambiguous identity",
            )
        if not matches:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.ABSENT,
                f"no herdr pane carries terminal id {terminal_id} in a fresh snapshot",
            )

        pane_id = matches[0].get("pane_id")
        if not isinstance(pane_id, str) or not pane_id:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"herdr pane for terminal id {terminal_id} has no usable pane id",
            )

        if not close:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.STILL_PRESENT,
                f"herdr pane {pane_id} carries {terminal_id}; close not requested",
            )

        close_error: Optional[str] = None
        try:
            result = self._run_herdr(["pane", "close", pane_id], check=False)
            if result.returncode != 0:
                close_error = f"pane close exited {result.returncode}"
        except Exception as e:  # noqa: BLE001 — the confirm below decides the outcome
            close_error = str(e)

        confirmed = self._fetch_identity_panes()
        if confirmed is None:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"closed herdr pane {pane_id} for {terminal_id} but could not confirm "
                f"it is gone{'' if close_error is None else f' (close error: {close_error})'}",
            )
        confirmed_matches = self._matching_panes(confirmed, terminal_id)
        if confirmed_matches is None:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.UNKNOWN,
                f"closed herdr pane {pane_id} for {terminal_id} but the confirming "
                "snapshot's identity is malformed",
            )
        if confirmed_matches:
            return TerminalCleanupResult(
                TerminalCleanupOutcome.STILL_PRESENT,
                f"herdr still reports terminal id {terminal_id} after closing pane "
                f"{pane_id}{'' if close_error is None else f' (close error: {close_error})'}",
            )
        return TerminalCleanupResult(
            TerminalCleanupOutcome.DELETED,
            f"closed herdr pane {pane_id} carrying {terminal_id}, confirmed absent in a "
            f"fresh snapshot{'' if close_error is None else f' (close reported: {close_error})'}",
        )

    # --- Input ---

    def _pane_is_bracketed_paste_incompatible(self, session_name: str, window_name: str) -> bool:
        """Whether the pane's live foreground command is a known shell.

        Mirrors ``TmuxClient._pane_is_bracketed_paste_incompatible`` (clients/
        tmux.py) -- see that method's own docstring for the failure mode this
        guards against. Fails closed to "compatible" (returns False) on any
        lookup failure or unrecognized command name.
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
        """Send text to a pane via herdr pane send-text + send-keys Enter.

        When force_bracketed_paste=True, wraps content in \\x1b[200~...\\x1b[201~
        so Claude Code's Ink TUI treats it as a paste event rather than raw
        keystrokes. Without this, multi-line prompts go into multi-line mode
        and the final Enter adds a newline instead of submitting.

        ``submit_delay`` is accepted for parity with the backend interface; herdr
        governs its own post-paste timing below (the generous 2s bracketed wait
        already covers Claude Code's Ink renderer), so the value is not used here.

        ``pre_write_hook``, if given, runs immediately before ``pane send-text``:
        the pane lookup and the foreground-command probe above it only read, so
        that is the last point before this call writes to the pane (#709).
        """
        # Resolve pane_id from terminal_id stored in DB metadata
        # The window_name is used as a lookup key in CAO's DB → terminal_id mapping
        # For herdr, we need the terminal_id. The service layer passes session:window
        # which maps to a terminal in the DB. We'll resolve via the pane list.
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)

        # Wrap in bracketed paste sequences when requested -- UNLESS the pane's
        # live foreground process is a known shell (see
        # BRACKETED_PASTE_INCOMPATIBLE_SHELLS' own docstring in constants.py):
        # a bare shell doesn't understand the escape sequences and glues them
        # onto the first token of whatever's sent, corrupting it. Same
        # tmux-backend fix (clients/tmux.py's
        # _pane_is_bracketed_paste_incompatible), mirrored here since herdr's
        # ``pane send-text`` writes raw bytes to the pty just like tmux's
        # paste-buffer -- the same corruption is equally possible here, and
        # herdr already exposes the same get_pane_current_command primitive.
        # Fails closed to "compatible" (wraps, existing behavior) on a lookup
        # failure or unrecognized command name. Only probed when
        # force_bracketed_paste is actually requested -- an extra herdr
        # round-trip whose result would otherwise be discarded.
        if force_bracketed_paste and not self._pane_is_bracketed_paste_incompatible(
            session_name, window_name
        ):
            text = "\x1b[200~" + keys + "\x1b[201~"
        else:
            text = keys

        if pre_write_hook is not None:
            pre_write_hook()
        self._run_herdr(["pane", "send-text", pane_id, text])

        # Allow the TUI to process the pasted content before sending Enter.
        # For bracketed paste, the TUI needs time to process the end sequence
        # and enter multi-line mode; 2s is intentionally generous.
        # For non-bracketed paste, use the configurable send_delay_ms.
        if force_bracketed_paste:
            time.sleep(2.0)
        elif self._send_delay_ms > 0:
            time.sleep(self._send_delay_ms / 1000.0)

        # Send Enter key(s)
        for _ in range(enter_count):
            self._run_herdr(["pane", "send-keys", pane_id, "Enter"])

    def send_special_key(self, session_name: str, window_name: str, key: str) -> None:
        """Send a special key to a pane."""
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)

        # Map key names
        if not key or key.lower() == "enter":
            self._run_herdr(["pane", "send-keys", pane_id, "Enter"])
        elif key == "C-c":
            self._run_herdr(["pane", "send-keys", pane_id, "C-c"])
        elif key == "C-d":
            self._run_herdr(["pane", "send-keys", pane_id, "C-d"])
        else:
            # Pass key name directly
            self._run_herdr(["pane", "send-keys", pane_id, key])

    # --- Output ---

    @property
    def max_history_lines(self) -> int:
        # herdr clamps every ``pane read`` to 1000 lines server-side, whatever
        # ``--lines`` asks for (see the constant). Reporting the real ceiling
        # lets get_output skip its 5000-line rung here and classify an
        # exhausted ladder against 1000, not 5000 (#728).
        return HERDR_PANE_READ_MAX_LINES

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
        """Read pane output via herdr pane read.

        ``join_wrapped`` is accepted for contract parity and ignored: ``herdr
        pane read`` has no rejoin flag, so a caller gets whatever line shape
        herdr returns. Callers that need a wrapped line intact must not rely
        on it here (codex._find_config_rejection reassembles as context only).
        ``input_pane`` is ignored too: ``send_keys`` finds the pane in the same way.
        """
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)
        args = self._pane_read_args(pane_id, tail_lines, strip_escapes, full_history, visible_only)
        result = self._run_herdr(args, check=False)
        if result.returncode != 0:
            logger.warning(f"herdr pane read failed: {result.stderr}")
            return ""
        return cast(str, result.stdout)

    def get_screen(self, session_name: str, window_name: str) -> str:
        """The ``visible_only`` read of ``get_history``, as plain text, but a
        failed ``pane read`` raises: ``get_history`` returns ``""`` for it, which
        ``mode=screen`` would serve as an empty screen."""
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)
        args = self._pane_read_args(pane_id, None, True, False, True)
        result = self._run_herdr(args, check=False)
        if result.returncode != 0:
            logger.warning(f"herdr pane read failed: {result.stderr}")
            raise TerminalBackendError(f"herdr pane read failed for pane {pane_id}")
        return cast(str, result.stdout)

    @staticmethod
    def _pane_read_args(
        pane_id: str,
        tail_lines: Optional[int],
        strip_escapes: bool,
        full_history: bool,
        visible_only: bool,
    ) -> List[str]:
        """The ``herdr pane read`` argv for one ``get_history`` request."""
        args = ["pane", "read", pane_id]
        if visible_only:
            # herdr has no viewport/scrollback split; approximate the "current
            # screen" contract with a small bounded recent read. The Kiro
            # identity check reads the TUI header through this arm
            # (KiroCliProvider._verify_agent_identity, #1074), so the header must
            # be within these 50 lines. The stale-PROCESSING capture fallback
            # never reaches it: event-inbox backends return from get_status()
            # before that fallback.
            args.extend(["--source", "recent", "--lines", "50"])
        elif full_history:
            # Ask for herdr's read ceiling explicitly. A flagless `pane read`
            # was assumed to mean "full scrollback", but herdr defaults
            # ``--lines`` to 80, so on the get_output ladder this rung returned
            # 80 lines right after the 5000-line rung returned 604 (#728). And
            # herdr clamps every read to HERDR_PANE_READ_MAX_LINES, so asking
            # for more than that would only make the argv look deeper than the
            # reply can be. This is the deepest read herdr offers.
            args.extend(["--source", "recent", "--lines", str(HERDR_PANE_READ_MAX_LINES)])
        elif tail_lines:
            args.extend(["--source", "recent", "--lines", str(tail_lines)])
        else:
            args.extend(["--source", "recent", "--lines", "500"])
        # Honor strip_escapes via herdr's native --format text (strips ANSI).
        # The TerminalBackend contract only requires that strip_escapes=True
        # yields plain text; when False we leave the format unset and take
        # herdr's default so existing provider output parsing is unchanged.
        if strip_escapes:
            args.extend(["--format", "text"])
        return args

    def get_pane_working_directory(self, session_name: str, window_name: str) -> Optional[str]:
        """Get pane CWD via herdr pane get."""
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)

        result = self._run_herdr(["pane", "get", pane_id], check=False)
        if result.returncode != 0:
            return None
        try:
            data = self._parse_herdr_json(result.stdout)
            # pane get returns {"pane": {...}} inside result
            pane_info = data.get("pane", data) if isinstance(data, dict) else data
            return cast(Optional[str], pane_info.get("cwd"))
        except (json.JSONDecodeError, AttributeError):
            return None

    def get_pane_current_command(self, session_name: str, window_name: str) -> Optional[str]:
        """Name the program in front of the pane, from ``herdr pane process-info``.

        herdr answers under ``process_info`` (measured on 0.9.3). Any other
        answer is None: CAO does not know.

        Callers take the name of the pane's shell to mean that the agent has
        exited, and then refuse its input. A running agent must never get that
        name, so the shell is named only when it is surely alone at its prompt:
        it is the pane's own process, nothing else is in the foreground group,
        and it has no child that could be the agent. In doubt the answer is None.
        """
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)

        result = self._run_herdr(["pane", "process-info", "--pane", pane_id], check=False)
        if result.returncode != 0:
            return None
        try:
            answer = json.loads(result.stdout)["result"]
            info = answer["process_info"]
            if answer["type"] != "pane_process_info" or info["pane_id"] != pane_id:
                return None
            processes = [(p["pid"], p["name"]) for p in info["foreground_processes"]]
            leader, shell = info["foreground_process_group_id"], info["shell_pid"]
            if not (
                all(type(pid) is int for pid in (leader, shell, *(p for p, _ in processes)))
                and all(type(name) is str and name for _, name in processes)
            ):
                return None
            # herdr lists the whole foreground group by process id, so a helper
            # of the agent can come first. The group's leader is the program.
            group = dict(processes)
            name = cast(str, group.pop(leader))
            if leader == shell:
                return None if group else self._program_of_pane_process(leader, name)
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            return None
        if name in BRACKETED_PASTE_INCOMPATIBLE_SHELLS:
            # Not the pane's shell. With company it is a script that started the
            # agent without ``exec``; alone it can be anything.
            return f"{name} script" if group else None
        return name

    @staticmethod
    def _program_of_pane_process(pid: int, name: str) -> Optional[str]:
        """The program to name when the pane's own process ``pid`` is in front.

        That is the shell at its prompt, or a PTY proxy that a shell startup file
        put there (Kiro CLI's shell integration) and that stays in front whatever
        runs inside. A shell is named only if no other process lives below it.
        """
        from cli_agent_orchestrator.clients.tmux import _command_inside_pty_proxy

        inner = _command_inside_pty_proxy(pid)
        if inner is not None and inner not in BRACKETED_PASTE_INCOMPATIBLE_SHELLS:
            return inner
        try:
            below = [
                child.name()
                for child in psutil.Process(pid).children(recursive=True)
                if child.status() != psutil.STATUS_ZOMBIE
            ]
        except psutil.Error:
            return None
        return (inner or name) if below == ([inner] if inner else []) else None

    def get_pane_shell(self, session_name: str, window_name: str) -> Optional[str]:
        """Read the shell identity before launch, including older process-info layouts."""
        pane_id = self._resolve_pane_id_from_window(session_name, window_name)
        result = self._run_herdr(["pane", "process-info", "--pane", pane_id])
        data = self._parse_herdr_json(result.stdout)
        info = data.get("process_info") or data.get("pane", data)
        processes = info.get("foreground_processes") or []
        shell_pid = info.get("shell_pid")
        if shell_pid is None:
            return cast(Optional[str], (processes or [{}])[0].get("name"))
        return cast(
            Optional[str],
            next(
                (process.get("name") for process in processes if process.get("pid") == shell_pid),
                None,
            ),
        )

    # --- Attach ---

    def attach_session(self, session_name: str) -> None:
        """Attach the user's terminal to the herdr UI, focused on the CAO workspace.

        Strategy:
        1. Focus the CAO workspace in the running herdr server (so the UI opens
           on the right workspace).
        2. Exec `herdr` to replace the current process with the full herdr TUI.

        This mirrors how `tmux attach-session -t <session>` works — it opens
        the multiplexer UI showing the requested session.
        """
        import os

        workspace_id = self._resolve_workspace_id(session_name)

        # Focus the workspace so herdr opens on it when we attach
        self._run_herdr(["workspace", "focus", workspace_id], check=False)

        # Replace current process with herdr TUI, targeting the CAO session.
        # Equivalent to `tmux attach-session -t <session>`.
        os.execvp("herdr", ["herdr", "--session", self._herdr_session])

    def prepare_web_attach(self, session_name: str, window_name: str) -> List[str]:
        """Return the browser PTY command: a view of this agent's pane only.

        A herdr TUI client shows the server's focused tab, and all clients
        share that focus, so attaching ``herdr`` itself made every browser
        terminal show the last agent focused. The view in ``herdr_web_view``
        draws one pane from herdr's socket API instead; see that module.
        Raises ``TerminalBackendError`` when the tab does not exist.
        """
        workspace_id = self._resolve_workspace_id(session_name)
        self._resolve_tab_id(session_name, workspace_id, window_name)
        return [
            sys.executable,
            "-m",
            "cli_agent_orchestrator.backends.herdr_web_view",
            "--herdr-session",
            self._herdr_session,
            "--socket",
            self._session_socket_path(),
            "--workspace",
            session_name,
            "--tab",
            window_name,
        ]

    def prepare_web_attach_input(
        self, session_name: str, window_name: str
    ) -> Tuple[List[str], Optional[Tuple[str, str]]]:
        """The single-pane view, and the tab to focus before each input frame.

        The view's keystrokes go through a herdr client, which types into the
        server's focused tab. The scope is the herdr session, because every
        CAO session's tabs share that one focus; the target names the tab by
        its labels, the CAO session and window names, as the view finds it.
        """
        argv = self.prepare_web_attach(session_name, window_name)
        return argv, (f"herdr:{self._herdr_session}", json.dumps([session_name, window_name]))

    def web_input_escape_hold(self) -> float:
        """Seconds herdr may hold a trailing Escape before delivering it."""
        return _HERDR_WEB_INPUT_ESCAPE_HOLD_S

    def focus_web_input(self, target: str) -> None:
        """Focus the tab named by ``target`` (from ``prepare_web_attach_input``).

        Takes the herdr session's focus lock first and keeps it until
        ``release_web_input``, so no web view moves herdr's focus for a resize
        while this input frame is on its way (``herdr_web_view.focus_lock_path``).
        """
        try:
            session_name, window_name = json.loads(target)
        except (TypeError, ValueError) as e:
            raise TerminalBackendError(f"Malformed herdr web input target: {target!r}") from e
        self._acquire_web_focus_lock()
        try:
            workspace_id = self._resolve_workspace_id(session_name)
            tab_id, focused = self._web_tab_focus_state(session_name, workspace_id, window_name)
            if focused:
                return
            self._run_herdr(["tab", "focus", tab_id])
            # herdr's clients pick up a focus change asynchronously: a key written
            # straight after `tab focus` returns is lost, so let the switch land.
            time.sleep(_HERDR_WEB_FOCUS_SETTLE_S)
        except BaseException:
            self.release_web_input(target)
            raise

    def release_web_input(self, target: str) -> None:
        """Release the focus lock taken by ``focus_web_input``; harmless if not held."""
        fd, self._web_focus_lock_fd = self._web_focus_lock_fd, None
        if fd is None:
            return
        from cli_agent_orchestrator.backends import herdr_web_view

        herdr_web_view.unlock(fd)

    def _acquire_web_focus_lock(self) -> None:
        """Hold the herdr session's focus lock, waiting out a web view's resize.

        cao-server runs one input turn per herdr session at a time, so this
        process holds the lock at most once. With no private state directory
        there is no lock, and the views then never move herdr's focus (they
        do not resize), so input goes on safely; the cause is logged once. A
        lock file this process cannot open drops the frame instead: a view
        may still hold the lock.
        """
        # Imported here: the view module needs POSIX terminal modules.
        from cli_agent_orchestrator.backends import herdr_web_view

        self.release_web_input("")  # a turn that ended without releasing
        path = herdr_web_view.focus_lock_path(self._herdr_session)
        if path is None:
            if not self._web_focus_lock_missing_logged:
                self._web_focus_lock_missing_logged = True
                logger.warning(
                    "herdr session '%s': no private state directory for the web views' "
                    "focus lock (%s is missing, not 0700 or not ours); browser terminals "
                    "will not resize their agents' panes",
                    self._herdr_session,
                    os.path.join(tempfile.gettempdir(), f"cao-herdr-web-view-{os.getuid()}"),
                )
            return
        deadline = time.monotonic() + _HERDR_WEB_FOCUS_LOCK_TIMEOUT_S
        while True:
            try:
                fd = herdr_web_view.try_lock(path)
            except OSError as e:
                raise TerminalBackendError(
                    f"herdr session '{self._herdr_session}' focus lock unusable: {e}"
                ) from e
            if fd is not None:
                self._web_focus_lock_fd = fd
                return
            if time.monotonic() >= deadline:
                raise TerminalBackendError(
                    f"herdr session '{self._herdr_session}' focus lock held for over "
                    f"{_HERDR_WEB_FOCUS_LOCK_TIMEOUT_S:.0f}s"
                )
            time.sleep(_HERDR_WEB_FOCUS_LOCK_POLL_S)

    def _web_tab_focus_state(
        self, session_name: str, workspace_id: str, window_name: str
    ) -> Tuple[str, bool]:
        """The tab's id, and whether herdr's focus is on it now (its workspace and tab)."""
        snapshot = self._parse_herdr_json(self._run_herdr(["api", "snapshot"]).stdout)
        snapshot = snapshot.get("snapshot", snapshot) if isinstance(snapshot, dict) else {}
        workspace_focused = any(
            w.get("workspace_id") == workspace_id and w.get("focused") is True
            for w in snapshot.get("workspaces", [])
            if isinstance(w, dict)
        )
        for tab in snapshot.get("tabs", []):
            if (
                isinstance(tab, dict)
                and tab.get("workspace_id") == workspace_id
                and tab.get("label") == window_name
            ):
                return str(tab["tab_id"]), workspace_focused and tab.get("focused") is True
        raise TerminalBackendError(
            f"No tab labeled '{window_name}' found in workspace '{session_name}'"
        )

    # --- Capability overrides ---

    def supports_event_inbox(self) -> bool:
        """Herdr uses socket events for inbox delivery."""
        return True

    def get_native_status(self, session_name: str, window_name: str) -> Optional[TerminalStatus]:
        """Query herdr's native agent_status for a pane.

        Uses herdr pane get to read the agent_status field directly, avoiding
        pane content parsing entirely when herdr knows the agent state.

        Mapping (all five herdr agent states):
        - working  -> PROCESSING
        - blocked  -> WAITING_USER_ANSWER
        - done     -> COMPLETED
        - idle     -> IDLE  (caller disambiguates IDLE vs COMPLETED via _task_dispatched)
        - unknown  -> None  (herdr has no agent registered for the pane)

        "unknown" maps to None (not ERROR) because a wrapped launch command
        (e.g. ``podman exec`` / ``docker exec``) makes herdr's foreground
        process the wrapper, not the nested agent CLI, so herdr never registers
        the agent and reports "unknown" indefinitely. None signals
        "unknown/unresolvable at the backend level" and lets the caller resolve
        status another way rather than flagging a healthy pane as ERROR.

        Returns None on backend errors (command failure, parse error) and for
        an "unknown"/unrecognized agent_status.
        """
        try:
            pane_id = self._resolve_pane_id_from_window(session_name, window_name)
        except TerminalBackendError:
            return None

        result = self._run_herdr(["pane", "get", pane_id], check=False)
        if result.returncode != 0:
            return None

        try:
            data = self._parse_herdr_json(result.stdout)
            pane_info = data.get("pane", data) if isinstance(data, dict) else data
            agent_status = pane_info.get("agent_status", "unknown")
        except (json.JSONDecodeError, AttributeError):
            return None

        # "unknown" and any unrecognized (or non-string) value: unresolvable at
        # backend level.
        if not isinstance(agent_status, str):
            return None
        return HERDR_AGENT_STATUS_TO_TERMINAL_STATUS.get(agent_status)

    def get_pane_id(self, terminal_id: str, session_name: str = "", window_name: str = "") -> str:
        """Resolve CAO terminal_id to herdr pane_id.

        Prefers the durable ``_pane_id_map`` (rebuilt from ``api snapshot``).
        Herdr 0.7.x public pane_ids are stable except across a full server
        restart, so a hit is returned directly and a miss triggers a single
        snapshot refresh before retrying the map. Only if the map still cannot
        resolve the terminal does resolution fall back to the legacy
        ``_pane_cache`` fast path and label-based window resolution
        (``_resolve_workspace_id`` -> ``_resolve_tab_id`` -> pane list). The
        legacy fallback is retained for reversibility and removed in a
        follow-up once the durable map is proven.

        Args:
            terminal_id: CAO UUID terminal identifier
            session_name: Optional session name for window-based fallback lookup
            window_name: Optional window name for window-based fallback lookup

        Returns:
            Current herdr compact pane_id

        Raises:
            TerminalNotFoundError: If pane cannot be resolved
        """
        # Durable map (rebuilt from api snapshot). Trust a hit only while the map
        # is fresh; herdr IDs are stable except across a server restart, which
        # this TTL bounds — a stale entry expires and the next lookup refreshes.
        if (
            time.time() - self._pane_id_map_ts
        ) < _PANE_ID_MAP_TTL and terminal_id in self._pane_id_map:
            return self._pane_id_map[terminal_id]
        # Map is stale (or a miss). Rebuild, then trust it ONLY if the rebuild
        # succeeded — _refresh_pane_id_map leaves the timestamp untouched on
        # failure, so re-check freshness here. Without this re-gate a failed
        # refresh would return the very entry we just judged expired, defeating
        # the self-healing this TTL exists to provide (fall through to the
        # label-based fallback instead).
        self._refresh_pane_id_map()
        if (
            time.time() - self._pane_id_map_ts
        ) < _PANE_ID_MAP_TTL and terminal_id in self._pane_id_map:
            return self._pane_id_map[terminal_id]

        # Legacy fallback (removed in a follow-up once the map is proven):
        if terminal_id in self._pane_cache:
            pane_id, cached_at = self._pane_cache[terminal_id]
            if time.time() - cached_at < _PANE_CACHE_TTL:
                return pane_id
        if session_name and window_name:
            return self._resolve_pane_id_from_window(session_name, window_name)

        raise TerminalNotFoundError(terminal_id)

    def _refresh_pane_id_map(self) -> None:
        """Rebuild terminal_id -> pane_id from a live `api snapshot`.

        Public IDs are stable except across a full herdr server restart, so this
        is only needed on a miss (or at reconcile time), not per-call.

        On any failure — non-zero exit, a raising ``_run_herdr`` (subprocess
        timeout / missing binary surface as ``TerminalBackendError``; other
        ``OSError`` subtypes can surface directly), or an unparseable snapshot —
        the map and its timestamp are left unchanged. This keeps a failed
        refresh from marking a stale map as fresh and from propagating out of
        ``get_pane_id`` (which would skip the legacy fallback). ``_pane_id_map_ts``
        is stamped only after a successful rebuild.
        """
        try:
            result = self._run_herdr(["api", "snapshot"], check=False)
            if result.returncode != 0:
                return
            data = self._parse_herdr_json(result.stdout)
            snapshot = data.get("snapshot", data)
            if not isinstance(snapshot, dict):
                return
            self._pane_id_map = {
                p["terminal_id"]: p["pane_id"]
                for p in snapshot.get("panes", [])
                if p.get("terminal_id") and p.get("pane_id")
            }
            self._pane_id_map_ts = time.time()
        except (
            TerminalBackendError,
            subprocess.SubprocessError,
            OSError,
            json.JSONDecodeError,
            KeyError,
            AttributeError,
            TypeError,
        ):
            return

    # --- Pipe-pane (no-op for herdr) ---

    def pipe_pane(self, session_name: str, window_name: str, file_path: str) -> None:
        """No-op: herdr uses socket events for inbox delivery."""
        logger.debug(f"pipe_pane is a no-op for herdr backend (session={session_name})")

    def stop_pipe_pane(self, session_name: str, window_name: str) -> None:
        """No-op: herdr uses socket events for inbox delivery."""
        logger.debug(f"stop_pipe_pane is a no-op for herdr backend (session={session_name})")

    # --- Internal helpers ---

    def _session_socket_path(self) -> str:
        """Return the herdr socket path for the configured session.

        Mirrors HerdrInboxService._default_socket_path():
        - ``"default"`` session: ``~/.config/herdr/herdr.sock``
        - Named sessions:       ``~/.config/herdr/sessions/<name>/herdr.sock``
        """
        config_home = os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))
        if self._herdr_session == "default":
            return f"{config_home}/herdr/herdr.sock"
        return f"{config_home}/herdr/sessions/{self._herdr_session}/herdr.sock"

    def _ensure_session_running(self) -> None:
        """Ensure the herdr session server is available.

        Checks for the session socket file. If absent and auto-start is enabled,
        starts the server headlessly and waits up to about 15 seconds for the socket.
        Otherwise, fails immediately so a service-managed herdr is never
        inherited by CAO's process tree. When auto-start is enabled but the
        socket never appears, logs a warning and lets the first herdr operation
        surface its own error.
        """
        socket_path = self._session_socket_path()
        if os.path.exists(socket_path):
            return

        if not self._auto_start:
            raise TerminalBackendError(
                f"herdr isn't running for session '{self._herdr_session}', and "
                "terminal.herdr_auto_start is false. Start the herdr server that owns this "
                "session (for example, its systemd service), then retry."
            )

        logger.info(
            f"Herdr session '{self._herdr_session}' not running "
            f"(socket {socket_path} absent) — starting server."
        )
        subprocess.Popen(
            ["herdr", "--session", self._herdr_session, "server"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        # Give herdr a moment to create the socket file before polling.
        time.sleep(0.5)

        # Poll up to 15 seconds for the socket to appear.
        deadline = time.time() + 15.0
        while time.time() < deadline:
            if os.path.exists(socket_path):
                logger.info(f"Herdr session '{self._herdr_session}' is ready.")
                return
            time.sleep(0.1)

        logger.warning(
            f"Herdr session '{self._herdr_session}' socket did not appear within 15s "
            f"at {socket_path}. The first herdr operation will fail with a clear error."
        )

    def _parse_new_pane_id(self, stdout: str) -> Optional[str]:
        """Extract the root pane_id from a workspace/tab create response.

        Both 'herdr workspace create' and 'herdr tab create' return a
        result.root_pane.pane_id field with the newly created pane's ID.
        """
        try:
            data = self._parse_herdr_json(stdout)
            return str(data["root_pane"]["pane_id"])
        except (json.JSONDecodeError, KeyError, TypeError):
            return None

    def _build_env_args(
        self,
        terminal_id: str,
        session_name: str,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Build ``--env KEY=VALUE`` argument pairs for a create command.

        Operator-forwarded vars are merged first, filtered with the same policy
        TmuxClient applies to its ``-e`` argv (blocked provider prefixes, the
        startup-hijack keys from ``utils.forwarded_env``, per-value byte cap). The two CAO identity vars are assigned LAST so an operator
        ``--env CAO_TERMINAL_ID=...`` cannot override the real terminal identity
        (mirrors TmuxClient, which forces these to win). Native ``--env``
        replaces the former shell ``export`` injection, removing the
        command-line injection surface.

        Note: on herdr, env VALUES pass through the herdr arg sanitizer, which
        rejects shell metacharacters and control chars. A value containing e.g.
        ``$ ; | & ! * ? < >`` will fail terminal creation on herdr (fail-closed),
        whereas the tmux backend accepts such values. This is an intentional,
        safety-conservative divergence; operator env values on herdr must be
        sanitizer-safe.

        The running CAO's own address and home (``cao_server_env``) come first.
        A pane otherwise inherits the herdr server's environment, which belongs
        to whatever process started that server, not necessarily this CAO.
        """
        from cli_agent_orchestrator.clients.tmux import TmuxClient
        from cli_agent_orchestrator.utils.mcp_resolution import cao_server_env

        env: Dict[str, str] = {}
        for key, value in cao_server_env().items():
            if not _SAFE_ARG_RE.fullmatch(f"{key}={value}"):
                logger.warning(
                    "Dropping this CAO's %s from herdr pane env -- value contains "
                    "characters the herdr arg sanitizer rejects",
                    key,
                )
                continue
            env[key] = value
        for key, value in (extra_env or {}).items():
            if TmuxClient._is_blocked_env_key(key):
                logger.warning("Dropping forwarded env var with blocked key: %s", key)
                continue
            if len(value.encode("utf-8")) >= TmuxClient._MAX_ENV_VALUE_BYTES:
                logger.warning("Dropping forwarded env var %s -- exceeds byte cap", key)
                continue
            env[key] = value

        # CAO identity vars are assigned last so operator-forwarded --env cannot
        # override them (mirrors TmuxClient, which forces these to win).
        env["CAO_TERMINAL_ID"] = terminal_id
        env["CAO_SESSION_NAME"] = session_name
        env["HISTFILE"] = "/dev/null"  # agent launch commands are noise

        args: List[str] = []
        for key, value in env.items():
            args.extend(["--env", f"{key}={value}"])
        return args

    def _resolve_tab_id(self, session_name: str, workspace_id: str, window_name: str) -> str:
        """Resolve window_name to its herdr tab_id in the given workspace.

        Args:
            session_name: CAO session name (used only in error messages)
            workspace_id: Herdr workspace ID to search within
            window_name: Tab label to match

        Returns:
            The tab_id of the matching tab

        Raises:
            TerminalBackendError: If no tab with label window_name exists in workspace_id
        """
        result = self._run_herdr(["tab", "list"])
        try:
            data = self._parse_herdr_json(result.stdout)
            tabs = data.get("tabs", []) if isinstance(data, dict) else data
        except json.JSONDecodeError as e:
            raise TerminalBackendError(f"Failed to parse herdr tab list: {e}") from e

        for tab in tabs:
            if tab.get("workspace_id") == workspace_id and tab.get("label") == window_name:
                return str(tab["tab_id"])

        raise TerminalBackendError(
            f"No tab labeled '{window_name}' found in workspace '{session_name}'"
        )

    def _resolve_pane_id_from_window(self, session_name: str, window_name: str) -> str:
        """Resolve a pane_id given session_name and window_name.

        Performs a fresh herdr workspace + tab + pane lookup on every call. Pane
        IDs are not stable across deletions — herdr renumbers remaining panes
        when any pane in the workspace is removed, so a cached pane_id would go
        stale and cause pane_not_found errors for live terminals. workspace_id
        resolution is cached with a short TTL inside _resolve_workspace_id as a
        latency optimization; the chain is otherwise resolved live.

        Resolution chain: workspace_id (by label) → tab_id (by label within the
        workspace) → the pane whose tab_id matches. There is no fallback: a tab
        must exist for the window and a pane must exist for the tab.

        Raises:
            TerminalNotFoundError: If the workspace, tab, or pane cannot be
                resolved for session_name:window_name.
        """
        try:
            workspace_id = self._resolve_workspace_id(session_name)
            tab_id = self._resolve_tab_id(session_name, workspace_id, window_name)

            result = self._run_herdr(["pane", "list"])
            try:
                data = self._parse_herdr_json(result.stdout)
                panes = data.get("panes", []) if isinstance(data, dict) else data
            except json.JSONDecodeError as e:
                raise TerminalBackendError(f"Failed to parse herdr pane list: {e}") from e
        except TerminalBackendError as e:
            raise TerminalNotFoundError(f"{session_name}:{window_name}") from e

        for pane in panes:
            if pane.get("tab_id") == tab_id:
                return str(pane["pane_id"])

        raise TerminalNotFoundError(f"{session_name}:{window_name}")
