"""Deterministic, read-only-to-source memory consolidation for the future workflow."""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import sqlite3
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import create_engine

from cli_agent_orchestrator.clients.database import create_legacy_orm_tables
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.memory_eval_scoring import score_recall
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

_RUN = re.compile(r"dream-\d{8}T\d{6}Z-[a-f0-9]{8}\Z")
_LINK = re.compile(r"\[\[([^\]|#]+)([^\]]*)\]\]")
_DATE = re.compile(r"^## \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", re.M)
_EPISODE = re.compile(r"^(.+?)-(?:phase)?(\d{1,3})$")
_HOST_PATH = re.compile(r"(?<!\w)(?:/home/|/Users/|~/)[\w/.-]+")


@dataclass(frozen=True)
class DreamChange:
    kind: str
    key: str
    evidence: str
    content: str
    targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeferredFinding:
    kind: str
    key: str
    evidence: str


@dataclass(frozen=True)
class Snapshot:
    root: Path
    candidate_dir: Path
    original_dir: Path
    database: Path
    scope: str
    scope_id: str | None
    context: dict[str, str]
    sort_by: str
    probes: tuple[tuple[str, str], ...]
    multihop: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class Undo:
    backup: Path


@dataclass(frozen=True)
class GateResult:
    approved: tuple[DreamChange, ...]
    blocked: tuple[DreamChange, ...]
    before: dict[str, float]
    after: dict[str, float]
    reason: str | None = None


@dataclass(frozen=True)
class DreamReport:
    snapshot: Snapshot
    gate: GateResult
    counts: dict[str, int]
    deferred: tuple[DeferredFinding, ...]


def _service(snapshot: Snapshot) -> MemoryService:
    return MemoryService(
        base_dir=snapshot.candidate_dir / "memory",
        db_engine=create_engine(f"sqlite:///{snapshot.database}"),
    )


def _rows(database: Path, scope: str, scope_id: str | None) -> list[sqlite3.Row]:
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            "SELECT * FROM memory_metadata WHERE scope=? AND scope_id IS ? "
            "AND source_kind='native' ORDER BY key",
            (scope, scope_id),
        ).fetchall()


def _safe_file(path: Path, base: Path) -> Path:
    if path.is_symlink() or not path.is_file() or base.resolve() not in path.resolve().parents:
        raise ValueError("memory snapshot refuses a missing or escaping file")
    return path


def _source_path(
    source: MemoryService, scope: str, scope_id: str | None, key: str, stored: str
) -> Path | None:
    expected = source.get_wiki_path(scope, scope_id, key)
    path = Path(stored)
    if path.parent == expected.parent and path.name == f"{key}.md" and path.exists():
        return _safe_file(path, source.base_dir)
    if expected.exists():
        return _safe_file(expected, source.base_dir)
    return None


def _scope_fingerprint(
    source: MemoryService, scope: str, scope_id: str | None, database: Path
) -> str:
    digest = hashlib.sha256()
    with closing_transaction(
        sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    ) as reader:
        for table in ("memory_metadata", "memory_relationships"):
            rows = reader.execute(
                f"SELECT * FROM {table} WHERE scope=? AND scope_id IS ? ORDER BY rowid",
                (scope, scope_id if table == "memory_metadata" else scope_id or ""),
            ).fetchall()
            digest.update(repr(rows).encode())
    for row in _rows(database, scope, scope_id):
        digest.update(row["key"].encode())
        path = _source_path(source, scope, scope_id, row["key"], row["file_path"])
        if path is not None:
            digest.update(path.read_bytes())
        else:
            digest.update(b"missing")
    return digest.hexdigest()


def snapshot_scope(
    source: MemoryService,
    scope: str,
    scope_id: str | None,
    staging_root: Path,
    source_database: Path,
    *,
    context: dict[str, str] | None = None,
    sort_by: str = "recency",
) -> Snapshot:
    """Read only the chosen scope's native notes and rows through SQLite mode=ro."""
    from cli_agent_orchestrator.clients.schema_migrations import connect_checked

    if scope not in {"global", "project"} or (scope == "project" and not scope_id):
        raise ValueError("dream supports a resolved global or project scope")
    if staging_root.is_symlink():
        raise ValueError("staging root cannot be a symlink")
    if (
        staging_root.resolve() == source.base_dir.resolve()
        or source.base_dir.resolve() in staging_root.resolve().parents
    ):
        raise ValueError("staging root must be outside the source memory tree")
    staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    run = staging_root / f"dream-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    run.mkdir(mode=0o700)
    (run / ".dream-owner").write_text("dream-v1\n", encoding="utf-8")
    candidate = run / "candidate"
    candidate.mkdir()
    database = candidate / "db.sqlite"
    engine = create_engine(f"sqlite:///{database}")
    create_legacy_orm_tables(engine)
    engine.dispose()
    target_service = MemoryService(
        base_dir=candidate / "memory", db_engine=create_engine(f"sqlite:///{database}")
    )
    records: list[dict] = []
    with closing_transaction(connect_checked(source_database, mode="ro")) as reader:
        reader.row_factory = sqlite3.Row
        for table in ("memory_metadata", "memory_relationships"):
            if table == "memory_metadata":
                query = "SELECT * FROM memory_metadata WHERE scope=? AND scope_id IS ? AND source_kind='native' ORDER BY key"
                params = (scope, scope_id)
            else:
                query = "SELECT * FROM memory_relationships WHERE scope=? AND scope_id=? ORDER BY source_key,target_key"
                params = (scope, scope_id or "")
            fetched = [dict(row) for row in reader.execute(query, params)]
            if table == "memory_metadata":
                records = [
                    row
                    for row in fetched
                    if _source_path(source, scope, scope_id, row["key"], row["file_path"])
                    is not None
                ]
                fetched = records
            else:
                keys = {row["key"] for row in records}
                fetched = [
                    row
                    for row in fetched
                    if row["source_key"] in keys and row["target_key"] in keys
                ]
            with closing_transaction(sqlite3.connect(database)) as writer:
                for record in fetched:
                    if table == "memory_metadata":
                        path = _source_path(
                            source, scope, scope_id, record["key"], record["file_path"]
                        )
                        assert path is not None
                        output = candidate / "memory" / path.relative_to(source.base_dir)
                        output.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(path, output)
                        record["file_path"] = str(output)
                    # The scratch database uses the version 1 definitions.
                    columns = tuple(
                        key for key in record if key not in ("tenant_id", "owner_principal_id")
                    )
                    writer.execute(
                        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                        tuple(record[key] for key in columns),
                    )
    for row in records:
        target_service._update_index(
            scope,
            scope_id,
            row["key"],
            row["memory_type"],
            row["tags"],
            Path(row["file_path"]).read_text(encoding="utf-8"),
            row["updated_at"] or "",
            "add",
        )
    target_service._db_engine.dispose()
    original = run / "original"
    shutil.copytree(candidate, original)
    with closing_transaction(sqlite3.connect(original / "db.sqlite")) as connection:
        connection.execute(
            "UPDATE memory_metadata SET file_path=replace(file_path, ?, ?)",
            (str(candidate / "memory"), str(original / "memory")),
        )
    probes = tuple(
        (" ".join(row["key"].split("-")), row["key"])
        for row in sorted(
            (row for row in records if len(row["key"].split("-")) > 1),
            key=lambda item: hashlib.sha256(item["key"].encode()).digest(),
        )[:3]
    )
    with closing_transaction(sqlite3.connect(database)) as connection:
        graph: dict[str, set[str]] = defaultdict(set)
        for source_key, target_key in connection.execute(
            "SELECT source_key,target_key FROM memory_relationships WHERE status='active'"
        ):
            graph[source_key].add(target_key)
    multihop = tuple(
        (" ".join(key.split("-")), tuple(sorted(targets)))
        for key, targets in sorted(graph.items())
        if len(targets) >= 2
    )
    return Snapshot(
        run,
        candidate,
        original,
        database,
        scope,
        scope_id,
        context or {},
        sort_by,
        probes,
        multihop,
    )


def find_changes(snapshot: Snapshot) -> list[DreamChange]:
    """Propose only unambiguous, reproducible changes from the staged snapshot."""
    service = _service(snapshot)
    rows = _rows(snapshot.database, snapshot.scope, snapshot.scope_id)
    keys = {row["key"] for row in rows}
    changes: list[DreamChange] = []
    duplicates: dict[str, list[str]] = defaultdict(list)
    episodes: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        key = row["key"]
        path = Path(row["file_path"])
        text = path.read_text(encoding="utf-8")
        if service._parse_wiki_file(path, text, dict(row)) is None:
            timestamp = str(row["updated_at"] or row["created_at"] or "2020-01-01T00:00:00Z")
            timestamp = timestamp[:19].replace(" ", "T") + "Z"
            heading = f"## {timestamp}"
            if "\n## " in text:
                fixed = re.sub(r"(?m)^## [^\n]*$", heading, text, count=1)
            else:
                fixed = text.rstrip() + f"\n\n{heading}\n"
            changes.append(DreamChange("heading", key, "note is invisible to parser", fixed))

        def repoint(match: re.Match[str]) -> str:
            raw = match.group(1)
            if raw.startswith(("/", "./", "../")) or (
                match.start() > 0 and text[match.start() - 1] == "!"
            ):
                return match.group()
            try:
                canonical = service._sanitize_key(
                    re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
                )
            except ValueError:
                return match.group()
            if canonical in keys and canonical != raw.strip() and canonical != key:
                return f"[[{canonical}{match.group(2)}]]"
            return match.group()

        rewritten = _LINK.sub(repoint, text)
        if rewritten != text:
            changes.append(
                DreamChange("link_repoint", key, "unique canonical target in same scope", rewritten)
            )
        host = _HOST_PATH.search(text)
        if host and "<!-- applies_to: " not in text:
            marker = f"<!-- applies_to: {host.group()} -->\n"
            changes.append(
                DreamChange("host_applies_to", key, "host-local path in note", marker + text)
            )

        body = _DATE.split(text, maxsplit=1)[-1].strip()
        if len(body) >= 30 and body != text.strip():
            duplicates[body].append(key)
        issue = re.search(r"(?:^|-)(\d{3,5})(?:-|$)", key) if re.search(r"-phase\d+", key) else None
        episode = _EPISODE.fullmatch(key)
        if issue:
            episodes[f"issue-{issue.group(1)}"].append(key)
        elif episode:
            episodes[episode.group(1)].append(key)
        elif re.fullmatch(r"s\d+-[a-z0-9-]+", key):
            episodes[key.split("-", 1)[1]].append(key)

    for body, members in sorted(duplicates.items()):
        if len(members) > 1:
            identifier = hashlib.sha256("\0".join(sorted(members)).encode()).hexdigest()[:12]
            key = f"dream-merged-{identifier}"
            if key not in keys:
                changes.append(
                    DreamChange(
                        "duplicate_merge",
                        key,
                        "identical note bodies",
                        body,
                        tuple(sorted(members)),
                    )
                )
    for family, members in sorted(episodes.items()):
        if len(members) > 1:
            identifier = hashlib.sha256(family.encode()).hexdigest()[:10]
            key = f"dream-episode-{family[:32]}-{identifier}"
            changes.append(
                DreamChange(
                    "episode_group",
                    key,
                    "dated suffix chain",
                    "Episode: " + family,
                    tuple(sorted(members)),
                )
            )
    service._db_engine.dispose()
    return sorted(changes, key=lambda change: (change.kind, change.key))


def find_deferred(snapshot: Snapshot) -> tuple[DeferredFinding, ...]:
    """Report possible work with no deterministic, unambiguous rewrite."""
    rows = _rows(snapshot.database, snapshot.scope, snapshot.scope_id)
    keys = {row["key"] for row in rows}
    variants: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    deferred = []
    for row in rows:
        key = row["key"]
        text = Path(row["file_path"]).read_text(encoding="utf-8")
        for match in _LINK.finditer(text):
            raw = match.group(1)
            if raw.startswith(("/", "./", "../")) or (
                match.start() > 0 and text[match.start() - 1] == "!"
            ):
                continue
            canonical = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
            if canonical and canonical not in keys:
                deferred.append(DeferredFinding("unresolved_link", key, "no unique scope target"))
        body = _DATE.split(text, maxsplit=1)[-1].strip()
        if len(body) >= 30 and body != text.strip():
            variants[" ".join(body.casefold().split())][body].add(key)
    for family in variants.values():
        if len(family) > 1:
            deferred.append(
                DeferredFinding(
                    "possible_duplicate",
                    sorted(set().union(*family.values()))[0],
                    "nonidentical bodies",
                )
            )
    return tuple(sorted(deferred, key=lambda item: (item.kind, item.key)))


def apply_to_staging(snapshot: Snapshot, change: DreamChange) -> Undo:
    """Apply one change on the candidate only, preserving a byte-exact inverse."""
    backup = snapshot.root / f"undo-{uuid.uuid4().hex}"
    shutil.copytree(snapshot.candidate_dir, backup)
    service = _service(snapshot)
    try:
        if change.kind in {"heading", "link_repoint", "host_applies_to"}:
            path = next(
                (
                    Path(row["file_path"])
                    for row in _rows(snapshot.database, snapshot.scope, snapshot.scope_id)
                    if row["key"] == change.key
                ),
                None,
            )
            if path is None or not path.is_file() or path.is_symlink():
                raise ValueError("missing or unsafe staged note")
            existing = path.read_text(encoding="utf-8")
            content = change.content
            heading_match = _DATE.search(content) if change.kind == "heading" else None
            if heading_match is not None:
                heading = heading_match.group()
                content = (
                    re.sub(r"(?m)^## [^\n]*$", heading, existing, count=1)
                    if "\n## " in existing
                    else existing.rstrip() + f"\n\n{heading}\n"
                )
            elif change.kind == "host_applies_to":
                marker = content.split("\n", 1)[0]
                content = existing if marker in existing else marker + "\n" + existing
            elif change.kind == "link_repoint":
                canonical_targets = set(_LINK.findall(content))
                canonical_keys = {target for target, _suffix in canonical_targets}

                def repoint(match: re.Match[str]) -> str:
                    if match.group(1).startswith(("/", "./", "../")) or (
                        match.start() > 0 and existing[match.start() - 1] == "!"
                    ):
                        return match.group()
                    canonical = re.sub(r"[^a-z0-9]+", "-", match.group(1).lower()).strip("-")
                    if canonical in canonical_keys and canonical != match.group(1):
                        return f"[[{canonical}{match.group(2)}]]"
                    return match.group()

                content = _LINK.sub(repoint, existing)
            path.write_text(content, encoding="utf-8")
        elif change.kind in {"duplicate_merge", "episode_group"} and change.targets:
            if not set(change.targets) <= {
                row["key"] for row in _rows(snapshot.database, snapshot.scope, snapshot.scope_id)
            }:
                raise ValueError("missing family member")
            path = service.get_wiki_path(snapshot.scope, snapshot.scope_id, change.key)
            if path.exists():
                raise ValueError("generated key already exists")
            path.parent.mkdir(parents=True, exist_ok=True)
            timestamp = "2020-01-01T00:00:00Z"
            path.write_text(
                f"# {change.key}\n\n## {timestamp}\n\n{change.content}\n", encoding="utf-8"
            )
            service._upsert_metadata(
                change.key,
                "project",
                snapshot.scope,
                snapshot.scope_id,
                str(path),
                "dream",
                None,
                None,
                0,
            )
            service._update_index(
                snapshot.scope,
                snapshot.scope_id,
                change.key,
                "project",
                "dream",
                change.content,
                timestamp,
                "add",
            )
            from cli_agent_orchestrator.services.memory_relationship_service import (
                MemoryRelationshipService,
            )

            class StagedRelationships(MemoryRelationshipService):
                def _audit(self, action: str, row: Any) -> None:
                    pass

            edges = StagedRelationships(service._db_session_factory)
            for target in change.targets:
                source_key, target_key, edge_type = (
                    (change.key, target, "derived_from")
                    if change.kind == "duplicate_merge"
                    else (target, change.key, "part_of")
                )
                edges.create(
                    snapshot.scope, snapshot.scope_id, source_key, target_key, edge_type, "dream"
                )
        else:
            raise ValueError("unsupported dream change")
    except Exception:
        service._db_engine.dispose()
        undo_staging(snapshot, Undo(backup))
        raise
    service._db_engine.dispose()
    return Undo(backup)


def undo_staging(snapshot: Snapshot, undo: Undo) -> None:
    if undo.backup.parent != snapshot.root or not undo.backup.name.startswith("undo-"):
        raise ValueError("undo is not owned by this run")
    shutil.rmtree(snapshot.candidate_dir)
    shutil.copytree(undo.backup, snapshot.candidate_dir)
    shutil.rmtree(undo.backup)


def _score(snapshot: Snapshot) -> dict[str, float]:
    service = _service(snapshot)
    try:
        return asyncio.run(
            score_recall(
                service,
                snapshot.probes,
                scope=snapshot.scope,
                context=snapshot.context,
                sort_by=snapshot.sort_by,
                multihop_probes=snapshot.multihop,
            )
        )
    finally:
        service._db_engine.dispose()


def gate_changes(
    snapshot: Snapshot,
    changes: list[DreamChange],
    scorer: Callable[[Snapshot], dict[str, float]] | None = None,
) -> GateResult:
    """Strictly reject each p@3 or available multi-hop regression; p@1 is reported."""
    evaluate = scorer or _score
    original = replace(
        snapshot, candidate_dir=snapshot.original_dir, database=snapshot.original_dir / "db.sqlite"
    )
    before = evaluate(original)
    if not before or "p3" not in before:
        raise ValueError("cannot gate without p@3 probes")
    if before["p3"] <= 0:
        return GateResult(
            (), tuple(changes), before, before, "baseline p@3 is zero; recall gate not measured"
        )
    approved: list[DreamChange] = []
    blocked: list[DreamChange] = []
    current = before
    for change in changes:
        try:
            undo = apply_to_staging(snapshot, change)
        except ValueError as exc:
            if str(exc) != "generated key already exists":
                raise
            blocked.append(replace(change, evidence=f"{change.evidence}; {exc}"))
            continue
        try:
            after = evaluate(snapshot)
            gate_metrics = {"p3", "multihop_full"} & current.keys()
            if any(after[metric] < current[metric] for metric in gate_metrics):
                undo_staging(snapshot, undo)
                blocked.append(change)
            else:
                shutil.rmtree(undo.backup)
                approved.append(change)
                current = after
        except Exception:
            if undo.backup.exists():
                undo_staging(snapshot, undo)
            raise
    return GateResult(tuple(approved), tuple(blocked), before, current)


def sweep_staging(root: Path, retention_days: int) -> int:
    """Remove only old, real dream-run directories by exact owned path."""
    settings_service.validate_dream_retention_days(retention_days)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid dream staging root")
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    deleted = 0
    for path in root.iterdir():
        if (
            path.is_symlink()
            or not path.is_dir()
            or not _RUN.fullmatch(path.name)
            or (path / ".dream-owner").is_symlink()
            or not (path / ".dream-owner").is_file()
            or (path / ".dream-owner").read_text(encoding="utf-8") != "dream-v1\n"
        ):
            continue
        try:
            created = datetime.strptime(path.name[6:22], "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            continue
        if created >= cutoff:
            continue
        shutil.rmtree(path)
        deleted += 1
    return deleted


def run_dry_run(
    service: MemoryService,
    scope: str,
    scope_id: str | None,
    staging_root: Path,
    database: Path,
    *,
    context: dict[str, str] | None = None,
    sort_by: str = "recency",
    retention_days: int = 7,
    scorer: Callable[[Snapshot], dict[str, float]] | None = None,
) -> DreamReport:
    settings_service.validate_dream_retention_days(retention_days)
    if not settings_service.is_memory_enabled():
        raise ValueError("memory is disabled; cannot run dream dry run")
    if staging_root.is_dir():
        sweep_staging(staging_root, retention_days)
    before = _scope_fingerprint(service, scope, scope_id, database)
    snapshot = snapshot_scope(
        service, scope, scope_id, staging_root, database, context=context, sort_by=sort_by
    )
    changes = find_changes(snapshot)
    deferred = find_deferred(snapshot)
    result = gate_changes(snapshot, changes, scorer)
    if _scope_fingerprint(service, scope, scope_id, database) != before:
        raise ValueError("source memory changed during dream dry run")
    return DreamReport(snapshot, result, dict(Counter(change.kind for change in changes)), deferred)
