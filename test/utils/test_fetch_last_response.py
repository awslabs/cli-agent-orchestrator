"""The command line asks again for an answer that CAO can't read for now (503)."""

from unittest.mock import Mock

import click
import pytest
import requests

from cli_agent_orchestrator.utils import terminal

WHY = "CAO can't read this terminal's history right now. Try again in a few minutes."


def reply(status, body):
    response = requests.Response()
    response.status_code = status
    response.json = lambda: body
    return response


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(terminal.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(terminal.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def asks(monkeypatch, *replies):
    get = Mock(side_effect=replies)
    monkeypatch.setattr(terminal.api_http, "get", get)
    return get


def test_it_asks_again_until_there_is_an_answer(monkeypatch, clock):
    get = asks(monkeypatch, *[reply(503, {"detail": WHY})] * 3, reply(200, {"output": "done"}))
    assert terminal.fetch_last_response("aaaa0001", 300, timeout=30) == "done"
    assert get.call_count == 4 and get.call_args.kwargs["timeout"] == 30


def test_it_says_plainly_that_the_time_is_over(monkeypatch, clock):
    get = asks(monkeypatch, *[reply(503, {"detail": WHY})] * 99)
    with pytest.raises(click.ClickException) as raised:
        terminal.fetch_last_response("aaaa0001", 20)
    assert raised.value.message == (f"The agent finished, but its answer could not be read. {WHY}")
    assert (get.call_count, clock[0]) == (5, 20)


def test_another_error_is_not_asked_again(monkeypatch, clock):
    get = asks(monkeypatch, reply(500, {"detail": "no marker"}))
    with pytest.raises(requests.HTTPError):
        terminal.fetch_last_response("aaaa0001", 300)
    get.assert_called_once()
