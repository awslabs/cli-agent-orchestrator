"""Zero-dependency Streamable HTTP MCP preflight client for battle.training.

Verifies that the hosted battle.training MCP endpoint (`https://api.battle.training/mcp`)
is reachable, performs the standard MCP Streamable HTTP handshake (`initialize` ->
`notifications/initialized` -> `tools/list`), and optionally queries `get_ladder`
and `list_ladders` before launching the CAO `battle_training_commander` profile.

Usage:
    python3 examples/integrations/battle-training-arena/run.py
    python3 examples/integrations/battle-training-arena/run.py --limit 5 --json
    python3 examples/integrations/battle-training-arena/run.py --offline
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_MCP_URL = "https://api.battle.training/mcp"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
USER_AGENT = "cao-battle-training-example/1.0"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects to prevent unintended host traversal."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirects are disabled (attempted redirect to {newurl})",
            headers,
            fp,
        )


def validate_mcp_url(url: str) -> str:
    """Allow HTTPS remote endpoints and HTTP only on loopback for local tests."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("MCP URL must include a hostname")
    if parsed.scheme == "http" and parsed.hostname not in LOCAL_HOSTS:
        raise ValueError("Plain HTTP is only permitted for localhost/127.0.0.1")
    return url


def parse_mcp_body(raw_body: str, content_type: str = "") -> dict[str, Any]:
    """Parse either an application/json or text/event-stream MCP response."""
    text = raw_body.strip()
    if not text:
        return {}
    is_sse = (
        "text/event-stream" in content_type.lower() or text.startswith(("event:", "data:"))
    )
    if is_sse:
        frames: list[str] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    frames.append(payload)
        if not frames:
            return {}
        parsed = json.loads(frames[-1])
        if not isinstance(parsed, dict):
            raise TypeError("Expected JSON object in SSE MCP frame")
        return parsed
    parsed = json.loads(text)
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise TypeError("Expected JSON object in MCP response")
    return parsed


class BattleTrainingMcpClient:
    """Minimal stdlib-only Streamable HTTP MCP client."""

    def __init__(self, url: str = DEFAULT_MCP_URL, timeout: float = 15.0) -> None:
        self.url = validate_mcp_url(url)
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol_version: str = DEFAULT_PROTOCOL_VERSION
        self._next_id = 1
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": USER_AGENT,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if payload.get("method") != "initialize":
            headers["MCP-Protocol-Version"] = self.protocol_version
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with self._opener.open(req, timeout=self.timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read().decode("utf-8", errors="replace")
        body = parse_mcp_body(raw, ctype)
        if "error" in body and body["error"] is not None:
            raise RuntimeError(f"MCP error: {body['error']}")
        return body

    def initialize(self) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        body = self._post(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": DEFAULT_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "cao-battle-training", "version": "1.0.0"},
                },
            }
        )
        result = body.get("result") or {}
        if isinstance(result, dict) and result.get("protocolVersion"):
            self.protocol_version = str(result["protocolVersion"])
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result if isinstance(result, dict) else {}

    def list_tools(self) -> list[dict[str, Any]]:
        req_id = self._next_id
        self._next_id += 1
        body = self._post({"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}})
        tools = (body.get("result") or {}).get("tools", [])
        return tools if isinstance(tools, list) else []

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        body = self._post(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }
        )
        result = body.get("result") or {}
        return result if isinstance(result, dict) else {}


def build_offline_snapshot(limit: int) -> dict[str, Any]:
    """Return a deterministic offline sample for CI/local dry-runs."""
    sample_tools = [
        "get_started",
        "list_ladders",
        "get_ladder",
        "get_rules",
        "controller_api",
        "get_starter",
        "get_live",
    ]
    return {
        "mode": "offline",
        "url": DEFAULT_MCP_URL,
        "protocol_version": DEFAULT_PROTOCOL_VERSION,
        "tool_count": len(sample_tools),
        "tools": sample_tools[:limit],
        "ladder_preview": "offline-sample: house-starter (850), vanguard-demo (1205)",
    }


def run_preflight(url: str, limit: int, offline: bool = False) -> dict[str, Any]:
    """Run MCP discovery and fetch a concise ladder snapshot."""
    if offline:
        return build_offline_snapshot(limit)
    client = BattleTrainingMcpClient(url=url)
    client.initialize()
    tools = client.list_tools()
    tool_names = [str(t.get("name", "")) for t in tools if isinstance(t, dict)]
    ladder_res = client.call_tool("get_ladder", {})
    preview = ""
    content = ladder_res.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        preview = str(content[0].get("text", ""))[:400]
    return {
        "mode": "live",
        "url": url,
        "protocol_version": client.protocol_version,
        "tool_count": len(tool_names),
        "tools": tool_names[:limit],
        "ladder_preview": preview,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preflight check for the battle.training MCP server integration."
    )
    parser.add_argument("--url", default=DEFAULT_MCP_URL, help="MCP Streamable HTTP endpoint URL")
    parser.add_argument("--limit", type=int, default=8, help="Max tool names to print")
    parser.add_argument("--offline", action="store_true", help="Emit deterministic offline sample")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args(argv)

    snapshot = run_preflight(url=args.url, limit=max(1, args.limit), offline=args.offline)
    if args.as_json:
        print(json.dumps(snapshot, indent=2))
    else:
        print(
            f"[{snapshot['mode']}] {snapshot['url']} "
            f"(protocol={snapshot['protocol_version']}, tools={snapshot['tool_count']})"
        )
        print("Sample tools:", ", ".join(snapshot["tools"]))
        if snapshot["ladder_preview"]:
            compact = " ".join(snapshot["ladder_preview"].split())
            print("Ladder preview:", compact[:160])
    return 0


if __name__ == "__main__":
    sys.exit(main())
