"""Memory service for CAO memory system (Phase 2 — wiki + SQLite metadata)."""

import asyncio
import fcntl
import hashlib
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice, product
from pathlib import Path
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    Callable,
    Iterable,
    Iterator,
    Literal,
    Optional,
    Sequence,
    Set,
    TypeVar,
    cast,
)

from cli_agent_orchestrator.constants import (
    MEMORY_BASE_DIR,
    MEMORY_MAX_PER_SCOPE,
    MEMORY_SCOPE_BUDGET_CHARS,
)
from cli_agent_orchestrator.models.memory import (
    Memory,
    MemoryScope,
    MemoryType,
    SupersededMemory,
)
from cli_agent_orchestrator.services import memory_eligibility
from cli_agent_orchestrator.services.memory_archive.base import (
    ExportReport,
    ImportReport,
    MemoryImportConflict,
)
from cli_agent_orchestrator.services.memory_format import (
    TOPIC_HEADER_RE,
    normalize_memory_tags,
    parse_index_entry,
)
from cli_agent_orchestrator.services.memory_injection import render_memory_block
from cli_agent_orchestrator.services.memory_injection_v2 import ruling_fits
from cli_agent_orchestrator.services.memory_kind import (
    read_kind,
    set_kind,
    validate_kind,
)
from cli_agent_orchestrator.services.memory_state import (
    StateTopic,
    archive_hint,
    archive_line_number,
    current_wiki,
    has_state_archive,
    history_gap_hint,
    is_unreadable_archive,
    read_state_topic,
    read_topic,
    section_text,
)
from cli_agent_orchestrator.services.vault.binding import VaultBinding
from cli_agent_orchestrator.services.vault.identity import is_cao_key
from cli_agent_orchestrator.services.vault.reader import (
    MEMORY_MANAGER_PROFILE,
    NO_REQUESTER_IDENTITY,
    RequesterIdentity,
    VaultCandidate,
    VaultCandidateBatch,
    VaultInjectionPolicy,
    _binding_policy_exit_arm,
    _resolve_injection_policy,
    increment_counter,
    load_candidate,
    resolve_candidates,
)
from cli_agent_orchestrator.utils.path_validation import (
    safe_join_under_base,
    validate_path_component,
)

if TYPE_CHECKING:
    from cli_agent_orchestrator.services.vault.config import VaultConfig, VaultSpec

logger = logging.getLogger(__name__)
MEMORY_GET_LINK_CANDIDATE_LIMIT = 64
MEMORY_FORGET_LOCK_TIMEOUT_SECONDS = 2.0
_TOPIC_LOCK_POLL_INTERVAL_SECONDS = 0.05

VALID_SEARCH_MODES = ("metadata", "bm25", "hybrid")

_CANONICAL_ENTRY_HEADING_RE = re.compile(
    r"^## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)$", re.MULTILINE
)
# The same line in a file that an editor saved with Windows line ends.
_ENTRY_HEADING_ANY_LINE_END_RE = re.compile(
    r"^## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)(\r?)$", re.MULTILINE
)
_COMPILED_ENTRY_HEADING_RE = re.compile(
    r"^### Entry (?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)$",
    re.MULTILINE,
)
# A loose entry heading starts with its timestamp (minute or second precision,
# level 2 or deeper), as the legacy ``## <ts>`` match does. Text after the
# timestamp stays in the entry body. A heading whose time comes later, such
# as ``## Status (2026-01-02T03:04Z)``, is a body heading, not an entry
# boundary: splitting there lost everything above it on export (#1859).
_LENIENT_ENTRY_HEADING_RE = re.compile(
    r"^#{2,} (?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)[^\n]*$",
    re.MULTILINE,
)
# Supersede and restore versions (#1527) still split on a timestamp anywhere in
# a heading. Version tokens already handed out as undo hints depend on it, so
# the #1859 narrowing of the read and export split does not apply here.
_VERSION_SECTION_HEADING_RE = re.compile(
    r"^#{2,} [^\n]*?(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)[^\n]*$",
    re.MULTILINE,
)
_LEGACY_ENTRY_TIMESTAMP_RE = re.compile(r"## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")
# A note with an archive is read with its own line ends, and they can be mixed.
_LEGACY_ENTRY_HEADING_RE = re.compile(
    r"^## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\r?$", re.MULTILINE
)
_COMPILED_MARKER_RE = re.compile(
    r"^<!-- cao-compiled: \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z entries=\d+ -->$"
)
_VERSION_METADATA_RE = re.compile(r"^<!-- memory-version: (\{[^\n]*\}) -->\r?\n?", re.MULTILINE)


def _version_header_end(lines: list[str]) -> int:
    header_end = 0
    for index, line in enumerate(lines):
        if (
            line.startswith("# ")
            or line.startswith("<!-- id: ")
            or line.startswith("<!-- cao-kind: ")
            or not line.strip()
        ):
            header_end = index + 1
            continue
        break
    return header_end


def _topic_header_match(preamble: str) -> Optional[re.Match[str]]:
    lines = preamble.splitlines()
    return next(
        (
            TOPIC_HEADER_RE.fullmatch(line)
            for line in lines[: _version_header_end(lines)]
            if line.startswith("<" + "!-- id: ")
        ),
        None,
    )


def _topic_field(text: str, name: str) -> Optional[str]:
    """A field from CAO's comment lines, never from a title such as ``# Rollout scope: staging``."""
    match = re.search(rf"^(?!# )[^\n]*?<!-- [^\n]*?{name}: (\S+)", text, re.MULTILINE)
    return match.group(1) if match else None


def _topic_header_tags(preamble: str) -> Optional[str]:
    header = _topic_header_match(preamble)
    if header:
        return header.group("tags")
    lines = preamble.splitlines()
    if not lines:
        return None
    header_line = lines[1] if lines[0].startswith("# ") and len(lines) > 1 else lines[0]
    if not header_line.startswith("<" + "!-- id: "):
        return None
    tags_match = re.search(r"\| tags: (.*?) -->", header_line)
    return tags_match.group(1) if tags_match else None


def _version_header_metadata(preamble: str) -> list[tuple[int, re.Match[str]]]:
    import json

    lines = preamble.splitlines(keepends=True)
    matches = []
    for index in range(_version_header_end(lines), len(lines)):
        line = lines[index]
        match = _VERSION_METADATA_RE.fullmatch(line)
        if match:
            try:
                metadata = json.loads(match.group(1))
            except ValueError:
                metadata = None
            if (
                isinstance(metadata, dict)
                and isinstance(metadata.get("version"), str)
                and metadata.get("type") in {"user", "feedback", "project", "reference"}
                and isinstance(metadata.get("tags"), str)
            ):
                matches.append((index, match))
                continue
        if line.strip():
            break
    return matches


def _strip_version_preamble(text: str) -> str:
    """Remove CAO metadata only from the canonical header, not user-authored introductions."""
    preamble, separator, entries = text.partition("\n## ")
    if not separator:
        return text
    matches = _version_header_metadata(preamble)
    if not matches:
        return text
    removed = {index for index, _ in matches}
    return (
        "".join(
            line
            for index, line in enumerate(preamble.splitlines(keepends=True))
            if index not in removed
        )
        + separator
        + entries
    )


def _parseable_entry_boundaries(
    file_content: str, *, lenient: bool = True
) -> list[tuple[re.Match[str], datetime]]:
    """Return dated canonical headings, or dated lenient headings if none exist."""
    for pattern, group in (
        (_LEGACY_ENTRY_HEADING_RE, 1),
        (_LENIENT_ENTRY_HEADING_RE, "timestamp"),
    ):
        if pattern is _LENIENT_ENTRY_HEADING_RE and not lenient:
            break
        boundaries = []
        for match in pattern.finditer(file_content):
            value = match.group(group)
            try:
                timestamp = datetime(
                    int(value[0:4]),
                    int(value[5:7]),
                    int(value[8:10]),
                    int(value[11:13]),
                    int(value[14:16]),
                    int(value[17:19]) if len(value) == 20 else 0,
                    tzinfo=timezone.utc,
                )
            except ValueError:
                continue
            boundaries.append((match, timestamp))
        if boundaries:
            return boundaries
    return []


# #861: cap hybrid score/usage widening at 200 per source, never below the requested limit.
HYBRID_CANDIDATE_MIN = 50
HYBRID_CANDIDATE_MULTIPLIER = 3
HYBRID_CANDIDATE_MAX = 200


@dataclass
class RecallPool:
    """Selected rows and the all-term tier from the same search snapshot."""

    rows: list[Memory]
    all_term_identities: set[tuple]
    effective_sort: str


@dataclass(frozen=True)
class WikiContentSplit:
    """Parser-owned latest-content and history boundaries for one topic."""

    latest_section: str
    latest_start: int
    history_range: Optional[tuple[int, int]]


@dataclass(frozen=True)
class RelevanceScore:
    """Content-free, per-call values used by ordering and explain."""

    tier: int
    lexical: float
    recency_factor: float
    relevance: float


def _matches_all_terms(query: str, content: str) -> bool:
    """Use metadata recall's case-insensitive, all-term substring predicate."""
    content_lower = content.lower()
    return all(term in content_lower for term in query.lower().split())


def _first_sentence(content: str) -> str:
    """Return the first prose sentence, normalised onto one injection line."""
    normalized = " ".join(content.split())
    match = re.search(r"[.!?](?=\s|$)", normalized)
    return normalized[: match.end()] if match else normalized


MEMORY_DISABLED_MESSAGE = (
    "memory subsystem is disabled. Set memory.enabled=true in settings.json to re-enable."
)

_VaultProjectionResult = TypeVar("_VaultProjectionResult")


async def _offload_vault_projection(
    vault: "VaultSpec",
    fn: Callable[..., _VaultProjectionResult],
    /,
    *args: Any,
    **kwargs: Any,
) -> _VaultProjectionResult:
    """Run one synchronous projection mutation without blocking the event loop.

    An already-owning thread runs inline because lock re-entry is deliberately
    thread-bound. Cancellation means outcome unknown: the worker continues to
    atomic completion or failure and releases its lock. The lock timeout starts
    only when that worker attempts acquisition; it does not bound executor
    queueing, operation runtime, or guarantee freedom from pool starvation.
    """
    from cli_agent_orchestrator.services.vault.vault_lock import holds_projection_lock

    if holds_projection_lock(vault):
        return fn(*args, **kwargs)
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except asyncio.CancelledError:
        # Content-free by design: never log the memory key, body, or arguments.
        logger.warning("vault_projection_offload_cancelled vault=%s", vault.id)
        raise


def _index_relative_path(scope: str, scope_id: Optional[str], key: str) -> str:
    """A note's path in index.md. Session and agent scopes nest scope_id into it,
    so different sessions or agents do not collide on the same key."""
    if scope in (MemoryScope.SESSION.value, MemoryScope.AGENT.value) and scope_id:
        return f"{scope}/{scope_id}/{key}.md"
    return f"{scope}/{key}.md"


def _index_line_names(line: str, scope: str, scope_id: Optional[str], key: str) -> bool:
    """Whether an index.md line is the note's entry.

    Only the start counts: a tag of another note's entry can link to this note.
    A path that somebody wrote as ``./…`` is still the note's path.
    """
    path = re.escape(_index_relative_path(scope, scope_id, key))
    return re.match(rf"\s*- \[{re.escape(key)}\]\((?:\./+)*{path}\)", line) is not None


class MemoryNoteBusyError(RuntimeError):
    pass


def _take_topic_lock(lock_fd: IO[str], wiki_path: Path) -> None:
    deadline = time.monotonic() + MEMORY_FORGET_LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise MemoryNoteBusyError(
                    f"Memory note {wiki_path.stem!r} is busy; try again shortly."
                ) from None
            time.sleep(_TOPIC_LOCK_POLL_INTERVAL_SECONDS)


@contextmanager
def _topic_lock(wiki_path: Path) -> Iterator[None]:
    wiki_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(wiki_path.parent / f".{wiki_path.stem}.lock", "w")
    try:
        _take_topic_lock(lock_fd, wiki_path)
        yield
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            lock_fd.close()


class MemoryDisabledError(RuntimeError):
    """Raised when a write entry point is called while memory is disabled.

    Read paths (recall, get_memory_context_for_terminal) instead return an
    empty result, since silent empty reads are a safer no-op than raising.
    The exact-key read (get_memory) raises it too, so a disabled system is
    not reported as a missing key.
    """


class MemoryNotFoundError(LookupError):
    """An exact-key read found no note visible to this caller."""

    error_kind = "not_found"

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"memory not found: {key!r}")


def _prefer_given_key(memories: list[Memory], key: str) -> list[Memory]:
    """Keep the notes stored under ``key`` itself, or all of them if there are none."""
    return [memory for memory in memories if memory.key == key] or memories


class MemoryAmbiguousScopeError(LookupError):
    """An exact-key read needs a scope because several visible scopes match."""

    error_kind = "ambiguous_scope"

    def __init__(self, key: str, scopes: list[str]) -> None:
        self.key = key
        self.scopes = scopes
        super().__init__(f"memory key {key!r} exists in scopes: {', '.join(scopes)}")


class MemoryRestoreConflict(RuntimeError):
    """A concurrent write changed the topic before restore acquired its lock."""


class MemoryNoteChangedError(RuntimeError):
    """A note isn't what the caller read any more, so it was not set aside."""


class MemoryPartialWriteError(RuntimeError):
    """Raised when durable wiki content outlives a failed index or metadata write."""

    error_kind = "memory_metadata_partial_write"
    repair_command = "cao memory repair --apply"

    def __init__(
        self,
        *,
        key: str,
        scope: str,
        scope_id: Optional[str],
        file_path: str,
        completed_phases: Optional[list[str]] = None,
    ) -> None:
        self.key = key
        self.scope = scope
        self.scope_id = scope_id
        self.file_path = file_path
        self.superseded: list[SupersededMemory] = []
        self.reverse_undo: Optional[str] = None
        self.completed_phases = (
            completed_phases if completed_phases is not None else ["wiki", "index"]
        )
        if self.completed_phases == ["wiki"]:
            message = "Memory content was saved, but index could not be updated. "
        else:
            message = (
                "Memory content and index were saved, but SQLite metadata could not be updated. "
            )
        super().__init__(f"{message}Run `{self.repair_command}`.")


class MemoryReceiptPartialWriteError(MemoryPartialWriteError):
    """The note and projection survived, but the receipt insert failed."""

    error_kind = "memory_receipt_partial_write"

    def __init__(
        self,
        *,
        key: str,
        scope: str,
        scope_id: Optional[str],
        file_path: str,
        completed_phases: Optional[list[str]] = None,
    ) -> None:
        super().__init__(
            key=key,
            scope=scope,
            scope_id=scope_id,
            file_path=file_path,
            completed_phases=completed_phases or ["vault", "projection"],
        )
        if completed_phases is None:
            self.repair_command = ""
            self.args = ("Receipt recording failed; the note is saved; do not retry.",)


@dataclass(frozen=True)
class ForgetResult:
    """Content-free outcome of removing native or vault-backed memory state.

    Truthiness means CAO completed the forgetting operation, not that every
    file was removed. Callers needing file semantics must inspect ``action``
    and ``path``/``paths``.
    """

    action: Literal["deleted", "deindexed", "deleted_and_deindexed", "absent"]
    source_kind: Literal["native", "vault", "both"] | None
    path: str | None
    paths: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        """Preserve the historical bool contract for existing consumers."""
        return self.action != "absent"


def _is_memory_enabled() -> bool:
    """Module-level guard for memory entry points.

    Imported lazily to avoid a settings → memory_service circular import at
    module load time. Defaults to True if the import or read fails so a
    broken settings file never silently disables memory.
    """
    try:
        from cli_agent_orchestrator.services.settings_service import is_memory_enabled

        return is_memory_enabled()
    except Exception:
        return True


def normalize_memory_key(key: str) -> str:
    """Normalize a user-provided key before applying the length cap."""
    key = key.replace("\x00", "")
    key = os.path.basename(key)
    key = key.lower()
    key = re.sub(r"[^a-z0-9\-]", "", key)
    key = re.sub(r"-+", "-", key).strip("-")
    if not key:
        raise ValueError("Key is empty after sanitization")
    return key


def memory_key_was_truncated(key: str) -> bool:
    """Return whether sanitization discarded characters past the 60-char cap."""
    return len(normalize_memory_key(key)) > 60


# Per-curator dispatch locks. A worker that fails to acquire its session's
# curator lock falls back to Phase 1 rather than queueing — context injection
# is best-effort and must never block the worker.
_curator_locks: dict[str, threading.Lock] = {}
_CURATOR_POLICY_METADATA_KEY = "vault_injection_policy"
# Corpus population must be identical for every requester: a
# requester-dependent corpus leaks withheld rows through IDF. ``is_curator``
# means no identity gate applies to this corpus operation, not that any
# requester is a confirmed non-curator.
_BM25_CORPUS_POLICY = VaultInjectionPolicy(
    effective_require_injectable=False,
    arm="bm25_corpus",
    is_curator=False,
)


# -----------------------------------------------------------------------------
# Phase 2.5 U6 — Module-level project identity resolver
#
# Exposed at module scope (not on MemoryService) so non-service callers can
# reuse the same precedence chain without instantiating a MemoryService.
# -----------------------------------------------------------------------------

_PROJECT_ID_OVERRIDE_PATTERN = re.compile(r"^[a-zA-Z0-9._\-]{1,128}$")


class ProjectIdentityResolutionError(RuntimeError):
    """Raised when no project identity can be derived from any source."""


def _validate_project_id_override(raw: str) -> str:
    """Validate an explicit ``project_id`` override; raise on reject.

    Rejects rather than sanitizes — silent sanitization of an explicit
    user-supplied config value hides typos and buries the contract.
    """
    if "\x00" in raw:
        raise ValueError("project_id override contains null byte")
    if not _PROJECT_ID_OVERRIDE_PATTERN.match(raw):
        raise ValueError(f"project_id override must match ^[a-zA-Z0-9._\\-]{{1,128}}$; got {raw!r}")
    return raw


def _read_project_id_override() -> Optional[str]:
    """Read and validate the explicit ``project_id`` override.

    Precedence: ``CAO_PROJECT_ID`` env → ``memory.project_id`` settings key.
    """
    raw: Optional[str] = os.environ.get("CAO_PROJECT_ID")
    if not raw:
        try:
            from cli_agent_orchestrator.services.settings_service import (
                get_memory_settings,
            )

            raw = get_memory_settings().get("project_id")
        except Exception as e:
            logger.debug(f"Failed to read project_id override, skipping: {e}")
            raw = None
    if not raw:
        return None
    return _validate_project_id_override(raw)


def _normalize_git_remote(url: str) -> str:
    """Normalize a git remote URL into a stable slug id.

    Rules: lowercase, strip protocol, strip auth, SCP→host/path, strip
    trailing ``.git``, collapse non-alnum runs to ``-``. Empty input → ``"unknown"``.
    """
    if not url:
        return "unknown"
    u = url.strip().lower()
    for proto in ("git+ssh://", "ssh://", "git://", "https://", "http://"):
        if u.startswith(proto):
            u = u[len(proto) :]
            break
    if "@" in u:
        u = u.split("@", 1)[1]
    if ":" in u:
        head, _, tail = u.partition(":")
        if "/" not in head:
            u = f"{head}/{tail}"
    if u.endswith(".git"):
        u = u[:-4]
    u = re.sub(r"[^a-z0-9]+", "-", u).strip("-")
    return u or "unknown"


def _git_remote_identity(cwd: Path) -> Optional[str]:
    """Return ``remote.origin.url`` for ``cwd``, or ``None`` when absent.

    ``timeout=2`` keeps laggy NFS from blocking the resolver.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        logger.debug(f"git remote lookup failed in {cwd}: {e}")
        return None
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    return url or None


def _record_alias_safe(project_id: str, alias: str, kind: str) -> None:
    """Opportunistically record an alias row; swallow DB errors.

    The alias table is a nice-to-have for future migration; a DB hiccup must
    never block identity resolution.
    """
    if not project_id or not alias or project_id == alias:
        return
    try:
        from cli_agent_orchestrator.clients.database import record_project_alias

        record_project_alias(project_id, alias, kind)
    except Exception as e:
        logger.debug(f"record_project_alias failed (non-fatal): {e}")


def resolve_project_id(cwd: Optional[Path]) -> str:
    """Resolve canonical project identity via the U6 precedence chain.

    Precedence:
        1. explicit override (``CAO_PROJECT_ID`` env → ``memory.project_id`` settings)
        2. ``git config --get remote.origin.url`` (normalized)
        3. ``sha256(realpath(cwd))[:12]`` — Phase 2 parity fallback

    Sources 1 and 2 opportunistically record the current ``cwd_hash`` into
    ``ProjectAliasModel`` (kind=``cwd_hash``) so legacy directories stay
    recallable. The raw git remote URL is never persisted — it can embed
    credentials, and the auth-stripped ``canonical`` id covers identity.
    Alias writes never block.

    Raises ``ProjectIdentityResolutionError`` when all three sources fail.
    """
    cwd_hash: Optional[str] = None
    if cwd is not None:
        try:
            cwd_hash = hashlib.sha256(os.path.realpath(str(cwd)).encode()).hexdigest()[:12]
        except Exception as e:
            logger.debug(f"cwd-hash derivation failed for {cwd}: {e}")

    override = _read_project_id_override()
    if override:
        if cwd_hash and override != cwd_hash:
            _record_alias_safe(override, cwd_hash, "cwd_hash")
        return override

    if cwd is not None:
        remote_url = _git_remote_identity(cwd)
        if remote_url:
            canonical = _normalize_git_remote(remote_url)
            if cwd_hash and canonical != cwd_hash:
                _record_alias_safe(canonical, cwd_hash, "cwd_hash")
            # Deliberately do NOT persist the raw remote URL as an alias: git
            # remotes can embed credentials (https://user:token@host/...), and
            # nothing reads a ``git_remote`` row back — the cwd-hash alias
            # already covers legacy-dir lookup. ``canonical`` is auth-stripped
            # by ``_normalize_git_remote``, so the returned id is safe.
            return canonical

    if cwd_hash:
        return cwd_hash

    raise ProjectIdentityResolutionError(
        "Cannot resolve project identity: no override, no git remote, and no cwd provided"
    )


class InvalidRelatedArgument(ValueError):
    """An invalid ``memory_related`` argument; the text is always one fixed literal.

    The message never echoes the caller's value, so the internal route can return it as is.
    """

    MESSAGES = {
        "direction": "direction must be one of: in, out, both",
        "type": "invalid relationship type",
        "limit": "limit must be between 1 and 100",
        "key": "key is empty after sanitization",
        "scope": "invalid memory scope",
    }

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(self.MESSAGES[code])


class MemoryService:
    """Memory service backed by wiki markdown files and SQLite metadata.

    Wiki files remain the content store. SQLite mirrors metadata
    (key, scope, type, tags, file_path, timestamps) for fast filtered
    lookup. ``index.md`` is regenerated as a human-readable view.
    """

    def __init__(self, base_dir: Optional[Path] = None, db_engine: Any = None):
        self.base_dir = base_dir or MEMORY_BASE_DIR
        self._db_engine = db_engine
        self._db_session_factory: Any = None
        # Strong refs to in-flight background compile tasks (event-loop path)
        # so they are not garbage-collected before completion.
        self._compile_tasks: Set[Any] = set()
        # Per-topic debounce: at most one compile in flight per
        # (scope, scope_id, key). Guarded by a threading lock because
        # schedule/complete can run on the event loop or a worker thread.
        self._compile_inflight: Set[Any] = set()
        self._compile_inflight_lock = threading.Lock()
        if db_engine is not None:
            from sqlalchemy.orm import sessionmaker

            self._db_session_factory = sessionmaker(
                autocommit=False, autoflush=False, bind=db_engine
            )

    # -------------------------------------------------------------------------
    # SQLite metadata operations
    # -------------------------------------------------------------------------

    def _get_db_session(self) -> Any:
        """Get a SQLAlchemy session — uses test engine if provided, else global."""
        if self._db_session_factory:
            return self._db_session_factory()
        from cli_agent_orchestrator.clients.database import SessionLocal

        return SessionLocal()

    def _upsert_metadata(
        self,
        key: str,
        memory_type: str,
        scope: str,
        scope_id: Optional[str],
        file_path: str,
        tags: str,
        source_provider: Optional[str],
        source_terminal_id: Optional[str],
        token_estimate: Optional[int],
        last_compiled_at: Optional[datetime] = None,
        related_keys: Optional[str] = None,
        preserve_provenance: bool = False,
        *,
        source_kind: str = "native",
        receipt_op: Optional[str] = None,
        receipt_undo: Optional[str] = None,
    ) -> None:
        """Insert or update the metadata row for (key, scope, scope_id).

        Symmetric upsert: every field set on insert is also set on update —
        ``memory_type``, ``tags``, ``file_path``, ``source_provider``,
        ``source_terminal_id``, ``token_estimate``, ``updated_at``.

        ``preserve_provenance`` leaves ``source_provider`` and
        ``source_terminal_id`` untouched on update. The compile write-back
        sets it: a background rewrite is not a new store, so it must not
        erase who stored the memory. (None provenance from store() itself
        IS written — the latest store genuinely had no terminal context.)

        ``last_compiled_at`` is only written when non-None — a
        plain append or fallback must not clobber a prior successful compile
        timestamp, so we leave the existing value intact when it is None.

        ``related_keys`` follows the same rule: None means
        "never attempted" and leaves any prior value intact; ``""`` means
        "computed, none found" and IS written (distinct from None so the
        second pass doesn't retry endlessly).
        """
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        with self._get_db_session() as db:
            existing = (
                db.query(MemoryMetadataModel)
                .filter(
                    MemoryMetadataModel.key == key,
                    MemoryMetadataModel.scope == scope,
                    MemoryMetadataModel.source_kind == source_kind,
                    (
                        MemoryMetadataModel.scope_id == scope_id
                        if scope_id is not None
                        else MemoryMetadataModel.scope_id.is_(None)
                    ),
                )
                .first()
            )
            if existing:
                existing.memory_type = memory_type
                existing.tags = tags
                existing.file_path = file_path
                if not preserve_provenance:
                    existing.source_provider = source_provider
                    existing.source_terminal_id = source_terminal_id
                existing.token_estimate = token_estimate
                if last_compiled_at is not None:
                    # A compile write: pin updated_at to the same instant so
                    # the staleness check (last_compiled_at >= updated_at)
                    # sees the topic as freshly compiled, not perpetually
                    # stale by the microseconds between two now() calls.
                    existing.updated_at = last_compiled_at
                    existing.last_compiled_at = last_compiled_at
                else:
                    existing.updated_at = datetime.now(timezone.utc)
                if related_keys is not None:
                    existing.related_keys = related_keys
                if source_terminal_id and receipt_op:
                    from cli_agent_orchestrator.services.memory_write_receipt import record_event

                    record_event(db, source_terminal_id, key, scope, receipt_op, receipt_undo)
                db.commit()
            else:
                row = MemoryMetadataModel(
                    id=str(uuid.uuid4()),
                    key=key,
                    memory_type=memory_type,
                    scope=scope,
                    scope_id=scope_id,
                    source_kind=source_kind,
                    file_path=file_path,
                    tags=tags,
                    source_provider=source_provider,
                    source_terminal_id=source_terminal_id,
                    token_estimate=token_estimate,
                    last_compiled_at=last_compiled_at,
                    related_keys=related_keys,
                )
                db.add(row)
                if source_terminal_id and receipt_op:
                    from cli_agent_orchestrator.services.memory_write_receipt import record_event

                    record_event(db, source_terminal_id, key, scope, receipt_op, receipt_undo)
                db.commit()

    def _delete_metadata(
        self, key: str, scope: str, scope_id: Optional[str], *, source_kind: str = "native"
    ) -> bool:
        """Delete the metadata row for (key, scope, scope_id). Returns True if removed."""
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        with self._get_db_session() as db:
            q = db.query(MemoryMetadataModel).filter(
                MemoryMetadataModel.key == key,
                MemoryMetadataModel.scope == scope,
                MemoryMetadataModel.source_kind == source_kind,
            )
            if scope_id is not None:
                q = q.filter(MemoryMetadataModel.scope_id == scope_id)
            else:
                q = q.filter(MemoryMetadataModel.scope_id.is_(None))
            deleted: int = q.delete()
            db.commit()
            return deleted > 0

    # -------------------------------------------------------------------------
    # Scope resolution
    # -------------------------------------------------------------------------

    @staticmethod
    def resolve_caller_scope(terminal_context: Optional[dict]) -> str:
        """Derive the caller's effective scope.

        Used by ``store()`` as the upper bound for cross-scope writes. The
        caller may declare an explicit ``caller_scope`` in
        ``terminal_context`` (trust-equivalent to the operator); otherwise
        we default to ``"global"`` (the most permissive, operator/CLI
        semantics).

        Inferred downgrade from ``terminal_id``/``agent_profile``/
        ``session_name`` was deliberately rejected: it broke legacy callers
        that pass full terminal contexts while legitimately writing
        ``scope="global"``. The threat-model intent is preserved — a
        caller that must be constrained sets ``caller_scope`` explicitly.
        """
        ctx = terminal_context or {}
        explicit = ctx.get("caller_scope")
        if isinstance(explicit, str) and explicit in {
            "session",
            "project",
            "agent",
            "global",
            "federated",
        }:
            return explicit
        return "global"

    def resolve_scope_id(
        self,
        scope: str,
        terminal_context: Optional[dict] = None,
    ) -> Optional[str]:
        """Resolve scope_id from terminal context.

        global  → None
        project → SHA256[:12] of realpath(cwd)
        session → session_name
        agent   → agent_profile
        """
        if scope == MemoryScope.GLOBAL.value:
            return None

        # ``federated`` is a single machine-wide tier with no per-id
        # isolation — like ``global``, its scope_id is always None.
        if scope == MemoryScope.FEDERATED.value:
            return None

        ctx = terminal_context or {}

        if scope == MemoryScope.PROJECT.value:
            cwd = ctx.get("cwd") or ctx.get("working_directory")
            cwd_path = Path(cwd) if cwd else None
            try:
                return resolve_project_id(cwd_path)
            except ProjectIdentityResolutionError:
                return None

        if scope == MemoryScope.SESSION.value:
            raw = ctx.get("session_name") or ctx.get("session")
            return self._sanitize_scope_id(raw) if raw else None

        if scope == MemoryScope.AGENT.value:
            raw = ctx.get("agent_profile")
            if raw:
                from cli_agent_orchestrator.services.memory_role_family import role_family_scope_id

                family_id = role_family_scope_id(raw)
                if family_id is not None:
                    return family_id or None
            return self._sanitize_scope_id(raw) if raw else None

        return None

    def _private_recall_scope_ids(
        self,
        terminal_context: Optional[dict],
        scan_all: bool,
    ) -> dict[str, Optional[str]]:
        """Return the private scope IDs visible to a contextual recall.

        Session and agent memories share the global index and wiki tree. A
        terminal context therefore constrains those tiers even when ``scope``
        is omitted. Context-free and explicit ``scan_all`` calls retain the
        operator/CLI behavior of enumerating every private scope ID.
        """
        if not terminal_context or scan_all:
            return {}
        return {
            MemoryScope.SESSION.value: self.resolve_scope_id(
                MemoryScope.SESSION.value, terminal_context
            ),
            MemoryScope.AGENT.value: self.resolve_scope_id(
                MemoryScope.AGENT.value, terminal_context
            ),
        }

    @staticmethod
    def _private_scope_is_visible(
        scope: str,
        scope_id: Optional[str],
        private_scope_ids: dict[str, Optional[str]],
    ) -> bool:
        """Check a session/agent entry against contextual recall visibility."""
        if scope not in private_scope_ids:
            return True
        expected_scope_id = private_scope_ids[scope]
        return expected_scope_id is not None and scope_id == expected_scope_id

    @staticmethod
    def _visible_to_caller(
        memories: Sequence[Memory], terminal_context: Optional[dict]
    ) -> list[Memory]:
        """Apply caller-role scope visibility after native/vault discovery."""
        if (terminal_context or {}).get("agent_profile") == MEMORY_MANAGER_PROFILE:
            recallable_scopes = {
                MemoryScope.SESSION.value,
                MemoryScope.PROJECT.value,
                MemoryScope.GLOBAL.value,
            }
            return [memory for memory in memories if memory.scope in recallable_scopes]
        return list(memories)

    @staticmethod
    def _sanitize_scope_id(value: str) -> str:
        """Sanitize a scope_id to prevent path traversal.

        Only allows alphanumeric, hyphens, and underscores.
        """
        sanitized = re.sub(r"[^a-zA-Z0-9\-_]", "", value)
        sanitized = re.sub(r"-+", "-", sanitized).strip("-_")
        return sanitized or "unknown"

    # -------------------------------------------------------------------------
    # Storage migration (Phase 2.5 U6)
    # -------------------------------------------------------------------------

    def plan_project_dir_migration(self, canonical_id: str, alias: str) -> dict:
        """Describe (without mutating) a migration from ``alias/`` to ``canonical_id/``.

        Returns a dict with ``dry_run`` (always True), ``canonical_id``, ``alias``,
        ``source_exists``, ``destination_exists``, ``action`` (``"none"``,
        ``"rename"``, ``"merge"``, ``"conflict"``), and ``files``.
        """
        source = self._get_project_dir(MemoryScope.PROJECT.value, alias)
        dest = self._get_project_dir(MemoryScope.PROJECT.value, canonical_id)
        source_exists = source.exists() and source.is_dir()
        dest_exists = dest.exists() and dest.is_dir()
        files: list[str] = []
        if source_exists:
            for p in sorted(source.rglob("*")):
                if p.is_file():
                    try:
                        files.append(str(p.relative_to(source)))
                    except ValueError:
                        continue
        if not source_exists:
            action = "none"
        elif canonical_id == alias:
            action = "none"
        elif not dest_exists:
            action = "rename"
        elif files:
            action = "merge"
        else:
            action = "conflict"
        return {
            "dry_run": True,
            "canonical_id": canonical_id,
            "alias": alias,
            "source_exists": source_exists,
            "destination_exists": dest_exists,
            "action": action,
            "files": files,
        }

    # -------------------------------------------------------------------------
    # Key generation
    # -------------------------------------------------------------------------

    @staticmethod
    def auto_generate_key(content: str) -> str:
        """Generate a slug key from the first 6 words of content.

        Lowercase, spaces→hyphens, strip punctuation, max 60 chars.
        """
        words = content.split()[:6]
        slug = "-".join(words).lower()
        slug = re.sub(r"[^a-z0-9\-]", "", slug)
        slug = re.sub(r"-+", "-", slug).strip("-")
        return slug[:60]

    @staticmethod
    def _normalize_key(key: str) -> str:
        """Normalize a user-provided key before applying the length cap."""
        return normalize_memory_key(key)

    @staticmethod
    def _sanitize_key(key: str) -> str:
        """Sanitize a user-provided key to prevent path traversal.

        Lowercase slugs only: [a-z0-9\\-], max 60 chars.
        Consistent with auto_generate_key() output format.
        """
        return normalize_memory_key(key)[:60]

    @classmethod
    def _vault_keys(cls, key: str) -> list[str]:
        """The keys a vault note may be stored under for a caller's ``key``, in lookup order.

        A vault key such as ``my--key`` is valid but does not survive the
        sanitiser, so it is tried as given first. ``is_cao_key`` admits no path.
        """
        sanitised = cls._sanitize_key(key)
        return [key, sanitised] if key != sanitised and is_cao_key(key) else [sanitised]

    @staticmethod
    def _key_was_truncated(key: str) -> bool:
        """Return whether sanitization discarded characters past the 60-char cap."""
        return memory_key_was_truncated(key)

    @staticmethod
    def _require_writable_key(key: str, *, approved_rule: bool = False) -> bool:
        from cli_agent_orchestrator.services.settings_service import get_approved_note_rulings

        approved = key in get_approved_note_rulings()
        if approved and not approved_rule:
            raise ValueError(
                f"{key} is an approved standing rule. Ask the operator to remove its key from "
                "memory.injection.note_rulings before retrying. To edit an approved native ruling, "
                "see docs/memory.md#approving-ruling-notes."
            )
        return approved

    # -------------------------------------------------------------------------
    # Path helpers
    # -------------------------------------------------------------------------

    def _get_project_dir(self, scope: str, scope_id: Optional[str]) -> Path:
        """Get the project-level directory that holds the wiki/ dir."""
        if scope == MemoryScope.GLOBAL.value:
            return self.base_dir / "global"
        # ``project`` scope uses the resolved cwd-hash as its container.
        # ``session`` and ``agent`` always live under the ``global``
        # container in Phase 1 — their scope_id is nested into the
        # wiki path (see get_wiki_path) for isolation, not into the
        # container directory.
        if scope == MemoryScope.PROJECT.value and scope_id:
            # ``scope_id`` is user/context-derived (project-identity slug,
            # override, or cwd hash). Validate it as a single safe path
            # segment and confine the container under the memory base via
            # realpath containment so a crafted scope_id cannot escape.
            return Path(safe_join_under_base(str(self.base_dir), scope_id, description="scope_id"))
        # ``federated`` is a machine-wide shared tier living in its own
        # top-level container, a sibling of ``global``.
        if scope == MemoryScope.FEDERATED.value:
            return self.base_dir / "federated"
        return self.base_dir / "global"

    def get_wiki_path(
        self, scope: str, scope_id: Optional[str], key: str, *, refuse_links: bool = False
    ) -> Path:
        """Get the path to a wiki topic file.

        The path is resolved, so for a link inside the store it is another file's.
        ``refuse_links`` raises ``ValueError`` then.

        For session and agent scopes, ``scope_id`` is nested into the
        path so that two sessions (or two agent profiles) with the same
        key do not collide on disk.

        Every user-derived segment (``scope``, ``scope_id``, ``key``) is
        validated as a single safe path component and the assembled path is
        confined under MEMORY_BASE_DIR via realpath containment, so a
        crafted value cannot traverse out of the memory base directory.
        """
        # Validate every user-derived segment as a single safe path
        # component up front. ``key`` is validated in its raw form (not just
        # the ``{key}.md`` filename) so empty/``.``/``..`` keys are rejected
        # rather than turning into benign-but-unintended filenames.
        validate_path_component(scope, "scope")
        validate_path_component(key, "key")
        if scope_id is not None:
            validate_path_component(scope_id, "scope_id")

        # Container segment: ``project`` scope keys off the scope_id;
        # session/agent memories live under the ``global`` container with
        # scope_id nested into the wiki path; federated is its own tier.
        if scope == MemoryScope.PROJECT.value and scope_id:
            container = scope_id
        elif scope == MemoryScope.FEDERATED.value:
            container = "federated"
        else:
            container = "global"

        if scope in (MemoryScope.SESSION.value, MemoryScope.AGENT.value) and scope_id:
            components = [container, "wiki", scope, scope_id, f"{key}.md"]
        else:
            components = [container, "wiki", scope, f"{key}.md"]

        path = Path(
            safe_join_under_base(
                str(self.base_dir), *components, description="memory path component"
            )
        )
        if refuse_links and path != Path(os.path.realpath(self.base_dir), *components):
            raise ValueError("a symbolic link is not moved; replace the link with the file itself")
        return path

    def get_index_path(self, scope: str, scope_id: Optional[str]) -> Path:
        """Get the path to the index.md file."""
        project_dir = self._get_project_dir(scope, scope_id)
        return project_dir / "wiki" / "index.md"

    # -------------------------------------------------------------------------
    # Store
    # -------------------------------------------------------------------------

    @staticmethod
    def _occurred_at_would_clamp(
        occurred_at: Optional[datetime],
        latest_section_at: Optional[datetime],
        now: datetime,
    ) -> bool:
        """D5 clamp decision, shared by ``store()`` and the OKF import dry-run.

        Clamp when ``occurred_at`` is in the future, or older than the
        topic's latest section timestamp (merges only — pass ``None`` for
        new topics). ``None`` ``occurred_at`` never clamps. Keeping this
        rule in one place guarantees the dry-run report cannot drift from
        what a real ``store()`` would do.
        """
        from cli_agent_orchestrator.services.memory_append import occurred_at_would_clamp

        return bool(occurred_at_would_clamp(occurred_at, latest_section_at, now))

    def _validate_store_request(
        self,
        content: str,
        scope: str,
        memory_type: str,
        key: Optional[str],
        tags: str,
        terminal_context: Optional[dict],
        *,
        _allow_provider_import: bool = False,
        _exact_key: bool = False,
    ) -> tuple[str, Optional[str], str]:
        if not _is_memory_enabled():
            raise MemoryDisabledError(MEMORY_DISABLED_MESSAGE)
        MemoryScope(scope)
        MemoryType(memory_type)
        if scope == MemoryScope.FEDERATED.value:
            from cli_agent_orchestrator.services.secret_gate import scan_for_secrets

            hit = scan_for_secrets(content)
            if hit:
                logger.warning("federated_secret_rejected")
                raise ValueError(f"federated write rejected: matched credential pattern {hit!r}")
        from cli_agent_orchestrator.services.memory_scoring import scope_write_allowed

        caller_scope = self.resolve_caller_scope(terminal_context)
        if not scope_write_allowed(caller_scope, scope):
            logger.warning(
                "cross_scope_store_rejected caller=%s target=%s key=%s",
                caller_scope,
                scope,
                key,
            )
            raise PermissionError(
                f"caller scope {caller_scope!r} may not write target scope {scope!r}"
            )
        scope_id = self.resolve_scope_id(scope, terminal_context)
        if scope == MemoryScope.PROJECT.value and scope_id is None:
            raise ValueError(
                "Cannot store project-scoped memory without a working "
                "directory. Pass terminal_context with 'cwd' set."
            )
        if scope == MemoryScope.SESSION.value and scope_id is None:
            raise ValueError(
                "Cannot store session-scoped memory without a session "
                "identifier. Pass terminal_context with 'session_name' "
                "or 'session' set."
            )
        if scope == MemoryScope.AGENT.value and scope_id is None:
            raw_profile = (terminal_context or {}).get("agent_profile")
            if raw_profile:
                from cli_agent_orchestrator.services.memory_role_family import role_family_scope_id

                if role_family_scope_id(raw_profile) == "":
                    raise ValueError(
                        "Cannot store agent-scoped memory: the agent's role-family identity could not be read"
                    )
            raise ValueError(
                "Cannot store agent-scoped memory without an agent "
                "profile. Pass terminal_context with 'agent_profile' set."
            )
        if key is None:
            key = self.auto_generate_key(content)
        elif not (_exact_key and is_cao_key(key)):
            key = self._sanitize_key(key)
        tags = normalize_memory_tags(tags)
        if (
            not _allow_provider_import
            and re.search(r"(?<![\w-])provider-import(?![\w-])", tags, re.I)
            and ("-->" in tags or len(tags.splitlines()) > 1)
        ):
            raise ValueError("tags cannot contain a provider-import header marker")
        return key, scope_id, tags

    async def store(
        self,
        content: str,
        scope: str = "project",
        memory_type: str = "project",
        key: Optional[str] = None,
        tags: str = "",
        terminal_context: Optional[dict] = None,
        occurred_at: Optional[datetime] = None,
        kind: Optional[str] = None,
        *,
        auto_supersede: bool = True,
        receipt_source_verified: bool = True,
        _restore_expected_content: Optional[str] = None,
        _approved_rule: bool = False,
        _allow_provider_import: bool = False,
        _background_compile: bool = True,
        _exact_key: bool = False,
        _replace_note: bool = False,
    ) -> Memory:
        """Store or update a memory. Upserts wiki file + index.md.

        Declared async for compatibility with async callers (MCP server, FastAPI).
        File I/O is synchronous; a future improvement would use aiofiles.

        ``occurred_at`` (archive import, #345 D5): optional original entry
        timestamp. ``None`` keeps today's behavior byte-identical. An
        in-order value (not in the future and, for an existing topic, not
        older than its latest section timestamp) is used verbatim for the
        ``## <ts>`` section heading (and ``created_at`` when the topic is
        new). An out-of-order or future value is CLAMPED: the heading uses
        now() — preserving the append-only contract that the last section
        is the latest — and the original timestamp is recorded as a first
        body line ``_Originally recorded: <ISO-ts>_``. The returned Memory
        sets ``timestamp_clamped=True`` when clamping happened so the
        importer can count it.

        Raises ``MemoryDisabledError`` when ``memory.enabled`` is False
        (U5 / SC-6) — no filesystem or SQLite writes happen.

        With ``memory.supersede.auto`` on in append mode, a changed entry under
        the same key is reported with a version-pinned undo hint. Other keys
        are never automatically superseded.
        ``auto_supersede=False`` skips that step (``restore()`` itself).

        ``_background_compile=False`` leaves out the LLM compile. A caller whose event loop
        ends with this call (``asyncio.run``) needs it: the loop would cancel the compile
        while its CLI is starting, and Python 3.12 then waits forever.

        ``_replace_note=True`` saves a new note in place of the native note with this key.
        The old note, its history and its records go only when the new file is in place.
        """
        key, scope_id, tags = self._validate_store_request(
            content,
            scope,
            memory_type,
            key,
            tags,
            terminal_context,
            _allow_provider_import=_allow_provider_import,
            _exact_key=_exact_key,
        )
        approved_key = self._require_writable_key(key, approved_rule=_approved_rule)
        validate_kind(kind)
        if approved_key and kind == "ruling" and not ruling_fits(content):
            raise ValueError(
                "approved ruling must be one line, at most 300 characters after normalization"
            )
        from cli_agent_orchestrator.services.memory_provider_import_policy import (
            PROVIDER_IMPORT_MARKER,
            has_provider_import_tag,
            is_provider_import,
        )
        from cli_agent_orchestrator.services.settings_service import get_vault_config
        from cli_agent_orchestrator.services.vault.binding import (
            NativeBinding,
            record_unmapped_project_write,
            resolve,
        )
        from cli_agent_orchestrator.services.vault.config import read_again

        mapped_meanwhile = (
            f"{key!r} was not saved: its scope was mapped to a vault meanwhile. Save it again."
        )
        vault_config = get_vault_config()
        if vault_config.enabled:
            scope_binding = resolve(scope, scope_id, vault_config=vault_config)
            if isinstance(scope_binding, VaultBinding):
                if _replace_note:
                    raise ValueError(mapped_meanwhile)
                if kind is not None:
                    raise ValueError("vault-mapped memories do not support kind; omit kind")
                if not _allow_provider_import and has_provider_import_tag(tags):
                    raise ValueError("provider-import is a reserved tag")
                vault = next(
                    (item for item in vault_config.vaults if item.id == scope_binding.vault_id),
                    None,
                )
                if vault is None:
                    raise ValueError(
                        f"vault binding references unknown vault {scope_binding.vault_id!r}"
                    )
                # Cancellation after dispatch means outcome unknown. The
                # thread-confined worker still commits or fails atomically and
                # releases the lock before it exits.
                stored = await _offload_vault_projection(
                    vault,
                    self._store_vault_memory,
                    content=content,
                    key=key,
                    memory_type=memory_type,
                    tags=tags,
                    terminal_context=terminal_context,
                    occurred_at=occurred_at,
                    binding=scope_binding,
                    vault_config=vault_config,
                )
                from cli_agent_orchestrator.services.settings_service import (
                    is_memory_receipt_enabled,
                )

                source_id = (terminal_context or {}).get("terminal_id")
                if source_id and receipt_source_verified and is_memory_receipt_enabled():
                    from cli_agent_orchestrator.services.memory_write_receipt import (
                        record_after_store,
                    )

                    try:
                        record_after_store(
                            source_id,
                            stored.key,
                            stored.scope,
                            "created" if stored.action == "created" else "updated",
                            None,
                            session_factory=self._get_db_session,
                        )
                    except Exception as exc:
                        from cli_agent_orchestrator.services.memory_write_receipt import (
                            mark_receipt_unavailable,
                        )

                        try:
                            mark_receipt_unavailable(
                                source_id, session_factory=self._get_db_session
                            )
                        except Exception:
                            logger.warning(
                                "Could not persist memory receipt failure marker", exc_info=True
                            )
                        raise MemoryReceiptPartialWriteError(
                            key=stored.key,
                            scope=stored.scope,
                            scope_id=stored.scope_id,
                            file_path=stored.file_path,
                        ) from exc
                return stored
            assert isinstance(scope_binding, NativeBinding)
            scope_id = scope_binding.scope_id
            if scope == MemoryScope.PROJECT.value:
                # Observational only: a native project can be legitimate, but this
                # makes a configured-map miss visible before native publication.
                record_unmapped_project_write(scope_id, vault_config=vault_config)

        self._assert_no_cross_tier_collision(
            key,
            scope,
            scope_id,
            target_source_kind="native",
        )
        now = datetime.now(timezone.utc)
        from cli_agent_orchestrator.services.memory_append import (
            MemoryAppendEntry,
            append_section,
        )
        from cli_agent_orchestrator.services.settings_service import (
            is_memory_state_replace_enabled,
        )

        wiki_path = self.get_wiki_path(scope, scope_id, key)
        wiki_path.parent.mkdir(parents=True, exist_ok=True)

        # Per-topic lock around the read-modify-write cycle. Without
        # this, two concurrent store() calls for the same
        # (scope, scope_id, key) can both read the old content and
        # then overwrite each other, losing one update. Mirrors the
        # .index.lock pattern in _update_index.
        topic_lock_path = wiki_path.parent / f".{wiki_path.stem}.lock"
        topic_lock_fd = open(topic_lock_path, "w")
        replaced_version = False
        note_replaced = False
        try:
            if _replace_note:
                _take_topic_lock(topic_lock_fd, wiki_path)
            else:
                fcntl.flock(topic_lock_fd, fcntl.LOCK_EX)
            again = read_again.set(True)
            try:
                vault_config = get_vault_config()
            finally:
                read_again.reset(again)
            if vault_config.enabled and isinstance(
                resolve(scope, scope_id, vault_config=vault_config), VaultBinding
            ):
                raise ValueError(mapped_meanwhile)
            approved_key = self._require_writable_key(key, approved_rule=_approved_rule)

            # Check if topic file already exists (upsert)
            is_update = wiki_path.exists() and not _replace_note
            if not is_update and approved_key and kind == "ruling" and not ruling_fits(content):
                raise ValueError(
                    "approved ruling must be one line, at most 300 characters after normalization"
                )
            if _allow_provider_import and is_update:
                raise MemoryImportConflict("provider import topic already exists")
            imported_update = False
            if not is_update and has_provider_import_tag(tags) and not _allow_provider_import:
                raise ValueError("provider-import is a reserved tag")
            if _restore_expected_content is not None and not is_update:
                raise MemoryRestoreConflict("topic removed before restore")
            memory_id = str(uuid.uuid4())
            created_at = now
            previous_kind: Optional[str] = None
            not_replaced = None
            state_topic = None
            unreadable_archive = ""

            if is_update:
                # Read existing file to get original created_at and id from comment
                existing_content = read_topic(wiki_path)
                state_topic = read_state_topic(existing_content)
                if is_unreadable_archive(existing_content):
                    unreadable_archive = archive_hint(existing_content)
                previous_kind = read_kind(existing_content)
                if kind is None and _restore_expected_content is None:
                    kind = previous_kind
                elif (
                    kind == "state"
                    and previous_kind != "state"
                    and _restore_expected_content is None
                    and is_memory_state_replace_enabled()
                ):
                    # As a state note, the next save would archive all its entries.
                    kind = previous_kind
                    not_replaced = (
                        f"Not replaced: this note has {f'kind {kind}' if kind else 'no kind'}, "
                        "not state. The text was added as a new entry and the note keeps its "
                        "kind. Save progress under a key of its own."
                    )
                if approved_key and kind == "ruling" and not ruling_fits(content):
                    raise ValueError(
                        "approved ruling must be one line, at most 300 characters after normalization"
                    )
                if not _allow_provider_import:
                    imported_header = _topic_header_match(existing_content.split("\n## ", 1)[0])
                    from cli_agent_orchestrator.clients.database import MemoryMetadataModel

                    with self._get_db_session() as db:
                        row = (
                            db.query(MemoryMetadataModel)
                            .filter_by(
                                key=key, scope=scope, scope_id=scope_id, source_kind="native"
                            )
                            .first()
                        )
                        imported_update = bool(
                            (
                                imported_header
                                and is_provider_import(
                                    imported_header.group("tags"), existing_content
                                )
                                and (row is None or row.source_provider == "claude_code")
                            )
                            or (
                                row
                                and row.source_provider == "claude_code"
                                and is_provider_import(row.tags, existing_content)
                            )
                        )
                    if imported_update:
                        if "-->" in tags or len(tags.splitlines()) > 1:
                            raise ValueError("imported memory tags cannot contain header breaks")
                        tags = normalize_memory_tags(
                            "provider-import,"
                            + ",".join(
                                part
                                for part in tags.split(",")
                                if part.lower() != "provider-import"
                            )
                        )
                    elif has_provider_import_tag(tags):
                        raise ValueError("provider-import is a reserved tag")
                if (
                    _restore_expected_content is not None
                    and existing_content != _restore_expected_content
                ):
                    raise MemoryRestoreConflict("topic changed before restore")
                if state_topic is not None:
                    existing_content = state_topic.header + "\n"
                old_header = _topic_header_match(existing_content.split("\n## ", 1)[0])
                # Try to extract original id
                id_match = re.search(r"<!-- id: ([a-f0-9\-]+)", existing_content)
                if id_match:
                    memory_id = id_match.group(1)
                # Extract original created_at (first section). Shared append
                # rendering extracts the latest section under this same lock.
                existing_ts = re.findall(
                    r"## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", existing_content
                )
                if existing_ts:
                    created_at = datetime.strptime(existing_ts[0], "%Y-%m-%dT%H:%M:%SZ").replace(
                        tzinfo=timezone.utc
                    )
                # Rewrite the header line so updated memory_type/tags stay
                # in sync with index.md (recall() reads the file header).
                new_header = (
                    f"<!-- id: {memory_id} | scope: {scope} | "
                    f"type: {memory_type} | tags: {tags} -->"
                )
                if old_header is not None:
                    existing_content = existing_content.replace(old_header.group(0), new_header, 1)
                else:
                    # A hand-edited header (a trailing space, or a line before
                    # the id line) is not a strict match: still rewrite it, but
                    # only in the preamble, never in an entry body.
                    preamble, separator, entries = existing_content.partition("\n## ")
                    existing_content = (
                        re.sub(
                            r"<!-- id: [a-f0-9\-]+ \| scope: [^|]+ \| type: [^|]+ \| tags: .*? -->",
                            lambda _match: new_header,
                            preamble,
                            count=1,
                        )
                        + separator
                        + entries
                    )

            if not is_update:
                existing_content = (
                    f"# {key}\n"
                    f"<!-- id: {memory_id} | scope: {scope} | "
                    f"type: {memory_type} | tags: {tags} -->\n"
                )
                if _allow_provider_import:
                    existing_content += PROVIDER_IMPORT_MARKER + "\n"
            if kind is not None or (is_update and _restore_expected_content is not None):
                existing_content = set_kind(existing_content, kind)
            from cli_agent_orchestrator.services.settings_service import (
                get_compile_mode,
                is_memory_auto_supersede_enabled,
            )

            replace_state = (
                kind == "state"
                and (not is_update or previous_kind == "state")
                and is_memory_state_replace_enabled()
            )
            if replace_state and unreadable_archive:
                raise ValueError(
                    f"{key!r} was not changed: CAO can't read its earlier texts. Repair their "
                    f"line in the note's file: {unreadable_archive} Or set "
                    "memory.state.replace to false: the save then adds the text as a new "
                    "entry and keeps that line."
                )
            if state_topic is None and replace_state:
                legacy = (
                    self._topic_sections(wiki_path.read_bytes().decode(), preserve=created_at)
                    if is_update
                    else []
                )
                live = [f"\n## {stamp}\n{body}\n" for stamp, body in legacy]
                first = legacy[0][0] if legacy else created_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                state_topic = StateTopic("", "", 0, first, live)
            append_input = existing_content
            if state_topic is not None:
                append_input = (
                    f"## {section_text(state_topic.live[-1])[0]}" if state_topic.live else ""
                )
            appended = append_section(
                append_input,
                MemoryAppendEntry(content=content, occurred_at=occurred_at, now=now),
            )
            new_content = appended.content
            timestamp = appended.section_at.strftime("%Y-%m-%dT%H:%M:%SZ")

            compile_mode = "llm"
            compile_mode_available = False
            try:
                compile_mode = get_compile_mode()
                compile_mode_available = True
            except Exception:
                pass
            state_undo = None
            replaced_at = None
            if state_topic is not None:
                replace_state = replace_state or (
                    _restore_expected_content is not None and previous_kind == kind == "state"
                )
                header = existing_content.split("\n## ", 1)[0].rstrip()
                if is_update and not state_topic.header:
                    markers = [
                        match.group(0).strip() for _, match in _version_header_metadata(header)
                    ]
                    # Lines typed by hand stay where they are. Only CAO's own lines are rewritten.
                    lines = _strip_version_preamble(existing_content).splitlines()
                    lines = [
                        line
                        for line in lines[: _version_header_end(lines)]
                        if not line.startswith("<!-- cao-kind: ")
                    ]
                    ids = [i for i, line in enumerate(lines) if line.startswith("<!-- id: ")]
                    if ids:
                        lines[ids[0]] = new_header
                    else:
                        lines = [*(lines or [f"# {key}"]), new_header]
                    header = set_kind("\n".join(lines) + "\n", kind).rstrip()
                    header += "".join("\n" + marker for marker in markers)
                elif not is_update:
                    state_topic.first = appended.section_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                if imported_update:
                    header = header.replace("\n" + PROVIDER_IMPORT_MARKER, "", 1)
                previous_stamp, previous_body = (
                    section_text(state_topic.live[-1]) if state_topic.live else ("", "")
                )
                unchanged = (
                    replace_state
                    and _restore_expected_content is None
                    and bool(state_topic.live)
                    and previous_body == appended.entry_body
                )
                track_append = (
                    not replace_state
                    and compile_mode == "append"
                    and is_memory_auto_supersede_enabled()
                    and state_topic.live
                    and not unreadable_archive
                    and self._strip_existing_see_also(previous_body).strip()
                    != self._strip_existing_see_also(appended.entry_body).strip()
                )
                if state_topic.live and not unchanged and (replace_state or track_append):
                    versions = state_topic.sections()
                    version = self._section_version(versions, len(versions) - 1, memory_id)
                    old_type = old_header.group("type").strip() if old_header else memory_type
                    old_tags = old_header.group("tags") if old_header else tags
                    metadata = self._render_version_metadata(
                        version, old_type, old_tags, previous_kind
                    )
                    # Only the text replaced last can be restored, so older lines have no use.
                    header = _strip_version_preamble(header + "\n## ").removesuffix("\n## ")
                    header = f"{header.rstrip()}\n<!-- memory-version: {metadata} -->"
                    if replace_state:
                        state_undo = SupersededMemory(
                            key=key,
                            scope=scope,
                            reason="state_replace",
                            undo=self._undo_hint(key, scope, version),
                        )
                    else:
                        replaced_at = version
                if imported_update:
                    header += "\n" + PROVIDER_IMPORT_MARKER
                if unchanged and _CANONICAL_ENTRY_HEADING_RE.fullmatch(f"## {previous_stamp}"):
                    # The save confirms the text, so its entry gets the new date: expiry reads
                    # the index, and a repair of the index reads the file. A heading that a
                    # person changed into other text stays.
                    state_topic.live[-1] = state_topic.live[-1].replace(
                        previous_stamp, timestamp, 1
                    )
                newest = None if unchanged else f"\n## {timestamp}\n{appended.entry_body}\n"
                new_content = state_topic.write(header, newest, replace_state)
                created_at = datetime.fromisoformat(state_topic.first)
            elif is_update and not is_memory_auto_supersede_enabled():
                new_content = _strip_version_preamble(new_content)
            if (
                state_topic is None
                and is_update
                and old_header is not None
                and compile_mode == "append"
                and is_memory_auto_supersede_enabled()
                and not any(
                    _COMPILED_MARKER_RE.fullmatch(line) for line in existing_content.splitlines()
                )
            ):
                old_sections = self._topic_sections(existing_content)
                if old_sections:
                    old_version = self._section_version(
                        old_sections, len(old_sections) - 1, memory_id
                    )
                    preamble = existing_content.split("\n## ", 1)[0]
                    retained = []
                    if not self._latest_version_replaced(new_content):
                        prior_index = len(old_sections) - 2
                        while prior_index >= 0 and (
                            self._strip_existing_see_also(old_sections[prior_index][1]).strip()
                            == self._strip_existing_see_also(old_sections[-1][1]).strip()
                        ):
                            prior_index -= 1
                        retained = [
                            match.group(0).strip()
                            for _, match in _version_header_metadata(preamble)
                            if prior_index >= 0
                            and self._metadata_for_version(
                                match.group(1),
                                self._section_version(old_sections, prior_index, memory_id),
                            )
                            is not None
                        ]
                    metadata = self._render_version_metadata(
                        old_version,
                        old_header.group("type").strip(),
                        old_header.group("tags"),
                        previous_kind,
                    )
                    preamble_end = new_content.find("\n## ")
                    if preamble_end != -1:
                        clean_content = _strip_version_preamble(new_content)
                        clean_preamble, _, clean_entries = clean_content.partition("\n## ")
                        marker = "\n".join([*retained, f"<!-- memory-version: {metadata} -->"])
                        header_lines = clean_preamble.splitlines(keepends=True)
                        header_end = sum(
                            len(line) for line in header_lines[: _version_header_end(header_lines)]
                        )
                        head = clean_preamble[:header_end]
                        if head and not head.endswith("\n"):
                            head += "\n"
                        new_content = (
                            head
                            + marker
                            + "\n"
                            + clean_preamble[header_end:]
                            + "\n## "
                            + clean_entries
                        )
            entry_body = appended.entry_body
            timestamp_clamped = appended.timestamp_clamped
            if not is_update:
                created_at = appended.first_section_at

            # Atomic write of the append version: write to tmp then os.replace.
            # This is always the immediate, durable result of store(). LLM
            # compaction (below) is deferred and rewrites the file later.
            #
            # CodeQL note (py/clear-text-storage-sensitive-data): this write is
            # flagged only because ``new_content`` embeds the topic ``key`` and
            # CodeQL's name-based heuristic classifies any variable named
            # ``key`` as a secret. It is a FALSE POSITIVE, not a leak: ``key``
            # is a user-authored topic slug (see ``_sanitize_key``), never a
            # credential. The memory wiki is intentionally human-readable
            # plaintext markdown — that is the product contract, and encrypting
            # it would defeat the feature (agents and humans read these files
            # directly). No secret is persisted here. Dismiss the alert as
            # "won't fix / by-design" in the Security tab with this rationale;
            # do NOT add encryption. As an additional safeguard, content
            # written to the machine-wide federated tier is screened by the
            # secret gate (``scan_for_secrets``) earlier in ``store()`` and
            # rejected if it matches a credential pattern.
            if is_update and approved_key and kind == "ruling":
                # A compiled topic pins its whole body, not just this entry,
                # so check what get_memory_context_v2 will pin after the append.
                pinned = self._parse_pinned_ruling(wiki_path, new_content, key)
                if pinned is not None and not ruling_fits(pinned.content):
                    raise ValueError(
                        "approved ruling must be one line, at most 300 characters after normalization"
                    )
            tmp_path = wiki_path.parent / f".{wiki_path.stem}.tmp"
            tmp_path.write_text(new_content, encoding="utf-8")
            os.replace(str(tmp_path), str(wiki_path))
            note_replaced = _replace_note
            replaced_version = (
                state_topic is None
                and is_update
                and old_header is not None
                and len(self._topic_sections(new_content))
                == len(self._topic_sections(existing_content)) + 1
                and self._latest_version_replaced(new_content)
            )
            sections = self._topic_sections(new_content) if replaced_version else []
            if sections:
                replaced_at = self._section_version(sections, len(sections) - 2, memory_id)
            superseded = (
                await self._auto_supersede(key, scope, scope_id, replaced_at, compile_mode)
                if auto_supersede
                else []
            )

            if state_undo is not None and auto_supersede:
                superseded = [state_undo]
                await self._record_supersede_history(
                    "memory_superseded",
                    key=key,
                    scope=scope,
                    scope_id=scope_id,
                    reason="state_replace",
                    superseded_by=key,
                )

            # LLM wiki compilation, deferred. A coding-agent CLI cold-starts in
            # tens of seconds — far too slow to block store() — so on an "llm"
            # mode UPDATE we schedule a background task that merges the article
            # and rewrites the file once the CLI returns. The append version
            # just written is the safe, byte-identical baseline; the background
            # compile only ever upgrades it (or no-ops on failure). A brand-new
            # topic is never compiled: the LLM has nothing to merge into and
            # would only regurgitate the canonical ``# {key}`` header.
            last_compiled_at: Optional[datetime] = None
            try:
                if (
                    _background_compile
                    and is_update
                    and compile_mode_available
                    and compile_mode == "llm"
                    and not approved_key
                    and not has_state_archive(new_content)
                ):
                    self._schedule_background_compile(
                        scope=scope,
                        scope_id=scope_id,
                        key=key,
                        # Pass the clamped entry_body (not raw content) so the
                        # LLM rewrite sees the "_Originally recorded:" provenance
                        # line when the timestamp was clamped.
                        new_entry=entry_body,
                        # Compile input is the PRE-append article — the append
                        # version just written already contains the new entry,
                        # so merging into it would feed the LLM a duplicate.
                        pre_append_content=existing_content,  # noqa: F821
                        newest_entry_at=timestamp,
                        # Concurrency token: the bytes this store() wrote. If
                        # the file differs when the compile finishes, a newer
                        # store won the race and the result is dropped.
                        expected_content=new_content,
                        provider_hint=(terminal_context or {}).get("provider"),
                    )
            except Exception as e:  # noqa: BLE001 — scheduling is best-effort
                logger.warning(f"wiki compile not scheduled (key={key}): {e}")

            # Update index.md
            action = "updated" if is_update else "created"
            try:
                self._update_index(
                    scope, scope_id, key, memory_type, tags, content, timestamp, action
                )
            except OSError as error:
                from cli_agent_orchestrator.services.settings_service import (
                    is_memory_receipt_enabled,
                )

                source_id = (terminal_context or {}).get("terminal_id")
                if source_id and receipt_source_verified and is_memory_receipt_enabled():
                    from cli_agent_orchestrator.services.memory_write_receipt import (
                        mark_receipt_unavailable,
                    )

                    try:
                        mark_receipt_unavailable(source_id, session_factory=self._get_db_session)
                    except Exception:
                        logger.warning(
                            "Could not persist memory receipt failure marker", exc_info=True
                        )
                partial_error = MemoryPartialWriteError(
                    key=key,
                    scope=scope,
                    scope_id=scope_id,
                    file_path=str(wiki_path),
                    completed_phases=["wiki"],
                )
                partial_error.superseded = superseded
                raise partial_error from error

            # Mirror metadata into SQLite. Token estimate is char-based
            # (len(content) / 4) — a coarse proxy used by the context-budget
            # planner; it differs from the word-based estimate written into
            # index.md, which is purely a human-readable hint.
            source_provider_in_ctx: Optional[str] = None
            source_terminal_id_in_ctx: Optional[str] = None
            if terminal_context:
                source_provider_in_ctx = terminal_context.get("provider")
                source_terminal_id_in_ctx = terminal_context.get("terminal_id")
            if imported_update:
                source_provider_in_ctx = "claude_code"
            try:
                from cli_agent_orchestrator.services.settings_service import (
                    is_memory_receipt_enabled,
                )

                receipt_op = None
                source_id = source_terminal_id_in_ctx
                if source_id and receipt_source_verified and is_memory_receipt_enabled():
                    receipt_op = (
                        "superseded" if superseded else "updated" if is_update else "created"
                    )
                if note_replaced:  # as for a forgotten note, nothing of it goes to the new one
                    self._delete_metadata(key, scope, scope_id)
                    self._purge_relationships(key, scope, scope_id)
                self._upsert_metadata(
                    key=key,
                    memory_type=memory_type,
                    scope=scope,
                    scope_id=scope_id,
                    file_path=str(wiki_path),
                    tags=tags,
                    source_provider=source_provider_in_ctx,
                    source_terminal_id=source_terminal_id_in_ctx,
                    preserve_provenance=imported_update,
                    token_estimate=len(content) // 4,
                    last_compiled_at=last_compiled_at,
                    receipt_op=receipt_op,
                    receipt_undo=superseded[0].undo if superseded else None,
                )
            except Exception as e:
                logger.error(
                    "Memory metadata SQLite upsert failed after durable writes "
                    "(key=%s scope=%s scope_id=%s)",
                    key,
                    scope,
                    scope_id,
                )
                partial_error = (
                    MemoryReceiptPartialWriteError if receipt_op else MemoryPartialWriteError
                )(
                    key=key,
                    scope=scope,
                    scope_id=scope_id,
                    file_path=str(wiki_path),
                    **({"completed_phases": ["wiki", "index"]} if receipt_op else {}),
                )
                partial_error.superseded = superseded
                if receipt_op and source_id:
                    from cli_agent_orchestrator.services.memory_write_receipt import (
                        mark_receipt_unavailable,
                    )

                    try:
                        mark_receipt_unavailable(source_id, session_factory=self._get_db_session)
                    except Exception:
                        logger.warning(
                            "Could not persist memory receipt failure marker", exc_info=True
                        )
                raise partial_error from e
            try:
                self._sync_content_link_edges(key, scope, scope_id, new_content)
            except Exception:  # noqa: BLE001 — derived edges are repairable
                logger.warning(
                    "Memory content-link sync deferred after durable write " "(scope=%s failed=1)",
                    scope,
                )
            try:
                from cli_agent_orchestrator.clients.database import engine as default_engine
                from cli_agent_orchestrator.services.memory_entities import sync_topic

                sync_topic(self._db_engine or default_engine, scope, scope_id, key, new_content)
            except Exception:  # noqa: BLE001 — projection is recoverable by repair
                logger.warning("Memory entity sync deferred after durable write (scope=%s)", scope)

            logger.info(f"Memory {action}: key={key} scope={scope} scope_id={scope_id}")
        finally:
            try:
                fcntl.flock(topic_lock_fd, fcntl.LOCK_UN)
            finally:
                topic_lock_fd.close()
            if note_replaced:
                self._blank_usage_receipts((key, scope, scope_id, "native"), replaced=True)

        source_provider = None
        source_terminal_id = None
        if terminal_context:
            source_provider = terminal_context.get("provider")
            source_terminal_id = terminal_context.get("terminal_id")
        if imported_update:
            source_provider = "claude_code"

        memory = Memory(
            id=memory_id,
            key=key,
            memory_type=memory_type,
            scope=scope,
            scope_id=scope_id,
            file_path=str(wiki_path),
            tags=tags,
            kind=kind,
            source_provider=source_provider,
            source_terminal_id=source_terminal_id,
            created_at=created_at,
            updated_at=now,
            content=content,
            action=action,
            timestamp_clamped=timestamp_clamped,
        )
        memory.superseded = superseded
        memory.not_replaced = not_replaced
        return memory

    # -------------------------------------------------------------------------
    # Automatic supersede with undo (#1335 change 5)
    # -------------------------------------------------------------------------

    def _topic_sections(
        self, text: str, *, preserve: Optional[datetime] = None
    ) -> list[tuple[str, str]]:
        """Dated entries in file order, with verbatim bodies for state history."""
        from cli_agent_orchestrator.services.settings_service import is_memory_parser_lenient

        if state := read_state_topic(text):
            return state.sections()
        compiled = False
        if preserve is not None:
            lines = _strip_version_preamble(text).splitlines(keepends=True)
            text = "".join(lines[_version_header_end(lines) :])
            first_line, _, below = text.partition("\n")
            compiled = bool(_COMPILED_MARKER_RE.fullmatch(first_line.removesuffix("\r")))
            if compiled:
                text = below.removeprefix("\r\n").removeprefix("\n")
        heading = (
            _CANONICAL_ENTRY_HEADING_RE if preserve is None else _ENTRY_HEADING_ANY_LINE_END_RE
        )
        matches = list(heading.finditer(text))
        if preserve is not None and (compiled or not matches):
            stamp = matches[0][1] if matches else preserve.strftime("%Y-%m-%dT%H:%M:%SZ")
            if compiled and matches and matches[0].start() == 0:
                text = text[matches[0].end() :].removeprefix("\n")
            line_end = f"{matches[0][2]}\n" if matches else "\n"
            return [(stamp, text.removesuffix(line_end))] if text else []
        if not matches and is_memory_parser_lenient():
            matches = list(_VERSION_SECTION_HEADING_RE.finditer(text))
        sections = []
        for index, match in enumerate(matches):
            has_next = index + 1 < len(matches)
            end = matches[index + 1].start() if has_next else len(text)
            body = text[match.end() : end]
            if preserve is None:
                body = body.strip()
            else:
                line_end = f"{match[2]}\n"
                body = body.removeprefix("\n").removesuffix(line_end * (2 if has_next else 1))
                if index == 0:
                    body = text[: match.start()] + body
            sections.append((match.group(1), body))
        return sections

    @staticmethod
    def _section_version(sections: list[tuple[str, str]], index: int, note_id: str) -> str:
        stamp, body = sections[index]
        return f"{stamp}#{index}:{hashlib.sha256(f'{note_id}:{body.strip()}'.encode()).hexdigest()[:12]}"

    @staticmethod
    def _render_version_metadata(
        version: str, memory_type: str, tags: str, kind: Optional[str] = None
    ) -> str:
        # Keep JSON rendering separate from the Markdown persister for the #737 guard.
        import json

        metadata = {"version": version, "type": memory_type, "tags": tags}
        if kind is not None:
            metadata["kind"] = kind
        return json.dumps(metadata, ensure_ascii=True)

    @staticmethod
    def _metadata_for_version(raw: str, version: str) -> Optional[dict[str, str]]:
        import json

        try:
            candidate = json.loads(raw)
        except ValueError:
            return None
        if (
            isinstance(candidate, dict)
            and candidate.get("version") == version
            and candidate.get("type") in {"user", "feedback", "project", "reference"}
            and isinstance(candidate.get("tags"), str)
        ):
            return candidate
        return None

    def _latest_version_replaced(self, text: str) -> bool:
        """True when the newest entry hides a different previous entry from recall."""
        if any(_COMPILED_MARKER_RE.fullmatch(line) for line in text.splitlines()):
            return False  # recall shows a compiled topic's whole body
        sections = self._topic_sections(text)
        return len(sections) >= 2 and (
            self._strip_existing_see_also(sections[-1][1]).strip()
            != self._strip_existing_see_also(sections[-2][1]).strip()
        )

    @staticmethod
    def _undo_hint(key: str, scope: str, version: str) -> str:
        return f"memory_restore(key={key!r}, scope={scope!r}, version={version!r})"

    async def _record_supersede_history(
        self,
        event: str,
        *,
        key: str,
        scope: str,
        scope_id: Optional[str],
        reason: str,
        superseded_by: str,
    ) -> None:
        """One content-free history line per supersede or undo (audit log)."""
        from cli_agent_orchestrator.services.audit_log import write_audit

        await write_audit(
            event,
            f"{reason} {event.removeprefix('memory_')}",
            key=key,
            scope=scope,
            scope_id=scope_id or "",
            reason=reason,
            superseded_by=superseded_by,
        )

    async def _auto_supersede(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
        replaced_at: Optional[str],
        compile_mode: str,
    ) -> list[SupersededMemory]:
        """Report a changed native entry, only while its history remains append-only."""
        from cli_agent_orchestrator.services.settings_service import (
            is_memory_auto_supersede_enabled,
        )

        if not is_memory_auto_supersede_enabled() or compile_mode != "append":
            return []
        superseded: list[SupersededMemory] = []
        if replaced_at:
            superseded.append(
                SupersededMemory(
                    key=key,
                    scope=scope,
                    reason="same_key",
                    undo=self._undo_hint(key, scope, replaced_at),
                )
            )
            await self._record_supersede_history(
                "memory_superseded",
                key=key,
                scope=scope,
                scope_id=scope_id,
                reason="same_key",
                superseded_by=key,
            )
        return superseded

    async def restore(
        self,
        key: str,
        scope: str = "project",
        terminal_context: Optional[dict] = None,
        version: Optional[str] = None,
        *,
        receipt_source_verified: bool = True,
        _conflict_retries: int = 2,
    ) -> dict[str, Any]:
        """Undo an automatic supersede of a native note (#1335 change 5).

        Restore the requested prior version under the same native key. A version
        can only replace its immediate successor, and repeated requests are no-ops.
        """
        if not _is_memory_enabled():
            raise MemoryDisabledError(MEMORY_DISABLED_MESSAGE)
        from cli_agent_orchestrator.services.settings_service import (
            get_compile_mode,
            is_memory_auto_supersede_enabled,
            is_memory_state_replace_enabled,
        )

        legacy_error = None
        if not is_memory_auto_supersede_enabled():
            legacy_error = {
                "success": False,
                "error_kind": "disabled",
                "error": "automatic supersede is off",
            }
        elif get_compile_mode() != "append":
            legacy_error = {
                "success": False,
                "error_kind": "llm_mode",
                "error": "restore requires append mode",
            }
        if legacy_error and not is_memory_state_replace_enabled():
            return legacy_error
        MemoryScope(scope)
        from cli_agent_orchestrator.services.memory_scoring import scope_write_allowed

        caller_scope = self.resolve_caller_scope(terminal_context)
        if not scope_write_allowed(caller_scope, scope):
            raise PermissionError(
                f"caller scope {caller_scope!r} may not write target scope {scope!r}"
            )
        canonical = self._vault_keys(key)[0]
        self._require_writable_key(canonical)
        scope_id = self.resolve_scope_id(scope, terminal_context)
        from cli_agent_orchestrator.services.settings_service import get_vault_config
        from cli_agent_orchestrator.services.vault.binding import resolve

        vault_config = get_vault_config()
        if vault_config.enabled:
            binding = resolve(scope, scope_id, vault_config=vault_config)
            if isinstance(binding, VaultBinding):
                return {
                    "success": False,
                    "error_kind": "vault_mapped",
                    "error": "restore requires a native memory",
                }
            scope_id = binding.scope_id
        not_found = {
            "success": False,
            "error_kind": "not_found",
            "error": f"memory not found: {canonical}",
        }
        if scope_id is None and scope not in {"global", "federated"}:
            return not_found
        wiki_path = self.get_wiki_path(scope, scope_id, canonical)
        if not wiki_path.is_file():
            return not_found
        if version is None:
            return {
                "success": False,
                "error_kind": "version_required",
                "error": "restore requires the exact version from the store undo hint",
            }

        text = read_topic(wiki_path)
        state = read_state_topic(text)
        if legacy_error and (state is None or read_kind(text) != "state"):
            return legacy_error
        sections = self._topic_sections(text)
        id_match = re.search(r"<!-- id: ([a-f0-9\-]+)", text)
        ordinal = version.partition("#")[2].partition(":")[0]
        if (
            id_match is None
            or not ordinal.isdecimal()
            or len(ordinal) > 10
            or int(ordinal) >= len(sections)
            or self._section_version(sections, int(ordinal), id_match.group(1)) != version
        ):
            return {
                "success": False,
                "error_kind": "version_not_found",
                "error": f"version not found: {version}",
            }
        index = int(ordinal)
        state_replacement = state is not None and index < state.earlier
        reason = "state_replace" if state_replacement else "same_key"
        metadata = None
        preamble = text.split("\n## ", 1)[0]
        for _, metadata_match in _version_header_metadata(preamble):
            metadata = metadata or self._metadata_for_version(metadata_match.group(1), version)
        header = _topic_header_match(preamble)
        if metadata is None and header is None:
            return {
                "success": False,
                "error_kind": "metadata_unavailable",
                "error": "cannot restore without version metadata or a valid topic header",
            }
        restored_body = sections[index][1]
        if state is None:
            restored_body = re.sub(r"^_Originally recorded: [^\n]+_\n?", "", restored_body).strip()
        latest_same = index < len(sections) - 1 and sections[-1][1] == restored_body
        if latest_same and (not state_replacement or index < len(sections) - 2):
            prior_index = len(sections) - 2
            while prior_index >= 0 and (
                self._strip_existing_see_also(sections[prior_index][1]).strip()
                == self._strip_existing_see_also(sections[-1][1]).strip()
            ):
                prior_index -= 1
            return {
                "success": True,
                "key": canonical,
                "scope": scope,
                "restored": "already_restored",
                "restored_from": version,
                **(
                    {
                        "reverse_undo": self._undo_hint(
                            canonical,
                            scope,
                            self._section_version(sections, prior_index, id_match.group(1)),
                        )
                    }
                    if header is not None and prior_index >= 0
                    else {}
                ),
            }
        if (
            (state_replacement and index != len(sections) - 2)
            or index >= len(sections) - 1
            or any(
                self._strip_existing_see_also(body).strip()
                != self._strip_existing_see_also(sections[index + 1][1]).strip()
                for _, body in sections[index + 1 :]
            )
        ):
            return {
                "success": False,
                "error_kind": "stale_version",
                "error": f"version is not the immediately previous entry: {version}",
            }
        if state is None and (
            any(_COMPILED_MARKER_RE.fullmatch(line) for line in text.splitlines())
            or (
                self._strip_existing_see_also(sections[index][1]).strip()
                == self._strip_existing_see_also(sections[index + 1][1]).strip()
            )
        ):
            return {
                "success": False,
                "error_kind": "nothing_to_restore",
                "error": f"memory has no superseded version to restore: {canonical}",
            }
        try:
            await self.store(
                restored_body,
                scope=scope,
                memory_type=(
                    metadata["type"]
                    if metadata
                    else (header.group("type").strip() if header else "project")
                ),
                key=canonical,
                tags=metadata["tags"] if metadata else (header.group("tags") if header else ""),
                kind=metadata.get("kind") if metadata else read_kind(text),
                terminal_context=terminal_context,
                auto_supersede=False,
                receipt_source_verified=receipt_source_verified,
                _restore_expected_content=text,
                _approved_rule=False,
                _exact_key=True,
            )
        except MemoryRestoreConflict:
            if _conflict_retries > 0:
                return await self.restore(
                    key,
                    scope=scope,
                    terminal_context=terminal_context,
                    version=version,
                    receipt_source_verified=receipt_source_verified,
                    _conflict_retries=_conflict_retries - 1,
                )
            return {
                "success": False,
                "error_kind": "stale_version",
                "error": "topic changed before restore",
            }
        except MemoryPartialWriteError as error:
            if header is not None:
                error.reverse_undo = self._undo_hint(
                    canonical,
                    scope,
                    self._section_version(sections, len(sections) - 1, id_match.group(1)),
                )
            await self._record_supersede_history(
                "memory_supersede_undone",
                key=canonical,
                scope=scope,
                scope_id=scope_id,
                reason=reason,
                superseded_by=canonical,
            )
            raise
        await self._record_supersede_history(
            "memory_supersede_undone",
            key=canonical,
            scope=scope,
            scope_id=scope_id,
            reason=reason,
            superseded_by=canonical,
        )
        return {
            "success": True,
            "key": canonical,
            "scope": scope,
            "restored": "previous_version",
            "restored_from": version,
            "metadata_restored": metadata is not None,
            **(
                {
                    "reverse_undo": self._undo_hint(
                        canonical,
                        scope,
                        self._section_version(sections, len(sections) - 1, id_match.group(1)),
                    )
                }
                if header is not None
                else {}
            ),
        }

    def _store_vault_memory(
        self,
        *,
        content: str,
        key: str,
        memory_type: str,
        tags: str,
        terminal_context: Optional[dict],
        occurred_at: Optional[datetime],
        binding: VaultBinding,
        vault_config,
    ) -> Memory:
        """Publish a mapped memory through the managed vault writer only."""
        from cli_agent_orchestrator.clients.database import (
            VAULT_NOTE_SCOPE_ID_SENTINEL,
            VaultNoteModel,
        )
        from cli_agent_orchestrator.services.memory_append import MemoryAppendEntry
        from cli_agent_orchestrator.services.vault.reconcile import reconcile
        from cli_agent_orchestrator.services.vault.vault_lock import (
            VAULT_PROJECTION_LOCK_INTERACTIVE_TIMEOUT_S,
            vault_projection_lock,
        )
        from cli_agent_orchestrator.services.vault.writer import (
            VaultWriteConflictError,
            write_managed_note,
        )

        if not binding.writable:
            from cli_agent_orchestrator.services.vault.binding import (
                record_non_writable_write_refusal,
            )

            record_non_writable_write_refusal(binding.vault_id)
            raise ValueError(f"vault mapping {binding.mapping.folder!r} is not writable")
        if not binding.index:
            raise ValueError(f"vault mapping {binding.mapping.folder!r} is not indexed")
        vault = next((item for item in vault_config.vaults if item.id == binding.vault_id), None)
        if vault is None:
            raise ValueError(f"vault binding references unknown vault {binding.vault_id!r}")
        with vault_projection_lock(
            vault,
            timeout=VAULT_PROJECTION_LOCK_INTERACTIVE_TIMEOUT_S,
        ):
            if binding.scope == MemoryScope.AGENT.value:
                from cli_agent_orchestrator.services.vault.reader import (
                    _resolve_injection_policy,
                )

                policy = _resolve_injection_policy(
                    False,
                    consumer="explicit_recall",
                    terminal_id=(terminal_context or {}).get("terminal_id"),
                )
                if policy.is_curator is not False:
                    raise PermissionError(
                        "agent-scoped vault writes require a positively identified "
                        "non-curator requester"
                    )
            self._assert_no_cross_tier_collision(
                key,
                binding.scope,
                binding.scope_id,
                target_source_kind="vault",
                binding=binding,
                vault=vault,
            )
            stored_scope_id = (
                binding.scope_id if binding.scope_id is not None else VAULT_NOTE_SCOPE_ID_SENTINEL
            )
            with self._get_db_session() as db:
                note = (
                    db.query(VaultNoteModel)
                    .filter(
                        VaultNoteModel.vault_id == binding.vault_id,
                        VaultNoteModel.scope == binding.scope,
                        VaultNoteModel.scope_id == stored_scope_id,
                        VaultNoteModel.cao_key == key,
                    )
                    .one_or_none()
                )
                managed_relpath = f"{vault.managed_folder}/{key}.md"
                if note is not None and note.vault_relpath != managed_relpath:
                    raise VaultWriteConflictError(
                        f"key {key!r} is already minted by {note.vault_relpath!r} in this mapping; "
                        "choose another key or rename that note"
                    )
                expected_content_sha256 = note.content_sha256 if note is not None else None

            def refresh_projection(_path: str) -> None:
                reconcile(vault, apply=True)

            write = write_managed_note(
                vault=vault,
                binding=binding,
                key=key,
                body=None,
                cao={"type": memory_type},
                frontmatter={"tags": tags} if tags else None,
                expected_content_sha256=expected_content_sha256,
                refresh=refresh_projection,
                mode="append",
                entry=MemoryAppendEntry(
                    content=content,
                    occurred_at=occurred_at,
                    now=datetime.now(timezone.utc),
                ),
            )
        now = datetime.now(timezone.utc)
        return Memory(
            id=str(uuid.uuid4()),
            key=key,
            memory_type=memory_type,
            scope=binding.scope,
            scope_id=binding.scope_id,
            file_path=write.path,
            tags=tags,
            source_provider=(terminal_context or {}).get("provider"),
            source_terminal_id=(terminal_context or {}).get("terminal_id"),
            created_at=write.first_section_at or now,
            updated_at=now,
            content=content,
            source_kind="vault",
            source_path=os.path.relpath(write.path, binding.root).replace(os.sep, "/"),
            action="updated" if expected_content_sha256 is not None else "created",
            timestamp_clamped=write.timestamp_clamped,
        )

    def _assert_no_cross_tier_collision(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
        *,
        target_source_kind: Literal["native", "vault"],
        binding: Optional[VaultBinding] = None,
        vault: Any = None,
    ) -> None:
        """Refuse a write that would create same-key native and vault memories."""
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        other_source_kind = "vault" if target_source_kind == "native" else "native"
        with self._get_db_session() as db:
            existing = (
                db.query(MemoryMetadataModel)
                .filter(
                    MemoryMetadataModel.key == key,
                    MemoryMetadataModel.scope == scope,
                    MemoryMetadataModel.source_kind == other_source_kind,
                    (
                        MemoryMetadataModel.scope_id == scope_id
                        if scope_id is not None
                        else MemoryMetadataModel.scope_id.is_(None)
                    ),
                )
                .first()
            )
        native_file_exists = (
            target_source_kind == "vault" and self.get_wiki_path(scope, scope_id, key).exists()
        )
        if (
            target_source_kind == "vault"
            and (existing is not None or native_file_exists)
            and binding is not None
            and vault is not None
            and self._migration_receipt_allows_vault_write(
                key,
                scope,
                scope_id,
                binding=binding,
                vault=vault,
            )
        ):
            return
        if existing is not None:
            raise ValueError(
                f"memory key {key!r} already exists in the {other_source_kind} store "
                f"for {scope!r}; resolve the cross-tier collision before writing"
            )
        if native_file_exists:
            raise ValueError(
                f"memory key {key!r} already exists in the native store "
                f"for {scope!r}; resolve the cross-tier collision before writing"
            )

    def _migration_receipt_allows_vault_write(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
        *,
        binding: VaultBinding,
        vault: Any,
    ) -> bool:
        """Validate the exact source snapshot and target identity for one exemption."""
        from cli_agent_orchestrator.clients.database import (
            VAULT_NOTE_SCOPE_ID_SENTINEL,
            VaultMigrationReceiptModel,
        )
        from cli_agent_orchestrator.services.vault.status import (
            migration_receipt_write_guard_reason,
        )

        stored_scope_id = scope_id or VAULT_NOTE_SCOPE_ID_SENTINEL
        if binding.vault_id != vault.id:
            return False
        with self._get_db_session() as db:
            receipts = (
                db.query(VaultMigrationReceiptModel)
                .filter(
                    VaultMigrationReceiptModel.scope == scope,
                    VaultMigrationReceiptModel.scope_id == stored_scope_id,
                    VaultMigrationReceiptModel.cao_key == key,
                    VaultMigrationReceiptModel.status == "active",
                )
                .all()
            )
            return any(
                migration_receipt_write_guard_reason(
                    db,
                    receipt,
                    vault,
                    memory_base_dir=Path(self.base_dir),
                )
                is None
                for receipt in receipts
            )

    def _native_identity_is_migration_dormant(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
    ) -> bool:
        """Return receipt dormancy plus current exclusion/index policy."""
        from cli_agent_orchestrator.services.memory_injection_v2 import batch_dormancy_checked

        if batch_dormancy_checked.get():
            return False
        from cli_agent_orchestrator.clients.database import (
            VAULT_NOTE_SCOPE_ID_SENTINEL,
            VaultExclusionModel,
            VaultMigrationReceiptModel,
        )
        from cli_agent_orchestrator.services.settings_service import get_vault_config
        from cli_agent_orchestrator.services.vault.boundary import (
            is_excluded_relpath,
            is_supported_relpath,
        )

        stored_scope_id = scope_id or VAULT_NOTE_SCOPE_ID_SENTINEL
        with self._get_db_session() as db:
            receipts = (
                db.query(VaultMigrationReceiptModel.receipt_id)
                .filter(
                    VaultMigrationReceiptModel.scope == scope,
                    VaultMigrationReceiptModel.scope_id == stored_scope_id,
                    VaultMigrationReceiptModel.cao_key == key,
                )
                .all()
            )
            if not receipts:
                return False
            receipt_rows = (
                db.query(VaultMigrationReceiptModel)
                .filter(VaultMigrationReceiptModel.receipt_id.in_([item[0] for item in receipts]))
                .all()
            )
            if any(receipt.status == "active" for receipt in receipt_rows):
                return True
            for receipt in receipt_rows:
                exclusion = db.get(
                    VaultExclusionModel,
                    {
                        "vault_id": receipt.vault_id,
                        "scope": receipt.scope,
                        "scope_id": receipt.scope_id,
                        "cao_key": receipt.cao_key,
                    },
                )
                if exclusion is not None:
                    return True
        try:
            load_vault_config = cast(Callable[[], "VaultConfig"], get_vault_config)
            config = load_vault_config()
        except Exception:
            return False
        for receipt in receipt_rows:
            vault = next((item for item in config.vaults if item.id == receipt.vault_id), None)
            if vault is None:
                continue
            if not is_supported_relpath(receipt.managed_relpath):
                return True
            if is_excluded_relpath(receipt.managed_relpath, vault.exclude):
                return True
            for mapping in vault.mappings:
                in_mapping = (
                    receipt.managed_relpath == mapping.folder
                    or receipt.managed_relpath.startswith(f"{mapping.folder}/")
                )
                mapping_scope_id = mapping.scope_id or VAULT_NOTE_SCOPE_ID_SENTINEL
                if (
                    in_mapping
                    and mapping.scope == receipt.scope
                    and mapping_scope_id == receipt.scope_id
                    and not mapping.index
                ):
                    return True
        return False

    # -------------------------------------------------------------------------
    # Deferred LLM compaction
    # -------------------------------------------------------------------------

    def _schedule_background_compile(
        self,
        *,
        scope: str,
        scope_id: Optional[str],
        key: str,
        new_entry: str,
        pre_append_content: str,
        newest_entry_at: Optional[str],
        expected_content: str,
        provider_hint: Optional[str],
    ) -> None:
        """Fire-and-forget the LLM compaction for one topic.

        Runs on the event loop when store() is awaited inside one (the API
        server), else on a worker thread for synchronous callers (CLI, tests).
        Never blocks store() and never raises into it.

        Debounce: at most one compile in flight per (scope, scope_id, key).
        A store that arrives while one is running is skipped — its content is
        already durable in the append version, and the racing compile's
        stale-check will drop the old result, so nothing is lost except a
        CLI invocation we'd have discarded anyway.
        """
        topic_token = (scope, scope_id, key)
        with self._compile_inflight_lock:
            if topic_token in self._compile_inflight:
                logger.debug(f"compile already in flight, skipping (key={key})")
                return
            self._compile_inflight.add(topic_token)

        async def _guarded() -> None:
            try:
                await self._run_background_compile(
                    scope=scope,
                    scope_id=scope_id,
                    key=key,
                    new_entry=new_entry,
                    pre_append_content=pre_append_content,
                    newest_entry_at=newest_entry_at,
                    fallback_updated_at=None,
                    expected_content=expected_content,
                    provider_hint=provider_hint,
                )
            finally:
                with self._compile_inflight_lock:
                    self._compile_inflight.discard(topic_token)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        coro_factory = _guarded
        if loop is not None:
            try:
                task = loop.create_task(coro_factory())
                # Hold a reference so the task is not garbage-collected mid-run.
                self._compile_tasks.add(task)
                task.add_done_callback(self._compile_tasks.discard)
                return
            except Exception as e:  # noqa: BLE001
                logger.debug(f"background compile create_task failed (key={key}): {e}")
        # No running loop: drain on a daemon thread so the CLI subprocess does
        # not block the synchronous caller.
        try:
            threading.Thread(
                target=lambda: asyncio.run(coro_factory()),
                name=f"cao-compile-{key}",
                daemon=True,
            ).start()
        except Exception as e:  # noqa: BLE001
            logger.debug(f"background compile thread failed (key={key}): {e}")

    async def _run_background_compile(
        self,
        *,
        scope: str,
        scope_id: Optional[str],
        key: str,
        new_entry: str,
        pre_append_content: str,
        newest_entry_at: Optional[str],
        fallback_updated_at: Optional[str],
        expected_content: str,
        provider_hint: Optional[str],
    ) -> str:
        """Compile one topic via the CLI and write the result back if unchanged.

        The LLM merges ``new_entry`` into ``pre_append_content`` (the article
        as it stood BEFORE the append) — the on-disk file already contains the
        appended entry, so compiling from the file would feed a duplicate.
        The manual sweep (``compact``) passes the whole on-disk article as
        ``pre_append_content`` with an empty ``new_entry`` instead.

        Optimistic concurrency: the file must still hold ``expected_content``
        (the bytes the scheduling store() wrote) when the compile finishes,
        otherwise a newer store() won the race and this result is dropped.

        Returns a status string ("applied", "stale", "error", "refused:approved_rule",
        "error:approval_settings", or "fallback:<reason>") — background callers ignore it;
        the sweep reports it.
        """
        from cli_agent_orchestrator.services.settings_service import (
            get_approved_note_rulings,
        )

        try:
            approved = key in get_approved_note_rulings()
        except ValueError:
            return "error:approval_settings"
        if approved:
            return "refused:approved_rule"
        from cli_agent_orchestrator.services.settings_service import is_memory_state_replace_enabled

        if has_state_archive(expected_content) or (
            read_kind(expected_content) == "state" and is_memory_state_replace_enabled()
        ):
            return "refused:state_history"
        from cli_agent_orchestrator.services import wiki_compiler
        from cli_agent_orchestrator.services.settings_service import (
            get_compile_timeout_s,
            is_memory_content_links_enabled,
        )

        def _audit(event_type: str, summary: str, **fields: str) -> None:
            try:
                from cli_agent_orchestrator.services.audit_log import write_audit_nowait

                write_audit_nowait(event_type, summary, key=key, **fields)
            except ImportError:
                pass
            except Exception as e:  # noqa: BLE001
                logger.debug(f"compile audit write failed (key={key}): {e}")

        wiki_path = self.get_wiki_path(scope, scope_id, key)
        content_links_enabled = is_memory_content_links_enabled()
        authored_lines = (
            self._authored_see_also_lines(pre_append_content, new_entry)
            if content_links_enabled
            else []
        )
        model_existing = (
            self._strip_existing_see_also(pre_append_content)
            if content_links_enabled
            else pre_append_content
        )
        model_existing = _strip_version_preamble(model_existing)
        model_entry = (
            self._strip_existing_see_also(new_entry) if content_links_enabled else new_entry
        )

        try:
            result = await wiki_compiler.compile(
                model_existing,
                model_entry,
                topic_key=key,
                timeout_s=get_compile_timeout_s(),
                provider_hint=provider_hint,
                newest_entry_at=newest_entry_at,
                fallback_updated_at=fallback_updated_at,
            )
        except Exception as e:  # noqa: BLE001 — compile is best-effort
            logger.warning(f"background wiki compile failed (key={key}): {e}")
            _audit("compile_error", "background compile raised")
            return "error"

        if not result.used_llm:
            _audit(
                "compile_fallback",
                f"compile fell back: {result.fallback_reason}",
                fallback_reason=str(result.fallback_reason or ""),
                elapsed_ms=str(result.elapsed_ms),
            )
            return f"fallback:{result.fallback_reason}"

        compiled_content = result.compiled_content
        if read_kind(expected_content) is not None:
            try:
                compiled_content = set_kind(compiled_content, read_kind(expected_content))
            except ValueError:
                logger.warning("background wiki compile lost id line (key=%s)", key)
                _audit("compile_error", "compiled topic lost id line")
                return "error"

        # Second-pass cross-reference detection (See-Also). Only runs when
        # the first pass actually used the LLM — append mode and fallbacks
        # never reach this point. Failure is silent (non-blocking promise).
        # ``related_keys_value`` stays None on never-attempted/error so the
        # metadata upsert leaves any prior value intact; ``""`` on
        # success-with-empty is written (prevents endless retries).
        related_keys_value: Optional[str] = None
        see_also_targets: list[str] = []
        try:
            cands = self._candidate_keys_for_topic(scope, scope_id, key)
            related_result = await wiki_compiler.find_related(
                compiled_content,
                candidate_keys=cands,
                topic_key=key,
                timeout_s=get_compile_timeout_s(),
                provider_hint=provider_hint,
            )
            if related_result.used_llm:
                # Marker write FIRST (ADR-4 / reviewer Finding 4): related_keys
                # stays the compiler's computation-state marker.
                related_keys_value = ",".join(related_result.related_keys)
                # Route the compiler's relationship set through the single service
                # (FR-3.1), best-effort and AFTER the marker so a service failure
                # never loses the marker. Producer-scoped: replaces only this
                # source's (origin=compiler, type=relates_to) edges — human/lint/
                # legacy edges are preserved (principle 6). Passes the FULL set.
                see_also_targets = list(related_result.related_keys)
                try:
                    from cli_agent_orchestrator.services.memory_relationship_service import (
                        EdgeInput,
                        MemoryRelationshipService,
                    )

                    rel_svc = MemoryRelationshipService()
                    rel_svc.replace_set(
                        scope,
                        scope_id,
                        key,
                        "compiler",
                        "relates_to",
                        [EdgeInput(target_key=t) for t in related_result.related_keys],
                    )
                    # ## See Also is a pure projection of ACTIVE relates_to edges
                    # (FR-4.1) — so it reflects human-authored edges too, not just
                    # the compiler's set. Fall back to the compiler set if the
                    # store read fails.
                    try:
                        see_also_targets = rel_svc.active_targets(
                            scope, scope_id, key, type="relates_to"
                        )
                    except Exception:  # noqa: BLE001
                        pass
                except Exception as e:  # noqa: BLE001 — non-blocking; marker already written
                    logger.warning(f"relationship replace_set (compiler) failed, ignoring: {e}")
            else:
                logger.info("find_related_fallback reason=%s", related_result.fallback_reason)
            _audit(
                "find_related_completed",
                f"related: {len(related_result.related_keys)} keys",
                n_related=str(len(related_result.related_keys)),
                used_llm=str(related_result.used_llm).lower(),
            )
        except Exception as e:  # noqa: BLE001 — non-blocking promise
            logger.warning(f"find_related raised, ignoring: {e}")

        if content_links_enabled:
            from cli_agent_orchestrator.services.memory_content_links import (
                extract_content_link_targets,
            )

            authored_targets = set(
                extract_content_link_targets(
                    "## See Also\n" + "\n".join(authored_lines),
                    self._sanitize_key,
                    scope,
                    scope_id=scope_id,
                )
            )
        else:
            authored_targets = set()
        if not content_links_enabled and (
            self._has_trailing_see_also_heading(pre_append_content + "\n" + new_entry)
            or self._has_trailing_see_also_heading(compiled_content)
        ):
            see_also = self._render_see_also(
                see_also_targets, topic_scope=scope, topic_scope_id=scope_id
            )
            if see_also:
                compiled_content = self._strip_exact_see_also(compiled_content)
                compiled_content = compiled_content.rstrip("\n") + "\n\n" + see_also
            else:
                compiled_content = self._strip_exact_see_also(compiled_content, generated_only=True)
        elif authored_lines or see_also_targets:
            see_also = self._render_see_also(
                [target for target in see_also_targets if target not in authored_targets],
                topic_scope=scope,
                topic_scope_id=scope_id,
            )
            stripped = self._strip_existing_see_also(compiled_content)
            if authored_lines:
                rendered = ["## See Also", *authored_lines]
                if see_also:
                    rendered.extend(see_also.splitlines()[1:])
                compiled_content = stripped + "\n" + "\n".join(rendered) + "\n"
            else:
                compiled_content = stripped + "\n" + see_also if see_also else stripped

        topic_lock_path = wiki_path.parent / f".{wiki_path.stem}.lock"
        try:
            topic_lock_fd = open(topic_lock_path, "w")
        except OSError:
            return "error"
        try:
            fcntl.flock(topic_lock_fd, fcntl.LOCK_EX)
            try:
                approved = key in get_approved_note_rulings()
            except ValueError:
                return "error:approval_settings"
            if approved:
                return "refused:approved_rule"
            # Drop the result if a concurrent store() changed the file.
            try:
                current = read_topic(wiki_path)
            except OSError:
                return "error"
            if current != expected_content:
                logger.info(f"background compile stale, dropping (key={key})")
                _audit("compile_stale_dropped", "newer store won the race")
                return "stale"
            tmp_path = wiki_path.parent / f".{wiki_path.stem}.compile.tmp"
            tmp_path.write_text(compiled_content, encoding="utf-8")
            os.replace(str(tmp_path), str(wiki_path))
            try:
                self._upsert_metadata(
                    key=key,
                    memory_type=self._memory_type_from_file(compiled_content),
                    scope=scope,
                    scope_id=scope_id,
                    file_path=str(wiki_path),
                    tags=self._tags_from_file(compiled_content),
                    source_provider=None,
                    source_terminal_id=None,
                    token_estimate=len(compiled_content) // 4,
                    last_compiled_at=datetime.now(timezone.utc),
                    related_keys=related_keys_value,
                    preserve_provenance=True,
                )
            except Exception as e:  # noqa: BLE001
                logger.debug(f"compile metadata stamp failed (key={key}): {e}")
            logger.info(f"background compile applied (key={key})")
            _audit(
                "compile_completed",
                "compile used_llm=true",
                used_llm="true",
                elapsed_ms=str(result.elapsed_ms),
            )
            return "applied"
        finally:
            try:
                fcntl.flock(topic_lock_fd, fcntl.LOCK_UN)
            finally:
                topic_lock_fd.close()

    async def compact(
        self,
        scope: str = "global",
        scope_id: Optional[str] = None,
        key: Optional[str] = None,
        terminal_context: Optional[dict] = None,
        *,
        source_kind: str = "native",
    ) -> dict:
        """Manually compact wiki topics via the LLM compiler (repair sweep).

        Catches every topic the fire-and-forget background path missed —
        dropped daemon threads, timeouts, stale races. A topic needs
        compaction when its metadata row has ``last_compiled_at`` NULL or
        older than ``updated_at``. With ``key`` set, compacts that single
        topic unconditionally.

        Runs compiles sequentially (one CLI process at a time) and AWAITS
        them — this is the explicit, interactive path, not the deferred one.
        Returns ``{key: status}`` per topic plus a ``_summary`` count, and ``_hints``
        for topics refused because of a line that may be only an example.
        """
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        valid_scopes = {s.value for s in MemoryScope}
        if scope not in valid_scopes:
            raise ValueError(f"scope must be one of {valid_scopes}, got '{scope}'")
        provider_hint = (terminal_context or {}).get("provider")

        candidates: list = []
        try:
            with self._get_db_session() as db:
                q = db.query(MemoryMetadataModel).filter(
                    MemoryMetadataModel.scope == scope,
                    MemoryMetadataModel.source_kind == source_kind,
                )
                if scope_id is not None:
                    q = q.filter(MemoryMetadataModel.scope_id == scope_id)
                if key is not None:
                    q = q.filter(MemoryMetadataModel.key == self._sanitize_key(key))
                for row in q.all():
                    if key is None and row.last_compiled_at is not None:
                        last_compiled = row.last_compiled_at
                        updated = row.updated_at
                        if last_compiled.tzinfo is None:
                            last_compiled = last_compiled.replace(tzinfo=timezone.utc)
                        if updated.tzinfo is None:
                            updated = updated.replace(tzinfo=timezone.utc)
                        if last_compiled >= updated:
                            continue
                    row_updated = row.updated_at
                    if row_updated is not None:
                        if row_updated.tzinfo is None:
                            row_updated = row_updated.replace(tzinfo=timezone.utc)
                        else:
                            row_updated = row_updated.astimezone(timezone.utc)
                        fallback_updated_at = row_updated.strftime("%Y-%m-%dT%H:%M:%SZ")
                    else:
                        fallback_updated_at = None
                    candidates.append((row.key, row.scope_id, fallback_updated_at))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"compact: candidate query failed: {e}")
            return {"_summary": {"error": str(e)}}

        results: dict = {}
        hints: dict = {}
        for topic_key, topic_scope_id, fallback_updated_at in candidates:
            wiki_path = self.get_wiki_path(scope, topic_scope_id, topic_key)
            try:
                article = read_topic(wiki_path)
            except OSError:
                results[topic_key] = "missing-file"
                continue
            # Whole-article compaction: the article is the input, no new
            # entry. The optimistic-concurrency token is the article itself.
            results[topic_key] = await self._run_background_compile(
                scope=scope,
                scope_id=topic_scope_id,
                key=topic_key,
                new_entry="",
                pre_append_content=article,
                newest_entry_at=None,
                fallback_updated_at=fallback_updated_at,
                expected_content=article,
                provider_hint=provider_hint,
            )
            if results[topic_key] == "refused:state_history" and is_unreadable_archive(article):
                hints[topic_key] = archive_hint(article)

        summary: dict = {}
        for status in results.values():
            summary[status] = summary.get(status, 0) + 1
        results["_summary"] = summary
        if hints:
            results["_hints"] = hints
        return results

    @staticmethod
    def _memory_type_from_file(content: str) -> str:
        m = re.search(r"<!-- id: [a-f0-9\-]+ \| scope: [^|]+ \| type: ([^|]+) \|", content)
        return m.group(1).strip() if m else "reference"

    @staticmethod
    def _tags_from_file(content: str) -> str:
        preamble = content.split("\n## ", 1)[0]
        tags = _topic_header_tags(preamble)
        return normalize_memory_tags(tags) if tags is not None else ""

    # -------------------------------------------------------------------------
    # Cross-references (See-Also)
    # -------------------------------------------------------------------------

    RELATED_FANOUT_CAP = 5
    """Per-build fanout cap for ``get_memory_context_for_terminal``.

    Tuned to ``MEMORY_MAX_PER_SCOPE * 0.5`` so related expansion never
    exceeds 50% of any scope's slot count. ``recall(include_related=True)``
    is NOT subject to this cap (per-primary parse cap of 3 is sufficient).
    """

    @staticmethod
    def _parse_related_keys(raw: Optional[str], scope: str = "<unknown>") -> list:
        """Defence-in-depth read of ``MemoryMetadataModel.related_keys``.

        Short-circuit if oversized, normalise each token through the same
        sanitiser used by store/get, dedup, cap at 3. NEVER raises; returns
        ``[]`` for NULL/empty.
        """
        if not raw:
            return []
        if len(raw) > 1024:
            logger.warning("related_keys_oversized scope=%s len=%d", scope, len(raw))
            raw = raw[:1024]
        out: list = []
        seen: set = set()
        for part in raw.split(","):
            p = part.strip()
            if not p:
                continue
            try:
                normalized = MemoryService._normalize_key(p)
            except ValueError:
                logger.warning("related_keys_unsanitised scope=%s", scope)
                continue
            if normalized != p:
                logger.warning("related_keys_unsanitised scope=%s", scope)
                continue
            canonical = normalized[:60]
            if canonical in seen:
                continue
            seen.add(canonical)
            out.append(canonical)
            if len(out) >= 3:
                break
        return out

    def _candidate_keys_for_topic(
        self,
        scope: str,
        scope_id: Optional[str],
        exclude_key: str,
        *,
        source_kind: str = "native",
    ) -> list:
        """Build the candidate-key set fed to ``find_related``.

        Pulls all keys from SQLite metadata for the same scope/scope_id —
        ``index.md`` is derived state, SQLite is source of truth. Excludes
        the topic key (self-reference). Caps at the 200 most-recently
        updated rows.
        """
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        try:
            with self._get_db_session() as db:
                q = db.query(MemoryMetadataModel).filter(
                    MemoryMetadataModel.scope == scope,
                    MemoryMetadataModel.source_kind == source_kind,
                )
                if scope_id is not None:
                    q = q.filter(MemoryMetadataModel.scope_id == scope_id)
                else:
                    q = q.filter(MemoryMetadataModel.scope_id.is_(None))
                rows = q.order_by(MemoryMetadataModel.updated_at.desc()).limit(200).all()
                return [r.key for r in rows if r.key != exclude_key]
        except Exception as e:
            logger.warning(f"candidate-key load failed: {e}")
            return []

    def _render_see_also(
        self,
        related_keys: list,
        *,
        topic_scope: str,
        topic_scope_id: Optional[str],
    ) -> str:
        """Render the ``## See Also`` block for atomic-write inclusion.

        Every emitted line MUST match ``wiki_compiler.SEE_ALSO_LINK_RE``.
        Lines failing the regex are dropped with a WARNING (defence in
        depth). Empty input → empty string (no empty section).
        """
        from cli_agent_orchestrator.services.wiki_compiler import SEE_ALSO_LINK_RE

        if not related_keys:
            return ""

        lines: list = ["## See Also"]
        for k in related_keys:
            try:
                canonical = self._sanitize_key(k)
            except ValueError:
                logger.warning("see_also: dropping unsanitisable key")
                continue
            # The source article and its related siblings share the same
            # scope directory because candidates are limited to the same
            # scope. Render a relative path the caller can resolve against
            # the source file's directory: ``../<scope_id>/<key>.md``.
            scope_id_seg = topic_scope_id or topic_scope
            line = f"- [{canonical}](../{scope_id_seg}/{canonical}.md)"
            if not SEE_ALSO_LINK_RE.match(line):
                logger.warning("see_also: dropping non-canonical line shape")
                continue
            lines.append(line)
        if len(lines) == 1:
            return ""
        return "\n".join(lines) + "\n"

    @staticmethod
    def _has_trailing_see_also_heading(content: str) -> bool:
        from cli_agent_orchestrator.services.memory_content_links import see_also_sections

        lines = content.splitlines()
        return any(
            lines[start] != "## See Also" and lines[start].rstrip(" \t") == "## See Also"
            for start, _, _ in see_also_sections(lines)
        )

    @staticmethod
    def _strip_existing_see_also(content: str) -> str:
        """Remove an existing ``## See Also`` section (heading + bullet list).

        Each compile rewrites the section from scratch, so any pre-existing
        block must be excised first (idempotency). The block extends from
        ``## See Also`` to the next ``##`` heading or EOF. Trailing
        whitespace-only trailing lines are normalised.
        """
        from cli_agent_orchestrator.services.memory_content_links import see_also_sections

        lines = content.splitlines()
        excluded = {
            index for start, end, _ in see_also_sections(lines) for index in range(start, end)
        }
        out = [line for index, line in enumerate(lines) if index not in excluded]
        # Drop trailing empty lines created by the strip; reproduce a
        # single trailing newline shape compatible with append-mode bytes.
        while out and not out[-1].strip():
            out.pop()
        rendered = "\n".join(out) + "\n"
        return rendered

    @staticmethod
    def _strip_exact_see_also(content: str, *, generated_only: bool = False) -> str:
        from cli_agent_orchestrator.services.memory_content_links import see_also_sections
        from cli_agent_orchestrator.services.wiki_compiler import SEE_ALSO_LINK_RE

        lines = content.splitlines()
        excluded: set[int] = set()
        for start, end, body in see_also_sections(lines):
            if lines[start] != "## See Also":
                continue
            if not generated_only:
                excluded.update(range(start, end))
                continue
            generated = {
                index for index in body if SEE_ALSO_LINK_RE.fullmatch(lines[index].strip())
            }
            excluded.update(generated)
            if not any(
                lines[index].strip() for index in range(start + 1, end) if index not in generated
            ):
                excluded.update(range(start, end))
        retained = [line for index, line in enumerate(lines) if index not in excluded]
        while retained and not retained[-1].strip():
            retained.pop()
        return "\n".join(retained) + "\n"

    @staticmethod
    def _strip_generated_see_also(content: str) -> str:
        """Remove canonical CAO-rendered See Also lines, preserving authored lines."""
        from cli_agent_orchestrator.services.memory_content_links import see_also_sections
        from cli_agent_orchestrator.services.wiki_compiler import SEE_ALSO_LINK_RE

        lines = content.splitlines(keepends=False)
        out: list[str] = []
        sections = {start: (end, body) for start, end, body in see_also_sections(lines)}
        index = 0
        while index < len(lines):
            if index not in sections:
                out.append(lines[index])
                index += 1
                continue
            end, body = sections[index]
            authored = [
                line
                for line_index, line in enumerate(lines[index + 1 : end], index + 1)
                if line_index not in body or not SEE_ALSO_LINK_RE.fullmatch(line.strip())
            ]
            if any(line.strip() for line in authored):
                out.append(lines[index])
                out.extend(authored)
            index = end
        return "\n".join(out).rstrip() + "\n"

    @staticmethod
    def _strip_recall_see_also(content: str) -> str:
        return MemoryService._strip_generated_see_also(MemoryService._strip_exact_see_also(content))

    @staticmethod
    def _authored_see_also_lines(*contents: str) -> list[str]:
        """Collect non-canonical See Also lines without changing their text."""
        from cli_agent_orchestrator.services.memory_content_links import see_also_sections
        from cli_agent_orchestrator.services.vault.fences import fenced_lines
        from cli_agent_orchestrator.services.wiki_compiler import SEE_ALSO_LINK_RE

        lines: list[str] = []
        seen: set[str] = set()
        for content in contents:
            content_lines = content.splitlines()
            sections = see_also_sections(content_lines)
            indices = {index for _, _, body in sections for index in body}
            legacy_fenced = {
                index
                for start, end, _ in sections
                for index in range(start + 1, end)
                if index not in indices
            }
            commonmark_fenced = fenced_lines(content_lines)
            for index, line in enumerate(content_lines):
                if index in legacy_fenced or (index in indices and index in commonmark_fenced):
                    lines.append(line)
                elif index in indices and line.strip():
                    stripped = line.rstrip()
                    if not SEE_ALSO_LINK_RE.fullmatch(line.strip()) and stripped not in seen:
                        seen.add(stripped)
                        lines.append(line)
        return lines

    def _sync_content_link_edges(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
        file_content: str,
    ) -> None:
        """Replace this topic's content-link edge set after metadata is durable."""
        from cli_agent_orchestrator.services.memory_content_links import (
            extract_content_link_targets,
        )
        from cli_agent_orchestrator.services.memory_relationship_service import (
            MAX_EDGES_PER_MUTATION,
            EdgeInput,
            MemoryRelationshipService,
        )
        from cli_agent_orchestrator.services.settings_service import (
            is_memory_content_links_enabled,
        )

        if not is_memory_content_links_enabled():
            return
        targets = extract_content_link_targets(
            self._strip_generated_see_also(current_wiki(file_content)),
            self._sanitize_key,
            scope,
            scope_id=scope_id,
        )
        audits: list[Callable[[], None]] = []
        with self._get_db_session() as db:
            relationships = MemoryRelationshipService()
            valid_targets = []
            dangling = 0
            for target in targets:
                try:
                    relationships._assert_endpoint_exists(db, scope, scope_id, target)
                except ValueError:
                    dangling += 1
                else:
                    valid_targets.append(target)
            overflow = max(0, len(valid_targets) - MAX_EDGES_PER_MUTATION)
            valid_targets = valid_targets[:MAX_EDGES_PER_MUTATION]
            relationships.replace_set(
                scope,
                scope_id,
                key,
                "content_link",
                "relates_to",
                [EdgeInput(target) for target in valid_targets],
                db=db,
                audit_sink=audits,
            )
            db.commit()
        if dangling or overflow:
            logger.warning(
                "Content-link targets dropped (dangling=%d overflow=%d kept=%d)",
                dangling,
                overflow,
                len(valid_targets),
            )
        for emit_audit in audits:
            emit_audit()

    def _related_keys_lookup(
        self, keys: list, scope: str, scope_id: Optional[str], *, source_kind: str = "native"
    ) -> dict:
        """Return ``{key: related_keys_raw}`` for the given keys in scope.

        Enriches recall/injection primaries (built from wiki files, which
        carry no cross-reference data) with their SQLite ``related_keys``
        cell. Missing rows are simply absent from the returned dict —
        callers iterate via ``.get(k)``.
        """
        if not keys:
            return {}
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        try:
            with self._get_db_session() as db:
                q = db.query(MemoryMetadataModel).filter(
                    MemoryMetadataModel.key.in_(list(set(keys))),
                    MemoryMetadataModel.scope == scope,
                    MemoryMetadataModel.source_kind == source_kind,
                )
                if scope_id is not None:
                    q = q.filter(MemoryMetadataModel.scope_id == scope_id)
                else:
                    q = q.filter(MemoryMetadataModel.scope_id.is_(None))
                return {r.key: r.related_keys for r in q.all()}
        except Exception as e:
            logger.debug(f"_related_keys_lookup failed: {e}")
            return {}

    def _load_related_memory(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
        *,
        count_entries: bool = False,
        include_history: bool = False,
        migration_receipts_empty: bool = False,
    ) -> "Optional[Memory]":
        """Load a single related Memory with the same guards as primary recall.

        The key is sanitised and the wiki path is resolved through
        ``get_wiki_path`` (which enforces base-dir containment, including
        symlink escapes). Silent skip on any failure — missing or denied
        returns None with no differential errors. ALWAYS returns a fresh
        Memory instance (no cache across recalls).
        """
        if is_cao_key(key):
            sanitised = key
        else:
            try:
                normalized = self._normalize_key(key)
            except ValueError:
                return None
            if normalized != key:
                return None
            sanitised = normalized[:60]
        try:
            wiki_path = self.get_wiki_path(scope, scope_id, sanitised)
        except ValueError:
            return None
        try:
            if not wiki_path.exists():
                return None
            resolved = Path(os.path.realpath(str(wiki_path)))
            # Validate against the scope directory the key legitimately lives
            # in, not the global memory base — a symlink planted inside one
            # scope's tree must not leak another scope's (or project's)
            # memory even when its target stays under the base dir. The
            # boundary is constructed from scope/scope_id, never derived from
            # the on-disk path (get_wiki_path resolves THROUGH a symlink, so
            # the path's own parent would be the symlink target's directory).
            scope_dir = self._get_project_dir(scope, scope_id) / "wiki" / scope
            if scope in (MemoryScope.SESSION.value, MemoryScope.AGENT.value) and scope_id:
                scope_dir = scope_dir / scope_id
            scope_dir_real = os.path.realpath(str(scope_dir))
            if not str(resolved).startswith(scope_dir_real + os.sep):
                return None
            file_content = read_topic(resolved)
            entry = {
                "key": sanitised,
                "scope": scope,
                "scope_id": scope_id,
                "memory_type": "",
                "tags": "",
                "_migration_receipts_empty": migration_receipts_empty,
            }
            memory = self._parse_wiki_file(
                resolved, file_content, entry, count_entries=count_entries
            )
            if memory is not None and include_history:
                memory._history_source = file_content
            return memory
        except Exception as e:
            logger.debug(f"_load_related_memory failed key={sanitised}: {e}")
            return None

    def _effective_scope_id(self, memory: Memory) -> Optional[str]:
        """Resolve the SQLite scope_id for a wiki-parsed Memory.

        Memories built from wiki files carry ``scope_id`` only for session/
        agent scopes (embedded in the path). Project rows in SQLite store the
        project hash, which for a parsed Memory must be recovered from the
        file's container directory (``<base>/<project-hash>/wiki/...``).
        """
        if memory.scope_id is not None:
            return memory.scope_id
        if memory.scope == MemoryScope.PROJECT.value and memory.file_path:
            try:
                rel = Path(memory.file_path).resolve().relative_to(self.base_dir.resolve())
                container = rel.parts[0]
                if container != "global":
                    return container
            except Exception:
                return None
        return None

    def _superseded_keys(self, memories: list) -> set:
        """Return ``{(scope, scope_id, key)}`` for memories that are the target of
        an active supersedes edge (FR-4.6 ranking input). BATCHED per
        (scope, scope_id) — one query per scope group, not one per memory (avoids
        N queries on a large recall). Best-effort; empty on failure.

        The identity is the FULL 3-tuple matching ``MemoryMetadataModel``'s
        ``(key, scope, scope_id)`` uniqueness. Keying on ``(scope, key)`` alone
        would let the same key in one project's scope_id mark a DIFFERENT,
        non-superseded memory as superseded whenever a recall spans projects.

        ``scope_id`` here is the LOGICAL value from ``_effective_scope_id`` —
        ``None`` for global — never the ``""`` sentinel. That sentinel belongs to
        the ``memory_relationships`` table's own NOT NULL column (it exists so
        the dedup UNIQUE index is total); ``MemoryMetadataModel.scope_id`` is
        genuinely nullable, and the Memory objects compared against this set
        carry the logical value.
        """
        if not memories:
            return set()
        try:
            from cli_agent_orchestrator.services.memory_relationship_service import (
                MemoryRelationshipService,
            )

            rel_svc = MemoryRelationshipService(self._db_session_factory)
        except Exception:  # pragma: no cover - import guard
            return set()
        groups: dict = {}
        for m in memories:
            groups.setdefault((m.scope, self._effective_scope_id(m)), []).append(m.key)
        out: set = set()
        for (g_scope, g_scope_id), keys in groups.items():
            try:
                hits = rel_svc.superseded_targets(g_scope, g_scope_id, keys)
            except Exception:  # noqa: BLE001 — non-blocking
                continue
            for k in hits:
                out.add((g_scope, g_scope_id, k))
        return out

    def _superseded_keys_with_status(
        self, memories: list[Memory]
    ) -> tuple[set, set[tuple[str, Optional[str]]]]:
        """Return the healthy snapshot and failed groups; the frozen reader is unchanged."""
        groups: dict[tuple[str, Optional[str]], list[str]] = {}
        for memory in memories:
            groups.setdefault((memory.scope, self._effective_scope_id(memory)), []).append(
                memory.key
            )
        if not groups:
            return set(), set()
        try:
            from cli_agent_orchestrator.services.memory_relationship_service import (
                MemoryRelationshipService,
            )

            service = MemoryRelationshipService(self._db_session_factory)
        except Exception:
            return set(), set(groups)
        snapshot: set = set()
        failed: set[tuple[str, Optional[str]]] = set()
        for (scope, scope_id), keys in groups.items():
            try:
                targets = service.superseded_targets(scope, scope_id, keys)
            except Exception:
                failed.add((scope, scope_id))
                continue
            snapshot.update((scope, scope_id, key) for key in targets)
        return snapshot, failed

    def _is_superseded(self, m, superseded: set) -> bool:
        """The demotion predicate recall's sort key applies to ONE memory.

        Extracted so the cross-project regression test can drive the REAL
        predicate. A test that re-expresses this comparison locally cannot fail
        when the production sort key is keyed too loosely — it proves only that
        ``_superseded_keys`` is well-formed, which is a different claim.

        Identity is the FULL ``(scope, scope_id, key)`` 3-tuple: a ``(scope,
        key)`` comparison lets one project's supersedes edge demote a
        same-named memory in a DIFFERENT project's scope_id.
        """
        return (m.scope, self._effective_scope_id(m), m.key) in superseded

    def _related_target_plan(self, primaries: list) -> list[tuple[Memory, list[str]]]:
        """Resolve typed/legacy targets in batches, without loading their bodies."""
        # One-level expansion follows ACTIVE relates_to edges from the
        # relationship STORE (issue #511, FR-4.2 — the store is authoritative for
        # typed edges: only active relates_to is traversed; proposal/rejected/
        # superseded/deleted and contradiction/supersedes are NOT expansion edges).
        # UNION with the legacy ``related_keys`` marker for any primary the store
        # returns nothing for, so a related_keys value written by a route OTHER
        # than an LLM compile (a direct write, an import, a restore, or a row that
        # predates the one-time backfill and was modified after) is still
        # traversable during the compatibility window S6 protects — retirement of
        # related_keys stays gated on the loss-free proof (ADR-4/FR-7.2). Both
        # sources dedupe against ``visited``. Best-effort throughout.
        try:
            from cli_agent_orchestrator.services.memory_relationship_service import (
                MemoryRelationshipService,
            )

            rel_svc: Any = MemoryRelationshipService()
        except Exception as e:  # pragma: no cover - import guard
            logger.debug(f"related expansion service import failed: {e}")
            rel_svc = None
        # Batch-load the legacy related_keys marker per (scope, scope_id) so the
        # fallback is not N+1 (mirrors the pre-#511 grouping).
        groups: dict = {}
        for m in primaries:
            groups.setdefault((m.scope, self._effective_scope_id(m)), []).append(m)
        legacy_lookups: dict = {}
        # Batch-load the STORE's active relates_to targets per (scope, scope_id)
        # too — one query per group, matching the legacy lookup's grouping. A
        # per-primary active_targets call here was an N+1 on the authoritative
        # read path while the legacy fallback beside it was already batched.
        store_lookups: dict = {}
        for (g_scope, g_scope_id), members in groups.items():
            member_keys = [m.key for m in members]
            source_kind = getattr(members[0], "source_kind", "native")
            try:
                legacy_lookups[(g_scope, g_scope_id)] = self._related_keys_lookup(
                    member_keys, g_scope, g_scope_id, source_kind=source_kind
                )
            except Exception as e:  # noqa: BLE001 — non-blocking
                logger.debug(f"related_keys lookup failed for {g_scope}: {e}")
                legacy_lookups[(g_scope, g_scope_id)] = {}
            if rel_svc is None:
                store_lookups[(g_scope, g_scope_id)] = {}
                continue
            try:
                store_lookups[(g_scope, g_scope_id)] = rel_svc.active_targets_for(
                    g_scope, g_scope_id, member_keys, type="relates_to"
                )
            except Exception as e:  # noqa: BLE001 — non-blocking
                logger.debug(f"active_targets_for failed for {g_scope}: {e}")
                store_lookups[(g_scope, g_scope_id)] = {}

        def targets_for(primary):
            primary_scope_id = self._effective_scope_id(primary)
            # Absent from the map == the store has no active edges for this
            # primary, which is exactly the condition the legacy fallback below
            # keys on (the store stays authoritative whenever it HAS edges).
            targets: list = list(
                store_lookups.get((primary.scope, primary_scope_id), {}).get(primary.key) or []
            )
            # Legacy fallback: only when the store yielded nothing for this
            # primary (the store is authoritative when it has edges).
            if not targets:
                raw = legacy_lookups.get((primary.scope, primary_scope_id), {}).get(primary.key)
                targets = self._parse_related_keys(raw, scope=primary.scope)
            return targets

        return [(primary, targets_for(primary)) for primary in primaries]

    def _expand_related(
        self,
        primaries: list,
        *,
        count_entries: bool = False,
        terminal_id: Optional[str] = None,
        policy: Optional[VaultInjectionPolicy] = None,
        eligibility: Optional[memory_eligibility.EligibilityCheck] = None,
        target_plan: Optional[list[tuple[Memory, list[str]]]] = None,
    ) -> list:
        """One-level cross-reference traversal for ``recall(include_related=True)``.

        Appended AFTER the limit slice — the caller asked for related, we
        deliver in addition. ``visited`` is seeded with primary keys for
        cycle/dedup prevention. Depth = 1; no recursion. NOT subject to
        ``RELATED_FANOUT_CAP`` (the per-primary parse cap of 3 suffices).
        """
        if not primaries:
            return primaries
        visited: set = {m.key for m in primaries}
        extras: list = []
        if target_plan is None:
            target_plan = self._related_target_plan(primaries)
        targets_by_identity = {self._identity(primary): targets for primary, targets in target_plan}

        def targets_for(primary):
            return targets_by_identity.get(self._identity(primary), [])

        related_reasons = {}
        if eligibility is not None:
            identities = [
                memory_eligibility.MemoryIdentity(
                    rk, primary.scope, self._effective_scope_id(primary), primary.source_kind
                )
                for primary in primaries
                for rk in targets_for(primary)
            ]
            if identities:
                related_reasons = eligibility.reasons(identities)
        for primary in primaries:
            primary_scope_id = self._effective_scope_id(primary)
            targets = targets_for(primary)
            for rk in targets:
                if rk in visited:
                    continue
                if (
                    eligibility is not None
                    and memory_eligibility.MemoryIdentity(
                        rk, primary.scope, primary_scope_id, primary.source_kind
                    )
                    in related_reasons
                ):
                    continue
                visited.add(rk)
                if getattr(primary, "source_kind", "native") == "vault":
                    related_mem = self._load_related_vault_memory(
                        rk,
                        primary.scope,
                        primary_scope_id,
                        require_injectable=False,
                        terminal_id=terminal_id,
                        consumer="explicit_recall",
                        policy=policy,
                    )
                else:
                    related_mem = self._load_related_memory(
                        rk, primary.scope, primary_scope_id, count_entries=count_entries
                    )
                if related_mem is None:
                    continue
                related_mem.is_related = True
                extras.append(related_mem)
        return primaries + extras

    def _load_related_vault_memory(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
        *,
        require_injectable: bool,
        terminal_id: RequesterIdentity = None,
        consumer: Literal["injected_context", "explicit_recall"],
        policy: Optional[VaultInjectionPolicy] = None,
    ) -> Optional[Memory]:
        """Load one vault relationship target through the candidate chokepoint.

        Related expansion currently resolves the target with the primary's
        scope and scope_id, so both share a mapping and its ``inject`` value.
        Thread the policy anyway: a future cross-scope or per-note mapping
        model must not turn that current invariant into an injection bypass.
        """
        try:
            from cli_agent_orchestrator.services.settings_service import get_vault_config
            from cli_agent_orchestrator.services.vault.binding import resolve

            config = get_vault_config()
            binding = resolve(scope, scope_id, vault_config=config)
            if not isinstance(binding, VaultBinding):
                return None
            candidates = resolve_candidates(
                binding,
                keys=[key],
                scope=scope,
                scope_id=scope_id,
                require_injectable=require_injectable,
                terminal_id=terminal_id,
                consumer=consumer,
                policy=policy,
            )
            return (
                load_candidate(
                    candidates[0],
                    max_body_chars=config.max_recall_body_chars,
                    require_injectable=candidates[0].require_injectable,
                )
                if candidates
                else None
            )
        except Exception as exc:  # noqa: BLE001 -- missing related targets are silent
            logger.debug("vault related-memory load skipped key=%s: %s", key, exc)
            return None

    # -------------------------------------------------------------------------
    # Index maintenance
    # -------------------------------------------------------------------------

    def _update_index(
        self,
        scope: str,
        scope_id: Optional[str],
        key: str,
        memory_type: str,
        tags: str,
        content: str,
        timestamp: str,
        action: str,
    ) -> bool:
        """Update index.md with the memory entry. Returns whether the note had an entry before.

        Uses fcntl.flock() to prevent concurrent writes from corrupting the index.
        """
        index_path = self.get_index_path(scope, scope_id)
        index_path.parent.mkdir(parents=True, exist_ok=True)

        lock_path = index_path.parent / ".index.lock"

        # Acquire exclusive lock for the read-modify-write cycle
        lock_fd = open(lock_path, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            # NOTE: lock_fd is always released/closed in the finally block below.

            est_tokens = int(len(content.split()) * 1.3)

            relative_path = _index_relative_path(scope, scope_id, key)
            entry_line = (
                f"- [{key}]({relative_path}) — "
                f"type:{memory_type} tags:{tags} ~{est_tokens}tok updated:{timestamp}"
            )

            if index_path.exists():
                lines = index_path.read_text(encoding="utf-8").splitlines()
            else:
                lines = [
                    "# CAO Memory Index",
                    f"<!-- Updated: {timestamp} -->",
                    "",
                ]

            # Update the "Updated" timestamp in header
            for i, line in enumerate(lines):
                if line.startswith("<!-- Updated:"):
                    lines[i] = f"<!-- Updated: {timestamp} -->"
                    break

            # Find the scope section, or create it
            section_header = f"## {scope}"
            section_idx = None
            for i, line in enumerate(lines):
                if line.strip() == section_header:
                    section_idx = i
                    break

            if section_idx is None:
                # Add new section at end
                lines.append("")
                lines.append(section_header)
                section_idx = len(lines) - 1

            had_entry = any(_index_line_names(ln, scope, scope_id, key) for ln in lines)
            if action == "remove":
                # Remove existing entry for this key
                lines = [ln for ln in lines if not _index_line_names(ln, scope, scope_id, key)]
            else:
                # Remove existing entry for this key if present (for update)
                lines = [ln for ln in lines if not _index_line_names(ln, scope, scope_id, key)]
                # Re-find section after removal
                section_idx = None
                for i, line in enumerate(lines):
                    if line.strip() == section_header:
                        section_idx = i
                        break
                if section_idx is None:
                    lines.append("")
                    lines.append(section_header)
                    section_idx = len(lines) - 1

                # Insert entry after section header
                lines.insert(section_idx + 1, entry_line)

            # Atomic write
            new_content = "\n".join(lines) + "\n"
            tmp_path = index_path.parent / ".index.md.tmp"
            tmp_path.write_text(new_content, encoding="utf-8")
            os.replace(str(tmp_path), str(index_path))
            return had_entry

        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                lock_fd.close()

    # -------------------------------------------------------------------------
    # Recall
    # -------------------------------------------------------------------------

    def _exact_native_note_files(
        self,
        given_key: str,
        scope: Optional[str],
        selected_scope_id: Optional[str],
        search_dirs: list[Path],
        vault_config: Any,
        private_scope_ids: Any,
    ) -> list[tuple[Path, str, Optional[str]]]:
        """Native note files whose file name is exactly given_key, with scope and scope id.

        The one exact-key resolver for hand-made note files, shared by the
        exact-key read and by forget. Recall lists a hand-made note file under
        its file name, for example Old_Note or my--key. The index lookup only
        knows the sanitised key, so without this a read or a forget of that
        name reaches the note stored under the sanitised key, or nothing. The
        name is only compared with the files in each scope directory; it is
        never joined into a path unless it is a single safe path component.
        Symlinked note files and scope directories are skipped, and the
        vault-mapped and private-scope visibility checks apply.
        """
        try:
            validate_path_component(given_key, "key")
        except ValueError:
            return []
        found: list[tuple[Path, str, Optional[str]]] = []
        for project_dir in search_dirs:
            wiki_root = project_dir / "wiki"
            if not wiki_root.is_dir():
                continue
            for scope_dir in sorted(wiki_root.iterdir()):
                if not scope_dir.is_dir() or scope_dir.is_symlink():
                    continue
                file_scope = scope_dir.name
                if file_scope not in {item.value for item in MemoryScope}:
                    continue
                if scope is not None and file_scope != scope:
                    continue
                note_dirs: list[tuple[Path, Optional[str]]]
                if file_scope in (MemoryScope.SESSION.value, MemoryScope.AGENT.value):
                    note_dirs = [
                        (child, child.name)
                        for child in sorted(scope_dir.iterdir())
                        if child.is_dir() and not child.is_symlink()
                    ]
                else:
                    project_scope_id: Optional[str] = (
                        project_dir.name
                        if file_scope == MemoryScope.PROJECT.value and project_dir.name != "global"
                        else None
                    )
                    note_dirs = [(scope_dir, project_scope_id)]
                for note_dir, entry_scope_id in note_dirs:
                    if selected_scope_id is not None and entry_scope_id != selected_scope_id:
                        continue
                    if self._native_entry_is_vault_mapped(file_scope, entry_scope_id, vault_config):
                        continue
                    if not self._private_scope_is_visible(
                        file_scope, entry_scope_id, private_scope_ids
                    ):
                        continue
                    try:
                        names = {child.name for child in note_dir.iterdir()}
                    except OSError:
                        continue
                    if f"{given_key}.md" not in names:
                        continue
                    note = note_dir / f"{given_key}.md"
                    if note.is_symlink() or not note.is_file():
                        continue
                    try:
                        resolved = Path(os.path.realpath(str(note)))
                        if not str(resolved).startswith(os.path.realpath(str(note_dir)) + os.sep):
                            continue
                    except OSError:
                        continue
                    found.append((resolved, file_scope, entry_scope_id))
        return found

    def _exact_native_note_matches(
        self,
        given_key: str,
        scope: Optional[str],
        selected_scope_id: Optional[str],
        search_dirs: list[Path],
        vault_config: Any,
        private_scope_ids: Any,
        *,
        count_entries: bool = False,
        include_history: bool = False,
    ) -> list[Memory]:
        """Read the notes that _exact_native_note_files resolves for given_key."""
        found: list[Memory] = []
        for resolved, file_scope, entry_scope_id in self._exact_native_note_files(
            given_key,
            scope,
            selected_scope_id,
            search_dirs,
            vault_config,
            private_scope_ids,
        ):
            try:
                content = read_topic(resolved)
            except (OSError, UnicodeError):
                continue
            memory = self._parse_wiki_file(
                resolved,
                content,
                {
                    "key": given_key,
                    "scope": file_scope,
                    "scope_id": entry_scope_id,
                    "memory_type": "",
                    "tags": "",
                },
                count_entries=count_entries,
            )
            if memory is not None:
                if include_history:
                    memory._history_source = content
                found.append(memory)
        return found

    async def read_exact_key(
        self,
        key: str,
        scope: Optional[str] = None,
        scope_id: Optional[str] = None,
        terminal_context: Optional[dict] = None,
        scan_all: bool = False,
        *,
        record_access: bool = True,
        count_entries: bool = False,
        include_history: bool = False,
        resolved_sources: Optional[tuple[list[Path], list[VaultBinding], int, Any]] = None,
        index_entries: Optional[dict[Path, list[dict]]] = None,
        index_cache: Optional[dict[Path, dict[str, list[dict]]]] = None,
        source_cache: Optional[
            dict[Optional[str], tuple[list[Path], list[VaultBinding], int, Any]]
        ] = None,
        injection_only: bool = False,
    ) -> Optional[Memory]:
        """Read one exact key without routing the lookup through ranked search."""
        if not _is_memory_enabled():
            return None

        given_key = key
        key = self._vault_keys(key)[0]
        vault_keys = self._vault_keys(given_key)
        terminal_id = (terminal_context or {}).get("terminal_id")
        policy = _resolve_injection_policy(
            injection_only,
            consumer="injected_context" if injection_only else "explicit_recall",
            terminal_id=terminal_id,
        )
        selected_scope_id = scope_id

        if scope is not None and scope_id is not None:
            try:
                from cli_agent_orchestrator.services.settings_service import get_vault_config
                from cli_agent_orchestrator.services.vault.binding import resolve

                vault_config = get_vault_config()
                binding = resolve(scope, scope_id, vault_config=vault_config)
            except Exception as exc:
                logger.warning("vault exact-key source unavailable; returning no content: %s", exc)
                return None
            if isinstance(binding, VaultBinding):
                search_dirs: list[Path] = []
                vault_bindings = [binding]
                selected_scope_id = binding.scope_id
            else:
                project_dir = self._get_project_dir(scope, scope_id)
                search_dirs = [project_dir] if project_dir.exists() else []
                vault_bindings = []
                selected_scope_id = scope_id
        elif resolved_sources is not None:
            search_dirs, vault_bindings, _max_body_chars, vault_config = resolved_sources
        else:
            if source_cache is not None and scope in source_cache:
                search_dirs, vault_bindings, _max_body_chars, vault_config = source_cache[scope]
            else:
                search_dirs, vault_bindings, _max_body_chars, vault_config = self._resolve_sources(
                    scope,
                    terminal_context,
                    scan_all=scan_all,
                )
                if source_cache is not None:
                    source_cache[scope] = (
                        search_dirs,
                        vault_bindings,
                        _max_body_chars,
                        vault_config,
                    )

        results: list[Memory] = []
        private_scope_ids = self._private_recall_scope_ids(terminal_context, scan_all)
        for project_dir in search_dirs:
            index_path = project_dir / "wiki" / "index.md"
            if not index_path.exists():
                continue
            entries: Optional[list[dict]]
            if index_cache is not None:
                if index_path not in index_cache:
                    indexed: dict[str, list[dict]] = {}
                    for indexed_entry in self._parse_index(index_path):
                        indexed.setdefault(indexed_entry["key"], []).append(indexed_entry)
                    index_cache[index_path] = indexed
                entries = [
                    indexed_entry
                    for candidate_key in vault_keys
                    for indexed_entry in index_cache[index_path].get(candidate_key, ())
                ]
            elif index_entries is not None:
                entries = index_entries.get(index_path)
                if entries is None:
                    entries = self._parse_index(index_path)
                    index_entries[index_path] = entries
            else:
                entries = self._parse_index(index_path)
            for entry in entries:
                entry = dict(entry)
                if entry["scope"] == MemoryScope.PROJECT.value:
                    entry["scope_id"] = (
                        project_dir.name
                        if project_dir.name not in {"global", "federated"}
                        else None
                    )
                if entry["key"] not in vault_keys or (scope and entry["scope"] != scope):
                    continue
                entry_scope_id = entry.get("scope_id")
                if selected_scope_id is not None and entry_scope_id != selected_scope_id:
                    continue
                if self._native_entry_is_vault_mapped(entry["scope"], entry_scope_id, vault_config):
                    continue
                if not self._private_scope_is_visible(
                    entry["scope"], entry_scope_id, private_scope_ids
                ):
                    continue
                memory = self._load_related_memory(
                    entry["key"],
                    entry["scope"],
                    entry_scope_id,
                    count_entries=count_entries,
                    include_history=include_history,
                )
                if memory is not None:
                    results.append(memory)

        for binding, vault_key in product(vault_bindings, vault_keys):
            if scope is not None and binding.scope != scope:
                continue
            if selected_scope_id is not None and binding.scope_id != selected_scope_id:
                continue
            if injection_only:
                memory = self._load_related_vault_memory(
                    vault_key,
                    scope=binding.scope,
                    scope_id=binding.scope_id,
                    require_injectable=True,
                    terminal_id=terminal_id,
                    consumer="injected_context",
                    policy=policy,
                )
            else:
                memory = self._load_related_vault_memory(
                    vault_key,
                    scope=binding.scope,
                    scope_id=binding.scope_id,
                    require_injectable=False,
                    terminal_id=terminal_id,
                    consumer="explicit_recall",
                    policy=policy,
                )
            if (
                memory is not None
                and (scope is None or memory.scope == scope)
                and (
                    selected_scope_id is None
                    or self._effective_scope_id(memory) == selected_scope_id
                )
            ):
                results.append(memory)

        if given_key != self._sanitize_key(given_key):
            exact_native = self._exact_native_note_matches(
                given_key,
                scope,
                selected_scope_id,
                search_dirs,
                vault_config,
                private_scope_ids,
                count_entries=count_entries,
                include_history=include_history,
            )
            if exact_native:
                # A note filed under the given name wins over the note stored
                # under the sanitised name, which is a different note.
                results = exact_native + [memory for memory in results if memory.key == given_key]
        results = _prefer_given_key(results, given_key)
        results.sort(key=lambda memory: memory.updated_at, reverse=True)
        if not scope:
            precedence = {
                MemoryScope.SESSION.value: 0,
                MemoryScope.PROJECT.value: 1,
                MemoryScope.GLOBAL.value: 2,
                MemoryScope.AGENT.value: 3,
                MemoryScope.FEDERATED.value: 4,
            }
            results.sort(
                key=lambda memory: (
                    precedence.get(memory.scope, 99),
                    -memory.updated_at.timestamp(),
                )
            )
        results = self._visible_to_caller(results, terminal_context)

        from cli_agent_orchestrator.services.settings_service import is_memory_lifecycle_enabled

        lifecycle_on = is_memory_lifecycle_enabled()
        superseded = self._superseded_keys(results) if lifecycle_on else None
        self._order_candidates(
            results,
            scope,
            "recency",
            lifecycle_on=lifecycle_on,
            superseded_snapshot=superseded,
        )

        check = None
        if (
            policy.is_curator
            or (terminal_context or {}).get("agent_profile") == MEMORY_MANAGER_PROFILE
        ):
            from cli_agent_orchestrator.services.memory_provider_import_policy import (
                CuratorImportSource,
                CuratorStateSource,
            )

            check = memory_eligibility.begin_check(
                memory_eligibility.EligibilityRequest.from_context(
                    "curated_recall", terminal_context
                ),
                extra_sources=(CuratorImportSource(self), CuratorStateSource(self)),
            )
        if check is not None:
            results = list(
                islice(
                    check.eligible_in_order(
                        results,
                        lambda memory: memory_eligibility.MemoryIdentity(*self._identity(memory)),
                        1,
                    ),
                    1,
                )
            )

        finished = self._finish_recall(
            results,
            scope,
            1,
            eligibility=check,
            lifecycle_on=lifecycle_on,
            record_access=record_access,
            superseded_snapshot=superseded,
        )
        return finished[0] if finished else None

    def _bm25_scope_id(
        self, scope: Optional[str], terminal_context: Optional[dict]
    ) -> Optional[str]:
        """Preserve BM25's context-bound scope-id resolution."""
        return (
            self.resolve_scope_id(scope, terminal_context)
            if scope and scope != MemoryScope.GLOBAL.value and terminal_context
            else None
        )

    async def recall(
        self,
        query: Optional[str] = None,
        scope: Optional[str] = None,
        memory_type: Optional[str] = None,
        limit: int = 10,
        terminal_context: Optional[dict] = None,
        scan_all: bool = False,
        search_mode: Optional[str] = None,
        sort_by: Optional[str] = None,
        include_related: bool = False,
        detail: Literal["full", "snippet"] = "full",
        *,
        record_access: bool = True,
        include_v2_fields: Optional[bool] = None,
    ) -> list[Memory]:
        """Recall memories matching query and filters.

        ``search_mode``:
          - ``metadata``: substring match against key/tags/content via index.md walk.
          - ``bm25``: BM25 ranking over wiki bodies (content-aware).
          - ``hybrid``: recency tops up metadata with BM25. Query score/usage
            widens and ranks all-term candidates; partial BM25 hits only fill
            slots left when fewer than ``limit`` all-term matches exist.

        ``sort_by`` (orthogonal to ``search_mode``):
          - ``recency``: Phase 1/2 ordering (``-updated_at`` + scope precedence).
            DEFAULT — byte-identical to the pre-scoring behaviour.
          - ``score``: composite 3-factor (BM25 + recency + usage).
          - ``usage``: most-accessed first.
          - ``relevance``: all-term tier, lexical relevance, bounded project-native age.
            With no query, behaves exactly as recency.

        ``record_access``: False skips reinforcement bookkeeping (operator inspection).

        ``detail``: ``full`` preserves the existing body shape; ``snippet``
        returns a compact matched-term window plus a ``memory_get`` hint.

        ``include_related``: when True, each result's
        ``related_keys`` cross-references are loaded (one level, same scope)
        and appended after the primary results, marked ``is_related=True``.
        Default False is byte-identical to the non-expanded path.

        Returns ``[]`` when ``memory.enabled`` is False (U5 / SC-6).
        """
        if not _is_memory_enabled():
            return []
        if detail not in {"full", "snippet"}:
            raise ValueError("detail must be 'full' or 'snippet'")
        from cli_agent_orchestrator.services.settings_service import (
            is_memory_recall_v2_fields_enabled,
        )

        include_v2_fields = (
            is_memory_recall_v2_fields_enabled() if include_v2_fields is None else include_v2_fields
        )

        explicit_search_mode = search_mode is not None
        explicit_sort_by = sort_by is not None
        search_mode = "hybrid" if search_mode is None else search_mode
        sort_by = "recency" if sort_by is None else sort_by
        if query and query.strip() and not explicit_search_mode and not explicit_sort_by:
            from cli_agent_orchestrator.services.memory_scoring import validate_default_sort
            from cli_agent_orchestrator.services.settings_service import get_memory_settings

            ranking = get_memory_settings().get("ranking", {})
            default_sort = validate_default_sort(
                ranking.get("default_sort") if isinstance(ranking, dict) else None
            )
            if default_sort == "bm25":
                search_mode = "bm25"

        if search_mode not in VALID_SEARCH_MODES:
            raise ValueError(
                f"Invalid search_mode {search_mode!r}; expected one of {VALID_SEARCH_MODES}"
            )

        # Whitelist sort_by BEFORE any DB/file work so a
        # typo surfaces to the caller (MCP tool) rather than silently
        # falling back.
        from cli_agent_orchestrator.services.memory_scoring import validate_sort_by

        validate_sort_by(sort_by)
        if sort_by == "relevance" and (not query or not query.strip()):
            sort_by = "recency"
        terminal_id = (terminal_context or {}).get("terminal_id")
        recall_policy = _resolve_injection_policy(
            False,
            consumer="explicit_recall",
            terminal_id=terminal_id,
        )

        from cli_agent_orchestrator.services.settings_service import is_memory_lifecycle_enabled

        lifecycle_on = is_memory_lifecycle_enabled()
        check = None
        if (
            recall_policy.is_curator
            or (terminal_context or {}).get("agent_profile") == MEMORY_MANAGER_PROFILE
        ):
            from cli_agent_orchestrator.services.memory_provider_import_policy import (
                CuratorImportSource,
                CuratorStateSource,
            )

            check = memory_eligibility.begin_check(
                memory_eligibility.EligibilityRequest.from_context(
                    "curated_recall", terminal_context
                ),
                extra_sources=(CuratorImportSource(self), CuratorStateSource(self)),
            )
        eligibility_kwargs: dict[str, Any] = {"eligibility": check} if check is not None else {}

        if search_mode == "bm25" and not query:
            return []

        allowed_scopes = None
        if scope is None and (
            recall_policy.is_curator
            or (terminal_context or {}).get("agent_profile") == MEMORY_MANAGER_PROFILE
        ):
            allowed_scopes = {
                MemoryScope.SESSION.value,
                MemoryScope.PROJECT.value,
                MemoryScope.GLOBAL.value,
            }
        pool = await self._recall_pool(
            query,
            scope,
            memory_type,
            limit,
            terminal_context,
            scan_all,
            search_mode,
            sort_by,
            recall_policy,
            count_entries=include_v2_fields,
            allowed_scopes=allowed_scopes,
            **eligibility_kwargs,
        )
        pool.rows = self._visible_to_caller(pool.rows, terminal_context)
        superseded_snapshot = None
        target_plan = None
        if (
            lifecycle_on
            or pool.effective_sort == "relevance"
            or (pool.effective_sort == "score" and (check is not None or not record_access))
        ):
            snapshot_rows = list(pool.rows)
            if lifecycle_on and include_related:
                target_plan = self._related_target_plan(pool.rows)
                snapshot_rows.extend(
                    primary.model_copy(
                        update={"key": key, "scope_id": self._effective_scope_id(primary)}
                    )
                    for primary, targets in target_plan
                    for key in targets
                )
            if check is not None:
                superseded_snapshot, failed = self._superseded_keys_with_status(snapshot_rows)
                if failed:
                    check.report_source_failure("lifecycle.supersedes", len(snapshot_rows))
            else:
                superseded_snapshot = self._superseded_keys(snapshot_rows)
        if (
            pool.effective_sort == "relevance"
            or check is not None
            or lifecycle_on
            or not record_access
        ):
            ordered = self._order_candidates(
                pool.rows,
                scope,
                pool.effective_sort,
                query=query,
                terminal_context=terminal_context,
                scan_all=scan_all,
                policy=recall_policy,
                all_term_identities=pool.all_term_identities,
                now=datetime.now(timezone.utc),
                lifecycle_on=lifecycle_on,
                superseded_snapshot=superseded_snapshot,
            )
            recalled = self._finish_recall(
                ordered,
                scope,
                limit,
                include_related=include_related,
                count_entries=include_v2_fields,
                terminal_context=terminal_context,
                policy=recall_policy,
                **eligibility_kwargs,
                lifecycle_on=lifecycle_on,
                record_access=record_access,
                superseded_snapshot=superseded_snapshot,
                target_plan=target_plan,
            )
        else:
            recalled = self._apply_sort_and_increment(
                pool.rows,
                scope,
                pool.effective_sort,
                limit,
                include_related=include_related,
                count_entries=include_v2_fields,
                query=query,
                terminal_context=terminal_context,
                scan_all=scan_all,
                policy=recall_policy,
            )
        if detail == "snippet" or include_v2_fields:
            self._apply_recall_detail(recalled, query, search_mode, detail)
        return recalled

    @staticmethod
    def _query_terms(query: Optional[str]) -> list[str]:
        """Query terms in caller order, retaining Unicode case for matching."""
        return list(dict.fromkeys((query or "").split()))

    @staticmethod
    def _snippet(content: str, terms: list[str], limit: int = 300) -> str:
        """Choose a compact window spanning the matched terms when possible."""
        if len(content) <= limit:
            return content
        positions = [
            (match.start(), len(term))
            for term in terms
            if isinstance(term, str)
            and (match := re.search(re.escape(term), content, re.IGNORECASE)) is not None
        ]
        if positions:
            first = min(position for position, _length in positions)
            last = max(position + length for position, length in positions)
            if last - first <= limit:
                start = max(0, min(first - (limit - (last - first)) // 2, len(content) - limit))
            else:
                start = max(0, first - limit // 4)
        else:
            start = 0
        end = min(len(content), start + limit)
        prefix = "…" if start else ""
        suffix = "…" if end < len(content) else ""
        return prefix + content[start:end].strip() + suffix

    def _apply_recall_detail(
        self,
        memories: list[Memory],
        query: Optional[str],
        search_mode: str,
        detail: Literal["full", "snippet"],
    ) -> None:
        """Attach transient v2 fields without widening the default serializer."""
        terms = self._query_terms(query)
        for memory in memories:
            memory.fact_date = memory.fact_date or memory.created_at
            memory.edited_at = memory.edited_at or memory.updated_at
            rank_reason = (
                "related"
                if memory.is_related
                else "listing" if not query else f"{search_mode} match"
            )
            if (
                terms
                and any(
                    not re.search(re.escape(term), memory.content, re.IGNORECASE) for term in terms
                )
                and not any(
                    re.search(re.escape(term), f"{memory.key} {memory.tags}", re.IGNORECASE)
                    for term in terms
                )
                and not memory.is_related
                and memory.source_kind == "native"
                and memory.earlier_entries
            ):
                rank_reason = "historical match"
            memory.match = {
                "mode": search_mode,
                "terms": list(
                    dict.fromkeys(
                        term.lower() if len(term.lower()) == len(term) else term
                        for term in terms
                        if re.search(re.escape(term), memory.content, re.IGNORECASE)
                    )
                ),
                "rank_reason": rank_reason,
            }
            memory.status = memory.lifecycle_status or "active"
            memory.get = f"memory_get(key={memory.key!r}, scope={memory.scope!r})"
            if detail == "snippet":
                memory.snippet = self._snippet(memory.content, terms)
                memory.match["terms"] = [
                    term
                    for term in memory.match["terms"]
                    if re.search(re.escape(term), memory.snippet, re.IGNORECASE)
                ]

    async def get_memory(
        self,
        key: str,
        scope: Optional[str] = None,
        terminal_context: Optional[dict] = None,
        include_history: bool = False,
        max_chars: int = 8000,
        *,
        record_access: bool = True,
        opened: Optional[list[Memory]] = None,
    ) -> dict[str, Any]:
        """Read one visible note by its key as given, else by the sanitised key.

        Candidate discovery uses the exact-key recall primitive so unrelated
        topic files are not parsed. The census itself does not count as access;
        only the one note returned to an accessing caller does. A caller that
        writes a usage receipt passes ``opened`` to learn which note that was.
        """
        if not _is_memory_enabled():
            raise MemoryDisabledError(MEMORY_DISABLED_MESSAGE)
        if scope is not None and scope not in {item.value for item in MemoryScope}:
            raise InvalidRelatedArgument("scope")
        if max_chars < 1:
            raise ValueError("max_chars must be at least 1")
        sanitised = self._vault_keys(key)[0]
        scopes = (
            [scope]
            if scope is not None
            else [
                MemoryScope.SESSION.value,
                MemoryScope.PROJECT.value,
                MemoryScope.GLOBAL.value,
                MemoryScope.AGENT.value,
                MemoryScope.FEDERATED.value,
            ]
        )
        resolved_sources = None
        index_entries: dict[Path, list[dict]] = {}
        if scope is None:
            resolved_sources = self._resolve_sources(None, terminal_context, scan_all=False)
            native_dirs, vault_bindings, max_body_chars, vault_config = resolved_sources
            if vault_config is not None:
                from cli_agent_orchestrator.services.vault.binding import resolve

                agent_binding = resolve(
                    MemoryScope.AGENT.value,
                    self.resolve_scope_id(MemoryScope.AGENT.value, terminal_context),
                    vault_config=vault_config,
                )
                if isinstance(agent_binding, VaultBinding) and agent_binding not in vault_bindings:
                    vault_bindings.append(agent_binding)
            resolved_sources = (native_dirs, vault_bindings, max_body_chars, vault_config)
        matches = []
        for candidate_scope in scopes:
            memory = await self.read_exact_key(
                key,
                scope=candidate_scope,
                terminal_context=terminal_context,
                record_access=False,
                count_entries=True,
                include_history=include_history,
                resolved_sources=resolved_sources,
                index_entries=index_entries,
            )
            if memory is not None:
                matches.append(memory)
        if not matches:
            raise MemoryNotFoundError(sanitised)
        matches = _prefer_given_key(matches, key)
        matched_scopes = list(dict.fromkeys(memory.scope for memory in matches))
        if scope is None and len(matched_scopes) > 1:
            raise MemoryAmbiguousScopeError(matches[0].key, matched_scopes)
        memory = matches[0]
        if opened is not None:
            opened.append(memory)
        if record_access:
            try:
                self._increment_access_count([memory])
            except Exception as exc:  # noqa: BLE001 — explicit read remains best-effort
                logger.warning("memory_get increment failed scope=%s", memory.scope)
                logger.debug("memory_get increment failure detail: %s", exc)

        status = memory.lifecycle_status or "active"
        history = self._memory_history(memory) if include_history else []
        earlier_entries = memory.earlier_entries
        content = memory.content
        clipped_content = content[:max_chars]
        truncated = memory.content_truncated or earlier_entries > 0 or len(content) > max_chars
        result: dict[str, Any] = {
            "key": memory.key,
            "scope": memory.scope,
            "memory_type": memory.memory_type,
            "tags": memory.tags,
            "content": clipped_content,
            "status": status,
            "fact_date": (memory.fact_date or memory.created_at).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "edited_at": (memory.edited_at or memory.updated_at).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "earlier_entries": earlier_entries,
            "content_truncated": truncated,
            "links_out": [],
            "links_in": [],
        }
        links_out, links_in, links_error = await self._memory_links(
            memory, terminal_context, index_entries
        )
        result["links_out"] = links_out
        result["links_in"] = links_in
        if links_error is not None:
            result["links_error"] = links_error
        if include_history:
            truncated = (
                memory.content_truncated
                or len(content) > max_chars
                or len(history) < earlier_entries + 1
            )
            remaining = max_chars
            visible_history = []
            for item in history:
                if remaining <= 0:
                    truncated = True
                    break
                item_content = item["content"]
                shown = item_content[:remaining]
                visible_history.append({**item, "content": shown})
                remaining -= len(shown)
                if len(shown) < len(item_content):
                    truncated = True
                    break
            if len(visible_history) < len(history):
                truncated = True
            result["history"] = visible_history
            source = memory._history_source if memory.source_kind == "native" else None
            if source is not None and is_unreadable_archive(source):
                result["history_incomplete"] = True
                result["history_hint"] = history_gap_hint(archive_line_number(source))
            result["content_truncated"] = truncated
        return result

    def _memory_history(self, memory: Memory) -> list[dict[str, str]]:
        """Return native entries last-written first; vault rows retain recall's body."""
        if memory.source_kind != "native":
            return [
                {
                    "date": memory.updated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "content": memory.content,
                }
            ]
        file_content = memory._history_source
        if file_content is None:
            return []
        from cli_agent_orchestrator.services.settings_service import is_memory_parser_lenient

        state = read_state_topic(file_content)
        if state is not None:
            # get_memory tells the reader about the gap.
            sections = (
                [section_text(section) for section in state.live]
                if is_unreadable_archive(file_content)
                else state.sections()
            )
            return [{"date": stamp, "content": body} for stamp, body in reversed(sections)]
        boundaries = _parseable_entry_boundaries(file_content, lenient=is_memory_parser_lenient())
        if not boundaries:
            return [
                {
                    "date": memory.updated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "content": memory.content,
                }
            ]
        entries = []
        for index, (match, timestamp) in enumerate(boundaries):
            end = (
                boundaries[index + 1][0].start()
                if index + 1 < len(boundaries)
                else len(file_content)
            )
            content = self._strip_existing_see_also(file_content[match.end() : end]).strip()
            entries.append({"date": timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"), "content": content})
        return list(reversed(entries))

    async def _memory_links(
        self,
        memory: Memory,
        terminal_context: Optional[dict],
        index_entries: dict[Path, list[dict]],
    ) -> tuple[Optional[list[dict[str, str]]], Optional[list[dict[str, str]]], Optional[str]]:
        """Return today's active relationship edges in both directions."""
        try:
            from cli_agent_orchestrator.services.memory_relationship_service import (
                MemoryRelationshipService,
            )

            relationships = MemoryRelationshipService().list_relationships(
                memory.scope,
                self._effective_scope_id(memory),
            )
        except Exception as exc:  # noqa: BLE001 — relationship enrichment is best-effort
            logger.warning("memory_get relationship read failed: %s", type(exc).__name__)
            logger.debug("memory_get relationship failure detail: %s", exc)
            return None, None, "relationship read failed"
        visible_keys: dict[str, bool] = {}
        links_out: list[dict[str, str]] = []
        links_in: list[dict[str, str]] = []
        for edge in relationships:
            if len(links_out) == 5 and len(links_in) == 5:
                break
            if edge.source_key != memory.key and edge.target_key != memory.key:
                continue
            wants_out = edge.source_key == memory.key and len(links_out) < 5
            wants_in = edge.target_key == memory.key and len(links_in) < 5
            if not (wants_out or wants_in):
                continue
            key = edge.target_key if edge.source_key == memory.key else edge.source_key
            if key not in visible_keys:
                if len(visible_keys) >= MEMORY_GET_LINK_CANDIDATE_LIMIT:
                    continue
                try:
                    neighbour = await self.read_exact_key(
                        key,
                        scope=memory.scope,
                        scope_id=self._effective_scope_id(memory),
                        terminal_context=terminal_context,
                        record_access=False,
                        index_entries=index_entries,
                    )
                except Exception as exc:  # noqa: BLE001 — neighbour enrichment is best-effort
                    logger.warning("memory_get neighbour read failed: %s", type(exc).__name__)
                    logger.debug("memory_get neighbour failure detail: %s", exc)
                    neighbour = None
                visible_keys[key] = neighbour is not None
            if not visible_keys[key]:
                continue
            if edge.source_key == memory.key and len(links_out) < 5:
                links_out.append({"type": edge.type, "key": edge.target_key})
            if edge.target_key == memory.key and len(links_in) < 5:
                links_in.append({"type": edge.type, "key": edge.source_key})
        return links_out, links_in, None

    async def entity_map(
        self,
        *,
        scope: Optional[str] = None,
        entity_id: Optional[str] = None,
        kind: Optional[str] = None,
        limit: int = 20,
        terminal_context: Optional[dict] = None,
    ) -> dict[str, Any]:
        from cli_agent_orchestrator.services.memory_entities import map_entities

        return await map_entities(
            self,
            scope=scope,
            entity_id=entity_id,
            kind=kind,
            limit=limit,
            terminal_context=terminal_context,
        )

    async def related(
        self,
        key: str,
        *,
        scope: Optional[str] = None,
        depth: int = 1,
        types: Optional[list[str]] = None,
        direction: str = "both",
        limit: int = 20,
        terminal_context: Optional[dict] = None,
    ) -> dict[str, Any]:
        """Return policy-filtered relationship edges and one-line neighbour hooks."""
        if not _is_memory_enabled():
            return {"success": False, "disabled": True, "error": MEMORY_DISABLED_MESSAGE}
        if scope is not None:
            try:
                MemoryScope(scope)
            except ValueError:
                raise InvalidRelatedArgument("scope") from None
        if limit < 1 or limit > 100:
            raise InvalidRelatedArgument("limit")
        if direction not in {"in", "out", "both"}:
            raise InvalidRelatedArgument("direction")
        if types is not None:
            from cli_agent_orchestrator.services.memory_relationship_service import VALID_TYPES

            if any(type_ not in VALID_TYPES for type_ in types):
                raise InvalidRelatedArgument("type")
        try:
            canonical = self._vault_keys(key)[0]
        except ValueError:
            raise InvalidRelatedArgument("key") from None
        candidate_scopes = (
            [scope]
            if scope is not None
            else [
                MemoryScope.SESSION.value,
                MemoryScope.PROJECT.value,
                MemoryScope.GLOBAL.value,
                MemoryScope.AGENT.value,
                MemoryScope.FEDERATED.value,
            ]
        )
        matches = []
        for candidate_scope in candidate_scopes:
            memory = await self.read_exact_key(
                key,
                scope=candidate_scope,
                terminal_context=terminal_context,
                record_access=False,
            )
            if memory is not None:
                matches.append(memory)
        if not matches:
            return {
                "success": False,
                "error_kind": "not_found",
                "error": f"memory not found: {canonical}",
            }
        matches = _prefer_given_key(matches, key)
        identities = {(memory.scope, self._effective_scope_id(memory)) for memory in matches}
        if scope is None and len(identities) > 1:
            scopes = list(dict.fromkeys(memory.scope for memory in matches))
            return {
                "success": False,
                "error_kind": "ambiguous_scope",
                "error": f"memory key is present in multiple scopes: {matches[0].key}",
                "scopes": scopes,
            }

        source = matches[0]
        source_scope_id = self._effective_scope_id(source)
        from cli_agent_orchestrator.services.memory_relationship_service import (
            MemoryRelationshipService,
        )

        walked = MemoryRelationshipService(self._db_session_factory).neighbours(
            source.scope,
            source_scope_id,
            [source.key],
            direction=direction,
            types=types,
            depth=depth,
            limit=min(max(limit * 4, 64), 400),
            source_kind=source.source_kind,
        )
        available_by_key = {}
        for neighbour_key in dict.fromkeys(edge.neighbour_key for edge in walked):
            memory = await self.read_exact_key(
                neighbour_key,
                scope=source.scope,
                scope_id=source_scope_id,
                terminal_context=terminal_context,
                record_access=False,
            )
            if memory is not None:
                available_by_key[memory.key] = memory
        reached = {source.key}
        edges: list[dict[str, Any]] = []
        neighbours: list[dict[str, Any]] = []
        emitted_neighbours: set[str] = set()
        for walked_edge in walked:
            relationship = walked_edge.relationship
            current_key = (
                relationship.source_key
                if walked_edge.direction == "out"
                else relationship.target_key
            )
            neighbour = available_by_key.get(walked_edge.neighbour_key)
            if current_key not in reached or neighbour is None:
                continue
            if neighbour.key not in emitted_neighbours and len(emitted_neighbours) >= limit:
                continue
            reached.add(neighbour.key)
            edges.append(
                {
                    "source_key": relationship.source_key,
                    "target_key": relationship.target_key,
                    "type": relationship.type,
                    "origin": relationship.origin,
                    "status": relationship.status,
                    "confidence": relationship.confidence,
                    "direction": walked_edge.direction,
                    "depth": walked_edge.depth,
                }
            )
            hook_content = neighbour.content
            if neighbour.source_kind == "vault":
                entry = re.split(r"(?m)^##\s+\d{4}-\d{2}-\d{2}T[^\n]+\n", hook_content)
                hook_content = entry[-1]
            hook = re.sub(r"\s+", " ", hook_content).strip()
            if neighbour.key not in emitted_neighbours:
                neighbours.append(
                    {
                        "key": neighbour.key,
                        "kind": neighbour.memory_type,
                        "hook": hook[:160],
                        "status": neighbour.lifecycle_status or "active",
                    }
                )
                emitted_neighbours.add(neighbour.key)
        return {
            "success": True,
            "key": source.key,
            "scope": source.scope,
            "scope_id": source_scope_id,
            "depth": min(max(int(depth), 1), 2),
            "edges": edges,
            "neighbours": neighbours,
        }

    async def recall_explain(
        self,
        query: str,
        scope: Optional[str] = None,
        memory_type: Optional[str] = None,
        limit: int = 10,
        terminal_context: Optional[dict] = None,
        scan_all: bool = False,
    ) -> Optional[dict]:
        """Compare default/relevance recall on demand, without access or expansion.

        Vault loading can still emit resolution warnings and truncation counters.
        Only the union of the two top-limit sets is reported, without memory text.
        """
        from cli_agent_orchestrator.services.memory_scoring import (
            RELEVANCE_RECENCY_FLOOR,
            RELEVANCE_RECENCY_SCALE_DAYS,
            relevance_recency_factor,
        )
        from cli_agent_orchestrator.services.settings_service import is_memory_explain_enabled

        if not _is_memory_enabled() or not is_memory_explain_enabled():
            return None
        if not query or not query.strip():
            raise ValueError("recall_explain requires a nonempty query")
        if not 1 <= limit <= 100:
            raise ValueError("recall_explain limit must be between 1 and 100")
        policy = _resolve_injection_policy(
            False,
            consumer="explicit_recall",
            terminal_id=(terminal_context or {}).get("terminal_id"),
        )
        from cli_agent_orchestrator.services.settings_service import is_memory_lifecycle_enabled

        lifecycle_on = is_memory_lifecycle_enabled()
        now = datetime.now(timezone.utc)
        default_pool = await self._recall_pool(
            query,
            scope,
            memory_type,
            limit,
            terminal_context,
            scan_all,
            "hybrid",
            "recency",
            policy,
        )
        relevance_pool = await self._recall_pool(
            query,
            scope,
            memory_type,
            limit,
            terminal_context,
            scan_all,
            "hybrid",
            "relevance",
            policy,
        )
        snapshot_rows = {self._identity(memory): memory for memory in relevance_pool.rows}
        for memory in default_pool.rows:
            snapshot_rows.setdefault(self._identity(memory), memory)
        superseded, superseded_failed = self._superseded_keys_with_status(
            list(snapshot_rows.values())
        )
        default_rows = self._order_candidates(
            default_pool.rows,
            scope,
            "recency",
            query=query,
            terminal_context=terminal_context,
            scan_all=scan_all,
            policy=policy,
            now=now,
            lifecycle_on=lifecycle_on,
            superseded_snapshot=superseded,
        )[:limit]
        scores: dict[tuple, RelevanceScore] = {}
        relevance_rows = self._order_candidates(
            relevance_pool.rows,
            scope,
            "relevance",
            query=query,
            terminal_context=terminal_context,
            scan_all=scan_all,
            policy=policy,
            now=now,
            lifecycle_on=lifecycle_on,
            all_term_identities=relevance_pool.all_term_identities,
            relevance_scores=scores,
            superseded_snapshot=superseded,
        )
        relevance_ranks = {self._identity(m): i for i, m in enumerate(relevance_rows, 1)}
        default_ranks = {self._identity(m): i for i, m in enumerate(default_rows, 1)}
        top_relevance = {self._identity(m) for m in relevance_rows[:limit]}
        union = {self._identity(m): m for m in relevance_rows[:limit]}
        for memory in default_rows:
            union.setdefault(self._identity(memory), memory)
        request = memory_eligibility.EligibilityRequest.from_context(
            "injected_context", terminal_context
        )
        from cli_agent_orchestrator.services.memory_provider_import_policy import (
            CuratorImportSource,
            CuratorStateSource,
        )

        check = memory_eligibility.begin_check(
            request, extra_sources=(CuratorImportSource(self), CuratorStateSource(self))
        )
        if superseded_failed:
            if check is None:
                check = memory_eligibility.EligibilityCheck(request, [])
            check.report_source_failure(
                "lifecycle.supersedes",
                len(snapshot_rows),
                purpose=None if lifecycle_on else "relevance_demotion",
            )
        verdicts: dict[tuple, tuple[str, ...]] = {}
        if check is not None:
            check.use_superseded_snapshot(superseded, failed_groups=superseded_failed)
            verdicts = {
                tuple(identity): reasons
                for identity, reasons in check.reasons(
                    [memory_eligibility.MemoryIdentity(*identity) for identity in union]
                ).items()
            }
        candidates = []
        for identity, memory in union.items():
            score = scores.get(identity)
            if score is None:
                # A default-only row has no lexical value in the relevance pool.
                factor = (
                    relevance_recency_factor(memory.updated_at, now=now)
                    if memory.scope == "project" and memory.source_kind == "native"
                    else 1.0
                )
                score = RelevanceScore(1, 0.0, factor, 0.0)
            rank = relevance_ranks.get(identity)
            default_rank = default_ranks.get(identity)
            candidates.append(
                {
                    "key": memory.key,
                    "scope": memory.scope,
                    "scope_id": identity[2],
                    "source_kind": memory.source_kind,
                    "tier": "all_terms" if score.tier == 0 else "partial",
                    "lexical": round(score.lexical, 4),
                    "recency_factor": round(score.recency_factor, 4),
                    "relevance": round(score.relevance, 4),
                    "relevance_rank": rank,
                    "recency_rank": default_rank,
                    "recovered": rank is not None and rank <= limit and default_rank is None,
                    "superseded": self._is_superseded(memory, superseded),
                    "injection": (
                        "excluded"
                        if identity in verdicts
                        else (
                            "unknown"
                            if lifecycle_on and (identity[1], identity[2]) in superseded_failed
                            else "eligible"
                        )
                    ),
                    "exclusion_reasons": list(verdicts.get(identity, ())),
                }
            )
        candidates.sort(
            key=lambda c: (
                c["relevance_rank"] if c["relevance_rank"] is not None else float("inf"),
                c["recency_rank"] if c["recency_rank"] is not None else float("inf"),
            )
        )
        denominator = max(len(top_relevance), len(default_ranks))
        all_term_count = sum(
            self._identity(m) in relevance_pool.all_term_identities for m in relevance_rows
        )
        return {
            "schema": "cao.memory.explain/1",
            "query": query,
            "search_mode": "hybrid",
            "limit": limit,
            "candidate_limit": self._candidate_limit(limit),
            "pool_size": len(relevance_rows),
            "lexical_degenerate": bool(scores)
            and all(score.lexical == 0.0 for score in scores.values()),
            "all_term_count": all_term_count,
            "partial_fill_count": len(relevance_rows) - all_term_count,
            "recency_floor": RELEVANCE_RECENCY_FLOOR,
            "recency_scale_days": RELEVANCE_RECENCY_SCALE_DAYS,
            "overlap_at_limit": (
                len(top_relevance & set(default_ranks)) / denominator if denominator else None
            ),
            "candidates": candidates,
            "lifecycle_enabled": lifecycle_on,
            "eligibility_errors": list(check.errors) if check is not None else [],
        }

    async def _recall_pool(
        self,
        query: Optional[str],
        scope: Optional[str],
        memory_type: Optional[str],
        limit: int,
        terminal_context: Optional[dict],
        scan_all: bool,
        search_mode: str,
        sort_by: str,
        policy: Optional[VaultInjectionPolicy],
        *,
        count_entries: bool = False,
        allowed_scopes: Optional[set[str]] = None,
        eligibility: Optional[memory_eligibility.EligibilityCheck] = None,
    ) -> RecallPool:
        """Select candidates without ordering, access increments or expansion."""
        eligibility_kwargs: dict[str, Any] = (
            {"eligibility": eligibility} if eligibility is not None else {}
        )
        relevance = sort_by == "relevance" and bool(query)
        candidate_limit = self._candidate_limit(limit) if relevance else limit
        if search_mode == "bm25":
            if not query:
                return RecallPool([], set(), sort_by)
            all_terms: set[tuple] = set()
            tier_kwargs: dict[str, Any] = (
                {"all_terms_first": True, "all_term_identities": all_terms} if relevance else {}
            )
            rows = self._bm25_search(
                query=query,
                scope=scope,
                scope_id=self._bm25_scope_id(scope, terminal_context),
                memory_type=memory_type,
                limit=candidate_limit,
                exclude_keys=set(),
                terminal_context=terminal_context,
                scan_all=scan_all,
                policy=policy,
                allowed_scopes=allowed_scopes,
                count_entries=count_entries,
                **tier_kwargs,
                **eligibility_kwargs,
            )
            if relevance:
                all_rows = [m for m in rows if self._identity(m) in all_terms]
                partials = [m for m in rows if self._identity(m) not in all_terms]
                rows = all_rows + partials[: max(0, limit - len(all_rows))]
            return RecallPool(rows, all_terms, sort_by)

        widen_candidates = (
            search_mode == "hybrid" and bool(query) and sort_by in {"score", "usage", "relevance"}
        )
        candidate_limit = self._candidate_limit(limit) if widen_candidates or relevance else limit
        metadata_results = await self._metadata_recall(
            query=query,
            scope=scope,
            memory_type=memory_type,
            limit=candidate_limit,
            terminal_context=terminal_context,
            scan_all=scan_all,
            policy=policy,
            allowed_scopes=allowed_scopes,
            count_entries=count_entries,
            **eligibility_kwargs,
        )
        if search_mode == "metadata" or not query:
            return RecallPool(
                metadata_results,
                {self._identity(m) for m in metadata_results} if relevance else set(),
                sort_by,
            )
        if widen_candidates:
            rows, all_terms = self._widened_hybrid_pool(
                metadata_results,
                query,
                scope,
                memory_type,
                limit,
                candidate_limit,
                terminal_context,
                scan_all,
                policy,
                allowed_scopes=allowed_scopes,
                count_entries=count_entries,
                **eligibility_kwargs,
            )
            return RecallPool(rows, all_terms, sort_by)

        # Legacy hybrid: metadata first, BM25 only fills remaining slots.
        exclude_keys = {m.key for m in metadata_results}
        remaining = max(0, limit - len(metadata_results))
        if remaining == 0:
            return RecallPool(metadata_results, set(), sort_by)
        bm25_results = self._bm25_search(
            query=query,
            scope=scope,
            scope_id=self._bm25_scope_id(scope, terminal_context),
            memory_type=memory_type,
            limit=remaining,
            exclude_keys=exclude_keys,
            terminal_context=terminal_context,
            scan_all=scan_all,
            policy=policy,
            allowed_scopes=allowed_scopes,
            count_entries=count_entries,
            **eligibility_kwargs,
        )
        return RecallPool(metadata_results + bm25_results, set(), sort_by)

    @staticmethod
    def _candidate_limit(limit: int) -> int:
        return max(
            limit,
            min(
                HYBRID_CANDIDATE_MAX, max(HYBRID_CANDIDATE_MIN, HYBRID_CANDIDATE_MULTIPLIER * limit)
            ),
        )

    def _widened_hybrid_pool(
        self,
        metadata_results: list[Memory],
        query: str,
        scope: Optional[str],
        memory_type: Optional[str],
        limit: int,
        candidate_limit: int,
        terminal_context: Optional[dict],
        scan_all: bool,
        policy: Optional[VaultInjectionPolicy],
        *,
        count_entries: bool = False,
        allowed_scopes: Optional[set[str]] = None,
        eligibility: Optional[memory_eligibility.EligibilityCheck] = None,
    ) -> tuple[list[Memory], set[tuple]]:
        """#961's identity merge and partial-fill contract, before final ranking."""
        eligibility_kwargs: dict[str, Any] = (
            {"eligibility": eligibility} if eligibility is not None else {}
        )
        by_identity: dict[tuple, Memory] = {}
        for memory in metadata_results:
            by_identity.setdefault(self._identity(memory), memory)
        metadata_identities = set(by_identity)
        all_term_identities: set[tuple] = set()
        # An untruncated metadata scan is a census of index-listed rows.
        # Check possible truncation or a shortfall after identity deduplication.
        if len(metadata_results) == candidate_limit or len(by_identity) < limit:
            bm25_results = self._bm25_search(
                query=query,
                scope=scope,
                scope_id=self._bm25_scope_id(scope, terminal_context),
                memory_type=memory_type,
                limit=candidate_limit,
                exclude_keys=set(),
                terminal_context=terminal_context,
                scan_all=scan_all,
                policy=policy,
                allowed_scopes=allowed_scopes,
                count_entries=count_entries,
                all_terms_first=True,
                all_term_identities=all_term_identities,
                **eligibility_kwargs,
            )
            partial_results = []
            for memory in bm25_results:
                if self._identity(memory) in all_term_identities:
                    by_identity.setdefault(self._identity(memory), memory)
                else:
                    partial_results.append(memory)
            if len(by_identity) < limit:
                for memory in partial_results:
                    by_identity.setdefault(self._identity(memory), memory)
                    if len(by_identity) >= limit:
                        break
        return list(by_identity.values()), metadata_identities | all_term_identities

    def _apply_sort_and_increment(
        self,
        results: list,
        scope: Optional[str],
        sort_by: str,
        limit: int,
        include_related: bool = False,
        query: Optional[str] = None,
        terminal_context: Optional[dict] = None,
        scan_all: bool = False,
        *,
        count_entries: bool = False,
        vault_candidates: Optional[Sequence[VaultCandidate]] = None,
        max_body_chars: int = 4096,
        policy: Optional[VaultInjectionPolicy] = None,
    ) -> list:
        """Compatibility wrapper: order, then slice and perform side effects."""
        ordered = self._order_candidates(
            results,
            scope,
            sort_by,
            query=query,
            terminal_context=terminal_context,
            scan_all=scan_all,
            vault_candidates=vault_candidates,
            max_body_chars=max_body_chars,
            policy=policy,
        )
        return self._finish_recall(
            ordered,
            scope,
            limit,
            include_related=include_related,
            count_entries=count_entries,
            terminal_context=terminal_context,
            policy=policy,
        )

    def _order_candidates(
        self,
        results: list,
        scope: Optional[str],
        sort_by: str,
        query: Optional[str] = None,
        terminal_context: Optional[dict] = None,
        scan_all: bool = False,
        *,
        vault_candidates: Optional[Sequence[VaultCandidate]] = None,
        max_body_chars: int = 4096,
        policy: Optional[VaultInjectionPolicy] = None,
        all_term_identities: Optional[set[tuple]] = None,
        now: Optional[datetime] = None,
        relevance_scores: Optional[dict[tuple, RelevanceScore]] = None,
        lifecycle_on: bool = False,
        superseded_snapshot: Optional[set] = None,
    ) -> list:
        """Order candidates only; never increment access or expand related rows."""
        from cli_agent_orchestrator.services.memory_scoring import (
            SCOPE_PRECEDENCE,
            normalise_bm25_scores,
            score_memory,
        )

        superseded: set = set()
        if sort_by != "recency":
            if sort_by != "relevance":
                self._enrich_access_counts(results)
            now_utc = now if now is not None else datetime.now(timezone.utc)
            if sort_by == "usage":
                results.sort(
                    key=lambda m: (
                        -int(getattr(m, "access_count", 0) or 0),
                        -m.updated_at.timestamp(),
                        m.key,
                    )
                )
            elif sort_by == "relevance":
                scores = self._rank_relevance(
                    results,
                    query,
                    terminal_context,
                    scope,
                    scan_all,
                    all_term_identities=all_term_identities or set(),
                    now=now_utc,
                    vault_candidates=vault_candidates,
                    max_body_chars=max_body_chars,
                    policy=policy,
                )
                if relevance_scores is not None:
                    relevance_scores.update(scores)
            else:  # "score"
                # Genuine 3-factor: score the WHOLE candidate set against the
                # query in one corpus, normalise per-batch, and feed that into
                # the lexical factor. Keyed by full identity so two same-slug
                # rows in different scopes never collide. No query / no
                # rank_bm25 → empty map → degrades to recency+usage.
                norm_bm25 = normalise_bm25_scores(
                    self._bm25_relevance(
                        query,
                        results,
                        terminal_context,
                        scope,
                        scan_all,
                        vault_candidates=vault_candidates,
                        max_body_chars=max_body_chars,
                        policy=policy,
                    )
                )
                composite = {
                    self._identity(m): score_memory(
                        norm_bm25.get(self._identity(m), 0.0),
                        m.updated_at,
                        int(getattr(m, "access_count", 0) or 0),
                        now=now_utc,
                    )
                    for m in results
                }
                results.sort(
                    key=lambda m: (
                        -composite[self._identity(m)],
                        -m.updated_at.timestamp(),
                        -int(getattr(m, "access_count", 0) or 0),
                        m.key,
                    )
                )
            if sort_by in {"score", "relevance"} or lifecycle_on:
                # FR-4.6: a memory that is the TARGET of an active supersedes edge
                # must not outrank active guidance merely by textual similarity.
                # Apply a stable demotion — superseded memories sink below
                # non-superseded ones while preserving the composite order within
                # each group. Best-effort; a store read failure leaves the order
                # unchanged. NULL confidence is NOT used here (never treated as
                # zero — NFR-2.3); this demotion is purely lifecycle-based.
                try:
                    superseded = (
                        superseded_snapshot
                        if superseded_snapshot is not None
                        else self._superseded_keys(results)
                    )
                    if superseded:
                        # Full (scope, scope_id, key) identity — see
                        # _superseded_keys. A (scope, key) comparison would
                        # cross-project-demote a same-named memory.
                        results.sort(key=lambda m: 1 if self._is_superseded(m, superseded) else 0)
                except Exception as e:  # noqa: BLE001 — non-blocking
                    logger.debug(f"superseded demotion skipped: {e}")
            if not scope:
                # Stable scope-precedence sort AFTER score/usage preserves
                # within-scope ordering while enforcing scope dominance.
                results.sort(key=lambda m: SCOPE_PRECEDENCE.get(m.scope, 99))

        if lifecycle_on:
            if sort_by == "recency":
                superseded = (
                    superseded_snapshot
                    if superseded_snapshot is not None
                    else self._superseded_keys(results)
                )
                results.sort(key=lambda m: 1 if self._is_superseded(m, superseded) else 0)
            for memory in results:
                memory.lifecycle_status = (
                    "superseded" if self._is_superseded(memory, superseded) else None
                )
        return results

    def _rank_relevance(
        self,
        results: list[Memory],
        query: Optional[str],
        terminal_context: Optional[dict],
        scope: Optional[str],
        scan_all: bool,
        *,
        all_term_identities: set[tuple],
        now: datetime,
        vault_candidates: Optional[Sequence[VaultCandidate]] = None,
        max_body_chars: int = 4096,
        policy: Optional[VaultInjectionPolicy] = None,
    ) -> dict[tuple, RelevanceScore]:
        """Rank the pool and return the exact unrounded values used in that rank."""
        from cli_agent_orchestrator.services.memory_scoring import (
            normalise_bm25_scores,
            relevance_recency_factor,
        )

        lexical = normalise_bm25_scores(
            self._bm25_relevance(
                query,
                results,
                terminal_context,
                scope,
                scan_all,
                vault_candidates=vault_candidates,
                max_body_chars=max_body_chars,
                policy=policy,
            )
        )
        values = {}
        for memory in results:
            identity = self._identity(memory)
            factor = (
                relevance_recency_factor(memory.updated_at, now=now)
                if memory.scope == "project" and memory.source_kind == "native"
                else 1.0
            )
            # The shared normalizer can retain negative scores in mixed-sign corpora.
            # Keep relevance bounded without changing the frozen score path.
            lex = max(0.0, min(1.0, lexical.get(identity, 0.0)))
            values[identity] = RelevanceScore(
                0 if identity in all_term_identities else 1, lex, factor, lex * factor
            )
        results.sort(
            key=lambda m: (
                values[self._identity(m)].tier,
                -values[self._identity(m)].relevance,
                -values[self._identity(m)].lexical,
                m.key,
                m.scope,
                self._effective_scope_id(m) or "",
                m.source_kind,
            )
        )
        return values

    def _finish_recall(
        self,
        results: list,
        scope: Optional[str],
        limit: int,
        include_related: bool = False,
        terminal_context: Optional[dict] = None,
        *,
        count_entries: bool = False,
        policy: Optional[VaultInjectionPolicy] = None,
        eligibility: Optional[memory_eligibility.EligibilityCheck] = None,
        lifecycle_on: bool = False,
        record_access: bool = True,
        superseded_snapshot: Optional[set] = None,
        target_plan: Optional[list[tuple[Memory, list[str]]]] = None,
    ) -> list:
        """Slice, bump only returned primaries, and optionally append related rows."""
        eligibility_kwargs: dict[str, Any] = (
            {"eligibility": eligibility} if eligibility is not None else {}
        )
        if target_plan is not None:
            eligibility_kwargs["target_plan"] = target_plan
        sliced = results[:limit]

        if record_access:
            # Best-effort access_count increment (non-blocking).
            try:
                reinforced = sliced
                if eligibility is not None and eligibility.request.purpose == "curated_recall":
                    from cli_agent_orchestrator.services.memory_provider_import_policy import (
                        has_provider_import_tag,
                        is_provider_import,
                    )

                    reinforced = []
                    for memory in sliced:
                        if not has_provider_import_tag(memory.tags):
                            reinforced.append(memory)
                            continue
                        try:
                            content = read_topic(Path(memory.file_path))
                        except (OSError, UnicodeError, TypeError):
                            continue
                        if not is_provider_import(memory.tags, content):
                            reinforced.append(memory)
                self._increment_access_count(reinforced)
            except Exception as e:  # noqa: BLE001 — non-blocking promise
                logger.warning(
                    "memory_increment_failed attempted=%d scope=%s",
                    len(sliced),
                    scope or "<all>",
                )
                logger.debug(f"recall increment failure detail: {e}")

        # Opt-in cross-reference expansion, appended AFTER the
        # limit slice (the caller asked for related; we deliver in addition).
        if include_related and sliced:
            try:
                sliced = self._expand_related(
                    sliced,
                    count_entries=count_entries,
                    terminal_id=(terminal_context or {}).get("terminal_id"),
                    policy=policy,
                    **eligibility_kwargs,
                )
            except Exception as e:  # noqa: BLE001 — non-blocking promise
                logger.warning(f"related expansion failed, returning primaries: {e}")

        if lifecycle_on:
            extras = [memory for memory in sliced if memory.is_related]
            if extras:
                superseded = superseded_snapshot if superseded_snapshot is not None else set()
                for memory in extras:
                    memory.lifecycle_status = (
                        "superseded" if self._is_superseded(memory, superseded) else None
                    )
        if eligibility is not None:
            for scope_value in MemoryScope:
                excluded_count, source_names = eligibility.exclusion_summary_for_scope(
                    scope_value.value
                )
                if excluded_count:
                    logger.info(
                        "memory_injection_excluded purpose=%s scope=%s count=%d sources=%s",
                        eligibility.request.purpose,
                        scope_value.value,
                        excluded_count,
                        ",".join(source_names),
                    )
        return sliced

    def _identity(self, m) -> tuple:
        """Full memory identity ``(key, scope, scope_id, source_kind)`` matching SQLite.

        Matches the metadata table's uniqueness constraint. Used to key usage
        enrich/increment and the composite-score dict so same-slug memories
        from different scopes or backends never collide.

        Uses ``_effective_scope_id`` (not raw ``m.scope_id``) so PROJECT rows
        — whose parsed Memory carries ``scope_id=None`` but whose SQLite row
        stores the project hash — match correctly. Mirrors the recovery the
        related-key expansion already performs.
        """
        return (m.key, m.scope, self._effective_scope_id(m), getattr(m, "source_kind", "native"))

    def _enrich_access_counts(self, memories: list) -> None:
        """Populate ``access_count`` on Memory objects from SQLite.

        Recall builds Memory objects by parsing wiki markdown files, which do
        not carry usage data; the scoring/usage sort needs ``access_count``
        from the metadata table. Best-effort: on any DB error the objects keep
        their default ``0`` and scoring degrades to recency-like behaviour.
        """
        if not memories:
            return
        try:
            from cli_agent_orchestrator.clients.database import MemoryMetadataModel

            keys = list({m.key for m in memories})
            with self._get_db_session() as db:
                rows = db.query(MemoryMetadataModel).filter(MemoryMetadataModel.key.in_(keys)).all()
                # Key the lookup by full identity including source_kind. A
                # bare-key or partial identity would cross-contaminate native
                # and vault rows which share a key and scope.
                by_identity = {
                    (r.key, r.scope, r.scope_id, r.source_kind): int(r.access_count or 0)
                    for r in rows
                }
            for m in memories:
                m.access_count = by_identity.get(self._identity(m), 0)
        except Exception as e:  # noqa: BLE001 — best-effort enrichment
            logger.debug(f"access_count enrichment skipped: {e}")

    def _increment_access_count(self, memories: list) -> None:
        """Batch UPDATE access_count and last_accessed_at.

        60s rate-limit via server-side ``julianday("now")``,
        not caller clock. Each row increments at most once per recall and at
        most once per 60s. Filtered rows still appear in results — only the
        increment is suppressed.

        Re-raises on DB error so the caller's handler produces the counts-only
        WARNING with row counts only (no content bytes).
        """
        if not memories:
            return
        from sqlalchemy import and_, func, or_, update

        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        # Match on full identity including source_kind, not bare key — the
        # table's uniqueness constraint. A partial UPDATE would bump rows
        # from another backend with the same key and scope.
        # OR-of-ANDs is used over tuple_().in_() because SQLite tuple-IN
        # compares scope_id with ``=``, which never matches the NULL that
        # global rows carry; ``.is_(None)`` is required for those.
        identities = {self._identity(m) for m in memories}
        identity_clause = or_(
            *[
                and_(
                    MemoryMetadataModel.key == k,
                    MemoryMetadataModel.scope == s,
                    MemoryMetadataModel.source_kind == source_kind,
                    (
                        MemoryMetadataModel.scope_id == sid
                        if sid is not None
                        else MemoryMetadataModel.scope_id.is_(None)
                    ),
                )
                for (k, s, sid, source_kind) in identities
            ]
        )
        with self._get_db_session() as db:
            stmt = (
                update(MemoryMetadataModel)
                .where(identity_clause)
                .where(
                    or_(
                        MemoryMetadataModel.last_accessed_at.is_(None),
                        func.julianday("now") - func.julianday(MemoryMetadataModel.last_accessed_at)
                        >= 60.0 / 86400.0,
                    )
                )
                .values(
                    access_count=MemoryMetadataModel.access_count + 1,
                    last_accessed_at=func.datetime("now"),
                )
            )
            db.execute(stmt)
            db.commit()

    async def _metadata_recall(
        self,
        query: Optional[str] = None,
        scope: Optional[str] = None,
        memory_type: Optional[str] = None,
        limit: int = 10,
        terminal_context: Optional[dict] = None,
        scan_all: bool = False,
        policy: Optional[VaultInjectionPolicy] = None,
        *,
        count_entries: bool = False,
        allowed_scopes: Optional[set[str]] = None,
        eligibility: Optional[memory_eligibility.EligibilityCheck] = None,
    ) -> list[Memory]:
        """Substring-match recall via index.md walk (Phase 1 path)."""
        results: list[Memory] = []

        # Determine native dirs and vault projections without enumerating vault
        # directories on this read path.
        search_dirs, vault_bindings, max_body_chars, vault_config = self._resolve_sources(
            scope, terminal_context, scan_all=scan_all
        )

        # Session/agent scopes share the global index. Bind both private tiers
        # to the caller's context even for an unscoped recall; context-free and
        # explicit scan_all calls preserve operator enumeration.
        private_scope_ids = self._private_recall_scope_ids(terminal_context, scan_all)

        for project_dir in search_dirs:
            index_path = project_dir / "wiki" / "index.md"
            if not index_path.exists():
                continue

            wiki_dir = project_dir / "wiki"
            wiki_resolved = os.path.realpath(str(wiki_dir))

            entries = self._parse_index(index_path)

            for entry in entries:
                entry = dict(entry)
                if entry["scope"] == MemoryScope.PROJECT.value:
                    entry["scope_id"] = (
                        project_dir.name
                        if project_dir.name not in {"global", "federated"}
                        else None
                    )
                # Filter by scope
                if scope and entry["scope"] != scope:
                    continue
                if allowed_scopes is not None and entry["scope"] not in allowed_scopes:
                    continue
                if self._native_entry_is_vault_mapped(
                    entry["scope"], entry.get("scope_id"), vault_config
                ):
                    continue
                # Filter by memory_type
                if memory_type and entry["memory_type"] != memory_type:
                    continue
                if not self._private_scope_is_visible(
                    entry["scope"], entry.get("scope_id"), private_scope_ids
                ):
                    continue

                # Read the wiki file
                wiki_file = wiki_dir / entry["relative_path"]
                resolved_wiki = Path(os.path.realpath(str(wiki_file)))
                # Guard against a crafted/corrupted index entry (e.g.
                # ``[x](../../../../etc/passwd)``) escaping this scope's wiki
                # directory and leaking an arbitrary out-of-base file as a
                # "memory". Mirrors get_memory_context_for_terminal: skip the
                # escaping entry rather than raising, keeping recall resilient
                # to a corrupted index.
                if not str(resolved_wiki).startswith(wiki_resolved + os.sep):
                    logger.warning(
                        f"Path traversal in index entry rejected: {entry.get('relative_path')}"
                    )
                    continue
                if not resolved_wiki.exists():
                    continue

                try:
                    file_content = read_topic(resolved_wiki)
                except (OSError, UnicodeError) as error:
                    logger.warning("Recall skipped an unreadable note: %s (%s)", wiki_file, error)
                    continue

                # Query matching: check if query terms appear in content (case-insensitive)
                if query and not _matches_all_terms(
                    query, _strip_version_preamble(current_wiki(file_content))
                ):
                    continue

                # Parse memory from file
                memory = self._parse_wiki_file(
                    wiki_file, file_content, entry, count_entries=count_entries
                )
                if memory:
                    results.append(memory)

        for candidate in self._vault_candidates(
            vault_bindings,
            require_injectable=False,
            terminal_id=(terminal_context or {}).get("terminal_id"),
            consumer="explicit_recall",
            policy=policy,
        ):
            if allowed_scopes is not None and candidate.binding.scope not in allowed_scopes:
                continue
            if memory_type and candidate.metadata.memory_type != memory_type:
                continue
            memory = load_candidate(
                candidate,
                max_body_chars=max_body_chars,
                require_injectable=candidate.require_injectable,
            )
            if memory is None:
                continue
            if query and not _matches_all_terms(query, memory.content):
                continue
            results.append(memory)

        # Sort by updated_at descending
        results.sort(key=lambda m: m.updated_at, reverse=True)

        # Apply scope precedence ordering when no scope filter
        if not scope:
            precedence = {
                MemoryScope.SESSION.value: 0,
                MemoryScope.PROJECT.value: 1,
                MemoryScope.GLOBAL.value: 2,
                MemoryScope.AGENT.value: 3,
                MemoryScope.FEDERATED.value: 4,
            }
            results.sort(key=lambda m: (precedence.get(m.scope, 99), -m.updated_at.timestamp()))

        if eligibility is None:
            return results[:limit]
        return list(
            islice(
                eligibility.eligible_in_order(
                    results,
                    lambda m: memory_eligibility.MemoryIdentity(*self._identity(m)),
                    max(1, limit),
                ),
                max(0, limit),
            )
        )

    def _resolve_sources(
        self,
        scope: Optional[str],
        terminal_context: Optional[dict],
        *,
        scan_all: bool,
    ) -> tuple[list[Path], list[VaultBinding], int, Any]:
        """Resolve native search directories plus indexed vault bindings.

        ``_get_search_dirs`` remains the native discovery implementation.  A
        vault source is selected from configuration and then queried through
        ``services.vault.reader``; it is never filesystem-enumerated here.
        """
        try:
            from cli_agent_orchestrator.services.settings_service import get_vault_config

            config = get_vault_config()
        except Exception as exc:
            # Binding is a security boundary: when live configuration cannot be
            # interpreted, CAO cannot know whether this scope is vault-owned.
            # Fail closed instead of exposing a retained native replica.
            logger.warning("vault recall sources unavailable; returning no content: %s", exc)
            return [], [], 4096, None
        from cli_agent_orchestrator.services.vault.binding import (
            VaultConfigUnavailableError,
            resolve,
        )

        native_dirs = self._get_search_dirs(scope, terminal_context, scan_all=scan_all)
        try:
            if not config.enabled:
                return native_dirs, [], config.max_recall_body_chars, config
            if scope is not None:
                scope_id = (
                    self.resolve_scope_id(scope, terminal_context)
                    if scope != MemoryScope.GLOBAL.value and terminal_context
                    else None
                )
                binding = resolve(scope, scope_id, vault_config=config)
                return (
                    [] if isinstance(binding, VaultBinding) else native_dirs,
                    [binding] if isinstance(binding, VaultBinding) else [],
                    config.max_recall_body_chars,
                    config,
                )
            bindings: list[VaultBinding] = []
            for vault in config.vaults:
                for mapping in vault.mappings:
                    if not scan_all and mapping.scope not in {
                        MemoryScope.GLOBAL.value,
                        MemoryScope.PROJECT.value,
                        MemoryScope.SESSION.value,
                    }:
                        continue
                    if scan_all:
                        binding_scope_id = mapping.scope_id
                    elif mapping.scope == MemoryScope.GLOBAL.value:
                        binding_scope_id = None
                    elif terminal_context:
                        binding_scope_id = self.resolve_scope_id(mapping.scope, terminal_context)
                    else:
                        continue
                    binding = resolve(mapping.scope, binding_scope_id, vault_config=config)
                    if isinstance(binding, VaultBinding) and binding not in bindings:
                        bindings.append(binding)
            return native_dirs, bindings, config.max_recall_body_chars, config
        except VaultConfigUnavailableError as exc:
            logger.warning("vault recall sources unavailable; returning no content: %s", exc)
            return [], [], 4096, None

    @staticmethod
    def _native_entry_is_vault_mapped(
        scope: str, scope_id: Optional[str], vault_config: Any
    ) -> bool:
        """Hide retained native replicas whenever configuration owns their scope."""
        if vault_config is None or not vault_config.enabled:
            return False
        from cli_agent_orchestrator.services.vault.binding import resolve

        return isinstance(resolve(scope, scope_id, vault_config=vault_config), VaultBinding)

    def _vault_candidates(
        self,
        bindings: list[VaultBinding],
        *,
        require_injectable: bool,
        terminal_id: RequesterIdentity = None,
        consumer: Literal["injected_context", "explicit_recall"],
        policy: Optional[VaultInjectionPolicy] = None,
    ) -> VaultCandidateBatch:
        policy = policy or _resolve_injection_policy(
            require_injectable, consumer=consumer, terminal_id=terminal_id
        )
        resolutions = []
        for binding in bindings:
            resolutions.append(
                resolve_candidates(
                    binding,
                    scope=binding.scope,
                    scope_id=binding.scope_id,
                    require_injectable=require_injectable,
                    terminal_id=terminal_id,
                    consumer=consumer,
                    policy=policy,
                )
            )
        return VaultCandidateBatch(
            tuple(candidate for resolution in resolutions for candidate in resolution),
            tuple(resolutions),
        )

    # -------------------------------------------------------------------------
    # BM25 fallback search
    # -------------------------------------------------------------------------

    @staticmethod
    def _bm25_tokenize(text: str) -> list[str]:
        """Lowercase, split on non-alphanumeric, drop empties."""
        return [t for t in re.split(r"[^a-zA-Z0-9]+", text.lower()) if t]

    def _bm25_relevance(
        self,
        query: Optional[str],
        memories: list,
        terminal_context: Optional[dict],
        scope: Optional[str],
        scan_all: bool,
        *,
        vault_candidates: Optional[Sequence[VaultCandidate]] = None,
        max_body_chars: int = 4096,
        policy: Optional[VaultInjectionPolicy] = None,
    ) -> dict:
        """Raw BM25 score per memory identity for the score-mode lexical factor.

        Scores against ``query`` over the FULL wiki corpus in the search dirs
        (the same corpus ``_bm25_search`` builds), not just the candidate
        ``memories``. The full corpus is essential for correct IDF: a candidate-
        only corpus collapses when every candidate contains the query term
        (df == N → negative IDF → all-zero). Scores are returned only for the
        identities present in ``memories``, keyed by the full metadata
        identity. The wiki corpus represents native memories, so its source
        discriminator is explicitly ``"native"``.

        Returns ``{}`` when not applicable (no query/candidates, ``rank_bm25``
        absent, no corpus); callers treat a missing key as ``0.0`` so score
        degrades to recency+usage. A document only scores when at least one
        query token actually appears in it — BM25 IDF can go negative on tiny
        corpora, so we cannot gate on score > 0 alone.
        """
        if not query or not memories:
            return {}
        try:
            from rank_bm25 import BM25Okapi  # type: ignore[import-untyped]
        except ImportError:
            logger.debug("rank_bm25 not installed; score-mode BM25 factor disabled")
            return {}

        query_tokens = self._bm25_tokenize(query)
        if not query_tokens:
            return {}
        query_token_set = set(query_tokens)

        # Build the corpus over every wiki file in the search dirs so IDF is
        # computed against the real document population, not just the matches.
        # A candidate-only corpus collapses when every candidate contains the
        # query term (df == N → negative IDF → all-zero).
        if vault_candidates is None:
            search_dirs, vault_bindings, max_body_chars, vault_config = self._resolve_sources(
                scope, terminal_context, scan_all=scan_all
            )
            # BM25 corpus population is deliberately ungated: withholding
            # non-injectable rows here changes IDF for rows we do return.
            vault_candidates = self._vault_candidates(
                vault_bindings,
                require_injectable=False,
                terminal_id=None,
                consumer="explicit_recall",
                policy=_BM25_CORPUS_POLICY,
            )
        else:
            search_dirs = self._get_search_dirs(scope, terminal_context, scan_all=scan_all)
            vault_config = None
        # Constrains the NATIVE corpus only. The wiki tree is a shared glob, so
        # session/agent rows need this post-hoc filter; vault candidates are
        # resolved per binding in `_resolve_sources` and never enumerated here.
        private_scope_ids = self._private_recall_scope_ids(terminal_context, scan_all)
        wanted = {self._identity(m) for m in memories}
        identities: list[Optional[tuple]] = []  # parallel to corpus_tokens
        corpus_tokens: list[list[str]] = []
        seen: set[Path] = set()
        for project_dir in search_dirs:
            wiki_root = project_dir / "wiki"
            if not wiki_root.exists():
                continue
            for wiki_file in wiki_root.rglob("*.md"):
                if wiki_file.name == "index.md" or wiki_file in seen:
                    continue
                seen.add(wiki_file)
                rel_parts = wiki_file.relative_to(wiki_root).parts
                if not rel_parts:
                    continue
                try:
                    tokens = self._bm25_tokenize(
                        _strip_version_preamble(current_wiki(read_topic(wiki_file)))
                    )
                except Exception:
                    continue
                file_scope = rel_parts[0]
                file_scope_id: Optional[str] = None
                if (
                    file_scope in (MemoryScope.SESSION.value, MemoryScope.AGENT.value)
                    and len(rel_parts) >= 3
                ):
                    file_scope_id = rel_parts[1]
                elif file_scope == MemoryScope.PROJECT.value:
                    # Project rows store the project-hash container as scope_id.
                    file_scope_id = project_dir.name if project_dir.name != "global" else None
                if self._native_entry_is_vault_mapped(file_scope, file_scope_id, vault_config):
                    continue
                if not self._private_scope_is_visible(file_scope, file_scope_id, private_scope_ids):
                    continue
                corpus_tokens.append(tokens)
                # Only track identities we'll report; others stay in the corpus
                # (for IDF) but map to None so they're skipped on readback.
                identity = (wiki_file.stem, file_scope, file_scope_id, "native")
                identities.append(identity if identity in wanted else None)
        for candidate in vault_candidates:
            memory = load_candidate(
                candidate,
                max_body_chars=max_body_chars,
                require_injectable=candidate.require_injectable,
            )
            if memory is None:
                continue
            corpus_tokens.append(self._bm25_tokenize(memory.content))
            identity = self._identity(memory)
            identities.append(identity if identity in wanted else None)

        if not corpus_tokens:
            return {}

        try:
            scores = BM25Okapi(corpus_tokens).get_scores(query_tokens)
        except Exception as e:  # noqa: BLE001 — best-effort lexical factor
            logger.debug(f"score-mode BM25 scoring skipped: {e}")
            return {}

        out: dict = {}
        for i, ident in enumerate(identities):
            # Report a wanted row only when it is a real lexical match.
            if ident is not None and query_token_set & set(corpus_tokens[i]):
                out[ident] = float(scores[i])
        return out

    def _bm25_search(
        self,
        query: str,
        scope: Optional[str],
        scope_id: Optional[str],
        memory_type: Optional[str],
        limit: int,
        exclude_keys: set,
        terminal_context: Optional[dict],
        scan_all: bool,
        *,
        count_entries: bool = False,
        vault_candidates: Optional[Sequence[VaultCandidate]] = None,
        max_body_chars: int = 4096,
        policy: Optional[VaultInjectionPolicy] = None,
        allowed_scopes: Optional[set[str]] = None,
        all_terms_first: bool = False,
        all_term_identities: Optional[set[tuple]] = None,
        eligibility: Optional[memory_eligibility.EligibilityCheck] = None,
    ) -> list[Memory]:
        """Rank wiki bodies by BM25 against ``query``.

        ``all_terms_first`` partitions matches before slicing, preserving BM25
        order within each group. Native checks use raw wiki text; vault checks
        use the loaded body, exactly as metadata recall does. This keeps partial
        hits from consuming the widened all-term candidate budget. When supplied,
        ``all_term_identities`` receives the returned all-term identities from
        that same scored-text snapshot; it is untouched when the flag is False.

        Returns ``[]`` (and logs at debug) if ``rank_bm25`` is unavailable —
        callers must continue gracefully without it.
        """
        try:
            from rank_bm25 import BM25Okapi  # type: ignore[import-untyped]
        except ImportError:
            logger.debug("rank_bm25 not installed; BM25 search disabled")
            return []

        query_tokens = self._bm25_tokenize(query)
        if not query_tokens:
            return []

        if vault_candidates is None:
            search_dirs, vault_bindings, max_body_chars, vault_config = self._resolve_sources(
                scope, terminal_context, scan_all=scan_all
            )
            # The corpus is intentionally ungated so hidden rows cannot alter
            # IDF. Result eligibility below still uses the caller's policy.
            vault_candidates = self._vault_candidates(
                vault_bindings,
                require_injectable=False,
                terminal_id=None,
                consumer="explicit_recall",
                policy=_BM25_CORPUS_POLICY,
            )
        else:
            search_dirs = self._get_search_dirs(scope, terminal_context, scan_all=scan_all)
            vault_config = None
        selection_policy = policy or _resolve_injection_policy(
            False,
            consumer="explicit_recall",
            terminal_id=(terminal_context or {}).get("terminal_id"),
        )
        # Native-corpus gate; see the note in `_bm25_scores`.
        private_scope_ids = self._private_recall_scope_ids(terminal_context, scan_all)
        allowed_project_scope_ids: Optional[set[str]] = None
        if scope == MemoryScope.PROJECT.value and scope_id:
            allowed_project_scope_ids = {scope_id}
            try:
                from cli_agent_orchestrator.clients.database import (
                    list_aliases_for_project,
                )

                for alias in list_aliases_for_project(scope_id):
                    if alias.get("kind") == "cwd_hash" and isinstance(alias.get("alias"), str):
                        allowed_project_scope_ids.add(alias["alias"])
            except Exception as e:
                logger.debug(f"alias scope enumeration failed: {e}")

        native_candidates: list[tuple[Path, dict]] = []
        seen: set[Path] = set()
        for project_dir in search_dirs:
            wiki_root = project_dir / "wiki"
            if not wiki_root.exists():
                continue
            for wiki_file in wiki_root.rglob("*.md"):
                if wiki_file.name == "index.md" or wiki_file in seen:
                    continue
                seen.add(wiki_file)
                rel_parts = wiki_file.relative_to(wiki_root).parts
                if not rel_parts:
                    continue
                file_scope = rel_parts[0]
                entry_scope_id: Optional[str] = None
                if (
                    file_scope
                    in (
                        MemoryScope.SESSION.value,
                        MemoryScope.AGENT.value,
                    )
                    and len(rel_parts) >= 3
                ):
                    entry_scope_id = rel_parts[1]
                elif file_scope == MemoryScope.PROJECT.value:
                    entry_scope_id = project_dir.name if project_dir.name != "global" else None

                if scope and file_scope != scope:
                    continue
                if allowed_scopes is not None and file_scope not in allowed_scopes:
                    continue
                if self._native_entry_is_vault_mapped(file_scope, entry_scope_id, vault_config):
                    continue
                if scope_id:
                    if (
                        file_scope == MemoryScope.PROJECT.value
                        and allowed_project_scope_ids is not None
                    ):
                        if entry_scope_id not in allowed_project_scope_ids:
                            continue
                    elif entry_scope_id != scope_id:
                        continue
                if not self._private_scope_is_visible(
                    file_scope, entry_scope_id, private_scope_ids
                ):
                    continue
                key = wiki_file.stem
                if key in exclude_keys:
                    continue

                # Peek at memory_type from header comment for filtering
                if memory_type:
                    try:
                        head = read_topic(wiki_file)[:512]
                    except (OSError, UnicodeError):
                        continue
                    file_type = (_topic_field(head, "type") or "").rstrip(" |")
                    if file_type != memory_type:
                        continue

                entry = {
                    "key": key,
                    "scope": file_scope,
                    "scope_id": entry_scope_id,
                    "memory_type": "",
                    "tags": "",
                    "relative_path": "/".join(rel_parts),
                }
                native_candidates.append((wiki_file, entry))

        corpus_tokens: list[list[str]] = []
        contents: list[str] = []
        candidates: list[tuple[Optional[Path], dict]] = []
        for wiki_file, entry in native_candidates:
            try:
                text = read_topic(wiki_file)
            except (OSError, UnicodeError):
                continue
            searchable = _strip_version_preamble(current_wiki(text))
            candidates.append((wiki_file, entry))
            contents.append(text if read_state_topic(text) else searchable)
            corpus_tokens.append(self._bm25_tokenize(searchable))
        vault_memories: dict[int, Memory] = {}
        vault_indexes: set[int] = set()
        for candidate in vault_candidates:
            if allowed_scopes is not None and candidate.binding.scope not in allowed_scopes:
                continue
            memory = load_candidate(
                candidate,
                max_body_chars=max_body_chars,
                require_injectable=candidate.require_injectable,
            )
            if memory is None:
                continue
            index = len(candidates)
            vault_indexes.add(index)
            candidates.append((None, {}))
            contents.append(memory.content)
            corpus_tokens.append(self._bm25_tokenize(memory.content))
            # The full indexed scope supplies IDF. Filters apply only to
            # returned candidates, never to the corpus population.
            if (
                _binding_policy_exit_arm(candidate.binding, selection_policy) is None
                and (memory_type is None or candidate.metadata.memory_type == memory_type)
                and candidate.metadata.key not in exclude_keys
            ):
                vault_memories[index] = memory

        if not candidates:
            return []

        bm25 = BM25Okapi(corpus_tokens)
        scores = bm25.get_scores(query_tokens)

        # BM25 IDF can go negative on tiny corpora when df > N/2, so we cannot
        # gate on score > 0 alone. A document only counts as a match when at
        # least one query token actually appears in it; ranking among matches
        # then uses the BM25 score directly.
        query_token_set = set(query_tokens)
        ranked = sorted(
            (
                (scores[i], i)
                for i in range(len(candidates))
                if query_token_set & set(corpus_tokens[i])
                and (i not in vault_indexes or i in vault_memories)
            ),
            key=lambda x: x[0],
            reverse=True,
        )
        all_term_indexes = set()
        if all_terms_first:
            all_term_indexes = {
                idx
                for _score, idx in ranked
                if _matches_all_terms(query, current_wiki(contents[idx]))
            }
            ranked.sort(key=lambda item: item[1] not in all_term_indexes)
        if eligibility is None:
            ranked = ranked[:limit]
        else:

            def ranked_identity(item):
                idx = item[1]
                if idx in vault_memories:
                    return memory_eligibility.MemoryIdentity(*self._identity(vault_memories[idx]))
                entry = candidates[idx][1]
                return memory_eligibility.MemoryIdentity(
                    entry["key"], entry["scope"], entry.get("scope_id"), "native"
                )

            ranked = list(
                islice(
                    eligibility.eligible_in_order(ranked, ranked_identity, max(1, limit)),
                    max(0, limit),
                )
            )

        results: list[Memory] = []
        for _score, idx in ranked:
            if idx in vault_memories:
                results.append(vault_memories[idx])
                if all_term_identities is not None and idx in all_term_indexes:
                    all_term_identities.add(self._identity(vault_memories[idx]))
                continue
            wiki_file, entry = candidates[idx]
            assert wiki_file is not None
            memory = self._parse_wiki_file(
                wiki_file, contents[idx], entry, count_entries=count_entries
            )
            if memory:
                results.append(memory)
                if all_term_identities is not None and idx in all_term_indexes:
                    all_term_identities.add(self._identity(memory))
        return results

    def _get_search_dirs(
        self,
        scope: Optional[str],
        terminal_context: Optional[dict],
        scan_all: bool = False,
    ) -> list[Path]:
        """Determine which project directories to search."""
        dirs: list[Path] = []

        # Always include global
        global_dir = self.base_dir / "global"
        if global_dir.exists():
            dirs.append(global_dir)

        # Include the machine-wide federated tier when present. The
        # ``.exists()`` guard preserves the byte-identical search-dir
        # invariant: with no federated memories on disk, the dir list is
        # unchanged from pre-federation behaviour.
        federated_dir = self.base_dir / "federated"
        if federated_dir.exists() and federated_dir not in dirs:
            dirs.append(federated_dir)

        if scan_all:
            # Enumerate all project-hash dirs (for CLI use where user owns the filesystem)
            if self.base_dir.exists():
                for child in sorted(self.base_dir.iterdir()):
                    if (
                        child.is_dir()
                        and child.name != "global"
                        and child.name != "federated"
                        and child not in dirs
                    ):
                        dirs.append(child)
        elif terminal_context:
            # Include the specific project dir for this terminal's cwd
            project_scope_id = self.resolve_scope_id("project", terminal_context)
            if project_scope_id:
                # ``project_scope_id`` is context-derived; validate + confine
                # under the base before touching the filesystem.
                try:
                    project_dir = Path(
                        safe_join_under_base(
                            str(self.base_dir), project_scope_id, description="scope_id"
                        )
                    )
                except ValueError:
                    project_dir = None
                if project_dir is not None and project_dir.exists() and project_dir not in dirs:
                    dirs.append(project_dir)
                # Also include legacy cwd-hash dirs recorded as aliases so
                # pre-U6 memories survive the canonical-id transition.
                try:
                    from cli_agent_orchestrator.clients.database import (
                        list_aliases_for_project,
                    )

                    for alias in list_aliases_for_project(project_scope_id):
                        if alias.get("kind") != "cwd_hash":
                            continue
                        # Alias names originate from stored git/cwd identities;
                        # validate + confine each before filesystem access.
                        try:
                            alias_dir = Path(
                                safe_join_under_base(
                                    str(self.base_dir),
                                    alias["alias"],
                                    description="alias",
                                )
                            )
                        except (ValueError, KeyError, TypeError):
                            continue
                        if alias_dir.exists() and alias_dir not in dirs:
                            dirs.append(alias_dir)
                except Exception as e:
                    logger.debug(f"alias dir enumeration failed: {e}")
        # Without context and scan_all=False, only global is safe (agent/MCP context).

        return dirs

    def _parse_index(self, index_path: Path) -> list[dict]:
        """Parse index.md and return entry metadata."""
        entries: list[dict] = []
        content = index_path.read_text(encoding="utf-8")
        current_scope: Optional[str] = None

        for line in content.splitlines():
            # Detect scope section headers
            if line.startswith("## "):
                section = line[3:].strip()
                # Section might be just "global", "project", "session", "agent"
                for s in MemoryScope:
                    if section == s.value or section.startswith(s.value):
                        current_scope = s.value
                        break
                continue

            # Parse entry lines: - [key](scope/key.md) — type:X tags:Y ~Ntok updated:Z
            match = parse_index_entry(line)
            if match and current_scope:
                relative_path = match.group("path")
                # Session/agent entries embed scope_id in the path
                # (e.g. ``session/<scope_id>/<key>.md``). Extract it
                # here so callers (CLI clear, recall→forget) can
                # target the right file without reconstructing the
                # original terminal_context.
                entry_scope_id: Optional[str] = None
                path_parts = relative_path.split("/")
                if len(path_parts) >= 3 and path_parts[0] in (
                    MemoryScope.SESSION.value,
                    MemoryScope.AGENT.value,
                ):
                    entry_scope_id = path_parts[1]

                entries.append(
                    {
                        "key": match.group("key"),
                        "relative_path": relative_path,
                        "memory_type": match.group("type"),
                        "tags": normalize_memory_tags(match.group("tags")),
                        "updated_at": match.group("updated"),
                        "scope": current_scope,
                        "scope_id": entry_scope_id,
                    }
                )

        return entries

    def _parse_wiki_file(
        self, wiki_file: Path, file_content: str, entry: dict, *, count_entries: bool = False
    ) -> Optional[Memory]:
        """Parse a wiki topic file into a Memory object."""
        memory, _ = self._parse_wiki_file_with_split(
            wiki_file, file_content, entry, count_entries=count_entries
        )
        return memory

    def _parse_pinned_ruling(self, topic: Path, file_content: str, key: str) -> Optional[Memory]:
        """Parse an approved ruling topic exactly as the v2 pin path reads it."""
        return self._parse_wiki_file(
            topic, file_content, {"key": key, "scope": "global", "scope_id": None}
        )

    def _parse_wiki_file_with_split(
        self, wiki_file: Path, file_content: str, entry: dict, *, count_entries: bool = False
    ) -> tuple[Optional[Memory], Optional[WikiContentSplit]]:
        """Parse a wiki topic and expose the content split used by recall."""
        from cli_agent_orchestrator.services.settings_service import is_memory_content_links_enabled

        def strip_see_also(section: str) -> str:
            # Preserve the branch result while avoiding settings reads without a trailing heading.
            if (
                "See Also" in section
                and self._has_trailing_see_also_heading(section)
                and not is_memory_content_links_enabled()
            ):
                return self._strip_recall_see_also(section)
            return self._strip_existing_see_also(section)

        if not entry.get(
            "_migration_receipts_empty", False
        ) and self._native_identity_is_migration_dormant(
            entry["key"], entry.get("scope", "global"), entry.get("scope_id")
        ):
            return None, None
        state = read_state_topic(file_content)
        if state is not None:
            stamp, body = section_text(state.live[-1])
            state_body_offset = len(file_content) - len(body) - int(file_content.endswith("\n"))
            # Feed only the actual entry boundary to the ordinary date and header parser.
            file_content = f"{state.current_header()}\n## {stamp}\n"
        # Extract id from comment
        id_match = re.search(r"<!-- id: ([a-f0-9\-]+)", file_content)
        memory_id = id_match.group(1) if id_match else str(uuid.uuid4())

        # Extract tags from comment
        preamble = file_content.split("\n## ", 1)[0]
        header_tags = _topic_header_tags(preamble)
        tags = (
            normalize_memory_tags(header_tags) if header_tags is not None else entry.get("tags", "")
        )

        # Extract scope from comment
        scope = _topic_field(file_content, "scope") or entry.get("scope", "global")

        # Extract type from comment
        memory_type = _topic_field(file_content, "type") or entry.get("memory_type", "project")

        # Clean up scope/type that may have trailing pipe
        scope = scope.rstrip(" |")
        memory_type = memory_type.rstrip(" |")

        from cli_agent_orchestrator.services.settings_service import is_memory_parser_lenient

        lines = file_content.splitlines()
        header_index = next(
            (index for index, line in enumerate(lines) if TOPIC_HEADER_RE.fullmatch(line)),
            -1,
        )
        body_lines = lines[header_index + 1 :] if header_index >= 0 else lines
        kind = read_kind(file_content)
        if (
            kind is not None
            and body_lines
            and body_lines[0].strip() == f"<!-- cao-kind: {kind} -->"
        ):
            body_lines.pop(0)
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        if body_lines and body_lines[0].startswith("# "):
            body_lines.pop(0)
            while body_lines and not body_lines[0].strip():
                body_lines.pop(0)
        compiled = bool(body_lines and _COMPILED_MARKER_RE.fullmatch(body_lines[0]))

        def _entry_time(name: str) -> Optional[datetime]:
            value = entry.get(name)
            if isinstance(value, datetime):
                return (
                    value.replace(tzinfo=timezone.utc)
                    if value.tzinfo is None
                    else value.astimezone(timezone.utc)
                )
            if isinstance(value, str):
                try:
                    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
                        tzinfo=timezone.utc
                    )
                except ValueError:
                    return None
            return None

        def _timestamp_boundaries(
            matches: list[re.Match[str]], group: int | str
        ) -> tuple[list[re.Match[str]], list[datetime], int]:
            first_index: Optional[int] = None
            first_match: Optional[re.Match[str]] = None
            first_time: Optional[datetime] = None
            for index, match in enumerate(matches):
                value = match.group(group)
                try:
                    first_time = datetime.strptime(
                        value if len(value) == 20 else value.replace("Z", ":00Z"),
                        "%Y-%m-%dT%H:%M:%SZ",
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                first_index = index
                first_match = match
                break
            if first_index is None or first_match is None or first_time is None:
                return [], [], 0

            for match in reversed(matches[first_index + 1 :]):
                value = match.group(group)
                try:
                    last_time = datetime.strptime(
                        value if len(value) == 20 else value.replace("Z", ":00Z"),
                        "%Y-%m-%dT%H:%M:%SZ",
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                return [first_match, match], [first_time, last_time], len(matches)
            return [first_match], [first_time], len(matches)

        def _parseable_entry_count(matches: list[re.Match[str]], group: int | str) -> int:
            # Validate the calendar fields directly: a strptime call per heading would
            # make the parse cost grow with the number of entries.
            count = 0
            for match in matches:
                value = match.group(group)
                try:
                    datetime(
                        int(value[0:4]),
                        int(value[5:7]),
                        int(value[8:10]),
                        int(value[11:13]),
                        int(value[14:16]),
                        int(value[17:19]) if len(value) == 20 else 0,
                    )
                except ValueError:
                    continue
                count += 1
            return count

        lenient = is_memory_parser_lenient()
        heading_matches: list[re.Match[str]] = []
        timestamps: list[datetime] = []
        entry_count = 0
        timestamp_candidates = list(
            (_CANONICAL_ENTRY_HEADING_RE if compiled else _LEGACY_ENTRY_TIMESTAMP_RE).finditer(
                file_content
            )
        )
        timestamp_matches, timestamps, _entry_count = _timestamp_boundaries(timestamp_candidates, 1)
        use_legacy_split = False
        if not compiled and not lenient:
            if not timestamps:
                return None, None
            use_legacy_split = True
        elif not compiled and timestamps:
            use_legacy_split = True
        elif not compiled:
            heading_matches, timestamps, _entry_count = _timestamp_boundaries(
                list(_LENIENT_ENTRY_HEADING_RE.finditer(file_content)),
                "timestamp",
            )
        entry_dates: list[datetime] = []
        if count_entries and not compiled:
            entry_dates = [
                timestamp
                for _, timestamp in _parseable_entry_boundaries(file_content, lenient=lenient)
            ]
            entry_count = len(entry_dates)
        hidden_uncounted_entries = (
            count_entries
            and not compiled
            and _parseable_entry_count(timestamp_candidates, 1) > entry_count
        )

        if timestamps:
            created_at = timestamps[0]
            updated_at = timestamps[-1]
        else:
            # Leniency applies only to an otherwise-canonical topic. A random
            # Markdown file in the wiki tree must not become a memory merely
            # because its filename resembles a key.
            header_match = next(
                (
                    TOPIC_HEADER_RE.fullmatch(line)
                    for line in file_content.splitlines()
                    if TOPIC_HEADER_RE.fullmatch(line) is not None
                ),
                None,
            )
            if header_match is not None:
                try:
                    uuid.UUID(header_match.group("id"))
                    MemoryScope(header_match.group("scope").strip())
                    MemoryType(header_match.group("type").strip())
                except ValueError:
                    return None, None
                memory_id = header_match.group("id")
                scope = header_match.group("scope").strip()
                memory_type = header_match.group("type").strip()
                tags = normalize_memory_tags(header_match.group("tags"))
            elif (
                not compiled
                and _timestamp_boundaries(
                    list(_VERSION_SECTION_HEADING_RE.finditer(file_content)), "timestamp"
                )[1]
            ):
                # #1859: a heading with a time anywhere in it, such as
                # ``## Status (<ts>)``, made this note visible before the
                # narrowing, without a header check. Keep that tolerance, with
                # the loose header values, but split the new way: the whole
                # body, minus the header comment line that did not match.
                try:
                    MemoryScope(scope)
                    MemoryType(memory_type)
                except ValueError:
                    return None, None
                while body_lines and (
                    not body_lines[0].strip() or body_lines[0].startswith("<!-- id:")
                ):
                    body_lines.pop(0)
            else:
                return None, None

            file_time = datetime.fromtimestamp(wiki_file.stat().st_mtime, tz=timezone.utc)
            updated_at = _entry_time("updated_at") or file_time
            # The index has no created date, so it is the file mtime, which is
            # later than updated for a file edited after its store (#1859).
            created_at = min(_entry_time("created_at") or file_time, updated_at)

        history_range: Optional[tuple[int, int]] = None
        if state is not None:
            latest_section, latest_start = body, state_body_offset
            latest_content = strip_see_also(body).strip()
            created_at = datetime.fromisoformat(state.first)
            entry_count = state.earlier + len(state.live)
        elif compiled or not timestamps:
            if compiled:
                body_lines.pop(0)
                while body_lines and not body_lines[0].strip():
                    body_lines.pop(0)
            if compiled and body_lines and _CANONICAL_ENTRY_HEADING_RE.fullmatch(body_lines[0]):
                body_lines.pop(0)
                while body_lines and not body_lines[0].strip():
                    body_lines.pop(0)
            latest_section = "\n".join(body_lines).strip()
            latest_content = strip_see_also(latest_section).strip()
            latest_start = (
                timestamp_matches[-1].end()
                if timestamp_matches
                else file_content.find(body_lines[0]) if body_lines else len(file_content)
            )
        elif not use_legacy_split:
            latest_start = heading_matches[-1].end("timestamp")
            latest_section = file_content[latest_start:].strip()
            latest_content = strip_see_also(latest_section).strip()
            if len(heading_matches) > 1:
                history_range = (heading_matches[0].start(), heading_matches[-1].start())
        else:
            latest_start = timestamp_matches[-1].end()
            latest_section = file_content[latest_start:].strip()
            latest_content = strip_see_also(latest_section).strip() if lenient else latest_section
            if len(timestamp_matches) > 1:
                history_range = (timestamp_matches[0].start(), timestamp_matches[-1].start())

        # A timestamp is sufficient structural evidence that this is a stored
        # topic.  In lenient mode the derived See-Also projection is stripped
        # from content, but a See-Also-only topic must remain listable/exportable
        # just as it was under the legacy parser.  Headingless header-only files
        # still have neither content nor timestamps and remain invisible.
        if not latest_content and not timestamps:
            return None, None

        fact_date = min(timestamps) if timestamps else created_at
        if state is not None:
            fact_date = created_at
        elif entry_dates:
            fact_date = min(entry_dates)
        if compiled and count_entries:
            compiled_fact_dates = []
            for match in _COMPILED_ENTRY_HEADING_RE.finditer(file_content):
                try:
                    compiled_fact_dates.append(
                        datetime.strptime(
                            (
                                match.group("timestamp")
                                if len(match.group("timestamp")) == 20
                                else match.group("timestamp").replace("Z", ":00Z")
                            ),
                            "%Y-%m-%dT%H:%M:%SZ",
                        ).replace(tzinfo=timezone.utc)
                    )
                except ValueError:
                    continue
            if compiled_fact_dates:
                fact_date = min(compiled_fact_dates)

        memory = Memory(
            id=memory_id,
            key=entry["key"],
            memory_type=memory_type,
            scope=scope,
            scope_id=entry.get("scope_id"),
            file_path=str(wiki_file),
            tags=tags,
            kind=kind,
            source_provider=None,
            source_terminal_id=None,
            created_at=created_at,
            updated_at=updated_at,
            content=latest_content,
            fact_date=fact_date,
            edited_at=(
                max(entry_dates) if entry_dates else (max(timestamps) if timestamps else updated_at)
            ),
            earlier_entries=0 if compiled else max(0, entry_count - 1),
            content_truncated=hidden_uncounted_entries,
        )
        split = WikiContentSplit(
            latest_section=latest_section,
            latest_start=latest_start,
            history_range=history_range,
        )
        return memory, split

    # -------------------------------------------------------------------------
    # Forget
    # -------------------------------------------------------------------------

    async def forget(
        self,
        key: str,
        scope: str = "project",
        terminal_context: Optional[dict] = None,
        scope_id: Optional[str] = None,
        target: Literal["binding", "native"] = "binding",
        *,
        set_aside_if: Optional[Callable[[bytes], bool]] = None,
    ) -> ForgetResult:
        """Remove a memory from its binding or an explicitly native target.

        ``set_aside_if`` is for a native note that lives on in a vault. Its file is
        renamed, not deleted, and only if this check of its bytes, made under the note's
        lock, is true. ``paths`` has the new name.

        If scope_id is provided directly it is used as-is (for cleanup).
        Otherwise it is resolved from terminal_context.

        Raises ``MemoryDisabledError`` when ``memory.enabled`` is False
        (U5 / SC-6) — no filesystem or SQLite writes happen.
        """
        if not _is_memory_enabled():
            raise MemoryDisabledError(MEMORY_DISABLED_MESSAGE)

        given_key = key
        # Never the sanitised form of a valid key: that names another note.
        key = self._vault_keys(key)[0]
        ruling_refusal: Optional[ValueError] = None
        try:
            self._require_writable_key(key)
        except ValueError as exc:
            # A hand-made note filed under the given name is a different note, so
            # a refusal that names the resolved key is decided after that lookup.
            if given_key == self._sanitize_key(given_key):
                raise
            ruling_refusal = exc
        if scope_id is None:
            scope_id = self.resolve_scope_id(scope, terminal_context)
        if target not in {"binding", "native"}:
            raise ValueError(f"unsupported forget target: {target!r}")
        if set_aside_if is not None and target != "native":
            raise ValueError("only a native note can be set aside")

        vault_config = None
        if target == "binding":
            from cli_agent_orchestrator.services.settings_service import get_vault_config
            from cli_agent_orchestrator.services.vault.binding import resolve

            vault_config = get_vault_config()
            binding = resolve(scope, scope_id, vault_config=vault_config)
            if isinstance(binding, VaultBinding):
                vault = next(
                    (item for item in vault_config.vaults if item.id == binding.vault_id),
                    None,
                )
                if vault is None:
                    raise ValueError(f"vault binding references unknown vault {binding.vault_id!r}")
                if ruling_refusal is not None:
                    raise ruling_refusal
                # Cancellation after dispatch means outcome unknown. The
                # thread-confined worker still commits or fails atomically and
                # releases the lock before it exits.
                result = await _offload_vault_projection(
                    vault,
                    self._deindex_vault_memory,
                    key,
                    binding,
                    vault,
                )
                if result.action == "absent":
                    await asyncio.to_thread(
                        self._blank_usage_receipts,
                        (key, binding.scope, binding.scope_id, "vault"),
                    )
                return result

        # A hand-made note filed under the given name wins over the note stored
        # under the sanitised name, which is a different note.
        native_key = (
            self._exact_native_forget_key(
                given_key,
                scope,
                scope_id,
                vault_owned_hidden=target == "binding",
                vault_config=vault_config,
            )
            or key
        )
        if native_key != key:
            self._require_writable_key(native_key)
        elif ruling_refusal is not None:
            raise ruling_refusal

        self.get_wiki_path(scope, scope_id, native_key)  # refuses a bad identity before the thread

        def forget_and_blank() -> ForgetResult:
            # One thread for both, so a cancelled caller cannot blank before the delete.
            try:
                return self._forget_native_memory(
                    native_key, scope, scope_id, set_aside_if=set_aside_if
                )
            finally:
                # Also when a step after the file's removal failed.
                self._blank_usage_receipts((native_key, scope, scope_id, "native"))

        return await asyncio.to_thread(forget_and_blank)

    def _usage_note_exists(
        self, key: str, scope: str, scope_id: Optional[str], source_kind: str
    ) -> bool:
        """Whether the note a usage receipt names can still be read."""
        if source_kind != "vault":
            return self.get_wiki_path(scope, scope_id, key).exists()
        from cli_agent_orchestrator.clients.database import (
            VAULT_NOTE_SCOPE_ID_SENTINEL,
            VaultNoteModel,
        )
        from cli_agent_orchestrator.services.settings_service import get_vault_config
        from cli_agent_orchestrator.services.vault.binding import resolve

        # Rows of a vault that is no longer used stay ``indexed``, so ask for this vault's.
        binding = resolve(scope, scope_id, vault_config=get_vault_config())
        if not isinstance(binding, VaultBinding):
            return False
        with self._get_db_session() as db:
            indexed = db.query(VaultNoteModel.note_uid).filter(
                VaultNoteModel.vault_id == binding.vault_id,
                VaultNoteModel.scope == scope,
                VaultNoteModel.scope_id == (scope_id or VAULT_NOTE_SCOPE_ID_SENTINEL),
                VaultNoteModel.cao_key == key,
                VaultNoteModel.status == "indexed",
            )
            return indexed.first() is not None

    def _blank_usage_receipts(
        self,
        *notes: tuple[str, str, Optional[str], str],
        attempts: Optional[int] = None,
        replaced: bool = False,
    ) -> None:
        """Take the names of those ``notes`` that are gone out of the usage receipts.

        ``replaced``: they are gone, although a new note has each name now.

        Never raises. Runs whether or not receipts are being recorded now, on the
        database this service uses. The receipts' counts stay. It can wait for the
        database, so call it from a worker thread and without holding a lock.
        """
        gone = []
        failed: dict[str, str] = {}  # by source kind
        for note in notes:
            if note[3] == "vault" and "vault" in failed:
                continue  # it would wait for the same database
            try:
                if replaced or not self._usage_note_exists(*note):
                    gone.append(note)
            except Exception as exc:  # noqa: BLE001 — the other notes still count
                failed[note[3]] = type(exc).__name__
        if failed:
            logger.warning(
                "Could not check whether every note in the memory usage receipts still exists: %s",
                ", ".join(failed.values()),
            )
        if not gone:
            return
        try:
            from cli_agent_orchestrator.services import memory_usage_receipt

            database_file = None
            if self._db_engine is not None:
                database_file = self._db_engine.url.database or ":memory:"
            memory_usage_receipt.blank_notes(gone, database_file=database_file, attempts=attempts)
        except Exception as exc:  # noqa: BLE001 — never fail a completed forget
            logger.warning(
                "A forgotten note's name may still be in the memory usage receipts: %s",
                type(exc).__name__,
            )

    def _forget_native_memory(
        self,
        key: str,
        scope: str,
        scope_id: Optional[str],
        *,
        _lock_held: bool = False,
        set_aside_if: Optional[Callable[[bytes], bool]] = None,
    ) -> ForgetResult:
        """Remove only CAO-owned native state, without binding resolution.

        The caller blanks the usage receipts afterwards: that can wait for the database.
        """
        self._require_writable_key(key)
        wiki_path = self.get_wiki_path(scope, scope_id, key, refuse_links=set_aside_if is not None)
        if _lock_held:
            return self._forget_native_memory_locked(wiki_path, key, scope, scope_id, set_aside_if)
        if (
            set_aside_if is None
            and not wiki_path.parent.exists()
            and not self._native_note_is_named(key, scope, scope_id)
        ):
            # Nothing to remove, so no lock: it would create the folder. A save that
            # starts now comes after this forget.
            return ForgetResult("absent", "native", str(wiki_path))
        # The lock creates the folder if a hand-removed one left the note named.
        with _topic_lock(wiki_path):
            self._require_writable_key(key)
            return self._forget_native_memory_locked(wiki_path, key, scope, scope_id, set_aside_if)

    def _exact_native_forget_key(
        self,
        given_key: str,
        scope: str,
        scope_id: Optional[str],
        *,
        vault_owned_hidden: bool = True,
        vault_config: Any = None,
    ) -> Optional[str]:
        """The key forget removes for given_key: the exact hand-made file name, else None.

        Uses the same exact-key resolver as the exact-key read, so
        forget("Old_Note") removes Old_Note.md whenever a read of "Old_Note"
        opens it, and never the note stored under the sanitised key oldnote.
        Returns None when sanitising leaves the key unchanged or no hand-made
        note in this scope carries exactly that file name; forget then uses
        the sanitised key as before. Like the read, a vault-mapped scope hides
        its retained native files. The scope id is already the one this forget
        targets, so no other private scope is searched. An explicit native
        target (vault_owned_hidden=False) still removes the retained native
        file, as it does for the sanitised key.
        """
        if given_key == self._sanitize_key(given_key):
            return None
        # forget loads the vault config before it gets here, and a load failure
        # raises there, so this helper uses that config instead of loading again.
        if not vault_owned_hidden:
            vault_config = None
        project_dir = self._get_project_dir(scope, scope_id)
        try:
            validate_path_component(given_key, "key")
        except ValueError:
            return None
        if project_dir.exists():
            try:
                target = Path(os.path.realpath(str(self.get_wiki_path(scope, scope_id, given_key))))
            except ValueError:
                return None
            matches = self._exact_native_note_files(
                given_key,
                scope,
                scope_id,
                [project_dir],
                vault_config,
                {},
            )
            if any(path == target for path, _scope, _scope_id in matches):
                return given_key

        # Reads also open hand-made notes in legacy cwd-hash folders. Never fall
        # back to deleting a different note under the sanitised key in that case.
        if scope == MemoryScope.PROJECT.value and scope_id:
            from cli_agent_orchestrator.clients.database import list_aliases_for_project

            alias_dirs: list[Path] = []
            for alias in list_aliases_for_project(scope_id):
                if alias.get("kind") != "cwd_hash":
                    continue
                try:
                    alias_dir = Path(
                        safe_join_under_base(
                            str(self.base_dir), alias["alias"], description="alias"
                        )
                    )
                except (ValueError, KeyError, TypeError):
                    continue
                if alias_dir != project_dir and alias_dir.exists() and alias_dir not in alias_dirs:
                    alias_dirs.append(alias_dir)
            if alias_dirs and self._exact_native_note_matches(
                given_key,
                scope,
                None,
                alias_dirs,
                vault_config,
                {},
            ):
                raise ValueError(
                    f"{given_key} is a hand-made note in a legacy project alias folder. "
                    f"No note was deleted. To remove the note stored under the sanitised key, "
                    f"use {self._sanitize_key(given_key)!r}."
                )
        return None

    def _native_note_is_named(self, key: str, scope: str, scope_id: Optional[str]) -> bool:
        """Whether an index line or a row forget removes still names the note. Reads only.

        True when a check fails, so that forget takes the lock and cleans up as usual.
        """
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel
        from cli_agent_orchestrator.clients.database import engine as default_engine
        from cli_agent_orchestrator.services.memory_entities import topic_has_mentions
        from cli_agent_orchestrator.services.memory_relationship_service import (
            MemoryRelationshipService,
        )

        try:
            index_path = self.get_index_path(scope, scope_id)
            if index_path.exists():
                lines = index_path.read_text(encoding="utf-8").splitlines()
                if any(_index_line_names(line, scope, scope_id, key) for line in lines):
                    return True
            with self._get_db_session() as db:
                # The native row that _delete_metadata removes.
                row = db.query(MemoryMetadataModel.id).filter(
                    MemoryMetadataModel.key == key,
                    MemoryMetadataModel.scope == scope,
                    MemoryMetadataModel.source_kind == "native",
                    MemoryMetadataModel.scope_id == scope_id,  # None becomes IS NULL
                )
                if row.first() is not None:
                    return True
            if MemoryRelationshipService().has_rows_for_key(scope, scope_id, key):
                return True
            return topic_has_mentions(self._db_engine or default_engine, scope, scope_id, key)
        except Exception as exc:  # noqa: BLE001 — the locked clean-up handles errors
            logger.warning(
                "Memory forget check failed, taking the note lock: %s", type(exc).__name__
            )
            return True

    @staticmethod
    def _set_note_aside(wiki_path: Path, unchanged: Callable[[bytes], bool]) -> Path:
        """Rename a note so that nothing reads it any more. The caller holds its lock.

        Everything that lists notes takes only ``*.md`` files, as for ``<key>.md.bak``.
        """
        if not wiki_path.is_file() or not unchanged(wiki_path.read_bytes()):
            raise MemoryNoteChangedError(f"{wiki_path.name} changed, so it was not set aside")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        name = f"{wiki_path.name}.moved-{stamp}"
        aside, number = wiki_path.with_name(name), 1
        while True:
            try:
                aside.touch(exist_ok=False)  # take the name: rename would overwrite a file
                break
            except FileExistsError:
                number += 1
                aside = wiki_path.with_name(f"{name}-{number}")
        try:
            wiki_path.rename(aside)
        except OSError:
            aside.unlink()
            raise
        return aside

    def _forget_native_memory_locked(
        self,
        wiki_path: Path,
        key: str,
        scope: str,
        scope_id: Optional[str],
        set_aside_if: Optional[Callable[[bytes], bool]] = None,
    ) -> ForgetResult:
        aside: Optional[Path] = None
        if set_aside_if is not None:
            aside = self._set_note_aside(wiki_path, set_aside_if)
        elif not wiki_path.exists():
            if self.get_index_path(scope, scope_id).exists():
                now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                self._update_index(scope, scope_id, key, "", "", "", now_ts, "remove")
            # Drop any stale SQLite row so metadata stays consistent
            # with the wiki even when the file vanished out-of-band.
            try:
                self._delete_metadata(key, scope, scope_id)
            except Exception as e:
                logger.warning(f"Memory metadata SQLite delete failed (key={key}): {e}")
            # Purge only native-produced relationships. Vault-origin rows are
            # deliberately retained with their vault metadata projection.
            self._purge_relationships(key, scope, scope_id)
            from cli_agent_orchestrator.clients.database import engine as default_engine
            from cli_agent_orchestrator.services.memory_entities import forget_topic

            try:
                forget_topic(self._db_engine or default_engine, scope, scope_id, key)
            except Exception:  # noqa: BLE001 — projection is recoverable by repair
                logger.warning(
                    "Memory entity forget deferred after native cleanup (scope=%s)", scope
                )
            return ForgetResult("absent", "native", str(wiki_path))

        # Delete the wiki file
        if aside is None:
            wiki_path.unlink()
            logger.info(f"Deleted memory file: {wiki_path}")

        # Update index.md. Pass the current timestamp so the index header
        # reflects the time of the most recent change (a delete is a
        # change too).
        now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            self._update_index(scope, scope_id, key, "", "", "", now_ts, "remove")
        except Exception as e:
            if aside is not None:  # still listed, so the note must stay readable
                try:
                    os.link(aside, wiki_path)  # unlike rename, never overwrites a new file
                except OSError:
                    raise RuntimeError(f"{e}. The original is now in {aside}") from e
                aside.unlink()
            raise

        # Drop the SQLite metadata row alongside the file.
        try:
            self._delete_metadata(key, scope, scope_id)
        except Exception as e:
            logger.warning(f"Memory metadata SQLite delete failed (key={key}): {e}")

        # Drop the typed relationship rows too (issue #511 / PR #524 review):
        # the file, the index entry and the metadata row are all gone, so any
        # edge touching this key is dangling. A note set aside lives on under its key.
        if aside is None:
            self._purge_relationships(key, scope, scope_id)
        from cli_agent_orchestrator.clients.database import engine as default_engine
        from cli_agent_orchestrator.services.memory_entities import forget_topic

        try:
            forget_topic(self._db_engine or default_engine, scope, scope_id, key)
        except Exception:  # noqa: BLE001 — projection is recoverable by repair
            logger.warning("Memory entity forget deferred after native cleanup (scope=%s)", scope)

        return ForgetResult("deleted", "native", str(wiki_path), (str(aside or wiki_path),))

    def _deindex_vault_memory(
        self, key: str, binding: VaultBinding, vault: "VaultSpec"
    ) -> ForgetResult:
        """Remove derived state for a vault note without modifying its file."""
        from cli_agent_orchestrator.clients.database import (
            VAULT_NOTE_SCOPE_ID_SENTINEL,
            MemoryMetadataModel,
            VaultExclusionModel,
            VaultNoteModel,
        )
        from cli_agent_orchestrator.services.memory_relationship_service import (
            MemoryRelationshipService,
        )
        from cli_agent_orchestrator.services.vault.vault_lock import (
            VAULT_PROJECTION_LOCK_INTERACTIVE_TIMEOUT_S,
            vault_projection_lock,
        )

        scope_id = binding.scope_id
        stored_scope_id = scope_id if scope_id is not None else VAULT_NOTE_SCOPE_ID_SENTINEL
        deferred_relationship_audits: list[Callable[[], None]] = []
        committed = False
        native: Optional[ForgetResult] = None
        operation_error: Optional[Exception] = None
        operation_traceback: Any = None
        with (
            vault_projection_lock(
                vault,
                timeout=VAULT_PROJECTION_LOCK_INTERACTIVE_TIMEOUT_S,
            ),
            _topic_lock(
                self.get_wiki_path(binding.scope, scope_id, key),
            ),
        ):
            try:
                with self._get_db_session() as db:
                    with db.begin():
                        note = (
                            db.query(VaultNoteModel)
                            .filter(
                                VaultNoteModel.vault_id == binding.vault_id,
                                VaultNoteModel.scope == binding.scope,
                                VaultNoteModel.scope_id == stored_scope_id,
                                VaultNoteModel.cao_key == key,
                            )
                            .one_or_none()
                        )
                        if note is None:
                            return ForgetResult("absent", "vault", None)
                        exclusion_identity = {
                            "vault_id": binding.vault_id,
                            "scope": binding.scope,
                            "scope_id": stored_scope_id,
                            "cao_key": key,
                        }
                        exclusion = db.get(VaultExclusionModel, exclusion_identity)
                        if exclusion is None:
                            exclusion = VaultExclusionModel(
                                **exclusion_identity,
                                last_known_relpath=note.vault_relpath,
                                content_sha256=note.content_sha256,
                                key_source=note.key_source,
                                key_source_reason=note.key_source_reason,
                            )
                            db.add(exclusion)
                        else:
                            exclusion.last_known_relpath = note.vault_relpath
                            exclusion.content_sha256 = note.content_sha256
                            exclusion.key_source = note.key_source
                            exclusion.key_source_reason = note.key_source_reason
                        note.status = "excluded"
                        path = note.vault_relpath
                        metadata = db.query(MemoryMetadataModel).filter(
                            MemoryMetadataModel.key == key,
                            MemoryMetadataModel.scope == binding.scope,
                            MemoryMetadataModel.source_kind == "vault",
                        )
                        if scope_id is None:
                            metadata = metadata.filter(MemoryMetadataModel.scope_id.is_(None))
                        else:
                            metadata = metadata.filter(MemoryMetadataModel.scope_id == scope_id)
                        metadata.delete()
                        MemoryRelationshipService().purge_for_key(
                            binding.scope,
                            scope_id,
                            key,
                            origins=("vault",),
                            source_kind="vault",
                            db=db,
                            audit_sink=deferred_relationship_audits,
                        )
                    committed = True
            except Exception as exc:
                operation_error = exc
                operation_traceback = exc.__traceback__
            if operation_error is None:
                # Vault notes may be user-authored, so deindexing never unlinks them.
                # Native peers are CAO-owned and must be removed to avoid leaving an
                # invisible same-key copy after a vault-bound forget.
                try:
                    native = self._forget_native_memory(
                        key, binding.scope, scope_id, _lock_held=True
                    )
                except Exception as exc:
                    operation_error = exc
                    operation_traceback = exc.__traceback__

        audit_error: Optional[Exception] = None
        if committed:
            for source_kind in ("vault", "native"):
                self._blank_usage_receipts((key, binding.scope, scope_id, source_kind))
            for emit_audit in deferred_relationship_audits:
                try:
                    emit_audit()
                except Exception as exc:
                    # The real purge callback swallows Exception internally.
                    # This is defensive for injected or future callbacks.
                    if audit_error is None:
                        audit_error = exc
        if operation_error is not None:
            if audit_error is not None:
                logger.error("vault forget audit emission failed while preserving operation error")
            raise operation_error.with_traceback(operation_traceback)
        if audit_error is not None:
            raise audit_error
        assert native is not None
        if native.action == "deleted":
            return ForgetResult(
                "deleted_and_deindexed",
                "both",
                path,
                (path, *native.paths),
            )
        return ForgetResult("deindexed", "vault", path, (path,))

    def _purge_relationships(self, key: str, scope: str, scope_id: Optional[str]) -> None:
        """Hard-delete relationship rows for a FORGOTTEN memory. Best-effort.

        Without this, ``forget()`` left ``active`` rows pointing at a key that no
        longer resolves, and a later memory created with the SAME slug silently
        inherited the dead memory's edges. Non-blocking: a store failure must not
        turn a successful forget into an exception, since the file and metadata
        row are already gone by this point.
        """
        if not is_cao_key(key) and key != self._sanitize_key(key):
            # A hand-made note name such as ``Old_Note`` is stored as given, but the
            # purge matches the sanitised form, which names a different note.
            return
        try:
            from cli_agent_orchestrator.services.memory_relationship_service import (
                MemoryRelationshipService,
            )

            # ``scope_id`` here is already the resolved LOGICAL value (forget()
            # resolves it before use); the store maps None to its own NOT-NULL
            # sentinel internally, so it must NOT be pre-mapped here.
            removed = MemoryRelationshipService().purge_for_key(scope, scope_id, key)
            if removed:
                logger.info(f"Purged {removed} relationship row(s) for forgotten memory: {key}")
        except Exception as e:  # noqa: BLE001 — never fail a completed forget
            logger.warning(f"Relationship purge failed (key={key}): {e}")

    # -------------------------------------------------------------------------
    # Context for terminal injection
    # -------------------------------------------------------------------------

    def get_memory_context_for_terminal(
        self,
        terminal_id: str,
        budget_chars: int = 3000,
    ) -> str:
        """Build the memory context block for terminal injection.

        Scope precedence: session > project > global (preserved in output).

        Each scope is independently capped at ``MEMORY_MAX_PER_SCOPE`` entries
        and at ``min(MEMORY_SCOPE_BUDGET_CHARS, budget_chars // n_scopes)``
        characters. Unused budget from an empty scope is NOT reallocated to
        other scopes (keeps cache-friendly scope boundaries intact).

        Returns ``""`` when ``memory.enabled`` is False (U5 / SC-6) — never
        reads index.md or wiki files.
        """
        terminal_context = self._get_terminal_context(terminal_id)
        if not terminal_context:
            return ""
        return self.get_memory_context(terminal_context, budget_chars=budget_chars)

    def get_memory_context(
        self,
        terminal_context: dict,
        budget_chars: int = 3000,
        *,
        collector: Optional[list[Memory]] = None,
        candidate_limit: Optional[int] = None,
        candidate_query: Optional[str] = None,
        include_agent_scope: bool = True,
        include_session_scope: bool = True,
    ) -> str:
        """Build an injection block from explicit caller context.

        Distributed CAO nodes use this entry point because the memory owner
        does not have the worker terminal in its local database. The existing
        terminal-ID method above remains the local compatibility path.
        """
        if not _is_memory_enabled():
            return ""

        from cli_agent_orchestrator.services.memory_provider_import_policy import (
            eligible_for_start_note,
        )

        if candidate_limit is None:
            candidate_limit = MEMORY_MAX_PER_SCOPE

        scopes_in_order = []
        if include_session_scope:
            scopes_in_order.append(MemoryScope.SESSION.value)
        scopes_in_order.extend((MemoryScope.PROJECT.value, MemoryScope.GLOBAL.value))
        if collector is not None and include_agent_scope:
            scopes_in_order.append(MemoryScope.AGENT.value)

        scope_char_cap = min(
            MEMORY_SCOPE_BUDGET_CHARS,
            max(0, budget_chars // len(scopes_in_order)),
        )

        lines: list[str] = []
        related_added_total = 0  # global per-build fanout cap
        # Read the requester identity out of the caller's context rather than a
        # parameter: this method is also the distributed entry point, where no
        # terminal row exists locally. An omitted identity must use the explicit
        # sentinel so the resolver cannot inherit this process's ambient
        # CAO_TERMINAL_ID. Bound once so the policy decision and every candidate
        # query below cannot disagree about who is asking.
        requester_terminal_id = (terminal_context or {}).get("terminal_id")
        if not requester_terminal_id:
            requester_terminal_id = NO_REQUESTER_IDENTITY
        injection_policy = _resolve_injection_policy(
            True,
            consumer="injected_context",
            terminal_id=requester_terminal_id,
        )

        check = memory_eligibility.begin_check(
            memory_eligibility.EligibilityRequest.from_context("injected_context", terminal_context)
        )
        from cli_agent_orchestrator.services.settings_service import (
            is_memory_injection_v1_fixes_enabled,
        )

        v1_fixes = is_memory_injection_v1_fixes_enabled()

        for scope_val in scopes_in_order:
            scope_id = self.resolve_scope_id(scope_val, terminal_context)
            project_dir = self._get_project_dir(scope_val, scope_id)
            wiki_dir = project_dir / "wiki"

            native_dirs, vault_bindings, max_body_chars, _vault_config = self._resolve_sources(
                scope_val, terminal_context, scan_all=False
            )
            scope_entries: list[tuple[Path, str, dict]] = []
            native_wiki_dirs = (
                [
                    native_dir / "wiki"
                    for native_dir in native_dirs
                    if native_dir not in {self.base_dir / "global", self.base_dir / "federated"}
                ]
                if scope_val == MemoryScope.PROJECT.value and v1_fixes
                else ([wiki_dir] if native_dirs else [])
            )
            if not vault_bindings:
                for native_wiki_dir in native_wiki_dirs:
                    index_path = native_wiki_dir / "index.md"
                    if not index_path.exists():
                        continue
                    wiki_resolved = os.path.realpath(str(native_wiki_dir))
                    for entry in self._parse_index(index_path):
                        if entry["scope"] != scope_val:
                            continue
                        # Session/agent entries embed scope_id in the wiki path and
                        # share index.md with global, so the scope_id must match the
                        # caller's. Project entries already live in a per-project
                        # directory and global has no scope_id by design.
                        # subset-ok: only session and agent scopes embed scope_id in shared index.md
                        if scope_val in (
                            MemoryScope.SESSION.value,
                            MemoryScope.AGENT.value,
                        ):
                            if entry.get("scope_id") != scope_id:
                                continue
                        scope_entries.append((native_wiki_dir, wiki_resolved, entry))
            # U7 adds injectable vault candidates here. A missing native index
            # must not skip this scope, because a vault-only mapping has none.
            scope_entries.sort(key=lambda item: item[2].get("updated_at", ""), reverse=True)
            if scope_val == MemoryScope.PROJECT.value and v1_fixes:
                # Alias folders can retain an older copy of a key after project
                # identity becomes canonical. Keep the newest indexed copy so
                # injection never presents conflicting versions of one fact.
                deduplicated_entries: list[tuple[Path, str, dict]] = []
                seen_keys: set[str] = set()
                for item in scope_entries:
                    key = item[2]["key"]
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    deduplicated_entries.append(item)
                scope_entries = deduplicated_entries

            if candidate_query is not None:
                from cli_agent_orchestrator.services.memory_injection_v2 import (
                    select_index_candidates,
                )

                scope_entries = select_index_candidates(
                    scope_entries, candidate_query, candidate_limit
                )

            scope_memories: list[Memory] = []
            native_entries = (
                scope_entries
                if check is None
                else check.eligible_in_order(
                    scope_entries,
                    lambda item: memory_eligibility.MemoryIdentity(
                        item[2]["key"], scope_val, scope_id, "native"
                    ),
                    candidate_limit,
                )
            )
            receipt_identities: set[tuple[str, str]] = set()
            if candidate_query is not None:
                from cli_agent_orchestrator.clients.database import (
                    VAULT_NOTE_SCOPE_ID_SENTINEL,
                    VaultMigrationReceiptModel,
                )

                native_entries = list(native_entries)
                keys = {entry["key"] for _, _, entry in native_entries}
                if keys:
                    stored_scope_ids = {
                        entry.get("scope_id") or VAULT_NOTE_SCOPE_ID_SENTINEL
                        for _, _, entry in native_entries
                    }
                    with self._get_db_session() as db:
                        receipt_identities = {
                            (key, stored_scope_id)
                            for key, stored_scope_id in db.query(
                                VaultMigrationReceiptModel.cao_key,
                                VaultMigrationReceiptModel.scope_id,
                            )
                            .filter(
                                VaultMigrationReceiptModel.scope == scope_val,
                                VaultMigrationReceiptModel.scope_id.in_(stored_scope_ids),
                                VaultMigrationReceiptModel.cao_key.in_(keys),
                            )
                            .all()
                        }
            for native_wiki_dir, wiki_resolved, entry in native_entries:
                if len(scope_memories) >= candidate_limit:
                    break
                wiki_file = native_wiki_dir / entry["relative_path"]
                resolved_wiki = Path(os.path.realpath(str(wiki_file)))
                # Guard against a crafted/corrupted index entry (e.g.
                # ``../<other-project>/wiki/...``) escaping this scope's wiki
                # directory and leaking another project's memory. Validate
                # against the per-scope wiki dir, not the global memory base.
                if not str(resolved_wiki).startswith(wiki_resolved + os.sep):
                    logger.warning(
                        f"Path traversal in index entry rejected: {entry.get('relative_path')}"
                    )
                    continue
                if not resolved_wiki.exists():
                    continue
                try:
                    file_content = read_topic(resolved_wiki)
                except (OSError, UnicodeError):
                    continue
                if (
                    candidate_query is not None
                    and (entry["key"], entry.get("scope_id") or VAULT_NOTE_SCOPE_ID_SENTINEL)
                    in receipt_identities
                ):
                    if self._native_identity_is_migration_dormant(
                        entry["key"], entry["scope"], entry.get("scope_id")
                    ):
                        continue
                if candidate_query is not None:
                    from cli_agent_orchestrator.services.memory_injection_v2 import (
                        parse_indexed_candidate,
                    )

                    memory = parse_indexed_candidate(self, resolved_wiki, file_content, entry)
                else:
                    memory = self._parse_wiki_file(resolved_wiki, file_content, entry)
                if (
                    memory
                    and (collector is not None or memory.kind != "state")
                    and eligible_for_start_note(self, memory, self._effective_scope_id(memory))
                ):
                    scope_memories.append(memory)
                    if check is not None and len(scope_memories) >= candidate_limit:
                        break

            vault_entries: Iterable[VaultCandidate] = self._vault_candidates(
                vault_bindings,
                require_injectable=True,
                terminal_id=requester_terminal_id,
                consumer="injected_context",
                policy=injection_policy,
            )
            if check is not None:
                vault_entries = (
                    ()
                    if len(scope_memories) >= candidate_limit
                    else check.eligible_in_order(
                        vault_entries,
                        lambda c: memory_eligibility.MemoryIdentity(
                            cast(str, c.metadata.key),
                            cast(str, c.metadata.scope),
                            cast(Optional[str], c.metadata.scope_id),
                            "vault",
                        ),
                        candidate_limit,
                    )
                )
            for candidate in vault_entries:
                if len(scope_memories) >= candidate_limit:
                    break
                memory = load_candidate(
                    candidate,
                    max_body_chars=max_body_chars,
                    require_injectable=candidate.require_injectable,
                )
                if memory:
                    scope_memories.append(memory)
                    if check is not None and len(scope_memories) >= candidate_limit:
                        break

            if collector is not None:
                collector.extend(scope_memories)
                continue

            # One-level cross-reference expansion. Looks up ``related_keys``
            # for primary entries via SQLite (source of truth, not the
            # rendered ``## See Also`` markdown), expands within the same
            # scope budget, dedups + cycle-blocks via ``visited``, and caps
            # the total related articles added across this entire context
            # build at ``RELATED_FANOUT_CAP``. Any lookup failure is silent.
            try:
                primary_keys = [m.key for m in scope_memories]
                related_lookups = {
                    "native": self._related_keys_lookup(
                        primary_keys, scope_val, scope_id, source_kind="native"
                    ),
                    "vault": self._related_keys_lookup(
                        primary_keys, scope_val, scope_id, source_kind="vault"
                    ),
                }
            except Exception as e:  # noqa: BLE001 — non-blocking
                logger.debug(f"related_keys lookup failed: {e}")
                related_lookups = {}

            visited: set = {m.key for m in scope_memories}
            primary_snapshot = list(scope_memories)
            related_reasons = {}
            if check is not None:
                identities = [
                    memory_eligibility.MemoryIdentity(rk, scope_val, scope_id, primary.source_kind)
                    for primary in primary_snapshot
                    for rk in self._parse_related_keys(
                        related_lookups.get(primary.source_kind, {}).get(primary.key),
                        scope=scope_val,
                    )
                ]
                if identities:
                    related_reasons = check.reasons(identities)
            for primary in primary_snapshot:
                if related_added_total >= self.RELATED_FANOUT_CAP:
                    logger.info("related_fanout_cap_reached added=%d", related_added_total)
                    break
                source_kind = getattr(primary, "source_kind", "native")
                raw = related_lookups.get(source_kind, {}).get(primary.key)
                for rk in self._parse_related_keys(raw, scope=scope_val):
                    if related_added_total >= self.RELATED_FANOUT_CAP:
                        break
                    if rk in visited:
                        continue
                    if (
                        check is not None
                        and memory_eligibility.MemoryIdentity(rk, scope_val, scope_id, source_kind)
                        in related_reasons
                    ):
                        continue
                    visited.add(rk)
                    if getattr(primary, "source_kind", "native") == "vault":
                        related_mem = self._load_related_vault_memory(
                            rk,
                            scope_val,
                            scope_id,
                            require_injectable=True,
                            terminal_id=requester_terminal_id,
                            consumer="injected_context",
                            policy=injection_policy,
                        )
                    else:
                        related_mem = self._load_related_memory(rk, scope_val, scope_id)
                    if related_mem is None or (
                        related_mem.kind == "state"
                        or (
                            source_kind == "native"
                            and not eligible_for_start_note(
                                self, related_mem, self._effective_scope_id(related_mem)
                            )
                        )
                    ):
                        continue
                    related_mem.is_related = True  # transient render label
                    scope_memories.append(related_mem)
                    related_added_total += 1

            if check is not None:
                excluded_count, source_names = check.exclusion_summary(scope_val, scope_id)
                if excluded_count:
                    logger.info(
                        "memory_injection_excluded purpose=%s scope=%s count=%d sources=%s",
                        check.request.purpose,
                        scope_val,
                        excluded_count,
                        ",".join(source_names),
                    )
            scope_used_chars = 0
            for position, mem in enumerate(scope_memories):
                tag = " [related]" if getattr(mem, "is_related", False) else ""
                # Vault content is already redacted: ``load_candidate`` is the
                # single chokepoint (#644), and ``redacted_patterns`` is its
                # content-free receipt. There is deliberately no second
                # redaction here, so a bypass of the chokepoint fails the
                # structural guard instead of being masked.
                redacted_patterns = tuple(getattr(mem, "redacted_patterns", ()) or ())
                line = f"- [{mem.scope}] {mem.key}{tag}: {mem.content}"
                line_len = len(line) + 1
                if scope_used_chars + line_len > scope_char_cap:
                    if getattr(mem, "is_related", False):
                        # Never truncate mid-list for a related extra; skip
                        # it and try the next (possibly shorter) one.
                        self._record_vault_related_injection_skip(mem)
                        continue
                    if v1_fixes:
                        self._record_vault_injection_clip(scope_val, scope_id, [mem])
                        if position == 0:
                            suffix = f" … (full note: {mem.key})"
                            prefix = f"- [{mem.scope}] {mem.key}{tag}: "
                            later_lengths = [
                                len(f"- [{later.scope}] {later.key}: {later.content}") + 1
                                for later in scope_memories[position + 1 :]
                                if not getattr(later, "is_related", False)
                            ]
                            reserve = min(
                                (length for length in later_lengths if length <= scope_char_cap),
                                default=0,
                            )
                            available = scope_char_cap - reserve - len(prefix) - len(suffix) - 1
                            if available > 0:
                                sentence = _first_sentence(mem.content)
                                clipped_line = prefix + sentence[:available].rstrip() + suffix
                                lines.append(clipped_line)
                                scope_used_chars += len(clipped_line) + 1
                                if redacted_patterns:
                                    self._record_vault_injection_redaction(
                                        mem, len(redacted_patterns)
                                    )
                        continue
                    self._record_vault_injection_clip(
                        scope_val,
                        scope_id,
                        [
                            dropped
                            for dropped in scope_memories[position:]
                            if not getattr(dropped, "is_related", False)
                        ],
                    )
                    break
                lines.append(line)
                scope_used_chars += line_len
                if redacted_patterns:
                    self._record_vault_injection_redaction(mem, len(redacted_patterns))

        if not lines:
            return ""

        context = "## Context from CAO Memory\n" + "\n".join(lines)
        return render_memory_block(context)

    def get_memory_context_v2_for_terminal(self, terminal_id: str, task_description: str) -> str:
        """Render task-scoped first-message context without the v1 curator."""
        context = self._get_terminal_context(terminal_id)
        return self.get_memory_context_v2(context, task_description) if context else ""

    def get_memory_context_v2(self, terminal_context: dict, task_description: str) -> str:
        """Use injection-safe candidate loading and graph checks for the v2 index."""
        if not _is_memory_enabled():
            return ""
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel
        from cli_agent_orchestrator.services.memory_injection_v2 import (
            build_injection_v2,
            rank_injection_candidates,
        )
        from cli_agent_orchestrator.services.settings_service import (
            get_memory_injection_v2_settings,
            is_learning_enabled,
        )

        settings = get_memory_injection_v2_settings()
        include_lessons = is_learning_enabled() or settings["lessons"]
        collected: list[Memory] = []
        self.get_memory_context(
            terminal_context,
            collector=collected,
            candidate_limit=48,
            candidate_query=task_description[:1000],
            include_agent_scope=include_lessons,
        )
        if settings.get("note_rulings", []):
            from cli_agent_orchestrator.services.memory_provider_import_policy import (
                has_provider_import_tag,
            )

            native_dirs, vault_bindings, _, _ = self._resolve_sources(
                "global", terminal_context, scan_all=False
            )
            native_root = self.base_dir / "global"
            wiki_root = native_root / "wiki" / "global"
            eligibility = memory_eligibility.begin_check(
                memory_eligibility.EligibilityRequest.from_context(
                    "injected_context", terminal_context
                )
            )
            for key in settings["note_rulings"]:
                identity = memory_eligibility.MemoryIdentity(key, "global", None, "native")
                if (
                    native_root not in native_dirs
                    or vault_bindings
                    or (eligibility is not None and eligibility.reasons([identity]))
                ):
                    logger.warning("Approved ruling unavailable for injection: %s", key)
                    continue
                try:
                    topic = self.get_wiki_path("global", None, key)
                    if (
                        not topic.resolve().is_relative_to(wiki_root.resolve())
                        or not topic.is_file()
                    ):
                        logger.warning("Approved ruling missing or unsafe: %s", key)
                        continue
                    file_content = read_topic(topic)
                except (OSError, ValueError):
                    logger.warning("Approved ruling unreadable or unsafe: %s", key)
                    continue
                memory = self._parse_pinned_ruling(topic, file_content, key)
                if (
                    memory is not None
                    and memory.scope == "global"
                    and memory.kind == "ruling"
                    and memory.source_kind == "native"
                ):
                    if has_provider_import_tag(memory.tags):
                        logger.warning(
                            "Approved ruling is a provider import and cannot be pinned: %s", key
                        )
                        continue
                    if not ruling_fits(memory.content):
                        logger.warning("Approved ruling does not fit and cannot be pinned: %s", key)
                        continue
                    collected.append(memory)
                else:
                    logger.warning("Approved ruling is not an eligible native ruling: %s", key)

        def enrich(memories: list[Memory]) -> None:
            identities = {
                (memory.key, memory.scope, self._effective_scope_id(memory), memory.source_kind)
                for memory in memories
            }
            with self._get_db_session() as db:
                metadata = {}
                keys = sorted({identity[0] for identity in identities})
                for offset in range(0, len(keys), 400):
                    for row in (
                        db.query(MemoryMetadataModel)
                        .filter(MemoryMetadataModel.key.in_(keys[offset : offset + 400]))
                        .all()
                    ):
                        identity = (row.key, row.scope, row.scope_id, row.source_kind)
                        if identity in identities:
                            metadata[identity] = row
                for memory in memories:
                    row = metadata.get(
                        (
                            memory.key,
                            memory.scope,
                            self._effective_scope_id(memory),
                            memory.source_kind,
                        )
                    )
                    if row is not None:
                        memory.access_count = row.access_count
                        memory.source_provider = row.source_provider

        v2_check = memory_eligibility.begin_check(
            memory_eligibility.EligibilityRequest.from_context("injected_context", terminal_context)
        )
        neighbours: dict[str, list[Memory]] = {}
        enrich(collected)
        hook_candidates = [
            memory for memory in collected if memory.scope != MemoryScope.AGENT.value
        ]
        ranked_candidates = rank_injection_candidates(hook_candidates, task_description[:1000])[:8]
        grouped: dict[tuple[str, Optional[str]], list[Memory]] = {}
        for memory in ranked_candidates:
            if memory.source_kind == "native" and memory.scope != MemoryScope.AGENT.value:
                grouped.setdefault((memory.scope, self._effective_scope_id(memory)), []).append(
                    memory
                )
        for group in grouped.values():
            for memory, keys in self._related_target_plan(group):
                for key in keys[:2]:
                    identity = memory_eligibility.MemoryIdentity(
                        key, memory.scope, self._effective_scope_id(memory), "native"
                    )
                    if v2_check is not None and v2_check.reasons([identity]):
                        continue
                    related = self._load_related_memory(
                        key, memory.scope, self._effective_scope_id(memory)
                    )
                    if related:
                        neighbours.setdefault(memory.key, []).append(related)
        enrich([related for group in neighbours.values() for related in group])

        lessons = [
            memory
            for memory in collected
            if memory.scope == MemoryScope.AGENT.value
            and memory.memory_type == MemoryType.FEEDBACK.value
        ]
        provider = terminal_context.get("provider") or "default"
        return build_injection_v2(
            hook_candidates,
            task_description[:1000],
            provider=provider,
            budget_chars=settings["budget_chars"].get(
                provider, settings["budget_chars"]["default"]
            ),
            pinned_rules=settings["pinned_rules"],
            note_rulings=settings.get("note_rulings", []),
            lessons=lessons,
            include_lessons=include_lessons,
            neighbours=neighbours,
        )

    def _record_vault_injection_clip(
        self, scope: str, scope_id: Optional[str], dropped: list[Memory]
    ) -> None:
        """Persist clip magnitude only when a vault-backed scope is affected."""
        vault_dropped = [
            memory for memory in dropped if getattr(memory, "source_kind", "native") == "vault"
        ]
        if not vault_dropped:
            return
        try:
            from cli_agent_orchestrator.services.settings_service import get_vault_config
            from cli_agent_orchestrator.services.vault.binding import VaultBinding, resolve

            binding = resolve(scope, scope_id, vault_config=get_vault_config())
            if not isinstance(binding, VaultBinding):
                return
            increment_counter(binding.vault_id, "injection_budget_exceeded.scopes_clipped", 1)
            increment_counter(
                binding.vault_id,
                "injection_budget_exceeded.memories_dropped",
                len(vault_dropped),
            )
        except Exception as exc:  # noqa: BLE001 -- counters never block injection
            logger.debug("vault injection clip counter skipped: %s", exc)

    def _record_vault_related_injection_skip(self, memory: Memory) -> None:
        """Record a related vault entry skipped by the injection budget."""
        if getattr(memory, "source_kind", "native") != "vault":
            return
        try:
            from cli_agent_orchestrator.services.settings_service import get_vault_config
            from cli_agent_orchestrator.services.vault.binding import VaultBinding, resolve

            binding = resolve(memory.scope, memory.scope_id, vault_config=get_vault_config())
            if not isinstance(binding, VaultBinding):
                return
            increment_counter(
                binding.vault_id,
                "injection_budget_exceeded.related_memories_dropped",
                1,
            )
        except Exception as exc:  # noqa: BLE001 -- counters never block injection
            logger.debug("vault related injection skip counter skipped: %s", exc)

    def _record_vault_injection_redaction(self, memory: Memory, matched_pattern_count: int) -> None:
        """Record content-free redaction counts for a provider-bound vault line."""
        if getattr(memory, "source_kind", "native") != "vault" or matched_pattern_count <= 0:
            return
        try:
            from cli_agent_orchestrator.services.settings_service import get_vault_config
            from cli_agent_orchestrator.services.vault.binding import VaultBinding, resolve

            binding = resolve(memory.scope, memory.scope_id, vault_config=get_vault_config())
            if not isinstance(binding, VaultBinding):
                return
            increment_counter(binding.vault_id, "injection_redaction.memories_redacted", 1)
            increment_counter(
                binding.vault_id,
                "injection_redaction.pattern_matches",
                matched_pattern_count,
            )
        except Exception as exc:  # noqa: BLE001 -- counters never block injection
            logger.debug("vault injection redaction counter skipped: %s", exc)

    # -------------------------------------------------------------------------
    # U9 — Curated injection via context-manager agent
    # -------------------------------------------------------------------------

    def _find_context_manager_terminal(self, session_name: Optional[str]) -> Optional[dict]:
        """Find an IDLE memory_manager terminal in ``session_name``.

        Sessions are isolated: a worker in session A must never dispatch to a
        curator in session B (same bug class as the scope_id leak).
        """
        if not session_name:
            return None
        try:
            from cli_agent_orchestrator.clients.database import list_all_terminals

            for t in list_all_terminals():
                if (
                    t.get("agent_profile") == MEMORY_MANAGER_PROFILE
                    and t.get("session_name") == session_name
                ):
                    return t
        except Exception as e:
            logger.debug(f"_find_context_manager_terminal failed: {e}")
        return None

    def _curator_policy_fingerprint(
        self, terminal_context: dict
    ) -> tuple[tuple[str, str, Optional[str], bool], ...]:
        """Return the injection policy that this worker's renderer will apply."""
        bindings: set[tuple[str, str, Optional[str], bool]] = set()
        for scope in (
            MemoryScope.SESSION.value,
            MemoryScope.PROJECT.value,
            MemoryScope.GLOBAL.value,
        ):
            _native_dirs, vault_bindings, _max_body_chars, _vault_config = self._resolve_sources(
                scope, terminal_context, scan_all=False
            )
            bindings.update(
                (binding.vault_id, binding.scope, binding.scope_id, binding.inject)
                for binding in vault_bindings
            )
        return tuple(
            sorted(
                bindings,
                key=lambda binding: (binding[0], binding[1], binding[2] or "", binding[3]),
            )
        )

    def _curator_policy_allows_reuse(self, curator_id: str, terminal_context: dict) -> bool:
        """Stamp the live curator policy and reject reuse after it changes."""
        from cli_agent_orchestrator.clients.database import get_terminal_metadata
        from cli_agent_orchestrator.services.terminal_service import update_metadata

        fingerprint = self._curator_policy_fingerprint(terminal_context)
        stored_fingerprint = [list(binding) for binding in fingerprint]
        terminal = get_terminal_metadata(curator_id)
        if terminal is None or not isinstance(terminal.get("metadata"), (dict, type(None))):
            logger.warning("curator policy arm=metadata_unavailable")
            return False

        metadata = dict(terminal.get("metadata") or {})
        previous = metadata.get(_CURATOR_POLICY_METADATA_KEY)
        if previous is not None and previous != stored_fingerprint:
            logger.warning(
                "curator fallback reason=policy_changed previous=%s current=%s",
                previous,
                stored_fingerprint,
            )
            return False
        if previous == stored_fingerprint:
            logger.info("curator policy arm=match")
            return True

        metadata[_CURATOR_POLICY_METADATA_KEY] = stored_fingerprint
        if not update_metadata(curator_id, metadata):
            logger.warning("curator policy arm=stamp_failed")
            return False
        logger.info("curator policy arm=stamped")
        return True

    def get_curated_memory_context(
        self, terminal_id: str, task_description: Optional[str] = None
    ) -> str:
        """Curated injection path with Phase 1 fallback.

        If a memory_manager terminal in the same session is IDLE, dispatch the
        task description and read back its ``<cao-memory>`` block. On any
        failure (no manager, busy, timeout, missing provider, parse failure),
        fall back to the deterministic Phase 1 path so injection never blocks
        the worker agent.

        A curator terminal persists for its session. It may restate content
        that was injectable when an earlier dispatch recalled it after that
        mapping becomes non-injectable; this window closes at the session
        boundary. Requester policy still prevents a later dispatch from
        recalling newly non-injectable vault content.
        """
        if not _is_memory_enabled():
            return ""
        try:
            ctx = self._get_terminal_context(terminal_id)
            session_name = ctx.get("session_name") if ctx else None
            cm = self._find_context_manager_terminal(session_name)
            if not cm:
                return self.get_memory_context_for_terminal(terminal_id)

            from cli_agent_orchestrator.models.terminal import TerminalStatus
            from cli_agent_orchestrator.providers.manager import provider_manager
            from cli_agent_orchestrator.services.status_monitor import status_monitor

            provider = provider_manager.get_provider(cm["id"])
            if provider is None:
                return self.get_memory_context_for_terminal(terminal_id)

            # Serialize concurrent dispatches to the same curator: two workers
            # racing would otherwise both see IDLE, both send_input, and the
            # second would clobber the first's request mid-flight.
            lock = _curator_locks.setdefault(cm["id"], threading.Lock())
            if not lock.acquire(blocking=False):
                return self.get_memory_context_for_terminal(terminal_id)
            try:
                if status_monitor.get_status(cm["id"]) != TerminalStatus.IDLE:
                    return self.get_memory_context_for_terminal(terminal_id)
                if not self._curator_policy_allows_reuse(cm["id"], ctx):
                    return self.get_memory_context_for_terminal(terminal_id)

                from cli_agent_orchestrator.services.terminal_service import (
                    get_output,
                    send_input,
                )

                # The terminal buffer is persistent across curator dispatches.
                # Keep a watermark so a response that omits a block cannot
                # reuse a previous worker's block. A real session_context tool
                # would be a second memory input to this curator and must be
                # gated with the same care as its MCP recall calls.
                output_before = get_output(cm["id"])
                if isinstance(output_before, dict):
                    output_before = output_before.get("output", "")
                if not isinstance(output_before, str):
                    output_before = ""
                send_input(cm["id"], task_description or "")

                # Poll up to ~15s for the curator to finish responding. Without
                # the sleep this loop spins in microseconds and we always read
                # stale output.
                for _ in range(30):
                    if status_monitor.get_status(cm["id"]) in (
                        TerminalStatus.COMPLETED,
                        TerminalStatus.IDLE,
                    ):
                        break
                    time.sleep(0.5)

                output = get_output(cm["id"])
            finally:
                lock.release()

            if isinstance(output, dict):
                output = output.get("output", "")
            # A truncated/replaced buffer cannot establish a safe watermark.
            # Falling back is preferable to serving a block from an earlier
            # dispatch when the current response cannot be isolated.
            dispatch_output = (
                output[len(output_before) :]
                if isinstance(output, str) and output.startswith(output_before)
                else ""
            )
            if dispatch_output and "<cao-memory>" in dispatch_output:
                start = dispatch_output.rfind("<cao-memory>")
                end = dispatch_output.rfind("</cao-memory>")
                if 0 <= start < end:
                    return dispatch_output[start : end + len("</cao-memory>")]
        except Exception as e:
            logger.debug(f"get_curated_memory_context failed, falling back: {e}")

        return self.get_memory_context_for_terminal(terminal_id)

    # -------------------------------------------------------------------------
    # Archive export/import (#345 D6) — thin delegators, no format logic here
    # -------------------------------------------------------------------------

    def export_memories(
        self,
        fmt: str,
        scope: str,
        scope_id: Optional[str],
        dest: Path,
        include_history: bool = False,
        redact: bool = False,
        prune: bool = False,
    ) -> ExportReport:
        """Export one scope through the archive backend registered as ``fmt``.

        Raises ``ValueError`` on unknown format names (registry contract);
        the CLI/API boundary maps it to a user-facing error.
        """
        from cli_agent_orchestrator.services.memory_archive import get_backend

        backend = get_backend(fmt)(self)
        return backend.export_bundle(scope, scope_id, dest, include_history, redact, prune=prune)

    def import_memories(
        self,
        fmt: str,
        src: Path,
        target_scope: str,
        conflict_policy: str = "skip",
        dry_run: bool = False,
        terminal_context: Optional[dict] = None,
    ) -> ImportReport:
        """Import an archive bundle through the backend registered as ``fmt``."""
        from cli_agent_orchestrator.services.memory_archive import get_backend

        backend = get_backend(fmt)(self)
        return backend.import_bundle(
            src, target_scope, conflict_policy, dry_run, terminal_context=terminal_context
        )

    def _get_terminal_context(self, terminal_id: str) -> Optional[dict]:
        """Get terminal context for scope resolution.

        Reads from the database via terminal service. Resolves the
        terminal's current working directory through tmux so that
        project-scope resolution works in production. Returns None if
        terminal not found.
        """
        try:
            from cli_agent_orchestrator.clients.database import SessionLocal, TerminalModel

            with SessionLocal() as db:
                terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
                if not terminal:
                    return None
                ctx: dict[str, Any] = {
                    "terminal_id": terminal.id,
                    "session_name": terminal.tmux_session,
                    "provider": terminal.provider,
                    "agent_profile": terminal.agent_profile,
                    "cwd": None,
                }

            # Resolve cwd via tmux pane lookup. Lazy-import to avoid
            # importing terminal_service at module load (circular import).
            try:
                from cli_agent_orchestrator.services.terminal_service import (
                    get_working_directory,
                )

                ctx["cwd"] = get_working_directory(terminal_id)
            except Exception as e:
                logger.warning(f"Could not resolve working directory for {terminal_id}: {e}")
            return ctx
        except Exception as e:
            logger.warning(f"Could not get terminal context for {terminal_id}: {e}")
            raise RuntimeError(f"Could not get terminal context for {terminal_id}") from e
