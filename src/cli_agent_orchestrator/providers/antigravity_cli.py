"""Antigravity CLI (``agy``) provider implementation.

Antigravity CLI (https://antigravity.google) is Google's terminal-native AI
coding agent — the successor to the Gemini CLI after Google retired the free
Gemini Code Assist "Login with Google" path for the ``gemini`` binary on
2026-06-18. The CLI is invoked via the ``agy`` binary
(``curl -fsSL https://antigravity.google/cli/install.sh | bash``).

Key characteristics (observed on ``agy`` 1.0.10, full-screen TUI):

- Command: ``agy`` with ``--dangerously-skip-permissions`` to auto-approve tool
  calls so orchestrated (handoff / assign) flows do not block on per-tool
  approval prompts, ``--model "<name>"`` to pick a model (human-readable
  strings such as ``"Gemini 3.1 Pro (High)"`` — see ``agy models``), and
  ``-i "<prompt>"`` (``--prompt-interactive``) to inject the agent profile's
  system prompt as the first message and then continue interactively.
- Idle prompt: a ``>`` input box delimited by full-width ``─`` (U+2500) rule
  lines, with the footer hint ``? for shortcuts`` and the model name in the
  status bar.
- Processing: the footer flips to ``esc to cancel`` and a braille spinner line
  (``⣯ Generating...`` / ``⣽ Working...`` — the word varies) appears. The
  footer marker is the reliable, render-stable signal (it survives
  ``strip_terminal_escapes``); the spinner word is not.
- Completed: the response is rendered (2-space indented) between the echoed
  ``> <query>`` line and the input box, and the footer returns to
  ``? for shortcuts``.
- MCP config: written to ``~/.gemini/config/mcp_config.json`` under the
  top-level ``mcpServers`` key (``agy`` reads MCP servers from this fixed
  path; there is no per-invocation override flag). Every ``agy`` process
  starts every server in that file, so entries must not pin a terminal
  identity: ``cao-mcp-server`` takes ``CAO_TERMINAL_ID`` from the ``agy``
  process environment instead (see ``_register_mcp_servers``, issue #940).
- System prompt / role: ``agy`` honors a guarded ``-i`` instruction (verified:
  it adopts the role and waits without exploring when told to). The profile
  body, skill catalog, and (when tool-restricted) the security prompt are
  injected this way.
- Exit: ``/quit`` (slash command) — also exits on Ctrl-D pressed twice.

Status detection mirrors the structural, footer-anchored approach used by the
Cursor CLI provider: the presence of ``esc to cancel`` means PROCESSING; the
presence of ``? for shortcuts`` means IDLE / COMPLETED (split on a turn
counter, since the TUI looks identical in both states).
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import List, Optional

from cli_agent_orchestrator.agent_plugins.mcp_delivery import with_plugin_mcp as _with_plugin_mcp
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.constants import SECURITY_PROMPT
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import BaseProvider
from cli_agent_orchestrator.services.settings_service import get_server_settings
from cli_agent_orchestrator.utils.agent_profiles import load_agent_profile
from cli_agent_orchestrator.utils.mcp_resolution import resolve_cao_mcp_command
from cli_agent_orchestrator.utils.start_failure import (
    provider_not_ready_error,
    shell_not_ready_error,
)
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

logger = logging.getLogger(__name__)

# Serializes concurrent _register_mcp_servers()/_unregister_mcp_servers()
# read-modify-writes to ~/.gemini/config/mcp_config.json -- after the async
# conversion (issue #494), both paths run on worker threads (initialize() via
# asyncio.to_thread, cleanup() via loop.run_in_executor), so N concurrent
# inits/teardowns can race the shared file. Without a lock, one thread's write
# can clobber another's read-before-write, silently dropping a concurrently-
# registered (or unregistered) server.
_MCP_CONFIG_WRITE_LOCK = threading.Lock()

# The successful-init shape of ``initialize``: a shell wait of
# ``SHELL_WAIT_TIMEOUT_S``, then a startup-dialog phase and a readiness phase
# each capped at ``max(READY_TIMEOUT_FLOOR_S, provider_init_timeout)``. A
# CLIENT prices its wait for a synchronous create from these
# (``utils.init_allowance``, issue #710), so they are module constants here,
# next to the code that spends them, rather than a copy over there that a
# change here would silently leave short.
SHELL_WAIT_TIMEOUT_S = 10.0
READY_TIMEOUT_FLOOR_S = 180.0

# Field CAO adds to every entry it manages in agy's shared mcp_config.json:
# the terminal ids currently using that entry. One entry serves every
# terminal whose profile declares the same server config, so it is removed
# only when its last user goes. agy ignores entry fields it does not know
# (and its /mcp panel preserves them since 1.1.16), so the ownership record
# travels with the entry it describes.
_MCP_OWNERS_FIELD = "caoTerminalIds"


def _shared_mcp_entry_key(server_name: str, entry: dict) -> str:
    """Key for a shared entry: the server name plus a digest of its config.

    Terminals whose profiles declare the same server config share one key (so
    one entry, one server per ``agy`` process); a profile that declares the
    same server name with a different config gets its own key instead of
    overwriting another terminal's entry. The key is stable across terminals
    and restarts, so the tool names ``agy`` shows the model stay stable too.
    """
    canonical = json.dumps(entry, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]
    return f"{server_name}-{digest}"


def _mcp_entry_owners(entry: object) -> Optional[List[str]]:
    """Owning terminal ids of a CAO-managed entry, or None for any other entry."""
    if not isinstance(entry, dict) or _MCP_OWNERS_FIELD not in entry:
        return None
    owners = entry[_MCP_OWNERS_FIELD]
    if not isinstance(owners, list):
        return []
    return [owner for owner in owners if isinstance(owner, str) and owner]


def _is_pinned_terminal_entry(key: str, entry: object) -> bool:
    """True for an entry in the per-terminal shape CAO wrote before #940.

    That shape is keyed ``{server_name}-{terminal_id}`` and pins
    ``CAO_TERMINAL_ID`` in its env. Because every ``agy`` process starts every
    server in the file, such an entry hands that terminal's identity to every
    other worker that launches while it exists.
    """
    if not isinstance(entry, dict) or _MCP_OWNERS_FIELD in entry:
        return False
    env = entry.get("env")
    terminal_id = env.get("CAO_TERMINAL_ID") if isinstance(env, dict) else None
    return isinstance(terminal_id, str) and bool(terminal_id) and key.endswith(f"-{terminal_id}")


def _write_mcp_config_atomically(path: Path, config: dict) -> None:
    """Write ``config`` to ``path`` via a temp file + ``os.replace``, keeping its mode."""
    tmp_path = path.with_suffix(".json.tmp")
    with open(tmp_path, "w") as f:
        json.dump(config, f, indent=2)
    if path.exists():
        os.chmod(tmp_path, stat.S_IMODE(os.stat(path).st_mode))
    os.replace(tmp_path, path)


def _log_cleanup_exception(fut: asyncio.Future) -> None:
    """Done-callback for the offloaded _unregister_mcp_servers future."""
    exc = fut.exception()
    if exc is not None:
        logger.error("_unregister_mcp_servers raised during cleanup: %s", exc, exc_info=exc)


class ProviderError(Exception):
    """Exception raised for Antigravity CLI provider-specific errors."""

    pass


# =============================================================================
# Regex patterns for Antigravity CLI (agy) output analysis
# =============================================================================

# PROCESSING footer hint. ``agy`` renders "esc to cancel" on the footer line
# every frame the agent is working on a turn; it is replaced by
# "? for shortcuts" once the turn completes. This is the reliable, render-
# stable processing signal (it survives ``strip_terminal_escapes``).
PROCESSING_FOOTER_PATTERN = r"esc to cancel"

# IDLE / COMPLETED footer hint, shown whenever the input box is ready.
IDLE_FOOTER_PATTERN = r"\?\s*for shortcuts"
# Same hint for log-file pre-checks (no ANSI involved).
IDLE_FOOTER_PATTERN_LOG = r"\?\s*for shortcuts"

# Braille spinner + status word (e.g. "⣯ Generating...", "⣽ Working...").
# Secondary processing signal; the word varies so we match the glyph + ellipsis.
PROCESSING_SPINNER_PATTERN = r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷][^\n]*(?:\.\.\.|…)"

# Echoed user query line: "> <text>" (non-empty after the prompt char).
# Start-of-line anchored so it does not match the empty idle prompt ("> ").
QUERY_PROMPT_PATTERN = r"^\s*>\s+\S"

# Empty idle input prompt: a lone "> " on its own line.
IDLE_PROMPT_PATTERN = r"^\s*>\s*$"

# Full-width horizontal rule (U+2500) delimiting the input box / transcript
# sections. Anchored to a full line; tolerates surrounding whitespace.
SEPARATOR_PATTERN = r"^\s*─{20,}\s*$"

# Workspace-trust dialog shown on the FIRST launch in an untrusted directory:
# "Antigravity CLI requires permission to read, edit, and execute files here."
# with a "> Yes, I trust this folder / No, exit" picker (Yes pre-selected).
# --dangerously-skip-permissions covers tool approvals, NOT this workspace-trust
# gate, so CAO (which launches agy in a fresh session cwd) hits it and init
# hangs — the picker matches WAITING_USER_ANSWER and never reads IDLE. Dismissed
# in initialize() by sending Enter (accepts the pre-selected "Yes").
TRUST_PROMPT_PATTERN = r"Yes, I trust this folder|requires permission to read, edit"

# Feedback-survey dialog agy occasionally shows right after startup ("How's
# the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip"). Like the
# trust picker it blocks IDLE until answered — dismissed by sending "0"
# (Skip) + Enter. Note the ready footer ("? for shortcuts") stays visible
# UNDER this dialog, so it must be checked before any idle-footer early-exit.
SURVEY_PROMPT_PATTERN = r"How'?s the CLI experience so far"

# Interactive prompts that block on user input (approval dialogs, pickers).
# With --dangerously-skip-permissions these are rare, but we still classify
# them as WAITING_USER_ANSWER so orchestrated input is not mistaken for the
# answer to such a prompt.
WAITING_USER_ANSWER_PATTERN = (
    r"(?:↑/↓\s*(?:to )?[Nn]avigate)"
    r"|(?:\[\s*y\s*/\s*n\s*\])"
    r"|(?:Allow once|Allow always|Do you want to (?:allow|run|proceed))"
    r"|(?:enter Toggle|enter Confirm)"
)

# Error patterns surfaced on the agent's own output / a crashed binary.
ERROR_PATTERN = (
    r"^(?:Error:|ERROR:|panic:|agy: .*(?:error|failed)|Traceback \(most recent call last\):)"
)

# Tail window (chars) scanned for the footer markers. The footer is rendered
# in the last few hundred bytes of every TUI frame; 2KB is well within the
# StatusMonitor's rolling buffer and avoids flipping to IDLE mid-response when
# a long answer scrolls the older footer out of the window.
FOOTER_TAIL_WINDOW = 2048

# Chrome lines filtered out of the extracted response.
_BANNER_PATTERN = r"(?:Antigravity CLI \d|▀|▄|█)"
_TIP_PATTERN = r"^\s*(?:└\s*)?Tip:"
_FOOTER_LINE_PATTERN = r"(?:\? for shortcuts|esc to cancel)"
# Thought-process summary lines ("▸ Thought for 4s, ...") and tool-call lines
# ("● cao-mcp-server/load_skill(...)", "● Read(...)") are TUI activity chrome,
# not response content. The survey interstitial is filtered too.
_THOUGHT_PATTERN = r"^\s*▸"
_TOOL_CALL_PATTERN = r"^\s*●"
_SURVEY_PATTERN = r"How's the CLI experience|Help us improve|\[\d\]\s*(?:Good|Fine|Bad|Skip)"


class AntigravityCliProvider(BaseProvider):
    """Provider for the Antigravity CLI (``agy``).

    Manages the lifecycle of an ``agy`` REPL session inside a tmux window:
    initialization (with profile system prompt, model, and MCP config),
    status detection, response extraction, and cleanup.

    Attributes:
        terminal_id: Unique identifier for this terminal instance.
        session_name: Name of the tmux session containing this terminal.
        window_name: Name of the tmux window for this terminal.
        _agent_profile: Optional CAO agent profile name to load.
        _model: Optional model override forwarded as ``--model``.
    """

    @classmethod
    def honors_model(
        cls,
        agent_profile: Optional[str],
        profile: Optional["AgentProfile"],
        requested_model: Optional[str],
    ) -> bool:
        return profile is None or not profile.model or profile.model == requested_model

    def __init__(
        self,
        terminal_id: str,
        session_name: str,
        window_name: str,
        agent_profile: Optional[str] = None,
        allowed_tools: Optional[list] = None,
        model: Optional[str] = None,
        skill_prompt: Optional[str] = None,
    ):
        """Initialize the Antigravity CLI provider.

        Args:
            terminal_id: Unique identifier for this terminal.
            session_name: Name of the tmux session.
            window_name: Name of the tmux window.
            agent_profile: Optional CAO agent profile name.
            allowed_tools: Optional list of CAO tool names the agent may use.
                When restricted (not wildcard), the security prompt is appended
                to the injected system prompt for soft enforcement.
            model: Optional model override (e.g. ``"Gemini 3.1 Pro (High)"``).
                The profile's ``model`` field takes precedence when set.
            skill_prompt: Optional skill catalog text built by the service
                layer. Appended to the system prompt at launch.
        """
        super().__init__(terminal_id, session_name, window_name, allowed_tools, skill_prompt)
        self._initialized = False
        self._agent_profile = agent_profile
        self._model = model
        # Keys of the shared ~/.gemini/config/mcp_config.json entries this
        # terminal registered as an owner of; released on cleanup().
        self._mcp_server_names: list[str] = []
        # Turn counter. get_status() returns IDLE while _turns == 0 (fresh
        # spawn / post-init, no task delivered yet) and COMPLETED once at least
        # one turn has been delivered and the agent is back to a ready footer.
        # The TUI footer ("? for shortcuts") is identical in both states, so the
        # counter is the authoritative IDLE-vs-COMPLETED signal. Incremented by
        # mark_input_received(), which the terminal service calls after every
        # send_input(). This keeps the handoff/assign "wait for IDLE before
        # sending the task" contract working right after init.
        self._turns: int = 0

    @property
    def blocks_orchestrated_input_while_waiting_user_answer(self) -> bool:
        """agy's approval dialogs / pickers consume pasted text as the answer.

        Even with ``--dangerously-skip-permissions`` some interactive prompts
        can surface; when one is up, an orchestrated assign/handoff message
        pasted into the input would be read as the prompt's answer. Opting in
        makes the terminal service hold orchestrated delivery until the prompt
        clears, while still allowing explicit user-prompt answers.
        """
        return True

    @property
    def paste_submit_delay(self) -> float:
        """Gemini 3.x ``agy`` needs longer than the 0.3s base default to settle
        the bracketed-paste end marker. An Enter sent that soon is consumed as a
        literal newline inside the input box, so the pasted task is left
        UNSUBMITTED and the agent sits at "ready for my first task" forever --
        silently breaking scheduled flows and supervisor assign/handoff on the
        antigravity provider. 1.5s lets the paste settle so the Enter submits
        (tune 1.2-2.0 empirically).
        """
        return 1.5

    @property
    def paste_enter_count(self) -> int:
        """``agy`` submits on a single Enter once the bracketed paste has settled
        (see ``paste_submit_delay``). The base default of 2 is tuned for Claude
        Code's multi-line input mode and does not apply here.
        """
        return 1

    # ------------------------------------------------------------------ #
    # Launch
    # ------------------------------------------------------------------ #

    def _try_load_profile(self):
        """Best-effort profile load for timeout resolution only.

        Returns None on any load failure instead of raising -- unlike
        ``_build_agy_command``'s inline load, which legitimately raises
        ``ProviderError`` on a broken profile. This helper only feeds
        ``BaseProvider.get_init_timeout``, so a missing/unloadable profile
        should fall back to the server default here, not abort init before
        the real (error-raising) load in ``_build_agy_command`` gets a chance
        to report the actual problem.
        """
        if self._agent_profile is None:
            return None
        try:
            return _with_plugin_mcp(load_agent_profile(self._agent_profile), "antigravity_cli")
        except Exception:
            return None

    def _mcp_config_path(self) -> Path:
        """Path to agy's MCP config file (shared ~/.gemini/config/mcp_config.json)."""
        return Path.home() / ".gemini" / "config" / "mcp_config.json"

    def _build_agy_command(self) -> str:
        """Build the ``agy`` launch command.

        Structure::

            agy --dangerously-skip-permissions [--model "<model>"] [-i "<system prompt>"]

        ``--dangerously-skip-permissions`` auto-approves tool calls (required
        for unattended orchestration). ``--model`` selects the model. The agent
        profile's system prompt (+ skill catalog + security prompt when tool-
        restricted) is injected via ``-i`` with an explicit "acknowledge and
        wait" guard so the agent adopts its role without exploring on launch.

        Returns a shell-escaped command string for ``send_keys``.
        """
        binary = shutil.which("agy")
        if not binary:
            raise ProviderError(
                "Antigravity CLI not found: 'agy' is not on $PATH. "
                "Install via: curl -fsSL https://antigravity.google/cli/install.sh | bash"
            )

        command_parts = ["agy", "--dangerously-skip-permissions"]

        profile = None
        if self._agent_profile is not None:
            try:
                profile = _with_plugin_mcp(
                    load_agent_profile(self._agent_profile), "antigravity_cli"
                )
            except Exception as exc:
                raise ProviderError(f"Failed to load agent profile '{self._agent_profile}': {exc}")

        # Model: profile.model wins over the constructor-provided override.
        model = self._model
        if profile is not None and profile.model:
            model = profile.model
        if model:
            command_parts.extend(["--model", model])

        # System prompt injection via -i.
        if profile is not None:
            system_prompt = profile.system_prompt or ""
            system_prompt = self._apply_skill_prompt(system_prompt)
            # Soft tool restriction: when the profile is not allowed every tool
            # (e.g. the read-only reviewer), append the security prompt. agy
            # honors a clear instruction not to use disallowed tools.
            if self._allowed_tools is not None and "*" not in self._allowed_tools:
                system_prompt = (
                    f"{system_prompt}\n\n{SECURITY_PROMPT}" if system_prompt else SECURITY_PROMPT
                )
            if system_prompt:
                role_name = profile.name or "agent"
                guarded = (
                    f"{system_prompt}\n\n---\n"
                    f"You are the {role_name}. Acknowledge your role in one sentence, "
                    f"then wait for tasks. Do not take any action or use any tools "
                    f"until you receive a specific task."
                )
                command_parts.extend(["-i", guarded])

            # MCP servers (cao-mcp-server etc.) → agy's shared mcp_config.json.
            if profile.mcpServers:
                self._register_mcp_servers(profile.mcpServers)

        return shlex.join(command_parts)

    def _register_mcp_servers(self, mcp_servers: dict) -> None:
        """Register MCP servers into agy's ~/.gemini/config/mcp_config.json.

        agy reads MCP servers from this fixed file under the top-level
        ``mcpServers`` key, and every ``agy`` process starts every server listed
        there. The entries therefore must not carry a terminal identity: an
        entry that pinned ``CAO_TERMINAL_ID`` in its env was also started by
        every other worker that launched while it existed, and whenever such a
        worker's model picked that copy, its ``send_message`` / ``handoff`` /
        ``assign`` calls went out under the pinning terminal's id (#940).

        Instead, ``CAO_TERMINAL_ID`` reaches ``cao-mcp-server`` from the ``agy``
        process itself: the backend sets it in the terminal's pane environment,
        ``agy`` inherits it, and agy's stdio MCP children inherit agy's
        environment (an entry's ``env`` is merged on top). Each worker's ``agy``
        then runs its own copy of one shared entry, and each copy reports its
        own terminal. A ``CAO_TERMINAL_ID`` in a profile's server ``env`` is
        dropped for the same reason.

        Terminals whose profiles declare the same server config share one entry
        (see ``_shared_mcp_entry_key``); the entry lists its users under
        ``_MCP_OWNERS_FIELD`` and is removed when the last one is cleaned up.
        Fields the user added to a shared entry (``disabled``,
        ``disabledTools`` ...) are kept. Existing non-CAO servers are preserved.

        Concurrency: the file is shared across terminals. issue #494:
        ``_build_agy_command`` (the sole caller, via initialize()) now runs
        inside ``asyncio.to_thread``, so N concurrent inits can enter this
        method in N threads at once -- ``_MCP_CONFIG_WRITE_LOCK`` (shared with
        ``_unregister_mcp_servers``) serializes the read-modify-write so one
        thread's write can never clobber another's concurrently-registered
        entry. Because a shared entry's server config is identical for every
        terminal that uses it, a terminal that registers while another's
        ``agy`` is starting changes only the owner list, never what that
        ``agy`` starts. In-process only: a second cao-server process, or agy
        itself, writing between our read and write is still a last-writer-wins
        lost update.
        """
        path = self._mcp_config_path()
        with _MCP_CONFIG_WRITE_LOCK:
            try:
                if path.exists() and path.stat().st_size > 0:
                    with open(path) as f:
                        config = json.load(f)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    config = {}
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Could not read %s, starting fresh: %s", path, exc)
                config = {}

            # The file is shared with the user's own agy config; tolerate a
            # valid-but-unexpected shape (e.g. a JSON list/string) instead of
            # raising.
            if not isinstance(config, dict):
                logger.warning(
                    "MCP config root in %s is %s, not an object; resetting",
                    path,
                    type(config).__name__,
                )
                config = {}

            servers = config.setdefault("mcpServers", {})
            if not isinstance(servers, dict):
                logger.warning(
                    "'mcpServers' in %s is %s, not an object; replacing",
                    path,
                    type(servers).__name__,
                )
                servers = {}
                config["mcpServers"] = servers

            # GC: release entries held only by terminals that crashed/were
            # killed without a graceful cleanup(), and drop per-terminal
            # entries left by older CAO versions. We're already holding the
            # lock and about to write — cheap to do now.
            self._prune_stale_mcp_entries(servers)

            for server_name, server_config in mcp_servers.items():
                if isinstance(server_config, dict):
                    cfg = dict(server_config)
                else:
                    cfg = server_config.model_dump(exclude_none=True)
                # Resolve the bundled cao-mcp-server console script to a
                # PATH-independent invocation. persisted=True: this command is
                # written to mcp_config.json and read by agy at later launches,
                # so prefer the stable PATH launcher over the versioned venv path.
                command, args = resolve_cao_mcp_command(
                    cfg.get("command", ""), cfg.get("args", []) or [], persisted=True
                )
                entry: dict = {
                    "command": command,
                    "args": args,
                }
                env = dict(cfg.get("env") or {})
                # Never pin a terminal identity in the shared file (#940): the
                # server inherits this terminal's id from the agy process.
                if env.pop("CAO_TERMINAL_ID", None) is not None:
                    logger.warning(
                        "Ignoring CAO_TERMINAL_ID in the env of MCP server %r: every agy "
                        "process starts every server in %s, so it is taken from each "
                        "agy process's own environment instead",
                        server_name,
                        path,
                    )
                if env:
                    entry["env"] = env
                # Antigravity documents `cwd` ("Working directory for `stdio`
                # servers."), so an agent plugin's directory is carried natively.
                # Reported by review 5222539218 on #584 (item 4).
                cwd = cfg.get("cwd")
                if isinstance(cwd, str) and cwd:
                    entry["cwd"] = cwd

                key = _shared_mcp_entry_key(server_name, entry)
                existing = servers.get(key)
                owners = _mcp_entry_owners(existing) or []
                if self.terminal_id not in owners:
                    owners.append(self.terminal_id)
                merged = dict(existing) if isinstance(existing, dict) else {}
                merged.update(entry)
                merged_env = merged.get("env")
                if isinstance(merged_env, dict):
                    # Hand-edited onto the shared entry: same rule as above.
                    merged_env.pop("CAO_TERMINAL_ID", None)
                merged[_MCP_OWNERS_FIELD] = owners
                servers[key] = merged
                if key not in self._mcp_server_names:
                    self._mcp_server_names.append(key)

            _write_mcp_config_atomically(path, config)

    def _unregister_mcp_servers(self) -> None:
        """Release the shared MCP entries this provider registered.

        Scheduled via ``loop.run_in_executor`` (fire-and-forget) from
        ``cleanup()`` when called on the event-loop thread, or run inline
        when already on a worker thread. Shares ``_MCP_CONFIG_WRITE_LOCK``
        with ``_register_mcp_servers`` so this can't interleave with another
        terminal's concurrent registration and corrupt the shared
        ``mcp_config.json`` read-modify-write.

        This terminal is removed from each entry's ``_MCP_OWNERS_FIELD``; the
        entry itself is removed only once no terminal uses it any more, so a
        teardown never takes a server away from another live terminal,
        regardless of executor ordering. An entry that no longer carries the
        owner field (the user replaced it) is left alone.
        """
        if not self._mcp_server_names:
            return
        path = self._mcp_config_path()
        if not path.exists():
            self._mcp_server_names = []
            return
        with _MCP_CONFIG_WRITE_LOCK:
            try:
                with open(path) as f:
                    config = json.load(f)
                servers = config.get("mcpServers") if isinstance(config, dict) else None
                if isinstance(servers, dict):
                    changed = False
                    for name in self._mcp_server_names:
                        entry = servers.get(name)
                        owners = _mcp_entry_owners(entry)
                        if not isinstance(entry, dict) or owners is None:
                            continue  # gone, or no longer an entry CAO manages
                        remaining = [owner for owner in owners if owner != self.terminal_id]
                        if remaining:
                            entry[_MCP_OWNERS_FIELD] = remaining
                        else:
                            servers.pop(name, None)
                        changed = True
                    if changed:
                        _write_mcp_config_atomically(path, config)
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Failed to unregister MCP servers from %s: %s", path, exc)
            finally:
                # Always clear our state so a malformed config can never leave
                # stale names behind and block terminal teardown.
                self._mcp_server_names = []

    def _prune_stale_mcp_entries(self, servers: dict) -> None:
        """Release entries held only by terminals that are no longer live.

        Called inside _register_mcp_servers while holding _MCP_CONFIG_WRITE_LOCK.
        Uses the database client directly (sync, safe — we're on a worker thread).

        - A CAO-managed entry drops owners that no longer map to a live
          terminal, and is removed when none are left.
        - A per-terminal entry in the pre-#940 shape (``_is_pinned_terminal_entry``)
          is removed whether or not its terminal is still live: every ``agy``
          that starts while it exists would run it under that terminal's id.
          An ``agy`` already running keeps the servers it started (agy reads
          the file when it launches), so a live terminal from before the
          upgrade keeps working.
        - Any other entry is the user's and is left untouched.
        """
        from cli_agent_orchestrator.clients import database as _db

        liveness: dict[str, bool] = {}

        def is_live(terminal_id: str) -> bool:
            if terminal_id not in liveness:
                liveness[terminal_id] = _db.get_terminal_metadata(terminal_id) is not None
            return liveness[terminal_id]

        stale_keys: list[str] = []
        released_keys: list[str] = []
        for key, entry in servers.items():
            if _is_pinned_terminal_entry(key, entry):
                stale_keys.append(key)
                continue
            owners = _mcp_entry_owners(entry)
            if owners is None:
                continue  # not a CAO-managed entry — leave it
            live = [owner for owner in owners if is_live(owner)]
            if not live:
                stale_keys.append(key)
            elif live != entry[_MCP_OWNERS_FIELD]:
                entry[_MCP_OWNERS_FIELD] = live
                released_keys.append(key)
        for key in stale_keys:
            del servers[key]
        if stale_keys:
            logger.info("Pruned %d stale MCP config entries: %s", len(stale_keys), stale_keys)
        if released_keys:
            logger.info(
                "Released dead terminals from %d shared MCP config entries: %s",
                len(released_keys),
                released_keys,
            )

    async def _handle_startup_dialog(
        self, idle_gap: Optional[float] = None, outer_timeout: Optional[float] = None
    ) -> None:
        """Dismiss agy's blocking startup dialogs (workspace-trust, survey).

        Mirrors ClaudeCodeProvider._handle_startup_prompts (once PR #451
        lands) / KimiCliProvider._handle_startup_dialog. Polls the pane and
        answers, in whatever order they appear:
        - workspace-trust picker → Enter (accepts the pre-selected "Yes")
        - feedback survey → "0" + Enter (Skip)
        Both can appear in ONE startup (trust first, survey after), so a
        dismissal continues the loop rather than returning. Exits once agy is
        at its ready footer with no dialog on screen — the survey renders ON
        TOP of the footer, so the survey check must run before the idle exit.

        issue #494: this is a real coroutine, not sync code called from an
        async caller. This method is awaited directly from initialize(), which
        runs on cao-server's single asyncio event loop. Every tmux-backed call
        here (``get_history``/``send_special_key``/``send_keys``) is a
        blocking subprocess exec, and a plain ``time.sleep`` would block the
        WHOLE OS thread -- freezing every other in-flight request -- for as
        long as this loop runs. All blocking calls are offloaded to a worker
        thread via ``asyncio.to_thread`` and all sleeps are ``asyncio.sleep``,
        so this coroutine yields the event loop instead of freezing it (see PR
        #451 for the ClaudeCodeProvider fix this mirrors).

        Idle-gap semantics (see issue #400): a cold or containerized start can
        render these dialogs LATE and in sequence, past the old fixed ~20s
        window. Rather than a total-window budget, ``idle_gap`` is the maximum
        quiet stretch tolerated BETWEEN prompts: answering a dialog resets the
        idle timer, and the loop exits once no new prompt appears for
        ``idle_gap`` seconds (or agy reaches its ready footer). Total runtime is
        hard-capped by ``outer_timeout``.

        The idle-gap exit only starts counting once the first dialog has been
        handled -- until then, a first dialog arriving later than ``idle_gap``
        (the scenario issue #400 itself reports) would otherwise be missed: the
        loop would exit at the idle-gap boundary having never seen it. Before
        any dialog is observed, only ``outer_timeout`` can end the loop.

        Args:
            idle_gap: Seconds of no-new-prompt quiet that ends the loop. Defaults
                to the ``startup_prompt_handler_timeout`` setting.
            outer_timeout: Hard cap (seconds) on total handler runtime. Defaults
                to the ``provider_init_timeout`` setting; initialize() passes the
                per-profile-resolved value so a containerized profile's longer
                init budget also governs this handler (mirrors ClaudeCodeProvider).
        """
        if idle_gap is None:
            idle_gap = get_server_settings()["startup_prompt_handler_timeout"]
        if outer_timeout is None:
            outer_timeout = get_server_settings()["provider_init_timeout"]
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        outer_deadline = time.monotonic() + outer_timeout
        last_prompt_time = time.monotonic()
        any_prompt_handled = False
        trust_done = survey_done = False
        while True:
            now = time.monotonic()
            if now >= outer_deadline:
                logger.warning(
                    "Antigravity startup dialog handler hit provider_init_timeout outer cap"
                )
                return
            if any_prompt_handled and now - last_prompt_time >= idle_gap:
                return  # no new prompt within the idle gap — startup settled
            output = await asyncio.to_thread(
                get_backend().get_history, self.session_name, self.window_name
            )
            if output:
                clean = strip_terminal_escapes(output)
                if not trust_done and re.search(TRUST_PROMPT_PATTERN, clean):
                    logger.info("Antigravity workspace-trust dialog detected, accepting")
                    status_monitor.notify_input_sent(self.terminal_id)
                    await asyncio.to_thread(
                        get_backend().send_special_key, self.session_name, self.window_name, "Enter"
                    )
                    trust_done = True
                    any_prompt_handled = True
                    last_prompt_time = time.monotonic()  # reset idle timer — survey may follow
                    await asyncio.sleep(1.0)
                    continue
                if not survey_done and re.search(SURVEY_PROMPT_PATTERN, clean):
                    logger.info("Antigravity feedback survey detected, skipping")
                    status_monitor.notify_input_sent(self.terminal_id)
                    await asyncio.to_thread(
                        get_backend().send_keys,
                        self.session_name,
                        self.window_name,
                        "0",
                        enter_count=0,
                    )
                    await asyncio.sleep(0.5)
                    await asyncio.to_thread(
                        get_backend().send_special_key, self.session_name, self.window_name, "Enter"
                    )
                    survey_done = True
                    any_prompt_handled = True
                    last_prompt_time = time.monotonic()  # reset idle timer
                    await asyncio.sleep(1.0)
                    continue
                # At the ready footer with no dialog pending → done.
                if re.search(IDLE_FOOTER_PATTERN, clean):
                    return
            await asyncio.sleep(1.0)

    async def initialize(self) -> bool:
        """Initialize the Antigravity CLI provider by starting ``agy``.

        1. Wait for the shell prompt in the tmux window.
        2. Send the ``agy`` command (model + system prompt + MCP config).
        3. Wait for the agent to reach IDLE / COMPLETED.

        Raises:
            TimeoutError: If the shell or agy initialization times out.

        issue #494: ``_build_agy_command`` does blocking I/O (``shutil.which``
        and the ~/.gemini/config/mcp_config.json read-modify-write via
        ``_register_mcp_servers``) and ``get_backend().send_keys`` is a
        blocking subprocess exec -- both offloaded to a worker thread via
        ``asyncio.to_thread`` for the same reason as ``_handle_startup_dialog``
        (see its docstring): so nothing in initialize() blocks the shared
        event loop under concurrent session creation.
        """
        if not await wait_for_shell(self.terminal_id, timeout=SHELL_WAIT_TIMEOUT_S):
            raise shell_not_ready_error(
                f"Shell initialization timed out after {SHELL_WAIT_TIMEOUT_S:g} seconds",
                provider="antigravity_cli",
            )

        command = await asyncio.to_thread(self._build_agy_command)

        # Arm the StatusMonitor stickiness gate so the launch drives a fresh
        # PROCESSING transition past any stale ready latch. Imported lazily to
        # avoid a circular import (status_monitor imports provider_manager).
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        status_monitor.notify_input_sent(self.terminal_id)
        await asyncio.to_thread(
            get_backend().send_keys, self.session_name, self.window_name, command
        )

        # Resolve the per-profile provider_init_timeout override (if any) so it
        # governs both the startup-dialog handler's outer cap and the readiness
        # wait below, mirroring ClaudeCodeProvider. Best-effort: a missing/
        # unloadable profile falls back to the 180s default here;
        # _build_agy_command above already raised its own ProviderError on a
        # genuine load failure before this point.
        profile = self._try_load_profile()
        init_timeout = self.get_init_timeout(profile)
        default_ready_timeout = READY_TIMEOUT_FLOOR_S

        # Accept the workspace-trust dialog if agy shows one (first launch in an
        # untrusted cwd). Unanswered it blocks init — the picker never reads IDLE.
        await self._handle_startup_dialog(outer_timeout=max(default_ready_timeout, init_timeout))

        # agy startup + first MCP connection + the -i acknowledgment can take
        # a while.
        ready_timeout = max(default_ready_timeout, init_timeout)
        if not await wait_until_status(
            self.terminal_id,
            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},
            timeout=ready_timeout,
        ):
            raise provider_not_ready_error(
                f"Antigravity CLI initialization timed out after {ready_timeout} seconds",
                provider="antigravity_cli",
                # below the floor the wait was the floor: the setting did not set it (F5)
                follows_init_timeout=init_timeout >= default_ready_timeout,
                init_timeout=init_timeout,
                init_timeout_setting=self.init_timeout_setting_of(profile),
            )

        self._initialized = True
        return True

    # ------------------------------------------------------------------ #
    # Status detection
    # ------------------------------------------------------------------ #

    def get_status(self, output: Optional[str]) -> TerminalStatus:
        """Detect agy status from the terminal output buffer.

        Priority (matches the checks below in order):
          1. Empty → UNKNOWN
          2. WAITING_USER_ANSWER — an interactive approval / picker prompt
             (takes precedence over the processing footer/spinner)
          3. PROCESSING — footer "esc to cancel" (or a spinner line) in the tail
          4. IDLE / COMPLETED — footer "? for shortcuts" (IDLE pre-first-turn,
             COMPLETED after)
          5. ERROR — matched error pattern
          6. UNKNOWN — nothing matched
        """
        # Native status (herdr): trust the backend's agent state when available;
        # on herdr the buffer is never fed, so buffer parsing can't leave UNKNOWN.
        native = self._resolve_native_status(output)
        if native is not None:
            return native

        # herdr never pushes a buffer (pipe_pane is a no-op there); read live
        # pane content instead of falling through to "no output" on every call.
        output = self._resolve_buffer(output)
        if not output:
            return TerminalStatus.UNKNOWN

        clean = strip_terminal_escapes(output)
        tail = clean[-FOOTER_TAIL_WINDOW:]

        # PROCESSING: the "esc to cancel" footer is the render-stable signal.
        # The spinner line is a secondary cue. We still let the WAITING check
        # run first below for the rare approval prompt under skip-permissions.
        processing = re.search(PROCESSING_FOOTER_PATTERN, tail) is not None or any(
            re.search(PROCESSING_SPINNER_PATTERN, line) for line in tail.splitlines()
        )

        # Interactive prompt blocking on user input takes precedence over a
        # plain processing state.
        if re.search(WAITING_USER_ANSWER_PATTERN, tail):
            return TerminalStatus.WAITING_USER_ANSWER

        if processing:
            return TerminalStatus.PROCESSING

        # IDLE / COMPLETED: ready footer present. Fresh spawn (no delivered
        # turn) is IDLE; a finished turn is COMPLETED.
        if re.search(IDLE_FOOTER_PATTERN, tail):
            return TerminalStatus.COMPLETED if self._turns > 0 else TerminalStatus.IDLE

        if re.search(ERROR_PATTERN, clean, re.MULTILINE):
            return TerminalStatus.ERROR

        return TerminalStatus.UNKNOWN

    # Opt in to pyte rendered-screen detection (gated by CAO_PYTE_STATUS).
    # The raw-stream get_status() above is unreliable for agy: when the footer
    # flips from "esc to cancel" (PROCESSING) back to "? for shortcuts" (IDLE),
    # agy overwrites it in place with cursor moves. The append-only pipe-pane
    # log keeps BOTH strings after strip_terminal_escapes(), so the stale
    # "esc to cancel" pins the terminal to PROCESSING forever — the session
    # never reaches IDLE and POST /sessions times out. A composited pyte
    # viewport resolves the in-place redraw, leaving only the live footer.
    supports_screen_detection = True

    # agy animates its spinner for the whole turn, so the screen does not go
    # quiet until the turn ends. The only edge mid-turn is the rising edge, the
    # echo of the paste, which is drawn before "esc to cancel": the terminal
    # read IDLE for the whole turn, and the delivery check re-sent a task that
    # the worker was already running. The probe is safe because
    # get_status_from_screen() only reads the frame.
    supports_midburst_processing_probe = True

    def probe_processing_from_screen(self, screen_lines: List[str]) -> bool:
        """Report whether a half-drawn agy frame shows a working turn.

        Positive evidence only: the "esc to cancel" footer or a spinner row
        must be drawn. Then the full detector decides, so that an approval
        prompt keeps its WAITING_USER_ANSWER.
        """
        rows = [ln.rstrip() for ln in screen_lines if ln.strip()]
        bottom_rows = rows[-12:]
        if not (
            re.search(PROCESSING_FOOTER_PATTERN, "\n".join(bottom_rows))
            or any(re.search(PROCESSING_SPINNER_PATTERN, line) for line in bottom_rows)
        ):
            return False
        return self.get_status_from_screen(screen_lines) == TerminalStatus.PROCESSING

    def get_status_from_screen(self, screen_lines: List[str]) -> TerminalStatus:
        """Detect agy status from a pyte-composited viewport (escape-free rows).

        Same footer precedence as get_status, but anchored on the rendered
        bottom region rather than the raw redraw stream. Because the viewport
        has every in-place footer rewrite already resolved, exactly one of
        ``esc to cancel`` / ``? for shortcuts`` is present — eliminating the
        stale-footer false PROCESSING the raw-stream path suffers from.

        The StatusMonitor applies its verdict on settled and rising-edge frames.
        On a half-drawn frame mid-turn, only probe_processing_from_screen()
        runs, and only its PROCESSING verdict is applied.

        Precedence:
          1. Empty → UNKNOWN
          2. WAITING_USER_ANSWER — interactive approval / picker prompt
          3. PROCESSING — footer "esc to cancel" or a spinner line in the tail
          4. IDLE / COMPLETED — footer "? for shortcuts" (IDLE pre-first-turn,
             COMPLETED after)
          5. ERROR — matched error pattern
          6. UNKNOWN — nothing matched
        """
        rows = [ln.rstrip() for ln in screen_lines if ln.strip()]
        if not rows:
            return TerminalStatus.UNKNOWN

        joined = "\n".join(rows)
        # The footer lives on the last rendered row; the spinner sits just above
        # it. A small bottom window keeps stale response text from matching.
        bottom_rows = rows[-12:]
        bottom = "\n".join(bottom_rows)

        # Interactive prompt blocking on user input takes precedence over a
        # plain processing state.
        if re.search(WAITING_USER_ANSWER_PATTERN, bottom):
            return TerminalStatus.WAITING_USER_ANSWER

        if re.search(PROCESSING_FOOTER_PATTERN, bottom) or any(
            re.search(PROCESSING_SPINNER_PATTERN, line) for line in bottom_rows
        ):
            return TerminalStatus.PROCESSING

        if re.search(IDLE_FOOTER_PATTERN, bottom):
            return TerminalStatus.COMPLETED if self._turns > 0 else TerminalStatus.IDLE

        if re.search(ERROR_PATTERN, joined, re.MULTILINE):
            return TerminalStatus.ERROR

        return TerminalStatus.UNKNOWN

    def get_idle_pattern_for_log(self) -> str:
        """Return the agy IDLE footer pattern for log-file pre-checks."""
        return IDLE_FOOTER_PATTERN_LOG

    # Mode hint that agy can leave in its empty box after a turn:
    # > Auto mode: edits & safe commands auto-approved (shift+tab to cycle)
    _COMPOSER_MODE_HINT_RE = re.compile(r"^> \S.* \(shift\+tab to cycle\)$")

    def extract_current_composer(self, rendered_pane: str) -> Optional[str]:
        """Read the live draft between the two matching rails at the foot of the pane.

        Returns "" for an empty box, also when it shows agy's mode hint.
        """
        rows = [row.rstrip() for row in rendered_pane.rstrip().splitlines()]
        if not rows:
            return None

        bottom = len(rows) - 1
        shortcuts_footer = False
        if not re.fullmatch(SEPARATOR_PATTERN, rows[bottom]):
            # With a draft, agy hides the shortcuts hint. The footer is then
            # blank or contains only a model name aligned to the right rail.
            footer = rows[bottom]
            bottom -= 1
            if bottom < 0 or not re.fullmatch(SEPARATOR_PATTERN, rows[bottom]):
                return None
            width = len(rows[bottom])
            model_only = len(footer) == width and len(footer.lstrip(" ")) <= width // 2
            shortcuts_footer = bool(re.match(IDLE_FOOTER_PATTERN, footer))
            if not shortcuts_footer and not model_only:
                return None

        rail = rows[bottom]
        top = next((i for i in range(bottom - 1, -1, -1) if rows[i] == rail), -1)
        if top < 0 or top + 1 == bottom:
            return None

        prompt, *continuation = rows[top + 1 : bottom]
        if prompt != ">" and not prompt.startswith("> "):
            return None
        # tmux trims spaces on a completely blank row, including the indent.
        if any(row and not row.startswith("  ") for row in continuation):
            return None
        # Without colours the hint looks like typed text. The shortcuts footer,
        # which a draft hides in agy 1.5.18, must agree that the box is empty.
        if shortcuts_footer and not continuation and self._COMPOSER_MODE_HINT_RE.match(prompt):
            return ""
        return "\n".join(row[2:] for row in (prompt, *continuation)).rstrip()

    # ------------------------------------------------------------------ #
    # Response extraction
    # ------------------------------------------------------------------ #

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Extract the agent's last response from rendered terminal output.

        Layout of a completed turn (rendered)::

            ─────────────────────────────
            > <user question>
              <assistant response line 1>
              <assistant response line 2>
            ───────────────────────────── (input box top rule)
            >
            ───────────────────────────── (input box bottom rule)
            ? for shortcuts            <model>

        The response is the text between the last echoed ``> <query>`` line and
        the next full-width separator (the top of the input box). TUI chrome
        (banner, separators, footer, tips, spinner) is filtered out. agy's own
        two-space margin is removed; indentation and blank lines inside the
        response are kept.

        Raises:
            ValueError: When no response boundary is detected.
        """
        clean = strip_terminal_escapes(script_output)
        lines = clean.split("\n")

        # Index of the last echoed user query line.
        last_query_idx: Optional[int] = None
        for i, line in enumerate(lines):
            if re.search(QUERY_PROMPT_PATTERN, line):
                last_query_idx = i
        if last_query_idx is None:
            raise ValueError("No Antigravity CLI user query found - no '> <text>' line detected")

        # Response ends at the first separator after the query (input-box top).
        end_idx = len(lines)
        for i in range(last_query_idx + 1, len(lines)):
            if re.search(SEPARATOR_PATTERN, lines[i]):
                end_idx = i
                break

        def _is_chrome(text_line: str) -> bool:
            """True if the line is recognized TUI chrome (not response content)."""
            stripped_line = text_line.strip()
            return bool(
                re.search(SEPARATOR_PATTERN, text_line)
                or re.search(_FOOTER_LINE_PATTERN, stripped_line)
                or re.search(_TIP_PATTERN, stripped_line)
                or re.search(PROCESSING_SPINNER_PATTERN, stripped_line)
                or re.search(_THOUGHT_PATTERN, text_line)
                or re.search(_TOOL_CALL_PATTERN, text_line)
                or re.search(_SURVEY_PATTERN, stripped_line)
                or re.search(_BANNER_PATTERN, stripped_line)
            )

        body = lines[last_query_idx + 1 : end_idx]
        response_lines: list[str] = []
        i = 0
        n = len(body)
        after_chrome = False
        while i < n:
            line = body[i]
            i += 1
            if not line.strip():
                # The blank lines below chrome belong to it, not to the response.
                if not after_chrome:
                    response_lines.append("")
                continue
            after_chrome = _is_chrome(line)
            if re.search(_THOUGHT_PATTERN, line):
                # agy renders a collapsed thought as the "▸ Thought for Xs, N
                # tokens" header immediately followed by one indented auto-
                # generated title line (e.g. "Prioritizing Tool Usage"). The
                # header is chrome; so is that single title line. Skip past any
                # blanks then drop exactly the next non-blank line, but only if
                # it isn't itself recognized chrome (a thought with no title
                # must not consume real response content that follows).
                while i < n and not body[i].strip():
                    i += 1
                if i < n and not _is_chrome(body[i]):
                    i += 1
                continue
            if after_chrome:
                continue
            response_lines.append(line.removeprefix("  ").rstrip())

        response = "\n".join(response_lines).strip("\n")
        if not response:
            raise ValueError("Empty Antigravity CLI response - no content found after query")
        return response

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def exit_cli(self) -> str:
        """Get the command to exit agy. ``/quit`` is the slash command."""
        return "/quit"

    def cleanup(self) -> None:
        """Remove the MCP servers this provider registered and reset state.

        _unregister_mcp_servers acquires _MCP_CONFIG_WRITE_LOCK and does file
        I/O. When cleanup() is called on the event-loop thread (e.g. from
        flow_service.execute_flow → cleanup_provider), running it inline would
        block the loop. Offload to a worker thread so the lock is never held
        on the event-loop thread — mirroring how _register_mcp_servers is
        already offloaded via asyncio.to_thread in initialize().
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop and loop.is_running():
            # On the event-loop thread — offload blocking I/O + lock to a worker.
            # Retain the future so exceptions are surfaced (not silently swallowed).
            fut = loop.run_in_executor(None, self._unregister_mcp_servers)
            fut.add_done_callback(_log_cleanup_exception)
        else:
            # Already on a worker thread (e.g. api delete_terminal path) — safe
            # to run inline.
            self._unregister_mcp_servers()
        self._initialized = False

    def mark_input_received(self) -> None:
        """Record that a turn was delivered (IDLE → COMPLETED on next status)."""
        super().mark_input_received()
        self._turns += 1
