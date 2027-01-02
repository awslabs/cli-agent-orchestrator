"""Select local or remote CAO memory without changing local defaults."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from typing import Any, Literal, Optional

import requests

from cli_agent_orchestrator.constants import MCP_REQUEST_TIMEOUT
from cli_agent_orchestrator.models.memory import Memory, SupersededMemory
from cli_agent_orchestrator.security.auth import get_local_bearer
from cli_agent_orchestrator.services.elastic_worker_gateway import (
    elastic_worker_gateway_headers,
)
from cli_agent_orchestrator.services.memory_service import (
    VALID_SEARCH_MODES,
    ForgetResult,
    MemoryAmbiguousScopeError,
    MemoryNotFoundError,
    MemoryPartialWriteError,
    MemoryService,
)

logger = logging.getLogger(__name__)


def remote_memory_url() -> Optional[str]:
    value = os.environ.get("CAO_MEMORY_API_URL", "").strip()
    return value.rstrip("/") if value else None


def _headers() -> dict[str, str]:
    headers = elastic_worker_gateway_headers()
    token = get_local_bearer()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _timeout() -> float:
    return float(MCP_REQUEST_TIMEOUT)


def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    base_url = remote_memory_url()
    if not base_url:
        raise RuntimeError("CAO_MEMORY_API_URL is not configured")
    response = requests.post(
        f"{base_url}{path}",
        json=body,
        headers=_headers() or None,
        timeout=_timeout(),
    )
    if response.status_code >= 400:
        try:
            raw_error = response.json()
        except (TypeError, ValueError):
            raw_error = {}
        error: dict[str, Any] = raw_error if isinstance(raw_error, dict) else {}
        if error.get("error_kind") == MemoryPartialWriteError.error_kind:
            partial = error.get("partial_write")
            if isinstance(partial, dict):
                required = ("key", "scope", "file_path")
                if all(isinstance(partial.get(field), str) for field in required):
                    scope_id = partial.get("scope_id")
                    if scope_id is None or isinstance(scope_id, str):
                        partial_error = MemoryPartialWriteError(
                            key=partial["key"],
                            scope=partial["scope"],
                            scope_id=scope_id,
                            file_path=partial["file_path"],
                            completed_phases=(
                                partial["completed_phases"]
                                if isinstance(partial.get("completed_phases"), list)
                                and all(
                                    isinstance(phase, str) for phase in partial["completed_phases"]
                                )
                                else None
                            ),
                        )
                        if isinstance(partial.get("reverse_undo"), str):
                            partial_error.reverse_undo = partial["reverse_undo"]
                        if isinstance(partial.get("superseded"), list):
                            partial_error.superseded = [
                                SupersededMemory.model_validate(item)
                                for item in partial["superseded"]
                            ]
                        raise partial_error
        if path in {"/internal/memory/related", "/internal/memory/map"} and error.get(
            "error_kind"
        ) in {
            "not_found",
            "ambiguous_scope",
            "invalid_argument",
        }:
            return error
        if error.get("error_kind") == MemoryAmbiguousScopeError.error_kind:
            scopes = error.get("scopes")
            if isinstance(scopes, list) and all(isinstance(scope, str) for scope in scopes):
                raise MemoryAmbiguousScopeError(str(error.get("key", body.get("key", ""))), scopes)
        if error.get("error_kind") == MemoryNotFoundError.error_kind:
            raise MemoryNotFoundError(str(error.get("key", body.get("key", ""))))
    response.raise_for_status()
    result: dict[str, Any] = response.json()
    return result


async def store_memory(
    *,
    content: str,
    scope: str,
    memory_type: str,
    key: Optional[str],
    tags: str,
    terminal_context: Optional[dict[str, Any]],
    kind: Optional[str] = None,
):
    if not remote_memory_url():
        return await MemoryService().store(
            content=content,
            scope=scope,
            memory_type=memory_type,
            key=key,
            tags=tags,
            terminal_context=terminal_context,
            kind=kind,
        )
    payload = await asyncio.to_thread(
        _post,
        "/internal/memory/store",
        {
            "content": content,
            "scope": scope,
            "memory_type": memory_type,
            "key": key,
            "tags": tags,
            "terminal_context": terminal_context,
            "kind": kind,
        },
    )
    from cli_agent_orchestrator.models.memory import Memory, SimilarMemory, SupersededMemory

    memory = Memory.model_validate(payload["memory"])
    not_replaced = payload.get("not_replaced")
    if kind == "state" and isinstance(not_replaced, str) and not_replaced:
        memory.not_replaced = not_replaced
    elif kind is not None and memory.kind != kind:
        raise ValueError("remote memory owner does not support kind; note may have been stored")
    memory.action = payload.get("action")
    if isinstance(payload.get("superseded"), list):
        memory.superseded = [
            SupersededMemory.model_validate(item) for item in payload["superseded"]
        ]
    if isinstance(payload.get("similar"), list):
        try:
            memory.similar = [SimilarMemory.model_validate(item) for item in payload["similar"]]
        except ValueError:  # the note is saved; only this advice is unusable
            logger.warning("Ignoring a malformed list of similar notes from the memory owner")
    return memory


async def recall_memory(
    *,
    query: Optional[str],
    scope: Optional[str],
    memory_type: Optional[str],
    limit: int,
    terminal_context: Optional[dict[str, Any]],
    search_mode: Optional[str],
    sort_by: Optional[str],
    include_related: bool,
    detail: Literal["full", "snippet"] = "full",
):
    from cli_agent_orchestrator.services.settings_service import is_memory_recall_v2_fields_enabled

    if not remote_memory_url():
        return await MemoryService().recall(
            query=query,
            scope=scope,
            memory_type=memory_type,
            limit=limit,
            terminal_context=terminal_context,
            search_mode=search_mode,
            sort_by=sort_by,
            include_related=include_related,
            detail=detail,
        )
    body = {
        key: value
        for key, value in {
            "query": query,
            "scope": scope,
            "memory_type": memory_type,
            "limit": limit,
            "terminal_context": terminal_context,
            "search_mode": search_mode,
            "sort_by": sort_by,
            "include_related": include_related,
            "detail": detail if detail != "full" else None,
            "include_v2_fields": is_memory_recall_v2_fields_enabled(),
        }.items()
        if value is not None
    }
    payload = await asyncio.to_thread(
        _post,
        "/internal/memory/recall",
        body,
    )
    from cli_agent_orchestrator.models.memory import Memory

    memories = []
    for item in payload["memories"]:
        memory = Memory.model_validate(item)
        memory.v2_fields_present = "fact_date" in item
        memories.append(memory)
    return memories


async def get_memory(
    *,
    key: str,
    scope: Optional[str],
    include_history: bool,
    max_chars: int,
    terminal_context: Optional[dict[str, Any]],
    record_access: bool = True,
) -> dict[str, Any]:
    if not remote_memory_url():
        return await MemoryService().get_memory(
            key=key,
            scope=scope,
            include_history=include_history,
            max_chars=max_chars,
            terminal_context=terminal_context,
            record_access=record_access,
        )
    payload = await asyncio.to_thread(
        _post,
        "/internal/memory/get",
        {
            key_: value
            for key_, value in {
                "key": key,
                "scope": scope,
                "include_history": include_history,
                "max_chars": max_chars,
                "terminal_context": terminal_context,
                "record_access": False if not record_access else None,
            }.items()
            if value is not None
        },
    )
    result: dict[str, Any] = payload["memory"]
    return result


def opened_note_sink() -> Optional[list[Memory]]:
    """An empty list for ``MemoryService.get_memory(opened=...)``, or ``None`` when off."""
    from cli_agent_orchestrator.services.settings_service import is_memory_usage_receipt_enabled

    return [] if is_memory_usage_receipt_enabled() else None


async def record_opened(
    service: MemoryService,
    opened: list[Memory],
    reply: dict[str, Any],
    terminal_context: Optional[dict[str, Any]],
    *,
    origin: Literal["local", "remote"],
) -> None:
    """Record that an agent opened a note. Never raises and never changes ``reply``."""
    await _write_receipt(service, "opened", opened, reply, terminal_context, origin)


async def record_served(
    service: MemoryService,
    memories: list[Memory],
    reply: dict[str, Any],
    terminal_context: Optional[dict[str, Any]],
    *,
    origin: Literal["local", "remote"],
    query: Optional[str],
    mode: Optional[str],
    detail: str,
) -> None:
    """Record what a recall returned, if receipts are on. Never raises or changes ``reply``.

    Call it last, with the notes that are left after every filter.
    """
    from cli_agent_orchestrator.services.settings_service import is_memory_usage_receipt_enabled

    if is_memory_usage_receipt_enabled():
        await _write_receipt(
            service,
            "recall_served",
            memories,
            reply,
            terminal_context,
            origin,
            mode=mode if mode in VALID_SEARCH_MODES else "default",
            detail=detail,
            query=query,
        )


async def _write_receipt(
    service: MemoryService,
    kind: str,
    memories: list[Memory],
    reply: dict[str, Any],
    terminal_context: Optional[dict[str, Any]],
    origin: str,
    **asked: Optional[str],
) -> None:
    """Write one receipt off the event loop. Never raises.

    A forget that ran since the notes were read found no receipt to blank, so the receipt
    is checked again once it is written. That asks for the write lock only once, because
    the caller is waiting for the reply. For the same reason the receipt is dropped if no
    worker thread is free in time.
    """
    try:
        from cli_agent_orchestrator.services import memory_usage_receipt
    except Exception as exc:  # noqa: BLE001 — a receipt must not fail the read
        logger.warning("Memory usage receipts unavailable: %s", type(exc).__name__)
        return
    try:
        size = len(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        notes = [service._identity(memory) for memory in memories]

        turn = threading.Lock()  # taken by the write when it starts, or by giving up on it

        def write() -> None:
            if not turn.acquire(blocking=False):
                return
            memory_usage_receipt.record(
                kind,
                terminal_id=(terminal_context or {}).get("terminal_id"),
                origin=origin,
                notes=notes,
                result_bytes=size,
                **asked,
            )
            # The receipt names only the first NOTES_PER_EVENT notes; older receipts are
            # blanked by the forget itself.
            service._blank_usage_receipts(
                *notes[: memory_usage_receipt.NOTES_PER_EVENT], attempts=1
            )

        job = asyncio.ensure_future(asyncio.to_thread(write))
        done, _ = await asyncio.wait({job}, timeout=memory_usage_receipt.BUSY_TIMEOUT_MS / 1000)
        if not done and turn.acquire(blocking=False):
            raise TimeoutError
        await job
    except Exception as exc:  # noqa: BLE001 — a receipt must not fail the read
        memory_usage_receipt.count_lost(exc)


async def related_memory(
    *,
    key: str,
    scope: Optional[str],
    depth: int,
    types: Optional[list[str]],
    direction: str,
    limit: int,
    terminal_context: Optional[dict[str, Any]],
) -> dict[str, Any]:
    if not remote_memory_url():
        return await MemoryService().related(
            key,
            scope=scope,
            depth=depth,
            types=types,
            direction=direction,
            limit=limit,
            terminal_context=terminal_context,
        )
    body = {
        name: value
        for name, value in {
            "key": key,
            "scope": scope,
            "depth": depth,
            "types": types,
            "direction": direction,
            "limit": limit,
            "terminal_context": terminal_context,
        }.items()
        if value is not None
    }
    return await asyncio.to_thread(_post, "/internal/memory/related", body)


async def map_memory_entities(
    *,
    scope: Optional[str],
    entity_id: Optional[str],
    kind: Optional[str],
    limit: int,
    terminal_context: Optional[dict[str, Any]],
) -> dict[str, Any]:
    if not remote_memory_url():
        return await MemoryService().entity_map(
            scope=scope,
            entity_id=entity_id,
            kind=kind,
            limit=limit,
            terminal_context=terminal_context,
        )
    return await asyncio.to_thread(
        _post,
        "/internal/memory/map",
        {
            "scope": scope,
            "entity_id": entity_id,
            "kind": kind,
            "limit": limit,
            "terminal_context": terminal_context,
        },
    )


async def restore_memory(
    *,
    key: str,
    scope: str,
    terminal_context: Optional[dict[str, Any]],
    version: Optional[str] = None,
) -> dict[str, Any]:
    if not remote_memory_url():
        return await MemoryService().restore(
            key, scope=scope, terminal_context=terminal_context, version=version
        )
    body: dict[str, Any] = {"key": key, "scope": scope}
    if version is not None:
        body["version"] = version
    if terminal_context is not None:
        body["terminal_context"] = terminal_context
    return await asyncio.to_thread(_post, "/internal/memory/restore", body)


async def forget_memory(
    *,
    key: str,
    scope: str,
    terminal_context: Optional[dict[str, Any]],
) -> ForgetResult:
    if not remote_memory_url():
        return await MemoryService().forget(
            key=key,
            scope=scope,
            terminal_context=terminal_context,
        )
    payload = await asyncio.to_thread(
        _post,
        "/internal/memory/forget",
        {"key": key, "scope": scope, "terminal_context": terminal_context},
    )
    return ForgetResult(**payload["deleted"])


def memory_context_for_terminal(terminal_id: str, task_description: str = "") -> str:
    service = MemoryService()
    from cli_agent_orchestrator.services.settings_service import get_memory_injection_v2_settings

    v2 = get_memory_injection_v2_settings()["mode"] == "v2"
    if not remote_memory_url():
        if v2:
            return service.get_memory_context_v2_for_terminal(terminal_id, task_description[:1000])
        return service.get_curated_memory_context(
            terminal_id,
            task_description=task_description,
        )
    # The operator's local kill switch binds the remote owner too (#1071). This
    # is the single choke point for all five callers of this function
    # (terminal_service.inject_memory_context, frozen_run_memory._resolve_live,
    # and the claude_code/codex/kiro_cli memory plugins' post_create_terminal
    # hooks), so checking here rather than in each caller closes the gap for
    # all of them at once instead of relying on every caller to remember to.
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    if not is_memory_enabled():
        return ""
    terminal_context = service._get_terminal_context(terminal_id)
    if not terminal_context:
        return ""
    request = {"terminal_context": terminal_context, "budget_chars": 3000}
    if v2:
        request.update({"mode": "v2", "task_description": task_description[:1000]})
    payload = _post("/internal/memory/context", request)
    return str(payload.get("context", ""))


def memory_context_for_run(root: str) -> str:
    from cli_agent_orchestrator.services.settings_service import is_memory_enabled

    if not is_memory_enabled():
        return ""
    context = {"cwd": root}
    if not remote_memory_url():
        return MemoryService().get_memory_context(
            context, include_session_scope=False, include_agent_scope=False
        )
    payload = _post(
        "/internal/memory/context",
        {"terminal_context": context, "include_session_scope": False},
    )
    return str(payload.get("context", ""))
