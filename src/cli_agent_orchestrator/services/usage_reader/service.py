"""Poll provider transcripts into ``agent_usage``."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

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

    def run_once(self) -> None:
        started = datetime.now(timezone.utc)
        # Never past the retention window: a pruned launch must not be read again.
        ended_since = data_foundation.usage_cutoff() or datetime.min.replace(tzinfo=timezone.utc)
        if self._last_pass is not None:
            ended_since = max(ended_since, self._last_pass - ENDED_OVERLAP)
        launches = database.list_usage_launches(ProviderType.CLAUDE_CODE.value, ended_since)
        index = claude_code.index_transcripts() if launches else {}
        complete = True
        for launch in launches:
            try:
                self._read_launch(launch, index)
            except Exception as e:
                complete = False
                logger.warning(f"Usage read failed for launch {launch.launch_id}: {e}")
        current = {launch.launch_id for launch in launches}
        self._offsets = {k: v for k, v in self._offsets.items() if k[0] in current}
        if complete:
            # After a failure the next pass covers the same ended launches again.
            self._last_pass = started

    def _read_launch(self, launch: database.UsageLaunch, index: Mapping[str, List[Path]]) -> None:
        stored: Optional[Dict[str, int]] = None
        for transcript in index.get(launch.provider_session_id, []):
            for path in claude_code.session_files(transcript):
                key = (launch.launch_id, str(path))
                offset = self._offsets.get(key)
                if offset is None:
                    if stored is None:
                        stored = database.get_usage_offsets(launch.launch_id)
                    offset = stored.get(str(path), 0)
                if path.stat().st_size <= offset:
                    continue
                result = claude_code.read(path, offset, launch.since, launch.until)
                if result.rows:
                    database.record_agent_usage(launch, result.rows)
                self._offsets[key] = result.offset
                if result.malformed:
                    logger.warning(
                        f"Skipped {result.malformed} unreadable usage lines "
                        f"for launch {launch.launch_id}"
                    )


async def usage_poll_daemon() -> None:
    """Run a pass every ``data_foundation.usage.poll_seconds``; ``0`` pauses reading."""
    poller = UsagePoller()
    while True:
        seconds = data_foundation.usage_poll_seconds()
        if seconds:
            try:
                await asyncio.to_thread(poller.run_once)
            except Exception as e:
                logger.warning(f"Usage poll failed: {e}")
        await asyncio.sleep(seconds or data_foundation.DEFAULT_USAGE_POLL_SECONDS)
