from test.providers.claude_bypass_dialog import ASKS_FOR_BYPASS, DIALOG
from test.providers.claude_ready_screen import READY_SCREEN
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.backends.base import TerminalBackendError
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
from cli_agent_orchestrator.clients import hc_rpc
from cli_agent_orchestrator.providers import claude_code


@pytest.fixture
def fake_startup(monkeypatch):
    client = hc_rpc.HcRpcClient("fake")

    def setup(read_replies, *, budget=60, send_fails=False, command="claude"):
        connections = []
        requests = []
        replies = iter(read_replies)
        now = 0.0

        class Connection:
            def __init__(self, _session):
                assert not connections or not connections[-1].alive()
                connections.append(self)
                self.closed = False

            def alive(self):
                return not self.closed

            def write(self, request):
                self.request = request
                requests.append((self, request))

            def get(self, timeout):
                nonlocal now
                assert not self.closed
                rid = self.request["id"]
                method = self.request["method"]
                if method == "hello":
                    result = {"generation": 1, "methods": list(hc_rpc.REQUIRED_METHODS)}
                elif method == "terminal.list":
                    result = {"terminals": [{"address": "term"}]}
                elif method == "terminal.send":
                    if send_fails:
                        raise TimeoutError(f"herdr-core sent nothing for {timeout}s")
                    result = {}
                elif method == "terminal.keys":
                    result = {}
                else:
                    assert method == "terminal.read"
                    reply = next(replies)
                    if reply is TimeoutError:
                        now += timeout
                        raise TimeoutError(f"herdr-core sent nothing for {timeout}s")
                    if reply is EOFError:
                        raise EOFError("herdr-core connection closed")
                    result = {"text": reply}
                return {"id": rid, "result": result}

            def close(self):
                self.closed = True

        monkeypatch.setattr(hc_rpc, "_Connection", Connection)
        monkeypatch.setattr(claude_code, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(claude_code, "wait_for_shell", AsyncMock(return_value=True))
        monkeypatch.setattr(claude_code, "wait_until_status", AsyncMock(return_value=True))
        monkeypatch.setattr(registry, "_backend", HerdrAppBackend("fake", client=client))
        provider = claude_code.ClaudeCodeProvider("t1", "sess", "win")
        monkeypatch.setattr(provider, "get_init_timeout", lambda _profile: budget)
        monkeypatch.setattr(provider, "_build_claude_command", lambda _profile: command)
        monkeypatch.setattr(provider, "_ensure_skip_bypass_prompt_setting", lambda: None)
        monkeypatch.setattr(provider, "wait_until_input_ready", AsyncMock(return_value=True))
        return provider, requests

    yield setup
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_replies", "budget", "send_fails", "error", "reads"),
    [
        pytest.param([TimeoutError, READY_SCREEN], 30, False, None, 2, id="recovers"),
        pytest.param(
            [TimeoutError, TimeoutError], 60, False, "sent nothing for 10.0s", 2, id="twice"
        ),
        pytest.param([TimeoutError], 29, False, "sent nothing for 10.0s", 1, id="no-budget"),
        pytest.param([EOFError], 60, False, "connection closed", 1, id="eof"),
        pytest.param([], 60, True, "sent nothing for 90.0s", 0, id="send"),
        pytest.param(
            [TimeoutError, "Starting up", TimeoutError],
            60,
            False,
            "sent nothing for 10.0s",
            3,
            id="one-retry-per-start",
        ),
    ],
)
async def test_claude_startup_read_retry(
    fake_startup, read_replies, budget, send_fails, error, reads
):
    provider, requests = fake_startup(read_replies, budget=budget, send_fails=send_fails)

    if error is None:
        assert await provider.initialize() is True
        assert provider._startup_ready_seen
    else:
        method = "terminal.send" if send_fails else "terminal.read"
        with pytest.raises(TerminalBackendError) as raised:
            await provider.initialize()
        assert str(raised.value) == f"herdr-core lost {method}: herdr-core {error}"

    sent = [r for _, r in requests if r["method"] == "terminal.send"]
    assert [r["params"]["text"] for r in sent] == ["claude"]
    read_calls = [(conn, r) for conn, r in requests if r["method"] == "terminal.read"]
    assert len(read_calls) == reads
    if reads > 1:
        (first, original), (second, retry), *_ = read_calls
        assert first.closed and first is not second
        assert original["id"] != retry["id"]
        # The history may hang for minutes; the screen can be read all the same.
        assert retry["params"] == {**original["params"], "lines": 0}
        after_original = requests.index((first, original)) + 1
        assert [
            (conn, r["method"]) for conn, r in requests[after_original : after_original + 2]
        ] == [
            (second, "terminal.list"),
            (second, "terminal.read"),
        ]


@pytest.mark.asyncio
async def test_claude_retries_bypass_dialog_viewport_read(fake_startup):
    provider, requests = fake_startup(
        [DIALOG, TimeoutError, DIALOG, READY_SCREEN], command=ASKS_FOR_BYPASS
    )

    assert await provider.initialize() is True
    assert provider._startup_ready_seen
    assert [r["params"]["lines"] for _, r in requests if r["method"] == "terminal.read"] == [
        500,
        0,
        0,
        500,
    ]
    assert [r["params"]["keys"] for _, r in requests if r["method"] == "terminal.keys"] == [
        ["down"],
        ["enter"],
    ]
