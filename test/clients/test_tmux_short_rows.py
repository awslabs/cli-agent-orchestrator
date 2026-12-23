"""``TmuxClient`` when tmux cuts a listing row short but exits 0.

tmux stops expanding a format after 100 ms (``FORMAT_TIME_LIMIT`` in its
``format.c``) and prints what it has so far. libtmux asks for more than a hundred
fields per row, so on a busy machine some rows come back with fields missing.
libtmux 0.70.0 raises ``LibTmuxException`` for such a row, and ``Server.sessions``
turns that into an empty list, so a live session looked like a missing one.

Every test runs a real tmux; only libtmux's copy of the reply is cut. They use
the default socket of the suite's private ``TMUX_TMPDIR`` (``test/conftest.py``),
because the ``has-session`` check goes through the bare ``tmux`` CLI.
"""

import shutil
import subprocess
import uuid

import pytest
from libtmux import neo
from libtmux.exc import LibTmuxException
from libtmux.session import Session

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome
from cli_agent_orchestrator.clients.tmux import TmuxClient, TmuxLookupError

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")

ALWAYS = 10_000


@pytest.fixture
def client(_isolated_tmux, monkeypatch):
    if _isolated_tmux is None:
        pytest.skip("needs the suite's tmux isolation; this would reach the real default server")
    monkeypatch.setattr(TmuxClient, "_LISTING_RETRY_DELAY_S", 0)
    return TmuxClient()


@pytest.fixture
def session(client, tmp_path):
    name = f"cao-short-{uuid.uuid4().hex[:8]}"
    client.create_session(name, "win", "tid-1", str(tmp_path))
    yield name
    subprocess.run(["tmux", "kill-session", "-t", f"={name}"], capture_output=True)


@pytest.fixture
def cut_rows(monkeypatch):
    """``cut_rows(command, times)``: halve the first row of the next replies."""
    real = neo.tmux_cmd
    left: dict[str, int] = {}

    def tmux_cmd(*args, **kwargs):
        proc = real(*args, **kwargs)
        for command in left:
            if command in args and left[command] > 0 and proc.stdout:
                left[command] -= 1
                values = proc.stdout[0].split(neo.FORMAT_SEPARATOR)
                kept = values[: len(values) // 2]
                proc.stdout[0] = neo.FORMAT_SEPARATOR.join(kept) + neo.FORMAT_SEPARATOR
        return proc

    monkeypatch.setattr(neo, "tmux_cmd", tmux_cmd)

    def arm(command: str, times: int) -> dict[str, int]:
        left[command] = times
        return left

    return arm


def test_the_installed_libtmux_error_is_recognised(client, session, cut_rows):
    """Fails if a libtmux bump changes the type or the wording of the error."""
    window = client._find_session(session).windows[0]
    cut_rows("list-panes", 1)

    with pytest.raises((ValueError, LibTmuxException)) as raised:
        window.panes
    assert client._is_parse_failure(raised.value)


def test_an_error_tmux_reports_is_not_a_parse_failure(client, session, tmp_path):
    gone = client._find_session(session)
    subprocess.run(["tmux", "kill-session", "-t", f"={session}"], check=True)

    with pytest.raises(LibTmuxException):
        client._read_listing("list-windows", lambda: gone.windows)


@pytest.mark.parametrize("command", ["list-sessions", "list-windows", "list-panes"])
def test_a_short_row_is_read_again(client, session, cut_rows, command):
    left = cut_rows(command, 2)

    assert client.get_pane_current_command(session, "win")
    assert left[command] == 0


def test_a_live_session_is_never_reported_missing(client, session, cut_rows):
    cut_rows("list-sessions", ALWAYS)

    with pytest.raises(TmuxLookupError):
        client.get_history(session, "win")
    with pytest.raises(TmuxLookupError):
        client.list_sessions()
    assert client.session_exists(session)


def test_cleanup_does_not_call_a_live_terminal_absent(client, session, cut_rows):
    cut_rows("list-sessions", ALWAYS)

    result = client.cleanup_terminal_exact("tid-1", session, "win")
    assert result.outcome is TerminalCleanupOutcome.UNKNOWN


def test_a_missing_session_is_reported_after_one_listing(client, session, cut_rows, monkeypatch):
    calls = []
    real = neo.tmux_cmd
    monkeypatch.setattr(neo, "tmux_cmd", lambda *a, **k: calls.append(a) or real(*a, **k))

    assert client._find_session(f"{session}-other") is None
    assert len([a for a in calls if "list-sessions" in a]) == 1


def test_create_window_keeps_a_window_it_could_not_read_back(client, session, cut_rows, tmp_path):
    # libtmux 0.70.0 reads the new window back with list-windows; the lookup of
    # the session before it uses list-sessions.
    left = cut_rows("list-windows", 1)

    assert client.create_window(session, "worker", "tid-2", str(tmp_path)) == "worker"

    assert left["list-windows"] == 0
    shown = subprocess.run(
        ["tmux", "list-windows", "-t", f"={session}", "-F", "#{window_name} #{@cao_terminal_id}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert sorted(shown) == ["win tid-1", "worker tid-2"]


def test_create_window_does_not_take_over_a_window_of_the_same_name(
    client, session, cut_rows, tmp_path
):
    """The name also belongs to a window with a terminal id, which stays its owner's."""
    client.create_window(session, "worker", "tid-2", str(tmp_path))
    cut_rows("list-windows", 1)

    client.create_window(session, "worker", "tid-3", str(tmp_path))

    shown = subprocess.run(
        ["tmux", "list-windows", "-t", f"={session}", "-F", "#{@cao_terminal_id}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert sorted(shown) == ["tid-1", "tid-2", "tid-3"]


def test_create_window_recovers_from_the_older_libtmux_error(
    client, session, monkeypatch, tmp_path
):
    """Older releases raise the ``ValueError`` of a strict ``zip`` instead."""
    real = Session.new_window

    def new_window(self, *args, **kwargs):
        real(self, *args, **kwargs)
        raise ValueError("zip() argument 2 is shorter than argument 1")

    monkeypatch.setattr(Session, "new_window", new_window)

    assert client.create_window(session, "worker", "tid-2", str(tmp_path)) == "worker"


def test_the_anti_rename_hook_survives_a_short_row(client, cut_rows, tmp_path):
    name = f"cao-short-{uuid.uuid4().hex[:8]}"
    left = cut_rows("list-windows", 1)
    try:
        client.create_session(name, "win", "tid-1", str(tmp_path))
        assert left["list-windows"] == 0
        subprocess.run(["tmux", "rename-window", "-t", f"={name}:", "renamed"], check=True)
        assert client._find_window(client._find_session(name), name, "win") is not None
    finally:
        subprocess.run(["tmux", "kill-session", "-t", f"={name}"], capture_output=True)
