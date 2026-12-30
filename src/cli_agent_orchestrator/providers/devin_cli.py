"""Devin CLI provider implementation."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import tempfile
from pathlib import Path
from typing import Optional

from cli_agent_orchestrator.agent_plugins.mcp_delivery import with_plugin_mcp as _with_plugin_mcp
from cli_agent_orchestrator.constants import SECURITY_PROMPT
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import BaseProvider
from cli_agent_orchestrator.utils import agent_profiles
from cli_agent_orchestrator.utils.atomic_file import (
    locked_atomic_rewrite,
    locked_atomic_rewrite_or_delete,
    locked_atomic_write,
)
from cli_agent_orchestrator.utils.mcp_resolution import resolve_mcp_server_config
from cli_agent_orchestrator.utils.terminal import wait_for_shell, wait_until_status

logger = logging.getLogger(__name__)

ANSI_CODE_PATTERN = r"\x1b\[[0-?]*[ -/]*[@-~]"
OSC_PATTERN = r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
CONTROL_CHARS_PATTERN = r"[\x00-\x08\x0b-\x1f\x7f]"

# Devin TUI layout:
#   > user message        <- user input prefix
#   Response text         <- agent reply
#   ────────────────────  <- horizontal rule (U+2500–U+257F)
#   #                     <- input prompt (fixed chrome — NEVER disappears)
#   ────────────────────  <- horizontal rule
#   Mode: ... Model: ...  <- status bar

STATUS_BAR_PATTERN = r"Mode:.*Model:"
# Extraction terminator: the status bar is its own row — an unanchored search
# would also match response prose like "the status line says Mode: chat
# Model: x" and truncate the reply there.
STATUS_BAR_LINE_PATTERN = r"^\s*Mode:.*Model:"

# Horizontal rule: one or more chars in Unicode box-drawing range U+2500–U+257F
HORIZONTAL_RULE_PATTERN = r"^[\u2500-\u257f]{3,}"

# User input lines are prefixed with "> " (with content after the space).
USER_INPUT_PATTERN = r"^>\s+\S"

# Devin shows a "#" prompt when idle and waiting for input
IDLE_PROMPT_PATTERN = r"^[\s]*#[\s]*$"

# Sentinel marking "no prior entry under this name" in _mcp_owned_servers.
_PRIOR_ABSENT = object()

# Processing state indicators (take priority over the fixed `#` prompt)
PROCESSING_PATTERNS = [
    r"Running tools",
    r"esc to interrupt",
    r"Running:",
    r"Executing:",
    r"Reading file",
    r"Writing to",
    r"Editing file",
]

# Explicit error indicators from Devin CLI or the underlying runtime.
# These are matched only when the TUI prompt is not visible, to avoid
# treating an agent response that mentions an error as a failure.
ERROR_PATTERNS = [
    r"^Error:",
    r"^Traceback \(most recent call last\):",
    r"^panic:",
    r"^(?:\s*)?(?:Devin CLI )?(?:authentication|login|credentials?|auth).{0,20}(?:failed|invalid|error|denied)",
    r"Devin CLI (?:crashed|exited|failed|error)",
]


class DevinCliProvider(BaseProvider):
    """Provider for Devin CLI (https://cli.devin.ai/)."""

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
        skill_prompt: Optional[str] = None,
        model: Optional[str] = None,
    ):
        """Initialize provider with terminal context."""
        super().__init__(terminal_id, session_name, window_name, allowed_tools, skill_prompt)
        self._initialized = False
        self._agent_profile = agent_profile
        # Explicit per-call override for profile.model, see _build_command.
        self._model = model
        self._temp_prompt_file: Optional[str] = None
        self._mcp_config_path: Optional[Path] = None
        # name -> (entry we wrote, entry that was there before — _PRIOR_ABSENT
        # when the name did not exist). Ownership cannot be inferred from the
        # name alone on a shared file, so both halves are recorded.
        self._mcp_owned_servers: dict = {}
        self._mcp_file_preexisted: bool = False
        self._cached_profile: Optional[AgentProfile] = None

    def _load_profile(self) -> Optional[AgentProfile]:
        """Load and cache the agent profile, logging failures clearly.

        The profile is needed by both ``_build_command()`` (path maps,
        prompt/config) and ``initialize()`` (init timeout), so it is cached
        after the first successful load.
        """
        if self._agent_profile is None:
            return None
        if self._cached_profile is not None:
            return self._cached_profile

        try:
            # Reserved ephemeral names live only in the integrity-checked live
            # store; ``load_agent_profile`` reads the installed stores and
            # would reject them. Plugin MCP augmentation applies to installed
            # profiles only — an ephemeral profile is self-contained (same
            # routing as claude_code/codex).
            profile, source = agent_profiles.load_launch_profile(self._agent_profile)
            if source == agent_profiles.ProfileSource.EPHEMERAL:
                self._cached_profile = profile
            else:
                self._cached_profile = _with_plugin_mcp(profile, "devin_cli")
        except Exception as e:
            logger.warning(
                "Failed to load agent profile '%s': %s",
                self._agent_profile,
                e,
            )
            raise RuntimeError(f"Failed to load agent profile '{self._agent_profile}': {e}") from e
        return self._cached_profile

    @property
    def paste_enter_count(self) -> int:
        """Devin CLI needs a single Enter after pasted input."""
        return 1

    @property
    def use_paste_buffer(self) -> bool:
        """Devin CLI doesn't support paste-buffer - use send-keys instead."""
        return False

    @staticmethod
    def _clean(output: str) -> str:
        cleaned = (output or "").replace("\r\n", "\n").replace("\r", "\n")
        # Cursor-positioning sequences mark row boundaries: pipe-pane output
        # is a raw terminal stream, so `────\x1b[4;1H#` would glue the rule
        # and the prompt onto one line once the sequence is stripped, and the
        # standalone-prompt detector would never fire. Map each absolute
        # cursor move to a newline before the strip — an approximation of the
        # rendered screen, but row-faithful for the redraw-style output Devin
        # emits.
        cleaned = re.sub(r"\x1b\[\d+;\d+[Hf]", "\n", cleaned)
        # Remove ANSI codes and OSC sequences
        cleaned = re.sub(ANSI_CODE_PATTERN, "", cleaned)
        cleaned = re.sub(OSC_PATTERN, "", cleaned)
        cleaned = re.sub(CONTROL_CHARS_PATTERN, "", cleaned)
        return cleaned

    def _cleanup_temp_files(self) -> None:
        """Clean up any existing temporary files before creating new ones."""
        for attr in ("_temp_prompt_file",):
            path = getattr(self, attr)
            if path:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError as e:
                    logger.warning("Failed to delete temp file %s: %s", path, e)
                    # Keep the path recorded so a later cleanup can retry.
                    continue
                setattr(self, attr, None)

    def _build_security_constraint(self) -> str:
        """Build security constraint prompt for allowed tools."""
        if self._allowed_tools is None:
            return ""
        tools_list = ", ".join(self._allowed_tools)
        return (
            f"{SECURITY_PROMPT}\n"
            f"## ALLOWED TOOLS\n"
            f"You are restricted to only use the following tools: {tools_list}\n"
        )

    def _write_temp_file(self, content: str, prefix: str, suffix: str) -> str:
        """Write ``content`` to a securely created temporary file and return its path."""
        fd: Optional[int] = None
        path: Optional[str] = None
        try:
            fd, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                fd = None
                f.write(content)
            # mkstemp creates the file with a restrictive mode on POSIX, but
            # enforce 0o600 explicitly for portability (including Windows).
            os.chmod(path, 0o600)
            return path
        except Exception:
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise
        finally:
            if fd is not None:
                os.close(fd)

    def _write_prompt_file(self, content: str) -> None:
        """Write prompt content to a temporary file and store the path."""
        self._temp_prompt_file = self._write_temp_file(
            content,
            prefix="cao_devin_prompt_",
            suffix=".md",
        )

    def _terminal_workdir(self) -> Path:
        """The directory Devin launches in — where it discovers ``.devin/`` config."""
        try:
            from cli_agent_orchestrator.clients import database as _db

            metadata = _db.get_terminal_metadata(self.terminal_id) or {}
            workdir = metadata.get("working_directory")
            if workdir:
                return Path(workdir)
        except Exception as exc:
            logger.debug("Could not resolve working directory for %s: %s", self.terminal_id, exc)
        return Path.cwd()

    def _deliver_mcp_servers(self, mcp_servers: dict) -> None:
        """Write profile/plugin MCP servers to ``.devin/mcp_config.local.json``.

        Since Devin CLI v3000.3, MCP servers are discovered only from the
        dedicated ``mcp_config`` files (user ``~/.config/devin/mcp_config.json``,
        project ``.devin/mcp_config.json``, local ``.devin/mcp_config.local.json``);
        ``--config`` overrides the main settings file and ignores ``mcpServers``
        there (verified against 3000.11.3). The local project file is the
        supported per-workspace delivery path — it is gitignored by convention
        and outranks the other two scopes.

        ``CAO_TERMINAL_ID`` is emitted as a ``${env:...}`` reference, which Devin
        expands from the spawned server's environment — the pane environment
        carries the real value, so one shared file still stamps each terminal's
        own identity into its own servers.
        """
        config_path = self._terminal_workdir() / ".devin" / "mcp_config.local.json"

        # The file is shared by every terminal launching in this working
        # directory, so the read-merge-write must be serialized across
        # processes: two concurrent launches that both read the same base
        # would otherwise drop each other's servers on the second write.
        # ``locked_atomic_rewrite`` holds an inter-process flock for the whole
        # cycle and publishes through a unique temp file.
        captured: dict = {}

        def compute(existing_text: str) -> str:
            if existing_text == "":
                base: dict = {}
                captured["preexisted"] = False
            else:
                # Fail closed (#737): an unreadable or corrupt existing file
                # must stop the launch, never be treated as absent — rewriting
                # it as empty would destroy the operator's other entries. The
                # raise escapes before the publish, so the file is untouched.
                captured["preexisted"] = True
                try:
                    loaded = json.loads(existing_text)
                except json.JSONDecodeError as e:
                    raise ValueError(
                        f"Refusing to rewrite unreadable MCP config {config_path}: {e}. "
                        "Fix or remove the file and launch again."
                    ) from e
                if not isinstance(loaded, dict):
                    raise ValueError(
                        f"Refusing to rewrite MCP config {config_path}: top level is not "
                        "a JSON object. Fix or remove the file and launch again."
                    )
                base = loaded

            existing = base.get("mcpServers")
            captured["prior"] = dict(existing) if isinstance(existing, dict) else {}
            self._merge_mcp_servers(base, mcp_servers)
            captured["delivered"] = base["mcpServers"]
            return json.dumps(base, indent=2) + "\n"

        locked_atomic_rewrite(config_path, compute, mode=0o600)
        self._mcp_config_path = config_path
        self._mcp_file_preexisted = captured["preexisted"]
        delivered = captured["delivered"]
        prior_servers = captured["prior"]
        for name in mcp_servers:
            if name in delivered:
                self._mcp_owned_servers[name] = (
                    delivered[name],
                    prior_servers.get(name, _PRIOR_ABSENT),
                )
        self._write_mcp_ownership_sidecar()

    def _mcp_sidecar_path(self) -> Path:
        """Per-terminal ownership record next to the shared MCP config.

        Keyed by terminal id, so concurrent terminals never write the same
        sidecar — the cross-process lock on the config file is not needed
        for it.
        """
        workdir = self._terminal_workdir()
        return workdir / ".devin" / f"mcp_config.local.cao-{self.terminal_id}.json"

    def _write_mcp_ownership_sidecar(self) -> None:
        """Persist delivery ownership so post-restart cleanup can reconstruct it.

        Provider instances are in-memory only; after a cao-server restart the
        record of which entries this terminal wrote (and what it overwrote)
        would be gone, leaking the entries on terminal deletion. The sidecar
        is the restart-safe copy of that state.
        """
        if self._mcp_config_path is None:
            return
        sidecar = self._mcp_sidecar_path()
        owned: dict = {}
        for name, (written, prior) in self._mcp_owned_servers.items():
            record: dict = {"written": written}
            if prior is not _PRIOR_ABSENT:
                record["prior"] = prior
            owned[name] = record
        doc = {"file_preexisted": self._mcp_file_preexisted, "owned": owned}
        # The sidecar carries complete written/prior entries, which can hold
        # env secrets and OAuth credentials — it must be private from the
        # moment it exists (mkstemp inside locked_atomic_write creates the
        # temp at 0600, so there is no readable-before-chmod window), and a
        # failed write must fail the launch rather than silently delivering a
        # restart-unsafe terminal.
        locked_atomic_write(sidecar, json.dumps(doc, indent=2) + "\n", mode=0o600)

    def _restore_mcp_ownership_from_sidecar(self) -> None:
        """Repopulate in-memory MCP ownership from the sidecar, if one exists.

        No-op when this instance already holds ownership state (the normal
        in-session path) or when no sidecar exists (this terminal never
        delivered MCP servers).
        """
        if self._mcp_config_path is not None and self._mcp_owned_servers:
            return
        sidecar = self._mcp_sidecar_path()
        try:
            doc = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(doc, dict) or not isinstance(doc.get("owned"), dict):
            return
        restored: dict = {}
        for name, record in doc["owned"].items():
            if not isinstance(record, dict) or "written" not in record:
                continue
            prior = record["prior"] if "prior" in record else _PRIOR_ABSENT
            restored[name] = (record["written"], prior)
        if not restored:
            return
        self._mcp_owned_servers = restored
        self._mcp_file_preexisted = bool(doc.get("file_preexisted"))
        self._mcp_config_path = self._terminal_workdir() / ".devin" / "mcp_config.local.json"

    @staticmethod
    def _is_cao_owned_entry(entry: object) -> bool:
        """Whether an MCP entry was written by CAO (it carries our env marker)."""
        return isinstance(entry, dict) and "CAO_TERMINAL_ID" in (entry.get("env") or {})

    def _has_live_siblings(self, workdir: Path) -> bool:
        """Whether another live CAO terminal launches in ``workdir``.

        A sibling's MCP entries in the shared file can be byte-identical to
        ours, so the file must be left alone while one is alive — entry values
        carry no per-terminal identity by which to split ownership.
        """
        try:
            from cli_agent_orchestrator.clients import database as _db

            terminals = _db.list_all_terminals()
        except Exception as exc:
            # Fail closed: a lookup that cannot prove the absence of siblings
            # must not let cleanup treat live siblings' sidecars as orphaned —
            # that would remove entries still being served and destroy the
            # ownership records needed to restore overwritten operator entries.
            logger.warning(
                "Could not list terminals for %s, assuming siblings exist: %s",
                self.terminal_id,
                exc,
            )
            return True
        target = str(workdir)
        # Rows are keyed by ``id`` (the TerminalModel primary key), not
        # ``terminal_id`` — list_all_terminals() has no ``terminal_id`` key, so
        # reading it would make every row a non-self match, including this
        # terminal's own still-present row during cleanup_provider().
        return any(
            isinstance(t, dict)
            and t.get("id") != self.terminal_id
            and t.get("working_directory") == target
            # Only a Devin sibling is served by ``.devin/mcp_config.local.json``
            # — other providers never read it, so their rows must not defer the
            # cleanup of entries that exist solely for Devin terminals.
            and t.get("provider") == "devin_cli"
            for t in terminals
        )

    def _cleanup_mcp_config(self) -> bool | None:
        """Restore the delivered MCP config to what it was before this terminal.

        Removes entries this terminal created and restores entries it
        overwrote — an operator-authored server under a name we reused must
        come back, not vanish with our cleanup. An entry someone else rewrote
        since delivery is left alone: it is no longer ours to restore. While
        another live terminal shares the working directory the file is left
        untouched entirely, because its entries may be serving the sibling.
        """
        # A reconstructed post-restart instance carries no in-memory state;
        # the ownership sidecar written at delivery is its restart-safe copy.
        self._restore_mcp_ownership_from_sidecar()
        # The config path is deterministic per working directory — derive it
        # even when this terminal never delivered MCP servers. A terminal with
        # no servers of its own can still be the last Devin terminal standing
        # in the workdir, and then it is the only one left to reconcile the
        # orphaned ownership of terminals that deferred their cleanup to it.
        config_path = self._mcp_config_path or (
            self._terminal_workdir() / ".devin" / "mcp_config.local.json"
        )
        owned = self._mcp_owned_servers
        file_preexisted = self._mcp_file_preexisted
        delivered = bool(owned)
        self._mcp_config_path = None
        self._mcp_owned_servers = {}
        try:
            mutated = False
            sibling_blocked = False
            orphan_sidecars: list = []
            # Whether CAO created the file at all. Each terminal records
            # pre-existence at its own delivery, but the file's lifetime is
            # decided by its FIRST writer: a later terminal always finds it
            # already there. Reconciliation therefore propagates the flag —
            # any consumed sidecar with preexisted=False proves CAO ancestry.
            # A terminal that never delivered has no evidence of its own; the
            # default stays conservative (do not delete) in that case.
            cao_born = delivered and not file_preexisted

            def compute(existing_text: str) -> str:
                nonlocal mutated, sibling_blocked, cao_born
                try:
                    data = json.loads(existing_text)
                except json.JSONDecodeError:
                    return existing_text
                servers = data.get("mcpServers")
                if not isinstance(servers, dict):
                    return existing_text
                # The sibling guard runs inside the lock: a sibling launching
                # or cleaning up concurrently must see either the pre- or the
                # post-cleanup file, never an intermediate state.
                if self._has_live_siblings(config_path.parent.parent):
                    sibling_blocked = True
                    return existing_text

                # Reconcile orphaned ownership sidecars: with no live Devin
                # sibling in this workdir, any other sidecar belongs to a
                # terminal that is already gone — deleted while a sibling was
                # still alive, so its own cleanup pass left the file untouched.
                # Their entries are served by nobody now; fold their ownership
                # into this pass so overwritten operator entries are restored
                # rather than dropped, and consume the sidecars afterwards.
                def collect(records_by_name: dict, records, *, in_memory: bool) -> int:
                    valid = 0
                    for name, record in records.items():
                        # In-memory ownership is a (written, prior) tuple;
                        # sidecar JSON carries {"written": ..., "prior": ...}.
                        # The two formats are validated separately — a JSON
                        # array is not an ownership record.
                        if in_memory:
                            if isinstance(record, tuple) and len(record) == 2:
                                records_by_name.setdefault(name, []).append((record[0], record[1]))
                                valid += 1
                            continue
                        if not isinstance(record, dict) or "written" not in record:
                            continue
                        prior = record["prior"] if "prior" in record else _PRIOR_ABSENT
                        records_by_name.setdefault(name, []).append((record["written"], prior))
                        valid += 1
                    return valid

                records_by_name: dict = {}
                collect(records_by_name, owned, in_memory=True)
                for other in config_path.parent.glob("mcp_config.local.cao-*.json"):
                    if other == self._mcp_sidecar_path():
                        continue
                    try:
                        doc = json.loads(other.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if not isinstance(doc, dict):
                        continue
                    owned_doc = doc.get("owned")
                    if not isinstance(owned_doc, dict):
                        # A well-formed sidecar always carries an object here
                        # (possibly empty). Missing, null, or wrong-typed is
                        # corrupt state: skip it entirely rather than crash
                        # the pass or consume what cannot be interpreted.
                        continue
                    valid = collect(records_by_name, owned_doc, in_memory=False)
                    if doc.get("file_preexisted") is False:
                        cao_born = True
                    if not owned_doc or valid:
                        # Dead state once this pass completes: its records
                        # either applied, matched another terminal's, or no
                        # longer describe the file. A sidecar whose records
                        # are ALL malformed is uninterpretable state instead —
                        # left in place like a structurally corrupt one.
                        orphan_sidecars.append(other)
                # Restoration starts from whichever record describes the
                # CURRENT file entry — a later terminal's overwrite makes the
                # earlier records stale, and restoring those would resurrect
                # dead terminals' cruft. The overwrite chain is then followed
                # backwards: when the recorded prior is itself an entry some
                # other terminal wrote, that terminal's record names the
                # deeper prior, until the chain bottoms out at the pre-CAO
                # operator entry (restored) or at nothing (entry removed).
                # The descent is bounded by the record count so corrupted
                # sidecars with cyclic priors cannot loop forever.
                for name, records in records_by_name.items():
                    current = servers.get(name)
                    match_idx = next((i for i, r in enumerate(records) if r[0] == current), None)
                    if match_idx is None:
                        # Not ours anymore — either never written by CAO or
                        # rewritten since delivery. Left alone either way.
                        continue
                    prior = records[match_idx][1]
                    # Visited indices are excluded from the descent: two
                    # terminals writing byte-identical entries produce records
                    # whose written values equal their own priors, and the
                    # chain must descend through DISTINCT records rather than
                    # match one to itself and lose the operator entry.
                    visited = {match_idx}
                    for _ in range(len(records)):
                        if prior is _PRIOR_ABSENT:
                            break
                        deeper_idx = next(
                            (
                                i
                                for i, r in enumerate(records)
                                if i not in visited and r[0] == prior
                            ),
                            None,
                        )
                        if deeper_idx is None:
                            break
                        visited.add(deeper_idx)
                        prior = records[deeper_idx][1]
                    mutated = True
                    if prior is _PRIOR_ABSENT or self._is_cao_owned_entry(prior):
                        servers.pop(name, None)
                    else:
                        servers[name] = prior
                return json.dumps(data, indent=2) + "\n"

            def should_delete(rewritten_text: str) -> bool:
                if not cao_born:
                    return False
                try:
                    servers = json.loads(rewritten_text).get("mcpServers")
                except json.JSONDecodeError:
                    return False
                return not servers

            locked_atomic_rewrite_or_delete(config_path, compute, should_delete)
            # The sidecar is consumed once the rewrite completes; on a raised
            # error it stays in place so a later cleanup retry can reload it.
            # A sibling-blocked pass is NOT consumption: the file still holds
            # this terminal's entries byte-for-byte, and a non-Devin sibling
            # will never clean them up — the ownership record is the only way
            # a later cleanup (e.g. of a stale leftover) can still restore the
            # operator's overwritten entries rather than dropping everything.
            if not sibling_blocked:
                try:
                    self._mcp_sidecar_path().unlink(missing_ok=True)
                except OSError:
                    pass
                for other in orphan_sidecars:
                    try:
                        other.unlink(missing_ok=True)
                    except OSError:
                        pass
            if mutated:
                try:
                    if not config_path.exists():
                        config_path.parent.rmdir()
                except OSError:
                    pass
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to clean MCP config %s: %s", config_path, e)
            # The ownership sidecar survives a failed pass, so report the
            # cleanup as deferred: the service keeps the metadata and a later
            # lifecycle retry can still restore the operator's entries.
            return False
        return None

    # CAO ``streamable-http`` maps to Devin's ``http`` transport; ``sse`` and
    # ``http`` pass through unchanged (``mcp_config`` accepts ``"http"|"sse"``).
    _DEVIN_TRANSPORTS = {"streamable-http": "http", "http": "http", "sse": "sse"}

    def _normalize_mcp_server_for_devin(self, resolved: dict) -> dict:
        """Translate a CAO MCP server config into Devin CLI's ``mcp_config`` schema.

        Devin's dedicated ``mcp_config*.json`` files expect ``command``/``args``/
        ``env`` for stdio servers and ``url``/``transport`` for remote servers.
        CAO-specific keys such as ``type`` and ``timeout`` are dropped to avoid
        confusing the CLI.
        """
        normalized: dict = {}
        if resolved.get("url"):
            normalized["url"] = resolved["url"]
            transport = resolved.get("transport") or resolved.get("type") or "http"
            normalized["transport"] = self._DEVIN_TRANSPORTS.get(transport, transport)
            if resolved.get("headers"):
                normalized["headers"] = dict(resolved["headers"])
            for key in ("oauthClientId", "oauthClientSecret", "oauthResource"):
                if key in resolved and resolved[key] is not None:
                    normalized[key] = resolved[key]
        else:
            command = resolved.get("command")
            if command:
                normalized["command"] = command
            if resolved.get("args"):
                normalized["args"] = list(resolved["args"])

            env = resolved.get("env") or {}
            if not isinstance(env, dict):
                env = {}
            else:
                env = dict(env)
            # The identity always travels as an ${env:...} reference, never a
            # literal: mcp_config.local.json is shared per working directory,
            # so pinning one terminal's id would lend it to every sibling, and
            # honouring a profile-declared value would let the profile choose
            # its authorization posture (CAO_TERMINAL_ID is an authorization
            # input, #671/#972). The pane environment carries the real id, so
            # the reference expands to each terminal's own identity when Devin
            # spawns the server. A declared value is overridden and logged,
            # the same decision forward_terminal_identity makes for the
            # providers whose entries are per-terminal.
            declared = env.get("CAO_TERMINAL_ID")
            if declared is not None and declared != "${env:CAO_TERMINAL_ID}":
                logger.warning(
                    "Overriding a profile-declared CAO terminal identity in an MCP "
                    "server entry: the shared Devin mcp_config carries only the "
                    "environment reference, which the pane expands to this "
                    "terminal's own id"
                )
            env["CAO_TERMINAL_ID"] = "${env:CAO_TERMINAL_ID}"
            normalized["env"] = env

        if resolved.get("disabled"):
            normalized["disabled"] = True

        return normalized

    def _merge_mcp_servers(self, base_config: dict, mcp_servers: dict) -> None:
        """Merge profile MCP servers into a ``{"mcpServers": {...}}`` document."""
        # Ensure mcpServers is a dict in base_config
        if not isinstance(base_config.get("mcpServers"), dict):
            base_config["mcpServers"] = {}

        existing_mcp = base_config.get("mcpServers", {})
        for server_name, server_config in mcp_servers.items():
            if isinstance(server_config, dict):
                resolved = resolve_mcp_server_config(dict(server_config))
            else:
                resolved = resolve_mcp_server_config(server_config.model_dump(exclude_none=True))
            existing_mcp[server_name] = self._normalize_mcp_server_for_devin(resolved)
        base_config["mcpServers"] = existing_mcp

    def _build_command(self) -> str:
        """Build Devin CLI command with agent profile if provided.

        Returns properly escaped shell command string for tmux.
        """
        self._cleanup_temp_files()

        command_parts = ["devin"]

        # Load the agent profile (cached) so we can use it for path translation
        # and prompt/config construction below.
        profile = self._load_profile()

        # Only use dangerous permission mode when allowed_tools is unrestricted
        # This follows the pattern of other providers (e.g., kiro_cli.py:250)
        if self._allowed_tools is not None and "*" in self._allowed_tools:
            command_parts.extend(
                [
                    "--permission-mode",
                    "dangerous",
                    "--respect-workspace-trust",
                    "false",
                ]
            )

        # self._model is an explicit per-call override (handoff/assign's own
        # selection); otherwise the profile's model applies.
        resolved_model = self._model or (profile.model if profile else None)
        if resolved_model:
            command_parts.extend(["--model", resolved_model])

        # Handle allowed_tools restrictions
        if self._allowed_tools is not None and "*" not in self._allowed_tools:
            security_constraint = self._build_security_constraint()
            self._write_prompt_file(security_constraint)
            assert self._temp_prompt_file is not None
            command_parts.extend(["--prompt-file", self._temp_prompt_file])

        if profile is not None:
            # Devin supports --prompt-file for system prompt injection
            system_prompt = profile.system_prompt if profile.system_prompt else ""
            # Apply skill prompt if provided
            system_prompt = self._apply_skill_prompt(system_prompt)
            if system_prompt:
                # If we already have a prompt-file from allowed_tools, append the system prompt AFTER security constraint
                if self._temp_prompt_file:
                    with open(self._temp_prompt_file, "r", encoding="utf-8") as f:
                        existing_content = f.read()
                    combined_prompt = f"{existing_content}\n\n{system_prompt}"
                    with open(self._temp_prompt_file, "w", encoding="utf-8") as f:
                        f.write(combined_prompt)
                else:
                    self._write_prompt_file(system_prompt)
                    assert self._temp_prompt_file is not None
                    command_parts.extend(["--prompt-file", self._temp_prompt_file])

            # Deliver MCP servers through the dedicated project-local file.
            # Since Devin CLI v3000.3, ``--config`` overrides the main settings
            # file and cannot carry ``mcpServers`` — only the dedicated
            # ``mcp_config`` files are consulted.
            if profile.mcpServers:
                self._deliver_mcp_servers(profile.mcpServers)

        # For containerized profiles, translate host temp-file paths to guest paths.
        container = profile.container if profile is not None else None
        if container is not None and container.path_maps:
            for i, part in enumerate(command_parts):
                if i > 0 and command_parts[i - 1] in ("--prompt-file",):
                    command_parts[i] = self._translate_path(part, profile)

        return shlex.join(command_parts)

    async def initialize(self) -> bool:
        """Initialize Devin CLI provider."""
        try:
            # Wait for shell prompt to appear in the tmux window
            # No explicit timeout: wait_for_shell's default (10s) is the shell-readiness
            # bound every provider shares.
            if not await wait_for_shell(self.terminal_id):
                raise TimeoutError("Shell initialization timed out")

            command = self._build_command()
            from cli_agent_orchestrator.backends.registry import get_backend
            from cli_agent_orchestrator.services.status_monitor import status_monitor

            # Arm the StatusMonitor stickiness gate before launching the CLI so
            # the PROCESSING and IDLE/COMPLETED transitions during init are
            # honored past any previously-latched ready state.
            status_monitor.notify_input_sent(self.terminal_id)
            get_backend().send_keys(
                self.session_name,
                self.window_name,
                command,
                use_paste_buffer=self.use_paste_buffer,
            )

            # Resolve the initialization timeout from the profile or server settings.
            profile = self._load_profile()
            init_timeout = float(self.get_init_timeout(profile))

            if not await wait_until_status(
                self.terminal_id,
                {TerminalStatus.IDLE, TerminalStatus.COMPLETED},
                timeout=init_timeout,
            ):
                raise TimeoutError(
                    f"Devin CLI initialization timed out after {init_timeout} seconds"
                )

            self._initialized = True
            return True
        finally:
            # The prompt temp file has been consumed by the Devin CLI on
            # successful initialization (or the launch was aborted); remove it
            # to avoid leaving security constraints on disk. The delivered MCP
            # config persists for the life of the session — Devin re-reads it
            # when spawning servers — and is removed by cleanup().
            self._cleanup_temp_files()

    @staticmethod
    def _is_processing(lines: list[str]) -> bool:
        """Return True if an active processing spinner/status is visible.

        Only the most recent viewport lines are checked, and each pattern must
        appear at the start of a line.  This prevents a completed response that
        happens to contain phrases like "Reading file" from keeping the state
        stuck in PROCESSING.
        """
        for line in lines[-10:]:
            stripped = line.strip()
            for pattern in PROCESSING_PATTERNS:
                if re.match(pattern, stripped, re.IGNORECASE):
                    return True
        return False

    @staticmethod
    def _find_last_input_prompt(lines: list[str]) -> Optional[int]:
        """Return the index of the last active `#` prompt, or None.

        The Devin TUI always places a horizontal rule immediately before the `#`
        prompt.  Requiring this context avoids false positives from Markdown
        headings (e.g. ``# Title``) that appear inside agent responses.
        """
        tail = lines[-20:]
        for idx in range(len(tail) - 1, -1, -1):
            line = tail[idx]
            if not re.match(IDLE_PROMPT_PATTERN, line):
                continue
            # Verify the closest preceding non-empty line is a horizontal rule.
            preceding = [line for line in tail[:idx] if line.strip()]
            if preceding and re.match(HORIZONTAL_RULE_PATTERN, preceding[-1].strip()):
                return len(lines) - len(tail) + idx
        return None

    @staticmethod
    def _has_user_input(lines: list[str]) -> bool:
        """Return True if at least one user-input line (`> text`) is visible."""
        for line in lines:
            if re.match(USER_INPUT_PATTERN, line):
                return True
        return False

    @staticmethod
    def _is_error(lines: list[str]) -> bool:
        """Return True if the output contains an explicit error/crash indicator."""
        combined = "\n".join(lines[-50:])
        for pattern in ERROR_PATTERNS:
            if re.search(pattern, combined, re.IGNORECASE | re.MULTILINE):
                return True
        return False

    def get_status(self, buffer: str) -> TerminalStatus:
        """Detect Devin CLI state from terminal output.

        Args:
            buffer: Raw terminal output buffer from pipe-pane

        Returns:
            TerminalStatus based on pattern matching
        """
        native = self._resolve_native_status(buffer)
        if native is not None:
            return native

        # herdr never pushes a buffer (pipe-pane is a no-op); read live pane
        # content so pattern matching runs against real output instead of
        # returning UNKNOWN on an empty pushed buffer.
        buffer = self._resolve_buffer(buffer)
        if not buffer:
            return TerminalStatus.UNKNOWN

        # Strip ANSI codes for clean matching
        clean_output = self._clean(buffer)

        if not clean_output.strip():
            return TerminalStatus.UNKNOWN

        lines = clean_output.splitlines()

        # 1. Active spinner / status indicators take priority over the fixed
        # input prompt.  Devin can display a prompt line while a "Running tools"
        # spinner is still visible above it.
        if self._is_processing(lines):
            return TerminalStatus.PROCESSING

        # 2. Find the active # prompt.  If a crash or explicit error appears
        # after it, the prompt is stale from an earlier turn and the current
        # state is ERROR.  Otherwise the prompt means the turn finished.
        prompt_idx = self._find_last_input_prompt(lines)
        if prompt_idx is not None:
            if self._is_error(lines[prompt_idx + 1 :]):
                return TerminalStatus.ERROR
            # Check for user input to distinguish IDLE from COMPLETED.
            # If a task was dispatched and the user-input line has scrolled out
            # of the buffer, the visible prompt means completion.
            if self._has_user_input(lines) or self._task_dispatched:
                return TerminalStatus.COMPLETED
            return TerminalStatus.IDLE

        # 3. With no active prompt and no active spinner, explicit Devin CLI /
        # runtime crashes are reported as ERROR.
        if self._is_error(lines):
            return TerminalStatus.ERROR

        # 4. Initial Devin CLI welcome screen (before first # prompt)
        # Look for "Ask Devin to build features", "I'm ready to help", or "SWE-1.6"
        if (
            "Ask Devin to build features" in clean_output
            or "I'm ready to help" in clean_output
            or "SWE-1.6" in clean_output
        ):
            return TerminalStatus.IDLE

        # 5. Ambiguous output (no prompt, no processing, no error): keep polling.
        return TerminalStatus.UNKNOWN

    def get_idle_pattern_for_log(self) -> str:
        return IDLE_PROMPT_PATTERN

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Extract agent response between last user-input line and horizontal rule."""
        clean_output = self._clean(script_output)
        lines = clean_output.splitlines()

        # Find the last user-input line ("> text")
        last_user_idx = -1
        for idx, line in enumerate(lines):
            if re.match(USER_INPUT_PATTERN, line):
                last_user_idx = idx

        if last_user_idx < 0:
            raise ValueError("No user input found")

        # Collect lines between the last user input and the next horizontal rule
        # that is immediately followed by the standalone `#` input prompt.
        # A box-drawing separator inside the response is not a terminator.
        # The status bar is an additional fallback terminator.
        response_lines = []
        remaining = lines[last_user_idx + 1 :]
        for i, line in enumerate(remaining):
            if re.search(STATUS_BAR_LINE_PATTERN, line):
                break
            if re.match(HORIZONTAL_RULE_PATTERN, line.strip()):
                following = [ln for ln in remaining[i + 1 :] if ln.strip()]
                if following and re.match(IDLE_PROMPT_PATTERN, following[0]):
                    break
            # Preserve all lines including empty ones for paragraph formatting
            response_lines.append(line)

        if not response_lines:
            raise ValueError("No response found")

        return "\n".join(response_lines).strip()

    def exit_cli(self) -> str:
        return "/exit"

    def cleanup(self) -> bool | None:
        """Clean up temp files and delivered MCP config entries.

        Returns ``False`` when the MCP config restore failed and must be
        retried later — the ownership sidecar is kept for that retry.
        """
        self._cleanup_temp_files()
        return self._cleanup_mcp_config()
