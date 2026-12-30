"""`cao launch --workplace` (#1648): one live conductor, a question, the hook and the binding.

The local API is a stub that records every call in order.
"""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from requests import ConnectionError as Unreachable
from requests import HTTPError

from cli_agent_orchestrator.cli.commands import launch as launch_module
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.utils import api_http

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "launch_without_workplace.json"
# Synthetic terminal ids, built from numbers so no literal id sits in the source.
NEW = f"{0x1A2B3C4D:08x}"
OLD = f"{0x5E6F7A8B:08x}"
CONDUCTOR = "/backlog/workplaces/demo/conductor"
CHECK = "cao conductor backlog --workplace demo"
ORDINARY = {
    "interactive": ["--agents", "dev", "--provider", "claude_code"],
    "headless": ["--agents", "dev", "--headless", "--auto-approve", "--session-name", "s1"],
    "yolo": ["--agents", "dev", "--provider", "codex", "--yolo", "--working-directory", "/w"],
    "declined": ["--agents", "dev"],
}


class Reply:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(f"{self.status_code} error")


class Api:
    """Replies by (method, path); a list is served one by one, and its last entry stays."""

    def __init__(self, root):
        self.calls = []
        self.flushed = []
        self.replies = {
            ("GET", "/backlog/workplaces/demo"): Reply(200, {"slug": "demo", "root": root}),
            ("GET", "/backlog/status"): Reply(200, {"mode": "effective", "wake": "on"}),
            ("GET", CONDUCTOR): Reply(200, {"conductor": "unbound", "binding": None}),
            ("GET", f"/terminals/{OLD}"): Reply(200, {"id": OLD}),
            ("GET", "/sessions/cao-old"): Reply(200, {"session": {"name": "cao-old"}}),
            ("POST", "/sessions"): Reply(
                201, {"id": NEW, "name": "dev-1", "session_name": "cao-s1"}
            ),
            ("PUT", CONDUCTOR): Reply(202, {"status": "pending", "resolved": {"terminal_id": NEW}}),
        }

    def verb(self, method):
        def call(url, **kwargs):
            path = "/" + url.split("//", 1)[1].split("/", 1)[1]
            self.calls.append((method, path, kwargs))
            reply = self.replies[(method, path)]
            if isinstance(reply, list):
                reply = reply.pop(0) if len(reply) > 1 else reply[0]
            if isinstance(reply, BaseException):
                raise reply
            return reply

        return call

    def order(self):
        return [(method, path) for method, path, _ in self.calls]

    def sent(self, method, path):
        return [kwargs for m, p, kwargs in self.calls if (m, p) == (method, path)]


@pytest.fixture
def api(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    found = Api(str(root))
    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    monkeypatch.chdir(root)
    for method in ("get", "post", "put", "delete"):
        monkeypatch.setattr(api_http, method, found.verb(method.upper()))
    profile = AgentProfile(name="dev", description="d", role="developer")
    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.agent_profiles.load_agent_profile", lambda name: profile
    )
    monkeypatch.setattr(launch_module, "sync_backend_from_server", lambda: None)
    # A local (non-remote) server: the /health backend probe is not under test here.
    monkeypatch.setattr(launch_module, "server_terminal_backend", lambda: None)
    monkeypatch.setattr(launch_module, "wait_until_terminal_status", lambda *a, **k: True)
    monkeypatch.setattr(launch_module, "_is_waiting_on_user", lambda terminal: False)
    backend = patch.object(launch_module, "get_backend").start()
    backend.return_value.attach_session.side_effect = lambda name: found.calls.append(
        ("ATTACH", name, {})
    )
    yield found
    patch.stopall()


@pytest.fixture
def person(monkeypatch, api):
    """A person at a terminal, a CAO with the hook, and no managed policy."""
    from cli_agent_orchestrator.cli.commands import workplace
    from cli_agent_orchestrator.utils import stop_hook

    monkeypatch.setattr(workplace, "_interactive", lambda: True)
    terminal = SimpleNamespace(tcflush=lambda *args: api.flushed.append(args), TCIFLUSH=0)
    monkeypatch.setattr(workplace, "termios", terminal, raising=False)
    monkeypatch.setattr(stop_hook, "find_stop_hook", lambda: "/x/cao-stop-hook")
    monkeypatch.setattr(stop_hook, "MANAGED_SETTINGS", ())


def launch(*args, answer="y\n", provider="claude_code"):
    chosen = ["--provider", provider] if provider else []
    return CliRunner().invoke(
        cli, ["launch", "--agents", "dev", *chosen, "--workplace", "demo", *args], input=answer
    )


def bound(terminal=OLD, state="live"):
    binding = {"terminal_id": terminal, "session_name": "cao-old"}
    return Reply(200, {"conductor": state, "binding": binding})


# ------------------------------------------------------------------ without the option


def record_ordinary(api):
    """What an ordinary launch prints and sends, without this machine's paths."""
    found = {}
    for name, args in ORDINARY.items():
        api.calls.clear()
        done = CliRunner().invoke(
            cli, ["launch", *args], input="n\n" if name == "declined" else "y\n"
        )
        calls = [[method, path, dict(kwargs)] for method, path, kwargs in api.calls]
        text = json.dumps([done.exit_code, done.output, calls], sort_keys=True)
        found[name] = json.loads(text.replace(os.getcwd(), "<cwd>"))
    return found


def test_an_ordinary_launch_is_what_it_was(api):
    """Captured on the commit before this option."""
    assert record_ordinary(api) == json.loads(FIXTURE.read_text())


# ------------------------------------------------------------------ launch and bind


def test_the_new_agent_is_bound_before_the_attach(api, person):
    done = launch()
    assert done.exit_code == 0, done.output
    assert api.order() == [
        ("GET", "/backlog/workplaces/demo"),
        ("GET", CONDUCTOR),
        ("GET", "/backlog/status"),
        ("GET", CONDUCTOR),
        ("POST", "/sessions"),
        ("GET", CONDUCTOR),
        ("PUT", CONDUCTOR),
        ("ATTACH", "cao-s1"),
    ]
    (create,) = api.sent("POST", "/sessions")
    assert create["json"]["stop_hook_workplace"] == "demo"
    assert (
        create["params"]["working_directory"]
        == api.replies[("GET", "/backlog/workplaces/demo")].json()["root"]
    )
    assert len(create["params"]["idempotency_key"]) == 32
    (put,) = api.sent("PUT", CONDUCTOR)
    assert put["json"] == {"terminal_id": NEW} and len(put["headers"]["Idempotency-Key"]) == 32


def test_each_launch_has_its_own_keys(api, person):
    launch()
    launch()
    first, second = api.sent("POST", "/sessions")
    assert first["params"]["idempotency_key"] != second["params"]["idempotency_key"]
    first, second = api.sent("PUT", CONDUCTOR)
    assert first["headers"] != second["headers"]


def test_the_question_shows_what_will_happen(api, person):
    done = launch()
    plan, _, after = done.output.partition("Proceed?")
    for text in ("workplace 'demo'", "claude_code", os.getcwd(), "Stop hook"):
        assert text in plan, text
    assert NEW in after and "--auto-approve" not in done.output


def test_a_working_directory_wins_over_the_registered_folder(api, person, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    assert launch("--working-directory", "../other").exit_code == 0
    (create,) = api.sent("POST", "/sessions")
    assert create["params"]["working_directory"] == str(other)


@pytest.mark.parametrize("flag", ["--auto-approve", "--yolo"])
@pytest.mark.parametrize("provider", ["claude_code", "mock_cli"])
def test_no_flag_and_no_provider_skips_the_question(api, person, flag, provider):
    done = launch(flag, answer="n\n", provider=provider)
    assert done.exit_code == 1 and done.output.count("Proceed?") == 1
    assert ("POST", "/sessions") not in api.order()


@pytest.mark.parametrize("terminal", ["", "1a2b3c4d"])
def test_an_agents_terminal_is_refused(api, person, monkeypatch, terminal):
    monkeypatch.setenv("CAO_TERMINAL_ID", terminal)
    assert launch().exit_code == 1 and api.calls == []


def test_a_pipe_is_refused(api):
    assert launch().exit_code == 1 and api.calls == []


# ------------------------------------------------------------------ another conductor


@pytest.mark.parametrize("flags", [(), ("--yolo",), ("--auto-approve", "--headless")])
def test_a_live_conductor_stops_the_launch_before_anything_starts(api, person, flags):
    api.replies[("GET", CONDUCTOR)] = bound()
    done = launch(*flags)
    assert done.exit_code == 1 and OLD in done.output and "cao-old" in done.output
    assert "Proceed?" not in done.output
    assert "To replace it, first run: cao shutdown --session cao-old\n" in done.output
    assert "cao conductor backlog clear --workplace demo" in done.output
    assert not {method for method, _ in api.order()} & {"POST", "PUT", "ATTACH"}


def test_a_conductor_bound_while_you_read_the_question_stops_the_launch(api, person):
    unbound = Reply(200, {"conductor": "unbound", "binding": None})
    api.replies[("GET", CONDUCTOR)] = [unbound, bound()]
    done = launch()
    assert done.exit_code == 1 and "Proceed?" in done.output and OLD in done.output
    assert ("POST", "/sessions") not in api.order()


@pytest.mark.parametrize("state", ["ended", "missing"])
def test_a_conductor_that_is_gone_is_replaced(api, person, state):
    api.replies[("GET", CONDUCTOR)] = bound(state=state)
    assert launch().exit_code == 0
    assert ("PUT", CONDUCTOR) in api.order()


LOST = "CAO can't find the session of the conductor that is bound now"


def test_a_binding_that_reads_live_for_a_terminal_that_is_gone_is_replaced(api, person):
    api.replies[("GET", CONDUCTOR)] = bound()
    api.replies[("GET", f"/terminals/{OLD}")] = Reply(404, {})
    done = launch()
    assert done.exit_code == 0 and LOST not in done.output
    assert ("PUT", CONDUCTOR) in api.order()


@pytest.mark.parametrize("answer", ["y\n", "n\n"])
def test_a_conductor_whose_session_is_not_found_is_named_before_the_question(api, person, answer):
    # After a restart of the machine it is gone. But the server also says 404 when it can't ask
    # tmux, and then the conductor may still run.
    api.replies[("GET", CONDUCTOR)] = bound()
    api.replies[("GET", "/sessions/cao-old")] = Reply(404, {})
    done = launch(answer=answer)
    plan = done.output.partition("Proceed?")[0]
    assert f"{LOST}: terminal {OLD}, session cao-old." in plan
    assert "This launch replaces it. If it still runs, answer no." in plan
    assert done.exit_code == (0 if answer == "y\n" else 1)
    assert (("POST", "/sessions") in api.order()) == (("PUT", CONDUCTOR) in api.order())
    assert (("PUT", CONDUCTOR) in api.order()) == (answer == "y\n")


@pytest.mark.parametrize("misses", [1, 2])
def test_a_conductor_whose_session_is_found_again_is_kept(api, person, misses):
    # Found again while the question was open, or while the agent started.
    api.replies[("GET", CONDUCTOR)] = bound()
    api.replies[("GET", "/sessions/cao-old")] = [Reply(404, {})] * misses + [Reply(200, {})]
    done = launch()
    assert done.exit_code == 1 and OLD in done.output
    assert ("PUT", CONDUCTOR) not in api.order()
    assert (("POST", "/sessions") in api.order()) == (misses == 2)


@pytest.mark.parametrize("path", [f"/terminals/{OLD}", "/sessions/cao-old"])
def test_an_error_does_not_make_a_conductor_look_gone(api, person, path):
    api.replies[("GET", CONDUCTOR)] = bound()
    api.replies[("GET", path)] = Reply(500, {})
    done = launch()
    assert done.exit_code == 1 and OLD in done.output and LOST not in done.output
    assert ("POST", "/sessions") not in api.order()


@pytest.mark.parametrize("checks", [1, 2])
def test_a_conductor_that_the_person_was_not_told_about_is_never_replaced(api, person, checks):
    # Bound while the question was open, or while the agent started. Its session isn't found.
    unbound = Reply(200, {"conductor": "unbound", "binding": None})
    api.replies[("GET", CONDUCTOR)] = [unbound] * checks + [bound()]
    api.replies[("GET", "/sessions/cao-old")] = Reply(404, {})
    done = launch()
    assert done.exit_code == 1 and OLD in done.output
    assert ("PUT", CONDUCTOR) not in api.order()
    assert (("POST", "/sessions") in api.order()) == (checks == 2)


@pytest.mark.parametrize("checks", [0, 1])
def test_a_server_that_goes_silent_before_the_launch_started_nothing(api, person, checks):
    unbound = Reply(200, {"conductor": "unbound", "binding": None})
    api.replies[("GET", CONDUCTOR)] = [unbound] * checks + [bound()]
    api.replies[("GET", f"/terminals/{OLD}")] = Unreachable("timed out")
    done = launch()
    assert done.exit_code == 1 and "timed out" in done.output
    assert "started anyway" not in done.output and ("POST", "/sessions") not in api.order()


def test_a_conductor_that_cao_cannot_judge_blocks_and_names_the_way_out(api, person):
    binding = {"terminal_id": OLD, "session_name": None}
    api.replies[("GET", CONDUCTOR)] = Reply(200, {"conductor": "live", "binding": binding})
    done = launch()
    assert done.exit_code == 1 and ("POST", "/sessions") not in api.order()
    assert "cao conductor backlog clear --workplace demo" in done.output
    assert "cao shutdown" not in done.output and "session unknown" in done.output


def test_enter_means_yes_and_what_was_typed_early_is_dropped(api, person):
    assert launch(answer="\n").exit_code == 0 and len(api.flushed) == 1


def test_a_folder_that_became_a_link_stops_the_launch(api, person, tmp_path):
    (tmp_path / "other").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "other")
    answer = Reply(200, {"slug": "demo", "root": str(tmp_path / "link")})
    api.replies[("GET", "/backlog/workplaces/demo")] = answer
    done = launch()
    assert done.exit_code == 1 and "is a link now" in done.output
    assert ("POST", "/sessions") not in api.order()


def test_a_launch_without_an_answer_says_how_to_bind(api, person):
    api.replies[("POST", "/sessions")] = Unreachable("timed out")
    done = launch()
    assert done.exit_code == 1 and "If the agent started anyway" in done.output
    assert "cao conductor backlog set --workplace demo" in done.output
    ordinary = CliRunner().invoke(cli, ["launch", *ORDINARY["interactive"]], input="y\n")
    assert ordinary.output.endswith("Failed to connect to cao-server: timed out\n")


@pytest.mark.parametrize("state", ["pending", "applied"])
def test_an_error_after_the_bind_says_only_what_is_still_open(api, person, monkeypatch, state):
    monkeypatch.setattr(launch_module, "wait_for_initial_delivery", lambda *a, **k: None)
    monkeypatch.setattr(launch_module, "poll_until_done", lambda *a, **k: None)
    api.replies[("PUT", CONDUCTOR)] = Reply(202, {"status": state})
    api.replies[("GET", f"/terminals/{NEW}/output")] = Unreachable("timed out")
    done = launch("--headless", "do it")
    error = done.output.partition("Failed to connect to cao-server: timed out")[2]
    assert done.exit_code == 1 and "If the agent started anyway" not in done.output
    check = f"Its binding was pending. To check: {CHECK}\n"
    assert error == (
        "\n" if state == "applied" else f"\nThe agent was started in terminal {NEW}. {check}"
    )


def test_a_conductor_bound_during_the_launch_is_not_replaced(api, person):
    unbound = Reply(200, {"conductor": "unbound", "binding": None})
    api.replies[("GET", CONDUCTOR)] = [unbound, unbound, bound()]
    done = launch()
    assert done.exit_code == 1 and OLD in done.output
    assert ("PUT", CONDUCTOR) not in api.order()
    first, _, command = done.output.partition("Inspect that one first. This command replaces it:")
    assert OLD in first and "cao-old" in first
    assert command.strip() == f"cao conductor backlog set {NEW} --workplace demo"


def test_the_new_agent_already_bound_is_no_conflict(api, person):
    unbound = Reply(200, {"conductor": "unbound", "binding": None})
    api.replies[("GET", CONDUCTOR)] = [unbound, unbound, bound(NEW)]
    assert launch().exit_code == 0


@pytest.mark.parametrize(
    "answer",
    [
        Reply(409, {"reason": "no_live_launch", "detail": "terminal \x1b[2J has no live launch"}),
        Reply(503, {}),
        Reply(403, {}),
        Unreachable("lost"),
        KeyboardInterrupt(),
    ],
)
def test_a_failed_bind_leaves_the_agent_and_says_how_to_bind_it(api, person, answer):
    api.replies[("PUT", CONDUCTOR)] = answer
    done = launch()
    assert done.exit_code == 1 and "\x1b" not in done.output
    assert NEW in done.output and "cao-s1" in done.output and "is running" in done.output
    assert "To bind it in place of any other, run:" in done.output
    assert f"cao conductor backlog set {NEW} --workplace demo" in done.output
    assert not {method for method, _ in api.order()} & {"DELETE", "ATTACH"}


# ------------------------------------------------------------------ the workplace


@pytest.mark.parametrize("answer", [Reply(404, {}), Unreachable("down")])
def test_a_workplace_that_cannot_be_read_names_the_setup_command(api, person, answer):
    api.replies[("GET", "/backlog/workplaces/demo")] = answer
    done = launch()
    assert done.exit_code == 1 and "cao workplace init demo" in done.output
    assert "If cao-server isn't running, start it" in done.output
    assert len(api.calls) == 1


MISSING = "Error: backlog record or route missing\n"


@pytest.mark.parametrize(
    ("attempts", "said", "unsaid"),
    [
        ({}, "attempts are off", "settings has an invalid value"),
        ({"attempts": "invalid_settings"}, "backlog.max_heavy", "cao workplace init"),
    ],
)
def test_attempts_that_are_not_active_are_named(api, person, attempts, said, unsaid):
    # Without attempts the server has no conductor route, so it answers 404 for the route itself.
    api.replies[("GET", CONDUCTOR)] = Reply(404, {})
    api.replies[("GET", "/backlog/status")] = Reply(200, {"mode": "effective"} | attempts)
    done = launch()
    assert done.exit_code == 1 and ("POST", "/sessions") not in api.order()
    assert said in done.output and unsaid not in done.output and MISSING not in done.output


@pytest.mark.parametrize(
    "status",
    [
        Reply(200, {"mode": "effective", "attempts": "effective"}),
        Reply(200, {"mode": "effective", "attempts": "read_only"}),
        Reply(200, {"mode": "diagnostic"}),
        Reply(200, []),
        Reply(200, ValueError("not JSON")),
        Reply(403, {}),
        Reply(503, {}),
        Unreachable("down"),
    ],
)
def test_a_missing_conductor_route_stays_that_without_a_clear_status(api, person, status):
    api.replies[("GET", CONDUCTOR)] = Reply(404, {})
    api.replies[("GET", "/backlog/status")] = status
    assert launch().output == MISSING


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (Unreachable("timed out"), "could not reach the backlog server"),
        (Reply(403, {}), "backlog access refused"),
        (Reply(503, {}), "backlog storage unavailable"),
    ],
)
def test_another_error_is_not_blamed_on_attempts(api, person, answer, said):
    api.replies[("GET", CONDUCTOR)] = answer
    api.replies[("GET", "/backlog/status")] = Reply(200, {"mode": "effective"})
    assert launch().output == f"Error: {said}\n"
    assert ("GET", "/backlog/status") not in api.order()


def test_a_bad_name_makes_no_request(api, person):
    done = CliRunner().invoke(cli, ["launch", "--agents", "dev", "--workplace", "../x"])
    assert done.exit_code == 1 and api.calls == []


def test_control_characters_in_a_folder_stay_out_of_the_terminal(api, person):
    root = "/srv/a\x1b[2J\u202e"
    api.replies[("GET", "/backlog/workplaces/demo")] = Reply(200, {"slug": "demo", "root": root})
    done = launch()
    assert "\x1b" not in done.output and "\u202e" not in done.output
    (create,) = api.sent("POST", "/sessions")
    assert create["params"]["working_directory"] == root


# ------------------------------------------------------------------ who can be woken


def hook_sent(api):
    (create,) = api.sent("POST", "/sessions")
    return "stop_hook_workplace" in create["json"]


def test_another_provider_cannot_be_woken_yet(api, person):
    done = launch(provider="codex")
    assert done.exit_code == 0 and not hook_sent(api)
    assert "codex can't be woken by CAO yet" in done.output.partition("Proceed?")[0]
    assert "backlog_list" in done.output


@pytest.fixture
def on_runners(api, monkeypatch):
    """A server that runs its agents on cao-runners (#745), which allows only --headless."""
    monkeypatch.setattr(launch_module, "server_terminal_backend", lambda: "remote")
    monkeypatch.setattr(launch_module, "wait_for_initial_delivery", lambda *a, **k: None)
    monkeypatch.setattr(launch_module, "poll_until_done", lambda *a, **k: None)
    api.replies[("GET", f"/terminals/{NEW}/output")] = Reply(200, {"output": "done"})


def test_a_server_that_runs_agents_on_cao_runners_passes_no_hook(api, person, on_runners):
    # The hook claims work only over loopback, which an agent on a runner never is.
    done = launch("--headless", "do it")
    assert done.exit_code == 0, done.output
    assert not hook_sent(api)
    assert "cao-runners" in done.output.partition("Proceed?")[0]
    assert "backlog_list" in done.output


@pytest.mark.parametrize("path", ["ok", "stalled", "failing"])
def test_on_cao_runners_with_messages_on_the_agent_is_told_that_cao_wakes_it(
    api, person, on_runners, path
):
    # A wake message goes through the inbox, which types it on a runner as anywhere.
    wake = {"mode": "on", "message_path": path}
    api.replies[("GET", "/backlog/status")] = Reply(200, {"mode": "effective", "wake": wake})
    done = launch("--headless", "do it")
    asked = done.output.partition("Proceed?")[0]
    assert done.exit_code == 0, done.output
    assert not hook_sent(api)
    assert "cao-runners" in asked and "types a message" in asked
    assert "backlog_list" not in asked


@pytest.mark.parametrize("provider", ["codex", "claude_code"])
@pytest.mark.parametrize("path", ["off", "ok", "stalled", "failing"])
def test_with_messages_on_any_provider_is_told_that_cao_wakes_it(api, person, provider, path):
    wake = {"mode": "on", "message_path": path}
    api.replies[("GET", "/backlog/status")] = Reply(200, {"mode": "effective", "wake": wake})
    done = launch(provider=provider)
    asked = done.output.partition("Proceed?")[0]
    assert done.exit_code == 0 and hook_sent(api) is (provider == "claude_code")
    assert ("types a message" in asked) is (path != "off")
    assert ("can't be woken" in asked) is (path == "off" and provider == "codex")
    assert ("passes its Stop hook" in asked) is (provider == "claude_code")
    (status,) = api.sent("GET", "/backlog/status")
    assert status["params"] == {"workplace": "demo"}


@pytest.mark.parametrize("path", ["ok", "stalled", "failing"])
@pytest.mark.parametrize(
    ("name", "answer", "said"),
    [
        ("find_stop_hook", None, "no cao-stop-hook program"),
        ("blocked_by_policy", True, "managed Claude Code settings block this hook"),
    ],
)
def test_with_messages_on_a_missing_hook_is_still_named(
    api, person, monkeypatch, name, answer, said, path
):
    from cli_agent_orchestrator.utils import stop_hook

    monkeypatch.setattr(stop_hook, name, lambda: answer)
    wake = {"mode": "on", "message_path": path}
    api.replies[("GET", "/backlog/status")] = Reply(200, {"mode": "effective", "wake": wake})
    done = launch()
    asked = done.output.partition("Proceed?")[0]
    assert done.exit_code == 0 and not hook_sent(api)
    assert said in asked and "types a message" in asked


@pytest.mark.parametrize("wake", ["dry_run", None, "unavailable", "invalid_settings"])
def test_without_real_wakes_no_hook_is_passed(api, person, wake):
    api.replies[("GET", "/backlog/status")] = Reply(200, {"mode": "effective", "wake": wake})
    done = launch()
    assert done.exit_code == 0 and not hook_sent(api)
    assert "Real wakes are not on" in done.output.partition("Proceed?")[0]


def test_without_the_hook_program_none_is_passed(api, person, monkeypatch):
    from cli_agent_orchestrator.utils import stop_hook

    monkeypatch.setattr(stop_hook, "find_stop_hook", lambda: None)
    done = launch()
    assert done.exit_code == 0 and not hook_sent(api)
    assert "no cao-stop-hook" in done.output.partition("Proceed?")[0]


@pytest.mark.parametrize(
    ("text", "parts", "warned"),
    [
        ('{"allowManagedHooksOnly": true}', {}, True),
        ('{"disableAllHooks": true}', {}, True),
        ('{"allowManagedHooksOnly": false, "disableAllHooks": false}', {}, False),
        ("{", {}, False),
        ("[1]", {}, False),
        (None, {}, False),
        (None, {"10.json": '{"allowManagedHooksOnly": true}'}, True),
        ("{", {"10.json": "{", "20.json": '{"disableAllHooks": true}'}, True),
        # Claude Code reads the parts in order of their names, after the file. The last value counts.
        ('{"allowManagedHooksOnly": true}', {"1.json": '{"allowManagedHooksOnly": false}'}, False),
        (
            None,
            {"2.json": '{"disableAllHooks": true}', "1.json": '{"disableAllHooks": false}'},
            True,
        ),
        (
            None,
            {".1.json": '{"disableAllHooks": true}', "1.txt": '{"disableAllHooks": true}'},
            False,
        ),
    ],
)
def test_a_managed_policy_that_blocks_the_hook_is_named(
    api, person, monkeypatch, tmp_path, text, parts, warned
):
    from cli_agent_orchestrator.utils import stop_hook

    policy = tmp_path / "managed-settings.json"
    if text is not None:
        policy.write_text(text)
    for name, part in parts.items():
        (tmp_path / "managed-settings.d").mkdir(exist_ok=True)
        (tmp_path / "managed-settings.d" / name).write_text(part)
    monkeypatch.setattr(stop_hook, "MANAGED_SETTINGS", (tmp_path / "none.json", policy))
    done = launch()
    assert done.exit_code == 0 and hook_sent(api) != warned
    assert ("managed Claude Code settings block" in done.output.partition("Proceed?")[0]) == warned


def test_a_passed_hook_is_not_called_a_working_one(api, person):
    after = launch().output.partition("Proceed?")[2]
    assert "cao backlog status --workplace demo" in after and "wake.hook" in after
