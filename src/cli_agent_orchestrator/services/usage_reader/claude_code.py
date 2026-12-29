"""Claude Code transcripts: ``<config dir>/projects/<slug>/<session-id>.jsonl``.

Subagents write their own files, ``<slug>/<session-id>/subagents/**/*.jsonl``.
The format is not documented; this follows what Claude Code 2.1.x writes. One
response spans several lines that share ``message.id``. Each repeats the same
``usage``, but its tool calls are spread over the lines.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from cli_agent_orchestrator.services.usage_reader.base import (
    ReadResult,
    TokenCounts,
    UsageRow,
)

# Claude Code's own messages (an API error, an interruption), not model requests.
SYNTHETIC_MODEL = "<synthetic>"
MAX_NAME_CHARS = 256


def index_transcripts() -> Dict[str, List[Path]]:
    """Every session transcript on this machine, by session id."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    root = (Path(config_dir) if config_dir else Path.home() / ".claude") / "projects"
    index: Dict[str, List[Path]] = {}
    for path in root.glob("*/*.jsonl"):
        index.setdefault(path.stem, []).append(path)
    return index


def session_files(transcript: Path) -> List[Path]:
    """The transcript and its subagents' transcripts, regular files only."""
    subagents = transcript.with_suffix("") / "subagents"
    return [path for path in (transcript, *sorted(subagents.glob("**/*.jsonl"))) if path.is_file()]


def read(path: Path, offset: int, owns: Callable[[datetime], bool], before: datetime) -> ReadResult:
    """Fold the usage lines after ``offset`` whose timestamp ``owns`` accepts.

    Stops at the first usage line written at or after ``before`` and leaves it for
    the next read: who owns it may not be known yet. A last line without its newline
    is left for the next read. A line that can't be used is skipped and counted, never
    raised.
    """
    rows: Dict[str, UsageRow] = {}
    malformed = 0
    with path.open("rb") as transcript:
        transcript.seek(offset)
        for line in transcript:
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            if b'"usage"' not in line:
                continue
            try:
                row = _parse(line, str(path), offset)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                malformed += 1
                continue
            if row is None:
                continue
            if row.observed_at >= before:
                offset -= len(line)
                break
            if not owns(row.observed_at):
                continue
            first = rows.get(row.request_key)
            rows[row.request_key] = first.merged(row) if first else row
    return ReadResult(tuple(rows.values()), offset, malformed)


def _parse(line: bytes, source_path: str, offset: int) -> Optional[UsageRow]:
    """One assistant line, or ``None`` when it is not a model request."""
    entry = json.loads(line)
    if not isinstance(entry, dict) or entry.get("type") != "assistant":
        return None
    message = entry["message"]
    model = message.get("model")
    if model == SYNTHETIC_MODEL or "usage" not in message:
        return None
    usage = message["usage"]
    key = message.get("id") or entry["requestId"]
    observed_at = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))
    if not isinstance(key, str) or observed_at.tzinfo is None:
        raise ValueError("unusable id or timestamp")
    details = usage.get("output_tokens_details") or {}
    content = message.get("content")
    return UsageRow(
        request_key=key[:MAX_NAME_CHARS],
        model=model[:MAX_NAME_CHARS] if isinstance(model, str) else None,
        tokens=TokenCounts(
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cache_read_input_tokens=usage.get("cache_read_input_tokens"),
            cache_creation_input_tokens=usage.get("cache_creation_input_tokens"),
            reasoning_output_tokens=details.get("thinking_tokens"),
        ),
        tool_names=tuple(
            str(block.get("name"))[:MAX_NAME_CHARS]
            for block in (content if isinstance(content, list) else [])
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ),
        observed_at=observed_at,
        source_path=source_path,
        first_offset=offset,
        source_offset=offset,
    )
