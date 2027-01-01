"""Review and release exact user holds in an operator shell."""

import re

from test.api.test_backlog import WORKPLACE, client, isolated, refresh, show, submit  # noqa: F401
from test.api.test_backlog_attempts import clock  # noqa: F401
from test.api.test_backlog_conductor import cao  # noqa: F401
from test.api.test_backlog_wakes import configure, small
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401

from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands import backlog as backlog_cli
from cli_agent_orchestrator.cli.main import cli

ARGS = ["backlog", "answer", "--workplace", "demo"]


def test_operator_can_answer_two_exact_holds_on_one_item(cao, tmp_path, clock, monkeypatch):
    _, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "held")
        first = submit(api, "hold", key="held", who="user", on="none", ask="Is the name right?")
        refresh(api)
        clock[0] += 1000
        submit(api, "hold", key="held", who="user", on="none", ask="Is the date right?")
        refresh(api)

        def call(method, path, **kwargs):
            response = api.request(method, "/backlog" + path, **kwargs)
            assert response.status_code in {200, 202}, response.text
            return response.json()

        monkeypatch.setattr(backlog_cli, "_call", call)
        result = CliRunner().invoke(cli, ARGS, input="n\ny\n", env={"CAO_TERMINAL_ID": None})
        assert result.exit_code == 0, result.output
        assert "Is the name right?" in result.output
        assert "Is the date right?" in result.output
        assert result.output.endswith(
            "Hold release requests\nheld  Is the date right?  (pending)\n"
        )
        assert not re.search(r"\b[0-9a-f]{64}\b", result.output)
        refresh(api)
        assert [hold["hold_id"] for hold in show(api, "held")["holds"]] == [first["request_id"]]

        route = f"{WORKPLACE}/needs-you?user_holds=true"
        assert api.get(route, headers={"X-Forwarded-For": "192.0.2.1"}).status_code == 403
        assert api.get(route + "&caller_id=worker").status_code == 403


def test_answer_refuses_an_agent_before_it_reads(cao, monkeypatch):
    _, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("agent made a backlog request")

    monkeypatch.setattr(backlog_cli, "_call", unexpected)
    result = CliRunner().invoke(cli, ARGS, env={"CAO_TERMINAL_ID": "agent"})
    assert result.exit_code == 1
    assert "outside CAO terminals" in result.output
