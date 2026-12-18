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

import json
import logging
import re
import shlex
import shutil
import time
from typing import Dict, List, Optional

import tomlkit

from cli_agent_orchestrator.agent_plugins.mcp_delivery import with_plugin_mcp as _with_plugin_mcp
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
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status
from cli_agent_orchestrator.utils.tool_mapping import tool_constraint_instruction

logger = logging.getLogger(__name__)

# ``ESC ] 7501 ; state=<state>[:<key>=<value>...]``, ended by BEL or ST.
_PROGRAM_STATUS_PATTERN = re.compile(r"\x1b\]7501;state=([a-z]+)(?::[^\x07\x1b]*)?(?:\x07|\x1b\\)")
_OSC_TERMINATOR_RE = re.compile(r"\x07|\x1b\\")
_OSC_START = "\x1b]"
_OSC_CARRY_MAX = 4096
# Bounds the post-dispatch PROCESSING latch when a swallowed Enter or command starts no Vibe turn.
_AWAITING_TURN_TIMEOUT_S = 15.0
# Tail of logs/terminal/<id>.log scanned once to seed status on a provider rebuilt after restart.
_RESTORE_LOG_TAIL_BYTES = 65536
_STATE_STATUS = {
    "working": TerminalStatus.PROCESSING,
    "blocked": TerminalStatus.WAITING_USER_ANSWER,
    "error": TerminalStatus.ERROR,
}
_MCP_STDIO_KEYS = ("command", "args", "env", "cwd")


def _apply_delta(entries: Dict[str, dict], op: dict) -> None:
    """Apply one session-journal delta to ``entries``, Vibe's projection of the session in order."""
    kind = op.get("op")
    if kind == "append_entry":
        entries.pop(op["entry"]["id"], None)
        entries[op["entry"]["id"]] = op["entry"]
    elif kind == "replace_entry":
        entries[op["id"]] = op["entry"]
    elif kind == "remove_entry":
        entries.pop(op["id"], None)


class ProviderError(Exception):
    """Raised when CAO cannot build a Vibe launch."""


class VibeCliProvider(BaseProvider):
    """Run an interactive Mistral Vibe session in a CAO terminal."""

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
        self._sessions = LOG_DIR / "vibe" / terminal_id
        self._initialized = False
        self._state: Optional[str] = None
        self._awaiting_turn = False
        self._awaiting_turn_since: Optional[float] = None
        self._log_seeded = False
        self._osc_carry = ""

    @property
    def paste_enter_count(self) -> int:
        """Return 1: one Enter submits a bracketed paste, also a long one."""
        return 1

    @property
    def blocks_orchestrated_input_while_waiting_user_answer(self) -> bool:
        """Return True: an Enter in Vibe's permission dialog would allow the tool call."""
        return True

    async def initialize(self) -> bool:
        """Start Vibe in the terminal and wait for its first ``idle`` report.

        :raises TimeoutError: The shell or Vibe did not become ready in time.
        """
        timeout = self.get_init_timeout(self._load_profile())
        if not await wait_for_shell(self.terminal_id, timeout=timeout):
            raise TimeoutError(f"Shell initialization timed out after {timeout}s")
        backend = get_backend()
        self.shell_baseline = backend.get_pane_current_command(self.session_name, self.window_name)
        backend.send_keys(self.session_name, self.window_name, self._build_command())
        if not await wait_until_status(self.terminal_id, {TerminalStatus.IDLE}, timeout=timeout):
            raise TimeoutError(f"Vibe initialization timed out after {timeout}s")
        self._initialized = True
        return True

    def _load_profile(self) -> Optional[AgentProfile]:
        """Return the agent profile with the installed plugins' MCP servers merged in."""
        if self._agent_profile is None:
            return None
        return _with_plugin_mcp(load_agent_profile(self._agent_profile), ProviderType.VIBE.value)

    def _build_command(self) -> str:
        """Return the launch line and write the files it names under this terminal's directory.

        :raises ProviderError: ``vibe`` is not on ``PATH``, or an MCP server is not stdio.
        """
        if not shutil.which("vibe"):
            raise ProviderError("Mistral Vibe not found: 'vibe' is not on $PATH")
        profile = self._load_profile()
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._sessions.mkdir(parents=True, exist_ok=True, mode=0o700)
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
        servers = self._mcp_servers(profile)
        if servers:
            path = self._root / "mcp.json"
            self._write_private(path, json.dumps(servers))
            # Read when the line runs, so that server env values stay out of the shell history.
            line += f' VIBE_MCP_SERVERS="$(cat {shlex.quote(str(path))})"'
        return f"{line} {shlex.join(args)}"

    def _instructions(self, profile: Optional[AgentProfile]) -> str:
        """Return the text that Vibe appends to its system prompt for this terminal."""
        text = self._apply_skill_prompt((profile.system_prompt or "") if profile else "")
        if self._allowed_tools is not None and "*" not in self._allowed_tools:
            text = f"{SECURITY_PROMPT}\n{tool_constraint_instruction(self._allowed_tools)}\n{text}"
        return text

    def _mcp_servers(self, profile: Optional[AgentProfile]) -> List[dict]:
        """Return the profile's MCP servers as Vibe ``mcp_servers`` entries for this terminal."""
        servers = []
        for name, raw in ((profile.mcpServers or {}) if profile else {}).items():
            config = raw if isinstance(raw, dict) else raw.model_dump(exclude_none=True)
            config = resolve_mcp_server_config(config, persisted=False, name=name)
            if "command" not in config:
                raise ProviderError(
                    f"MCP server '{name}' has no command; Vibe gets stdio servers only"
                )
            config = forward_terminal_identity(config, self.terminal_id, server_name=name)
            entry = {key: config[key] for key in _MCP_STDIO_KEYS if key in config}
            servers.append({"name": name, "transport": "stdio", **entry})
        return servers

    @staticmethod
    def _write_private(path, content: str) -> None:
        """Write ``content`` to a file that only the owner can read."""
        path.touch(mode=0o600)
        path.write_text(content, encoding="utf-8")

    def record_status_chunk(self, chunk: str, epoch: int) -> None:
        """Keep Vibe's latest OSC 7501 state; called for each chunk under the monitor lock."""
        data = self._osc_carry + chunk
        states = _PROGRAM_STATUS_PATTERN.findall(data)
        if states:
            self._state = states[-1]
            if any(s in ("working", "blocked", "error") for s in states):
                self._awaiting_turn = False
                self._awaiting_turn_since = None
        # A read can end inside a report; keep its start for the next chunk.
        start = data.rfind(_OSC_START)
        if start != -1 and not _OSC_TERMINATOR_RE.search(data, start + 2):
            self._osc_carry = data[start:][-_OSC_CARRY_MAX:]
        else:
            self._osc_carry = "\x1b" if data.endswith("\x1b") else ""

    def _seed_state_from_log(self) -> None:
        """Seed ``_state`` once from ``logs/terminal/<id>.log`` after a server restart."""
        self._log_seeded = True
        log_path = LOG_DIR / "terminal" / f"{self.terminal_id}.log"
        try:
            with log_path.open("rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - _RESTORE_LOG_TAIL_BYTES))
                tail = handle.read().decode("utf-8", errors="ignore")
        except OSError:
            return
        states = _PROGRAM_STATUS_PATTERN.findall(tail)
        if states:
            self._state = states[-1]
            if self._state == "done":
                self._task_dispatched = True

    def get_status(self, buffer: str) -> TerminalStatus:
        """Return the status from Vibe's latest OSC 7501 report; the screen text is not read."""
        native = self._resolve_native_status(buffer)
        if native is not None:
            return native
        if self._initialized and self.shell_baseline:
            command = get_backend().get_pane_current_command(self.session_name, self.window_name)
            if command == self.shell_baseline:
                return TerminalStatus.ERROR
        if self._state is None and not self._log_seeded:
            self._seed_state_from_log()
        if self._state is None:
            # No report yet: Vibe has not started, or the backend passes no output (herdr).
            return TerminalStatus.UNKNOWN
        if self._awaiting_turn:
            if (
                self._awaiting_turn_since is not None
                and time.monotonic() - self._awaiting_turn_since >= _AWAITING_TURN_TIMEOUT_S
            ):
                # Do not leave a swallowed submit wedged in PROCESSING or stale COMPLETED.
                return TerminalStatus.IDLE
            # Until Vibe reports ``working``, the last report is from an earlier turn.
            return TerminalStatus.PROCESSING
        if self._state in ("idle", "done"):
            return TerminalStatus.COMPLETED if self._task_dispatched else TerminalStatus.IDLE
        return _STATE_STATUS.get(self._state, TerminalStatus.UNKNOWN)

    def mark_input_received(self) -> None:
        """Hold the status at PROCESSING until Vibe starts the turn for this message."""
        super().mark_input_received()
        self._awaiting_turn = True
        self._awaiting_turn_since = time.monotonic()

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Return the answer to the last message, read from Vibe's session journal.

        The pane is not read: Vibe draws in the alternate screen, so the tmux
        history holds only the visible rows of a long answer. The journal has
        the answer when Vibe reports ``done``; the snapshot comes later. Vibe
        deletes a journal segment only after a later turn ends.

        When a ``post_agent`` hook sends a turn back, Vibe marks the answer it
        replaces as discarded for a retry. The answer of each such attempt comes
        before the final one, because a reply to a hook can say nothing about the task.
        An answer that only repeats the answer before it is given once.

        :raises OutputExtractionError: There is no journal, or no answer after the last message.
        """
        journals = sorted(
            self._sessions.glob("unified/*/journal/*.jsonl"),
            key=lambda path: path.stat().st_mtime,
        )
        if not journals:
            raise OutputExtractionError(f"No Vibe session journal under {self._sessions}")
        entries: Dict[str, dict] = {}
        for path in sorted(journals[-1].parent.glob("*.jsonl")):
            # The bytes after the last newline are a line that Vibe is still writing; split in
            # bytes so a partial multi-byte UTF-8 sequence at the tail never fails decoding.
            for raw_line in path.read_bytes().split(b"\n")[:-1]:
                record = json.loads(raw_line.decode("utf-8"))
                if record.get("type") == "projection_delta":
                    for op in record["payload"]["delta"]:
                        _apply_delta(entries, op)
        answers: List[str] = []
        retried = False
        for entry in entries.values():
            if entry.get("type") != "message":
                continue
            if entry.get("role") == "user":
                answers, retried = [], False
                continue
            parts = entry.get("content") or []
            text = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
            if entry.get("role") != "assistant" or not text:
                continue
            is_retried = (entry.get("outcome") or {}).get("cause") == "retry"
            # Only the last message of an attempt counts; one after a retried message starts the next.
            if answers and not retried:
                answers[-1] = text
            else:
                answers.append(text)
            retried = is_retried
        if not answers:
            raise OutputExtractionError("Vibe has written no answer to the last message")
        return "\n\n".join(a for i, a in enumerate(answers) if i == 0 or a != answers[i - 1])

    def exit_cli(self) -> str:
        """Return Vibe's exit command."""
        return "/exit"

    def cleanup(self) -> None:
        """Delete this terminal's agent file and MCP overlay; the session store stays."""
        try:
            shutil.rmtree(self._root)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Vibe cleanup failed for %s: %s", self._root, exc)
        self._initialized = False
