"""Poll provider transcripts into ``agent_usage``."""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.services import data_foundation
from cli_agent_orchestrator.services.usage_reader import claude_code

logger = logging.getLogger(__name__)

# A pass overlaps the previous one, for lines a CLI flushes while it exits.
ENDED_OVERLAP = timedelta(minutes=1)


class UsagePoller:
    """Reads every open launch, and each one that ended since the last pass.

    There is no teardown hook: a transcript outlives its terminal, so the pass
    after the end is the final read. A new poller doesn't know what was read, so
    its first pass covers every launch that retention still keeps.
    """

    def __init__(self) -> None:
        self._last_pass: Optional[datetime] = None
        # Only saves re-reading. ``agent_usage.source_offset`` is the durable position.
        self._offsets: Dict[Tuple[int, str], int] = {}
        # What the last pass could not read, by launch and path ("" is the whole launch).
        # Those launches are read again, and each failure is logged once.
        self._failed: Set[Tuple[int, str]] = set()
        self._stopping = threading.Event()

    def stop(self) -> None:
        """Make a running pass return before its next file. Safe from any thread."""
        self._stopping.set()

    def run_once(self) -> None:
        started = datetime.now(timezone.utc)
        # Never past the retention window: a pruned launch must not be read again.
        cutoff = data_foundation.usage_cutoff() or datetime.min.replace(tzinfo=timezone.utc)
        recent = cutoff
        if self._last_pass is not None:
            recent = max(cutoff, self._last_pass - ENDED_OVERLAP)
        retry = {launch_id for launch_id, _ in self._failed}
        launches = [
            launch
            for launch in database.list_usage_launches(
                ProviderType.CLAUDE_CODE.value, cutoff if retry else recent
            )
            if launch.ended_at is None or launch.ended_at >= recent or launch.launch_id in retry
        ]
        index = claude_code.index_transcripts() if launches else {}
        failed: Set[Tuple[int, str]] = set()
        for launch in launches:
            try:
                paths = [
                    path
                    for transcript in index.get(launch.provider_session_id, [])
                    for path in claude_code.session_files(transcript)
                ]
            except Exception as e:
                self._note_failure(failed, launch, "", e)
                continue
            for path in paths:
                if self._stopping.is_set():
                    return
                try:
                    self._read_file(launch, path, started)
                except Exception as e:
                    self._note_failure(failed, launch, str(path), e)
        current = {launch.launch_id for launch in launches}
        self._offsets = {k: v for k, v in self._offsets.items() if k[0] in current}
        self._failed = failed
        self._last_pass = started

    def _note_failure(
        self,
        failed: Set[Tuple[int, str]],
        launch: database.UsageLaunch,
        path: str,
        error: Exception,
    ) -> None:
        key = (launch.launch_id, path)
        failed.add(key)
        if key not in self._failed:
            logger.warning(f"Usage read failed for launch {launch.launch_id}, will retry: {error}")

    def _read_file(self, launch: database.UsageLaunch, path: Path, before: datetime) -> None:
        key = (launch.launch_id, str(path))
        offset = self._offsets.get(key)
        if offset is None:
            offset = database.get_usage_offsets(launch.launch_id).get(str(path), 0)
        if path.stat().st_size <= offset:
            return
        result = claude_code.read(path, offset, launch.owns, before)
        if result.rows:
            database.record_agent_usage(launch, result.rows)
        self._offsets[key] = result.offset
        if result.malformed:
            logger.warning(
                f"Skipped {result.malformed} unreadable usage lines for launch {launch.launch_id}"
            )


async def usage_poll_daemon() -> None:
    """Run a pass every ``data_foundation.usage.poll_seconds``; ``0`` pauses reading.

    Cancelling it stops a running pass and waits for its thread, so nothing is
    written after the server lock is released.
    """
    poller = UsagePoller()
    while True:
        seconds = data_foundation.usage_poll_seconds()
        if seconds:
            running = asyncio.ensure_future(asyncio.to_thread(poller.run_once))
            try:
                await asyncio.shield(running)
            except asyncio.CancelledError:
                poller.stop()
                await asyncio.gather(running, return_exceptions=True)
                raise
            except Exception as e:
                logger.warning(f"Usage poll failed: {e}")
        await asyncio.sleep(seconds or data_foundation.DEFAULT_USAGE_POLL_SECONDS)
