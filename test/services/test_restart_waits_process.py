"""A real cao-server process, killed with SIGKILL between two commits and started again (#1904).

The server, its startup, its routes, its sweep and its database file are real.
Only the panes are not: typing appends to a file, and every terminal is idle
unless its id is in the ``busy`` file. The ``first`` file can say which of the
two deliveries, the POST's own or the sweep's, types the first message; its
receiver is then busy from that moment.
"""

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

import pytest

C, S, W = "cccc0001", "aaaa0002", "bbbb0003"

# argv: port, function to stop after ("" for none), which of its commits.
_SERVER = r"""
import os, signal, sys, time
from pathlib import Path

import uvicorn
from sqlalchemy import event
from sqlalchemy.orm import Session

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import delegation_callback_service as svc
from cli_agent_orchestrator.services import inbox_service, terminal_service

port, stop_after, nth = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
home = Path(os.environ["CAO_HOME_DIR"])


class Monitor:
    def get_status(self, terminal_id):
        busy = (home / "busy").read_text().split()
        return TerminalStatus.PROCESSING if terminal_id in busy else TerminalStatus.IDLE

    def started_on_last_input(self, _terminal_id):
        return True


def type_text(terminal_id, text, **_kwargs):
    if "cannot be typed" in text:
        raise RuntimeError("lost while typing")
    if (home / "first").read_text() and not (home / "typed").read_text():
        (home / "busy").write_text(terminal_id)  # it starts to work on the first message
    with open(home / "typed", "a") as typed:
        typed.write(f"{terminal_id} {text.splitlines()[0]}\n")
    return 0


class Panes:
    dispatch_input = staticmethod(type_text)
    get_output = staticmethod(lambda *_args: "the screen")
    history_unavailable = staticmethod(lambda *_args, **_kwargs: False)


svc.status_monitor = inbox_service.status_monitor = Monitor()
svc.terminal_service = inbox_service.terminal_service = Panes
inbox_service.INBOX_SUBMIT_CONFIRMATION = False
inbox_service.INBOX_RECONCILE_GRACE_SECONDS = 0
main.INBOX_RECONCILE_INTERVAL = 0.2
main.INBOX_IMMEDIATE_DELIVERY_WAIT = 15  # a slow machine must not change the POST's answer
terminal_service.reattach_surviving_terminals = lambda: 0

deliver = inbox_service.InboxService.deliver_pending


def deliver_in_order(self, *args, **kwargs):
    first, is_post = (home / "first").read_text(), kwargs.get("report_to_sender") is not None
    while first == "sweep" and is_post and not (home / "typed").read_text():
        time.sleep(0.01)
    if first == "post" and not is_post and not (home / "typed").read_text():
        return 0
    return deliver(self, *args, **kwargs)


inbox_service.InboxService.deliver_pending = deliver_in_order

database.init_db()
if database.get_terminal_metadata("cccc0001") is None:
    for terminal_id, caller_id in (("cccc0001", None), ("aaaa0002", "cccc0001"), ("bbbb0003", "aaaa0002")):
        database.create_terminal(
            terminal_id, "cao-test-1904", terminal_id, "claude_code", "developer", caller_id=caller_id
        )

commits = 0


def committed(_session):
    global commits
    frame = sys._getframe()
    while frame is not None and frame.f_code.co_name != stop_after:
        frame = frame.f_back
    commits += frame is not None
    if commits == nth:
        os.kill(os.getpid(), signal.SIGKILL)


if stop_after:
    event.listen(Session, "after_commit", committed)
uvicorn.run(main.app, host="127.0.0.1", port=port, log_level="warning")
"""


class Server:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.process: subprocess.Popen | None = None
        (home / "busy").write_text("")
        (home / "typed").write_text("")
        (home / "first").write_text("")

    def start(self, stop_after: str = "", nth: int = 1, *, serves: bool = True) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith("CAO_")}
        env.update(CAO_HOME_DIR=str(self.home), HOME=str(self.home), CAO_API_PORT=str(self.port))
        self.log = open(self.home / "server.log", "a")
        self.process = subprocess.Popen(
            [sys.executable, "-c", _SERVER, str(self.port), stop_after, str(nth)],
            env=env,
            stdout=self.log,
            stderr=self.log,
        )
        if serves:
            self.wait_for(lambda: self._request("GET", "/health") is not None)

    def set_busy(self, *terminal_ids: str) -> None:
        """In one step: a half-written file would show a busy terminal as idle."""
        (self.home / "busy.new").write_text(" ".join(terminal_ids))
        os.replace(self.home / "busy.new", self.home / "busy")

    def _request(self, method: str, path: str):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError:
            raise  # the server answered; only a dead server gives None
        except (urllib.error.URLError, ConnectionError):
            return None

    def send(self, sender: str, receiver: str, text: str):
        """The answer of the POST, or None when the server died before it answered."""
        query = urllib.parse.urlencode({"sender_id": sender, "message": text})
        return self._request("POST", f"/terminals/{receiver}/inbox/messages?{query}")

    def wait_for(self, condition) -> None:
        deadline = time.monotonic() + 60
        while not condition():
            if time.monotonic() > deadline:
                pytest.fail(f"timed out; server log: {(self.home / 'server.log').read_text()}")
            time.sleep(0.05)

    def was_killed(self) -> None:
        assert self.process.wait(60) == -signal.SIGKILL
        self.log.close()

    def rows(self, query: str) -> list:
        (path,) = self.home.glob("db/*.db")
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            return db.execute(query).fetchall()

    def open_waits(self) -> list:
        return self.rows("SELECT caller_id, worker_id FROM delegation_edges WHERE state = 'open'")

    def typed_into(self, terminal_id: str) -> list:
        lines = (self.home / "typed").read_text().splitlines()
        return [line[9:] for line in lines if line.startswith(terminal_id)]


@pytest.fixture
def server(tmp_path):
    server = Server(tmp_path)
    yield server
    if server.process is not None and server.process.poll() is None:
        server.process.kill()
        server.process.wait(10)
    server.log.close()


@pytest.mark.parametrize(
    "text, stops, notice",
    [
        ("do this", [("create_inbox_message", 1)], "[CAO auto-forward] Worker bbbb0003"),
        (
            "do this",
            [("update_message_status", 1), ("arm_typed_edges", 1)],
            "[CAO auto-forward] Worker bbbb0003",
        ),
        (
            "cannot be typed",
            [("update_message_status", 2)],
            "[CAO delivery failed] Your message 1 to worker bbbb0003",
        ),
    ],
    ids=["stored", "claimed, then again during the recovery", "failed"],
)
def test_the_sender_hears_once_after_a_kill(server, text, stops, notice):
    server.start(*stops[0])
    assert server.send(S, W, text) is None
    server.was_killed()
    for stop in stops[1:]:
        server.start(*stop, serves=False)
        server.was_killed()
        # Killed inside the recovery: it has begun, and S has heard nothing yet.
        assert server.open_waits() == [(S, W)]
        assert server.rows("SELECT 1 FROM inbox WHERE is_system_notice = 1") == []

    server.start()
    server.wait_for(lambda: server.typed_into(S) and not server.open_waits())
    time.sleep(1)  # five more sweeps

    (told,) = server.typed_into(S)
    assert told.startswith(notice)


# The POST answers "delivered" only for its own typing. When the sweep types the
# message first, the POST finds nothing to do and says "queued".
either_order = pytest.mark.parametrize(
    "first, answer", [("post", "delivered"), ("sweep", "queued")], ids=["post", "sweep"]
)


@either_order
def test_a_stored_answer_is_not_reported_as_silence_after_a_kill(server, first, answer):
    (server.home / "first").write_text(first)
    server.start("create_inbox_message", 2)
    assert server.send(S, W, "a question")["delivery"] == answer
    assert server.typed_into(W) == ["a question"]
    assert server.send(W, S, "the answer") is None
    server.was_killed()

    server.set_busy()
    server.start()
    server.wait_for(lambda: server.typed_into(S) and not server.open_waits())
    time.sleep(1)  # five more sweeps

    assert server.typed_into(S) == ["the answer"]
    assert server.typed_into(W) == ["a question"]


@either_order
def test_an_answer_to_both_requests_is_all_the_sender_gets_after_a_kill(server, first, answer):
    """The follow-up shares the wait that the answer ends, and is still waiting to be typed."""
    (server.home / "first").write_text(first)
    server.start()
    assert server.send(S, W, "a question")["delivery"] == answer
    server.set_busy(S, W)
    server.send(S, W, "one more detail")
    server.send(W, S, "the answer to both")
    server.process.kill()
    server.was_killed()

    server.set_busy()
    server.start()
    server.wait_for(lambda: server.typed_into(S) and not server.open_waits())
    time.sleep(1)  # five more sweeps

    assert server.typed_into(W) == ["a question", "one more detail"]
    assert server.typed_into(S) == ["the answer to both"]


def test_no_wait_is_left_when_the_follow_up_and_then_the_reply_fail_before_a_kill(server):
    """S was told about its follow-up. The server dies right after it unlinks W's failed reply."""
    server.start("clear_reply_in_flight", 2)
    server.set_busy(S, W)
    server.send(S, W, "a follow-up that cannot be typed")
    server.send(W, S, "progress that cannot be typed")
    server.set_busy(S)
    server.wait_for(lambda: server.rows("SELECT 1 FROM inbox WHERE id = 1 AND status = 'failed'"))
    server.wait_for(lambda: server.rows("SELECT 1 FROM inbox WHERE is_system_notice = 1"))
    server.set_busy()
    server.was_killed()

    server.start()
    server.wait_for(lambda: server.typed_into(W) and server.typed_into(S))
    time.sleep(1)  # five more sweeps

    assert server.open_waits() == []
    (told,) = server.typed_into(S)
    assert told.startswith("[CAO delivery failed] Your message 1 to terminal bbbb0003")
