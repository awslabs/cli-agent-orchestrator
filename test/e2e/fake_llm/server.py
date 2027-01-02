"""A scripted fake of the Anthropic Messages API.

The real ``claude`` binary is pointed at this server (``ANTHROPIC_BASE_URL``) so
an e2e test exercises CAO's real launch, dialog handling, MCP wiring and screen
parsing against a real CLI, while the "model" answers exactly what the test
scripted. No API key and no network are needed.

A test supplies a ``responder``: a callable that takes the decoded request body
and returns a ``Reply`` (text, or a tool call). The default responder echoes the
last user text, which is enough for round-trip tests that assert the prompt
came back. Every request is recorded in ``requests`` for assertions and for
debugging what the CLI actually sent.

Stdlib only, like the JWKS server in ``test/fixtures/cao_server.py``.
"""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class Reply:
    """What the fake model says on one turn.

    ``text`` is emitted as a text block. ``tool_name``/``tool_input`` add a
    ``tool_use`` block after it, and the stop reason becomes ``tool_use``.
    """

    text: str = ""
    tool_name: Optional[str] = None
    tool_input: dict[str, Any] = field(default_factory=dict)


Responder = Callable[[dict[str, Any]], Reply]


def _text_blocks(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [
        block.get("text", "")
        for block in content or []
        if isinstance(block, dict) and block.get("type") == "text"
    ]


def _peer_payload(text: str) -> str:
    """Remove only complete Claude Code peer envelopes, preserving multiline tasks.

    :param text: A user text block from the Messages API.
    :returns: The enclosed request, or the original block for ordinary input.
    """
    heading, _, body = text.partition("\n")
    if heading in (
        "Another Claude session sent a message:",
        "Another Claude session sent a message while you were working:",
    ):
        payload, footer, _ = body.rpartition("\n\nThis came from another Claude session")
        if footer:
            return payload
    return text


def last_user_text(body: dict[str, Any]) -> str:
    """The newest text the user typed, ignoring tool results.

    Claude Code puts injected ``<system-reminder>`` context in separate text
    blocks of the same message; those are not what the user typed.

    :param body: A Messages API request.
    :returns: The last task, without a peer envelope.
    """
    for message in reversed(body.get("messages") or []):
        if message.get("role") != "user":
            continue
        for text in reversed(_text_blocks(message.get("content"))):
            if text.strip() and not text.lstrip().startswith("<system-reminder>"):
                return _peer_payload(text)
    return ""


def is_agent_turn(body: dict[str, Any]) -> bool:
    """True for the CLI's main agent loop, which always offers tools.

    Side calls (session titles, quota probes, topic detection) carry no tools
    and get a short canned reply so they never consume a scripted turn.
    """
    return bool(body.get("tools"))


def echo_last_user_text(body: dict[str, Any]) -> Reply:
    """Default responder: answer the agent turn with the user's own text."""
    return Reply(text=f"ECHO: {last_user_text(body).strip()}")


class FakeAnthropicServer:
    """In-process HTTP server speaking enough of ``/v1/messages`` for a CLI."""

    def __init__(self, responder: Responder = echo_last_user_text, host: str = "127.0.0.1"):
        self.responder = responder
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:  # keep pytest output quiet
                pass

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_HEAD(self) -> None:  # connectivity probes
                self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                server._record("GET", self.path, None, dict(self.headers))
                if self.path.split("?")[0].endswith("/v1/models"):
                    self._send_json(200, {"data": [], "has_more": False})
                    return
                self._send_json(404, {"type": "error", "error": {"type": "not_found_error"}})

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    body = {}
                path = self.path.split("?")[0]
                server._record("POST", self.path, body, dict(self.headers))
                if path.endswith("/v1/messages/count_tokens"):
                    self._send_json(200, {"input_tokens": 1})
                    return
                if not path.endswith("/v1/messages"):
                    self._send_json(404, {"type": "error", "error": {"type": "not_found_error"}})
                    return
                reply = server.responder(body) if is_agent_turn(body) else Reply(text="ok")
                if body.get("stream"):
                    self._stream(body, reply)
                else:
                    self._send_json(200, server._message(body, reply))

            def _stream(self, body: dict[str, Any], reply: Reply) -> None:
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("cache-control", "no-cache")
                self.send_header("connection", "close")
                self.end_headers()
                for event, data in server._events(body, reply):
                    self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()
                self.close_connection = True

        class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._httpd = _Server((host, 0), Handler)
        self.host = host
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    # -- lifecycle -----------------------------------------------------------

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "FakeAnthropicServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def __enter__(self) -> "FakeAnthropicServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    # -- introspection -------------------------------------------------------

    def _record(self, method: str, path: str, body: Any, headers: dict[str, str]) -> None:
        with self._lock:
            self.requests.append({"method": method, "path": path, "body": body, "headers": headers})

    def agent_turns(self) -> list[dict[str, Any]]:
        """Bodies of every main-loop request seen so far."""
        with self._lock:
            return [
                r["body"]
                for r in self.requests
                if r["method"] == "POST"
                and isinstance(r["body"], dict)
                and is_agent_turn(r["body"])
            ]

    # -- wire format ---------------------------------------------------------

    @staticmethod
    def _blocks(reply: Reply) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        if reply.text:
            blocks.append({"type": "text", "text": reply.text})
        if reply.tool_name:
            blocks.append(
                {
                    "type": "tool_use",
                    "id": f"toolu_{uuid.uuid4().hex[:24]}",
                    "name": reply.tool_name,
                    "input": reply.tool_input,
                }
            )
        return blocks

    def _message(self, body: dict[str, Any], reply: Reply) -> dict[str, Any]:
        return {
            "id": f"msg_{uuid.uuid4().hex[:24]}",
            "type": "message",
            "role": "assistant",
            "model": body.get("model", "fake-model"),
            "content": self._blocks(reply),
            "stop_reason": "tool_use" if reply.tool_name else "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    def _events(self, body: dict[str, Any], reply: Reply):
        message = self._message(body, reply)
        blocks = message.pop("content")
        yield "message_start", {"type": "message_start", "message": {**message, "content": []}}
        for index, block in enumerate(blocks):
            start: dict[str, Any]
            delta: dict[str, Any]
            if block["type"] == "text":
                start = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": block["text"]}
            else:
                start = {**block, "input": {}}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
            yield "content_block_start", {
                "type": "content_block_start",
                "index": index,
                "content_block": start,
            }
            yield "content_block_delta", {
                "type": "content_block_delta",
                "index": index,
                "delta": delta,
            }
            yield "content_block_stop", {"type": "content_block_stop", "index": index}
        yield "message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": 1},
        }
        yield "message_stop", {"type": "message_stop"}
