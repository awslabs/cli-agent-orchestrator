"""Review and release exact user holds in an operator shell."""

import json
import re

from test.api.test_backlog import WORKPLACE, client, isolated, refresh, show, submit  # noqa: F401
from test.api.test_backlog_attempts import clock  # noqa: F401
from test.api.test_backlog_conductor import cao  # noqa: F401
from test.api.test_backlog_wakes import configure, small
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401

import pytest
from click.testing import CliRunner
from requests import Response

from cli_agent_orchestrator.cli.commands import backlog as backlog_cli
from cli_agent_orchestrator.cli.main import cli

ARGS = ["backlog", "answer", "--workplace", "demo"]


@pytest.mark.parametrize("outcome", ["hold released", "hold already gone", "release queued"])
def test_operator_can_answer_two_exact_holds_on_one_item(
    cao, tmp_path, clock, monkeypatch, outcome
):
    _, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "held", title="Check the release date")
        first = submit(api, "hold", key="held", who="user", on="none", ask="Is the name right?")
        refresh(api)
        clock[0] += 1000
        second = submit(api, "hold", key="held", who="user", on="none", ask="Is the date right?")
        refresh(api)

        def call(method, path, **kwargs):
            if method == "POST" and outcome == "hold already gone":
                submit(api, "release", key="held", hold_id=second["request_id"])
                refresh(api)
            if method == "GET" and "/requests/" in path and outcome != "release queued":
                refresh(api)
            kwargs.pop("missing_route_hint", None)
            response = api.request(method, "/backlog" + path, **kwargs)
            assert response.status_code in {200, 202}, response.text
            return response.json()

        monkeypatch.setattr(backlog_cli, "_call", call)
        monkeypatch.setattr(backlog_cli, "sleep", lambda _: None)
        result = CliRunner().invoke(cli, ARGS, input="n\ny\n", env={"CAO_TERMINAL_ID": None})
        assert result.exit_code == 0, result.output
        assert (
            "held  Check the release date\n  Is the name right?\nLet this step go on? [y/N]: n"
            in result.output
        )
        assert "  Is the date right?\nLet this step go on? [y/N]: y" in result.output
        assert f"Hold releases\nheld  Check the release date  {outcome}" in result.output
        assert result.output.endswith(
            "CAO doesn't store your answer; tell the conductor what you decided.\n"
        )
        assert not re.search(r"\b[0-9a-f]{64}\b", result.output)
        refresh(api)
        assert [hold["hold_id"] for hold in show(api, "held")["holds"]] == [first["request_id"]]

        route = f"{WORKPLACE}/needs-you?user_holds=true"
        assert api.get(route, headers={"X-Forwarded-For": "192.0.2.1"}).status_code == 403
        assert api.get(route + "&caller_id=worker").status_code == 403


@pytest.mark.parametrize(
    ("status_code", "body", "message"),
    [
        (200, {"items": []}, "restart cao-server after the update"),
        (200, {"items": [{"reason": "conductor_unbound"}]}, "restart cao-server after the update"),
        (404, {"detail": "Not Found"}, "restart cao-server after the update"),
        (404, {"detail": "backlog record missing"}, "backlog record or route missing"),
    ],
)
def test_answer_explains_a_server_without_the_route(cao, monkeypatch, status_code, body, message):
    _, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)
    response = Response()
    response.status_code = status_code
    response._content = json.dumps(body).encode()
    monkeypatch.setattr(backlog_cli.api_http, "get", lambda *_args, **_kwargs: response)

    result = CliRunner().invoke(cli, ARGS, env={"CAO_TERMINAL_ID": None})
    assert result.exit_code == 1
    assert message in result.output
    assert result.exception is not None and isinstance(result.exception, SystemExit)


def test_answer_refuses_an_agent_before_it_reads(cao, monkeypatch):
    _, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("agent made a backlog request")

    monkeypatch.setattr(backlog_cli, "_call", unexpected)
    result = CliRunner().invoke(cli, ARGS, env={"CAO_TERMINAL_ID": "agent"})
    assert result.exit_code == 1
    assert "outside CAO terminals" in result.output
