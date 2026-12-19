"""Offline unit tests for examples/integrations/battle-training-arena/run.py."""
from __future__ import annotations

import http.server
import json
import threading
import unittest
from typing import ClassVar

import run as arena_run


class _MockMcpHandler(http.server.BaseHTTPRequestHandler):
    seen_methods: ClassVar[list[str]] = []
    seen_sessions: ClassVar[list[str | None]] = []
    seen_protocols: ClassVar[list[str | None]] = []

    def log_message(self, format: str, *args) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = body.get("method", "")
        self.seen_methods.append(method)
        self.seen_sessions.append(self.headers.get("Mcp-Session-Id"))
        self.seen_protocols.append(self.headers.get("MCP-Protocol-Version"))

        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "protocolVersion": "2025-06-18",
                    "serverInfo": {"name": "mock-battle-training", "version": "1.0.0"},
                },
            }
            payload = f"event: message\ndata: {json.dumps(resp)}\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Mcp-Session-Id", "sess-test-42")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"null")
            return

        if method == "tools/list":
            resp = {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "tools": [
                        {"name": "get_ladder", "description": "Public leaderboard"},
                        {"name": "get_rules", "description": "Arena rules"},
                    ]
                },
            }
        else:
            resp = {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": "Rank #1 vanguard (1205)"}]},
            }
        payload = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TestBattleTrainingArenaPreflight(unittest.TestCase):
    def test_validate_mcp_url(self) -> None:
        self.assertEqual(
            arena_run.validate_mcp_url("https://api.battle.training/mcp"),
            "https://api.battle.training/mcp",
        )
        self.assertEqual(
            arena_run.validate_mcp_url("http://127.0.0.1:9999/mcp"),
            "http://127.0.0.1:9999/mcp",
        )
        with self.assertRaises(ValueError):
            arena_run.validate_mcp_url("http://example.com/mcp")
        with self.assertRaises(ValueError):
            arena_run.validate_mcp_url("file:///etc/passwd")

    def test_offline_snapshot(self) -> None:
        snap = arena_run.run_preflight(url=arena_run.DEFAULT_MCP_URL, limit=3, offline=True)
        self.assertEqual(snap["mode"], "offline")
        self.assertEqual(len(snap["tools"]), 3)
        self.assertIn("get_started", snap["tools"])

    def test_full_mcp_handshake_against_mock_server(self) -> None:
        _MockMcpHandler.seen_methods.clear()
        _MockMcpHandler.seen_sessions.clear()
        _MockMcpHandler.seen_protocols.clear()
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockMcpHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
            snap = arena_run.run_preflight(url=url, limit=5, offline=False)
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(snap["mode"], "live")
        self.assertEqual(snap["tool_count"], 2)
        self.assertIn("vanguard", snap["ladder_preview"])
        self.assertEqual(
            _MockMcpHandler.seen_methods,
            ["initialize", "notifications/initialized", "tools/list", "tools/call"],
        )
        self.assertEqual(_MockMcpHandler.seen_sessions[1:], ["sess-test-42"] * 3)
        self.assertEqual(_MockMcpHandler.seen_protocols[1:], ["2025-06-18"] * 3)


if __name__ == "__main__":
    unittest.main()
