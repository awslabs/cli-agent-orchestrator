#!/usr/bin/env python3
"""Fetch a read-only battle.training arena briefing over Streamable HTTP MCP.

Uses CAO's existing ``mcp`` dependency (same SDK pattern as ``ops-mcp/run.py``)
with no API key so only unauthenticated read-only tools are exercised.

Usage:
    uv run python examples/integrations/battle-training-arena/run.py --limit 5
    uv run --with mcp python path/to/run.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from mcp import ClientSession
from mcp.types import CallToolResult, TextContent

try:
    from mcp.client.streamable_http import streamable_http_client as _http_client
except ImportError:
    from mcp.client.streamable_http import streamablehttp_client as _http_client

DEFAULT_MCP_URL = "https://api.battle.training/mcp"


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("--limit must be >= 1")
    return value


def _sanitize_terminal_text(value: Any) -> str:
    """Escape non-printable/control characters before printing to a terminal."""
    text = str(value)
    return "".join(
        ch if ch.isprintable() else f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}"
        for ch in text
    )


def _expect_dict_list(value: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise RuntimeError(f"Expected a list of objects for {label}, got {type(value).__name__}")
    return value


def _extract_expected_list(raw: Any, key: str, tool_name: str) -> Any:
    if isinstance(raw, dict):
        if key not in raw:
            raise RuntimeError(
                f"{tool_name} response dict missing expected {key!r} key: {sorted(raw)}"
            )
        return raw[key]
    return raw


def parse_tool_result(result: CallToolResult) -> Any:
    """Extract structured or JSON text content from an MCP tool result."""
    text = "\n".join(b.text for b in result.content if isinstance(b, TextContent))
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        detail = text or (
            json.dumps(structured) if structured is not None else "MCP tool returned an error"
        )
        raise RuntimeError(detail)
    if structured is not None:
        return structured
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text


async def fetch_briefing_from_session(session: Any, url: str, limit: int) -> dict[str, Any]:
    """Pull public arena state using an already-initialized MCP session."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    tools = await session.list_tools()
    ladders_raw = parse_tool_result(await session.call_tool("list_ladders", {}))
    leaderboard_raw = parse_tool_result(await session.call_tool("get_ladder", {"limit": limit}))
    ladders_val = _extract_expected_list(ladders_raw, "ladders", "list_ladders")
    entries_val = _extract_expected_list(leaderboard_raw, "entries", "get_ladder")
    ladders = _expect_dict_list(ladders_val, "ladders")
    top_bots = _expect_dict_list(entries_val, "top_bots")[:limit]
    return {
        "endpoint": url,
        "tool_count": len(tools.tools),
        "ladders": ladders,
        "top_bots": top_bots,
    }


async def fetch_briefing(url: str, limit: int) -> dict[str, Any]:
    """Connect to the hosted battle.training MCP endpoint and pull public arena state."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    async with _http_client(url) as streams:
        read_stream, write_stream = streams[0], streams[1]
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            return await fetch_briefing_from_session(session, url, limit)


def format_briefing_text(briefing: dict[str, Any]) -> str:
    """Render a concise human-readable briefing from validated arena data."""
    ladders = _expect_dict_list(briefing.get("ladders"), "ladders")
    top_bots = _expect_dict_list(briefing.get("top_bots"), "top_bots")
    endpoint = _sanitize_terminal_text(briefing["endpoint"])
    lines = [
        f"Endpoint: {endpoint} ({briefing['tool_count']} MCP tools)",
        f"Ladders ({len(ladders)}):",
    ]
    for ladder in ladders:
        slug = _sanitize_terminal_text(ladder.get("slug", "?"))
        status = _sanitize_terminal_text(ladder.get("status", "?"))
        lname = _sanitize_terminal_text(ladder.get("name", ""))
        lines.append(f"  - {slug} [{status}] {lname}".rstrip())
    lines.append(f"Top bots ({len(top_bots)}):")
    for idx, bot in enumerate(top_bots, 1):
        raw_name = bot.get("bot") or bot.get("bot_name") or bot.get("name") or "?"
        name = _sanitize_terminal_text(raw_name)
        rating = _sanitize_terminal_text(bot.get("rating", "?"))
        lines.append(f"  {idx}. {name} (rating={rating})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_MCP_URL, help="Streamable HTTP MCP endpoint")
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=5,
        help="Number of top ladder bots to show (must be >= 1)",
    )
    parser.add_argument("--json", action="store_true", help="Emit raw JSON briefing")
    args = parser.parse_args(argv)

    try:
        briefing = asyncio.run(fetch_briefing(args.url, args.limit))
    except RuntimeError as exc:
        print(f"Error: {_sanitize_terminal_text(exc)}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(briefing, indent=2))
    else:
        print(format_briefing_text(briefing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
