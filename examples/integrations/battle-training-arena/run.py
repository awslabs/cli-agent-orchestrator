#!/usr/bin/env python3
"""Fetch a read-only battle.training arena briefing over Streamable HTTP MCP.

Uses CAO's existing ``mcp`` dependency (same SDK pattern as ``ops-mcp/run.py``)
with no API key so only unauthenticated read-only tools are exercised.

Usage:
    python3 examples/integrations/battle-training-arena/run.py --limit 5
    python3 examples/integrations/battle-training-arena/run.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from mcp import ClientSession
from mcp.types import CallToolResult, TextContent

try:
    from mcp.client.streamable_http import streamable_http_client as _http_client
except ImportError:
    from mcp.client.streamable_http import streamablehttp_client as _http_client

DEFAULT_MCP_URL = "https://api.battle.training/mcp"


def parse_tool_result(result: CallToolResult) -> Any:
    """Extract structured or JSON text content from an MCP tool result."""
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    text = "\n".join(b.text for b in result.content if isinstance(b, TextContent))
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        raise RuntimeError(text or "MCP tool returned an error")
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return text


async def fetch_briefing(url: str, limit: int) -> dict[str, Any]:
    """Connect to the hosted battle.training MCP endpoint and pull public arena state."""
    async with _http_client(url) as streams:
        read_stream, write_stream = streams[0], streams[1]
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools = await session.list_tools()
            ladders = parse_tool_result(await session.call_tool("list_ladders", {}))
            leaderboard = parse_tool_result(
                await session.call_tool("get_ladder", {"limit": limit})
            )
            entries = leaderboard.get("entries", []) if isinstance(leaderboard, dict) else leaderboard
            return {
                "endpoint": url,
                "tool_count": len(tools.tools),
                "ladders": ladders.get("ladders", []) if isinstance(ladders, dict) else ladders,
                "top_bots": entries[:limit] if isinstance(entries, list) else entries,
            }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_MCP_URL, help="Streamable HTTP MCP endpoint")
    parser.add_argument("--limit", type=int, default=5, help="Number of top ladder bots to show")
    parser.add_argument("--json", action="store_true", help="Emit raw JSON briefing")
    args = parser.parse_args()

    briefing = asyncio.run(fetch_briefing(args.url, args.limit))
    if args.json:
        print(json.dumps(briefing, indent=2))
        return 0

    print(f"battle.training MCP ({briefing['endpoint']}): {briefing['tool_count']} tools")
    for ladder in briefing["ladders"]:
        print(f"  ladder: {ladder.get('slug')} ({ladder.get('theater')}, {ladder.get('status')})")
    for entry in briefing["top_bots"]:
        print(f"  #{entry.get('rank')} {entry.get('bot')} — rating {entry.get('rating')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
