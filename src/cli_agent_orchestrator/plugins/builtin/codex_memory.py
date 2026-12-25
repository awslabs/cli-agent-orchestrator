"""Codex CLI memory-injection plugin (built-in).

On ``post_create_terminal`` for a ``codex`` provider, writes the CAO memory
context block into ``<cwd>/AGENTS.md``, replacing any prior block delimited by
the cao-memory markers. Codex CLI reads ``AGENTS.md`` from the working
directory as project instructions, so the injected block is picked up
automatically on startup.

``AGENTS.md`` is a user-authored, repo-root file (the "README for agents"), so
this plugin owns only the delimited section and preserves all surrounding
hand-written content — the same replace-in-place approach as the Claude Code
plugin, *not* the whole-file ownership used for Kiro steering files.

Observer-only: the plugin runs *after* the terminal is created, so any
failure is logged and the terminal continues without memory context
rather than crashing ``cao-server``.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from cli_agent_orchestrator.plugins import PostCreateTerminalEvent, hook
from cli_agent_orchestrator.plugins.base import CaoPlugin
from cli_agent_orchestrator.services.memory_injection import (
    empty_memory_block,
    memory_blocks_have_same_body,
    stamp_memory_block,
    uniquely_delimited_block,
)
from cli_agent_orchestrator.utils.atomic_file import (
    locked_atomic_rewrite,
    locked_atomic_rewrite_or_delete,
)
from cli_agent_orchestrator.utils.execution_host import runs_terminals_elsewhere

if TYPE_CHECKING:
    from cli_agent_orchestrator.backends.base import TerminalBackend
    from cli_agent_orchestrator.services.memory_service import MemoryService as _MemoryService

logger = logging.getLogger(__name__)

# Delimited section so repeated runs overwrite the same block rather than
# appending forever. Readers of AGENTS.md can also treat the delimiters as
# a well-known injection boundary.
BEGIN_MARKER = "<!-- cao-memory:begin -->"
END_MARKER = "<!-- cao-memory:end -->"
AGENTS_FILENAME = "AGENTS.md"


def get_backend() -> "TerminalBackend":
    """Resolve the backend only on the server-side handler path."""
    from cli_agent_orchestrator.backends.registry import get_backend as _get_backend

    return _get_backend()


def remote_memory_url() -> str | None:
    """Resolve the memory gateway only on the server-side handler path."""
    from cli_agent_orchestrator.services.memory_gateway import (
        remote_memory_url as _remote_memory_url,
    )

    return _remote_memory_url()


def memory_context_for_terminal(terminal_id: str, task_description: str = "") -> str:
    """Delegate to the memory gateway without importing it during discovery."""
    from cli_agent_orchestrator.services.memory_gateway import (
        memory_context_for_terminal as _memory_context_for_terminal,
    )

    return _memory_context_for_terminal(terminal_id, task_description)


def MemoryService() -> "_MemoryService":
    """Construct the local service without importing it during discovery."""
    from cli_agent_orchestrator.services.memory_service import MemoryService as _MemoryService

    return _MemoryService()


def memory_is_enabled() -> bool:
    """Resolve the operator's memory switch only on the handler path."""
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    return is_memory_enabled()


def memory_injection_clear_on_empty_enabled() -> bool:
    """Resolve the default-on stale-block fix only on the handler path."""
    from cli_agent_orchestrator.services.settings_service import (
        is_memory_injection_clear_on_empty_enabled,
    )

    return is_memory_injection_clear_on_empty_enabled()


def memory_injection_write_project_files_enabled() -> bool:
    """Resolve the opt-in project-file writer only on the handler path."""
    from cli_agent_orchestrator.services.settings_service import (
        is_memory_injection_write_project_files_enabled,
    )

    return is_memory_injection_write_project_files_enabled()


def get_terminal_metadata(terminal_id: str):
    """Lazy indirection onto ``clients.database.get_terminal_metadata``.

    Deliberately a wrapper rather than a module-level import. These plugins are
    discovered through the ``cao.plugins`` entry points, and that discovery also
    runs in the AGENT's MCP process (``register_mcp_server_surfaces`` is called at
    MCP server import). A module-level import therefore ran ``clients.database``'s
    import-time ``_ensure_db_dir()`` -> ``DB_DIR.mkdir()`` inside every agent
    process: a filesystem side effect on agent startup that also fails outright
    wherever the data dir is unreadable. This handler only ever fires
    server-side, so resolving the symbol on call costs nothing.
    """
    from cli_agent_orchestrator.clients.database import (
        get_terminal_metadata as _get_terminal_metadata,
    )

    return _get_terminal_metadata(terminal_id)


class CodexMemoryPlugin(CaoPlugin):
    """Inject CAO memory into the per-project AGENTS.md on terminal creation."""

    async def setup(self) -> None:
        """Nothing to configure; plugin is stateless."""

    async def teardown(self) -> None:
        """Nothing to close; plugin holds no resources."""

    @hook("post_create_terminal")
    async def on_post_create_terminal(self, event: PostCreateTerminalEvent) -> None:
        """Write the <cao-memory> block into <cwd>/AGENTS.md."""
        if event.frozen_memory_only:
            return

        if event.provider != "codex":
            return
        if runs_terminals_elsewhere():
            # The remote backend (#745): the pane and its working directory are
            # on a runner, not on this machine, so the file this plugin writes
            # would land in the server's filesystem (or nowhere). Skipped; the
            # memory context still reaches the agent through its first input.
            logger.debug("codex_memory: %s runs on a runner; not writing here", event.terminal_id)
            return

        if not memory_is_enabled():
            return

        try:
            working_directory = self._resolve_working_directory(event)
        except Exception as exc:
            logger.warning(
                "codex_memory: could not resolve working dir for %s: %s",
                event.terminal_id,
                exc,
            )
            return

        if not working_directory:
            logger.debug(
                "codex_memory: no working directory for %s; skipping",
                event.terminal_id,
            )
            return

        from cli_agent_orchestrator.services.settings_service import (
            get_memory_injection_v2_settings,
        )

        if (
            not memory_injection_write_project_files_enabled()
            or get_memory_injection_v2_settings()["mode"] == "v2"
        ):
            await self._remove_project_file_memory(working_directory)
            return

        try:
            if remote_memory_url():
                context_block = await asyncio.to_thread(
                    memory_context_for_terminal,
                    event.terminal_id,
                )
            else:
                context_block = MemoryService().get_memory_context_for_terminal(event.terminal_id)
        except Exception as exc:
            logger.warning(
                "codex_memory: memory fetch failed for %s: %s",
                event.terminal_id,
                exc,
            )
            return

        if context_block:
            context_block = stamp_memory_block(context_block)
        elif memory_injection_clear_on_empty_enabled():
            clear_existing = True
        else:
            logger.debug(
                "codex_memory: no memory context for %s; skipping write",
                event.terminal_id,
            )
            return
        if context_block:
            clear_existing = False

        try:
            target = self._validated_target_path(working_directory)
        except ValueError as exc:
            logger.warning(
                "codex_memory: path validation rejected %s: %s",
                working_directory,
                exc,
            )
            return

        try:
            try:
                existing = await asyncio.to_thread(target.read_text, encoding="utf-8")
            except FileNotFoundError:
                existing = ""
            existing_block = uniquely_delimited_block(existing, BEGIN_MARKER, END_MARKER)
            if clear_existing:
                if existing_block is None:
                    return
                context_block = empty_memory_block()
            if existing_block is not None and memory_blocks_have_same_body(
                existing_block, context_block
            ):
                return
            # locked_atomic_rewrite polls with time.sleep up to the lock
            # timeout; run it off the event loop so a contended lock cannot
            # stall cao-server for other terminals.
            await asyncio.to_thread(self._write_block, target, context_block)
        except Exception as exc:
            logger.warning(
                "codex_memory: write failed for %s: %s",
                target,
                exc,
            )

    async def _remove_project_file_memory(self, working_directory: str) -> None:
        """Remove CAO's old block without fetching memory or changing user text."""
        try:
            target = self._validated_target_path(working_directory)
            await asyncio.to_thread(self._remove_existing_block, target)
        except ValueError as exc:
            logger.warning(
                "codex_memory: path validation rejected %s: %s",
                working_directory,
                exc,
            )
        except Exception as exc:
            logger.warning("codex_memory: cleanup failed for %s: %s", working_directory, exc)

    # ------------------------------------------------------------------
    # helpers

    def _resolve_working_directory(self, event: PostCreateTerminalEvent) -> str | None:
        """Look up the pane's working directory for the terminal via backend."""

        metadata = get_terminal_metadata(event.terminal_id)
        if metadata is None:
            return None

        session_name = metadata.get("tmux_session") or event.session_id
        window_name = metadata.get("tmux_window")
        if not session_name or not window_name:
            return None

        return get_backend().get_pane_working_directory(session_name, window_name)

    def _validated_target_path(self, working_directory: str) -> Path:
        """Return <cwd>/AGENTS.md, rejecting paths that escape the cwd.

        Uses realpath for both the base and the final target so symlink
        trickery (including a symlinked AGENTS.md itself) cannot redirect the
        write outside the working directory.
        """

        if "\x00" in working_directory:
            raise ValueError("working directory contains null bytes")

        # resolve(strict=True) raises OSError (e.g. FileNotFoundError) for an
        # ephemeral/missing cwd. Surface it as ValueError so the caller's
        # single ``except ValueError`` reliably catches every validation
        # failure and honours the plugin's log-and-skip contract.
        try:
            base = Path(working_directory).resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"working directory {working_directory!r} is not resolvable: {exc}")
        target = (base / AGENTS_FILENAME).resolve()
        # relative_to() correctly handles the root-path case (base == "/"),
        # which a string startswith(base + separator) check mishandles ("//").
        try:
            target.relative_to(base)
        except ValueError:
            raise ValueError(f"target {target} escapes working directory {base}")
        return target

    def _write_block(self, target: Path, context_block: str) -> None:
        """Write or replace the delimited memory section in AGENTS.md.

        AGENTS.md is user-authored, so an interrupted write must never
        truncate it, and concurrent writers (multiple terminals, or the CLI
        and cao-server touching the same working directory) must never lose
        each other's memory block. ``locked_atomic_rewrite`` holds an
        inter-process lock for the whole read-strip-append-replace cycle so
        ``compute_new_content`` always sees the latest published content.
        """

        def compute_new_content(existing: str) -> str:
            stripped = self._strip_existing_block(existing)
            separator = "" if not stripped or stripped.endswith("\n") else "\n"
            return f"{stripped}{separator}{BEGIN_MARKER}\n{context_block}\n{END_MARKER}\n"

        locked_atomic_rewrite(target, compute_new_content)

    @staticmethod
    def _remove_existing_block(target: Path) -> None:
        locked_atomic_rewrite_or_delete(
            target,
            CodexMemoryPlugin._strip_existing_block_for_cleanup,
            lambda content: not content.strip(),
        )

    @staticmethod
    def _strip_existing_block(content: str) -> str:
        """Remove any prior cao-memory block so we replace rather than append.

        Each BEGIN is paired with the END that follows it. A stray BEGIN with
        no following END (or with another BEGIN before its END) is treated as
        corruption: only the marker token is removed, never the user content
        around it. This stops a stale unclosed BEGIN from later pairing with an
        unrelated block's END and deleting everything in between.
        """

        while True:
            begin = content.find(BEGIN_MARKER)
            if begin == -1:
                break
            end = content.find(END_MARKER, begin + len(BEGIN_MARKER))
            next_begin = content.find(BEGIN_MARKER, begin + len(BEGIN_MARKER))
            if end == -1 or (next_begin != -1 and next_begin < end):
                # Stray/unclosed BEGIN: drop only the marker, keep all content.
                content = content[:begin] + content[begin + len(BEGIN_MARKER) :]
                continue
            before = content[:begin].rstrip("\n")
            after = content[end + len(END_MARKER) :].lstrip("\n")
            if before and after:
                content = f"{before}\n{after}"
            else:
                content = before or after

        return content

    @staticmethod
    def _strip_existing_block_for_cleanup(content: str) -> str:
        """Remove managed blocks while restoring CAO's single separator."""
        while True:
            begin = content.find(BEGIN_MARKER)
            if begin == -1:
                break
            end = content.find(END_MARKER, begin + len(BEGIN_MARKER))
            next_begin = content.find(BEGIN_MARKER, begin + len(BEGIN_MARKER))
            if end == -1 or (next_begin != -1 and next_begin < end):
                content = content[:begin] + content[begin + len(BEGIN_MARKER) :]
                continue
            before = content[:begin]
            after = content[end + len(END_MARKER) :]
            if before.endswith("\n") and after.startswith("\n"):
                after = after[1:]
            content = before + after

        return content
