"""A browser view's client is locked to the pane it was granted (issue #1112).

Real tmux and real PTY clients: a view attached to a trusted terminal in a
window that also holds an agent CAO refuses input to must not be able to reach
that agent through the tmux client it runs. The client is what a monitored
``POST /terminals/{id}/input`` is not: it has a prefix, a command prompt, a
mouse and tmux's own key bindings, so before this change its owner could type
into any pane of the window, or run ``run-shell`` from the prefix prompt.

Each test below is one of those routes, plus the two the web terminal needs to
keep: typing and wheel scrolling. They fail on the unlocked view and pass with
``web_view_attach_argv``'s key lock.
"""

import os
import pty
import shutil
import subprocess
import time
import uuid

import pytest

pytestmark = pytest.mark.integration


def _needs_tmux(_isolated_tmux):
    if _isolated_tmux is None or not shutil.which("tmux"):
        pytest.skip("needs tmux, and the suite's tmux isolation")


def _wait_until(ready, timeout=10.0, what="condition"):
    deadline = time.monotonic() + timeout
    while not ready():
        assert time.monotonic() < deadline, f"not ready after {timeout:g} s: {what}"
        time.sleep(0.05)


class _Board:
    """One tmux session with a two-pane window, driven through ``TmuxClient``."""

    def __init__(self, client, session):
        self.client = client
        self.session = session
        self.window = f"{session}:work"

    def tmux(self, *command):
        result = self.client.server.cmd(*command)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def panes(self):
        """``(own, other)`` pane ids: own is the left (first) pane."""
        ids = self.tmux("list-panes", "-t", self.window, "-F", "#{pane_id}")
        return [line.strip() for line in ids if line.strip()]

    def text(self, pane):
        return "\n".join(self.tmux("capture-pane", "-p", "-t", pane))

    def active(self):
        return self.tmux("display-message", "-p", "-t", self.window, "#{pane_id}")[0].strip()

    def windows(self):
        return sorted(
            line.strip()
            for line in self.tmux("list-windows", "-t", self.session, "-F", "#{window_name}")
            if line.strip()
        )

    def in_mode(self, pane):
        return self.tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}")[0].strip() == "1"

    def at(self, pane, dy=0.5, dx=0.5):
        """1-based SGR mouse coordinates inside a pane, as xterm.js sends them."""
        left, top, width, height = (
            int(part)
            for part in self.tmux(
                "display-message",
                "-p",
                "-t",
                pane,
                "#{pane_left},#{pane_top},#{pane_width},#{pane_height}",
            )[0]
            .strip()
            .split(",")
        )
        return int(left + width * dx) + 1, int(top + height * dy) + 1

    def click(self, pane):
        col, row = self.at(pane)
        return f"\x1b[<0;{col};{row}M\x1b[<0;{col};{row}m".encode()

    def wheel(self, pane):
        col, row = self.at(pane)
        return f"\x1b[<64;{col};{row}M".encode()


@pytest.fixture
def board(_isolated_tmux):
    _needs_tmux(_isolated_tmux)
    from cli_agent_orchestrator.clients.tmux import TmuxClient

    client = TmuxClient()
    client._set_server_exit_empty_off()
    session = f"cao-lock-{uuid.uuid4().hex[:8]}"
    board = _Board(client, session)
    board.tmux("new-session", "-d", "-s", session, "-n", "work", "bash", "--norc", "--noprofile")
    board.tmux("split-window", "-h", "-t", board.window, "bash", "--norc", "--noprofile")
    board.tmux("select-pane", "-t", board.panes()[0])
    try:
        yield board
    finally:
        client.kill_web_views(session)
        board.tmux("kill-session", "-t", session)


class _ViewClient:
    """A browser view attached to the board's window, in a PTY like ``/ws``."""

    def __init__(self, board):
        self.board = board
        self.fd: int = -1
        self.proc = None

    def __enter__(self):
        from cli_agent_orchestrator.clients.tmux import web_view_attach_argv

        argv = web_view_attach_argv(self.board.session, self.board.window)
        self.fd, tty = pty.openpty()
        self.proc: subprocess.Popen = subprocess.Popen(
            argv,
            stdin=tty,
            stdout=tty,
            stderr=tty,
            env={**os.environ, "TERM": "xterm-256color"},
            close_fds=True,
        )
        os.close(tty)
        pid = self.proc.pid
        _wait_until(
            lambda: str(pid) in self._attached_clients(),
            what="the view client to attach",
        )
        return self

    def _attached_clients(self):
        return "\n".join(self.board.tmux("list-clients", "-F", "#{client_pid} #{client_session}"))

    def send(self, data):
        os.write(self.fd, data)

    def __exit__(self, *exc):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
        if self.fd >= 0:
            os.close(self.fd)


def test_typing_reaches_the_pane_the_view_was_granted(board):
    own, other = board.panes()
    with _ViewClient(board) as view:
        view.send(b"echo LOCKED_TYPING\n")
        _wait_until(lambda: "LOCKED_TYPING" in board.text(own), what="typed text")
    assert "LOCKED_TYPING" not in board.text(other)


def test_editing_and_control_keys_reach_the_pane(board):
    """The lock is tmux's key table, not a filter on printable keys only."""
    own, _ = board.panes()
    with _ViewClient(board) as view:
        view.send(b"echo BACC")
        _wait_until(lambda: "BACC" in board.text(own), what="the first line")
        view.send(b"\x7f")  # Backspace edits the line: unbound, forwarded
        view.send(b"K\r")
        _wait_until(lambda: "BACK" in board.text(own), what="BACK")

        view.send(b"echo DISCARD_ME")
        _wait_until(lambda: "DISCARD_ME" in board.text(own), what="the second line")
        view.send(b"\x03")  # Ctrl+C discards it: unbound, forwarded
        _wait_until(lambda: "^C" in board.text(own), what="Ctrl+C")
        view.send(b"echo AFTER_CANCEL\r")
        _wait_until(lambda: "AFTER_CANCEL" in board.text(own), what="typing after Ctrl+C")
    # Echoed once while typed; a second line would mean the discarded line ran.
    assert board.text(own).count("DISCARD_ME") == 1


def test_the_prefix_runs_no_tmux_command(board, tmp_path):
    """``prefix c`` made a window, ``prefix :`` opened tmux's command prompt."""
    sentinel = tmp_path / "run-shell-ran"
    own, other = board.panes()
    with _ViewClient(board) as view:
        view.send(b"\x02c")  # new window in the view's session
        view.send(f"\x02:run-shell 'touch {sentinel}'\r".encode())
        view.send(b"echo PREFIX_DONE\r")
        _wait_until(
            lambda: "PREFIX_DONE" in board.text(own) or "PREFIX_DONE" in board.text(other),
            what="typing after the prefix keys",
        )
    assert not sentinel.exists()


def test_prefix_cannot_switch_to_the_other_pane(board):
    own, other = board.panes()
    before = board.active()
    with _ViewClient(board) as view:
        view.send(b"\x02o")  # next pane
        view.send(b"echo SWITCH_DONE\r")
        _wait_until(
            lambda: "SWITCH_DONE" in board.text(own) or "SWITCH_DONE" in board.text(other),
            what="typing after prefix o",
        )
    assert board.active() == before
    assert "SWITCH_DONE" in board.text(own)
    assert "SWITCH_DONE" not in board.text(other)


def test_a_mouse_click_and_text_in_one_frame_stay_in_the_granted_pane(board):
    """The click used to select the pane under the cursor before the text ran."""
    own, other = board.panes()
    before = board.active()
    with _ViewClient(board) as view:
        view.send(board.click(other) + b"echo CLICK_CANARY\r")
        _wait_until(
            lambda: "CLICK_CANARY" in board.text(own) or "CLICK_CANARY" in board.text(other),
            what="text sent with the click",
        )
    assert board.active() == before
    assert "CLICK_CANARY" in board.text(own)
    assert "CLICK_CANARY" not in board.text(other)


def test_a_right_click_opens_no_menu_and_selects_no_pane(board):
    own, other = board.panes()
    before = board.active()
    with _ViewClient(board) as view:
        view.send(b"\x1b[<2;%d;%dM" % board.at(other))  # button 2: right click
        view.send(b"echo MENU_CANARY\r")
        _wait_until(
            lambda: "MENU_CANARY" in board.text(own) or "MENU_CANARY" in board.text(other),
            what="typing after a right click",
        )
    assert board.active() == before
    assert "MENU_CANARY" in board.text(own)
    assert "MENU_CANARY" not in board.text(other)


def test_the_wheel_still_scrolls_back(board):
    own, _ = board.panes()
    with _ViewClient(board) as view:
        view.send(b"seq 1 200\r")
        _wait_until(lambda: "200" in board.text(own), what="scrollback")
        view.send(board.wheel(own))
        _wait_until(lambda: board.in_mode(own), what="copy mode from the wheel")


def test_the_wheel_over_the_other_pane_does_not_switch_to_it(board):
    own, other = board.panes()
    before = board.active()
    with _ViewClient(board) as view:
        view.send(b"seq 1 200\r")
        _wait_until(lambda: "200" in board.text(own), what="scrollback")
        view.send(board.wheel(own))
        _wait_until(lambda: board.in_mode(own), what="copy mode from the wheel")
        # In copy mode tmux looks keys up in the copy-mode table, whose wheel
        # bindings exist for every pane. They must not move the active pane.
        view.send(board.wheel(other))
        time.sleep(0.3)
    assert board.active() == before
    assert "200" in board.text(own)


def test_the_agent_session_keeps_its_prefix_for_the_operator(board):
    """Only the view's session is locked; the operator's attach is untouched."""
    own, other = board.panes()
    board.tmux("select-pane", "-t", own)
    keyboard, tty = pty.openpty()
    person = subprocess.Popen(
        ["tmux", "attach-session", "-t", board.session],
        stdin=tty,
        stdout=tty,
        stderr=tty,
        env={**os.environ, "TERM": "xterm-256color"},
        close_fds=True,
    )
    os.close(tty)
    try:
        _wait_until(
            lambda: str(person.pid)
            in "\n".join(board.tmux("list-clients", "-F", "#{client_pid} #{client_session}")),
            what="the operator client to attach",
        )
        os.write(keyboard, b"\x02o")
        _wait_until(lambda: board.active() == other, what="the operator to switch pane")
    finally:
        person.kill()
        person.wait()
        os.close(keyboard)
