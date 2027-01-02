"""Mistral Vibe (``vibe``) provider.

CAO adds to the user's own Vibe setup and replaces none of it: ``~/.vibe``
(config, hooks, ``AGENTS.md``, trusted folders) stays in use. For each terminal
CAO writes the profile prompt as a Vibe agent file, gives the MCP servers as a
``VIBE_MCP_SERVERS`` overlay (Vibe merges it with the user's servers by name)
and moves the session store into a directory of the terminal next to its CAO
logs. The answer of a turn is read from that store, and the store stays after
the terminal is deleted.

Status comes from Vibe's OSC 7501 program-status reports. Vibe reports ``done``
only after the whole turn, also after a ``post_agent`` hook sent the turn back
for a revision, so such a retry never reads as completion.
"""

import asyncio
import json
import logging
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

import tomlkit

from cli_agent_orchestrator.agent_plugins.mcp_delivery import with_plugin_mcp
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.constants import CAO_HOME_DIR, LOG_DIR, SECURITY_PROMPT
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import BaseProvider, OutputExtractionError
from cli_agent_orchestrator.utils.agent_profiles import load_agent_profile
from cli_agent_orchestrator.utils.mcp_resolution import (
    forward_terminal_identity,
    resolve_mcp_server_config,
)
from cli_agent_orchestrator.utils.start_failure import (
    provider_not_ready_error,
    shell_not_ready_error,
)
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status
from cli_agent_orchestrator.utils.tool_mapping import tool_constraint_instruction

logger = logging.getLogger(__name__)

# ``ESC ] 7501 ; state=<state>[:<key>=<value>...]``, ended by BEL or ST.
_PROGRAM_STATUS_PATTERN = re.compile(
    r"\x1b\]7501;state=([a-z]+)((?::[^\x07\x1b]*)?)(?:\x07|\x1b\\)"
)
_OSC_TERMINATOR_RE = re.compile(r"\x07|\x1b\\")
_OSC_START = "\x1b]"
_OSC_CARRY_MAX = 4096
# Bounds the post-dispatch PROCESSING latch when a swallowed Enter or command starts no Vibe turn.
_AWAITING_TURN_TIMEOUT_S = 15.0
# Tail of logs/terminal/<id>.log scanned once to seed status on a provider rebuilt after restart.
_RESTORE_LOG_TAIL_BYTES = 65536
_STATE_STATUS = {
    "idle": TerminalStatus.IDLE,
    "working": TerminalStatus.PROCESSING,
    "blocked": TerminalStatus.WAITING_USER_ANSWER,
    "error": TerminalStatus.ERROR,
}
_MCP_STDIO_KEYS = ("command", "args", "env", "cwd")
_MCP_WAIT_POLL_S = 0.1


def _current_generation(session_dir: Path) -> Tuple[dict, dict]:
    """Return the manifest and runtime state of the generation that ``CURRENT`` names.

    Vibe 3.2 opens a session only through ``CURRENT`` and keeps the generation before it
    as well (``_storage.py``), so a named record that is gone is an error, never a reason
    to read the older one.

    :param session_dir: A session store with ``CURRENT``, ``sessions/unified/<session-id>``.
    :returns: The manifest and the runtime state.
    :raises OSError: ``CURRENT``, or the manifest or runtime state of its generation, is gone
        or cannot be read.
    """
    current = json.loads((session_dir / "CURRENT").read_text(encoding="utf-8"))
    generation_dir = session_dir / "generations" / current["generation"]
    manifest = json.loads((generation_dir / "manifest.json").read_text(encoding="utf-8"))
    runtime_path = generation_dir / manifest["runtime_state"]["path"]
    return manifest, json.loads(runtime_path.read_text(encoding="utf-8"))


# The record types of Vibe 3.2.0 that leave the history (``_PAYLOAD_TYPES``, ``_storage.py``);
# the three others are projection records.
_HISTORY_NEUTRAL_RECORDS = frozenset(
    {
        "command_reserved",
        "core_input",
        "action_intent",
        "action_result",
        "process_operation_dispatched",
        "process_state_changed",
        "process_notification_submitted",
        "callback_registered",
        "callback_resolved",
        "receipt_succeeded",
        "receipt_failed",
    }
)


def _apply_delta(entries: List[dict], op: dict) -> None:
    """Apply one session-journal op to ``entries`` as Vibe 3.2 replays it.

    Entry ids are not unique, so this follows ``apply_projection_delta`` (``_storage.py``):
    an append always adds, a replace changes the first entry with the id, a remove drops every
    entry with it, and ``set_history_entries`` replaces the whole list. ``set_envelope`` sets
    the session fields around the history and leaves the entries.

    :param entries: The history in order; changed in place.
    :param op: One op of a ``projection_delta`` or ``session_relocated`` record.
    :raises ValueError: The op replaces or removes an entry that is not there, which Vibe
        rejects too; it is not one of the five ops that Vibe writes; or it is a
        ``set_envelope`` without its state object.
    """
    kind = op.get("op")
    if kind == "append_entry":
        entries.append(op["entry"])
    elif kind == "replace_entry":
        index = next((i for i, entry in enumerate(entries) if entry.get("id") == op["id"]), None)
        if index is None:
            raise ValueError(f"replace_entry names an absent entry: {op['id']}")
        entries[index] = op["entry"]
    elif kind == "remove_entry":
        kept = [entry for entry in entries if entry.get("id") != op["id"]]
        if len(kept) == len(entries):
            raise ValueError(f"remove_entry names an absent entry: {op['id']}")
        entries[:] = kept
    elif kind == "set_history_entries":
        entries[:] = op["entries"]
    elif kind == "set_envelope":
        if not isinstance(op.get("state"), dict):
            raise ValueError("set_envelope has no state object")
    else:
        # Skipped, an op that Vibe does not write could be the next user message, and the
        # answer before it would pass for the answer to it.
        raise ValueError(f"unknown projection delta op: {kind!r}")


def _vibe_mcp_name(name: str) -> str:
    """Return the name that Vibe 3.2 gives an MCP server (``normalize_mcp_server_name``).

    Vibe keeps the server, and the descriptor records of its tools, under this name. The cut at
    256 characters can leave a ``_`` or ``-`` at the end, which Vibe strips when it reads the
    name back from ``mcp.json``, so it is stripped here too.

    :param name: The configured server name.
    :returns: The Vibe name; empty when ``name`` has no letter or digit.
    """
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name).strip("_-")[:256].strip("_-")


def _with_plugin_mcp(profile: AgentProfile, provider: str) -> Tuple[AgentProfile, FrozenSet[str]]:
    """Return ``profile`` with the installed plugins' MCP servers merged in, and its own names.

    It keeps the name that the launch-delivery guard checks (``test_mcp_launch_delivery.py``),
    so each profile load here still goes through :func:`with_plugin_mcp`. That merge rewrites
    ``mcpServers`` in place and keeps no record of the names it added, so the profile's own names
    are read first: startup waits only for those, and a plugin server that does not start leaves
    the terminal degraded, not broken.

    :param profile: The profile that ``load_agent_profile`` returned.
    :param provider: Provider key for the plugin transport matrix.
    :returns: The merged profile and the MCP server names that the profile declares itself.
    """
    declared = frozenset(profile.mcpServers or {})
    return with_plugin_mcp(profile, provider), declared


class ProviderError(Exception):
    """Raised when CAO cannot build a Vibe launch."""


class VibeCliProvider(BaseProvider):
    """Run an interactive Mistral Vibe session in a CAO terminal."""

    # get_status() reads OSC 7501 reports and a deadline, not the buffer.
    status_recheck_on_empty_buffer = True
    # The ``vibe`` script execs the binary ``vibe-rs`` with ``vibe`` as argv[0]: tmux on Linux
    # reads the command line, other readers the process name.
    foreground_commands = frozenset({"vibe", "vibe-rs"})

    @classmethod
    def honors_model(
        cls,
        agent_profile: Optional[str],
        profile: Optional[AgentProfile],
        requested_model: Optional[str],
    ) -> bool:
        """Return True: the model goes to ``vibe --model``."""
        return True

    @classmethod
    def honors_effort(cls, agent_profile: Optional[str], profile: Optional[AgentProfile]) -> bool:
        """Return True: the effort goes to ``vibe --thinking``."""
        return True

    def __init__(
        self,
        terminal_id: str,
        session_name: str,
        window_name: str,
        agent_profile: Optional[str] = None,
        allowed_tools: Optional[list] = None,
        skill_prompt: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ):
        """Keep the launch inputs; nothing is written before :meth:`initialize`.

        :param agent_profile: Name of the CAO agent profile, if any.
        :param model: Vibe model alias for ``--model``; else the profile's model.
        :param effort: Thinking level for ``--thinking``.
        """
        super().__init__(terminal_id, session_name, window_name, allowed_tools, skill_prompt)
        self._agent_profile = agent_profile
        self._model = model
        self._effort = effort
        self._root = CAO_HOME_DIR / "tmp" / "vibe" / terminal_id
        # The session is the agent's chat: it stays, next to the terminal logs, after cleanup.
        # Vibe puts its MCP descriptor cache in the parent of the session store, so that parent
        # must belong to this terminal alone: else another terminal's records end the MCP wait.
        self._sessions = LOG_DIR / "vibe" / terminal_id / "sessions"
        self._initialized = False
        self._state: Optional[str] = None
        self._own_error_reported = False
        self._awaiting_turn = False
        self._awaiting_turn_since: Optional[float] = None
        # Whether a turn ran when the awaited message was sent: Vibe reports no new turn for it.
        self._turn_active_at_dispatch = False
        # A message sent with no turn running started none in time (a swallowed Enter).
        self._turn_overdue = False
        self._log_seeded = False
        self._osc_carry = ""
        # Vibe names of the MCP servers: startup waits for the profile's own, a plugin server
        # only gets a warning.
        self._expected_mcp_servers: Tuple[str, ...] = ()
        self._plugin_mcp_servers: Tuple[str, ...] = ()

    @property
    def paste_enter_count(self) -> int:
        """Return 1: one Enter submits a bracketed paste, also a long one."""
        return 1

    @property
    def blocks_orchestrated_input_while_waiting_user_answer(self) -> bool:
        """Return True: an Enter in Vibe's permission dialog would allow the tool call."""
        return True

    @property
    def error_is_failed_turn(self) -> bool:
        """True while Vibe's own ``error`` report is the latest news of a CLI CAO saw start.

        A new message, any later report and an exit to the shell end it. A report restored
        from the log does not count: it can be older than the process in the pane.
        """
        return self._own_error_reported and bool(self.shell_baseline)

    @property
    def assume_processing_on_dispatch(self) -> bool:
        """Return True: Vibe reports nothing for a message until it starts the turn.

        Until then the last report is an earlier turn's ``done``, and the caller would take
        that turn's COMPLETED as the answer to this message. :meth:`get_status` gives no
        verdict meanwhile, so the dispatch PROCESSING holds until Vibe reports the turn or
        the wait for it expires.
        """
        return True

    @property
    def allow_raw_transcript_fallback(self) -> bool:
        """Return False: Vibe draws in the alternate screen, so the pane has only TUI rows.

        Without this, ``get_output`` would return those rows as the answer when the session
        store has none.
        """
        return False

    async def initialize(self) -> bool:
        """Start Vibe in the terminal and wait for its first ``idle`` report and MCP setup.

        Only the MCP servers that the profile declares itself are waited for. An agent-plugin
        server that has not registered by then is logged as a warning, and Vibe starts without it.

        :returns: True once Vibe and the profile's own MCP servers are ready.
        :raises TimeoutError: The shell, Vibe, or the profile's own MCP servers did not become
            ready in time; an MCP timeout names the profile servers that did not register.
        """
        profile, _ = self._load_profile()
        timeout = self.get_init_timeout(profile)
        deadline = time.monotonic() + timeout
        if not await wait_for_shell(self.terminal_id, timeout=timeout):
            raise shell_not_ready_error(
                f"Shell initialization timed out after {timeout}s", provider="vibe"
            )
        backend = get_backend()
        self.shell_baseline = backend.get_pane_current_command(self.session_name, self.window_name)
        command = self._build_command()
        mcp_baseline = (
            await asyncio.to_thread(self._read_mcp_descriptor_stamps)
            if self._expected_mcp_servers or self._plugin_mcp_servers
            else {}
        )
        backend.send_keys(self.session_name, self.window_name, command)
        remaining = max(1.0, deadline - time.monotonic())
        if not await wait_until_status(self.terminal_id, {TerminalStatus.IDLE}, timeout=remaining):
            raise provider_not_ready_error(
                f"Vibe initialization timed out after {timeout}s",
                provider="vibe",
                follows_init_timeout=True,
                init_timeout=timeout,
                init_timeout_setting=self.init_timeout_setting_of(profile),
            )
        if self._expected_mcp_servers:
            missing = await self._wait_for_mcp_servers(
                mcp_baseline, max(0.0, deadline - time.monotonic())
            )
            if missing:
                # the same deadline as the readiness wait (Copilot 5116296680: it was a bare
                # TimeoutError, so a client read it as unknown)
                raise provider_not_ready_error(
                    f"Vibe MCP servers failed to register after {timeout}s: {', '.join(missing)}",
                    provider="vibe",
                    follows_init_timeout=True,
                    init_timeout=timeout,
                    init_timeout_setting=self.init_timeout_setting_of(profile),
                )
        if self._plugin_mcp_servers:
            missing = await asyncio.to_thread(
                self._missing_mcp_servers, mcp_baseline, self._plugin_mcp_servers
            )
            if missing:
                logger.warning(
                    "Vibe terminal %s: agent-plugin MCP servers not registered at startup, "
                    "not waited for: %s",
                    self.terminal_id,
                    ", ".join(missing),
                )
        self._initialized = True
        return True

    def _read_mcp_descriptor_stamps(self) -> Dict[Path, Tuple[str, str]]:
        """Return ``{path: (sourceName, lastUsedAt)}`` for Vibe's persisted MCP descriptor records."""
        cache_dir = self._sessions.parent / "mcp-descriptors"
        if not cache_dir.is_dir():
            return {}
        stamps: Dict[Path, Tuple[str, str]] = {}
        for path in cache_dir.rglob("*.json"):
            if path.name.startswith("."):
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            source = record.get("sourceName")
            used_at = record.get("lastUsedAt")
            if isinstance(source, str) and isinstance(used_at, str):
                stamps[path] = (source, used_at)
        return stamps

    def _missing_mcp_servers(
        self, baseline: Dict[Path, Tuple[str, str]], names: Tuple[str, ...]
    ) -> Tuple[str, ...]:
        """Return the MCP servers in ``names`` that have no new or updated descriptor stamp.

        :param baseline: Descriptor stamps read before Vibe started.
        :param names: The server names to look for.
        :returns: The missing names in the order of ``names``; empty once all have registered.
        """
        seen = {
            source
            for path, (source, used_at) in self._read_mcp_descriptor_stamps().items()
            if baseline.get(path) != (source, used_at)
        }
        return tuple(name for name in names if name not in seen)

    async def _wait_for_mcp_servers(
        self, baseline: Dict[Path, Tuple[str, str]], timeout: float
    ) -> Tuple[str, ...]:
        """Poll Vibe's MCP descriptor store until the profile's own servers register.

        Each scan runs in a worker thread, so file I/O does not block the event loop.

        :param baseline: Descriptor stamps read before Vibe started.
        :param timeout: Seconds to wait.
        :returns: The servers still missing at the deadline; empty once all have registered.
        """
        deadline = time.monotonic() + timeout
        while True:
            missing = await asyncio.to_thread(
                self._missing_mcp_servers, baseline, self._expected_mcp_servers
            )
            remaining = deadline - time.monotonic()
            if not missing or remaining <= 0:
                return missing
            await asyncio.sleep(min(_MCP_WAIT_POLL_S, remaining))

    def _load_profile(self) -> Tuple[Optional[AgentProfile], FrozenSet[str]]:
        """Return the agent profile with the installed plugins' MCP servers merged in.

        :returns: The merged profile, or None without a profile name, and the MCP server names
            that the profile declares itself.
        """
        if self._agent_profile is None:
            return None, frozenset()
        return _with_plugin_mcp(load_agent_profile(self._agent_profile), ProviderType.VIBE.value)

    def _build_command(self) -> str:
        """Return the launch line and write the files it names under this terminal's directory.

        :returns: The shell line that starts Vibe.
        :raises ProviderError: ``vibe`` is not on ``PATH``, or an MCP server is not stdio.
        """
        if not shutil.which("vibe"):
            raise ProviderError("Mistral Vibe not found: 'vibe' is not on $PATH")
        profile, declared = self._load_profile()
        # mkdir applies the mode only to the last directory, and only when it creates it.
        for private in (self._root, self._sessions.parent, self._sessions):
            private.mkdir(parents=True, exist_ok=True, mode=0o700)
            private.chmod(0o700)
        env = {
            # The status comes only from these reports; a user config can turn them off.
            "VIBE_EXPERIMENTAL_ENABLE_TAB_STATUS": "true",
            # The answer is read from this store (extract_last_message_from_script).
            "VIBE_SESSION_LOGGING__ENABLED": "true",
            "VIBE_SESSION_LOGGING__SAVE_DIR": str(self._sessions),
        }
        args = ["vibe", "--trust", "--auto-approve"]
        model = self._model or (profile.model if profile else None)
        if model:
            args += ["--model", model]
        if self._effort:
            args += ["--thinking", self._effort]
        instructions = self._instructions(profile)
        if profile is not None and instructions:
            agents = self._root / "agents"
            agents.mkdir(exist_ok=True, mode=0o700)
            name = f"cao-{self.terminal_id}"
            agent = {"display_name": profile.name, "instructions": instructions}
            self._write_private(agents / f"{name}.toml", tomlkit.dumps(agent))
            env["VIBE_AGENT_PATHS"] = json.dumps([str(agents)])
            args += ["--agent", name]
        line = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
        servers = self._mcp_servers(profile, declared)
        self._expected_mcp_servers = tuple(entry["name"] for own, entry in servers if own)
        self._plugin_mcp_servers = tuple(entry["name"] for own, entry in servers if not own)
        if servers:
            path = self._root / "mcp.json"
            self._write_private(path, json.dumps([entry for _, entry in servers]))
            # Read when the line runs, so that server env values stay out of the shell history.
            line += f' VIBE_MCP_SERVERS="$(cat {shlex.quote(str(path))})"'
        return f"{line} {shlex.join(args)}"

    def _instructions(self, profile: Optional[AgentProfile]) -> str:
        """Return the text that Vibe appends to its system prompt for this terminal."""
        text = self._apply_skill_prompt((profile.system_prompt or "") if profile else "")
        if self._allowed_tools is not None and "*" not in self._allowed_tools:
            text = f"{SECURITY_PROMPT}\n{tool_constraint_instruction(self._allowed_tools)}\n{text}"
        return text

    def _mcp_servers(
        self, profile: Optional[AgentProfile], declared: FrozenSet[str]
    ) -> List[Tuple[bool, dict]]:
        """Return the MCP servers as Vibe ``mcp_servers`` entries for this terminal.

        Each entry has the name that Vibe gives the server (:func:`_vibe_mcp_name`). Two
        servers with one Vibe name would be one server in Vibe, so a profile server whose Vibe
        name is empty or taken fails the launch, and such an agent-plugin server is left out
        with a warning. The profile's servers come first, so an agent-plugin server never
        takes a profile server's name, and startup still waits for the profile server.

        :param profile: The profile with the agent-plugin servers merged in.
        :param declared: The server names that the profile declares itself.
        :returns: ``(declared by the profile, entry)`` pairs, the profile's servers first.
        :raises ProviderError: A server is not stdio or has an empty command, or a profile
            server's Vibe name is empty or taken by another profile server.
        """
        configured = (profile.mcpServers or {}) if profile else {}
        servers: List[Tuple[bool, dict]] = []
        owners: Dict[str, str] = {}
        for name in sorted(configured, key=lambda server: server not in declared):
            vibe_name = _vibe_mcp_name(name)
            if not vibe_name or vibe_name in owners:
                problem = (
                    f"becomes '{vibe_name}' in Vibe, as '{owners[vibe_name]}' does"
                    if vibe_name
                    else "has no letter or digit, so Vibe gives it no name"
                )
                if name in declared:
                    raise ProviderError(f"MCP server '{name}' {problem}")
                logger.warning(
                    "Vibe terminal %s: agent-plugin MCP server '%s' %s; it is left out",
                    self.terminal_id,
                    name,
                    problem,
                )
                continue
            owners[vibe_name] = name
            raw = configured[name]
            config = raw if isinstance(raw, dict) else raw.model_dump(exclude_none=True)
            config = resolve_mcp_server_config(config, persisted=False, name=name)
            if "command" not in config:
                raise ProviderError(
                    f"MCP server '{name}' has no command; Vibe gets stdio servers only"
                )
            if not config["command"]:
                raise ProviderError(f"MCP server '{name}' has an empty command")
            config = forward_terminal_identity(config, self.terminal_id, server_name=name)
            entry = {key: config[key] for key in _MCP_STDIO_KEYS if key in config}
            # Vibe splits a command string at spaces (``MCPStdio.argv``); as a list item, a
            # path such as "/My App/bin/cao-mcp-server" stays one argument.
            command = config["command"]
            entry["command"] = [command] if isinstance(command, str) else list(command)
            servers.append((name in declared, {"name": vibe_name, "transport": "stdio", **entry}))
        return servers

    @staticmethod
    def _write_private(path, content: str) -> None:
        """Write ``content`` to a file that only the owner can read."""
        path.touch(mode=0o600)
        path.write_text(content, encoding="utf-8")

    def record_status_chunk(self, chunk: str, epoch: int) -> None:
        """Keep Vibe's latest OSC 7501 state; called for each chunk under the monitor lock.

        A turn report ends the wait for a new turn and shows that a message was dispatched,
        also to a provider rebuilt after a restart whose log tail held no report. A ``done``
        while a message sent outside a turn waits belongs to an earlier turn and ends nothing.
        """
        data = self._osc_carry + chunk
        reports = _PROGRAM_STATUS_PATTERN.findall(data)
        states = [state for state, _ in reports]
        if reports:
            self._state = states[-1]
            # Before startup ends and after cleanup, an exit is not looked for.
            self._own_error_reported = self._initialized and self._is_error_report_from(
                "vibe", *reports[-1]
            )
            if any(s in ("working", "blocked", "error") for s in states) or (
                "done" in states and (not self._awaiting_turn or self._turn_active_at_dispatch)
            ):
                self._awaiting_turn = False
                self._awaiting_turn_since = None
                self._turn_active_at_dispatch = False
                self._turn_overdue = False
                self._task_dispatched = True
        # A read can end inside a report; keep its start for the next chunk.
        start = data.rfind(_OSC_START)
        if start != -1 and not _OSC_TERMINATOR_RE.search(data, start + 2):
            self._osc_carry = data[start:][-_OSC_CARRY_MAX:]
        else:
            self._osc_carry = "\x1b" if data.endswith("\x1b") else ""

    def _seed_state_from_log(self) -> None:
        """Seed the status from ``logs/terminal/<id>.log`` before the first status read or message.

        This restores a provider rebuilt after a server restart. A live report that came first
        stays the state. Any turn report in the log means that a message was dispatched before
        the restart.
        """
        self._log_seeded = True
        log_path = LOG_DIR / "terminal" / f"{self.terminal_id}.log"
        try:
            with log_path.open("rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - _RESTORE_LOG_TAIL_BYTES))
                tail = handle.read().decode("utf-8", errors="ignore")
        except OSError:
            return
        states = [state for state, _ in _PROGRAM_STATUS_PATTERN.findall(tail)]
        if states and self._state is None:
            self._state = states[-1]
        if any(state in ("working", "blocked", "error", "done") for state in states):
            self._task_dispatched = True

    def get_status(self, buffer: str) -> TerminalStatus:
        """Return the status from Vibe's latest OSC 7501 report; the screen text is not read.

        After a message, a turn that ran at dispatch keeps its status. Otherwise there is no
        verdict (UNKNOWN) until Vibe reports the new turn, so StatusMonitor keeps its dispatch
        PROCESSING and paste echo does not pass for a started turn; after 15 s without a
        report, the status is ERROR.
        """
        native = self._resolve_native_status(buffer)
        if native is not None:
            return native
        if self._initialized and self.shell_baseline:
            command = get_backend().get_pane_current_command(self.session_name, self.window_name)
            if command == self.shell_baseline:
                # The report was a CLI's that is gone; the next one must send its own.
                self._own_error_reported = False
                return TerminalStatus.ERROR
        if not self._log_seeded:
            self._seed_state_from_log()
        if self._awaiting_turn:
            if (
                self._awaiting_turn_since is None
                or time.monotonic() - self._awaiting_turn_since < _AWAITING_TURN_TIMEOUT_S
            ):
                # Vibe reports no new turn for a message sent during a turn, so that turn's
                # status counts. Otherwise the last report is from an earlier turn.
                if self._turn_active_at_dispatch and self._state is not None:
                    return _STATE_STATUS.get(self._state, TerminalStatus.UNKNOWN)
                return TerminalStatus.UNKNOWN
            # No turn report came. Vibe reports none for a message sent during a turn, so that
            # turn's status counts. Any other message started no turn (a swallowed Enter), and
            # the last report would pass the earlier turn's answer off as the answer to it.
            self._awaiting_turn = False
            self._awaiting_turn_since = None
            self._turn_overdue = not self._turn_active_at_dispatch
            self._turn_active_at_dispatch = False
        if self._turn_overdue:
            return TerminalStatus.ERROR
        if self._state is None:
            # No report yet: Vibe has not started, or the backend passes no output (herdr).
            # Checked after the wait for a turn report, which expires also with no report.
            return TerminalStatus.UNKNOWN
        if self._state == "done":
            # A dispatch is known from a message, a live turn report or one in the log.
            return TerminalStatus.COMPLETED if self._task_dispatched else TerminalStatus.IDLE
        return _STATE_STATUS.get(self._state, TerminalStatus.UNKNOWN)

    def mark_input_received(self) -> None:
        """Start the wait for the turn report of this message; see :meth:`get_status`.

        Notes whether a turn runs: a message sent during a turn starts no new turn report. A
        provider rebuilt after a restart can get a message before its first status read, so
        the log is read first.
        """
        if not self._log_seeded:
            self._seed_state_from_log()
        super().mark_input_received()
        self._own_error_reported = False
        self._awaiting_turn = True
        self._awaiting_turn_since = time.monotonic()
        self._turn_active_at_dispatch = self._state in ("working", "blocked")
        self._turn_overdue = False

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Return the answer to the last message, read from Vibe's session journal.

        The pane is not read: Vibe draws in the alternate screen, so the tmux
        history holds only the visible rows of a long answer. The journal has
        the answer when Vibe reports ``done``; the snapshot comes later. Vibe
        deletes a journal segment only after a later turn ends. The store read is
        that of the root session: a subagent's session store lies next to it.

        When a ``post_agent`` hook sends a turn back, Vibe marks the answer it
        replaces as discarded for a retry. The answer of each such attempt comes
        before the final one, because a reply to a hook can say nothing about the task.
        An answer that only repeats the answer before it is given once. Text that Vibe
        discarded for another cause (a failure, an interrupt or a steer) is no answer.

        :param script_output: The pane text, not read (see above).
        :returns: The answer to the last message.
        :raises OutputExtractionError: There is no root session store with ``CURRENT``, no
            answer after the last message, or a journal file or record cannot be read (Vibe
            removed it, or it is malformed). A manifest, projection state or journal segment
            that the current generation names counts as removed, and so does a record missing
            from the segment.
        """
        try:
            return self._read_last_message()
        except OutputExtractionError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # terminal_service's output retry and fallback catch only ValueError.
            raise OutputExtractionError(f"Failed to read Vibe session journal: {exc}") from exc

    def _read_last_message(self) -> str:
        """Return the answer to the last message; see :meth:`extract_last_message_from_script`.

        :returns: The answer to the last message.
        :raises OutputExtractionError: There is no root session store, or no answer after the
            last message.
        :raises ValueError: The manifest's ``first_sequence`` is not a record number, or the
            named segment does not hold the records from it on without a gap; a record has no
            type or one that Vibe 3.2.0 does not write; a projection record's watermark is below
            the snapshot's or the last applied record's, its delta is not a list, or it has an
            op that :func:`_apply_delta` rejects; or an assistant entry's ``outcome`` is not an
            object.
        """
        session_dir, manifest = self._root_session()
        projection = manifest["projection_state"]
        entries: List[dict] = []
        for chunk_id in projection.get("chunks") or ():
            chunk_path = session_dir / "chunks" / f"{chunk_id}.json"
            entries.extend(json.loads(chunk_path.read_text(encoding="utf-8")))
        # Vibe replays a projection record only when its watermark is not below the snapshot's
        # or that of the last record it applied (``_storage.py:6178-6232``): one below it holds
        # an older history.
        state_path = session_dir / "generations" / manifest["generation"] / projection["path"]
        watermark = json.loads(state_path.read_text(encoding="utf-8"))["watermark"]
        # Only the segment that the manifest names continues this snapshot. Vibe keeps the
        # one before it too, which would give an earlier answer if the named one is gone.
        segment = manifest["recovery_journal_segment"]
        expected = segment["first_sequence"]
        if isinstance(expected, bool) or not isinstance(expected, int) or expected < 1:
            raise ValueError(f"first_sequence is not a record number: {expected!r}")
        path = session_dir / "journal" / Path(segment["path"]).name
        # The bytes after the last newline are a line that Vibe is still writing; split in
        # bytes so a partial multi-byte UTF-8 sequence at the tail never fails decoding.
        for raw_line in path.read_bytes().split(b"\n")[:-1]:
            record = json.loads(raw_line.decode("utf-8"))
            # Vibe numbers every record and reads a segment only without a gap (``_read_journal``):
            # a lost record can be the new user message, which would leave the snapshot's answer.
            sequence = record.get("sequence")
            if isinstance(sequence, bool) or sequence != expected:
                raise ValueError(f"sequence gap: expected {expected}, got {sequence!r}")
            expected += 1
            kind = record.get("type")
            if kind in ("projection_delta", "session_relocated", "projection_advanced"):
                payload = record["payload"]
                if payload["watermark"] < watermark:
                    raise ValueError(
                        f"projection watermark went back: {payload['watermark']} after {watermark}"
                    )
                if kind == "projection_advanced":
                    # A whole projection, which Vibe 3.2.0 still reads but no longer writes.
                    entries = list(payload["snapshot"]["history"]["entries"])
                elif not isinstance(payload["delta"], list):
                    # Vibe's models need a list; a null or false one would pass for an empty delta.
                    raise ValueError(
                        f"projection delta is not a list: {type(payload['delta']).__name__}"
                    )
                elif payload["delta"]:
                    for op in payload["delta"]:
                        _apply_delta(entries, op)
                else:
                    # Only facts or the session's place changed; Vibe keeps the watermark then.
                    continue
                watermark = payload["watermark"]
            elif kind not in _HISTORY_NEUTRAL_RECORDS:
                # Skipped, a record that Vibe does not write could carry the next user message,
                # and the answer before it would pass for the answer to it.
                raise ValueError(f"unknown journal record type: {kind!r}")
        answers: List[str] = []
        retried = False
        for entry in entries:
            if entry.get("type") != "message":
                continue
            if entry.get("role") == "user":
                answers, retried = [], False
                continue
            if entry.get("role") != "assistant":
                continue
            outcome = entry.get("outcome")
            if outcome is not None and not isinstance(outcome, dict):
                raise ValueError(f"entry outcome is not an object: {outcome!r}")
            # Vibe keeps a discarded message in the history; only a retry's is an answer.
            if (
                isinstance(outcome, dict)
                and outcome.get("type") == "discarded"
                and outcome.get("cause") != "retry"
            ):
                continue
            parts = entry.get("content") or []
            text = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
            if not text:
                continue
            is_retried = isinstance(outcome, dict) and outcome.get("cause") == "retry"
            # Only the last message of an attempt counts; one after a retried message starts the next.
            if answers and not retried:
                answers[-1] = text
            else:
                answers.append(text)
            retried = is_retried
        if not answers:
            raise OutputExtractionError("Vibe has written no answer to the last message")
        return "\n\n".join(a for i, a in enumerate(answers) if i == 0 or a != answers[i - 1])

    def _root_session(self) -> Tuple[Path, dict]:
        """Return the store and current manifest of the root session that wrote last.

        Vibe runs subagents by default and writes each one's session store next to the
        root's, so the newest journal can belong to a child, whose answer is not the
        terminal's. The child's runtime state names its parent (``_host.py``). Vibe opens a
        store only through ``CURRENT`` (``UnifiedSessionStore.exists``), so a store without it
        is no session yet and tells no parent.

        :returns: The session store and the manifest of its current generation.
        :raises OutputExtractionError: No root session store with a journal has ``CURRENT``.
        """
        journals = sorted(
            self._sessions.glob("unified/*/journal/*.jsonl"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for session_dir in dict.fromkeys(path.parent.parent for path in journals):
            if not (session_dir / "CURRENT").is_file():
                continue
            manifest, runtime = _current_generation(session_dir)
            if runtime["session_metadata"].get("parent_session_id") is None:
                return session_dir, manifest
        raise OutputExtractionError(f"No Vibe root session under {self._sessions}")

    def exit_cli(self) -> str:
        """Return Vibe's exit command."""
        return "/exit"

    def cleanup(self) -> bool:
        """Delete this terminal's agent file and MCP overlay; the session store stays.

        :returns: True once the directory is gone, False when it could not be deleted: the
            caller then keeps the terminal's record, so a later cleanup can try again.
        """
        self._initialized = False
        self._own_error_reported = False
        try:
            shutil.rmtree(self._root)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Vibe cleanup failed for %s: %s", self._root, exc)
            return False
        return True
