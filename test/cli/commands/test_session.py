"""Tests for the session CLI command."""

import json
from unittest.mock import MagicMock, patch

import pytest
import requests
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands.session import session


@pytest.fixture
def runner():
    return CliRunner()


@pytest.mark.parametrize("as_json", [False, True])
def test_status_shows_launch_facts(runner, monkeypatch, as_json):
    from cli_agent_orchestrator.cli.commands import session as commands

    identity = {
        "owner": {"name": "example-owner"},
        "parent": "launch",
        "parent_launch_name": "review-supervisor",
        "parent_launch_uid": "parent-uuid",
        "provider_rule": "installed",
        "delegation_ceiling": [],
        "configured_tools": [],
        "cao_enforcement": "off",
        "last_confirmed_state": "started",
        "last_confirmed_at": "2026-12-31T05:15:42.351351-05:00",
    }
    monkeypatch.setattr(
        commands,
        "_get_terminal",
        lambda tid: {
            "id": tid,
            "status": "idle",
            "identity": identity,
        },
    )
    monkeypatch.setattr(commands, "_get_terminal_output", lambda _: {})
    args = ["status", "cao-test", "--terminal", "aaaa0001"]
    result = runner.invoke(session, args + (["--json"] if as_json else []))
    assert result.exit_code == 0
    if as_json:
        assert json.loads(result.output)["terminal"]["identity"] == identity
    else:
        assert "Status:   idle" in result.output
        assert "Owner: example-owner (local account)" in result.output
        assert "Started by: review-supervisor\n  Parent launch: parent-uuid" in result.output
        assert "Tools requested at launch: none (the installed agent decides)" in result.output
        assert "Tools it may pass on to other agents: none" in result.output
        assert "Set when the agent was installed" in result.output
        assert "CAO doesn't check each tool call" in result.output
        assert "Agent process: not checked" in result.output
        assert "Last confirmed: started at 2026-12-31 10:15:42 UTC" in result.output


@pytest.mark.parametrize(
    ("parent", "parent_launch_uid", "label"),
    [
        ("flow", "none", "a flow"),
        ("workflow_run", "none", "a workflow"),
        ("none", "none", "no agent recorded"),
        ("unknown", "unknown", "unknown"),
        ("launch", "parent-uuid", "parent-uuid"),
    ],
)
def test_status_shows_source_and_wildcard_in_words(
    runner, monkeypatch, parent, parent_launch_uid, label
):
    from cli_agent_orchestrator.cli.commands import session as commands

    identity = {
        "parent": parent,
        "parent_launch_uid": parent_launch_uid,
        "parent_launch_name": "none" if parent_launch_uid == "none" else "unknown",
        "not_recorded": [] if parent_launch_uid == "none" else ["parent_launch_name"],
        "configured_tools": ["*"],
        "delegation_ceiling": ["*"],
        "provider_rule": "unlimited",
    }
    monkeypatch.setattr(commands, "_get_terminal", lambda tid: {"id": tid, "identity": identity})
    monkeypatch.setattr(commands, "_get_terminal_output", lambda _: {})
    result = runner.invoke(session, ["status", "cao-test", "--terminal", "aaaa0001"])
    assert result.exit_code == 0
    assert f"Started by: {label}\n" in result.output
    assert "Tools requested at launch: all tools" in result.output
    assert "Tools it may pass on to other agents: all tools" in result.output
    assert "No tool limits requested" in result.output
    assert "Parent launch:" not in result.output


def test_status_says_unknown_for_every_fact_without_a_record(runner, monkeypatch):
    from cli_agent_orchestrator.cli.commands import session as commands

    facts = (
        "owner parent parent_launch_uid parent_launch_name host backend configured_tools "
        "delegation_ceiling provider_rule execution_state last_confirmed_state last_confirmed_at"
    )
    identity = {
        **dict.fromkeys(facts.split(), "unknown"),
        "cao_enforcement": "off",
        "not_recorded": [fact for fact in facts.split() if fact != "execution_state"],
    }
    monkeypatch.setattr(commands, "_get_terminal", lambda tid: {"id": tid, "identity": identity})
    monkeypatch.setattr(commands, "_get_terminal_output", lambda _: {})
    result = runner.invoke(session, ["status", "cao-test", "--terminal", "aaaa0001"])
    assert result.exit_code == 0
    for line in (
        "Owner: unknown",
        "Started by: unknown",
        "Placement: unknown / unknown",
        "Tools requested at launch: unknown",
        "Tools it may pass on to other agents: unknown",
        "Provider tool rules: unknown",
        "Last confirmed: unknown",
    ):
        assert line in result.output.splitlines()


def test_status_names_a_parent_profile_called_unknown(runner, monkeypatch):
    from cli_agent_orchestrator.cli.commands import session as commands

    identity = {
        "parent": "launch",
        "parent_launch_uid": "parent-uuid",
        "parent_launch_name": "unknown",
        "not_recorded": [],
    }
    monkeypatch.setattr(commands, "_get_terminal", lambda tid: {"id": tid, "identity": identity})
    monkeypatch.setattr(commands, "_get_terminal_output", lambda _: {})
    result = runner.invoke(session, ["status", "cao-test", "--terminal", "aaaa0001"])
    assert result.exit_code == 0
    assert "Started by: unknown\n  Parent launch: parent-uuid\n" in result.output


def test_status_says_that_the_time_of_a_start_failure_is_unknown(runner, monkeypatch):
    from cli_agent_orchestrator.cli.commands import session as commands

    identity = {
        "last_confirmed_state": "launch_failed",
        "last_confirmed_at": "unknown",
        "not_recorded": ["last_confirmed_at"],
    }
    monkeypatch.setattr(commands, "_get_terminal", lambda tid: {"id": tid, "identity": identity})
    monkeypatch.setattr(commands, "_get_terminal_output", lambda _: {})
    result = runner.invoke(session, ["status", "cao-test", "--terminal", "aaaa0001"])
    assert result.exit_code == 0
    assert "Last confirmed: startup failed, time unknown" in result.output.splitlines()


class TestListSessions:
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_list_sessions_success(self, mock_get, runner):
        """Test listing sessions with conductor info."""
        sessions_resp = MagicMock(status_code=200)
        sessions_resp.json.return_value = [{"name": "cao-test"}]
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [{"id": "abc12345"}]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "abc12345",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "model": "model-x",
            "model_honored": True,
            "status": "idle",
        }
        mock_get.side_effect = [sessions_resp, terminals_resp, terminal_resp]

        result = runner.invoke(session, ["list"])

        assert result.exit_code == 0
        assert "cao-test" in result.output
        assert "idle" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_list_sessions_empty(self, mock_get, runner):
        mock_get.return_value = MagicMock(status_code=200, json=lambda: [])

        result = runner.invoke(session, ["list"])

        assert result.exit_code == 0
        assert "No active sessions" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_list_sessions_empty_json(self, mock_get, runner):
        mock_get.return_value = MagicMock(status_code=200, json=lambda: [])

        result = runner.invoke(session, ["list", "--json"])

        assert result.exit_code == 0
        assert result.output.strip() == "[]"

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_list_sessions_json(self, mock_get, runner):
        sessions_resp = MagicMock(status_code=200)
        sessions_resp.json.return_value = [{"name": "cao-test"}]
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [{"id": "abc12345"}]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "abc12345",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "status": "idle",
        }
        mock_get.side_effect = [sessions_resp, terminals_resp, terminal_resp]

        result = runner.invoke(session, ["list", "--json"])

        assert result.exit_code == 0
        assert '"session": "cao-test"' in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_list_sessions_server_down(self, mock_get, runner):
        mock_get.side_effect = requests.exceptions.ConnectionError("refused")

        result = runner.invoke(session, ["list"])

        assert result.exit_code != 0
        assert "Failed to connect to cao-server" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_list_sessions_terminal_fetch_error_skips_session(self, mock_get, runner):
        sessions_resp = MagicMock(status_code=200)
        sessions_resp.json.return_value = [{"name": "cao-test"}]
        mock_get.side_effect = [sessions_resp, requests.exceptions.ConnectionError("refused")]

        result = runner.invoke(session, ["list"])

        assert result.exit_code == 0

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_list_sessions_no_conductor(self, mock_get, runner):
        sessions_resp = MagicMock(status_code=200)
        sessions_resp.json.return_value = [{"name": "cao-test"}]
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = []
        mock_get.side_effect = [sessions_resp, terminals_resp]

        result = runner.invoke(session, ["list"])

        assert result.exit_code == 0
        assert "N/A" in result.output


class TestStatus:
    @pytest.mark.parametrize("ephemeral", [True, False, None])
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_specific_terminal_ephemeral_marker(self, mock_get, runner, ephemeral):
        terminal = {
            "id": "ephe1234",
            "agent_profile": "reviewer",
            "provider": "kiro_cli",
            "status": "idle",
        }
        if ephemeral is not None:
            terminal["ephemeral"] = ephemeral
        mock_get.side_effect = [
            MagicMock(status_code=200, json=lambda: terminal),
            MagicMock(status_code=200, json=lambda: {"output": None}),
        ]

        result = runner.invoke(session, ["status", "cao-test", "--terminal", "ephe1234"])

        assert result.exit_code == 0, result.output
        assert ("Ephemeral: yes" in result.output) is (ephemeral is True)

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_ephemeral_and_kept_until_column_layout(self, mock_get, runner):
        terminals = [
            {"id": "cond1234"},
            {"id": "ephe1234"},
            {"id": "inst1234"},
        ]
        details = [
            {
                "id": "cond1234",
                "agent_profile": "conductor",
                "provider": "kiro_cli",
                "status": "idle",
            },
            {
                "id": "ephe1234",
                "agent_profile": "reviewer",
                "provider": "kiro_cli",
                "status": "idle",
                "ephemeral": True,
            },
            {
                "id": "inst1234",
                "agent_profile": "developer",
                "provider": "kiro_cli",
                "status": "idle",
                "ephemeral": False,
                "kept_until": "2026-12-10T12:30:00Z",
            },
        ]
        mock_get.side_effect = [
            MagicMock(status_code=200, json=lambda: terminals),
            *(MagicMock(status_code=200, json=lambda detail=detail: detail) for detail in details),
            MagicMock(status_code=200, json=lambda: {"output": None}),
        ]

        result = runner.invoke(session, ["status", "cao-test", "--workers"])

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[-4:] == [
            f"{'ID':<12} {'AGENT':<20} {'PROVIDER':<15} {'MODEL':<20} {'HONORED':<8} {'STATUS':<15} {'EPHEMERAL':<9} {'KEPT UNTIL':<20}",
            "-" * 126,
            f"{'ephe1234':<12} {'reviewer':<20} {'kiro_cli':<15} {'unknown':<20} {'unknown':<8} {'idle':<15} {'yes':<9} {'-':<20}",
            f"{'inst1234':<12} {'developer':<20} {'kiro_cli':<15} {'unknown':<20} {'unknown':<8} {'idle':<15} {'':<9} {'2026-12-10 12:30 UTC':<20}",
        ]

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_ephemeral_workers(self, mock_get, runner):
        terminals = [
            {"id": "cond1234"},
            {"id": "ephe1234"},
            {"id": "inst1234"},
            {"id": "old12345"},
        ]
        details = [
            {
                "id": "cond1234",
                "agent_profile": "conductor",
                "provider": "kiro_cli",
                "status": "idle",
            },
            {
                "id": "ephe1234",
                "agent_profile": "reviewer",
                "provider": "kiro_cli",
                "status": "idle",
                "ephemeral": True,
            },
            {
                "id": "inst1234",
                "agent_profile": "developer",
                "provider": "kiro_cli",
                "status": "idle",
                "ephemeral": False,
            },
            {
                "id": "old12345",
                "agent_profile": "legacy",
                "provider": "kiro_cli",
                "status": "idle",
            },
        ]
        mock_get.side_effect = [
            MagicMock(status_code=200, json=lambda: terminals),
            *(MagicMock(status_code=200, json=lambda detail=detail: detail) for detail in details),
            MagicMock(status_code=200, json=lambda: {"output": None}),
        ]
        table = runner.invoke(session, ["status", "cao-test", "--workers"])
        assert table.exit_code == 0, table.output
        assert "EPHEMERAL" in table.output
        assert "yes" in next(line for line in table.output.splitlines() if "ephe1234" in line)
        assert "yes" not in next(line for line in table.output.splitlines() if "inst1234" in line)

        mock_get.side_effect = [
            MagicMock(status_code=200, json=lambda: terminals),
            *(MagicMock(status_code=200, json=lambda detail=detail: detail) for detail in details),
            MagicMock(status_code=200, json=lambda: {"output": None}),
        ]
        result = runner.invoke(session, ["status", "cao-test", "--workers", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["conductor"]["ephemeral"] is False
        assert [worker["ephemeral"] for worker in data["workers"]] == [True, False, False]

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_workers_without_ephemeral_keeps_table(self, mock_get, runner):
        terminal = {
            "id": "cond1234",
            "agent_profile": "conductor",
            "provider": "kiro_cli",
            "status": "idle",
        }
        worker = {
            "id": "inst1234",
            "agent_profile": "developer",
            "provider": "kiro_cli",
            "status": "idle",
            "ephemeral": False,
        }
        mock_get.side_effect = [
            MagicMock(status_code=200, json=lambda: [{"id": "cond1234"}, {"id": "inst1234"}]),
            MagicMock(status_code=200, json=lambda: terminal),
            MagicMock(status_code=200, json=lambda: worker),
            MagicMock(status_code=200, json=lambda: {"output": None}),
        ]
        result = runner.invoke(session, ["status", "cao-test", "--workers"])
        assert result.exit_code == 0, result.output
        assert result.output == (
            "Session:  cao-test\nTerminal: cond1234\nLaunch:   unknown\nAgent:    conductor\n"
            "Provider: kiro_cli\nModel:    unknown\nHonored:  unknown\nStatus:   idle\n"
            "\nNo last response available\n\n"
            f"{'ID':<12} {'AGENT':<20} {'PROVIDER':<15} {'MODEL':<20} {'HONORED':<8} {'STATUS':<15}\n"
            + "-" * 95
            + "\n"
            + f"{'inst1234':<12} {'developer':<20} {'kiro_cli':<15} {'unknown':<20} {'unknown':<8} {'idle':<15}\n"
        )

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_success(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [{"id": "abc12345"}]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "abc12345",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "model": "model-x",
            "model_honored": True,
            "status": "completed",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "Hello world"}
        mock_get.side_effect = [terminals_resp, terminal_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test"])

        assert result.exit_code == 0
        assert "abc12345" in result.output
        assert "completed" in result.output
        assert "Model:    model-x" in result.output
        assert "Honored:  yes" in result.output
        assert "Hello world" in result.output

    @pytest.mark.parametrize("launch_uid, shown", [("uid-1", "uid-1"), (None, "unknown")])
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_shows_the_launch_uid(self, mock_get, runner, launch_uid, shown):
        """In the text and in --json; a terminal from before the field reads as unknown."""

        def get(url, **_kwargs):
            detail = {"id": "abc12345", "provider": "codex", "launch_uid": launch_uid}
            body = {"output": None} if url.endswith("/output") else detail
            response = MagicMock(status_code=200)
            response.json.return_value = [detail, detail] if url.endswith("/terminals") else body
            return response

        mock_get.side_effect = get

        text = runner.invoke(session, ["status", "cao-test"])
        as_json = runner.invoke(session, ["status", "cao-test", "--workers", "--json"])

        assert text.exit_code == as_json.exit_code == 0
        assert f"Launch:   {shown}\n" in text.output
        payload = json.loads(as_json.output)
        assert payload["conductor"]["launch_uid"] == launch_uid
        assert payload["workers"][0]["launch_uid"] == launch_uid

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_renders_unknown_for_legacy_launch_model(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [{"id": "abc12345"}]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "abc12345",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "model": None,
            "model_honored": None,
            "status": "idle",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": None}
        mock_get.side_effect = [terminals_resp, terminal_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test"])

        assert result.exit_code == 0
        assert "Model:    unknown" in result.output
        assert "Honored:  unknown" in result.output
        assert "provider default" not in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_json(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [{"id": "abc12345"}]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "abc12345",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "model": "model-x",
            "model_honored": True,
            "status": "idle",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "test output"}
        mock_get.side_effect = [terminals_resp, terminal_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test", "--json"])

        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["conductor"]["status"] == "idle"
        assert payload["conductor"]["model"] == "model-x"
        assert payload["conductor"]["model_honored"] is True

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_specific_terminal(self, mock_get, runner):
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "xyz99999",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "model": None,
            "model_honored": None,
            "status": "idle",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": None}
        mock_get.side_effect = [terminal_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test", "--terminal", "xyz99999"])

        assert result.exit_code == 0
        assert "xyz99999" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_specific_terminal_json(self, mock_get, runner):
        """--terminal --json: workers key absent (--workers not set)."""
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "xyz99999",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "status": "idle",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "some output"}
        mock_get.side_effect = [terminal_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test", "--terminal", "xyz99999", "--json"])

        assert result.exit_code == 0
        data = __import__("json").loads(result.output)
        assert data["terminal"]["id"] == "xyz99999"
        assert data["terminal"]["model"] is None
        assert data["terminal"]["model_honored"] is None
        assert "conductor" not in data
        assert "workers" not in data

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_with_workers(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [
            {
                "id": "cond1234",
                "agent_profile": "conductor",
                "provider": "kiro_cli",
                "status": "idle",
            },
            {
                "id": "work5678",
                "agent_profile": "dev",
                "provider": "kiro_cli",
                "status": "processing",
            },
        ]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "cond1234",
            "agent_profile": "conductor",
            "provider": "kiro_cli",
            "status": "idle",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": None}
        worker_resp = MagicMock(status_code=200)
        worker_resp.json.return_value = terminals_resp.json.return_value[1]
        mock_get.side_effect = [terminals_resp, terminal_resp, worker_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test", "--workers"])

        assert result.exit_code == 0
        assert "work5678" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_workers_render_unknown_for_legacy_launch_model(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [
            {
                "id": "cond1234",
                "agent_profile": "conductor",
                "provider": "kiro_cli",
                "model": "model-x",
                "model_honored": True,
                "status": "idle",
            },
            {
                "id": "work5678",
                "agent_profile": "dev",
                "provider": "kiro_cli",
                "model": None,
                "model_honored": None,
                "status": "processing",
            },
        ]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = terminals_resp.json.return_value[0]
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": None}
        worker_resp = MagicMock(status_code=200)
        worker_resp.json.return_value = terminals_resp.json.return_value[1]
        mock_get.side_effect = [terminals_resp, terminal_resp, worker_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test", "--workers"])

        assert result.exit_code == 0
        worker_row = next(line for line in result.output.splitlines() if "work5678" in line)
        assert "unknown" in worker_row
        assert "provider default" not in worker_row
        assert "None" not in worker_row

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_resolves_the_conductor_from_index_zero(self, mock_get, runner):
        """``status`` must label index 0 as the Conductor, not any other terminal.

        The sibling tests above return the SAME terminal payload for every
        ``requests.get``, so they never observe *which* id was fetched — reading
        ``terminals[-1]`` instead of ``terminals[0]`` passes all of them. This
        routes by URL so the id actually gets pinned, which is what makes the
        oldest-first guarantee on ``GET /sessions/{name}/terminals`` enforceable
        from the client side rather than only documented.
        """
        listing = MagicMock(status_code=200)
        listing.json.return_value = [
            {"id": "cond1234", "agent_profile": "conductor", "provider": "kiro_cli"},
            {"id": "work5678", "agent_profile": "dev", "provider": "kiro_cli"},
        ]
        by_id = {
            "cond1234": {
                "id": "cond1234",
                "agent_profile": "conductor",
                "provider": "kiro_cli",
                "status": "idle",
            },
            "work5678": {
                "id": "work5678",
                "agent_profile": "dev",
                "provider": "kiro_cli",
                "status": "processing",
            },
        }

        def _route(url, *args, **kwargs):
            if url.endswith("/terminals"):
                return listing
            if "/output" in url:
                out = MagicMock(status_code=200)
                out.json.return_value = {"output": None}
                return out
            resp = MagicMock(status_code=200)
            resp.json.return_value = by_id[url.rstrip("/").rsplit("/", 1)[-1]]
            return resp

        mock_get.side_effect = _route

        result = runner.invoke(session, ["status", "cao-test", "--json"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        conductor = payload.get("conductor") or payload
        assert (
            conductor["id"] == "cond1234"
        ), f"conductor must be terminals[0]; got {conductor['id']}"

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_workers_json(self, mock_get, runner):
        """--workers --json includes workers array in output."""
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [
            {
                "id": "cond1234",
                "agent_profile": "conductor",
                "provider": "kiro_cli",
                "status": "idle",
            },
            {
                "id": "work5678",
                "agent_profile": "dev",
                "provider": "kiro_cli",
                "status": "processing",
            },
        ]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "cond1234",
            "agent_profile": "conductor",
            "provider": "kiro_cli",
            "status": "idle",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": None}
        worker_resp = MagicMock(status_code=200)
        worker_resp.json.return_value = terminals_resp.json.return_value[1]
        mock_get.side_effect = [terminals_resp, terminal_resp, worker_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test", "--workers", "--json"])

        assert result.exit_code == 0
        data = __import__("json").loads(result.output)
        assert "workers" in data
        assert data["workers"][0]["id"] == "work5678"

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    @pytest.mark.parametrize("status_code", [404, 503])
    def test_status_worker_detail_error(self, mock_get, runner, status_code):
        """Missing/unavailable worker details must not look like a successful read."""
        terminals_resp = MagicMock()
        terminals_resp.json.return_value = [{"id": "cond1234"}, {"id": "work5678"}]
        conductor_resp = MagicMock()
        conductor_resp.json.return_value = {"id": "cond1234", "status": "idle"}
        worker_resp = MagicMock()
        worker_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(str(status_code))
        mock_get.side_effect = [terminals_resp, conductor_resp, worker_resp]

        result = runner.invoke(session, ["status", "cao-test", "--workers", "--json"])

        assert result.exit_code != 0
        assert str(status_code) in result.output
        assert '"workers"' not in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_no_workers(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [
            {
                "id": "cond1234",
                "agent_profile": "conductor",
                "provider": "kiro_cli",
                "status": "idle",
            },
        ]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "cond1234",
            "agent_profile": "conductor",
            "provider": "kiro_cli",
            "status": "idle",
        }
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": None}
        mock_get.side_effect = [terminals_resp, terminal_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test", "--workers"])

        assert result.exit_code == 0
        assert "No worker terminals" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_output_fetch_error(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [{"id": "abc12345"}]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "abc12345",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "status": "idle",
        }
        mock_get.side_effect = [
            terminals_resp,
            terminal_resp,
            requests.exceptions.ConnectionError("refused"),
        ]

        result = runner.invoke(session, ["status", "cao-test"])

        assert result.exit_code == 0
        assert "No last response available" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_status_output_truncated(self, mock_get, runner):
        terminals_resp = MagicMock(status_code=200)
        terminals_resp.json.return_value = [{"id": "abc12345"}]
        terminal_resp = MagicMock(status_code=200)
        terminal_resp.json.return_value = {
            "id": "abc12345",
            "agent_profile": "dev",
            "provider": "kiro_cli",
            "status": "completed",
        }
        output_resp = MagicMock(status_code=200)
        long_output = "\n".join(f"line {i}" for i in range(25))
        output_resp.json.return_value = {"output": long_output}
        mock_get.side_effect = [terminals_resp, terminal_resp, output_resp]

        result = runner.invoke(session, ["status", "cao-test"])

        assert result.exit_code == 0
        assert "5 more lines" in result.output


class TestSend:
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_async(self, mock_get, mock_post, runner):
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        status_resp = MagicMock(status_code=200)
        status_resp.json.return_value = {"status": "idle"}
        mock_get.side_effect = [resolve_resp, status_resp]
        mock_post.return_value = MagicMock(status_code=200)

        result = runner.invoke(session, ["send", "cao-test", "hello", "--async"])

        assert result.exit_code == 0
        assert "Message sent" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_specific_terminal(self, mock_get, mock_post, runner):
        status_resp = MagicMock(status_code=200)
        status_resp.json.return_value = {"status": "idle"}
        mock_get.return_value = status_resp
        mock_post.return_value = MagicMock(status_code=200)

        result = runner.invoke(
            session, ["send", "cao-test", "hello", "--terminal", "xyz99999", "--async"]
        )

        assert result.exit_code == 0
        assert "Message sent" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_server_down(self, mock_get, mock_post, runner):
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        status_resp = MagicMock(status_code=200)
        status_resp.json.return_value = {"status": "idle"}
        mock_get.side_effect = [resolve_resp, status_resp]
        mock_post.side_effect = requests.exceptions.ConnectionError("refused")

        result = runner.invoke(session, ["send", "cao-test", "hello"])

        assert result.exit_code != 0
        assert "Failed to connect to cao-server" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_terminal_not_idle(self, mock_get, runner):
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        status_resp = MagicMock(status_code=200)
        status_resp.json.return_value = {"status": "processing"}
        mock_get.side_effect = [resolve_resp, status_resp]

        result = runner.invoke(session, ["send", "cao-test", "hello"])

        assert result.exit_code != 0
        assert "processing" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_resolve_conductor_no_terminals(self, mock_get, runner):
        resolve_resp = MagicMock(status_code=200, json=lambda: [])
        mock_get.return_value = resolve_resp

        result = runner.invoke(session, ["send", "cao-test", "hello"])

        assert result.exit_code != 0
        assert "No terminals found" in result.output


class TestSendSync:
    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sync_completed(self, mock_get, mock_post, mock_time, runner):
        """Default (sync) mode polls until completed, then prints output."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        poll_resp = MagicMock(status_code=200)
        poll_resp.json.return_value = {"status": "completed"}
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "The answer is 42"}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, poll_resp, output_resp]
        mock_post.return_value = MagicMock(status_code=200)
        mock_time.time.return_value = 0
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question"])

        assert result.exit_code == 0
        assert "The answer is 42" in result.output
        assert "Message sent" not in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sync_error_status(self, mock_get, mock_post, mock_time, runner):
        """Default (sync) mode detects error status and raises."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        poll_resp = MagicMock(status_code=200)
        poll_resp.json.return_value = {"status": "error"}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, poll_resp]
        mock_post.return_value = MagicMock(status_code=200)
        mock_time.time.return_value = 0
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question"])

        assert result.exit_code != 0
        assert "ERROR" in result.output

    @patch("cli_agent_orchestrator.utils.terminal.time")
    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sync_timeout(
        self, mock_get, mock_post, mock_session_time, mock_terminal_time, runner
    ):
        """--timeout raises on expiry."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        poll_resp = MagicMock(status_code=200)
        poll_resp.json.return_value = {"status": "processing"}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, poll_resp]
        mock_post.return_value = MagicMock(status_code=200)
        mock_session_time.time.return_value = 0
        mock_session_time.sleep = MagicMock()
        mock_terminal_time.time.side_effect = [0, 31]
        mock_terminal_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question", "--timeout", "30"])

        assert result.exit_code != 0
        assert "Timed out" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sync_timeout_completes_before_expiry(
        self, mock_get, mock_post, mock_time, runner
    ):
        """--timeout does not interfere when terminal completes in time."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        poll_resp = MagicMock(status_code=200)
        poll_resp.json.return_value = {"status": "completed"}
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "done"}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, poll_resp, output_resp]
        mock_post.return_value = MagicMock(status_code=200)
        mock_time.time.return_value = 0
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question", "--timeout", "60"])

        assert result.exit_code == 0
        assert "done" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sync_poll_request_exception(self, mock_get, mock_post, mock_time, runner):
        """A poll failure that will not clear on retry (a 4xx) raises ClickException.

        A connection error or a 5xx is retried instead (#1016), see
        test/cli/commands/test_poll_failures.py.
        """
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        gone_resp = MagicMock(status_code=404)
        gone_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "404 Not Found", response=MagicMock(status_code=404)
        )
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, gone_resp]
        mock_post.return_value = MagicMock(status_code=200)
        mock_time.time.return_value = 0
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question"])

        assert result.exit_code != 0
        assert "Failed to poll terminal status" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sync_output_fetch_error(self, mock_get, mock_post, mock_time, runner):
        """A completed status cannot turn an output-fetch failure into success."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        poll_resp = MagicMock(status_code=200)
        poll_resp.json.return_value = {"status": "completed"}
        mock_get.side_effect = [
            resolve_resp,
            pre_send_status_resp,
            poll_resp,
            requests.exceptions.ConnectionError("refused"),
        ]
        mock_post.return_value = MagicMock(status_code=200)
        mock_time.time.return_value = 0
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question"])

        assert result.exit_code == 1
        assert "Failed to retrieve the agent response" in result.output

    @patch("cli_agent_orchestrator.cli.commands.session.sys.exit")
    @patch("cli_agent_orchestrator.utils.terminal.time")
    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sync_keyboard_interrupt(
        self, mock_get, mock_post, mock_session_time, mock_terminal_time, mock_exit, runner
    ):
        """KeyboardInterrupt during poll calls sys.exit(130)."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        poll_resp = MagicMock(status_code=200)
        poll_resp.json.return_value = {"status": "processing"}
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": None}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, poll_resp, output_resp]
        mock_post.return_value = MagicMock(status_code=200)
        mock_session_time.time.return_value = 0
        mock_session_time.sleep = MagicMock()
        mock_terminal_time.time.return_value = 0
        # sleep(1) in poll loop raises KeyboardInterrupt
        mock_terminal_time.sleep.side_effect = KeyboardInterrupt()

        runner.invoke(session, ["send", "cao-test", "question"])

        mock_exit.assert_any_call(130)


class TestSendDispatchBoundary:
    """#735: `send` must keep the dispatch boundary and forward it as evidence."""

    @patch("cli_agent_orchestrator.cli.commands.session.poll_until_done")
    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_forwards_dispatch_boundary_and_skips_sleep(
        self, mock_get, mock_post, mock_time, mock_poll, runner
    ):
        """A named boundary is parsed from the POST body, passed to
        ``poll_until_done`` as ``min_generation``, and the flat 3s grace sleep
        is skipped -- the server already named the turn."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "done"}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, output_resp]
        post_resp = MagicMock(status_code=200)
        post_resp.json.return_value = {"success": True, "dispatch_boundary": 42}
        mock_post.return_value = post_resp
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question"])

        assert result.exit_code == 0
        mock_poll.assert_called_once()
        _, kwargs = mock_poll.call_args
        assert kwargs["min_generation"] == 42
        mock_time.sleep.assert_not_called()

    @patch("cli_agent_orchestrator.cli.commands.session.poll_until_done")
    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_sleeps_and_forwards_none_when_no_boundary_named(
        self, mock_get, mock_post, mock_time, mock_poll, runner
    ):
        """An older cao-server (or herdr) answers with no ``dispatch_boundary``:
        `send` must fall back to the flat 3s sleep and pass no generation."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "done"}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, output_resp]
        post_resp = MagicMock(status_code=200)
        post_resp.json.return_value = {"success": True}
        mock_post.return_value = post_resp
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question"])

        assert result.exit_code == 0
        mock_poll.assert_called_once()
        _, kwargs = mock_poll.call_args
        assert kwargs["min_generation"] is None
        mock_time.sleep.assert_called_once_with(3)

    @patch("cli_agent_orchestrator.cli.commands.session.poll_until_done")
    @patch("cli_agent_orchestrator.cli.commands.session.time")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.post")
    @patch("cli_agent_orchestrator.cli.commands.session.api_http.get")
    def test_send_handles_a_non_dict_json_body(
        self, mock_get, mock_post, mock_time, mock_poll, runner
    ):
        """A malformed (non-dict) JSON body from the POST response must not
        crash with a raw AttributeError from ``.get()`` on a list/scalar --
        it should be treated as naming no boundary, same as an older server."""
        resolve_resp = MagicMock(status_code=200, json=lambda: [{"id": "abc12345"}])
        pre_send_status_resp = MagicMock(status_code=200)
        pre_send_status_resp.json.return_value = {"status": "idle"}
        output_resp = MagicMock(status_code=200)
        output_resp.json.return_value = {"output": "done"}
        mock_get.side_effect = [resolve_resp, pre_send_status_resp, output_resp]
        post_resp = MagicMock(status_code=200, json=lambda: [1, 2, 3])
        mock_post.return_value = post_resp
        mock_time.sleep = MagicMock()

        result = runner.invoke(session, ["send", "cao-test", "question"])

        assert result.exit_code == 0
        mock_poll.assert_called_once()
        _, kwargs = mock_poll.call_args
        assert kwargs["min_generation"] is None
        mock_time.sleep.assert_called_once_with(3)
