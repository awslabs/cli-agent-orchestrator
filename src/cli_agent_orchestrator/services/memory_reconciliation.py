"""Filesystem-first repair of memory metadata projections.

Markdown topics are the durable authority. This module performs a bounded
canonical-file scan and repairs only SQLite metadata and matching index lines;
it never invokes wiki lint, linking, compilation, models, or network clients.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from cli_agent_orchestrator.constants import MEMORY_BASE_DIR
from cli_agent_orchestrator.models.memory import MemoryType
from cli_agent_orchestrator.services.memory_format import (
    TOPIC_HEADER_RE,
    normalize_memory_tags,
    parse_index_entry,
)
from cli_agent_orchestrator.services.memory_kind import read_kind
from cli_agent_orchestrator.services.memory_state import (
    current_wiki,
    has_state_archive,
    read_state_topic,
    read_topic,
    section_text,
)

_KEY_RE = re.compile(r"^[a-z0-9-]{1,60}$")
logger = logging.getLogger(__name__)
_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_TIMESTAMP_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)$", re.MULTILINE)
_LOOSE_TIMESTAMP_RE = re.compile(
    r"^## [^\n]*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)[^\n]*$",
    re.MULTILINE,
)
_INDEX_ID_RE = re.compile(r"^- \[(?P<key>[^\]]+)\]\((?P<path>[^)]+)\)")

# ``memory_metadata.updated_at`` is nullable; the dedupe survivor tiebreak
# treats a missing timestamp as older than every real one.
_MIN_DT = datetime.min.replace(tzinfo=timezone.utc)

DEFAULTED_METADATA_FIELDS = (
    "source_provider",
    "source_terminal_id",
    "last_accessed_at",
    "last_compiled_at",
    "related_keys",
    "access_count",
)


class RepairAction(str, Enum):
    """Closed vocabulary for reconciliation plan actions."""

    CREATE_METADATA = "create_metadata"
    UPDATE_METADATA = "update_metadata"
    DEDUPE_METADATA = "dedupe_metadata"
    REBUILD_INDEX = "rebuild_index"
    UNCHANGED = "unchanged"
    MALFORMED = "malformed"
    CONFLICT = "conflict"
    UNSAFE_PATH = "unsafe_path"
    FAILED = "failed"
    MIGRATION_ROLLBACK = "migration_rollback"
    INDEX_WITH_FALLBACK_DATES = "index_with_fallback_dates"


@dataclass(frozen=True, order=True)
class MemoryIdentity:
    """Canonical memory identity derived exclusively from a topic path."""

    key: str
    scope: str
    scope_id: Optional[str] = None


@dataclass(frozen=True)
class RepairFinding:
    """Actionable non-content finding emitted by discovery or apply."""

    kind: str
    message: str


@dataclass(frozen=True)
class RepairRecord:
    """Deterministic per-topic reconciliation plan or result."""

    identity: Optional[MemoryIdentity]
    file_path: str
    actions: tuple[RepairAction, ...]
    status: str
    finding: Optional[RepairFinding] = None
    defaulted_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepairReport:
    """Complete deterministic report for one dry-run or apply pass."""

    records: tuple[RepairRecord, ...]
    applied: bool

    @property
    def counts(self) -> dict[str, int]:
        """Return stable action and outcome counts."""
        counts = {
            "total": len(self.records),
            "repaired": 0,
            "unchanged": 0,
            "skipped": 0,
            "failed": 0,
            "create_metadata": 0,
            "update_metadata": 0,
            "dedupe_metadata": 0,
            "rebuild_index": 0,
            "malformed": 0,
            "conflict": 0,
            "unsafe_path": 0,
            "migration_rollback": 0,
            "index_with_fallback_dates": 0,
        }
        for record in self.records:
            if record.status in counts:
                counts[record.status] += 1
            for action in record.actions:
                if action.value in counts and action.value not in {"unchanged", "failed"}:
                    counts[action.value] += 1
        return counts

    @property
    def has_unresolved(self) -> bool:
        """Whether unsafe, malformed, conflicting, or failed records remain."""
        return any(record.status in {"skipped", "failed"} for record in self.records)

    def summary_text(self) -> str:
        """Render a bounded content-free summary for logs and CLI output."""
        counts = self.counts
        mode = "apply" if self.applied else "dry-run"
        return (
            f"memory_repair mode={mode} total={counts['total']} "
            f"repaired={counts['repaired']} unchanged={counts['unchanged']} "
            f"skipped={counts['skipped']} failed={counts['failed']}"
        )


class MemoryReconciliationError(RuntimeError):
    """Unexpected per-record failures after all independent records were tried."""

    def __init__(self, report: RepairReport):
        self.report = report
        super().__init__(
            f"{report.summary_text()}; memory metadata repair had "
            f"{report.counts['failed']} unexpected failure(s). "
            "Run `cao memory repair --apply`."
        )


class ApprovedHeadingRefusal(ValueError):
    """A listed key cannot have its note text rewritten by repair."""


class MigrationReceiptNotFoundError(ValueError):
    """The explicitly selected migration receipt does not exist."""


@dataclass(frozen=True)
class _Topic:
    identity: MemoryIdentity
    file_path: Path
    index_path: Path
    relative_path: str
    memory_id: str
    memory_type: str
    tags: str
    created_at: datetime
    updated_at: datetime
    updated_text: str
    token_estimate: int
    index_token_estimate: int
    used_fallback_dates: bool = False


@dataclass(frozen=True)
class _Candidate:
    file_path: Path
    scope: str
    scope_id: Optional[str]
    index_path: Path
    relative_path: str


@dataclass(frozen=True)
class _Row:
    id: str
    identity: MemoryIdentity
    file_path: str
    memory_type: str
    tags: str
    created_at: Optional[datetime]
    updated_at: Optional[datetime]
    token_estimate: Optional[int]


@dataclass(frozen=True)
class _IndexState:
    """One linear parse of an index shared by all topics in its container."""

    lines: tuple[str, ...]
    entries: dict[MemoryIdentity, tuple[str, ...]]


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _under(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _first_symlink_component(path: Path, base: Path) -> Optional[Path]:
    """Return the first symlink below base in path's lexical component chain."""
    absolute_base = base.absolute()
    try:
        relative = path.absolute().relative_to(absolute_base)
    except ValueError:
        return None
    current = absolute_base
    for component in relative.parts:
        current /= component
        if current.is_symlink():
            return current
    return None


def discover_canonical_scope_dirs(base_dir: Path) -> tuple[tuple[str, Optional[str], Path], ...]:
    """Discover canonical scope containers without SQLite or index seeds."""
    discovered: set[tuple[str, Optional[str], Path]] = set()
    global_container = base_dir / "global"
    global_wiki = global_container / "wiki"
    if (global_wiki / "global").is_dir():
        discovered.add(("global", None, global_container))
    for scope in ("session", "agent"):
        scope_root = global_wiki / scope
        if scope_root.is_dir():
            try:
                children = scope_root.iterdir()
                scope_children = tuple(children)
            except OSError:
                continue
            for child in scope_children:
                if child.is_dir():
                    discovered.add((scope, child.name, global_container))
    # ``federated`` is a machine-wide sibling of ``global`` (see
    # MemoryService._get_project_dir) and its NULL-``scope_id`` rows are
    # covered by the same ``uq_memory_key_scope_null`` migration warning,
    # so repair must be able to visit it too.
    federated_container = base_dir / "federated"
    if (federated_container / "wiki" / "federated").is_dir():
        discovered.add(("federated", None, federated_container))
    if base_dir.is_dir():
        try:
            containers = tuple(base_dir.iterdir())
        except OSError:
            containers = ()
        for container in containers:
            if container.name in {"global", "federated"}:
                continue
            if (container / "wiki" / "project").is_dir():
                discovered.add(("project", container.name, container))
    return tuple(sorted(discovered, key=lambda item: (item[0], item[1] or "", str(item[2]))))


class _MetadataIdentityAppeared(RuntimeError):
    """Raised when CREATE_METADATA finds a row inserted before lock acquisition."""


# forget() can delete a topic at any point during repair. Nothing is left to
# repair then, so these records never reach a report.
_DELETED_TOPIC = "deleted_topic"


def _without_deleted_topics(records: Iterable[RepairRecord]) -> list[RepairRecord]:
    return [
        record
        for record in records
        if record.finding is None or record.finding.kind != _DELETED_TOPIC
    ]


def format_repair_error(exc: Exception) -> str:
    """Return an exception label, preserving errno and strerror for OSError."""
    detail = type(exc).__name__
    if isinstance(exc, OSError) and exc.errno is not None:
        detail = f"{detail} (errno {exc.errno}: {exc.strerror})"
    return detail


class MemoryReconciliationService:
    """Plan and apply non-destructive repairs from canonical Markdown topics."""

    def __init__(self, base_dir: Optional[Path] = None, db_engine: Any = None):
        self.base_dir = Path(base_dir or MEMORY_BASE_DIR)
        self._db_engine = db_engine
        self._db_session_factory: Any = None
        self._strict_index = False
        if db_engine is not None:
            from sqlalchemy.orm import sessionmaker

            self._db_session_factory = sessionmaker(
                autocommit=False, autoflush=False, bind=db_engine
            )

    def _get_db_session(self) -> Any:
        if self._db_session_factory is not None:
            return self._db_session_factory()
        from cli_agent_orchestrator.clients.database import SessionLocal

        return SessionLocal()

    def _candidate_record(
        self,
        path: Path,
        action: RepairAction,
        kind: str,
        message: str,
        identity: Optional[MemoryIdentity] = None,
    ) -> RepairRecord:
        return RepairRecord(
            identity=identity,
            file_path=str(path),
            actions=(action,),
            status="skipped",
            finding=RepairFinding(kind=kind, message=message),
        )

    def _iter_candidates(self) -> tuple[list[_Candidate], list[RepairRecord]]:
        candidates: list[_Candidate] = []
        findings: list[RepairRecord] = []
        if not self.base_dir.exists():
            return candidates, findings

        try:
            base_resolved = self.base_dir.resolve()
        except OSError:
            findings.append(
                self._candidate_record(
                    self.base_dir,
                    RepairAction.UNSAFE_PATH,
                    "directory_enumeration_failed",
                    "memory base directory could not be resolved",
                )
            )
            return candidates, findings

        def add_scope(
            root: Path,
            scope: str,
            scope_id: Optional[str],
            index_path: Path,
            relative_prefix: str,
        ) -> None:
            if not root.exists():
                return
            if _first_symlink_component(root, self.base_dir) is not None:
                findings.append(
                    self._candidate_record(
                        root,
                        RepairAction.UNSAFE_PATH,
                        "symlink_component",
                        "canonical scope path contains a symlink component",
                    )
                )
                return
            try:
                root_resolved = root.resolve()
            except OSError:
                findings.append(
                    self._candidate_record(
                        root,
                        RepairAction.UNSAFE_PATH,
                        "unsafe_path",
                        "canonical scope directory could not be resolved",
                    )
                )
                return
            if not _under(root_resolved, base_resolved):
                findings.append(
                    self._candidate_record(
                        root,
                        RepairAction.UNSAFE_PATH,
                        "symlink_escape",
                        "canonical scope directory resolves outside the memory base",
                    )
                )
                return
            if not root.is_dir():
                return
            try:
                paths = sorted(root.iterdir(), key=lambda item: item.name)
            except OSError:
                findings.append(
                    self._candidate_record(
                        root,
                        RepairAction.UNSAFE_PATH,
                        "directory_enumeration_failed",
                        "canonical scope directory could not be enumerated",
                    )
                )
                return
            for path in paths:
                if path.name == "index.md" or path.suffix != ".md":
                    continue
                candidates.append(
                    _Candidate(
                        file_path=path,
                        scope=scope,
                        scope_id=scope_id,
                        index_path=index_path,
                        relative_path=f"{relative_prefix}/{path.name}",
                    )
                )

        global_container = self.base_dir / "global"
        global_wiki = global_container / "wiki"
        global_index = global_wiki / "index.md"
        add_scope(global_wiki / "global", "global", None, global_index, "global")
        # Federated is a machine-wide tier in its own top-level container
        # (MemoryService._get_project_dir); its NULL-scope_id rows are covered
        # by the same uq_memory_key_scope_null migration warning as global's,
        # so repair must be able to reach them.
        federated_container = self.base_dir / "federated"
        add_scope(
            federated_container / "wiki" / "federated",
            "federated",
            None,
            federated_container / "wiki" / "index.md",
            "federated",
        )

        for scope in ("session", "agent"):
            scope_root = global_wiki / scope
            if not scope_root.exists():
                continue
            if _first_symlink_component(scope_root, self.base_dir) is not None:
                findings.append(
                    self._candidate_record(
                        scope_root,
                        RepairAction.UNSAFE_PATH,
                        "symlink_component",
                        "canonical scope path contains a symlink component",
                    )
                )
                continue
            try:
                scope_root_resolved = scope_root.resolve()
            except OSError:
                findings.append(
                    self._candidate_record(
                        scope_root,
                        RepairAction.UNSAFE_PATH,
                        "directory_enumeration_failed",
                        "canonical scope root could not be resolved",
                    )
                )
                continue
            if not _under(scope_root_resolved, base_resolved):
                findings.append(
                    self._candidate_record(
                        scope_root,
                        RepairAction.UNSAFE_PATH,
                        "symlink_escape",
                        "canonical scope directory resolves outside the memory base",
                    )
                )
                continue
            try:
                identity_dirs = sorted(scope_root.iterdir(), key=lambda item: item.name)
            except OSError:
                findings.append(
                    self._candidate_record(
                        scope_root,
                        RepairAction.UNSAFE_PATH,
                        "directory_enumeration_failed",
                        "canonical scope root could not be enumerated",
                    )
                )
                continue
            for identity_dir in identity_dirs:
                add_scope(
                    identity_dir,
                    scope,
                    identity_dir.name,
                    global_index,
                    f"{scope}/{identity_dir.name}",
                )

        try:
            containers = sorted(self.base_dir.iterdir(), key=lambda item: item.name)
        except OSError:
            findings.append(
                self._candidate_record(
                    self.base_dir,
                    RepairAction.UNSAFE_PATH,
                    "directory_enumeration_failed",
                    "memory base directory could not be enumerated",
                )
            )
            containers = []
        for container in containers:
            if container.name in {"global", "federated"}:
                continue
            project_root = container / "wiki" / "project"
            if project_root.exists():
                add_scope(
                    project_root,
                    "project",
                    container.name,
                    container / "wiki" / "index.md",
                    "project",
                )

        return candidates, findings

    def _parse_candidate(
        self, candidate: _Candidate, identity_rows: Iterable[_Row] = ()
    ) -> _Topic | RepairRecord:
        path = candidate.file_path
        identity = MemoryIdentity(path.stem, candidate.scope, candidate.scope_id)
        if _first_symlink_component(path, self.base_dir) is not None:
            return self._candidate_record(
                path,
                RepairAction.UNSAFE_PATH,
                "symlink_component",
                "canonical topic path contains a symlink component",
                identity,
            )
        try:
            base_resolved = self.base_dir.resolve()
            resolved = path.resolve()
        except OSError:
            return self._candidate_record(
                path,
                RepairAction.UNSAFE_PATH,
                "unsafe_path",
                "topic path could not be resolved",
                identity,
            )
        if not _under(resolved, base_resolved):
            return self._candidate_record(
                path,
                RepairAction.UNSAFE_PATH,
                "symlink_escape",
                "topic resolves outside the memory base",
                identity,
            )
        if not _KEY_RE.fullmatch(identity.key):
            return self._candidate_record(
                path,
                RepairAction.MALFORMED,
                "invalid_key",
                "topic filename is not a valid memory key",
                identity,
            )
        if identity.scope_id is not None and not _SCOPE_ID_RE.fullmatch(identity.scope_id):
            return self._candidate_record(
                path,
                RepairAction.MALFORMED,
                "invalid_scope_id",
                "canonical scope ID is invalid",
                identity,
            )
        try:
            text = read_topic(path)
        except FileNotFoundError:
            return self._candidate_record(
                path,
                RepairAction.MALFORMED,
                _DELETED_TOPIC,
                "topic was deleted while repair was running",
                identity,
            )
        except (OSError, UnicodeError):
            return self._candidate_record(
                path,
                RepairAction.MALFORMED,
                "unreadable_topic",
                "topic is not readable UTF-8 Markdown",
                identity,
            )
        lines = text.splitlines()
        if len(lines) < 2 or lines[0] != f"# {identity.key}":
            return self._candidate_record(
                path,
                RepairAction.CONFLICT,
                "path_header_conflict",
                "topic heading does not match its canonical path identity",
                identity,
            )
        header = TOPIC_HEADER_RE.fullmatch(lines[1])
        if header is None:
            return self._candidate_record(
                path,
                RepairAction.MALFORMED,
                "malformed_header",
                "topic metadata header is malformed",
                identity,
            )
        try:
            uuid.UUID(header.group("id"))
        except ValueError:
            return self._candidate_record(
                path,
                RepairAction.MALFORMED,
                "malformed_header",
                "topic metadata ID is not a UUID",
                identity,
            )
        if header.group("scope").strip() != identity.scope:
            return self._candidate_record(
                path,
                RepairAction.CONFLICT,
                "path_header_conflict",
                "topic header scope conflicts with its canonical path",
                identity,
            )
        memory_type = header.group("type").strip()
        try:
            MemoryType(memory_type)
        except ValueError:
            return self._candidate_record(
                path,
                RepairAction.MALFORMED,
                "malformed_header",
                "topic metadata type is invalid",
                identity,
            )
        state = read_state_topic(text)
        if state is None:
            # A damaged archive keeps the line ends of the file; the dates still count.
            text = text.replace("\r\n", "\n")
            timestamp_texts = _TIMESTAMP_RE.findall(text)
        else:
            # A hand edit can turn the current heading into plain text. It is no date then.
            current = section_text(state.live[-1])[0]
            timestamp_texts = (
                [state.first, current] if _TIMESTAMP_RE.fullmatch(f"## {current}") else []
            )
        used_fallback_dates = not timestamp_texts
        if timestamp_texts:
            try:
                timestamps = [
                    datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    for value in timestamp_texts
                ]
            except ValueError:
                return self._candidate_record(
                    path,
                    RepairAction.MALFORMED,
                    "malformed_timestamp",
                    "topic contains an invalid entry timestamp",
                    identity,
                )
            created_at = min(timestamps)
            updated_at = max(timestamps)
        else:
            from cli_agent_orchestrator.services.settings_service import (
                is_memory_parser_lenient,
            )

            if not is_memory_parser_lenient():
                return self._candidate_record(
                    path,
                    RepairAction.MALFORMED,
                    "malformed_timestamp",
                    "topic contains no canonical entry timestamp",
                    identity,
                )
            body = "\n".join(lines[2:]).strip()
            if not body:
                return self._candidate_record(
                    path,
                    RepairAction.MALFORMED,
                    "empty_topic",
                    "topic contains no body",
                    identity,
                )
            loose_timestamps: list[datetime] = []
            for value in [state.first] if state else _LOOSE_TIMESTAMP_RE.findall(text):
                try:
                    parsed = datetime.strptime(
                        value if len(value) == 20 else value.replace("Z", ":00Z"),
                        "%Y-%m-%dT%H:%M:%SZ",
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                loose_timestamps.append(parsed)
            rows = list(identity_rows)
            row_created = [row.created_at for row in rows if row.created_at is not None]
            row_updated = [row.updated_at for row in rows if row.updated_at is not None]
            try:
                file_time = datetime.fromtimestamp(resolved.stat().st_mtime, tz=timezone.utc)
            except OSError:
                return self._candidate_record(
                    path,
                    RepairAction.MALFORMED,
                    "unreadable_topic",
                    "topic modification time could not be read",
                    identity,
                )
            created_at = (
                min(loose_timestamps)
                if loose_timestamps
                else min(row_created) if row_created else file_time
            )
            if state and row_updated:
                # A save of the same text leaves this heading alone. If the save then failed
                # to write the row, only the file's time tells when the text was saved.
                row_updated.append(file_time)
            updated_at = max(row_updated) if row_updated else file_time
        text = current_wiki(text) if state else text
        return _Topic(
            identity=identity,
            file_path=resolved,
            index_path=candidate.index_path,
            relative_path=candidate.relative_path,
            memory_id=header.group("id"),
            memory_type=memory_type,
            tags=normalize_memory_tags(header.group("tags")),
            created_at=created_at,
            updated_at=updated_at,
            updated_text=updated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            token_estimate=len(text) // 4,
            index_token_estimate=int(len(text.split()) * 1.3),
            used_fallback_dates=used_fallback_dates,
        )

    def _load_rows(self) -> list[_Row]:
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        with self._get_db_session() as db:
            rows = (
                db.query(MemoryMetadataModel)
                .filter(MemoryMetadataModel.source_kind == "native")
                .all()
            )
            return [
                _Row(
                    id=row.id,
                    identity=MemoryIdentity(row.key, row.scope, row.scope_id),
                    file_path=row.file_path,
                    memory_type=row.memory_type,
                    tags=row.tags or "",
                    created_at=_utc(row.created_at),
                    updated_at=_utc(row.updated_at),
                    token_estimate=row.token_estimate,
                )
                for row in rows
            ]

    @staticmethod
    def _index_line_identity(
        scope: Optional[str],
        key: str,
        relative_path: str,
        project_scope_id: Optional[str],
    ) -> Optional[MemoryIdentity]:
        """Derive an index identity without using the index as a discovery seed."""
        if scope == "global":
            return MemoryIdentity(key, scope)
        if scope == "federated":
            return MemoryIdentity(key, scope)
        if scope == "project" and project_scope_id is not None:
            return MemoryIdentity(key, scope, project_scope_id)
        if scope in {"session", "agent"}:
            parts = relative_path.split("/")
            if len(parts) >= 3 and parts[0] == scope:
                return MemoryIdentity(key, scope, parts[1])
        return None

    def _load_index_state(
        self, index_path: Path, project_scope_id: Optional[str] = None
    ) -> _IndexState:
        try:
            lines = tuple(index_path.read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeError):
            lines = ()
        current_scope: Optional[str] = None
        entries: dict[MemoryIdentity, list[str]] = {}
        for line in lines:
            if line.startswith("## "):
                current_scope = line[3:].strip()
                continue
            match = _INDEX_ID_RE.match(line)
            if match is None:
                continue
            identity = self._index_line_identity(
                current_scope,
                match.group("key"),
                match.group("path"),
                project_scope_id,
            )
            if identity is not None:
                entries.setdefault(identity, []).append(line)
        return _IndexState(
            lines=lines,
            entries={identity: tuple(matches) for identity, matches in entries.items()},
        )

    def _load_index_states(self, topics: Iterable[_Topic]) -> dict[Path, _IndexState]:
        project_ids: dict[Path, Optional[str]] = {}
        for topic in topics:
            project_ids.setdefault(
                topic.index_path,
                topic.identity.scope_id if topic.identity.scope == "project" else None,
            )
        return {
            path: self._load_index_state(path, project_scope_id)
            for path, project_scope_id in project_ids.items()
        }

    def _index_is_current(self, topic: _Topic, state: _IndexState) -> bool:
        lines = state.entries.get(topic.identity, ())
        if len(lines) != 1:
            return False
        match = parse_index_entry(lines[0])
        if match is None:
            return False
        return (
            match.group("key") == topic.identity.key
            and match.group("path") == topic.relative_path
            and match.group("type") == topic.memory_type
            and normalize_memory_tags(match.group("tags")) == topic.tags
            and int(match.group("tokens")) == topic.index_token_estimate
            and match.group("updated") == topic.updated_text
        )

    def _resolved_row_path(self, row: _Row) -> Optional[Path]:
        try:
            return Path(row.file_path).resolve()
        except OSError:
            return None

    def _row_maps(self, rows: Iterable[_Row]) -> tuple[
        dict[MemoryIdentity, list[_Row]],
        dict[Path, list[_Row]],
    ]:
        """Index one metadata snapshot for linear topic lookups."""
        rows_by_identity: dict[MemoryIdentity, list[_Row]] = {}
        rows_by_path: dict[Path, list[_Row]] = {}
        for row in rows:
            rows_by_identity.setdefault(row.identity, []).append(row)
            resolved_path = self._resolved_row_path(row)
            if resolved_path is not None:
                rows_by_path.setdefault(resolved_path, []).append(row)
        return rows_by_identity, rows_by_path

    def _metadata_is_current(self, row: _Row, topic: _Topic) -> bool:
        return (
            row.memory_type == topic.memory_type
            and normalize_memory_tags(row.tags) == topic.tags
            and self._resolved_row_path(row) == topic.file_path
            and row.created_at == topic.created_at
            and row.updated_at == topic.updated_at
            and row.token_estimate == topic.token_estimate
        )

    def _plan_topic(
        self,
        topic: _Topic,
        rows: Iterable[_Row] = (),
        *,
        rows_by_identity: Optional[dict[MemoryIdentity, list[_Row]]] = None,
        rows_by_path: Optional[dict[Path, list[_Row]]] = None,
        index_state: Optional[_IndexState] = None,
    ) -> RepairRecord:
        if rows_by_identity is not None and rows_by_path is not None:
            identity_rows = rows_by_identity.get(topic.identity, [])
            path_rows = rows_by_path.get(topic.file_path, [])
        else:
            all_rows = list(rows)
            identity_rows = [row for row in all_rows if row.identity == topic.identity]
            path_rows = [row for row in all_rows if self._resolved_row_path(row) == topic.file_path]
        dedupe_stale: list[_Row] = []
        if len(identity_rows) > 1:
            # Legacy pre-#657 state: SQLite's NULL-distinctness let multiple
            # NULL-scope_id rows share one identity. When at least one row
            # anchors this canonical topic path (and no foreign identity sits
            # on it) the others are demonstrably stale, so plan a deterministic
            # dedupe keeping the path-anchored row — newest ``updated_at``
            # first, ``id`` as the stable tiebreak when several point at the
            # same path. Otherwise which row is canonical is a human decision.
            path_matches = [
                row for row in identity_rows if self._resolved_row_path(row) == topic.file_path
            ]
            if path_matches and not any(row.identity != topic.identity for row in path_rows):
                survivor = max(path_matches, key=lambda row: (row.updated_at or _MIN_DT, row.id))
                dedupe_stale = [row for row in identity_rows if row.id != survivor.id]
                identity_rows = [survivor]
            else:
                return self._candidate_record(
                    topic.file_path,
                    RepairAction.CONFLICT,
                    "duplicate_database_identity",
                    "multiple SQLite rows match the canonical identity and none is "
                    "uniquely anchored to the canonical topic path; align file_path "
                    "or remove the stray rows manually",
                    topic.identity,
                )
        if any(row.identity != topic.identity for row in path_rows):
            return self._candidate_record(
                topic.file_path,
                RepairAction.CONFLICT,
                "ambiguous_database_path",
                "SQLite maps the canonical topic path to a different identity",
                topic.identity,
            )
        actions: list[RepairAction] = []
        defaulted: tuple[str, ...] = ()
        if dedupe_stale:
            # Ordered first: the stale siblings must be gone before the
            # survivor's metadata is (re)written or the unique index exists.
            actions.append(RepairAction.DEDUPE_METADATA)
        if not identity_rows:
            actions.append(RepairAction.CREATE_METADATA)
            defaulted = DEFAULTED_METADATA_FIELDS
        else:
            row = identity_rows[0]
            if self._resolved_row_path(row) != topic.file_path:
                return self._candidate_record(
                    topic.file_path,
                    RepairAction.CONFLICT,
                    "database_path_conflict",
                    "SQLite identity points to a different resolved topic path",
                    topic.identity,
                )
            if not self._metadata_is_current(row, topic):
                actions.append(RepairAction.UPDATE_METADATA)
        if index_state is None:
            project_scope_id = (
                topic.identity.scope_id if topic.identity.scope == "project" else None
            )
            index_state = self._load_index_state(topic.index_path, project_scope_id)
        if not self._index_is_current(topic, index_state):
            actions.append(RepairAction.REBUILD_INDEX)
        if topic.used_fallback_dates and actions:
            actions.insert(0, RepairAction.INDEX_WITH_FALLBACK_DATES)
        if not actions:
            actions.append(RepairAction.UNCHANGED)
        return RepairRecord(
            identity=topic.identity,
            file_path=str(topic.file_path),
            actions=tuple(actions),
            status="unchanged" if actions == [RepairAction.UNCHANGED] else "planned",
            defaulted_fields=defaulted,
            **(
                {
                    "finding": RepairFinding(
                        kind="duplicate_database_identity",
                        message=(
                            f"{len(dedupe_stale)} stale duplicate row(s) will be removed, "
                            "keeping the row anchored to the canonical topic path"
                        ),
                    )
                }
                if dedupe_stale
                else (
                    {
                        "finding": RepairFinding(
                            kind="fallback_dates",
                            message=(
                                "topic has no canonical entry timestamp; "
                                "metadata and index use fallback dates"
                            ),
                        )
                    }
                    if topic.used_fallback_dates
                    else {}
                )
            ),
        )

    def plan(self) -> RepairReport:
        """Return a deterministic pure-read repair plan."""
        candidates, records = self._iter_candidates()
        rows = self._load_rows()
        rows_by_identity, rows_by_path = self._row_maps(rows)
        topics: list[_Topic] = []
        parsed_records: list[RepairRecord] = []
        for candidate in candidates:
            identity = MemoryIdentity(candidate.file_path.stem, candidate.scope, candidate.scope_id)
            parsed = self._parse_candidate(candidate, rows_by_identity.get(identity, ()))
            if isinstance(parsed, RepairRecord):
                parsed_records.append(parsed)
            else:
                topics.append(parsed)
        index_states = self._load_index_states(topics)

        by_identity: dict[MemoryIdentity, list[_Topic]] = {}
        by_path: dict[Path, list[_Topic]] = {}
        for topic in topics:
            by_identity.setdefault(topic.identity, []).append(topic)
            by_path.setdefault(topic.file_path, []).append(topic)
        duplicate_identities = {
            identity
            for identity, matching_topics in by_identity.items()
            if len(matching_topics) > 1
        }
        duplicate_paths = {
            path for path, matching_topics in by_path.items() if len(matching_topics) > 1
        }
        for topic in topics:
            if topic.identity in duplicate_identities:
                parsed_records.append(
                    self._candidate_record(
                        topic.file_path,
                        RepairAction.CONFLICT,
                        "duplicate_canonical_identity",
                        "multiple canonical topics resolve to the same identity",
                        topic.identity,
                    )
                )
            elif topic.file_path in duplicate_paths:
                parsed_records.append(
                    self._candidate_record(
                        topic.file_path,
                        RepairAction.CONFLICT,
                        "duplicate_canonical_path",
                        "multiple canonical identities resolve to the same topic path",
                        topic.identity,
                    )
                )
            else:
                parsed_records.append(
                    self._plan_topic(
                        topic,
                        rows_by_identity=rows_by_identity,
                        rows_by_path=rows_by_path,
                        index_state=index_states[topic.index_path],
                    )
                )

        all_records = records + _without_deleted_topics(parsed_records)
        # Rows whose NULL-scope identity has NO surviving canonical topic are
        # invisible to topic-driven planning above, yet they are exactly the
        # duplicate state that keeps uq_memory_key_scope_null off the database
        # (review: repair used to exit 0 with total=0 while the rows stayed).
        # Surface every unmapped duplicate NULL-scope identity as an
        # actionable conflict: rows preserved, manual resolution named.
        mapped_identities = {topic.identity for topic in topics}
        # Total key only: identities may differ solely in ``scope_id``
        # nullness, and ``MemoryIdentity`` does not order across a
        # None/string boundary.
        for identity, identity_rows in sorted(
            rows_by_identity.items(),
            key=lambda item: (item[0].scope, item[0].scope_id or "", item[0].key),
        ):
            if identity in mapped_identities or identity.scope_id is not None:
                continue
            if len(identity_rows) <= 1:
                continue
            all_records.append(
                self._candidate_record(
                    Path(identity_rows[0].file_path or "<unknown>"),
                    RepairAction.CONFLICT,
                    "duplicate_database_identity",
                    "multiple SQLite rows hold this NULL-scope identity and no canonical "
                    "topic maps to it; restore or move the canonical topic file, or "
                    "remove the stray rows manually",
                    identity,
                )
            )
        all_records.sort(
            key=lambda record: (
                record.identity.scope if record.identity else "",
                record.identity.scope_id or "" if record.identity else "",
                record.identity.key if record.identity else "",
                record.file_path,
                ",".join(action.value for action in record.actions),
            )
        )
        return RepairReport(records=tuple(all_records), applied=False)

    @staticmethod
    def _file_fingerprint(path: Path) -> Optional[tuple[int, int, int, int]]:
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    @staticmethod
    @contextmanager
    def _topic_lock(file_path: Path) -> Iterator[bool]:
        """Acquire a per-topic lock and yield whether acquisition contended."""
        lock_path = file_path.parent / f".{file_path.stem}.lock"
        lock_fd = lock_path.open("w")
        contended = False
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                contended = True
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                yield contended
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            lock_fd.close()

    def _repair_index_batch(
        self,
        topics: list[_Topic],
        expected_fingerprints: Optional[dict[MemoryIdentity, tuple[int, int, int, int]]] = None,
        rows_by_identity: Optional[dict[MemoryIdentity, list[_Row]]] = None,
    ) -> dict[MemoryIdentity, RepairRecord]:
        """Replace all targeted entries in one shared-index read/write cycle.

        When a topic changed after its lock was released, re-parse the current
        file under the index lock so compile writers (which never update
        index.md) do not leave a stale entry behind. Returns parse-skipped
        replacements keyed by identity for the caller to report.
        """
        skipped: dict[MemoryIdentity, RepairRecord] = {}
        if not topics:
            return skipped
        index_path = topics[0].index_path
        index_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = index_path.parent / ".index.lock"
        with lock_path.open("w") as lock_fd:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                if expected_fingerprints is not None:
                    current_topics: list[_Topic] = []
                    for topic in topics:
                        if self._file_fingerprint(topic.file_path) == expected_fingerprints.get(
                            topic.identity
                        ):
                            current_topics.append(topic)
                            continue
                        candidate = _Candidate(
                            file_path=topic.file_path,
                            scope=topic.identity.scope,
                            scope_id=topic.identity.scope_id,
                            index_path=topic.index_path,
                            relative_path=topic.relative_path,
                        )
                        identity_rows = (
                            rows_by_identity.get(topic.identity, ())
                            if rows_by_identity is not None
                            else ()
                        )
                        parsed = self._parse_candidate(candidate, identity_rows)
                        if isinstance(parsed, RepairRecord):
                            skipped[topic.identity] = parsed
                        else:
                            current_topics.append(parsed)
                    topics = current_topics
                    if not topics:
                        return skipped
                if index_path.exists():
                    lines = index_path.read_text(encoding="utf-8").splitlines()
                else:
                    lines = ["# CAO Memory Index", ""]
                project_scope_id = next(
                    (
                        topic.identity.scope_id
                        for topic in topics
                        if topic.identity.scope == "project"
                    ),
                    None,
                )
                target_identities = {topic.identity for topic in topics}
                filtered: list[str] = []
                current_scope: Optional[str] = None
                for line in lines:
                    if line.startswith("## "):
                        current_scope = line[3:].strip()
                    match = _INDEX_ID_RE.match(line)
                    identity = (
                        self._index_line_identity(
                            current_scope,
                            match.group("key"),
                            match.group("path"),
                            project_scope_id,
                        )
                        if match is not None
                        else None
                    )
                    if identity not in target_identities:
                        filtered.append(line)
                lines = filtered
                latest = max(topic.updated_text for topic in topics)
                header_updated = False
                for index, line in enumerate(lines):
                    if line.startswith("<!-- Updated:"):
                        lines[index] = f"<!-- Updated: {latest} -->"
                        header_updated = True
                        break
                if not header_updated:
                    lines.insert(1 if lines else 0, f"<!-- Updated: {latest} -->")

                additions: dict[str, list[str]] = {}
                for topic in sorted(topics, key=lambda item: item.identity):
                    additions.setdefault(topic.identity.scope, []).append(
                        f"- [{topic.identity.key}]({topic.relative_path}) — "
                        f"type:{topic.memory_type} tags:{topic.tags} "
                        f"~{topic.index_token_estimate}tok updated:{topic.updated_text}"
                    )

                rendered: list[str] = []
                for line in lines:
                    rendered.append(line)
                    if line.startswith("## "):
                        rendered.extend(additions.pop(line[3:].strip(), ()))
                for scope in sorted(additions):
                    if rendered and rendered[-1] != "":
                        rendered.append("")
                    rendered.append(f"## {scope}")
                    rendered.extend(additions[scope])

                temporary = index_path.parent / ".index.md.tmp"
                temporary.write_text("\n".join(rendered) + "\n", encoding="utf-8")
                os.replace(str(temporary), str(index_path))
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        return skipped

    def _repair_metadata(self, topic: _Topic, action: RepairAction) -> None:
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        with self._get_db_session() as db:
            query = db.query(MemoryMetadataModel).filter(
                MemoryMetadataModel.key == topic.identity.key,
                MemoryMetadataModel.scope == topic.identity.scope,
                MemoryMetadataModel.source_kind == "native",
                (
                    MemoryMetadataModel.scope_id == topic.identity.scope_id
                    if topic.identity.scope_id is not None
                    else MemoryMetadataModel.scope_id.is_(None)
                ),
            )
            rows = query.all()
            if action == RepairAction.CREATE_METADATA:
                if rows:
                    raise _MetadataIdentityAppeared(
                        "metadata identity appeared while repair lock was held"
                    )
                from cli_agent_orchestrator.services.memory_provider_import_policy import (
                    is_provider_import,
                )

                preamble = read_topic(topic.file_path).split("\n## ", 1)[0]
                source_provider = (
                    "claude_code" if is_provider_import(topic.tags, preamble) else None
                )
                row = MemoryMetadataModel(
                    id=str(uuid.uuid4()),
                    key=topic.identity.key,
                    memory_type=topic.memory_type,
                    scope=topic.identity.scope,
                    scope_id=topic.identity.scope_id,
                    file_path=str(topic.file_path),
                    tags=topic.tags,
                    source_provider=source_provider,
                    source_terminal_id=None,
                    token_estimate=topic.token_estimate,
                    created_at=topic.created_at,
                    updated_at=topic.updated_at,
                    access_count=0,
                    last_accessed_at=None,
                    last_compiled_at=None,
                    related_keys=None,
                )
                db.add(row)
            elif action == RepairAction.UPDATE_METADATA:
                if len(rows) != 1:
                    raise RuntimeError("metadata identity changed while repair lock was held")
                row = rows[0]
                row.memory_type = topic.memory_type
                row.tags = topic.tags
                row.file_path = str(topic.file_path)
                row.created_at = topic.created_at
                row.updated_at = topic.updated_at
                row.token_estimate = topic.token_estimate
            db.commit()

    def _repair_content_links(self, topic: _Topic, targets: Optional[list[str]] = None) -> None:
        """Rebuild one topic's content-link projection in the repair database."""
        from cli_agent_orchestrator.services.memory_content_links import (
            extract_content_link_targets,
        )
        from cli_agent_orchestrator.services.memory_relationship_service import (
            MAX_EDGES_PER_MUTATION,
            EdgeInput,
            MemoryRelationshipService,
        )
        from cli_agent_orchestrator.services.memory_service import MemoryService
        from cli_agent_orchestrator.services.settings_service import (
            is_memory_content_links_enabled,
        )

        if not is_memory_content_links_enabled():
            return
        if targets is None:
            targets = extract_content_link_targets(
                MemoryService._strip_generated_see_also(current_wiki(read_topic(topic.file_path))),
                MemoryService._sanitize_key,
                topic.identity.scope,
                scope_id=topic.identity.scope_id,
            )
        audits: list[Any] = []
        with self._get_db_session() as db:
            relationships = MemoryRelationshipService()
            valid_targets = []
            for target in targets:
                try:
                    relationships._assert_endpoint_exists(
                        db,
                        topic.identity.scope,
                        topic.identity.scope_id,
                        target,
                    )
                except ValueError:
                    continue
                valid_targets.append(target)
            relationships.replace_set(
                topic.identity.scope,
                topic.identity.scope_id,
                topic.identity.key,
                "content_link",
                "relates_to",
                [EdgeInput(target) for target in valid_targets[:MAX_EDGES_PER_MUTATION]],
                db=db,
                audit_sink=audits,
            )
            db.commit()
        for emit_audit in audits:
            emit_audit()

    def _dedupe_metadata(self, topic: _Topic) -> int:
        """Remove stale duplicate rows for ``topic.identity`` (issue #657).

        Re-derives the plan's survivor rule under the repair lock: among the
        rows matching the identity, keep the one anchored to the canonical
        topic path (newest ``updated_at``, ``id`` tiebreak when several point
        at it) and remove the others. The survivor keeps its row id, so
        canonical content is never rewritten. Returns the number removed.
        """
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        with self._get_db_session() as db:
            query = db.query(MemoryMetadataModel).filter(
                MemoryMetadataModel.key == topic.identity.key,
                MemoryMetadataModel.scope == topic.identity.scope,
                (
                    MemoryMetadataModel.scope_id == topic.identity.scope_id
                    if topic.identity.scope_id is not None
                    else MemoryMetadataModel.scope_id.is_(None)
                ),
            )
            rows = query.all()
            if len(rows) <= 1:
                return 0
            path_matches = [row for row in rows if self._resolved_row_path(row) == topic.file_path]
            if not path_matches:
                raise RuntimeError("metadata duplicate lost its canonical anchor while lock held")
            # Legacy rows can mix naive, timezone-aware and NULL ``updated_at``
            # values (SQLite stores naive datetimes), and comparing a naive
            # value with the tz-aware ``_MIN_DT`` floor raises ``TypeError``
            # mid-repair. Normalize through the same ``_utc()`` path planning
            # uses so the survivor pick is well-defined on legacy data.
            survivor = max(
                path_matches,
                key=lambda row: (_utc(row.updated_at) or _MIN_DT, row.id),
            )
            removed = 0
            for row in rows:
                if row.id != survivor.id:
                    db.delete(row)
                    removed += 1
            db.commit()
            return removed

    def _candidate_from_record(self, record: RepairRecord) -> _Candidate:
        assert record.identity is not None
        path = Path(record.file_path)
        identity = record.identity
        if identity.scope == "project":
            container = self.base_dir / str(identity.scope_id)
            prefix = "project"
        elif identity.scope == "federated":
            container = self.base_dir / "federated"
            prefix = "federated"
        else:
            container = self.base_dir / "global"
            prefix = (
                f"{identity.scope}/{identity.scope_id}"
                if identity.scope in {"session", "agent"}
                else identity.scope
            )
        return _Candidate(
            file_path=path,
            scope=identity.scope,
            scope_id=identity.scope_id,
            index_path=container / "wiki" / "index.md",
            relative_path=f"{prefix}/{path.name}",
        )

    @staticmethod
    def _add_heading_backup_first(topic: _Topic) -> bool:
        """Add one canonical heading after durably preserving the original bytes.

        False for a note with a state archive: a heading above the archive would hide it.
        """
        from cli_agent_orchestrator.services.settings_service import (
            get_approved_note_rulings,
        )

        try:
            approved = topic.identity.key in get_approved_note_rulings()
        except ValueError as error:
            raise ApprovedHeadingRefusal(str(error)) from error
        if approved:
            raise ApprovedHeadingRefusal(
                f"{topic.identity.key} is an approved standing rule. The operator must remove "
                "its key from memory.injection.note_rulings before retrying heading repair."
            )
        path = topic.file_path
        original = read_topic(path)
        if has_state_archive(original):
            return False
        backup = path.with_suffix(f"{path.suffix}.bak")
        if backup.exists():
            if read_topic(backup) != original:
                raise RuntimeError("existing heading backup does not match the topic")
        else:
            backup_tmp = backup.parent / f".{backup.name}.tmp"
            backup_tmp.write_text(original, encoding="utf-8")
            os.replace(str(backup_tmp), str(backup))

        lines = original.splitlines()
        preamble_end = 3 if read_kind(original) is not None else 2
        rendered = [
            *lines[:preamble_end],
            "",
            f"## {topic.updated_text}",
            *lines[preamble_end:],
        ]
        rewritten = "\n".join(rendered).rstrip() + "\n"
        topic_tmp = path.parent / f".{path.name}.heading.tmp"
        topic_tmp.write_text(rewritten, encoding="utf-8")
        os.replace(str(topic_tmp), str(path))
        return True

    @staticmethod
    def _failed_record(record: RepairRecord, exc: Exception) -> RepairRecord:
        detail = format_repair_error(exc)
        return RepairRecord(
            identity=record.identity,
            file_path=record.file_path,
            actions=record.actions + (RepairAction.FAILED,),
            status="failed",
            finding=RepairFinding(
                kind="unexpected_error",
                message=f"unexpected {detail}; run cao memory repair --apply",
            ),
            defaulted_fields=record.defaulted_fields,
        )

    @staticmethod
    def _sort_records(records: list[RepairRecord]) -> None:
        records.sort(
            key=lambda record: (
                record.identity.scope if record.identity else "",
                record.identity.scope_id or "" if record.identity else "",
                record.identity.key if record.identity else "",
                record.file_path,
                ",".join(action.value for action in record.actions),
            )
        )

    def apply(self, *, add_headings: bool = False) -> RepairReport:
        """Apply valid repairs per record and raise only after all are attempted."""
        planned = self.plan()
        results: list[RepairRecord] = []
        groups: dict[Path, list[tuple[RepairRecord, _Candidate]]] = {}
        records_by_path: dict[Path, list[RepairRecord]] = {}
        resolved_paths: list[Optional[Path]] = []
        # Findings whose records the second pass below can re-plan after
        # another identity's dedupe frees the topic's path.
        row_state_conflicts = {"database_path_conflict", "ambiguous_database_path"}
        for record in planned.records:
            if record.status != "skipped" and record.identity is not None:
                resolved_path = Path(record.file_path).resolve()
                records_by_path.setdefault(resolved_path, []).append(record)
                resolved_paths.append(resolved_path)
            else:
                resolved_paths.append(None)
        duplicate_paths = {
            path for path, matching_records in records_by_path.items() if len(matching_records) > 1
        }
        for record, planned_path in zip(planned.records, resolved_paths):
            if (
                record.status == "skipped"
                and record.identity is not None
                and record.finding is not None
                and record.finding.kind in row_state_conflicts
            ):
                # This conflict may be re-planned and repaired in Phase 2 once
                # another identity's dedupe frees its path; each phase holds at
                # most one topic lock at a time, and Phase 2 acquires this
                # topic's lock again before re-planning.
                candidate = self._candidate_from_record(record)
                groups.setdefault(candidate.index_path, []).append((record, candidate))
                continue
            if record.status == "skipped" or record.identity is None:
                results.append(record)
                continue
            if planned_path in duplicate_paths:
                results.append(
                    self._candidate_record(
                        Path(record.file_path),
                        RepairAction.CONFLICT,
                        "duplicate_resolved_topic_path",
                        "multiple planned identities resolve to the same topic path",
                        record.identity,
                    )
                )
                continue
            candidate = self._candidate_from_record(record)
            groups.setdefault(candidate.index_path, []).append((record, candidate))

        # Hold at most one per-topic lock at a time so large stores never
        # exhaust RLIMIT_NOFILE (issue #1996) and two topic locks can never
        # deadlock. Capture pre-load fingerprints and detect lock contention
        # so a concurrent store() racing _load_rows() forces a fresh snapshot.
        content_topics: dict[MemoryIdentity, _Topic] = {}
        pre_fingerprints: dict[Path, Optional[tuple[int, int, int, int]]] = {
            candidate.file_path: self._file_fingerprint(candidate.file_path)
            for group in groups.values()
            for _, candidate in group
        }
        rows_by_identity: dict[MemoryIdentity, list[_Row]] = {}
        rows_by_path: dict[Path, list[_Row]] = {}
        rows_error: Optional[Exception] = None
        try:
            rows_by_identity, rows_by_path = self._row_maps(self._load_rows())
        except Exception as exc:
            rows_error = exc

        for index_path in sorted(groups, key=str):
            group = sorted(groups[index_path], key=lambda item: item[1].file_path)
            if rows_error is not None:
                results.extend(self._failed_record(record, rows_error) for record, _ in group)
                continue
            project_scope_id = next(
                (
                    record.identity.scope_id
                    for record, _ in group
                    if record.identity is not None and record.identity.scope == "project"
                ),
                None,
            )
            index_state = self._load_index_state(index_path, project_scope_id)
            rebuild_topics: list[_Topic] = []
            rebuild_fingerprints: dict[MemoryIdentity, tuple[int, int, int, int]] = {}
            rebuild_result_indexes: list[int] = []

            for record, candidate in group:
                attempt_record = record
                try:
                    with self._topic_lock(candidate.file_path) as contended:
                        current_fp = self._file_fingerprint(candidate.file_path)
                        if contended or current_fp != pre_fingerprints.get(candidate.file_path):
                            rows_by_identity, rows_by_path = self._row_maps(self._load_rows())
                            index_state = self._load_index_state(index_path, project_scope_id)
                            pre_fingerprints[candidate.file_path] = current_fp
                        added_heading = False
                        for attempt in range(2):
                            identity_rows = (
                                rows_by_identity.get(record.identity, ())
                                if record.identity is not None
                                else ()
                            )
                            parsed = self._parse_candidate(candidate, identity_rows)
                            if isinstance(parsed, RepairRecord):
                                results.append(parsed)
                                break
                            if add_headings and parsed.used_fallback_dates:
                                added_heading = self._add_heading_backup_first(parsed)
                                parsed = self._parse_candidate(candidate, identity_rows)
                                if isinstance(parsed, RepairRecord):
                                    results.append(parsed)
                                    break
                            current = self._plan_topic(
                                parsed,
                                rows_by_identity=rows_by_identity,
                                rows_by_path=rows_by_path,
                                index_state=index_state,
                            )
                            if added_heading:
                                current = replace(
                                    current,
                                    actions=(
                                        RepairAction.INDEX_WITH_FALLBACK_DATES,
                                        *current.actions,
                                    ),
                                    finding=RepairFinding(
                                        kind="fallback_dates",
                                        message=(
                                            "topic had no canonical entry timestamp; "
                                            "a backed-up heading was added"
                                        ),
                                    ),
                                )
                            if current.status == "skipped":
                                results.append(current)
                                break
                            attempt_record = current
                            if RepairAction.DEDUPE_METADATA in current.actions:
                                self._dedupe_metadata(parsed)
                            try:
                                for metadata_action in (
                                    RepairAction.CREATE_METADATA,
                                    RepairAction.UPDATE_METADATA,
                                ):
                                    if metadata_action in current.actions:
                                        self._repair_metadata(parsed, metadata_action)
                            except _MetadataIdentityAppeared:
                                # store() replaced the file before pre_fingerprints,
                                # committed SQLite after _load_rows(), and released
                                # the lock before we entered it; re-plan once.
                                if attempt == 1:
                                    raise
                                rows_by_identity, rows_by_path = self._row_maps(self._load_rows())
                                index_state = self._load_index_state(index_path, project_scope_id)
                                pre_fingerprints[candidate.file_path] = self._file_fingerprint(
                                    candidate.file_path
                                )
                                attempt_record = record
                                continue
                            content_topics[parsed.identity] = parsed
                            outcome = replace(
                                current,
                                status=(
                                    "unchanged"
                                    if current.actions == (RepairAction.UNCHANGED,)
                                    else "repaired"
                                ),
                            )
                            results.append(outcome)
                            if RepairAction.REBUILD_INDEX in current.actions:
                                fingerprint = self._file_fingerprint(parsed.file_path)
                                if fingerprint is not None:
                                    rebuild_topics.append(parsed)
                                    rebuild_fingerprints[parsed.identity] = fingerprint
                                    rebuild_result_indexes.append(len(results) - 1)
                                else:
                                    content_topics.pop(parsed.identity, None)
                                    refreshed = self._parse_candidate(candidate, identity_rows)
                                    if isinstance(refreshed, RepairRecord):
                                        results[-1] = refreshed
                                    else:
                                        results[-1] = self._failed_record(
                                            current,
                                            OSError(
                                                f"could not stat {parsed.file_path.name} "
                                                "after repair"
                                            ),
                                        )
                            break
                except ApprovedHeadingRefusal as error:
                    results.append(
                        replace(
                            record,
                            status="skipped",
                            finding=RepairFinding(
                                kind="approved_standing_rule", message=str(error)
                            ),
                        )
                    )
                except Exception as exc:
                    results.append(self._failed_record(attempt_record, exc))

            if rebuild_topics:
                try:
                    skipped_topics = self._repair_index_batch(
                        rebuild_topics, rebuild_fingerprints, rows_by_identity
                    )
                except Exception as exc:
                    for result_index in rebuild_result_indexes:
                        results[result_index] = self._failed_record(results[result_index], exc)
                else:
                    for result_index, topic in zip(rebuild_result_indexes, rebuild_topics):
                        replacement = skipped_topics.get(topic.identity)
                        if replacement is not None:
                            results[result_index] = replacement
                            content_topics.pop(topic.identity, None)

        # A dedupe above can free a dependent conflict: every plan in this
        # run was derived from the pre-mutation row snapshot, so a topic
        # whose canonical path was occupied by another identity's stale
        # duplicate row planned a row-state conflict that the dedupe has
        # just resolved. Re-plan those from a fresh snapshot and execute
        # the recovered plan here under that topic's lock, so one repair run
        # clears both the duplicate and its dependent conflict while holding
        # only one topic lock at a time.
        conflicted_indexes = [
            index
            for index, record in enumerate(results)
            if record.status == "skipped"
            and record.finding is not None
            and record.finding.kind in row_state_conflicts
            and record.identity is not None
        ]
        if conflicted_indexes:
            fresh_fingerprints: dict[Path, Optional[tuple[int, int, int, int]]] = {
                Path(results[index].file_path): self._file_fingerprint(
                    Path(results[index].file_path)
                )
                for index in conflicted_indexes
            }
            fresh_maps: Optional[
                tuple[dict[MemoryIdentity, list[_Row]], dict[Path, list[_Row]]]
            ] = None
            try:
                fresh_maps = self._row_maps(self._load_rows())
            except Exception:
                fresh_maps = None
            if fresh_maps is not None:
                fresh_by_identity, fresh_by_path = fresh_maps
                for index in conflicted_indexes:
                    record = results[index]
                    identity = record.identity
                    if identity is None:
                        continue
                    candidate = self._candidate_from_record(record)
                    attempt_record = record
                    try:
                        with self._topic_lock(candidate.file_path) as contended:
                            current_fp = self._file_fingerprint(candidate.file_path)
                            if contended or current_fp != fresh_fingerprints.get(
                                candidate.file_path
                            ):
                                fresh_by_identity, fresh_by_path = self._row_maps(self._load_rows())
                                fresh_fingerprints[candidate.file_path] = current_fp
                            for attempt in range(2):
                                parsed = self._parse_candidate(
                                    candidate,
                                    fresh_by_identity.get(identity, ()),
                                )
                                if isinstance(parsed, RepairRecord):
                                    results[index] = parsed
                                    break
                                if add_headings and parsed.used_fallback_dates:
                                    self._add_heading_backup_first(parsed)
                                    parsed = self._parse_candidate(
                                        candidate,
                                        fresh_by_identity.get(identity, ()),
                                    )
                                    if isinstance(parsed, RepairRecord):
                                        results[index] = parsed
                                        break
                                replanned = self._plan_topic(
                                    parsed,
                                    rows_by_identity=fresh_by_identity,
                                    rows_by_path=fresh_by_path,
                                )
                                if replanned.status == "skipped":
                                    results[index] = replanned
                                    break
                                attempt_record = replanned
                                if RepairAction.DEDUPE_METADATA in replanned.actions:
                                    self._dedupe_metadata(parsed)
                                try:
                                    for metadata_action in (
                                        RepairAction.CREATE_METADATA,
                                        RepairAction.UPDATE_METADATA,
                                    ):
                                        if metadata_action in replanned.actions:
                                            self._repair_metadata(parsed, metadata_action)
                                except _MetadataIdentityAppeared:
                                    if attempt == 1:
                                        raise
                                    fresh_by_identity, fresh_by_path = self._row_maps(
                                        self._load_rows()
                                    )
                                    fresh_fingerprints[candidate.file_path] = (
                                        self._file_fingerprint(candidate.file_path)
                                    )
                                    attempt_record = record
                                    continue
                                content_topics[parsed.identity] = parsed
                                if RepairAction.REBUILD_INDEX in replanned.actions:
                                    self._repair_index_batch([parsed])
                                results[index] = replace(
                                    replanned,
                                    status=(
                                        "unchanged"
                                        if replanned.actions == (RepairAction.UNCHANGED,)
                                        else "repaired"
                                    ),
                                )
                                break
                    except ApprovedHeadingRefusal as error:
                        results[index] = replace(
                            record,
                            status="skipped",
                            finding=RepairFinding(
                                kind="approved_standing_rule", message=str(error)
                            ),
                        )
                    except Exception as exc:
                        results[index] = self._failed_record(attempt_record, exc)

        results = _without_deleted_topics(results)

        from cli_agent_orchestrator.clients.database import engine as default_engine
        from cli_agent_orchestrator.services.memory_entities import (
            configuration,
            forget_topic,
            rebuild,
            sync_topic,
        )

        if not any(result.status == "failed" for result in results):
            try:
                if configuration()[0]:
                    entity_engine = self._db_engine or default_engine
                    entity_inputs: list[tuple[str, Optional[str], str, str]] = []
                    entity_fingerprints: dict[
                        MemoryIdentity, Optional[tuple[int, int, int, int]]
                    ] = {}
                    for identity, topic in content_topics.items():
                        try:
                            with self._topic_lock(topic.file_path):
                                entity_fingerprints[identity] = self._file_fingerprint(
                                    topic.file_path
                                )
                                text = read_topic(topic.file_path)
                        except FileNotFoundError:
                            # Topic deleted after Phase 1 lock release; omit it
                            # so remaining topics still rebuild cleanly.
                            entity_fingerprints[identity] = None
                            continue
                        entity_inputs.append(
                            (identity.scope, identity.scope_id, identity.key, text)
                        )
                    rebuild(
                        entity_engine,
                        entity_inputs,
                        preserved={
                            (
                                record.identity.scope,
                                record.identity.scope_id or "",
                                record.identity.key,
                            )
                            for record in results
                            if record.status == "skipped"
                            and record.identity is not None
                            and Path(record.file_path).is_file()
                        },
                    )
                    # Re-sync any topic that changed or was deleted between the
                    # Phase 3 read and rebuild()'s DELETE+INSERT so concurrent
                    # store()/forget() mentions are not overwritten.
                    for identity, topic in content_topics.items():
                        if self._file_fingerprint(topic.file_path) == entity_fingerprints.get(
                            identity
                        ):
                            continue
                        try:
                            with self._topic_lock(topic.file_path):
                                try:
                                    text = read_topic(topic.file_path)
                                except FileNotFoundError:
                                    forget_topic(
                                        entity_engine,
                                        identity.scope,
                                        identity.scope_id,
                                        identity.key,
                                    )
                                    continue
                                sync_topic(
                                    entity_engine,
                                    identity.scope,
                                    identity.scope_id,
                                    identity.key,
                                    text,
                                )
                        except FileNotFoundError:
                            forget_topic(
                                entity_engine,
                                identity.scope,
                                identity.scope_id,
                                identity.key,
                            )
            except Exception as exc:
                logger.warning(
                    "Memory entity projection rebuild deferred (%s)", format_repair_error(exc)
                )
                results.append(
                    RepairRecord(
                        identity=None,
                        file_path="",
                        actions=(RepairAction.FAILED,),
                        status="failed",
                        finding=RepairFinding(
                            kind="entity_projection_failed",
                            message="entity projection rebuild failed; run cao memory repair --apply",
                        ),
                    )
                )

        # Relationship endpoint validation reads the complete metadata
        # projection. Run this only after every topic's metadata repair, so
        # a source sorted before its target does not lose a valid link.
        from cli_agent_orchestrator.services.memory_content_links import (
            extract_content_link_targets,
        )
        from cli_agent_orchestrator.services.memory_relationship_service import (
            MemoryRelationshipService,
        )
        from cli_agent_orchestrator.services.memory_service import MemoryService
        from cli_agent_orchestrator.services.settings_service import (
            is_memory_content_links_enabled,
        )

        if is_memory_content_links_enabled():
            existing_sources = MemoryRelationshipService(self._get_db_session).producer_sources(
                "content_link", "relates_to"
            )
            for identity, topic in content_topics.items():
                try:
                    with self._topic_lock(topic.file_path):
                        try:
                            text = read_topic(topic.file_path)
                        except FileNotFoundError:
                            continue
                        targets = extract_content_link_targets(
                            MemoryService._strip_generated_see_also(current_wiki(text)),
                            MemoryService._sanitize_key,
                            topic.identity.scope,
                            scope_id=topic.identity.scope_id,
                        )
                        source_identity = (identity.scope, identity.scope_id, identity.key)
                        if targets or source_identity in existing_sources:
                            self._repair_content_links(topic, targets)
                except Exception as exc:
                    for index, result in enumerate(results):
                        if result.identity == identity:
                            results[index] = self._failed_record(result, exc)
                            break

        self._sort_records(results)
        report = RepairReport(records=tuple(results), applied=True)
        if any(
            record.finding is not None and record.finding.kind == "entity_projection_failed"
            for record in results
        ):
            self._ensure_null_scope_unique_index()
        if report.counts["failed"]:
            raise MemoryReconciliationError(report)
        # The repair path is the remediation the uq_memory_key_scope_null
        # migrator points at (issue #657): once the duplicates are gone, the
        # index belongs on the database in this same run rather than at the
        # next startup.
        self._ensure_null_scope_unique_index()
        return report

    def _ensure_null_scope_unique_index(self) -> None:
        """Create ``uq_memory_key_scope_null`` if duplicates allow it.

        Fail-soft for the startup path — the startup migrator re-attempts
        this — but the explicit ``cao memory repair --apply`` invocation sets
        ``_strict_index``, where exceptions surface to the caller because a
        silently missing index is exactly the dead remediation path issue
        #657's review called out.
        """
        from cli_agent_orchestrator.clients.database import (
            _migrate_memory_scope_null_uniqueness,
        )

        _migrate_memory_scope_null_uniqueness(engine=self._db_engine, strict=self._strict_index)

    def _migration_rollback_record(
        self,
        receipt: Any,
        *,
        action: RepairAction,
        status: str,
        reason: Optional[str] = None,
    ) -> RepairRecord:
        logical_scope_id = receipt.scope_id or None
        return RepairRecord(
            identity=MemoryIdentity(receipt.cao_key, receipt.scope, logical_scope_id),
            file_path=receipt.native_relpath,
            actions=(action,),
            status=status,
            finding=(
                RepairFinding(
                    kind=reason,
                    message=f"migration receipt rollback refused: {reason}",
                )
                if reason is not None
                else None
            ),
        )

    def _migration_source_reason(self, db: Any, receipt: Any) -> Optional[str]:
        from cli_agent_orchestrator.clients.database import MemoryMetadataModel

        base = self.base_dir.resolve()
        native_path = (base / receipt.native_relpath).resolve()
        if not native_path.is_relative_to(base):
            return "native_relpath_invalid"
        if not native_path.is_file():
            return "native_source_missing"
        if hashlib.sha256(native_path.read_bytes()).hexdigest() != receipt.native_snapshot_sha256:
            return "native_snapshot_mismatch"
        logical_scope_id = receipt.scope_id or None
        query = db.query(MemoryMetadataModel).filter(
            MemoryMetadataModel.key == receipt.cao_key,
            MemoryMetadataModel.scope == receipt.scope,
            MemoryMetadataModel.source_kind == "native",
        )
        query = (
            query.filter(MemoryMetadataModel.scope_id == logical_scope_id)
            if logical_scope_id is not None
            else query.filter(MemoryMetadataModel.scope_id.is_(None))
        )
        if query.one_or_none() is None:
            return "native_row_missing"
        return None

    @staticmethod
    def _edge_restore_maps(
        receipt: Any,
    ) -> tuple[dict[str, str], dict[str, tuple[str, str, str, str, str, str]]]:
        from cli_agent_orchestrator.services.vault.migrate import parse_edge_snapshot

        snapshots = parse_edge_snapshot(receipt.superseded_edges)
        restore = {item["id"]: item["prior_status"] for item in snapshots}
        expect = {
            item["id"]: (
                item["scope"],
                item["scope_id"],
                item["source_key"],
                item["target_key"],
                item["type"],
                item["origin"],
            )
            for item in snapshots
        }
        return restore, expect

    def _reconcile_migration_receipt(
        self,
        receipt_id: str,
        *,
        apply: bool,
    ) -> RepairReport:
        from cli_agent_orchestrator.clients.database import VaultMigrationReceiptModel
        from cli_agent_orchestrator.services.memory_relationship_service import (
            EdgeSnapshotDriftError,
            MemoryRelationshipService,
        )

        relationships = MemoryRelationshipService()
        audit_sink: list[Any] = []
        with self._get_db_session() as db:
            with db.begin():
                receipt = db.get(VaultMigrationReceiptModel, receipt_id)
                if receipt is None:
                    raise MigrationReceiptNotFoundError(
                        f"migration receipt not found: {receipt_id!r}"
                    )
                if receipt.status != "active":
                    record = self._migration_rollback_record(
                        receipt,
                        action=RepairAction.CONFLICT,
                        status="skipped",
                        reason="receipt_not_active",
                    )
                    return RepairReport((record,), applied=apply)
                try:
                    restore, expect = self._edge_restore_maps(receipt)
                except ValueError:
                    record = self._migration_rollback_record(
                        receipt,
                        action=RepairAction.CONFLICT,
                        status="skipped",
                        reason="edge_snapshot_invalid",
                    )
                    return RepairReport((record,), applied=apply)
                reason = self._migration_source_reason(db, receipt)
                if reason is None:
                    drift = relationships.preflight_edge_identities(
                        expect,
                        require_status="superseded",
                        db=db,
                    )
                    if drift:
                        reason = drift[sorted(drift)[0]]
                if reason is not None:
                    record = self._migration_rollback_record(
                        receipt,
                        action=RepairAction.CONFLICT,
                        status="skipped",
                        reason=reason,
                    )
                    return RepairReport((record,), applied=apply)
                if not apply:
                    record = self._migration_rollback_record(
                        receipt,
                        action=RepairAction.MIGRATION_ROLLBACK,
                        status="planned",
                    )
                    return RepairReport((record,), applied=False)
                try:
                    relationships.restore_statuses(
                        restore,
                        expect=expect,
                        require_status="superseded",
                        db=db,
                        audit_sink=audit_sink,
                    )
                except EdgeSnapshotDriftError as exc:
                    reason = exc.reasons[sorted(exc.reasons)[0]]
                    record = self._migration_rollback_record(
                        receipt,
                        action=RepairAction.CONFLICT,
                        status="skipped",
                        reason=reason,
                    )
                    return RepairReport((record,), applied=True)
                receipt.status = "rolled_back"
            for emit_audit in audit_sink:
                emit_audit()
            record = self._migration_rollback_record(
                receipt,
                action=RepairAction.MIGRATION_ROLLBACK,
                status="repaired",
            )
        return RepairReport((record,), applied=True)

    def _migration_receipt_findings(self) -> tuple[RepairRecord, ...]:
        """Report active receipt drift without selecting or mutating a receipt."""
        from cli_agent_orchestrator.clients.database import VaultMigrationReceiptModel
        from cli_agent_orchestrator.services.memory_relationship_service import (
            MemoryRelationshipService,
        )

        records: list[RepairRecord] = []
        relationships = MemoryRelationshipService()
        with self._get_db_session() as db:
            receipts = (
                db.query(VaultMigrationReceiptModel)
                .filter(VaultMigrationReceiptModel.status == "active")
                .order_by(VaultMigrationReceiptModel.receipt_id)
                .all()
            )
            for receipt in receipts:
                try:
                    _restore, expect = self._edge_restore_maps(receipt)
                except ValueError:
                    records.append(
                        self._migration_rollback_record(
                            receipt,
                            action=RepairAction.CONFLICT,
                            status="unchanged",
                            reason="edge_snapshot_invalid",
                        )
                    )
                    continue
                source_reason = self._migration_source_reason(db, receipt)
                if source_reason is not None:
                    records.append(
                        self._migration_rollback_record(
                            receipt,
                            action=RepairAction.CONFLICT,
                            status="unchanged",
                            reason=source_reason,
                        )
                    )
                    continue
                drift = relationships.preflight_edge_identities(
                    expect,
                    require_status="superseded",
                    db=db,
                )
                for edge_id in sorted(drift):
                    records.append(
                        self._migration_rollback_record(
                            receipt,
                            action=RepairAction.CONFLICT,
                            status="unchanged",
                            reason=drift[edge_id],
                        )
                    )
        return tuple(records)

    def reconcile(
        self,
        *,
        apply: bool = False,
        receipt_id: Optional[str] = None,
        add_headings: bool = False,
    ) -> RepairReport:
        """Plan by default; mutate only when explicitly requested.

        ``apply=True`` is the explicit ``cao memory repair --apply``
        invocation, so the same-run index creation is strict — a failure
        there must surface rather than be logged at debug. The startup path
        calls ``apply()`` directly and keeps the fail-soft default.
        """
        if receipt_id is not None:
            return self._reconcile_migration_receipt(receipt_id, apply=apply)
        if not apply:
            report = self.plan()
            return RepairReport(
                records=report.records + self._migration_receipt_findings(),
                applied=False,
            )
        self._strict_index = True
        try:
            report = self.apply(add_headings=add_headings)
            return RepairReport(
                records=report.records + self._migration_receipt_findings(),
                applied=True,
            )
        finally:
            self._strict_index = False


def reconcile_memory_startup() -> Optional[RepairReport]:
    """Apply bounded startup repair unless memory is disabled."""
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    if not is_memory_enabled():
        return None
    return MemoryReconciliationService().apply()
