"""OpenCode CLI provider implementation.

This module provides the OpenCodeCliProvider class for integrating with OpenCode,
a terminal-based AI assistant with a native agent system.

OpenCode Features:
- Agent-based conversations via YAML-frontmatter Markdown agent files
- Per-agent tool/permission configuration via frontmatter and opencode.json
- MCP server support with per-agent tool gating
- Full-screen v1 TUI and v2 Mini scrollback interface

The provider detects the following terminal states:
- IDLE: Waiting for user input (``ctrl+p commands`` footer, no ``esc interrupt``)
- PROCESSING: Agent working (``esc interrupt`` footer)
- COMPLETED: Agent finished turn (``▣ <agent> · <model> · Ns`` marker + idle footer)
- WAITING_USER_ANSWER: Permission dialog active (``△ Permission required`` visible)
- UNKNOWN: Fallback when no state marker matches (or empty buffer)
- ERROR: CLI exited or startup failed
"""

import asyncio
import json
import logging
import re
import shlex
import time
from typing import List, Optional

from wcwidth import wcswidth

from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.constants import OPENCODE_CONFIG_DIR, OPENCODE_CONFIG_FILE
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import (
    BaseProvider,
    ComposerBeforeFirstPrompt,
    ComposerPasteToken,
    OutputExtractionRejected,
    ProviderExitedError,
)
from cli_agent_orchestrator.services.settings_service import get_server_settings
from cli_agent_orchestrator.utils.opencode_cli import detect_opencode_major
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

logger = logging.getLogger(__name__)

# =============================================================================
# Regex Patterns — verified from live OpenCode TUI probe fixtures.
# =============================================================================

# ANSI escape code pattern — handles 24-bit truecolor sequences (\x1b[38;2;R;G;Bm)
ANSI_CODE_PATTERN = r"\x1b\[[0-9;]*m"

# User message indent: blue vertical bar + 2 spaces
USER_MESSAGE_PATTERN = r"^┃\s{2}"

# Per-turn completion marker: "▣  <agent>  ·  <model>  ·  <duration>"
# Two middle-dot separators and a trailing duration are required.
# OpenCode formats duration as "Ns" for short runs and "Nm Ns" once the turn
# exceeds 60 seconds (e.g. "1m 8s").  Both forms must be matched.
# The agent is shown by its display name, which may contain spaces
# ("Sisyphus - Ultraworker"), so it runs up to the first separator.  It must not
# cross a newline, or a stray "▣" earlier in the response would start the match.
COMPLETION_MARKER_PATTERN = r"▣\s+[^·\n]+·\s+.+?\s+·\s+(?:\d+m\s+)?\d+(?:\.\d+)?s"

# Processing footer — keybind hint present while the agent is generating.
PROCESSING_FOOTER_PATTERN = r"\besc interrupt\b"

# Idle footer anchor — present when waiting for the next user message.
IDLE_FOOTER_PATTERN = r"ctrl\+p\s+commands"

# Permission prompt heading — both initial request and "Always allow" sub-confirmation.
PERMISSION_PROMPT_PATTERN = r"△\s+(?:Permission required|Always allow)\b"

# Tool-call in-flight spinner (braille animation): "⠋ Read <path>" etc.
TOOL_CALL_IN_FLIGHT_PATTERN = r"^\s+[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+\S+"

# Bar under the input box. It ends where the answer column ends.
INPUT_BAR_PATTERN = r"^[ \t]*╹▀+"

# Bound repeated pane-command lookups while a terminal is busy.
EXIT_CHECK_INTERVAL_S = 2.0

# Polls a launch shell may stay in front before that, by itself, is a failed
# start. herdr can report idle for a moment before OpenCode replaces the shell
# (#1582). A longer stay is the old fail-fast: the CLI never took the pane.
SHELL_ONLY_GRACE_POLLS = 3

# Covers first-run npm install (5-30s) and concurrent multi-agent launches.
INIT_TIMEOUT_S = 120.0


class OpenCodeCliProvider(BaseProvider):
    """Provider for OpenCode CLI integration.

    Manages the lifecycle of an OpenCode TUI session inside a tmux window:
    initialization, status detection, response extraction, and cleanup.

    Attributes:
        terminal_id: Unique identifier for this terminal instance
        session_name: Name of the tmux session containing this terminal
        window_name: Name of the tmux window for this terminal
        _agent_profile: Name of the installed OpenCode agent to launch
        _model: Optional model override (e.g. ``anthropic/claude-sonnet-4-6``)
    """

    @classmethod
    def honors_model(
        cls,
        agent_profile: Optional[str],
        profile: Optional["AgentProfile"],
        requested_model: Optional[str],
    ) -> bool:
        return True

    def __init__(
        self,
        terminal_id: str,
        session_name: str,
        window_name: str,
        agent_profile: Optional[str] = None,
        allowed_tools: Optional[list] = None,
        model: Optional[str] = None,
    ):
        """Initialize OpenCode CLI provider.

        Args:
            terminal_id: Unique identifier for this terminal
            session_name: Name of the tmux session
            window_name: Name of the tmux window
            agent_profile: Name of the installed OpenCode agent (e.g. ``"developer"``)
            allowed_tools: Optional CAO tool list (informational; enforcement is via frontmatter)
            model: Optional model override passed via ``--model`` at launch
        """
        super().__init__(terminal_id, session_name, window_name, allowed_tools)
        self._agent_profile = agent_profile or ""
        self._model = model
        self._initialized = False
        self._cli_major = 1
        self._exit_checked_at: Optional[float] = None
        self._foreground: Optional[str] = None
        self._startup_history = ""
        self._shell_baseline: Optional[str] = None
        self._opencode_took_over = False
        self._shell_only_polls = 0
        self._dispatched_message: Optional[str] = None

    @property
    def runtime_variant(self) -> str:
        """Persist the interface of the running process, not the installed binary."""
        return f"opencode-v{self._cli_major}"

    def restore_runtime_variant(self, value: Optional[str]) -> None:
        """Restore a launch generation; recover pre-persistence rows from live UI only."""
        if value is None:
            clean = strip_terminal_escapes(
                get_backend().get_history(self.session_name, self.window_name, visible_only=True)
            )
            v1 = bool(re.search(IDLE_FOOTER_PATTERN, clean))
            v2 = bool(re.search(r"ctrl\+p\s+menu", clean))
            if v1 != v2:
                self._cli_major = 1 if v1 else 2
                return
            # Before variant persistence, CAO launched v1 only. Its permission
            # dialog hides the footer; recognize that known state on old rows.
            if not v1 and not v2 and re.search(PERMISSION_PROMPT_PATTERN, clean):
                self._cli_major = 1
                return
            raise RuntimeError(
                "Cannot determine the running OpenCode terminal's CLI generation. "
                "Recreate the terminal; its launch generation was not persisted."
            )
        if value not in ("opencode-v1", "opencode-v2"):
            raise ValueError(f"Unsupported OpenCode runtime variant: {value!r}")
        self._cli_major = 1 if value == "opencode-v1" else 2

    @property
    def paste_enter_count(self) -> int:
        """OpenCode TUI submits on a single Enter after bracketed paste."""
        return 1

    @property
    def paste_submit_delay(self) -> float:
        """OpenCode's TUI can swallow an Enter sent too soon after the bracketed-paste
        end marker. 1.0s (matching kiro_cli) is conservative and avoids the
        deferred-init "never started processing" race (see #479)."""
        return 1.0

    # Opt-in for the deferred-init direct status probe (capture-pane bypass).
    # OpenCode's get_status() detector is line-oriented and works correctly on a
    # rendered capture-pane snapshot. Providers whose get_status() relies on
    # dispatch bookkeeping (e.g. kiro_cli, antigravity_cli, cursor_cli) must NOT
    # set this flag — their COMPLETED/IDLE split is not screen-detectable.
    supports_direct_status_probe = True

    @property
    def extraction_tail_lines(self) -> int:
        """Capture up to 2000 lines for LAST-mode extraction.

        Mini uses the normal screen buffer: this capture is the response source
        and bounds the transcript that _extract_mini_response can validate.
        V1 uses the alternate screen, where capture usually contains only the
        viewport and extraction relies on its within-viewport fallback.
        """
        return 2000

    async def initialize(self) -> bool:
        """Start the OpenCode TUI and wait for the idle splash frame.

        Steps:
        1. Wait for the shell prompt in the tmux window.
        2. Probe the CLI and launch its supported interactive interface.
        3. Wait for IDLE or COMPLETED with a 120s timeout to cover the first-run
           ``npm install @opencode-ai/plugin`` blocking period.

        Returns:
            True if initialization completed successfully.

        Raises:
            TimeoutError: If shell or OpenCode doesn't reach IDLE/COMPLETED in time.
        """
        init_timeout = get_server_settings()["provider_init_timeout"]
        if not await wait_for_shell(self.terminal_id, timeout=init_timeout):
            raise TimeoutError(f"Shell initialization timed out after {init_timeout}s")

        self._cli_major = await asyncio.to_thread(detect_opencode_major)
        self._shell_baseline = await asyncio.to_thread(
            get_backend().get_pane_current_command, self.session_name, self.window_name
        )
        if not get_backend().foreground_shows_start:
            self._shell_baseline = None  # no exit check there, not even after the start
        command = self._build_launch_command()
        self._startup_history = strip_terminal_escapes(
            await asyncio.to_thread(get_backend().get_history, self.session_name, self.window_name)
            or ""
        )
        get_backend().send_keys(self.session_name, self.window_name, command)
        self._opencode_took_over = False
        self._shell_only_polls = 0
        self._foreground = None
        self._exit_checked_at = None

        # A ready status while the launch shell is still in front is not success:
        # keep waiting instead of marking the worker initialized.
        deadline = time.monotonic() + INIT_TIMEOUT_S
        remaining = INIT_TIMEOUT_S
        while remaining > 0:
            if not await wait_until_status(
                self.terminal_id,
                {TerminalStatus.IDLE, TerminalStatus.COMPLETED},
                timeout=remaining,
                on_poll=self._check_startup,
            ):
                break
            await self._check_startup()
            if self._foreground_is_ready():
                self._initialized = True
                return True
            pause = min(1.0, deadline - time.monotonic())
            if pause <= 0:
                break
            await asyncio.sleep(pause)
            remaining = deadline - time.monotonic()
        raise await asyncio.to_thread(self._startup_timeout)

    def _read_foreground(self, *, fresh: bool = True) -> Optional[str]:
        """Return the pane command, including a failed read (None)."""
        now = time.monotonic()
        if (
            not fresh
            and self._exit_checked_at is not None
            and now - self._exit_checked_at < EXIT_CHECK_INTERVAL_S
        ):
            return self._foreground
        self._foreground = get_backend().get_pane_current_command(
            self.session_name, self.window_name
        )
        self._exit_checked_at = now
        return self._foreground

    def _known_foreground(self, *, fresh: bool = True) -> Optional[str]:
        """A real command name, or None when the read failed or was blank."""
        command = self._read_foreground(fresh=fresh)
        if not isinstance(command, str) or not command.strip():
            return None
        return command

    def _exited_to_shell(self, *, fresh: bool = True) -> bool:
        """True only when a real command name matches the launch shell."""
        if not isinstance(self._shell_baseline, str) or not self._shell_baseline:
            return False
        return self._known_foreground(fresh=fresh) == self._shell_baseline

    def _foreground_is_ready(self) -> bool:
        """OpenCode is in front. No recorded shell means the status read is the signal."""
        if not isinstance(self._shell_baseline, str) or not self._shell_baseline:
            return True
        command = self._known_foreground(fresh=False)
        return command is not None and command != self._shell_baseline

    def _guard_status(self, status: TerminalStatus) -> TerminalStatus:
        # UNKNOWN cannot replace a latched ready status in StatusMonitor, so
        # exit frames need a fresh check too. Only PROCESSING can be throttled.
        if self._initialized and self._exited_to_shell(
            fresh=status is not TerminalStatus.PROCESSING
        ):
            return TerminalStatus.ERROR
        return status

    async def _check_startup(self) -> None:
        output = await asyncio.to_thread(
            get_backend().get_history, self.session_name, self.window_name
        )
        pane = strip_terminal_escapes(output or "")
        # Shell prompt text may be extended by the echoed launch command, and
        # capture-pane may trim trailing blank rows. Remove unchanged leading
        # rows rather than requiring the entire old capture to be a prefix.
        before = self._startup_history.splitlines()
        after = pane.splitlines()
        common = 0
        for old, new in zip(before, after):
            if old.rstrip() != new.rstrip():
                break
            common += 1
        clean = "\n".join(after[common:])
        # A launch shell with no ready frame and no error is an in-progress
        # start, but only for a few polls: herdr may report native IDLE before
        # OpenCode replaces the shell (#1582). A failed foreground read is
        # unknown, so it neither latches takeover nor counts as the shell.
        # Once a real command other than the shell has been seen, a return to
        # the shell is a crash even with no recognised error text (#1018).
        command = await asyncio.to_thread(self._known_foreground)
        if command is not None and self._shell_baseline and command != self._shell_baseline:
            self._opencode_took_over = True
        on_shell = command is not None and command == self._shell_baseline
        failed = self._startup_error(clean) or (
            on_shell and (self._opencode_took_over or self._has_ready_frame(pane))
        )
        if on_shell and not self._opencode_took_over and not failed:
            self._shell_only_polls += 1
            failed = self._shell_only_polls > SHELL_ONLY_GRACE_POLLS
        elif command is not None:
            self._shell_only_polls = 0
        if failed:
            raise ProviderExitedError(
                "OpenCode failed during initialization. Check the executable on PATH, "
                "agent installation, model credentials and configuration. Pane tail: "
                + " | ".join(clean.splitlines()[-8:])
            )

    def _startup_timeout(self) -> TimeoutError:
        """Build the init timeout error.

        This is the path where the wait ended without a ready OpenCode and the
        startup check did not already raise. English bash or zsh text that
        names opencode ("opencode: command not found", "command not found:
        opencode") raises ProviderExitedError instead, as does a launch shell
        that outlasts the short startup grace. When the launch shell baseline
        is unknown, the message says so; when the last known foreground is
        still the launch shell, it says OpenCode never replaced it; otherwise,
        if takeover was never observed, it says the foreground was unknown.
        """
        pane = strip_terminal_escapes(
            get_backend().get_history(self.session_name, self.window_name) or ""
        )
        tail = " | ".join(pane.splitlines()[-8:])
        message = f"OpenCode CLI initialization timed out after {INIT_TIMEOUT_S:g} seconds"
        if not self._opencode_took_over:
            if not isinstance(self._shell_baseline, str) or not self._shell_baseline.strip():
                message += ". Launch shell baseline was unknown"
            elif self._foreground == self._shell_baseline:
                message += ". OpenCode never replaced the shell"
            else:
                message += ". Pane foreground was unknown"
        if tail:
            message += ". Pane tail: " + tail
        return TimeoutError(message)

    @staticmethod
    def _startup_error(output: str) -> bool:
        return bool(
            re.search(
                r"(?im)^\s*(?:ERROR\s*$|Error:|Unrecognized flag:|Unknown (?:argument|option):|"
                r"USAGE\s*$|Usage:\s+opencode)|opencode:\s*command not found|"
                r"not found:\s*opencode",
                output,
            )
        )

    def _build_launch_command(self) -> str:
        """Build the inline-env opencode launch command string."""
        env_pairs = [
            f"OPENCODE_CONFIG={shlex.quote(str(OPENCODE_CONFIG_FILE))}",
            f"OPENCODE_CONFIG_DIR={shlex.quote(str(OPENCODE_CONFIG_DIR))}",
            "OPENCODE_DISABLE_AUTOUPDATE=1",
            "OPENCODE_DISABLE_MOUSE=1",
            "OPENCODE_DISABLE_TERMINAL_TITLE=1",
            "OPENCODE_CLIENT=cao",
            "TERM=xterm-256color",
        ]
        cmd_parts = ["opencode"]
        if self._cli_major == 2:
            # A shared service would inherit another worker's CAO_TERMINAL_ID
            # and configuration. Keep MCP subprocesses local to this worker.
            cmd_parts += ["mini", "--standalone"]
            ui = {
                "mouse": False,
                "mini": {
                    "mono": False,
                    "footer": "show",
                    "turn_summary": "show",
                    "thinking": "hide",
                    "tools": "hide",
                    "shell_output": "hide",
                },
                "keybinds": {"command.palette.show": "ctrl+p", "session.interrupt": "escape"},
            }
            env_pairs.append("OPENCODE_CLI_CONFIG_CONTENT=" + shlex.quote(json.dumps(ui)))
        if self._agent_profile:
            cmd_parts += ["--agent", self._agent_profile]
        if self._model:
            cmd_parts += ["--model", self._model]
        # env vars are shell words; join cmd parts with shlex for proper quoting
        return " ".join(env_pairs) + " " + shlex.join(cmd_parts)

    def get_status(self, output: str) -> TerminalStatus:
        """Detect current TUI state from the StatusMonitor buffer string.

        Priority order:
        1. WAITING_USER_ANSWER — permission dialog heading present, no idle footer after it
        2. PROCESSING — ``esc interrupt`` footer; line-level guard prevents stale-buffer
           false positives (lesson #16)
        3. COMPLETED — last full ``▣…·…·…Ns`` marker present, idle footer after it,
           no later ``▣`` token (would indicate a new incomplete turn)
        4. IDLE — idle footer present, no ``esc interrupt`` anywhere
        5. UNKNOWN — fallback

        Args:
            output: StatusMonitor buffer string for this terminal.

        Returns:
            Current TerminalStatus.
        """
        # Native status (herdr): trust the backend's agent state when available;
        # on herdr the buffer is never fed, so buffer parsing can't leave UNKNOWN.
        # During init, herdr can report IDLE while the launch shell is still in
        # the foreground (#1582). That is not a ready OpenCode frame.
        native = self._resolve_native_status(output)
        status = (
            native if native is not None else self._guard_status(self._get_buffer_status(output))
        )
        if self._idle_on_launch_shell(status):
            return TerminalStatus.UNKNOWN
        return status

    def _idle_on_launch_shell(self, status: TerminalStatus) -> bool:
        if self._initialized:
            return False
        # subset-ok: only idle and completed can look like a ready init frame
        if status not in {TerminalStatus.IDLE, TerminalStatus.COMPLETED}:
            return False
        if not self._shell_baseline:
            return False
        # A failed read is not proof that OpenCode is in front.
        if self._known_foreground() is None:
            return True
        return self._exited_to_shell(fresh=False)

    def _has_ready_frame(self, output: str) -> bool:
        return bool(re.search(self.get_idle_pattern_for_log(), output))

    def _get_buffer_status(self, output: str) -> TerminalStatus:
        # herdr never pushes a buffer (pipe_pane is a no-op there); read live
        # pane content instead of falling through to "no output" on every call.
        output = self._resolve_buffer(output)
        if not output:
            return TerminalStatus.UNKNOWN

        clean = re.sub(ANSI_CODE_PATTERN, "", output)
        if self._cli_major == 2:
            return self._mini_status(strip_terminal_escapes(output))

        # ── 1. WAITING_USER_ANSWER ───────────────────────────────────────────
        perm_matches = list(re.finditer(PERMISSION_PROMPT_PATTERN, clean))
        if perm_matches:
            last_perm_end = perm_matches[-1].end()
            # Permission dialog replaces the normal footer; if idle footer still
            # appears *after* the dialog the user already dismissed it.
            if not re.search(IDLE_FOOTER_PATTERN, clean[last_perm_end:]):
                return TerminalStatus.WAITING_USER_ANSWER

        # ── 2. PROCESSING ───────────────────────────────────────────────────
        # Line-level position guard: during normal processing, ``esc interrupt``
        # and ``ctrl+p commands`` share the same footer line.  In the stale case
        # (alt-screen remnant), ``esc interrupt`` is on an earlier line and the
        # new idle footer appears on a *later* line — that later-line presence
        # means processing has ended.
        lines = clean.split("\n")
        last_esc_line = -1
        for i, line in enumerate(lines):
            if re.search(PROCESSING_FOOTER_PATTERN, line):
                last_esc_line = i

        esc_is_stale = False
        if last_esc_line >= 0:
            later = lines[last_esc_line + 1 :]
            has_idle_later = any(re.search(IDLE_FOOTER_PATTERN, l) for l in later)
            has_completion_later = any(re.search(COMPLETION_MARKER_PATTERN, l) for l in later)
            if not has_idle_later and not has_completion_later:
                return TerminalStatus.PROCESSING
            # Guard fired: esc interrupt is a stale alt-screen remnant.
            esc_is_stale = True

        # ── 3. COMPLETED ─────────────────────────────────────────────────────
        # Requires the last full completion marker (with duration) followed by the
        # idle footer and no subsequent ``▣`` token (which would indicate a new
        # incomplete turn visible in the scrollback).
        completion_matches = list(re.finditer(COMPLETION_MARKER_PATTERN, clean))
        if completion_matches:
            last_end = completion_matches[-1].end()
            after = clean[last_end:]
            if re.search(IDLE_FOOTER_PATTERN, after) and not re.search(r"▣", after):
                return TerminalStatus.COMPLETED

        # ── 4. IDLE ──────────────────────────────────────────────────────────
        # Allow IDLE when either no esc interrupt is present OR it was flagged stale
        # (position guard fired in step 2 above).
        if re.search(IDLE_FOOTER_PATTERN, clean) and (
            not re.search(PROCESSING_FOOTER_PATTERN, clean) or esc_is_stale
        ):
            return TerminalStatus.IDLE

        # ── 5. UNKNOWN (fallback) ─────────────────────────────────────────────
        return TerminalStatus.UNKNOWN

    # ── Screen-based detection (pyte) ────────────────────────────────────────

    supports_screen_detection = True

    def _mini_summary_pattern(self) -> str:
        # Mini writes the turn summary as a plain line, without v1's ▣.
        agent = re.escape(self._agent_profile) if self._agent_profile else r"[^·\n]+"
        return rf"(?m)^\s*{agent}\s+·\s+[^·\n]+\s+·\s+(?:\d+m\s+)?\d+(?:\.\d+)?s\s*$"

    def record_dispatched_message(self, message: str) -> None:
        """Keep the prompt boundary for Mini's otherwise unlabelled response.

        Mini prefixes only the first user line with ›. A blank line inside a
        multiline task therefore cannot safely delimit its echoed prompt.
        """
        self._dispatched_message = message

    def _mini_status(self, clean: str) -> TerminalStatus:
        # Only the most recent footer can describe the current state. Mini
        # keeps completed turns in normal terminal scrollback.
        footers = list(re.finditer(r"(?m)^.*ctrl\+p\s+menu.*$", clean))
        footer = footers[-1] if footers else None
        permissions = list(
            re.finditer(
                r"(?m)^\s*△\s+(?:Permission(?: required)?|Always allow|Reject(?: permission)?)\s*$",
                clean,
            )
        )
        if permissions and (footer is None or permissions[-1].start() > footer.end()):
            return TerminalStatus.WAITING_USER_ANSWER
        forms = list(re.finditer(r"(?m)^\s*◆\s+[^\n]+", clean))
        if forms and (footer is None or forms[-1].start() > footer.end()):
            if re.search(r"\besc dismiss\b", clean[forms[-1].end() :]):
                return TerminalStatus.WAITING_USER_ANSWER
        if footer is None:
            return TerminalStatus.UNKNOWN
        # A growing transcript is not a fresh idle frame until a new footer
        # has been painted after it.
        if clean[footer.end() :].strip():
            return TerminalStatus.UNKNOWN
        if re.search(r"\besc\s+(?:interrupt|stop)\b", footer.group()):
            return TerminalStatus.PROCESSING
        summaries = list(re.finditer(self._mini_summary_pattern(), clean[: footer.start()]))
        if summaries and not re.search(r"(?m)^\s*› ", clean[summaries[-1].end() :]):
            return TerminalStatus.COMPLETED
        return TerminalStatus.IDLE

    def _extract_mini_response(self, clean: str) -> str:
        if not self._dispatched_message:
            # Mini labels only the first user line. Without the dispatched
            # prompt, blank lines cannot distinguish its body from the answer.
            raise ValueError(
                "OpenCode Mini dispatched task is unavailable; cannot validate response"
            )
        summaries = list(re.finditer(self._mini_summary_pattern(), clean))
        if not summaries:
            raise ValueError("No OpenCode Mini completion summary found")
        end = summaries[-1].start()
        previous = summaries[-2].end() if len(summaries) > 1 else 0
        turn = clean[previous:end]
        users = list(re.finditer(r"(?m)^\s*› [^\n]*(?:\n|$)", turn))
        if not users:
            raise ValueError("No user message found before OpenCode Mini summary")
        expected = re.sub(r"\s", "", self._dispatched_message)
        if not expected:
            raise ValueError("Empty OpenCode Mini dispatched task")
        for user in reversed(users):
            start = turn.index("›", user.start()) + 2
            consumed = 0
            for offset, char in enumerate(turn[start:]):
                if char.isspace():
                    continue
                if char != expected[consumed]:
                    break
                consumed += 1
                if consumed == len(expected):
                    tail = turn[start + offset + 1 :]
                    if not re.match(r"[ \t]*\n[ \t]*\n", tail):
                        break  # A prompt prefix is not a validated full echo.
                    response = tail.strip()
                    if response:
                        return response
                    raise ValueError("Empty OpenCode Mini response")
        raise ValueError("OpenCode Mini prompt echo does not match the dispatched task")

    def get_status_from_screen(self, screen_lines: List[str]) -> TerminalStatus:
        """Detect status from a pyte-composited viewport (escape-free rows).

        The pyte screen represents the current terminal viewport without any
        ANSI escape sequences, so the status markers are clean text — no
        buffer-eviction or escape-stripping issues.

        Precedence mirrors ``get_status``:
        1. WAITING_USER_ANSWER — permission dialog heading
        2. PROCESSING — ``esc interrupt`` footer
        3. COMPLETED — completion marker followed by idle footer
        4. IDLE — idle footer present
        5. UNKNOWN — fallback
        """
        return self._guard_status(self._get_screen_status(screen_lines))

    def _get_screen_status(self, screen_lines: List[str]) -> TerminalStatus:
        if self._cli_major == 2:
            return self._mini_status("\n".join(screen_lines))
        rows = [ln.rstrip() for ln in screen_lines if ln.strip()]
        if not rows:
            return TerminalStatus.UNKNOWN

        # Join with newlines so multiline patterns work.
        joined = "\n".join(rows)

        # ── 1. WAITING_USER_ANSWER ───────────────────────────────────────
        if re.search(PERMISSION_PROMPT_PATTERN, joined):
            # Permission dialog replaces the normal footer; if idle footer
            # also appears the user already dismissed it.
            if not re.search(IDLE_FOOTER_PATTERN, joined):
                return TerminalStatus.WAITING_USER_ANSWER

        # ── 2. PROCESSING ───────────────────────────────────────────────
        last_esc_line = -1
        for i, row in enumerate(rows):
            if re.search(PROCESSING_FOOTER_PATTERN, row):
                last_esc_line = i

        esc_is_stale = False
        if last_esc_line >= 0:
            later = rows[last_esc_line + 1 :]
            has_idle_later = any(re.search(IDLE_FOOTER_PATTERN, row) for row in later)
            has_completion_later = any(re.search(COMPLETION_MARKER_PATTERN, row) for row in later)
            if not has_idle_later and not has_completion_later:
                return TerminalStatus.PROCESSING
            esc_is_stale = True

        # ── 3. COMPLETED ────────────────────────────────────────────────
        completion_matches = list(re.finditer(COMPLETION_MARKER_PATTERN, joined))
        if completion_matches:
            last_end = completion_matches[-1].end()
            after = joined[last_end:]
            if re.search(IDLE_FOOTER_PATTERN, after) and not re.search(r"▣", after):
                return TerminalStatus.COMPLETED

        # ── 4. IDLE ─────────────────────────────────────────────────────
        if re.search(IDLE_FOOTER_PATTERN, joined) and (
            not re.search(PROCESSING_FOOTER_PATTERN, joined) or esc_is_stale
        ):
            return TerminalStatus.IDLE

        # ── 5. UNKNOWN (fallback) ───────────────────────────────────────
        return TerminalStatus.UNKNOWN

    @staticmethod
    def _without_sidebar(clean: str) -> str:
        """Cut each row where the answer column ends.

        On a pane over 120 columns OpenCode shows a sidebar there, and CAO opens 220.
        """
        # Below the last ▣ comes the input box, not the answer.
        bar = re.search(INPUT_BAR_PATTERN, clean[clean.rfind("▣") :], re.MULTILINE)
        if not bar:
            return clean
        rows = []
        for row in clean.split("\n"):
            for gap in re.finditer(r" {2,}", row):
                # Four blank columns come before the sidebar, so its gap ends past the bar.
                # Measured as a whole: one emoji can be several characters in two columns.
                # Without control characters, for which wcswidth gives -1.
                drawn = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", row[: gap.end()])
                if wcswidth(drawn) >= len(bar.group()) + 2:
                    row = row[: gap.start()]
                    break
            rows.append(row)
        return "\n".join(rows)

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Extract the agent's response from the TUI scrollback.

        Algorithm:
        1. Strip ANSI codes and the sidebar.
        2. Find the last ``USER_MESSAGE_PATTERN`` (last user turn start).
        3. Find the first full ``COMPLETION_MARKER_PATTERN`` at or after that position.
        4. Extract text between end-of-user-block and start-of-completion-marker.
        5. Strip ``Thinking: …`` preamble lines.
        6. Dedent the 5-space agent indent.
        7. Clean control chars and trailing whitespace.

        Args:
            script_output: Raw terminal output captured from the tmux pane.

        Returns:
            Extracted agent response text.

        Raises:
            ValueError: If no user message or completion marker is found.
        """
        if self._cli_major == 2:
            try:
                return self._extract_mini_response(strip_terminal_escapes(script_output))
            except ValueError as exc:
                # get_output must never publish a Mini transcript as an answer
                # when its prompt/response boundary could not be validated.
                raise OutputExtractionRejected(str(exc)) from exc
        clean = self._without_sidebar(re.sub(ANSI_CODE_PATTERN, "", script_output))

        # Find the last FULL completion marker to anchor the turn boundary.
        all_completions = list(re.finditer(COMPLETION_MARKER_PATTERN, clean))
        if not all_completions:
            raise ValueError("No completion marker found after last user message")

        last_completion = all_completions[-1]

        # Find the last user-message bar (┃  ) that appears BEFORE the completion marker.
        # NOTE: intentionally NOT using the module-level USER_MESSAGE_PATTERN (r"^┃\s{2}") here.
        # TUI lines carry variable leading spaces (e.g. "  ┃  say hello"), so the ^-anchored
        # form only matches when ┃ is the very first character.  The unanchored r"┃\s{2}" finds
        # the bar regardless of indentation.  USER_MESSAGE_PATTERN is correct for whole-line
        # MULTILINE matches; this unanchored variant is correct for substring position-finding.
        # Searching only in the slice before the completion start avoids matching
        # the bottom input-box header (┃  <agent> · <model>) that follows the turn.
        user_matches = list(re.finditer(r"┃\s{2}", clean[: last_completion.start()]))
        if user_matches:
            # Normal path: anchor on the last visible user message bar.
            # Alt-screen redraws each turn in place; earlier turns are not present in the
            # visible frame, so the last ┃  bar is unambiguously the current turn's.
            response_start = user_matches[-1].end()  # after the ┃  bar
        else:
            # Fallback: user message has scrolled off the top of the 41-line TUI viewport
            # (history_size ≈ 2; alt-screen rendering does not accumulate scrollback).
            # Find the first 5-space-indented agent line as the left boundary instead.
            first_indent = re.search(r"^     \S", clean[: last_completion.start()], re.MULTILINE)
            if not first_indent:
                raise ValueError("No user message found in OpenCode output")
            response_start = first_indent.start()

        response_end = last_completion.start()  # before the ▣ completion marker

        raw_response = clean[response_start:response_end]

        # Skip user-message lines (those still using ┃ indent) to find agent block.
        # When the fallback path was taken there are no ┃ lines; the loop only strips
        # leading blank lines in that case.
        response_lines = raw_response.split("\n")
        agent_lines = []
        past_user_block = False
        for line in response_lines:
            if re.match(r"^\s*┃", line):
                # Still inside the user message block
                past_user_block = False
                continue
            if not past_user_block and not line.strip():
                # Blank line between user block and agent block
                continue
            past_user_block = True
            agent_lines.append(line)

        # Strip Thinking: preamble — remove lines starting with "Thinking:"
        # until the first non-Thinking non-blank line
        stripped_lines = []
        in_thinking = False
        for line in agent_lines:
            if re.match(r"^\s*Thinking:", line):
                in_thinking = True
                continue
            if in_thinking and not line.strip():
                # Blank line after thinking block — skip it
                continue
            in_thinking = False
            stripped_lines.append(line)

        # Dedent 5-space agent indent
        dedented = []
        for line in stripped_lines:
            if line.startswith("     "):
                dedented.append(line[5:])
            else:
                dedented.append(line)

        # Clean control chars (keeping tab and newline) and trailing whitespace
        result = "\n".join(dedented).strip()
        result = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", result)
        result = re.sub(r"[ \t]+$", "", result, flags=re.MULTILINE)

        if not result:
            raise ValueError("Empty OpenCode response — no content found after extraction")

        return result

    # Composer reader (#1747). Real captures: fixtures/COMPOSER_FIXTURES.md.
    _TUI_COMPOSER_RAIL_RE = re.compile(r"^(\s*)╹▀+$")
    # 1.19.6 renders an ellipsis; the 1.14.19 splash (opencode_cli_idle_splash.txt) three dots.
    _TUI_COMPOSER_PLACEHOLDER_RE = re.compile(r'^Ask anything(?:…|\.\.\.) ".*"$')
    _MINI_COMPOSER_PLACEHOLDER_RE = re.compile(r"^Ask anything, / for commands, @ for context…$")
    _PASTE_TOKEN_RE = re.compile(r"\[Pasted ~(\d+) lines?\]")

    def extract_current_composer(self, rendered_pane: str) -> Optional[str]:
        """Return the text sitting unsubmitted in OpenCode's input box (#1747).

        Returns "" for an empty box and None when no box is on screen or its
        content cannot be known. OpenCode shows its placeholder hint only until
        the first prompt, so a box with the hint and no prompt above it returns
        ``ComposerBeforeFirstPrompt``, which also equals "". Transcript
        echoes of earlier prompts are never read: v1 shows them above the box,
        and Mini prefixes them with ``›`` instead of the composer's ``┃``.

        OpenCode v1 collapses a long or multi-line paste into a
        ``[Pasted ~N lines]`` token, so the box does not show the text. A box
        holding just that token returns ``ComposerPasteToken``: None would read
        as "box unknown", and the first-task path then pastes the task again.
        """
        rows = [row.rstrip() for row in rendered_pane.rstrip().splitlines()]
        if self._cli_major == 2:
            return self._extract_mini_composer(rows)
        return self._extract_tui_composer(rows)

    def _extract_tui_composer(self, rows: List[str]) -> Optional[str]:
        """v1 box: a ``┃`` left rail closed by a ``╹▀▀▀`` bottom rail.

        Inside: a padding row, the draft, a padding row, then the agent and
        model row. A sidebar can share those rows to the right of the box, so
        each row is cut at the width of the bottom rail.
        """
        bottom = next(
            (i for i in range(len(rows) - 1, -1, -1) if self._TUI_COMPOSER_RAIL_RE.match(rows[i])),
            None,
        )
        if bottom is None:
            return None
        rail = self._TUI_COMPOSER_RAIL_RE.match(rows[bottom])
        assert rail is not None
        indent, right = len(rail.group(1)), len(rows[bottom])
        body: List[str] = []
        index = bottom - 1
        while index >= 0 and rows[index][indent : indent + 1] == "┃":
            body.append(rows[index][indent + 1 : right].rstrip())
            index -= 1
        body.reverse()
        if len(body) < 4 or body[0].strip() or body[-2].strip():
            return None
        text = "\n".join(row[2:] for row in body[1:-2]).strip()
        token = self._PASTE_TOKEN_RE.fullmatch(text)
        if token:
            return ComposerPasteToken(text, int(token.group(1)), "lines")
        if self._TUI_COMPOSER_PLACEHOLDER_RE.match(text):
            # A submitted prompt has the same left rail as the box.
            prompted = any("┃" in row for row in rows[: index + 1])
            return "" if prompted else ComposerBeforeFirstPrompt()
        return text

    def _extract_mini_composer(self, rows: List[str]) -> Optional[str]:
        """Mini: the ``┃`` rows right above the footer (``… · ctrl+p menu``)."""
        if not rows or "ctrl+p" not in rows[-1]:
            return None
        end = len(rows) - 1
        while end > 0 and not rows[end - 1]:
            end -= 1
        start = end
        while start > 0 and (rows[start - 1] == "┃" or rows[start - 1].startswith("┃ ")):
            start -= 1
        if start == end:
            return None
        text = "\n".join(row[2:] for row in rows[start:end]).strip()
        if self._MINI_COMPOSER_PLACEHOLDER_RE.match(text):
            prompted = any(row.lstrip().startswith("› ") for row in rows[:start])
            return "" if prompted else ComposerBeforeFirstPrompt()
        return text

    def get_idle_pattern_for_log(self) -> str:
        """Return pattern matching the idle footer in log file output."""
        return r"ctrl\+p\s+menu" if self._cli_major == 2 else IDLE_FOOTER_PATTERN

    def exit_cli(self) -> str:
        """Return the command to exit the OpenCode TUI."""
        return "/exit"

    def cleanup(self) -> None:
        """Clean up OpenCode provider state."""
        self._initialized = False
        self._shell_baseline = None
        self._opencode_took_over = False
        self._shell_only_polls = 0
        self._foreground = None
        self._exit_checked_at = None
        self._dispatched_message = None
