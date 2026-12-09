"""Start-note eligibility for explicitly imported provider memory."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cli_agent_orchestrator.clients.database import MemoryMetadataModel

if TYPE_CHECKING:
    from cli_agent_orchestrator.models.memory import Memory
    from cli_agent_orchestrator.services.memory_service import MemoryService

logger = logging.getLogger(__name__)


def has_provider_import_tag(tags: str) -> bool:
    return "provider-import" in {tag.strip().lower() for tag in tags.split(",")}


def eligible_for_start_note(service: MemoryService, memory: Memory) -> bool:
    if not has_provider_import_tag(memory.tags):
        return True
    try:
        with service._get_db_session() as db:
            row = (
                db.query(MemoryMetadataModel)
                .filter(
                    MemoryMetadataModel.key == memory.key,
                    MemoryMetadataModel.scope == memory.scope,
                    MemoryMetadataModel.source_kind == "native",
                    (
                        MemoryMetadataModel.scope_id == memory.scope_id
                        if memory.scope_id is not None
                        else MemoryMetadataModel.scope_id.is_(None)
                    ),
                )
                .first()
            )
            return row is not None and (
                row.source_provider != "claude_code" or row.access_count > 0
            )
    except Exception:
        logger.warning("provider_import_eligibility_lookup_failed scope=%s", memory.scope)
        return False
