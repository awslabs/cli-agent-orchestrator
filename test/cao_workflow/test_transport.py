"""Unit tests for cao_workflow._transport (BR-8, BR-9, A5).

Mocks ``urllib.request.urlopen`` directly (one level lower than
test_run_step.py, which mocks ``_post`` itself) to prove the socket-timeout
slack and HTTPError-to-_Response translation at the transport layer.
"""

from __future__ import annotations

import io
import json
import runpy
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Iterator, List, Optional, Tuple
from urllib.error import HTTPError

import pytest

import cao_workflow
from cao_workflow import _transport
from cao_workflow._transport import _TRANSPORT_SLACK, _post

_RAW_HTTP_EXAMPLE = (
    Path(__file__).resolve().parents[2] / "docs" / "examples" / "loop_raw_http_example.py"
)


class _FakeCM:
    def __init__(self, status: int, body: bytes):
        self._status = status
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body

    def getcode(self):
        return self._status


@pytest.mark.parametrize("surface", ["step", "run_step"])
@pytest.mark.parametrize("timeout", [None, 100.0])
@pytest.mark.parametrize("cap", [None, 400.0])
@pytest.mark.parametrize("replayed", [False, True])
def test_user_wait_budget_and_result_reach_script(monkeypatch, surface, timeout, cap, replayed):
    for key, value in {
        "CAO_WORKFLOW_RUN_ID": "run-1",
        "CAO_WORKFLOW_GENERATION": "1",
        "CAO_API_BASE_URL": "http://localhost:9889",
    }.items():
        monkeypatch.setenv(key, value)
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["timeout"] = timeout
        captured["body"] = json.loads(request.data)
        return _FakeCM(
            200,
            json.dumps(
                dict(
                    terminal_id="t1",
                    last_message="done",
                    status="completed",
                    replayed=replayed,
                    waited_seconds=300.0,
                )
            ).encode(),
        )

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)
    options = dict(timeout=timeout, timeout_excludes_waiting=True, max_waiting=cap)
    if surface == "step":
        options["recovery"] = "idempotent"
    handle = getattr(cao_workflow, surface)("codex", "developer", "task", **options)

    expected = (
        None if cap is None else (600.0 if timeout is None else timeout) + cap + _TRANSPORT_SLACK
    )
    assert captured["timeout"] == expected
    assert captured["body"]["timeout_excludes_waiting"] is True
    assert captured["body"]["max_waiting"] == cap
    assert handle.waited_seconds == 300.0
    assert handle.replayed is replayed


@pytest.mark.parametrize("surface", ["step", "run_step"])
def test_waiting_budget_rule_keys_on_the_flag_being_true(monkeypatch, surface):
    """Round-2 review, mutation M6: the budget rule must key on the flag's VALUE,
    not its presence. ``timeout_excludes_waiting=False`` is a waiting-unaware
    call — the server applies the plain ``timeout`` — so the socket budget is the
    plain ``base + slack`` even when a ``max_waiting`` rides along in ``**opts``,
    and the handle's ``waited_seconds`` stays ``None``."""
    for key, value in {
        "CAO_WORKFLOW_RUN_ID": "run-1",
        "CAO_WORKFLOW_GENERATION": "1",
        "CAO_API_BASE_URL": "http://localhost:9889",
    }.items():
        monkeypatch.setenv(key, value)
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["timeout"] = timeout
        captured["body"] = json.loads(request.data)
        return _FakeCM(
            200,
            json.dumps(
                dict(terminal_id="t1", last_message="done", status="completed", replayed=False)
            ).encode(),
        )

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)
    options = dict(timeout=100.0, timeout_excludes_waiting=False, max_waiting=400.0)
    if surface == "step":
        options["recovery"] = "idempotent"
    handle = getattr(cao_workflow, surface)("codex", "developer", "task", **options)

    assert captured["timeout"] == 100.0 + _TRANSPORT_SLACK
    assert captured["body"]["timeout_excludes_waiting"] is False
    assert handle.waited_seconds is None


def test_socket_timeout_includes_transport_slack(monkeypatch):
    captured_kwargs = {}

    def fake_urlopen(request, timeout=None):
        captured_kwargs["timeout"] = timeout
        return _FakeCM(200, b'{"ok": true}')

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)

    _post("http://localhost:9889/terminals/run-step", {"a": 1}, timeout=100.0)

    assert captured_kwargs["timeout"] == 100.0 + _TRANSPORT_SLACK


def test_default_timeout_used_when_none_given(monkeypatch):
    captured_kwargs = {}

    def fake_urlopen(request, timeout=None):
        captured_kwargs["timeout"] = timeout
        return _FakeCM(200, b'{"ok": true}')

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)

    _post("http://localhost:9889/terminals/run-step", {"a": 1}, timeout=None)

    assert captured_kwargs["timeout"] == 600.0 + _TRANSPORT_SLACK


def test_http_error_translated_to_response_not_raised(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise HTTPError(
            url="http://localhost:9889/terminals/run-step",
            code=422,
            msg="Unprocessable",
            hdrs=None,
            fp=io.BytesIO(b'{"detail": "bad request"}'),
        )

    monkeypatch.setattr("cao_workflow._transport.urlopen", fake_urlopen)

    response = _post("http://localhost:9889/terminals/run-step", {"a": 1}, timeout=10.0)

    assert response.status == 422
    assert json.loads(response.body) == {"detail": "bad request"}


# ---------------------------------------------------------------------------
# Redirects are not followed (real loopback sockets, no mock)
# ---------------------------------------------------------------------------
Seen = List[Tuple[str, str, Optional[str]]]


class _Recorder(HTTPServer):
    """A loopback server that records each request and answers as told."""

    def __init__(self, name: str, seen: Seen, status: int, location: Optional[str] = None):
        self.name, self.seen, self.status, self.location = name, seen, status, location
        super().__init__(("127.0.0.1", 0), _RecordingHandler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _RecordingHandler(BaseHTTPRequestHandler):
    server: _Recorder

    def _answer(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.server.name, self.command, self.headers.get("Authorization")))
        body = b'{"from": "' + self.server.name.encode() + b'"}'
        self.send_response(self.server.status)
        if self.server.location:
            self.send_header("Location", self.server.location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *args: object) -> None:  # keep test output quiet
        pass


@pytest.fixture
def two_origins() -> Iterator[Tuple[_Recorder, _Recorder, Seen]]:
    """``cao`` answers with a redirect to ``other``, a different origin."""
    seen: Seen = []
    other = _Recorder("other", seen, 200)
    cao = _Recorder("cao", seen, 302, location=f"{other.url}/terminals/run-step")
    threads = [threading.Thread(target=srv.serve_forever, daemon=True) for srv in (cao, other)]
    for thread in threads:
        thread.start()
    try:
        yield cao, other, seen
    finally:
        for srv in (cao, other):
            srv.shutdown()
            srv.server_close()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_not_followed_and_the_bearer_goes_nowhere_else(two_origins, status):
    """urllib's default opener follows a 301/302/303 to a POST as a GET and
    copies ``Authorization`` to the new origin. The shim's opener follows no
    redirect: the 3xx comes back as the response, and the other origin is never
    contacted."""
    cao, _other, seen = two_origins
    cao.status = status
    bearer = "cao-run-" + secrets.token_urlsafe(8)

    response = _post(f"{cao.url}/terminals/run-step", {"a": 1}, timeout=5, bearer=bearer)

    assert response.status == status
    assert json.loads(response.body) == {"from": "cao"}
    assert seen == [("cao", "POST", f"Bearer {bearer}")]


def test_the_default_opener_would_have_forwarded_the_bearer(two_origins):
    """The control for the test above: with urllib's stock ``urlopen`` the same
    exchange reaches the other origin with the bearer attached. If this ever
    stops being true the no-redirect handler is no longer what protects it."""
    import urllib.request

    cao, _other, seen = two_origins
    bearer = "cao-run-" + secrets.token_urlsafe(8)
    request = urllib.request.Request(
        f"{cao.url}/terminals/run-step",
        data=b"{}",
        headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - loopback
        assert json.loads(response.read()) == {"from": "other"}

    assert ("other", "GET", f"Bearer {bearer}") in seen


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_the_raw_http_example_does_not_follow_a_redirect_either(two_origins, monkeypatch, status):
    """``docs/examples/loop_raw_http_example.py`` is the copy-me script for
    calling run-step without the shim, and it sends the run token itself. It
    must refuse a redirect the same way: the 3xx stops the script and the other
    origin is never contacted."""
    cao, _other, seen = two_origins
    cao.status = status
    bearer = "cao-run-" + secrets.token_urlsafe(8)
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "run-example")
    monkeypatch.setenv("CAO_WORKFLOW_GENERATION", "1")
    monkeypatch.setenv("CAO_API_BASE_URL", cao.url)
    monkeypatch.setenv("CAO_WORKFLOW_RUN_TOKEN", bearer)
    example = runpy.run_path(str(_RAW_HTTP_EXAMPLE))

    with pytest.raises(HTTPError) as refused:
        example["main"]()

    assert refused.value.code == status
    assert seen == [("cao", "POST", f"Bearer {bearer}")]


def test_the_shim_opener_is_the_no_redirect_one():
    handlers = _transport.urlopen.__self__.handlers
    assert any(isinstance(handler, _transport._NoRedirect) for handler in handlers)
