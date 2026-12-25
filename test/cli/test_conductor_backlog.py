"""`cao conductor backlog` against a stub HTTP layer (#1648 slice 2b)."""

import json

import pytest
from click.testing import CliRunner
from requests import RequestException

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.utils import api_http

# Synthetic terminal ids, built from numbers so no literal id sits in the source.
TID = f"{0x1A2B3C4D:08x}"
OTHER = f"{0x5E6F7A8B:08x}"

RESOLVED = {
    "terminal_id": TID,
    "agent_profile": "cao_conductor",
    "session": "cao-conductor",
    "started_at": "2026-12-18T10:41:00Z",
    "working_directory": "/srv/w1",
}
TERMINALS = [
    {
        "terminal_id": TID,
        "agent_profile": "cao_conductor",
        "working_directory": "/srv/w1",
        "started_at": "2026-12-18T10:41:00Z",
        "reason": "root",
    },
    {
        "terminal_id": OTHER,
        "agent_profile": "developer",
        "working_directory": "/srv/w1/sub",
        "started_at": "2026-12-18T10:43:00Z",
        "reason": "root",
    },
]


class Reply:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


@pytest.fixture
def stub(tmp_path, monkeypatch):
    monkeypatch.setenv("CAO_HOME_DIR", str(tmp_path))
    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    (tmp_path / "settings.json").write_text(
        '{"tasks":{"enabled":true},"backlog":{"enabled":true,"attempts":{"enabled":true}}}'
    )
    calls = []
    replies = {}

    def make(method):
        def call(url, **kwargs):
            path = url.split("/backlog", 1)[-1]
            calls.append((method, path, kwargs.get("json"), kwargs.get("params")))
            reply = replies.get((method, path), replies.get(method))
            if isinstance(reply, Exception):
                raise reply
            if reply is None:
                return Reply(200, {})
            return Reply(*reply)

        return call

    for method in ("get", "post", "put", "delete"):
        monkeypatch.setattr(api_http, method, make(method.upper()))
    return calls, replies


def run(*args, **kwargs):
    return CliRunner().invoke(cli, list(args), **kwargs)


def test_set_by_session_sends_put_and_prints_the_echo(stub):
    calls, replies = stub
    replies["PUT"] = (202, {"request_id": "3f" * 32, "status": "pending", "resolved": RESOLVED})
    result = run("conductor", "backlog", "set", "cao-conductor", "--workplace", "w1")
    assert result.exit_code == 0, result.output
    assert calls == [("PUT", "/workplaces/w1/conductor", {"session": "cao-conductor"}, None)]
    for text in (TID, "cao_conductor", "session cao-conductor", "/srv/w1", "w1"):
        assert text in result.output
    assert "cao backlog refresh --workplace w1" in result.output


def test_an_eight_hex_target_is_a_terminal_id(stub):
    calls, replies = stub
    replies["PUT"] = (200, {"request_id": "3f" * 32, "status": "applied", "resolved": RESOLVED})
    result = run("conductor", "backlog", "set", TID, "--workplace", "w1")
    assert result.exit_code == 0, result.output
    assert calls[0][2] == {"terminal_id": TID}
    upper = run("conductor", "backlog", "set", TID.upper(), "--workplace", "w1")
    assert upper.exit_code == 0
    assert calls[1][2] == {"session": TID.upper()}


@pytest.mark.parametrize(
    ("reason", "code"),
    [("no_root_terminal", 3), ("several_root_terminals", 4), ("no_live_launch", 5)],
)
def test_each_refusal_prints_the_list_and_exits_with_its_code(stub, reason, code):
    _, replies = stub
    body = {"reason": reason, "detail": "refused", "session": "cao-conductor"}
    if reason != "no_live_launch":
        body |= {"session_found": True, "terminals": TERMINALS}
    replies["PUT"] = (409, body)
    result = run("conductor", "backlog", "set", "conductor", "--workplace", "w1")
    assert result.exit_code == code, result.output
    if reason != "no_live_launch":
        for entry in TERMINALS:
            assert entry["terminal_id"] in result.output
            assert entry["working_directory"] in result.output
    if reason == "several_root_terminals":
        assert "2 root terminals" in result.output
        assert "Run set with one terminal id" in result.output
    if reason == "no_root_terminal":
        assert "no live root terminal" in result.output
        assert "Start the conductor first, or pass a terminal id." in result.output
    as_json = run("conductor", "backlog", "set", "conductor", "--workplace", "w1", "--json")
    assert as_json.exit_code == code
    assert json.loads(as_json.output) == body


def test_json_prints_the_server_body_on_success(stub):
    _, replies = stub
    body = {"request_id": "3f" * 32, "status": "pending", "resolved": RESOLVED}
    replies["PUT"] = (202, body)
    result = run("conductor", "backlog", "set", "conductor", "--workplace", "w1", "--json")
    assert result.exit_code == 0
    assert json.loads(result.output) == body


@pytest.mark.parametrize(
    "reply",
    [
        (403, {"detail": "advisory local operator required"}),
        (422, {"detail": "invalid backlog input"}),
        (409, {"detail": "backlog conflict"}),
        (503, {"detail": "backlog storage unavailable"}),
        RequestException("down"),
    ],
)
def test_other_failures_exit_one(stub, reply):
    _, replies = stub
    replies["PUT"] = reply
    result = run("conductor", "backlog", "set", "conductor", "--workplace", "w1")
    assert result.exit_code == 1, result.output


def test_clear_sends_delete(stub):
    calls, replies = stub
    replies["DELETE"] = (202, {"request_id": "ab" * 32, "status": "pending"})
    result = run("conductor", "backlog", "clear", "--workplace", "w1", "--request-key", "k1")
    assert result.exit_code == 0, result.output
    assert calls == [("DELETE", "/workplaces/w1/conductor", None, None)]
    replies["DELETE"] = (409, {"detail": "backlog conflict"})
    failed = run("conductor", "backlog", "clear", "--workplace", "w1")
    assert (failed.exit_code, failed.output) == (1, "Error: backlog conflict\n")


def test_no_target_without_a_tty_is_a_usage_error_and_sends_nothing(stub):
    calls, _ = stub
    result = run("conductor", "backlog", "set", "--workplace", "w1")
    assert result.exit_code == 2
    assert "TARGET is required when not run interactively" in result.output
    assert calls == []


def _candidates(count):
    return [
        {
            "session": f"cao-s{index}",
            "terminal_id": f"{index:08x}",
            "agent_profile": "cao_conductor",
            "started_at": f"2026-12-18T10:{index:02d}:00Z",
            "root_reason": "operator",
            "working_directory": f"/srv/w{index}",
            "under_workplace_root": index == 1,
        }
        for index in range(count)
    ]


def test_the_interactive_pick_sends_only_the_chosen_terminal_id(stub, monkeypatch):
    from cli_agent_orchestrator.cli.commands import conductor

    calls, replies = stub
    monkeypatch.setattr(conductor, "_interactive", lambda: True)
    listed = _candidates(50)
    replies[("GET", "/workplaces/w1/conductor/candidates")] = (
        200,
        {"candidates": listed, "total": 51},
    )
    replies["PUT"] = (202, {"request_id": "3f" * 32, "status": "pending", "resolved": RESOLVED})
    result = run("conductor", "backlog", "set", "--workplace", "w1", input="2\n")
    assert result.exit_code == 0, result.output
    assert "showing 50 of 51" in result.output
    assert "* under this workplace's root" in result.output
    assert "Bind which one?" in result.output
    assert "/srv/w1" in result.output
    assert calls[-1] == (
        "PUT",
        "/workplaces/w1/conductor",
        {"terminal_id": listed[1]["terminal_id"]},
        None,
    )


def test_the_interactive_pick_with_no_candidates_exits_one_and_asks_nothing(stub, monkeypatch):
    from cli_agent_orchestrator.cli.commands import conductor

    calls, replies = stub
    monkeypatch.setattr(conductor, "_interactive", lambda: True)
    replies["GET"] = (200, {"candidates": [], "total": 0})
    result = run("conductor", "backlog", "set", "--workplace", "w1")
    assert result.exit_code == 1
    assert "Bind which one?" not in result.output
    assert [call[0] for call in calls] == ["GET"]


@pytest.mark.parametrize(
    "args",
    [
        ("--workplace", "a", "set", "x"),
        ("--workplace", "a", "set", "x", "--workplace", "b"),
        ("--json", "set", "x", "--workplace", "b"),
        ("--workplace", "a", "clear", "--workplace", "b"),
    ],
)
def test_a_group_level_option_with_a_subcommand_is_rejected(stub, args):
    calls, _ = stub
    result = run("conductor", "backlog", *args)
    assert result.exit_code == 2, result.output
    assert "goes after set" in result.output
    assert calls == []


def test_the_show_form_is_a_read_and_needs_a_workplace(stub, monkeypatch):
    calls, replies = stub
    body = {"workplace": "w1", "conductor": "live", "binding": {"terminal_id": TID}}
    replies["GET"] = (200, body)
    monkeypatch.setenv("CAO_TERMINAL_ID", TID)
    shown = run("conductor", "backlog", "--workplace", "w1", "--json")
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output) == body
    assert calls == [("GET", "/workplaces/w1/conductor", None, None)]
    plain = run("conductor", "backlog", "--workplace", "w1")
    assert plain.exit_code == 0 and "live" in plain.output
    missing = run("conductor", "backlog")
    assert missing.exit_code == 2
    assert "--workplace" in missing.output


@pytest.mark.parametrize("command", [("set", "conductor"), ("clear",)])
def test_set_and_clear_are_refused_inside_a_cao_terminal(stub, monkeypatch, command):
    calls, _ = stub
    monkeypatch.setenv("CAO_TERMINAL_ID", TID)
    result = run("conductor", "backlog", *command, "--workplace", "w1")
    assert result.exit_code == 1
    assert "outside CAO terminals" in result.output
    assert calls == []


def test_conductor_with_no_subcommand_prints_help(stub):
    result = run("conductor")
    assert result.exit_code == 0
    assert "backlog" in result.output


@pytest.mark.parametrize(
    ("args", "reply", "expected"),
    [
        (("backlog", "list", "--workplace", "w1"), (409, {"reason": "x"}), "backlog conflict"),
        (("backlog", "status"), (404, {}), "backlog record or route missing"),
        (("backlog", "refresh", "--workplace", "w1"), (503, {}), "backlog storage unavailable"),
        (("backlog", "cancel", "k", "--workplace", "w1"), (500, {}), "backlog request failed"),
        (("backlog", "attempts", "k", "--workplace", "w1"), (409, {}), "backlog conflict"),
    ],
)
def test_slice_one_and_2a_leaves_keep_their_errors(stub, args, reply, expected):
    _, replies = stub
    for method in ("GET", "POST"):
        replies[method] = reply
    result = run(*args)
    assert (result.exit_code, result.output) == (1, f"Error: {expected}\n")


class NotJson(Reply):
    def json(self):
        raise ValueError("not json")


def test_a_non_json_success_exits_one_without_a_traceback(stub, monkeypatch):
    calls, _ = stub
    monkeypatch.setattr(api_http, "put", lambda url, **kwargs: NotJson(202, None))
    result = run("conductor", "backlog", "set", "conductor", "--workplace", "w1")
    assert result.exit_code == 1, result.output
    assert result.output == "Error: backlog request failed\n"
    assert not isinstance(result.exception, ValueError)
