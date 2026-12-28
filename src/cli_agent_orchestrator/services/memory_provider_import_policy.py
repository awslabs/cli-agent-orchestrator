"""Start-note eligibility for explicitly imported provider memory."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from cli_agent_orchestrator.clients.database import MemoryMetadataModel
from cli_agent_orchestrator.services.memory_eligibility import EligibilityRequest, MemoryIdentity
from cli_agent_orchestrator.services.memory_kind import read_kind

if TYPE_CHECKING:
    from cli_agent_orchestrator.models.memory import Memory
    from cli_agent_orchestrator.services.memory_service import MemoryService

logger = logging.getLogger(__name__)
PROVIDER_IMPORT_MARKER = "<" + "!-- source-provider: claude_code -->"


def has_provider_import_tag(tags: str) -> bool:
    return "provider-import" in {tag.strip().lower() for tag in tags.split(",")}


def is_provider_import(tags: str, content: str) -> bool:
    return has_provider_import_tag(tags) and PROVIDER_IMPORT_MARKER in content.split("\n## ", 1)[0]


class CuratorStateSource:
    name = "kind.state"

    def __init__(self, service: MemoryService):
        self._service = service

    def is_enabled(self) -> bool:
        return True

    def excluded(
        self, request: EligibilityRequest, candidates: Sequence[MemoryIdentity]
    ) -> Mapping[MemoryIdentity, str]:
        excluded = {}
        for identity in candidates:
            if identity.source_kind != "native":
                continue
            try:
                path = self._service.get_wiki_path(identity.scope, identity.scope_id, identity.key)
                kind = read_kind(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                excluded[identity] = "state-unreadable"
                continue
            if kind == "state":
                excluded[identity] = "state-note"
        return excluded


class CuratorImportSource:
    name = "provider.import"

    def __init__(self, service: MemoryService):
        self._service = service

    def is_enabled(self) -> bool:
        return True

    def excluded(
        self, request: EligibilityRequest, candidates: Sequence[MemoryIdentity]
    ) -> Mapping[MemoryIdentity, str]:
        native = [identity for identity in candidates if identity.source_kind == "native"]
        if not native:
            return {}
        try:
            with self._service._get_db_session() as db:
                rows = (
                    db.query(MemoryMetadataModel)
                    .filter(MemoryMetadataModel.key.in_([identity.key for identity in native]))
                    .all()
                )
        except Exception:
            logger.warning("provider_import_curator_lookup_failed candidates=%d", len(native))
            return {identity: "lookup-failed" for identity in native}

        by_identity = {(row.key, row.scope, row.scope_id): row for row in rows}
        index_tags: dict[Path, dict[tuple[str, str, str | None], str]] = {}
        excluded = {}
        for identity in native:
            try:
                row = by_identity.get(identity[:3])
                if row is None:
                    index_path = self._service.get_index_path(identity.scope, identity.scope_id)
                    if index_path not in index_tags:
                        index_tags[index_path] = {
                            (entry["key"], entry["scope"], entry.get("scope_id")): entry["tags"]
                            for entry in self._service._parse_index(index_path)
                        }
                    tags = index_tags[index_path].get(identity[:3], "")
                    path = self._service.get_wiki_path(
                        identity.scope, identity.scope_id, identity.key
                    )
                    if not path.is_file():
                        excluded[identity] = "lookup-failed"
                        continue
                else:
                    tags = row.tags
                if not has_provider_import_tag(tags):
                    continue
                preamble = (
                    self._service.get_wiki_path(identity.scope, identity.scope_id, identity.key)
                    .read_text(encoding="utf-8")
                    .split("\n## ", 1)[0]
                )
                if is_provider_import(tags, preamble) and (
                    row is None or (row.source_provider == "claude_code" and row.access_count == 0)
                ):
                    excluded[identity] = "unused-import"
            except Exception:
                excluded[identity] = "lookup-failed"
        return excluded


def eligible_for_start_note(
    service: MemoryService, memory: Memory, scope_id: str | None = None
) -> bool:
    if not has_provider_import_tag(memory.tags):
        return True
    resolved_scope_id = scope_id if scope_id is not None else service._effective_scope_id(memory)
    try:
        if not is_provider_import(memory.tags, Path(memory.file_path).read_text(encoding="utf-8")):
            return True
        with service._get_db_session() as db:
            row = (
                db.query(MemoryMetadataModel)
                .filter(
                    MemoryMetadataModel.key == memory.key,
                    MemoryMetadataModel.scope == memory.scope,
                    MemoryMetadataModel.source_kind == "native",
                    (
                        MemoryMetadataModel.scope_id == resolved_scope_id
                        if resolved_scope_id is not None
                        else MemoryMetadataModel.scope_id.is_(None)
                    ),
                )
                .first()
            )
            return row is not None and (
                row.source_provider != "claude_code" or row.access_count > 0
            )
    except Exception:
        warned_scopes = getattr(service, "_provider_import_warning_scopes", None)
        if warned_scopes is None:
            warned_scopes = set()
            setattr(service, "_provider_import_warning_scopes", warned_scopes)
        if memory.scope not in warned_scopes:
            warned_scopes.add(memory.scope)
            logger.warning("provider_import_eligibility_lookup_failed scope=%s", memory.scope)
        return False
