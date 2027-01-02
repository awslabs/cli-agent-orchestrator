from test.providers.claude_bypass_dialog import ASKS_FOR_BYPASS, DIALOG
from test.providers.claude_ready_screen import READY_SCREEN
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.backends.base import HistoryUnavailableError, TerminalBackendError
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


def _down(dialog):
    """The dialog after the Down key: the cursor is on "Yes, I accept"."""
    moved = dialog.replace("❯ No, exit", "  No, exit").replace("  Yes, I", "❯ Yes, I")
    assert moved != dialog
    return moved


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [1, 4])
@pytest.mark.parametrize("key", ["Down", "Enter"])
async def test_a_dialog_key_that_a_hang_refused_is_tried_again(
    fake_startup, monkeypatch, key, refused
):
    """Nothing was typed, so CAO looks at the dialog again and then sends the key it needs."""
    before = DIALOG if key == "Down" else _down(DIALOG)
    screens = [DIALOG, DIALOG] + [before, before] * refused + [READY_SCREEN]
    provider, _requests = fake_startup(screens, command=ASKS_FOR_BYPASS)
    monkeypatch.setattr(claude_code.asyncio, "sleep", AsyncMock())
    typed, left = [], [refused]

    def send(_session, _window, name):
        if name == key and left[0]:
            left[0] -= 1
            raise HistoryUnavailableError()
        typed.append(name)

    monkeypatch.setattr(registry.get_backend(), "send_special_key", send)
    assert await provider.initialize() is True
    assert provider._startup_ready_seen
    assert typed == ["Down", "Enter"]


TRUST = "Quick safety check\n ❯ 1. Yes, I trust this folder\n   2. No, exit"
UPGRADE = "Newer Opus model available\n ❯ 1. Yes\n   2. No"


@pytest.mark.asyncio
@pytest.mark.parametrize("dialog", [TRUST, UPGRADE], ids=["trust", "upgrade"])
async def test_after_a_refused_key_only_a_dialog_on_the_screen_gets_a_key(
    fake_startup, monkeypatch, dialog
):
    """Somebody answered it by hand, say. It is still in the history, above the next question."""
    provider, _requests = fake_startup([])
    clock = [0.0]
    monkeypatch.setattr(claude_code, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(claude_code.asyncio, "sleep", sleep)
    other = "Delete all files?\n ❯ 1. Yes\n   2. No"
    asked, typed = [], []

    def read(*_args, visible_only=False, **_options):
        if not asked:
            return dialog
        return other if visible_only else f"{dialog}\n{other}"

    def send(_session, _window, key):
        asked.append(key)
        if len(asked) == 1:
            raise HistoryUnavailableError()
        typed.append(key)

    monkeypatch.setattr(registry.get_backend(), "get_history", read)
    monkeypatch.setattr(registry.get_backend(), "send_special_key", send)
    monkeypatch.setattr(registry.get_backend(), "send_keys", send)
    await provider._handle_startup_prompts(outer_timeout=60)
    assert (len(asked), typed) == (1, [])


@pytest.mark.asyncio
async def test_a_refused_key_ends_with_the_time_for_the_start(fake_startup, monkeypatch):
    provider, _requests = fake_startup([DIALOG] * 50, budget=60, command=ASKS_FOR_BYPASS)
    clock = [0.0]
    monkeypatch.setattr(claude_code, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def sleep(seconds):
        clock[0] += 10 * seconds

    monkeypatch.setattr(claude_code.asyncio, "sleep", sleep)

    def refuse(*_args):
        raise HistoryUnavailableError()

    monkeypatch.setattr(registry.get_backend(), "send_special_key", refuse)
    await provider._handle_startup_prompts(outer_timeout=60, command=ASKS_FOR_BYPASS)
    assert clock[0] == 60 and not provider._startup_ready_seen
