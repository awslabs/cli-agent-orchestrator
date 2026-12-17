"""``TmuxClient.create_session`` when tmux created the session but libtmux cannot read it back (#1305).

``new_session`` runs ``new-session -P`` and then builds its ``Session`` from what
tmux printed. If that read-back raises, tmux already has the session, but
``create_session`` never returns, so the caller's rollback never fires. Unless
``create_session`` removes the session itself, it is left behind and a retry
under the same name fails with "Session already exists".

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


@pytest.mark.parametrize(
    "error",
    [
        ValueError("zip() argument 2 is shorter than argument 1"),
        IndexError("list index out of range"),
        TmuxObjectDoesNotExist(),
    ],
    ids=["ValueError", "IndexError", "TmuxObjectDoesNotExist"],
)
def test_failed_read_back_removes_the_session_and_allows_a_retry(
    client, session_name, monkeypatch, tmp_path, error
):
    _fail_read_back_once(client, monkeypatch, error)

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
