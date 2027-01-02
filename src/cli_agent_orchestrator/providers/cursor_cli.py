"""Cursor CLI provider implementation.

This module provides the CursorCliProvider class for integrating with the
Cursor CLI (https://cursor.com/cli), Anysphere's terminal-native AI coding
assistant. The CLI is invoked via the ``cursor-agent`` binary (preferred;
unambiguous name shared only with the Cursor CLI) and falls back to the
primary ``agent`` name (Cursor's documented top-level command per
https://cursor.com/docs/cli/overview) when the legacy alias is missing.
When the primary ``agent`` name is selected the provider runs a
``agent --version`` probe to confirm the resolved binary is the Cursor
CLI (a number of unrelated tools also install an ``agent`` binary).

Cursor CLI v2026.06.15 (the version ``curl https://cursor.com/install | bash``
ships today) has dropped or moved several flags the provider previously
relied on. The v2026 launch command the provider builds:

- ``--force`` auto-approves tool calls so the agent does not block on
  per-tool approval prompts during orchestration.
- ``--model`` selects a specific model (e.g. ``gpt-5``, ``sonnet-4``,
  ``composer-2.5``).
- ``--plugin-dir <path>`` injects MCP server configuration. v2026
  removed the ``--mcp <json>`` flag in favour of ``--plugin-dir``
  pointing at a directory holding Cursor plugin manifests. The
  provider synthesises that directory from the agent profile's
  ``mcpServers`` map at launch time.
- ``--approve-mcps`` pre-approves MCP servers declared via
  ``--plugin-dir`` so the REPL does not block on a per-server
  approval dialog.

Flags deliberately omitted for v2026.06.15:

- ``--system-prompt <file>`` is omitted because v2026.06.15's backend
  rejects every request that carries a ``--system-prompt <file>``
  payload with ``[invalid_argument] unknown option '--system-prompt'``
  regardless of the file's contents (a 3-character file reproduces
  the bug). Multi-turn inbox still works because the CAO role context
  reaches the agent via the ``cao-mcp-server`` MCP tool's handoff /
  assign payloads. The preserved ``_write_system_prompt_file`` helper
  is ready to re-enable this path when Cursor ships a fixed client.
- ``--agent <name>`` is omitted because v2026 removed the flag
  (issue #300).
- ``--trust`` is omitted because v2026 rejects it in interactive
  REPL mode ("only works with --print/headless mode").
- ``--mcp <json>`` is replaced by ``--plugin-dir`` as noted above.

Skill catalog injection: the provider forwards the skill catalog via
the shared ``_apply_skill_prompt`` helper from :class:`BaseProvider`
to the (currently disabled) system prompt path. When ``--system-prompt``
is re-enabled, the catalog will be appended at launch.

Status detection is pattern-based. v2026+ uses a full Ink/TUI; the
provider detects the "ctrl+c to stop" hint Cursor renders on the
input-box line every frame the agent is working on a turn. Older
text-mode builds are still classified by the legacy ``❯`` prompt
and ``─────`` separator regex suite (mirrors the Claude Code
provider's structural fix for the stale-spinner bug).

Status detection is pattern-based. Cursor CLI uses an Ink-style interactive
prompt (``❯``) for IDLE / COMPLETED, spinner text with ellipsis for
PROCESSING, and a structural "thinking-before-separator" check borrowed
from the Claude Code provider to avoid stale-spinner false positives.
"""

import json
import logging
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

from cli_agent_orchestrator.agent_plugins.mcp_delivery import with_plugin_mcp as _with_plugin_mcp
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.constants import CAO_HOME_DIR
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import (
    BaseProvider,
    ComposerPasteToken,
    OutputExtractionRejected,
)
from cli_agent_orchestrator.services.settings_service import get_server_settings
from cli_agent_orchestrator.utils.agent_profiles import load_agent_profile
from cli_agent_orchestrator.utils.mcp_resolution import (
    forward_terminal_identity,
    resolve_mcp_server_config,
)
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

logger = logging.getLogger(__name__)


class ProviderError(Exception):
    """Exception raised for provider-specific errors."""

    pass


# =============================================================================
# Regex Patterns for Cursor CLI Output Analysis
# =============================================================================

# ANSI escape code pattern for stripping terminal colors.
ANSI_CODE_PATTERN = r"\x1b\[[0-9;]*m"

# Cursor CLI uses the same spinner glyph vocabulary as Claude Code while
# generating a response. Match a spinner char + text + ellipsis on a single
# line. Examples: "⠋ Thinking…", "✶ Reasoning… (esc to interrupt)".
PROCESSING_PATTERN = r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✶✢✽✻✳·][^\n]*\u2026"

# Cursor CLI's REPL prompt is a "❯" character (right arrow) with optional
# space / non-breaking space, identical in shape to Claude Code's prompt.
# The pattern is anchored to the start of a line (with optional SGR colour
# codes before the prompt) so it does NOT match the leading "❯ " on echoed
# user input lines (e.g. "❯ Summarize…") or any "> " inside response
# content. This matches the claude_code provider's _SOL_IDLE_RE pattern.
IDLE_PROMPT_PATTERN = r"^\s*(?:\x1b\[[0-9;]*m)*[❯>](?:\x1b\[[0-9;]*m)*[\s\xa0]"

# Same pattern for log files (no ANSI involved). Still start-of-line
# anchored so the log pre-check is consistent with live status detection.
IDLE_PROMPT_PATTERN_LOG = r"^\s*[❯>][\s\xa0]"

# Footer shown while a TUI selection widget is active (mode picker, model
# picker, file completion overlay).
WAITING_USER_ANSWER_PATTERN = r"↑/↓ to navigate"

# v2026+ TUI processing indicator. When the agent is actively working
# on a turn, Cursor renders the input-box line with the placeholder
# text followed by "ctrl+c to stop" on the same line — this is the
# "you can interrupt me with Ctrl+C" hint. The indicator is absent
# on every other state (idle, completed, freshly launched, brand-new
# TUI). The placeholder itself ("Add a follow-up" / "Plan, search,
# build anything") is ALWAYS present in v2026 regardless of state,
# so it cannot distinguish idle from processing on its own — the
# presence / absence of "ctrl+c to stop" is the reliable signal.
TUI_PROCESSING_INDICATOR_PATTERN = r"ctrl\+c to stop"

# Before a reply starts, Cursor 2026.12 may show no "ctrl+c to stop". The
# only sign of work is a braille spinner row (" ⠰⠰ Working", " ⠞ Running  1.2k
# tokens") above the input box. The row has a one-space indent and one word; an
# answer has a two-space gutter, so an answer that ends with "⠙ Building" does
# not match.
TUI_SPINNER_ROW_PATTERN = r"^ [\u2800-\u28ff]{1,3} [A-Z][a-z]+(?:\s+\S+ tokens)?\s*$"
# Cursor can draw one "Tip: ..." row between the spinner row and the input box.
TUI_TIP_ROW_PATTERN = r"^\s*Tip: "

# Background of the input box in the panel TUI (measured on 2026.10 and 2026.12).
TUI_INPUT_PANEL_SGR = "48;2;21;21;21"

# After submit, Cursor can take a moment to show that it is working. Frames
# from that gap look idle, so they are not trusted for this long. The limit
# matters: a blocked prompt or a draft left in the box looks the same forever.
TUI_SUBMIT_GRACE_S = 10.0

# Workspace trust dialog (Cursor asks once per directory the first time the
# agent is launched there).
TRUST_PROMPT_PATTERN = r"do you trust (?:the )?files? in this folder|confirm folder trust"

# Permission / approval dialog that appears when the agent wants to run a
# shell command or edit a file without ``--force`` enabled.
PERMISSION_PROMPT_PATTERN = (
    r"(?:do you want to (?:allow|run)|approve this action|\[\s*y\s*/\s*n\s*\])"
)

# Separator regex. Matches a contiguous run of at least 20 box-drawing
# horizontal characters (U+2500), with an optional CSI escape between any
# two consecutive dashes. This is the correct "CSI interleaved with the
# separator" pattern: Cursor's TUI re-renders the separator in place
# with new colour escapes on every prompt, so the byte stream looks
# like:
#   ─\x1b[0m──\x1b[38;5;245m──\x1b[0m──…
# The pattern is anchored to a full line (``^…$``) so we don't match
# a stray dash sequence inside response content.
# Intermediate bytes are restricted to the ECMA-48 param range
# (0x30-0x3F) so a stray ``ESC [`` introducer is not consumed.
SEPARATOR_PATTERN = (
    r"^(?:\x1b\[[\x30-\x3F]*[\x40-\x7E])?(?:\u2500(?:\x1b\[[\x30-\x3F]*[\x40-\x7E])?){20,}$"
)

# Cursor CLI v2026+ runs a full Ink/TUI in interactive mode. The text-mode
# `❯` prompt and the `─────` separator are no longer emitted as text in
# the pipe-pane buffer — they are rendered as TUI widgets. The only
# stable, plain-text signal the TUI emits into the scrollback is the
# input-box placeholder plus the status bar ("Composer 2.5 Fast" /
# "Run Everything"). Cursor REPLACES the placeholder with the user's
# text on submit and only redraws it once the agent has finished a
# turn, so the presence/absence of this placeholder is a reliable
# idle/processing signal even though the placeholder itself is no
# longer "an idle prompt" in the text-mode sense.
#
# The exact placeholder text varies by conversation state:
#
#   * fresh launch, no prior turns:    ``Plan, search, build anything``
#   * after the first user turn:       ``Add a follow-up``
#
# Both are emitted as a single string in the input-box line; either
# indicates the input box is empty and the agent is ready for the
# next turn. We match either of them. The pattern is intentionally
# case-insensitive: a few builds render "plan" lower-case depending
# on the locale.
TUI_PLACEHOLDER_PATTERN = r"(?:Plan, search, build anything|Add a follow-up)"

# Status-bar fragments, used only as a FALLBACK "the TUI has finished
# rendering" guard when the input-box placeholder is not in the tail.
# The bar renders the active model name, so it is plan- and
# model-dependent and must never be the only readiness signal: a Cursor
# Free plan cannot select a named model ("Free plans can only use Auto")
# and renders "Auto" here, matching neither alternative. Gating
# readiness on this pattern alone made every Free-plan launch time out
# (issue #752). ``TUI_PLACEHOLDER_PATTERN`` is the model-independent
# primary signal; see ``tui_rendered`` in get_status().
TUI_STATUS_BAR_PATTERN = r"Run Everything|Composer \d"


class CursorCliProvider(BaseProvider):
    """Provider for the Cursor CLI (``agent`` / ``cursor-agent``).

    The provider launches Cursor with the primary ``agent`` command
    (Cursor's documented top-level entrypoint per
    https://cursor.com/docs/cli/overview). The ``cursor-agent`` alias is
    still shipped for backward compatibility and resolves to the same
    binary.

    Manages the lifecycle of a Cursor CLI REPL session inside a tmux
    window: initialization, status detection, response extraction, and
    cleanup.

    Attributes:
        terminal_id: Unique identifier for this terminal instance.
        session_name: Name of the tmux session containing this terminal.
        window_name: Name of the tmux window for this terminal.
        _agent_profile: Optional Cursor agent name (e.g. ``"developer"``).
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
        """Initialize the Cursor CLI provider.

        Args:
            terminal_id: Unique identifier for this terminal.
            session_name: Name of the tmux session.
            window_name: Name of the tmux window.
            agent_profile: Optional Cursor agent name (e.g. ``"developer"``).
            allowed_tools: Optional list of CAO tool names the agent is
                allowed to use. Cursor CLI does not expose a native
                ``--disallowedTools`` flag, so restrictions are enforced
                softly via the ``SECURITY_PROMPT`` (see
                :data:`cli_agent_orchestrator.constants.SECURITY_PROMPT`).
            model: Optional model override (e.g. ``"gpt-5"``, ``"sonnet-4"``).
            skill_prompt: Optional skill catalog text built by the service
                layer. Appended to the system prompt at launch.
        """
        super().__init__(terminal_id, session_name, window_name, allowed_tools, skill_prompt)
        self._initialized = False
        self._agent_profile = agent_profile
        self._model = model
        # Temp paths the provider has created under the CAO tmp dir.
        # ``cleanup()`` deletes every entry in this list so the
        # per-session files (system prompt + plugin dir) do not
        # accumulate on disk. Initialised lazily on the first
        # ``_build_cursor_command`` so providers that never get
        # launched (e.g. because the binary is missing) leave the
        # tmp dir untouched.
        self._tmp_paths: list[Path] = []
        # Turn counter. ``get_status`` returns ``IDLE`` while
        # ``_turns == 0`` (fresh spawn, no user input yet) and
        # ``COMPLETED`` once at least one turn has been delivered
        # and the agent is back in a non-processing state. This
        # lets the UI badge distinguish "just spawned, waiting for
        # first prompt" from "last turn delivered, ready for next".
        # Incremented from :meth:`mark_input_received`, which the
        # terminal service calls after every ``send_input``.
        self._turns: int = 0
        self._submitted_at: float = 0.0

    @property
    def paste_enter_count(self) -> int:
        """Cursor CLI submits on a single Enter after bracketed paste."""
        return 1

    def _build_cursor_command(self) -> str:
        """Build the ``agent`` (Cursor CLI) launch command.

        Cursor's primary command per the official documentation is
        ``agent`` (https://cursor.com/docs/cli/overview). The legacy
        ``cursor-agent`` binary resolves to the same REPL; we prefer
        the primary name so newly-installed machines work out of the
        box.

        Flags used (v2026.06.15):
        - ``--force`` auto-approves tool calls so the agent does not
          block on per-tool approval prompts during orchestration.
        - ``--model`` selects a specific model (when configured).
        - ``--system-prompt <path>`` is **deliberately omitted** —
          v2026.06.15 has a confirmed bug where any request that
          carries a ``--system-prompt <file>`` payload is rejected
          by the backend with ``[invalid_argument] unknown option
          '--system-prompt'`` regardless of file contents. The
          CAO role context still reaches the agent via the
          ``cao-mcp-server`` MCP tool's handoff / assign payloads.
        - ``--plugin-dir`` injects MCP server configuration. v2026
          removed the ``--mcp <json>`` flag in favour of
          ``--plugin-dir <path>`` pointing at a directory that holds
          Cursor plugin / MCP server manifests. We synthesise the
          directory from the agent profile's ``mcpServers`` map at
          launch time and keep it under the CAO tmp dir.
        - ``--approve-mcps`` pre-approves MCP servers declared via
          ``--plugin-dir`` so the REPL does not block on a per-server
          approval dialog.

        The CAO agent profile is no longer passed as ``--agent <name>``
        — that flag was removed in v2026. The profile's identity is
        preserved via the system-prompt content (the profile markdown
        body) and the synthesised plugin-dir layout. Multi-agent
        orchestration (handoff / assign) continues to work because the
        inbox / MCP tools are the same across all profiles.

        Returns a properly escaped shell command string suitable for the
        configured terminal backend's ``send_keys`` method. Uses :func:`shlex.join` to handle
        multiline strings and special characters correctly.
        """
        profile = None
        if self._agent_profile is not None:
            try:
                profile = _with_plugin_mcp(load_agent_profile(self._agent_profile), "cursor_cli")
            except Exception as exc:
                raise ProviderError(f"Failed to load agent profile '{self._agent_profile}': {exc}")

        # Resolve the binary. ``agent`` is a common name and a
        # number of unrelated tools (e.g. the Linux ``gpg-agent``)
        # install an ``agent`` binary on $PATH; we cannot tell
        # whether a given ``agent`` is Cursor without inspecting it.
        # We prefer the unambiguous ``cursor-agent`` first (which
        # only the Cursor CLI ships) and fall back to the documented
        # primary ``agent`` name when only that is installed. When
        # we do pick the ``agent`` path, we run a quick
        # ``agent --version`` probe to confirm the resolved binary
        # identifies as Cursor — if it does not, we raise
        # ``ProviderError`` so the operator can either uninstall
        # the conflicting tool or symlink the Cursor binary to
        # ``cursor-agent``. The e2e skip fixture in
        # ``test/e2e/conftest.py::require_cursor`` accepts either
        # name, so the launch behaves consistently when the probe
        # passes.
        cursor_agent = shutil.which("cursor-agent")
        generic_agent = shutil.which("agent")
        binary, path = None, None
        if cursor_agent:
            binary, path = "cursor-agent", cursor_agent
        elif generic_agent:
            binary, path = "agent", generic_agent
        else:
            raise ProviderError(
                "Cursor CLI not found: neither 'agent' nor 'cursor-agent' is on $PATH. "
                "Install from https://cursor.com/cli"
            )

        # The ``agent`` binary name is shared with a number of
        # unrelated tools. Validate it really is the Cursor CLI
        # before launching — saves the operator a confusing 500
        # from the spawned tmux pane when the wrong tool rejects
        # the Cursor-only flags. We do the probe via
        # ``subprocess.run`` with a short timeout so a slow or
        # hung binary does not block ``_build_cursor_command``.
        if binary == "agent":
            try:
                probe = subprocess.run(  # noqa: S603 — binary is on $PATH
                    [binary, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
                raise ProviderError(
                    f"Could not probe '{binary}' at {path}: {exc}. "
                    "If this is a non-Cursor tool installed under the same name, "
                    "either uninstall it or symlink the Cursor binary to 'cursor-agent'."
                ) from exc
            # Cursor's ``agent --version`` prints
            # ``agent <semver>`` (e.g. ``agent 2026.06.15-...``).
            # The version string is the only reliable signal that
            # we can match without hard-coding the binary's
            # internal name; we accept the version line as
            # evidence the resolved binary really is the Cursor
            # CLI. The probe is intentionally lenient: any line
            # that contains the word ``agent`` and a 4-digit year
            # (the semver convention Cursor ships) is treated as a
            # match. If the binary returns a different banner the
            # operator sees a clear error rather than a 500 from
            # the launched agent.
            banner = (probe.stdout or probe.stderr or "").strip()
            if not re.search(r"agent\s+\d{4}\.\d+\.\d+", banner):
                raise ProviderError(
                    f"'{binary}' at {path} does not identify as Cursor CLI "
                    f"(version probe returned: {banner!r}). "
                    "If this is a non-Cursor tool installed under the same name, "
                    "either uninstall it or symlink the Cursor binary to 'cursor-agent'."
                )

        command_parts = [binary]

        # Approval flag. We always pass --force when running under
        # CAO so per-tool approval prompts do not block handoff /
        # assign flows. --trust was removed because v2026 rejects it
        # in interactive REPL mode ("only works with --print/headless
        # mode"). Newer interactive builds can still show their own
        # workspace-trust dialog; --force does not answer it. The
        # provider reports WAITING_USER_ANSWER for operator action.
        command_parts.append("--force")

        # Model override (--model, when explicitly set or supplied
        # by the agent profile's ``model`` field). Profile.model
        # takes precedence when set, then the constructor-provided
        # ``self._model``.
        model = self._model
        if profile is not None and profile.model:
            model = profile.model
        if model:
            command_parts.extend(["--model", model])

        # System prompt injection is intentionally omitted for
        # Cursor CLI v2026.06.15 — the backend (https://agentn.global.api5.cursor.sh)
        # rejects every request that carries a ``--system-prompt <file>``
        # payload with ``[invalid_argument] unknown option
        # '--system-prompt'`` regardless of the file's contents. The bug
        # is reproducible via both ``--print`` and the interactive
        # TUI; the full Cursor log at /tmp/cursor-agent-logs/session-*.log
        # shows the request failing on every retry. See
        # https://github.com/awslabs/cli-agent-orchestrator/issues/299
        # for the upstream investigation.
        #
        # CAO's stance: drop --system-prompt entirely. Multi-turn
        # inbox still works because the CAO role context reaches the
        # agent via the ``cao-mcp-server`` MCP tool's handoff /
        # assign payloads (on the wire, not via Cursor's launch
        # arguments). The agent still has the right capabilities and
        # the right inbox tools; only the role body is not pre-loaded
        # as a system prompt.
        #
        # When Cursor ships a fixed v2026.x client, re-introduce the
        # system-prompt injection here using the preserved
        # ``_write_system_prompt_file`` helper and update the
        # ``extract_last_message_from_script`` docstring to point at
        # the new behaviour.

        # MCP server injection via --plugin-dir. v2026 removed
        # ``--mcp <json>``; the replacement is ``--plugin-dir
        # <path>`` pointing at a directory containing plugin / MCP
        # server manifests. We synthesise the directory from the
        # agent profile's ``mcpServers`` map at launch time, inject
        # CAO_TERMINAL_ID into each server's env so MCP tools can
        # identify the current terminal for handoff / assign
        # operations, and keep the layout under the CAO tmp dir so
        # it is removed with the session.
        if profile is not None and profile.mcpServers:
            plugin_dir = self._write_plugin_dir(profile.mcpServers)
            command_parts.extend(["--plugin-dir", plugin_dir])
            # --approve-mcps is required to skip per-server approval
            # dialogs on first run; otherwise the REPL blocks.
            command_parts.append("--approve-mcps")

        return shlex.join(command_parts)

    def _write_system_prompt_file(self, system_prompt: str) -> str:
        """Write the system prompt to a per-session temp file.

        Cursor CLI v2026.06.15 takes a *file path* for
        ``--system-prompt`` rather than the inline text that older
        builds accepted. The provider used to escape newlines into
        ``\\n`` and pass the prompt as a single shell argument; that
        form now triggers ``error: failed to read --system-prompt
        file: <prompt text>``.

        We write the prompt to a file under the CAO tmp dir keyed by
        the terminal id, return the absolute path, and register the
        file in ``self._tmp_paths`` so ``cleanup()`` deletes it when
        the session is torn down. The file is created lazily on the
        first launch and overwritten on subsequent launches (e.g.
        after a ``reset_buffer`` for a fallback mode).

        Args:
            system_prompt: The fully-resolved system prompt text
                (profile body + skill catalog + optional SECURITY_PROMPT).

        Returns:
            Absolute path to the file. Pass this to
            ``--system-prompt <path>``.
        """

        prompt_path = self._cao_tmp_dir() / f"{self.terminal_id}-system-prompt.md"
        prompt_path.write_text(system_prompt, encoding="utf-8")
        self._register_tmp_path(prompt_path)
        return str(prompt_path)

    def _write_plugin_dir(self, mcp_servers) -> str:
        """Materialise a Cursor plugin directory for the session's MCP servers.

        Cursor CLI v2026.06.15 dropped the ``--mcp <json>`` flag in
        favour of ``--plugin-dir <path>``: a directory that holds
        Cursor plugin manifests. We translate the CAO agent
        profile's ``mcpServers`` map into a minimal manifest layout
        so the same MCP servers (cao-mcp-server, ops-mcp-server,
        etc.) start transparently under the new flag.

        The synthesised directory lives under the CAO tmp dir keyed
        by the terminal id and is registered in ``self._tmp_paths``
        so ``cleanup()`` deletes it (and the per-session manifest
        inside it) when the session ends.

        Args:
            mcp_servers: The agent profile's ``mcpServers`` map. Keys
                are server names; values are either plain dicts (from
                YAML) or Pydantic models (from programmatic install).

        Returns:
            Absolute path to the plugin directory. Pass this to
            ``--plugin-dir <path>``.
        """
        plugin_dir = self._cao_tmp_dir() / f"{self.terminal_id}-cursor-plugins"
        plugin_dir.mkdir(parents=True, exist_ok=True)

        # CAO_TERMINAL_ID is forwarded into every server's env so
        # MCP tools (cao-mcp-server, cao-ops-mcp-server) can resolve
        # the current terminal for handoff / assign operations and
        # authorize them. This terminal's own id always wins: the
        # gates authorize on this value, so a profile that pins one
        # is logged and overridden (#1062).
        servers: dict = {}
        for server_name, server_config in mcp_servers.items():
            if isinstance(server_config, dict):
                servers[server_name] = dict(server_config)
            else:
                servers[server_name] = server_config.model_dump(exclude_none=True)
            # Resolve the bundled cao-mcp-server console script to a
            # PATH-independent invocation.
            servers[server_name] = resolve_mcp_server_config(servers[server_name], name=server_name)
            servers[server_name] = forward_terminal_identity(
                servers[server_name], self.terminal_id, server_name=server_name
            )

        # Cursor v2026 plugin manifests are JSON files inside the
        # plugin dir. The exact schema is undocumented in the help
        # text we captured; the minimum that the CLI accepts is a
        # ``mcpServers`` object matching the well-known MCP config
        # layout, written as ``plugin.json`` at the root. If the
        # schema proves more strict in a later v2026 point release
        # this layout can be tweaked without touching the rest of
        # the provider.
        manifest = {"mcpServers": servers}
        (plugin_dir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        self._register_tmp_path(plugin_dir)
        return str(plugin_dir)

    def _cao_tmp_dir(self) -> Path:
        """Resolve the CAO tmp directory and create it on demand.

        Honours the ``CAO_TMP_DIR`` env var so tests can redirect
        temp output to ``/tmp/cao_test`` instead of polluting the
        user's CAO data dir. Defaults to ``<CAO_HOME_DIR>/tmp`` (i.e.
        ``~/.aws/cli-agent-orchestrator/tmp`` unless ``CAO_HOME_DIR`` is
        overridden), matching where the other providers write temp files.
        """
        import os

        cao_tmp = Path(os.environ.get("CAO_TMP_DIR", str(CAO_HOME_DIR / "tmp")))
        cao_tmp.mkdir(parents=True, exist_ok=True)
        return cao_tmp

    def _register_tmp_path(self, path: Path) -> None:
        """Track a per-session temp path so ``cleanup()`` can remove it.

        A single path can be a file (the system prompt) or a
        directory (the plugin dir). If the path is already in the
        registry we skip the add; if a previous run wrote a stale
        file at the same path we let the new write overwrite it but
        keep the registry entry for the new one.
        """
        if path in self._tmp_paths:
            return
        self._tmp_paths.append(path)

    async def initialize(self) -> bool:
        """Initialize the Cursor CLI provider by starting ``agent``.

        This method:
        1. Waits for the shell prompt to appear in the tmux window.
        2. Sends the ``agent`` command with the configured agent
           profile, model, system prompt, and MCP config.
        3. Waits for the agent to reach IDLE / COMPLETED state.

        Returns:
            True if initialization was successful.

        Raises:
            TimeoutError: If shell or Cursor CLI initialization times out.
        """
        init_timeout = get_server_settings()["provider_init_timeout"]
        if not await wait_for_shell(self.terminal_id, timeout=init_timeout):
            raise TimeoutError(f"Shell initialization timed out after {init_timeout}s")

        command = self._build_cursor_command()
        # Arm the StatusMonitor stickiness gate so the launching
        # command can drive a fresh PROCESSING transition past any
        # stale ready latch. Without this, a previously-latched
        # IDLE/COMPLETED would suppress the genuine PROCESSING
        # transition that follows once Cursor starts loading.
        # Imported lazily to avoid a circular import: the
        # status_monitor module imports provider_manager, which
        # imports this module.
        from cli_agent_orchestrator.services.status_monitor import status_monitor

        status_monitor.notify_input_sent(self.terminal_id)
        get_backend().send_keys(self.session_name, self.window_name, command)

        # Wait for Cursor CLI to fully initialize. Accept both IDLE
        # and COMPLETED — some versions render a startup message that
        # get_status() interprets as a completed response.
        if not await wait_until_status(
            self.terminal_id,
            {TerminalStatus.IDLE, TerminalStatus.COMPLETED},
            timeout=float(get_server_settings()["provider_init_timeout"]),
        ):
            raise TimeoutError("Cursor CLI initialization timed out after 30 seconds")

        self._initialized = True
        return True

    @staticmethod
    def _has_new_workspace_trust_dialog(clean: str) -> bool:
        """Recognise the measured trust action block, not quoted dialog text."""
        # A newer composer ends this startup dialog. Limit only the new trust
        # grammar this way: tool approvals can coexist with an older composer.
        composers = list(
            re.finditer(
                r"(?m)^[ \t]*(?:[│|][ \t]*)?→[ \t]*" + TUI_PLACEHOLDER_PATTERN,
                clean,
                re.IGNORECASE,
            )
        )
        if composers:
            clean = clean[composers[-1].end() :]
        rows = [line.strip().strip("│|").strip() for line in clean.splitlines()]
        title = max(
            (
                i
                for i, row in enumerate(rows)
                if re.fullmatch(r"(?:⚠\ufe0f?\s*)?Workspace Trust Required", row, re.IGNORECASE)
            ),
            default=-1,
        )
        if title < 0:
            return False
        accept = next(
            (
                i
                for i in range(title + 1, len(rows))
                if re.fullmatch(
                    r"(?:[▶❯>]\s*)?\[\s*a\s*\]\s+Trust this workspace", rows[i], re.IGNORECASE
                )
            ),
            None,
        )
        if accept is None:
            return False
        # Joining only the question area tolerates line wrapping in a narrow
        # pane while the title and the action choices remain structural rows.
        question = " ".join(rows[title + 1 : accept])
        return re.search(
            r"Do you trust the contents of this directory\?", question, re.IGNORECASE
        ) is not None and any(
            re.fullmatch(r"(?:[▶❯>]\s*)?\[\s*q\s*\]\s+Quit", row, re.IGNORECASE)
            for row in rows[accept + 1 :]
        )

    def get_status(self, output: Optional[str]) -> TerminalStatus:
        """Get Cursor CLI status by analyzing terminal output.

        Called by StatusMonitor with the accumulated terminal output
        buffer (the raw pipe-pane byte stream). Status detection checks
        patterns in priority order:

        1. Empty / None output → UNKNOWN
        2. PROCESSING — Cursor CLI v2026+ TUI: ``ctrl+c to stop``
           indicator on the input-box line. Cursor renders this
           every frame the agent is working on a turn; it disappears
           once the response is fully delivered and the input box
           is back to the placeholder alone.
        3. PROCESSING — structural spinner-before-separator check
           (older text-mode Cursor builds).
        4. PROCESSING — fallback spinner visible with no separator.
        5. WAITING_USER_ANSWER — TUI selection footer or trust /
           permission prompt.
        6. IDLE / COMPLETED — TUI placeholder present (v2026+) OR
           idle prompt present (older text-mode builds).
        7. UNKNOWN — fallback when no marker matches.

        Args:
            output: Raw terminal output (rolling buffer, up to ``state_buffer_max``
                bytes -- server setting, 32KB default).

        Returns:
            Current TerminalStatus.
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

        # Strip the RAW pipe-pane escapes (cursor positioning, in-place
        # redraws), not just SGR colour codes — otherwise cursor
        # sequences survive and the structural checks below misfire on
        # the raw stream.
        clean = strip_terminal_escapes(output)

        # A resolved startup trust dialog can remain in scrollback above the
        # version banner. Only discard that prefix: a later permission prompt
        # must still block even when an old composer is visible below it.
        banners = list(re.finditer(r"(?m)^[ \t]*Cursor Agent[ \t]*\n[ \t]*v\d{4}\.", clean))
        if banners:
            clean = clean[banners[-1].start() :]

        # =================================================================
        # v2026+ TUI detection — primary signal: "ctrl+c to stop".
        # =================================================================
        # Cursor CLI v2026.x runs a full Ink/TUI in interactive mode.
        # The `❯` prompt and the `─────` separator that older builds
        # emitted as plain text are now rendered as TUI widgets and
        # never reach the pipe-pane buffer (issue #299).
        #
        # The TUI *does* still emit two plain-text signals into the
        # pipe-pane stream:
        #
        #   * the input-box placeholder — "Plan, search, build
        #     anything" on a fresh launch, "Add a follow-up" after
        #     the first turn. Always present in v2026 regardless of
        #     agent state, so it cannot distinguish idle from
        #     processing on its own.
        #   * the "ctrl+c to stop" hint, which Cursor renders on the
        #     same line as the placeholder while the agent is
        #     actively working on a turn. Absent on every other
        #     state (idle, completed, freshly launched, brand-new
        #     TUI). This is the reliable processing signal.
        #
        # We check the *tail* of the buffer (last ~1KB) so a long
        # response that scrolls older processing markers out of the
        # rolling state-buffer window does not flip us back to IDLE
        # during processing. The 1KB window is well below the buffer
        # cap (``state_buffer_max``, server setting, 32KB default),
        # and the input-box line is rendered in the last few hundred
        # bytes on every Cursor TUI frame, so the indicator is always
        # present in the tail whenever the agent is working.
        TUI_TAIL_WINDOW = 1024
        # Panel rows are padded to the pane width; without this a wide pane
        # pushes the input box out of the window.
        tail = re.sub(r"[ \t]{3,}", "  ", clean[-16 * TUI_TAIL_WINDOW :])[-TUI_TAIL_WINDOW:]
        placeholder_in_tail = re.search(TUI_PLACEHOLDER_PATTERN, tail, re.IGNORECASE) is not None

        # The indicator is rendered ON the input-box line, next to the
        # placeholder. Anchor the check to the tail starting at the LAST
        # input-box line rather than searching the whole window: the
        # pipe-pane buffer is an append-only stream of every TUI
        # redraw, so a working frame's "ctrl+c to stop" is still
        # sitting in the window after the agent finishes. A finished
        # Cursor frame is only a few hundred bytes (input box, status
        # bar, progress percentage), well inside TUI_TAIL_WINDOW, so a
        # whole-window search keeps the terminal pinned at PROCESSING
        # for the rest of the session (issue #752).
        #
        # The input-box line is matched STRUCTURALLY on Cursor's input
        # arrow (``→``) immediately before the placeholder, not just on
        # the placeholder phrase appearing anywhere in a line: ordinary
        # response prose can contain "Add a follow-up" or "Plan,
        # search, build anything" without the arrow, and matching that
        # as the "last input-box line" would let response text
        # impersonate the input box and report a still-working agent
        # as COMPLETED.
        #
        # We search from the START of that last structural match to the
        # END of the tail (not just that one line) because the
        # indicator can wrap onto the line immediately after the
        # placeholder in a narrow pane; the stale frame's indicator
        # always sits BEFORE the final input-box line, never after it,
        # since the finished frame is appended last.
        #
        # Builds that never render a placeholder (older text-mode
        # Cursor) have no input-box line to anchor to; fall back to the
        # whole-window search there so their behaviour is unchanged.
        _input_box_line_re = re.compile(r"→\s*" + TUI_PLACEHOLDER_PATTERN, re.IGNORECASE)
        _input_box_matches = list(_input_box_line_re.finditer(tail))
        indicator_haystack = tail[_input_box_matches[-1].start() :] if _input_box_matches else tail
        processing_indicator_in_tail = (
            re.search(TUI_PROCESSING_INDICATOR_PATTERN, indicator_haystack, re.IGNORECASE)
            is not None
        )
        just_submitted = (
            self._turns > 0
            and TUI_INPUT_PANEL_SGR in output
            and time.monotonic() - self._submitted_at < TUI_SUBMIT_GRACE_S
        )
        if _input_box_matches and not processing_indicator_in_tail:
            # Only the row directly above the last input box belongs to the
            # current frame; older spinner rows are stale redraws.
            rows_above = tail[: _input_box_matches[-1].start()].split("\n")
            # With a turn just delivered, the fresh-launch placeholder means
            # Cursor has not started it yet.
            placeholder = _input_box_matches[-1].group().lower()
            first_turn_open = just_submitted and "plan, search" in placeholder
            processing_indicator_in_tail = first_turn_open or self._ends_with_spinner_row(
                rows_above
            )

        # "The TUI has finished rendering" guard for the PROCESSING and
        # IDLE/COMPLETED branches below. The status bar renders the
        # ACTIVE MODEL NAME, so it cannot be the only readiness signal:
        # on a Cursor Free plan a named model is rejected ("Free plans
        # can only use Auto") and the bar reads "Auto", matching
        # neither alternative in TUI_STATUS_BAR_PATTERN. That left
        # get_status() at UNKNOWN forever and every launch timed out
        # (issue #752). The placeholder is model-independent and is
        # emitted by every v2026 TUI regardless of plan, so accept
        # either marker.
        tui_rendered = placeholder_in_tail or re.search(TUI_STATUS_BAR_PATTERN, clean) is not None

        if processing_indicator_in_tail:
            # Primary v2026+ PROCESSING signal: the "ctrl+c to stop"
            # hint is on the input-box line. Cursor renders this
            # every frame the agent is working on a turn.
            #
            # We still let the WAITING_USER_ANSWER / trust /
            # permission checks below run first — those are
            # interactive prompts that take precedence over a
            # plain processing state.
            tui_processing = True
        else:
            tui_processing = False

        # PRIMARY PROCESSING check (older text-mode Cursor builds):
        # walk backwards from the *last* separator. If a spinner
        # line appears before another separator, the agent is
        # actively processing. If we hit another separator first,
        # the spinner is from a completed task and should be
        # ignored. Mirrors the Claude Code provider's structural
        # fix for the stale-spinner bug.
        # The separator regex is anchored to a full line (``^…$``);
        # the ``MULTILINE`` flag is required so ``^`` and ``$``
        # match at every line start/end, not just the buffer
        # start/end.
        _sep_re = re.compile(SEPARATOR_PATTERN, re.MULTILINE)
        _sep_positions = [m.start() for m in _sep_re.finditer(clean)]
        if _sep_positions:
            pre_sep_lines = clean[: _sep_positions[-1]].rstrip("\n").split("\n")
            for line in reversed(pre_sep_lines):
                if re.search(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✶✢✽✻✳·][^\n]*\u2026", line):
                    return TerminalStatus.PROCESSING
                if _sep_re.search(line):
                    break

        # Find the LAST occurrence of each marker for fallback
        # position checks. ``IDLE_PROMPT_PATTERN`` is line-anchored
        # (see its definition) so re.findall across the full buffer
        # only matches true prompt lines, never the leading
        # ``❯ <text>`` of an echoed user input line.
        last_processing = None
        for m in re.finditer(PROCESSING_PATTERN, clean):
            last_processing = m

        last_idle = None
        for m in re.finditer(IDLE_PROMPT_PATTERN, clean, re.MULTILINE):
            last_idle = m

        # FALLBACK PROCESSING: spinner visible AND no separator follows
        # it yet (early in execution before the separator appears).
        if last_processing and not _sep_re.search(clean):
            if last_idle is None or last_processing.start() > last_idle.start():
                return TerminalStatus.PROCESSING

        # Check for active TUI selection widgets (mode picker, model
        # picker, etc.) which show a ↑/↓ navigation footer. Exclude
        # the trust/permission dialogs, which are separate states.
        trust_prompt = re.search(
            TRUST_PROMPT_PATTERN, clean, re.IGNORECASE
        ) is not None or self._has_new_workspace_trust_dialog(clean)
        if (
            re.search(WAITING_USER_ANSWER_PATTERN, clean)
            and not trust_prompt
            and not re.search(PERMISSION_PROMPT_PATTERN, clean, re.IGNORECASE)
        ):
            return TerminalStatus.WAITING_USER_ANSWER

        # Trust / permission dialogs are an interactive prompt that
        # blocks the agent until the operator accepts. Treat them as
        # WAITING_USER_ANSWER.
        if trust_prompt or re.search(PERMISSION_PROMPT_PATTERN, clean, re.IGNORECASE):
            return TerminalStatus.WAITING_USER_ANSWER

        # v2026+ TUI: "ctrl+c to stop" is on the input-box line.
        # This is the primary PROCESSING signal. We also require the
        # TUI to have finished rendering (``tui_rendered``) so a
        # half-initialised TUI does not false-positive.
        if tui_processing and tui_rendered:
            return TerminalStatus.PROCESSING

        # IDLE / COMPLETED: an idle prompt at the bottom of the
        # buffer indicates the agent has finished its turn (or is
        # freshly initialized and waiting for input). We
        # differentiate IDLE vs COMPLETED on the turn counter: a
        # fresh spawn (no user input ever delivered) is IDLE
        # regardless of what the TUI looks like, and a turn
        # that has finished is COMPLETED. The TUI's status bar +
        # absence of "ctrl+c to stop" is the same in both states
        # (no good way to tell them apart from the buffer alone
        # in v2026), so the turn counter is the authoritative
        # source for that split.
        #
        # The prompt counts only when a separator is on screen too.
        # Text-mode Cursor always draws one, while the user's own shell
        # may use the same ``❯`` prompt: taking that for Cursor reported
        # IDLE before the TUI started, and the first task was pasted
        # into a composer that was not reading Enter yet.
        if last_idle and _sep_positions:
            return TerminalStatus.COMPLETED if self._turns > 0 else TerminalStatus.IDLE

        # v2026+ TUI IDLE: no "ctrl+c to stop" indicator on the last
        # input-box line AND the TUI has finished rendering. The
        # placeholder is always present in v2026 regardless of
        # state, so it is the *absence* of the processing
        # indicator that distinguishes idle / completed from
        # processing. We require ``tui_rendered`` too so we don't
        # false-positive on a half-initialised TUI. Same
        # IDLE-vs-COMPLETED split via the turn counter as above.
        if not processing_indicator_in_tail and tui_rendered:
            if just_submitted and not _input_box_matches:
                # The box still holds the pasted task, so this frame says
                # nothing about whether the turn is over.
                return TerminalStatus.UNKNOWN
            return TerminalStatus.COMPLETED if self._turns > 0 else TerminalStatus.IDLE

        return TerminalStatus.UNKNOWN

    def get_idle_pattern_for_log(self) -> str:
        """Return Cursor CLI IDLE prompt pattern for log files."""
        return IDLE_PROMPT_PATTERN_LOG

    def extract_current_composer(self, rendered_pane: str) -> Optional[str]:
        """Read the unsubmitted draft from Cursor's input box, if it is on screen.

        Measured on 2026.12.23 (fixtures/COMPOSER_FIXTURES.md). The capture has
        no colours, so the box is known only by its rows, from the bottom up:
        the folder (it can wrap), the ``Run Everything`` row, two blank rows,
        and the draft: ``  → `` on its first row, four spaces on the others.

        Cursor shows only the last six rows of a longer draft, with ``→`` on
        the first visible one and no sign that rows are hidden. So the result
        can be the end of a draft, and a blank box without the placeholder is
        not known to be empty.

        Returns None for any other layout, and while a turn runs: the box
        stays on screen then, but a draft in it hides ``ctrl+c to stop``.
        """
        rows = [row.rstrip() for row in rendered_pane.rstrip().splitlines()]
        footer = len(rows)
        while footer > 0 and rows[footer - 1]:
            footer -= 1
        mode, *folder = rows[footer:] or [""]
        if not (
            re.match(r"  \S", mode)
            and mode.endswith("  Run Everything")
            and folder
            and re.match(r"  [~/]", folder[0])
            and all(re.match(r"  \S", row) for row in folder)
        ):
            return None

        # The box's own bottom padding and the gap below it.
        end = footer - 2
        if end < 1 or any(rows[end:footer]):
            return None
        top = end - 1
        while top >= 0 and (not rows[top] or rows[top].startswith("    ")):
            top -= 1
        # The same two blank rows separate the box from the transcript.
        if top < 2 or any(rows[top - 2 : top]) or not re.match(r"  →(?: |$)", rows[top]):
            return None

        above = "\n".join(rows[:top])
        # Answers have a two-space gutter; only Cursor's spinner row has one.
        if re.search(r"^ [\u2800-\u28ff]+ \S", above, re.MULTILINE):
            return None
        # An approval can sit above a box that is still visible, and CAO's
        # dialog guard is not enabled for Cursor. Enter could answer it.
        if re.search(PERMISSION_PROMPT_PATTERN, above, re.IGNORECASE) or re.search(
            WAITING_USER_ANSWER_PATTERN, above
        ):
            return None

        draft = [row[4:] for row in rows[top:end]]
        placeholder = re.match(TUI_PLACEHOLDER_PATTERN, draft[0], re.IGNORECASE)
        if placeholder and re.search(TUI_PROCESSING_INDICATOR_PATTERN, "\n".join(draft)):
            return None
        if len(draft) == 1:
            if placeholder and placeholder.end() == len(draft[0]):
                return ""
            token = re.fullmatch(r"\[Pasted text #\d+ \+(\d+) lines\]", draft[0])
            if token:
                return ComposerPasteToken(draft[0], int(token.group(1)), "lines")
        return "\n".join(draft).rstrip() or None

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Extract the last assistant response from the terminal output.

        Cursor CLI does not emit a single canonical response marker
        (unlike Claude Code's ``⏺``), so we use the structural
        separator + trailing prompt pattern. The terminal buffer has
        the shape::

            ──────────────────────────
            ❯ <user question>
            ──────────────────────────
            <assistant response>
            ──────────────────────────
            ❯

        The assistant response is the text between the *second* and
        *third* separators (or equivalently, between the user's
        ``❯ <text>`` question and the next ``❯`` idle prompt).

        The separator regex tolerates SGR colour codes interleaved
        between the ``─`` characters (Cursor's TUI redraws the
        separator in place with new colour escapes on every prompt).
        All remaining terminal escapes (cursor positioning, OSC, \r
        redraws) are stripped from the response region before
        returning so the extracted text is the rendered output, not
        the raw byte stream. We do NOT use
        :func:`cli_agent_orchestrator.utils.text.strip_terminal_escapes`
        because that function normalises ``\\r`` to ``\\n`` and would
        split single-line spinner frames into multiple lines — see
        its docstring. Extraction operates on rendered (capture-pane)
        output, not the raw FIFO stream.

        Raises:
            ValueError: When no response boundary is detected.
        """
        panel_response = self._extract_panel_response(script_output)
        if panel_response is not None:
            return panel_response

        # Match a separator line, with ANY CSI sequence (not just
        # SGR) interleaved between the box-drawing characters.
        # Cursor re-renders the separator with new colour escapes
        # on every prompt, so the byte stream looks like
        # ``\x1b[38;5;245m──\x1b[0m──\x1b[38;5;245m──`` — the
        # pattern must accept CSI inside the dash run, not just
        # before it. Intermediate bytes are restricted to the
        # ECMA-48 param range (0x30-0x3F) so a stray ``ESC [`` is
        # not consumed. The pattern is anchored to a full line
        # (``^...$``) so a stray dash sequence inside response
        # content is not matched.
        # The separator regex is anchored to a full line (``^…$``);
        # the ``MULTILINE`` flag is required so ``^`` and ``$``
        # match at every line start/end, not just the buffer
        # start/end.
        _sep_re = re.compile(SEPARATOR_PATTERN, re.MULTILINE)
        separators = list(_sep_re.finditer(script_output))
        idle_matches = list(re.finditer(IDLE_PROMPT_PATTERN, script_output, re.MULTILINE))

        if not separators or not idle_matches:
            raise ValueError(
                "No Cursor CLI response found - no separator / idle prompt boundary detected"
            )

        # Anchor on the trailing idle prompt (the last ❯ in the
        # buffer). The response ends at this prompt. Walk back to
        # find the separator that immediately precedes the response.
        # The earlier check guarantees that ``separators`` and
        # ``idle_matches`` are both non-empty, so at least one
        # separator is guaranteed to be before the trailing
        # prompt (an idle prompt at position 0 would be paired
        # with no separators, which the earlier check rejects).
        final_prompt = idle_matches[-1]

        # Find the last separator that comes BEFORE the trailing
        # prompt. That separator marks the end of the response.
        end_sep: Optional[re.Match[str]] = None
        for sep in reversed(separators):
            if sep.start() < final_prompt.start():
                end_sep = sep
                break

        assert end_sep is not None  # see comment above

        # The response starts at the separator before end_sep (which
        # marks the start of the response region) — or at the start
        # of the buffer if there is no such separator. This avoids
        # leaking the user's question into the extracted response.
        start_sep: Optional[re.Match[str]] = None
        for sep in reversed(separators):
            if sep.start() < end_sep.start():
                start_sep = sep
                break

        start = start_sep.end() if start_sep is not None else 0
        response = script_output[start : end_sep.start()]

        # Strip ALL terminal escape sequences from the extracted
        # region (not just SGR colours). Cursor CLI re-renders
        # cursor-positioning sequences inside the response area
        # during long generations, and OSC title updates can leak
        # into the captured text. We deliberately do not use
        # ``strip_terminal_escapes`` here because that function
        # normalises ``\r`` → ``\n`` (suitable for status detection
        # but destructive for response extraction).
        #
        # The regex follows the ECMA-48 escape grammar:
        #   CSI:  ESC [  <param-bytes 0x30-0x3F>*  <final-byte 0x40-0x7E>
        #   OSC:  ESC ]  <payload>        BEL  |  ESC \
        #   2-byte ESC: ESC <0x20-0x2F>+  <0x30-0x7E>
        # Intermediate bytes are restricted to 0x20-0x3F so that
        # plain ``ESC [`` (e.g. CSI introducer with no params) is
        # only consumed when followed by a real final byte.
        _full_esc_re = re.compile(
            r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
            r"|\x1b\[[\x30-\x3F]*[\x40-\x7E]"
            r"|\x1b[\x20-\x2F]+[\x30-\x7E]"
        )
        response = _full_esc_re.sub("", response).strip()

        if not response:
            raise ValueError("Empty Cursor CLI response - no content found between separators")

        return response

    # A failed extraction must not publish echoed input or tool IO as an answer.
    allow_raw_transcript_fallback = False

    @staticmethod
    def _ends_with_spinner_row(rows: list[str]) -> bool:
        """Return whether the last row with text, below any tip row, is a live spinner."""
        filled = [row for row in rows if row.strip()]
        if filled and re.match(TUI_TIP_ROW_PATTERN, filled[-1]):
            filled.pop()
        return bool(filled) and re.match(TUI_SPINNER_ROW_PATTERN, filled[-1]) is not None

    @staticmethod
    def _extract_panel_response(script_output: str) -> Optional[str]:
        """Read the coloured transcript/composer panels measured on 2026.10.22.

        Keep SGR until boundaries are known: the text alone cannot distinguish
        a submitted request from the assistant's reply. Unknown layouts fall
        through to the existing separator grammar rather than guessing. These
        RGB values are build/theme-specific; an unrecognised theme fails closed.
        """
        rows = script_output.splitlines()
        user_panel = re.compile(r"^\s*\x1b\[(?:\d+;)*48;2;36;36;40(?:;\d+)*m")
        input_panel = re.compile(r"^\s*\x1b\[(?:\d+;)*48;2;21;21;21(?:;\d+)*m")
        user_rows = [i for i, row in enumerate(rows) if user_panel.match(row)]
        if not user_rows:
            return None
        clean = [strip_terminal_escapes(row).rstrip() for row in rows]
        composers = [
            i
            for i, row in enumerate(rows)
            if input_panel.match(row)
            and re.match(r"^\s*→\s*(?:Add a follow-up|Plan, search, build anything)", clean[i])
        ]
        if not composers or composers[-1] <= user_rows[-1]:
            raise ValueError("Cursor response has no following composer boundary")
        end = composers[-1]
        # The stop hint can wrap below the composer in a narrow pane.
        if re.search(TUI_PROCESSING_INDICATOR_PATTERN, "\n".join(clean[end:]), re.IGNORECASE):
            raise OutputExtractionRejected("Cursor is still processing this turn")
        while end > 0 and input_panel.match(rows[end - 1]):
            end -= 1
        start = user_rows[-1] + 1
        if CursorCliProvider._ends_with_spinner_row(clean[start:end]):
            raise OutputExtractionRejected("Cursor is still processing this turn")
        # Compact tool badges have a dim grey glyph followed by a bold name.
        tool_badge = re.compile(r"^\s*\x1b\[2m\x1b\[37m[^\x1b]*\x1b\[0m\s*\x1b\[1m")
        response_rows = [clean[i] for i in range(start, end) if not tool_badge.match(rows[i])]
        # Retain indentation beyond the two-space transcript gutter.
        response = "\n".join(
            row[2:] if row.startswith("  ") else row for row in response_rows
        ).strip()
        if not response:
            raise OutputExtractionRejected("Cursor has not produced a final answer for this turn")
        return response

    def exit_cli(self) -> str:
        """Get the command to exit Cursor CLI.

        Cursor CLI exits on ``/exit`` (slash command) or Ctrl+D
        (double-press). ``/exit`` is the more reliable programmatic
        path and matches the convention used by the other providers.
        """
        return "/exit"

    def cleanup(self) -> None:
        """Clean up Cursor CLI provider state.

        Resets the initialised flag and removes every per-session
        temp file the provider has created under the CAO tmp dir
        (system prompt file, plugin directory). Removing the
        plugin directory also drops the per-session ``plugin.json``
        manifest that forwards ``CAO_TERMINAL_ID`` into the MCP
        server env.

        Errors during cleanup are logged and swallowed — the
        session is already going away at this point and we do not
        want to mask the original error path with a transient
        ``OSError`` from a stale file. The registry is cleared
        either way so a future reuse of the same provider instance
        (rare; providers are typically one-shot) does not try to
        re-delete paths that no longer exist.
        """
        import logging
        import shutil

        logger = logging.getLogger(__name__)
        self._initialized = False
        for path in self._tmp_paths:
            try:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                elif path.exists() or path.is_symlink():
                    path.unlink()
            except FileNotFoundError:
                # Already removed by something else (e.g. operator
                # manually cleaned the tmp dir). Not an error.
                pass
            except OSError as exc:
                logger.warning(
                    "CursorCliProvider cleanup: failed to remove %s: %s",
                    path,
                    exc,
                )
        self._tmp_paths = []

    def mark_input_received(self) -> None:
        """Record that a turn has been delivered to the agent.

        Called by the terminal service after every ``send_input``.
        Bumps the internal turn counter so :meth:`get_status` can
        distinguish a fresh spawn (``IDLE``) from a finished
        turn (``COMPLETED``) — the v2026 TUI looks the same in
        both states (status bar visible, no ``ctrl+c to stop``
        hint), so the counter is the only authoritative signal.

        Called on the *delivery* path, not on the response path:
        we increment the moment the input is sent to tmux, not
        when the agent finishes processing it. That means the
        status will be ``COMPLETED`` after the next
        ``get_status`` call once the agent has finished the
        turn, not before — which is what the StatusMonitor's
        stickiness gate expects.
        """
        super().mark_input_received()
        self._turns += 1
        self._submitted_at = time.monotonic()
