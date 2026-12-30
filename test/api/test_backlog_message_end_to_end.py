"""Ready work reaches an idle conductor's terminal once, also over a server restart (#1648).

The real app, inbox, delivery and dispatch run over HTTP on a loopback port. Only the pane, the
provider and the status monitor are replaced. The last tests use real tmux sessions on the suite's
private server.
"""

import json
import shutil
import subprocess
import threading
import time
from test.api.test_backlog import isolated  # noqa: F401
from test.api.test_backlog_attempts import clock, rows  # noqa: F401
from test.api.test_backlog_conductor import (  # noqa: F401
    CONDUCTOR,
    SESSION,
    WORKPLACE,
    cao,
    terminal,
)
from test.api.test_backlog_wakes import SECOND, configure
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401
from test.hooks.test_stop_hook import call, live_server, one_ready_item
from unittest.mock import MagicMock

import pytest

from cli_agent_orchestrator.clients import database as db_client
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.inbox_service import inbox_service
from cli_agent_orchestrator.services.status_monitor import StatusObservation

SENDING = {"mode": "on", "message": True}


class Pane:
    """What the conductor's terminal was given. Its turn starts with the text and ends on ``idle``."""

    def __init__(self, status):
        self.typed: list[str] = []
        self.status = status
        self.got_text = threading.Event()

    def send_keys(self, _session, _window, text, **_kwargs):
        self.typed.append(text)
        self.status = TerminalStatus.PROCESSING
        self.got_text.set()

    def idle(self):
        self.status = TerminalStatus.IDLE
        inbox_service.deliver_pending(CONDUCTOR)

    def get_history(self, *_args, **_kwargs):
        return ""

    def get_pane_current_command(self, *_args):
        return "agent"

    def supports_event_inbox(self):
        return False

    def batches_inbox_messages(self):
        return False

    def has_recent_client_input(self, *_args):
        return False


@pytest.fixture
def pane(monkeypatch):
    found = Pane(TerminalStatus.IDLE)
    monitor = MagicMock()
    monitor.get_status.side_effect = lambda _terminal_id: found.status
    monitor.output_generation.return_value = 7
    monitor.probe_execution_evidence.return_value = False
    monitor.status_observation.side_effect = lambda _terminal_id: StatusObservation(
        found.status, 100 if found.typed else 7
    )
    provider = MagicMock(
        supports_direct_status_probe=False,
        requires_whole_draft_for_inbox=False,
        execution_evidence_ambiguous=False,
        assume_processing_on_dispatch=False,
        blocks_orchestrated_input_while_waiting_user_answer=False,
        paste_enter_count=1,
        paste_submit_delay=0.0,
        shell_baseline=None,
    )
    for module in (inbox_module, terminal_service):
        monkeypatch.setattr(module, "status_monitor", monitor)
        monkeypatch.setattr(module, "get_backend", lambda: found)
    monkeypatch.setattr(inbox_module, "INBOX_SUBMIT_CONFIRM_TIMEOUT", 0.0)
    monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda *_args: None)
    monkeypatch.setattr(terminal_service, "inject_memory_context", lambda text, *_args: text)
    monkeypatch.setattr(
        terminal_service.provider_manager, "get_provider", lambda _terminal_id: provider
    )
    return found


def passes(port, clock, *seconds):
    for step in seconds:
        clock[0] += step * SECOND
        call(port, "POST", f"{WORKPLACE}/refresh")


def outcome(port):
    (wake,) = call(port, "GET", f"{WORKPLACE}/wakes")["wakes"]
    return wake["path"], wake["status"], [item["key"] for item in wake["items"]]


def check_text(text):
    first, second = text.split("\n")
    assert first.startswith('ready: a-1 (light) "Fix the sweep" [backlog demo wake ')
    assert second.startswith("This list may be out of date")


def test_an_idle_conductor_is_told_once(cao, tmp_path, clock, pane):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    with live_server() as port:
        one_ready_item(port, tmp_path)
        assert pane.got_text.wait(20)
        passes(port, clock, 5, 30)
        assert outcome(port) == ("message", "pasted", ["a-1"])
        # The turn ends with the item still ready, and later passes find it told already.
        pane.idle()
        passes(port, clock, 300, 300)
        pane.idle()
    (text,) = pane.typed
    check_text(text)
    assert rows(database, "SELECT status FROM inbox") == [("delivered",)]


@pytest.mark.parametrize("restart", ["while_it_waits", "before_it_is_recorded", "after_it"])
def test_a_restart_in_between_still_tells_it_once(cao, tmp_path, clock, pane, monkeypatch, restart):
    from cli_agent_orchestrator.services.backlog import wakes

    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    if restart != "after_it":
        pane.status = TerminalStatus.PROCESSING
    with monkeypatch.context() as patch, live_server() as port:
        if restart == "before_it_is_recorded":
            patch.setattr(wakes, "_queued", lambda *_args: True)
        one_ready_item(port, tmp_path)
        if restart == "after_it":
            assert pane.got_text.wait(20)
        else:
            assert pane.typed == []
    with live_server() as port:
        passes(port, clock, 5)
        pane.idle()
        passes(port, clock, 5, 30)
        pane.idle()
        passes(port, clock, 300)
        assert outcome(port) == ("message", "pasted", ["a-1"])
        shown = call(port, "GET", "/backlog/status?workplace=demo")["wake"]
    (text,) = pane.typed
    check_text(text)
    assert (shown["message_path"], shown["outstanding"]) == ("ok", None)
    kinds = [
        json.loads(payload)["delivery"]
        for (payload,) in rows(
            database, "SELECT payload FROM backlog_history WHERE kind='backlog.wake_delivered'"
        )
    ]
    assert kinds == ["pasted"]


@pytest.mark.parametrize("taken_back", [False, True])
def test_a_wake_up_message_is_typed_together_with_an_agents_message(
    cao, tmp_path, clock, pane, monkeypatch, taken_back
):
    """Both waited for the same busy conductor, so they come in one turn (#1904)."""
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    pane.status = TerminalStatus.PROCESSING
    monkeypatch.setattr(pane, "batches_inbox_messages", lambda: True)
    monkeypatch.setattr(terminal_service, "input_box_is_empty", lambda _terminal_id: True)
    monkeypatch.setattr(inbox_module, "INBOX_BATCH_MIN_AGE_SECONDS", 0)
    with live_server() as port:
        one_ready_item(port, tmp_path)
        db_client.create_inbox_message("aaaa0001", CONDUCTOR, "The tests pass.")
        if taken_back:
            call(port, "POST", f"{WORKPLACE}/wakes/withdraw")
        assert pane.typed == []
        pane.idle()
        if taken_back:
            assert (pane.typed, ledger(port)) == (["The tests pass."], ["withdrawn"])
            return
        passes(port, clock, 5, 30)
        pane.idle()
        passes(port, clock, 5)
        assert outcome(port) == ("message", "pasted", ["a-1"])
    (text,) = pane.typed
    header, wake, other = text.split("\n\n")
    assert "2 messages were waiting" in header
    check_text(wake.split("]\n", 1)[1])
    assert other.endswith(", sender aaaa0001]\nThe tests pass.")
    assert rows(database, "SELECT status FROM inbox") == [("delivered",)] * 2


# ------------------------------------------------------------------ real tmux


def tmux(*arguments, check=True):
    return subprocess.run(["tmux", *arguments], check=check, capture_output=True, text=True).stdout


@pytest.fixture
def session(pane, monkeypatch):
    """The conductor's real tmux session, and another one that keeps the server running."""
    from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend

    backend = TmuxBackend()
    for module in (inbox_module, terminal_service):
        monkeypatch.setattr(module, "get_backend", lambda: backend)
    names = (SESSION, "zz-bystander")
    for name in names:
        tmux("new-session", "-d", "-x", "400", "-s", name, "-n", "w", "exec cat")
    yield SESSION
    for name in names:
        tmux("kill-session", "-t", f"={name}", check=False)


def eventually(check):
    deadline = time.monotonic() + 20
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert check()


def ledger(port):
    return [wake["status"] for wake in call(port, "GET", f"{WORKPLACE}/wakes")["wakes"]]


def needs(port):
    return [row["reason"] for row in call(port, "GET", f"{WORKPLACE}/needs-you")["items"]]


needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")


@needs_tmux
def test_the_text_reaches_a_real_session_once(cao, tmp_path, clock, session):
    configure(cao[1], SENDING, mcp=True)
    with live_server() as port:
        one_ready_item(port, tmp_path)
        eventually(lambda: "Fix the sweep" in tmux("capture-pane", "-p", "-t", f"{session}:w"))
        passes(port, clock, 5, 30, 300)
        assert outcome(port) == ("message", "pasted", ["a-1"])
        assert needs(port) == []
    # `cat` shows the typed line and its own copy of it.
    assert tmux("capture-pane", "-p", "-t", f"{session}:w").count("ready: a-1") == 2
    assert "ready:" not in tmux("capture-pane", "-p", "-t", "zz-bystander:w")


@needs_tmux
@pytest.mark.parametrize("server", ["other_sessions_left", "no_tmux_server"])
def test_a_conductor_whose_session_is_gone_is_never_told_and_you_are(
    cao, tmp_path, clock, session, server
):
    """CAO still calls the terminal idle and its launch live, before and after a restart."""
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    tmux("kill-session", "-t", f"={session}")
    if server == "no_tmux_server":
        tmux("kill-session", "-t", "=zz-bystander")

    def failed(count):
        eventually(lambda: rows(database, "SELECT status FROM inbox") == [("failed",)] * count)

    with live_server() as port:
        one_ready_item(port, tmp_path)
        failed(1)
        passes(port, clock, 5)
        assert ledger(port) == ["failed"]
    with live_server() as port:
        for count in (2, 3):
            passes(port, clock, 1_800)
            failed(count)
            passes(port, clock, 5)
            if server == "other_sessions_left":
                assert "ready:" not in tmux("capture-pane", "-p", "-t", "zz-bystander:w")
        shown = call(port, "GET", "/backlog/status?workplace=demo")["wake"]
        assert (shown["conductor_gate"], shown["message_path"]) == ("live", "failing")
        assert "wake_failing" in needs(port)
        passes(port, clock, 1_800, 1_800)
        failed(3)
        assert ledger(port) == ["failed"] * 3
        # No work is lost: the item is still ready, and the next conductor gets it.
        listed = call(port, "GET", f"{WORKPLACE}/items?state=ready")["items"]
        assert [item["key"] for item in listed] == ["a-1"]
        if server == "other_sessions_left":
            terminal("c0c0c0c0", "zz-bystander", profile="cao_conductor", cwd=str(tmp_path))
            call(port, "PUT", f"{WORKPLACE}/conductor", {"terminal_id": "c0c0c0c0"})
            passes(port, clock, 5)
            eventually(
                lambda: "Fix the sweep" in tmux("capture-pane", "-p", "-t", "zz-bystander:w")
            )
            passes(port, clock, 5, 30)
            assert ledger(port) == ["pasted"] + ["failed"] * 3
            # Its late mark lasts until the item is started.
            assert needs(port) == ["late"]


@needs_tmux
def test_a_gone_session_that_no_longer_reads_idle_is_told_to_you_too(
    cao, tmp_path, clock, session, pane
):
    """With no known status the inbox never tries, so the messages only wait."""
    configure(cao[1], SENDING, mcp=True)
    tmux("kill-session", "-t", f"={session}")
    pane.status = TerminalStatus.UNKNOWN
    with live_server() as port:
        one_ready_item(port, tmp_path)
        passes(port, clock, 1_800, 1_800, 1_800)
        assert ledger(port) == ["queued", "withdrawn", "withdrawn", "withdrawn"]
        assert "wake_stalled" in needs(port)
