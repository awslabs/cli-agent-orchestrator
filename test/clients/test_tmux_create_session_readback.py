"""``TmuxClient.create_session`` when tmux created the session but libtmux cannot read it back (#1305).

``new_session`` runs ``new-session -P`` and then builds its ``Session`` from what
tmux printed. If that read-back raises, tmux already has the session, but
the caller's rollback never fires. So ``create_session`` looks the session up
again and carries on with it, and removes it itself when that fails too.
Otherwise it is left behind and a retry under the same name fails with "Session
already exists".

Which exception the read-back raises depends on the libtmux version:

* ``ValueError`` when the output cannot be parsed (``parse_output``).
* ``IndexError`` when ``new-session`` prints nothing (``proc.stdout[0]``), on
  every supported version.
* ``TmuxObjectDoesNotExist`` on libtmux 0.51 to 0.53, whose ``new_session`` lists
  the sessions again through ``Session.from_session_id`` and raises it when the
  new id is missing from that listing ("Could not find object").

Every test runs a real tmux. Only the libtmux step after ``new-session`` is made
to fail, so the session really exists when ``create_session`` has to clean up.

These tests use the default socket, not a ``-L`` socket like the other real-tmux
tests: the cleanup goes through the bare ``tmux`` CLI (``_kill_via_cli``), which
talks to the default socket. The suite's tmux isolation (``test/conftest.py``)
points that at a private ``TMUX_TMPDIR``, and the tests skip when it is off.
"""

import shutil
import subprocess
import uuid

import pytest
from libtmux.exc import LibTmuxException, TmuxObjectDoesNotExist, TmuxSessionExists

from cli_agent_orchestrator.clients.tmux import TmuxClient, TmuxLookupError

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")


@pytest.fixture
def client(_isolated_tmux):
    if _isolated_tmux is None:
        pytest.skip("needs the suite's tmux isolation; this would reach the real default server")
    return TmuxClient()


@pytest.fixture
def session_name():
    name = f"cao-readback-{uuid.uuid4().hex[:8]}"
    yield name
    subprocess.run(["tmux", "kill-session", "-t", f"={name}"], capture_output=True)


def _tmux_has_session(name: str) -> bool:
    """Ask tmux directly, so the check shares no code with the client under test."""
    result = subprocess.run(["tmux", "has-session", "-t", f"={name}"], capture_output=True)
    return result.returncode == 0


def _session_id(name: str) -> str:
    result = subprocess.run(
        ["tmux", "display-message", "-p", "-t", f"={name}", "#{session_id}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _fail_read_back_once(client: TmuxClient, monkeypatch, error: Exception) -> None:
    """Let tmux create the session, then raise ``error`` in place of the read-back."""
    real_new_session = client.server.new_session
    calls = {"n": 0}

    def new_session(*args, **kwargs):
        session = real_new_session(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            raise error
        return session

    monkeypatch.setattr(client.server, "new_session", new_session)


def _fail_second_lookup(client: TmuxClient, monkeypatch) -> None:
    """Make the lookup after a failed read-back fail too."""

    def find_session(name):
        raise TmuxLookupError("still unreadable")

    monkeypatch.setattr(client, "_find_session", find_session)


READ_BACK_ERRORS = pytest.mark.parametrize(
    "error",
    [
        ValueError("zip() argument 2 is shorter than argument 1"),
        IndexError("list index out of range"),
        TmuxObjectDoesNotExist(),
    ],
    ids=["ValueError", "IndexError", "TmuxObjectDoesNotExist"],
)


@READ_BACK_ERRORS
def test_failed_read_back_keeps_a_session_a_second_lookup_finds(
    client, session_name, monkeypatch, tmp_path, error
):
    _fail_read_back_once(client, monkeypatch, error)

    assert client.create_session(session_name, "win", "tid-first", str(tmp_path)) == "win"
    assert _tmux_has_session(session_name)


@READ_BACK_ERRORS
def test_failed_read_back_removes_the_session_and_allows_a_retry(
    client, session_name, monkeypatch, tmp_path, error
):
    _fail_read_back_once(client, monkeypatch, error)
    _fail_second_lookup(client, monkeypatch)

    with pytest.raises(TmuxLookupError):
        client.create_session(session_name, "win", "tid-first", str(tmp_path))

    assert not _tmux_has_session(session_name)
    assert client.create_session(session_name, "win", "tid-retry", str(tmp_path)) == "win"
    assert _tmux_has_session(session_name)


def test_empty_new_session_output_removes_the_session(client, session_name, monkeypatch, tmp_path):
    """The real libtmux path: ``new-session`` succeeds but prints nothing."""
    real_cmd = client.server.cmd

    def cmd(name, *args, **kwargs):
        proc = real_cmd(name, *args, **kwargs)
        if name == "new-session":
            proc.stdout = []
        return proc

    monkeypatch.setattr(client.server, "cmd", cmd)
    _fail_second_lookup(client, monkeypatch)

    with pytest.raises(TmuxLookupError) as raised:
        client.create_session(session_name, "win", "tid-first", str(tmp_path))
    assert isinstance(raised.value.__cause__, IndexError)

    monkeypatch.undo()
    assert not _tmux_has_session(session_name)
    assert client.create_session(session_name, "win", "tid-retry", str(tmp_path)) == "win"


def test_duplicate_name_leaves_the_existing_session_alone(client, session_name, tmp_path):
    client.create_session(session_name, "win", "tid-owner", str(tmp_path))
    owner = _session_id(session_name)

    with pytest.raises(TmuxSessionExists):
        client.create_session(session_name, "win", "tid-second", str(tmp_path))

    assert _tmux_has_session(session_name)
    assert _session_id(session_name) == owner


def test_tmux_refusing_a_duplicate_leaves_the_existing_session_alone(
    client, session_name, monkeypatch, tmp_path
):
    """Two creates racing on one name: libtmux's own check misses, tmux refuses.

    That refusal is a ``LibTmuxException`` from ``new-session``'s stderr, and the
    session with that name belongs to the other create, so it must not be killed.
    """
    client.create_session(session_name, "win", "tid-owner", str(tmp_path))
    owner = _session_id(session_name)
    monkeypatch.setattr(client.server, "has_session", lambda *args, **kwargs: False)

    with pytest.raises(LibTmuxException) as raised:
        client.create_session(session_name, "win", "tid-second", str(tmp_path))
    assert not isinstance(raised.value, TmuxObjectDoesNotExist)

    assert _tmux_has_session(session_name)
    assert _session_id(session_name) == owner


def test_read_back_error_does_not_blame_a_listing(
    client, session_name, monkeypatch, tmp_path, caplog
):
    """An empty ``new-session`` output is a read-back failure, not a listing one.

    The log line and the error both have to say so, or an operator goes looking
    at ``list-sessions`` parsing.
    """
    _fail_read_back_once(client, monkeypatch, IndexError("list index out of range"))
    _fail_second_lookup(client, monkeypatch)

    with caplog.at_level("ERROR", logger="cli_agent_orchestrator.clients.tmux"):
        with pytest.raises(TmuxLookupError) as raised:
            client.create_session(session_name, "win", "tid-first", str(tmp_path))

    message = str(raised.value)
    assert "read back new tmux session" in message
    assert "listing" not in message
    assert "has been removed" in message
    logged = [r.getMessage() for r in caplog.records if session_name in r.getMessage()]
    assert logged and all("listing" not in line for line in logged)


def test_failed_cleanup_is_not_reported_as_removed(client, session_name, monkeypatch, tmp_path):
    """If the CLI kill fails and tmux still has the session, the error says so."""
    _fail_read_back_once(client, monkeypatch, IndexError("list index out of range"))
    _fail_second_lookup(client, monkeypatch)
    monkeypatch.setattr(client, "_kill_via_cli", lambda *args, **kwargs: False)

    with pytest.raises(TmuxLookupError) as raised:
        client.create_session(session_name, "win", "tid-first", str(tmp_path))

    assert _tmux_has_session(session_name)
    message = str(raised.value)
    assert "has been removed" not in message
    assert f"tmux kill-session -t '={session_name}'" in message


def test_session_already_gone_still_reports_a_retry_can_work(
    client, session_name, monkeypatch, tmp_path
):
    """The CLI kill also fails when there is no session left to kill.

    That leaves nothing to block a retry, so the error must not claim one.
    """
    real_new_session = client.server.new_session

    def new_session(*args, **kwargs):
        real_new_session(*args, **kwargs)
        subprocess.run(["tmux", "kill-session", "-t", f"={session_name}"], check=True)
        raise IndexError("list index out of range")

    monkeypatch.setattr(client.server, "new_session", new_session)

    with pytest.raises(TmuxLookupError) as raised:
        client.create_session(session_name, "win", "tid-first", str(tmp_path))
    assert "has been removed" in str(raised.value)

    monkeypatch.undo()
    assert client.create_session(session_name, "win", "tid-retry", str(tmp_path)) == "win"
