"""Opt-in: name the notes that already say nearly what a new note says (#1335)."""

import asyncio
import logging
import re
import threading
from concurrent.futures import Future
from typing import TYPE_CHECKING, Optional

from cli_agent_orchestrator.models.memory import Memory, SimilarMemory

if TYPE_CHECKING:
    from cli_agent_orchestrator.services.memory_service import MemoryService

logger = logging.getLogger(__name__)

MAX_SIMILAR = 3
HOOK_CHARS = 160
CANDIDATES = 20
# At 1,073 notes the search took 0.17 s (median), 0.43 s at most.
SEARCH_SECONDS = 2.0
# Sørensen–Dice over the distinct words of key and content. On a store of 1,073 notes, 10% had
# another note at or above 0.40, and 22% at or above 0.35.
MIN_SIMILARITY = 0.40
MIN_SHARED_WORDS = 4
# Held while a search runs, also after its time limit: at most one per process.
_running = threading.Lock()
_WORD = re.compile(r"[^\W_]+")


def _words(memory: Memory) -> set[str]:
    """Distinct words, without the short ones: two short notes can share only filler."""
    words = _WORD.findall(f"{memory.key} {memory.content}".lower())
    return {word for word in words if len(word) > 3 or word.isdigit()}


def _hook(content: str) -> str:
    line = " ".join(content.split())
    return line if len(line) <= HOOK_CHARS else line[: HOOK_CHARS - 1].rstrip() + "…"


async def find_similar(
    service: "MemoryService", stored: Memory, terminal_context: Optional[dict]
) -> list[SimilarMemory]:
    """Notes in the new note's scope that its writer could have updated instead.

    The note is already saved, so a search that fails or takes too long only gives no
    list. It reads every note of the scope, so it runs in a thread. While one search
    runs, another new note gets no list.
    """
    from cli_agent_orchestrator.services.settings_service import is_memory_store_similar_enabled

    if stored.action != "created" or not is_memory_store_similar_enabled():
        return []
    try:
        if not _running.acquire(blocking=False):
            logger.info("No similar notes: another search is still running")
            return []
        search = _start_search(service, stored, terminal_context)
        return await asyncio.wait_for(asyncio.wrap_future(search), SEARCH_SECONDS)
    except Exception:
        logger.warning("No similar notes: the search failed or took too long", exc_info=True)
        return []


def _start_search(
    service: "MemoryService", stored: Memory, terminal_context: Optional[dict]
) -> "Future[list[SimilarMemory]]":
    """Start the search in its own daemon thread; the caller holds ``_running``.

    Not ``asyncio.to_thread``: a stuck search would take a worker of the shared pool, and
    a pool's threads are waited for at shutdown.
    """
    result: Future[list[SimilarMemory]] = Future()
    result.set_running_or_notify_cancel()  # a timeout can no longer cancel it

    def work() -> None:
        try:
            try:
                found = _search(service, stored, terminal_context)
            finally:
                _running.release()  # before the reply, or the next note would get no list
        except BaseException as error:
            result.set_exception(error)
        else:
            result.set_result(found)

    try:
        threading.Thread(target=work, name="memory-similar", daemon=True).start()
    except BaseException:
        _running.release()
        raise
    return result


def _search(
    service: "MemoryService", stored: Memory, terminal_context: Optional[dict]
) -> list[SimilarMemory]:
    """The candidates come from ``recall()``: the caller learns of no note it could not recall."""
    from cli_agent_orchestrator.services.settings_service import get_approved_note_rulings

    words = _words(stored)
    candidates = asyncio.run(
        service.recall(
            query=" ".join(sorted(words)),
            scope=stored.scope,
            limit=CANDIDATES,
            terminal_context=terminal_context,
            search_mode="bm25",
            record_access=False,
            include_v2_fields=False,
        )
    )
    superseded, failed = service._superseded_keys_with_status(candidates)
    if failed:
        raise RuntimeError("superseded notes could not be looked up")
    # A store to one of these keys is refused, so it is no alternative to a new note.
    unusable = {stored.key, *get_approved_note_rulings()}
    ranked: list[tuple[float, Memory]] = []
    for memory in candidates:
        # An update without ``kind`` keeps the old one: a fact saved to a state note
        # would never be injected.
        if (
            memory.key in unusable
            or (memory.kind == "state") != (stored.kind == "state")
            or service._is_superseded(memory, superseded)
        ):
            continue
        other = _words(memory)
        shared = len(words & other)
        similarity = 2 * shared / (len(words) + len(other))
        if shared >= MIN_SHARED_WORDS and similarity >= MIN_SIMILARITY:
            ranked.append((similarity, memory))
    ranked.sort(key=lambda item: (-item[0], item[1].key))
    return [
        SimilarMemory(key=memory.key, hook=_hook(memory.content))
        for _, memory in ranked[:MAX_SIMILAR]
    ]
