"""`cao session list` must not drop a session whose per-session lookup fails.

The list loop used to swallow any per-session ``RequestException`` with a bare
``continue``, so one failed ``GET /sessions/{name}/terminals`` (or conductor
detail request) made the session vanish from both the table and the ``--json``
array — indistinguishable, to the script/CI consumers ``--json`` exists for,
from the session having been shut down. Reading a terminal's live status
really can fail while the session is alive; the session-read handler
surfaces such failures as a 500 (see
``test/ops_mcp_server/test_shutdown_session_canonical_name.py``).

These tests pin the explicit unavailable representation — ``conductor: null``,
``terminal_count: null``, a fixed ``"error": "unavailable"`` marker in ``--json``;
an UNAVAILABLE row with N/A cells in the table — and that healthy rows, the
empty list, and the top-level connection error are unchanged.
"""

import json

from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands import session as session_module
from cli_agent_orchestrator.utils import api_http


class _FakeResponse:
    """The response surface the session commands read: status, json, raise."""

    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _install_api(
    monkeypatch,
    sessions,
    terminals_by_session=None,
    terminal_details=None,
    fail_session_terminals=(),
    fail_terminal_details=(),
):
    """Route ``api_http.get`` at canned per-endpoint answers and failures.

    ``fail_session_terminals`` names sessions whose
    ``GET /sessions/{name}/terminals`` raises; ``fail_terminal_details`` names
    terminal ids whose ``GET /terminals/{id}`` raises. Everything else answers
    200 with the canned payload, so a healthy session's path is exercised
    end to end through the command's own helpers.
    """
    terminals_by_session = terminals_by_session or {}
    terminal_details = terminal_details or {}

    def fake_get(url, params=None):
        if url.endswith("/sessions"):
            return _FakeResponse(sessions)
        if "/sessions/" in url and url.endswith("/terminals"):
            name = url.split("/sessions/", 1)[1][: -len("/terminals")]
            if name in fail_session_terminals:
                raise api_http.exceptions.RequestException("terminals lookup failed")
            return _FakeResponse(terminals_by_session.get(name, []))
        if "/terminals/" in url:
            terminal_id = url.rsplit("/", 1)[-1]
            if terminal_id in fail_terminal_details:
                raise api_http.exceptions.RequestException("terminal detail failed")
            return _FakeResponse(terminal_details[terminal_id])
        raise AssertionError(f"unexpected GET {url}")

    monkeypatch.setattr(session_module.api_http, "get", fake_get)


_HEALTHY_CONDUCTOR = {
    "id": "t-healthy",
    "agent_profile": "developer",
    "provider": "claude_code",
    "status": "idle",
}


def test_json_keeps_session_whose_terminals_lookup_failed(monkeypatch):
    _install_api(
        monkeypatch,
        sessions=[{"name": "cao-ok"}, {"name": "cao-flaky"}],
        terminals_by_session={"cao-ok": [{"id": "t-healthy"}]},
        terminal_details={"t-healthy": dict(_HEALTHY_CONDUCTOR)},
        fail_session_terminals=("cao-flaky",),
    )

    result = CliRunner().invoke(session_module.list_sessions, ["--json"])

    assert result.exit_code == 0
    records = json.loads(result.output)
    # Every session from GET /sessions appears, in response order.
    assert [r["session"] for r in records] == ["cao-ok", "cao-flaky"]
    # The healthy record is byte-identical to the pre-change shape: same keys,
    # same values, no error marker.
    assert records[0] == {
        "session": "cao-ok",
        "conductor": dict(_HEALTHY_CONDUCTOR),
        "terminal_count": 1,
    }
    # The failed-lookup session is present and explicitly unavailable.
    assert records[1]["conductor"] is None
    assert records[1]["terminal_count"] is None
    assert records[1]["error"] == "unavailable"


def test_json_keeps_session_whose_conductor_detail_failed(monkeypatch):
    """The terminals call succeeds but ``GET /terminals/{id}`` fails."""
    _install_api(
        monkeypatch,
        sessions=[{"name": "cao-flaky"}],
        terminals_by_session={"cao-flaky": [{"id": "t-gone"}]},
        fail_terminal_details=("t-gone",),
    )

    result = CliRunner().invoke(session_module.list_sessions, ["--json"])

    assert result.exit_code == 0
    records = json.loads(result.output)
    assert len(records) == 1
    assert records[0]["session"] == "cao-flaky"
    assert records[0]["conductor"] is None
    assert records[0]["terminal_count"] is None
    assert records[0]["error"] == "unavailable"


def test_json_healthy_records_keep_their_shape(monkeypatch):
    """No failure anywhere: the array is exactly the pre-change shape."""
    _install_api(
        monkeypatch,
        sessions=[{"name": "cao-ok"}],
        terminals_by_session={"cao-ok": [{"id": "t-healthy"}, {"id": "t-worker"}]},
        terminal_details={"t-healthy": dict(_HEALTHY_CONDUCTOR)},
    )

    result = CliRunner().invoke(session_module.list_sessions, ["--json"])

    assert result.exit_code == 0
    assert json.loads(result.output) == [
        {
            "session": "cao-ok",
            "conductor": dict(_HEALTHY_CONDUCTOR),
            "terminal_count": 2,
        }
    ]


def test_table_marks_failed_lookup_unavailable(monkeypatch):
    _install_api(
        monkeypatch,
        sessions=[{"name": "cao-ok"}, {"name": "cao-flaky"}],
        terminals_by_session={"cao-ok": [{"id": "t-healthy"}]},
        terminal_details={"t-healthy": dict(_HEALTHY_CONDUCTOR)},
        fail_session_terminals=("cao-flaky",),
    )

    result = CliRunner().invoke(session_module.list_sessions, [])

    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0].split() == ["SESSION", "CONDUCTOR", "STATUS", "TERMINALS"]
    healthy = [line for line in lines if line.startswith("cao-ok")][0]
    assert "t-healthy" in healthy
    assert "idle" in healthy
    unavailable = [line for line in lines if line.startswith("cao-flaky")][0]
    assert "UNAVAILABLE" in unavailable
    assert "N/A" in unavailable


def test_table_with_every_lookup_failed_still_prints_header_and_rows(monkeypatch):
    """All lookups failing is not an empty table with no explanation."""
    _install_api(
        monkeypatch,
        sessions=[{"name": "cao-a"}, {"name": "cao-b"}],
        fail_session_terminals=("cao-a", "cao-b"),
    )

    result = CliRunner().invoke(session_module.list_sessions, [])

    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0].split() == ["SESSION", "CONDUCTOR", "STATUS", "TERMINALS"]
    assert lines[1] == "-" * 65
    assert len(lines) == 4
    assert all("UNAVAILABLE" in line for line in lines[2:])
    assert lines[2].startswith("cao-a")
    assert lines[3].startswith("cao-b")


def test_empty_session_list_is_unchanged(monkeypatch):
    _install_api(monkeypatch, sessions=[])

    runner = CliRunner()

    json_result = runner.invoke(session_module.list_sessions, ["--json"])
    assert json_result.exit_code == 0
    assert json.loads(json_result.output) == []

    table_result = runner.invoke(session_module.list_sessions, [])
    assert table_result.exit_code == 0
    assert table_result.output.strip() == "No active sessions"


def test_top_level_sessions_failure_is_still_a_click_error(monkeypatch):
    """A failed ``GET /sessions`` keeps the existing connection-error path."""

    def failing_get(url, params=None):
        raise api_http.exceptions.RequestException("connection refused")

    monkeypatch.setattr(session_module.api_http, "get", failing_get)

    result = CliRunner().invoke(session_module.list_sessions, ["--json"])

    assert result.exit_code != 0
    assert "Failed to connect to cao-server" in result.output
