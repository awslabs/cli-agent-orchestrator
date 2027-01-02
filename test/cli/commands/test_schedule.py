"""Tests for the schedule CLI command (and its deprecated flow alias)."""

import errno
import re
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from click.testing import CliRunner
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError, ProxyError

from cli_agent_orchestrator.cli.commands.schedule import schedule
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.models.flow import Flow
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import flow_service
from cli_agent_orchestrator.utils import api_http


class TestFlowGroup:
    """Tests for the flow command group."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    def test_flow_group_initializes_db(self, mock_init_db, runner):
        """Test flow group initializes database."""
        result = runner.invoke(schedule, ["--help"])

        # Just checking it doesn't fail
        assert result.exit_code == 0


class TestFlowAddCommand:
    """Tests for the flow add command."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_add_success(self, mock_service, mock_init_db, runner, tmp_path):
        """Test successful flow addition."""
        mock_flow = MagicMock()
        mock_flow.name = "test-flow"
        mock_flow.schedule = "0 9 * * *"
        mock_flow.agent_profile = "developer"
        mock_flow.next_run = datetime(2024, 1, 1, 9, 0)
        mock_service.add_flow.return_value = mock_flow

        flow_file = tmp_path / "test-flow.md"
        flow_file.write_text("---\nname: test-flow\n---\n")

        result = runner.invoke(schedule, ["add", str(flow_file)])

        assert result.exit_code == 0
        assert "test-flow" in result.output
        assert "added successfully" in result.output

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_add_error(self, mock_service, mock_init_db, runner, tmp_path):
        """Test flow addition with error."""
        mock_service.add_flow.side_effect = Exception("Invalid flow format")

        flow_file = tmp_path / "test-flow.md"
        flow_file.write_text("invalid content")

        result = runner.invoke(schedule, ["add", str(flow_file)])

        assert result.exit_code != 0
        assert "Invalid flow format" in result.output


class TestFlowListCommand:
    """Tests for the flow list command."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_list_empty(self, mock_service, mock_init_db, runner):
        """Test listing flows when none exist."""
        mock_service.list_flows.return_value = []

        result = runner.invoke(schedule, ["list"])

        assert result.exit_code == 0
        assert "No flows found" in result.output

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_list_with_flows(self, mock_service, mock_init_db, runner):
        """Test listing flows with data."""
        mock_flow = MagicMock()
        mock_flow.name = "test-flow"
        mock_flow.schedule = "0 9 * * *"
        mock_flow.agent_profile = "developer"
        mock_flow.last_run = datetime(2024, 1, 1, 8, 0)
        mock_flow.next_run = datetime(2024, 1, 2, 9, 0)
        mock_flow.enabled = True
        mock_service.list_flows.return_value = [mock_flow]

        result = runner.invoke(schedule, ["list"])

        assert result.exit_code == 0
        assert "test-flow" in result.output
        assert "developer" in result.output

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_list_with_never_run(self, mock_service, mock_init_db, runner):
        """Test listing flows that have never run."""
        mock_flow = MagicMock()
        mock_flow.name = "new-flow"
        mock_flow.schedule = "0 9 * * *"
        mock_flow.agent_profile = "developer"
        mock_flow.last_run = None
        mock_flow.next_run = None
        mock_flow.enabled = False
        mock_service.list_flows.return_value = [mock_flow]

        result = runner.invoke(schedule, ["list"])

        assert result.exit_code == 0
        assert "Never" in result.output
        assert "N/A" in result.output

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_list_error(self, mock_service, mock_init_db, runner):
        """Test listing flows with error."""
        mock_service.list_flows.side_effect = Exception("Database error")

        result = runner.invoke(schedule, ["list"])

        assert result.exit_code != 0


class TestFlowRemoveCommand:
    """Tests for the flow remove command."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_remove_success(self, mock_service, mock_init_db, runner):
        """Test successful flow removal."""
        result = runner.invoke(schedule, ["remove", "test-flow"])

        assert result.exit_code == 0
        assert "removed successfully" in result.output
        mock_service.remove_flow.assert_called_once_with("test-flow")

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_remove_error(self, mock_service, mock_init_db, runner):
        """Test flow removal with error."""
        mock_service.remove_flow.side_effect = Exception("Flow not found")

        result = runner.invoke(schedule, ["remove", "nonexistent"])

        assert result.exit_code != 0
        assert "Flow not found" in result.output


class TestFlowDisableCommand:
    """Tests for the flow disable command."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_disable_success(self, mock_service, mock_init_db, runner):
        """Test successful flow disable."""
        result = runner.invoke(schedule, ["disable", "test-flow"])

        assert result.exit_code == 0
        assert "disabled" in result.output
        mock_service.disable_flow.assert_called_once_with("test-flow")

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_disable_error(self, mock_service, mock_init_db, runner):
        """Test flow disable with error."""
        mock_service.disable_flow.side_effect = Exception("Flow not found")

        result = runner.invoke(schedule, ["disable", "nonexistent"])

        assert result.exit_code != 0


class TestFlowEnableCommand:
    """Tests for the flow enable command."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_enable_success(self, mock_service, mock_init_db, runner):
        """Test successful flow enable."""
        result = runner.invoke(schedule, ["enable", "test-flow"])

        assert result.exit_code == 0
        assert "enabled" in result.output
        mock_service.enable_flow.assert_called_once_with("test-flow")

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_enable_error(self, mock_service, mock_init_db, runner):
        """Test flow enable with error."""
        mock_service.enable_flow.side_effect = Exception("Flow not found")

        result = runner.invoke(schedule, ["enable", "nonexistent"])

        assert result.exit_code != 0


class TestFlowRunCommand:
    """Tests for the flow run command."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_run_executed(self, mock_service, mock_init_db, runner):
        """Test flow run that executes."""
        # execute_flow is async; the run command drives it via asyncio.run().
        mock_service.execute_flow = AsyncMock(return_value=True)

        result = runner.invoke(schedule, ["run", "test-flow"])

        assert result.exit_code == 0
        assert "executed successfully" in result.output

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_run_skipped(self, mock_service, mock_init_db, runner):
        """Test flow run that is skipped."""
        # execute_flow is async; the run command drives it via asyncio.run().
        mock_service.execute_flow = AsyncMock(return_value=False)

        result = runner.invoke(schedule, ["run", "test-flow"])

        assert result.exit_code == 0
        assert "skipped" in result.output

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_run_error(self, mock_service, mock_init_db, runner):
        """Test flow run with error."""
        mock_service.execute_flow = AsyncMock(side_effect=Exception("Flow not found"))

        result = runner.invoke(schedule, ["run", "nonexistent"])

        assert result.exit_code != 0


def _connection_refused(link="__cause__", proxy=False):
    reason = NewConnectionError(None, "connection refused")
    setattr(reason, link, ConnectionRefusedError(errno.ECONNREFUSED, "connection refused"))
    if proxy:
        reason = ProxyError("Unable to connect to proxy", reason)
    return requests.exceptions.ConnectionError(MaxRetryError(None, "/terminals/ab12cd34", reason))


class TestFlowRunAsksServer:
    """A hand run asks cao-server before it replaces the session of the last run."""

    @pytest.fixture
    def previous_run(self, monkeypatch):
        """A flow whose session is live and whose agent only cao-server watches."""
        flow = Flow(
            name="nightly",
            file_path="/tmp/nightly.md",
            schedule="0 9 * * *",
            agent_profile="developer",
            provider="mock_cli",
        )
        backend = MagicMock()
        backend.session_exists.return_value = True
        backend.supports_event_inbox.return_value = False
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.schedule.init_db", MagicMock())
        row = {
            "id": "ab12cd34",
            "agent_profile": "developer",
            "last_active": datetime.now(timezone.utc) - timedelta(days=1),
        }
        terminals = MagicMock(return_value=[row])
        monkeypatch.setattr(
            "cli_agent_orchestrator.cli.commands.schedule.list_current_session_terminals",
            terminals,
        )
        for name, value in {
            "get_flow": MagicMock(return_value=flow),
            "db_update_flow_run_times": MagicMock(),
            "_parse_flow_file": MagicMock(return_value=({}, "Do the work.")),
            "get_backend": MagicMock(return_value=backend),
            "list_current_session_terminals": terminals,
            "provider_manager": MagicMock(),
            "fifo_manager": MagicMock(),
            "delete_terminals_by_ids": MagicMock(return_value=0),
            "create_terminal": AsyncMock(return_value=MagicMock(id="ef56ab78")),
            "send_input": MagicMock(),
        }.items():
            monkeypatch.setattr(flow_service, name, value)
        return backend

    @staticmethod
    def _answer(monkeypatch, status_code=200, body=b"{}", error=None):
        response = requests.Response()
        response.status_code = status_code
        response._content = body
        get = MagicMock(return_value=response, side_effect=error)
        monkeypatch.setattr(api_http, "get", get)
        return get

    def test_run_keeps_a_session_the_server_reports_as_processing(self, previous_run, monkeypatch):
        get = self._answer(monkeypatch, body=b'{"status": "processing"}')

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        assert "skipped (session cao-flow-nightly is busy)" in result.output
        assert get.call_args.args[0].endswith("/terminals/ab12cd34")
        previous_run.kill_session.assert_not_called()

    def test_run_keeps_a_replacement_session_after_the_status_read(self, previous_run, monkeypatch):
        get = self._answer(monkeypatch, body=b'{"status": "completed"}')

        def replace_session(*args, **kwargs):
            flow_service.list_current_session_terminals.return_value = [{"id": "ef56ab78"}]
            return get.return_value

        get.side_effect = replace_session

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        assert "skipped (session cao-flow-nightly is busy)" in result.output
        previous_run.kill_session.assert_not_called()
        flow_service.fifo_manager.stop_reader.assert_not_called()

    def test_run_keeps_the_session_when_its_terminal_is_gone_after_the_status_read(
        self, previous_run, monkeypatch
    ):
        """An empty second list proves nothing about the session, so it stays."""
        get = self._answer(monkeypatch, body=b'{"status": "completed"}')

        def lose_the_row(*args, **kwargs):
            flow_service.list_current_session_terminals.return_value = []
            return get.return_value

        get.side_effect = lose_the_row

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        assert "skipped (session cao-flow-nightly is busy)" in result.output
        previous_run.kill_session.assert_not_called()
        flow_service.fifo_manager.stop_reader.assert_not_called()

    @pytest.mark.parametrize(
        "native", [TerminalStatus.IDLE, TerminalStatus.COMPLETED], ids=["idle", "done"]
    )
    def test_run_keeps_a_herdr_session_that_only_the_server_knows_is_busy(
        self, previous_run, monkeypatch, native
    ):
        """The server reports ``processing`` until the last output had time to arrive."""
        previous_run.supports_event_inbox.return_value = True
        monkeypatch.setattr(flow_service.status_monitor, "get_status", lambda _: native)
        self._answer(monkeypatch, body=b'{"status": "processing"}')

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        assert "skipped (session cao-flow-nightly is busy)" in result.output
        previous_run.kill_session.assert_not_called()

    def test_run_does_not_ask_the_server_when_herdr_reports_busy(self, previous_run, monkeypatch):
        previous_run.supports_event_inbox.return_value = True
        monkeypatch.setattr(
            flow_service.status_monitor, "get_status", lambda _: TerminalStatus.PROCESSING
        )
        get = self._answer(monkeypatch, status_code=500)

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        assert "skipped (session cao-flow-nightly is busy)" in result.output
        get.assert_not_called()
        previous_run.kill_session.assert_not_called()

    def test_run_says_execute_false_when_the_gate_script_skips(
        self, previous_run, monkeypatch, tmp_path
    ):
        """The session is busy too, but the run ends before that is checked."""
        script = tmp_path / "gate.sh"
        script.write_text('#!/bin/sh\necho \'{"execute": false, "output": {}}\'\n')
        script.chmod(0o755)
        flow_service.get_flow.return_value.script = str(script)
        monkeypatch.setattr(
            flow_service.status_monitor, "get_status", lambda _: TerminalStatus.PROCESSING
        )
        get = self._answer(monkeypatch, body=b'{"status": "processing"}')

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        assert "Flow 'nightly' skipped (execute=false)" in result.output
        get.assert_not_called()
        previous_run.kill_session.assert_not_called()

    def test_run_keeps_a_session_without_a_terminal_row(self, previous_run, monkeypatch):
        """cao-server creates the session first, so it can be starting this very run."""
        flow_service.list_current_session_terminals.return_value = []
        self._answer(monkeypatch, body=b'{"status": "completed"}')

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 1
        assert "Session cao-flow-nightly has no terminal record" in result.output
        assert "tmux kill-session -t '=cao-flow-nightly'" in result.output
        previous_run.kill_session.assert_not_called()

    @pytest.mark.parametrize("age, kept", [(0, True), (850, True), (870, False)])
    def test_run_keeps_an_agent_without_a_status_until_its_start_must_have_ended(
        self, previous_run, monkeypatch, age, kept
    ):
        """The row is written first, and the server says ``unknown`` while the agent starts."""
        # A profile that allows 200 s for each step of the start, so 860 s for all of it.
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.init_allowance.resolve_init_timeout",
            lambda profile=None, settings=None: 200 if profile == "developer" else 60,
        )
        row = flow_service.list_current_session_terminals.return_value[0]
        row["last_active"] = datetime.now(timezone.utc) - timedelta(seconds=age)
        self._answer(monkeypatch, body=b'{"status": "unknown"}')

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert previous_run.kill_session.called != kept
        assert result.exit_code == int(kept), result.output
        assert ("it may still be starting" in result.output) == kept

    def test_run_replaces_an_agent_that_finished_quickly(self, previous_run, monkeypatch):
        row = flow_service.list_current_session_terminals.return_value[0]
        row["last_active"] = datetime.now(timezone.utc)
        self._answer(monkeypatch, body=b'{"status": "completed"}')

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        previous_run.kill_session.assert_called_once_with("cao-flow-nightly")

    def test_run_stops_when_the_whole_answer_takes_too_long(self, previous_run, monkeypatch):
        """Requests never times out while small pieces of the answer keep arriving."""
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.schedule.MCP_REQUEST_TIMEOUT", 0.1)
        get = self._answer(monkeypatch, body=b'{"status": "completed"}')
        release = threading.Event()

        def drip(*args, **kwargs):
            release.wait(10)
            return get.return_value

        get.side_effect = drip
        try:
            result = CliRunner().invoke(schedule, ["run", "nightly"])
        finally:
            release.set()

        assert result.exit_code == 1
        assert "no complete answer in 0.1 seconds" in result.output
        previous_run.kill_session.assert_not_called()

    @pytest.mark.parametrize(
        "answer",
        [
            {"body": b'{"status": "completed"}'},
            {"body": b'{"status": "unknown"}'},
            {"status_code": 404, "body": b'{"detail": "Terminal \'ab12cd34\' not found"}'},
            {"error": _connection_refused()},
            {"error": _connection_refused(link="__context__")},
        ],
        ids=["finished", "not-watched", "not-known", "no-server", "no-server-urllib3-1.26"],
    )
    def test_run_replaces_a_session_nobody_reports_as_busy(self, previous_run, monkeypatch, answer):
        """These cases preserve the CLI's existing session replacement behavior."""
        self._answer(monkeypatch, **answer)

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 0, result.output
        assert "executed successfully" in result.output
        previous_run.kill_session.assert_called_once_with("cao-flow-nightly")

    @pytest.mark.parametrize(
        "answer",
        [
            {"status_code": 404, "body": b'{"detail": "Expecting value: line 1"}'},
            {"status_code": 404, "body": b"<h1>no route</h1>"},
            {"status_code": 302, "body": b'{"status": "completed"}'},
            {"status_code": 500},
            {"body": b"not json"},
            {"body": b"[]"},
            {"error": requests.exceptions.ReadTimeout("slow")},
            {"error": requests.exceptions.ConnectTimeout("slow connect")},
            {
                "error": requests.exceptions.ConnectionError(
                    ProtocolError("connection aborted", ConnectionResetError("reset"))
                )
            },
            {"error": _connection_refused(proxy=True)},
            {"body": b'{"status": null}'},
            {"body": b'{"status": "other"}'},
        ],
        ids=[
            "unreadable-row",
            "proxy-404",
            "redirect",
            "server-error",
            "not-json",
            "wrong-shape",
            "read-timeout",
            "connect-timeout",
            "connection-reset",
            "proxy-refused",
            "null-status",
            "unknown-status",
        ],
    )
    def test_run_keeps_the_session_when_the_server_gives_no_answer(
        self, previous_run, monkeypatch, answer
    ):
        self._answer(monkeypatch, **answer)

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 1
        assert "Its session was not replaced" in result.output
        assert "tmux kill-session -t '=cao-flow-nightly'" in result.output
        previous_run.kill_session.assert_not_called()

    def test_run_does_not_follow_a_redirect(self, previous_run, monkeypatch):
        """A login page that refuses the connection is not a stopped cao-server."""
        sent = []

        def send(self, request, **kwargs):
            sent.append(request.url)
            if len(sent) > 1:
                raise _connection_refused()
            response = requests.Response()
            response.status_code = 302
            response.headers["Location"] = "http://127.0.0.1:1/login"
            response.url, response.request = request.url, request
            response._content, response._content_consumed = b"", True
            return response

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

        result = CliRunner().invoke(schedule, ["run", "nightly"])

        assert result.exit_code == 1
        assert "the answer was a redirect (HTTP 302)" in result.output
        assert len(sent) == 1 and sent[0].endswith("/terminals/ab12cd34")
        previous_run.kill_session.assert_not_called()


class TestFlowDeprecatedAlias:
    """Tests for the deprecated 'cao flow' alias (issue #378)."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_flow_alias_works_and_warns_once(self, mock_service, mock_init_db, runner):
        """Alias runs the same subcommand and emits one deprecation warning on stderr."""
        mock_service.list_flows.return_value = []

        result = runner.invoke(cli, ["flow", "list"])

        assert result.exit_code == 0
        assert "No flows found" in result.output
        assert result.stderr.count("deprecated") == 1
        assert "cao schedule" in result.stderr

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    def test_flow_alias_help_works(self, mock_init_db, runner):
        """'cao flow --help' still lists all subcommands."""
        result = runner.invoke(cli, ["flow", "--help"])

        assert result.exit_code == 0
        for subcommand in ["add", "list", "remove", "disable", "enable", "run"]:
            assert subcommand in result.output

    @patch("cli_agent_orchestrator.cli.commands.schedule.init_db")
    @patch("cli_agent_orchestrator.cli.commands.schedule.flow_service")
    def test_schedule_does_not_warn(self, mock_service, mock_init_db, runner):
        """'cao schedule' emits no deprecation warning."""
        mock_service.list_flows.return_value = []

        result = runner.invoke(cli, ["schedule", "list"])

        assert result.exit_code == 0
        assert "deprecated" not in result.stderr

    def test_flow_hidden_from_root_help(self, runner):
        """'cao --help' lists 'schedule' but hides the 'flow' alias."""
        result = runner.invoke(cli, ["--help"])

        assert result.exit_code == 0
        assert re.search(r"^\s+schedule\b", result.output, re.MULTILINE)
        assert not re.search(r"^\s+flow\b", result.output, re.MULTILINE)
        assert re.search(r"^\s+workflow\b", result.output, re.MULTILINE)
