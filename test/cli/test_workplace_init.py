"""`cao workplace init` (#1648): the plan, the questions, one settings write, the wait, registering.

The local API is a stub and the clock is fake. Nothing here starts a server or asks a real one.
"""

import copy
import json
import os
import pty
import select
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from requests import ConnectionError as Unreachable

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services import config_service, settings_service
from cli_agent_orchestrator.utils import api_http

BASE = {
    "tasks": {"enabled": True},
    "backlog": {
        "enabled": True,
        "attempts": {"enabled": True},
        "mcp": {"enabled": True},
        "wake": {"mode": "dry_run"},
    },
    "events": {"enabled": True},
}
READY = {"mode": "effective", "attempts": "effective", "agents": "effective", "wake": "dry_run"}
APPLY = "Apply these settings? [y/N]"
WAKES = "Also let CAO hand ready work to the conductor by itself? [y/N]"


def with_wake(mode):
    settings = copy.deepcopy(BASE)
    settings["backlog"]["wake"]["mode"] = mode
    return settings


class Reply:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class World:
    """The home, the folder, the stubbed API and the fake clock."""

    def __init__(self, tmp_path):
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.file = self.home / "settings.json"
        self.folder = tmp_path / "project"
        self.folder.mkdir()
        self.now = 0.0
        self.slept = 0
        self.statuses = [Reply(200, READY)]
        self.register = Reply(201, {"slug": "demo"})
        self.calls = []
        self.on_status = None
        self.providers = Reply(200, [])
        self.flushed = []

    def get(self, url, **kwargs):
        if url.endswith("/agents/providers"):
            if isinstance(self.providers, BaseException):
                raise self.providers
            return self.providers
        self.calls.append(("GET", url, kwargs))
        if self.on_status:
            self.on_status()
        reply = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        if isinstance(self.register, BaseException):
            raise self.register
        return self.register

    def posts(self):
        return [kwargs["json"] for method, _, kwargs in self.calls if method == "POST"]

    def sleep(self, seconds):
        assert seconds >= 0
        self.slept += 1
        self.now += seconds

    def settings(self):
        return json.loads(self.file.read_text())


@pytest.fixture
def world(tmp_path, monkeypatch):
    from cli_agent_orchestrator.cli.commands import workplace

    found = World(tmp_path)
    monkeypatch.setenv("CAO_HOME_DIR", str(found.home))
    for name in ("CAO_TERMINAL_ID", "CAO_EVENTS_ENABLED", "CAO_API_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", found.file)
    monkeypatch.setattr(workplace, "_interactive", lambda: True)
    clock = SimpleNamespace(monotonic=lambda: found.now, sleep=found.sleep)
    monkeypatch.setattr(workplace, "time", clock)
    terminal = SimpleNamespace(tcflush=lambda *args: found.flushed.append(args), TCIFLUSH=0)
    monkeypatch.setattr(workplace, "termios", terminal, raising=False)
    monkeypatch.setattr(api_http, "get", found.get)
    monkeypatch.setattr(api_http, "post", found.post)
    monkeypatch.setattr("cli_agent_orchestrator.utils.stop_hook.find_stop_hook", lambda: "/x/hook")
    monkeypatch.chdir(found.folder)
    return found


def init(*args, answer="y\nn\n", name="demo"):
    return CliRunner().invoke(cli, ["workplace", "init", name, *args], input=answer)


def tree(path):
    return sorted(str(entry.relative_to(path)) for entry in path.rglob("*"))


# ------------------------------------------------------------------ the happy path


def test_a_first_run_writes_the_settings_and_registers_the_folder(world):
    done = init()
    assert done.exit_code == 0, done.output
    assert world.settings() == BASE
    assert world.file.stat().st_mode & 0o777 == 0o600
    assert world.posts() == [{"slug": "demo", "root": str(world.folder)}]
    assert "tasks.enabled: not set -> true" in done.output
    assert 'backlog.wake.mode: not set -> "dry_run"' in done.output
    assert f"cao launch --agents code_supervisor --working-directory {world.folder}" in done.output
    assert "--workplace demo\n" in done.output
    assert (
        "For workplace demo, use `backlog_list` to find the next approved item, start it with "
        "`backlog_start`, and tell me what needs my approval." in done.output
    )
    assert "cao backlog status --workplace demo" in done.output
    assert "cao config set backlog.enabled false" in done.output
    assert "--provider claude_code" not in done.output


def test_the_plan_comes_before_the_question(world):
    done = init()
    plan, _, _ = done.output.partition(APPLY)
    for text in (str(world.file), "http://127.0.0.1:", str(world.folder), "cao launch", "events"):
        assert text in plan


@pytest.mark.parametrize("value", [False, 1, "true"])
def test_a_switch_that_is_not_true_is_turned_on(world, value):
    world.file.write_text(json.dumps(BASE | {"tasks": {"enabled": value}}))
    done = init()
    assert done.exit_code == 0 and world.settings() == BASE
    assert f"tasks.enabled: {json.dumps(value)} -> true" in done.output


def test_root_is_used_instead_of_the_current_folder(world, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "link").symlink_to(other)
    assert init("--root", str(tmp_path / "link")).exit_code == 0
    assert world.posts() == [{"slug": "demo", "root": str(other)}]


def test_a_second_run_changes_nothing_and_still_asks(world):
    world.file.write_text(json.dumps(BASE))
    before = world.file.stat()
    world.register = Reply(200, {"slug": "demo"})
    done = init()
    assert done.exit_code == 0, done.output
    assert "Register this folder? [y/N]" in done.output and APPLY not in done.output
    after = world.file.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert world.posts() == [{"slug": "demo", "root": str(world.folder)}]


def test_the_last_screen_ends_with_the_launch_and_first_fills_the_list(world):
    screen = init().output.partition("is ready.")[2]
    order = [
        "cao backlog add ",
        "cao backlog approve ",
        "Copy this",
        "For workplace demo",
        "cao launch",
    ]
    places = [screen.index(text) for text in order]
    assert places == sorted(places)


def rows(*installed):
    names = ("kiro_cli", "claude_code", "codex")
    return Reply(200, [{"name": n, "binary": n, "installed": n in installed} for n in names])


@pytest.mark.parametrize("name", ["kiro_cli", "claude_code"])
def test_the_only_installed_provider_is_filled_in(world, name):
    world.providers = rows(name)
    screen = init().output
    assert f"--workplace demo --provider {name}\n" in screen and "picks" not in screen


@pytest.mark.parametrize(
    ("providers", "found"),
    [
        (rows("claude_code", "codex"), "claude_code, codex"),
        (rows(), "none"),
        (Reply(403, {"detail": "no"}), "none"),
        (Reply(200, ValueError("not JSON")), "none"),
        (Unreachable("gone"), "none"),
    ],
)
def test_without_one_clear_provider_the_option_is_explained(world, providers, found):
    world.providers = providers
    done = init()
    assert done.exit_code == 0, done.output
    assert "--workplace demo\n" in done.output
    assert f"`--provider NAME` picks the program that runs it. Found here: {found}." in done.output


# ------------------------------------------------------------------ only a person confirms


def test_what_was_typed_early_is_dropped_before_each_question(world):
    world.statuses = [Reply(200, READY | {"wake": "on"})]
    assert init(answer="y\ny\n").exit_code == 0 and len(world.flushed) == 2


@pytest.mark.parametrize("answer", ["n\n", "\n", ""])
def test_anything_but_yes_writes_nothing(world, answer):
    done = init(answer=answer)
    assert done.exit_code != 0 or "Nothing was changed" in done.output
    assert tree(world.home) == [] and world.calls == []


@pytest.mark.parametrize("terminal", ["", "1a2b3c4d"])
def test_an_agents_terminal_is_refused(world, monkeypatch, terminal):
    monkeypatch.setenv("CAO_TERMINAL_ID", terminal)
    done = init()
    assert done.exit_code == 1 and APPLY not in done.output
    assert tree(world.home) == [] and world.calls == []


def test_a_pipe_is_refused(world, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv("CAO_HOME_DIR", str(world.home))
    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    done = init("--root", str(world.folder))
    assert done.exit_code == 1 and APPLY not in done.output
    assert tree(world.home) == []


def test_there_is_no_way_to_say_yes_in_advance(world):
    assert init("--yes").exit_code == 2
    options = [name for param in _command().params for name in param.opts]
    assert sorted(options) == ["--dry-run", "--root", "name"]


def _command():
    from cli_agent_orchestrator.cli.commands.workplace import workplace

    return workplace.commands["init"]


# ------------------------------------------------------------------ real wakes


def test_real_wakes_are_a_second_question_that_defaults_to_no(world):
    done = init(answer="y\n\n")
    assert done.exit_code == 0, done.output
    assert done.output.index(APPLY) < done.output.index(WAKES)
    assert world.settings()["backlog"]["wake"]["mode"] == "dry_run"


def test_yes_to_real_wakes(world):
    world.statuses = [Reply(200, READY | {"wake": "on"})]
    done = init(answer="y\ny\n")
    assert done.exit_code == 0, done.output
    assert world.settings() == with_wake("on")
    assert "--workplace demo --provider claude_code" in done.output
    assert "picks the program" not in done.output
    assert "claude_code must be installed and signed in" in done.output


def test_a_server_that_cannot_wake_does_not_hold_up_settings_that_were_there(world):
    world.file.write_text(json.dumps(with_wake("on")))
    world.statuses = [Reply(200, READY | {"wake": "unavailable"})]
    assert init(answer="y\n").exit_code == 0 and len(world.posts()) == 1


def test_no_to_the_settings_never_asks_about_wakes(world):
    assert WAKES not in init(answer="n\ny\n").output


def test_real_wakes_are_not_offered_without_the_hook(world, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.utils.stop_hook.find_stop_hook", lambda: None)
    done = init(answer="y\ny\n")
    assert done.exit_code == 0 and WAKES not in done.output
    assert "cao-stop-hook" in done.output
    assert world.settings() == BASE


def test_wakes_that_are_on_stay_on(world):
    world.file.write_text(json.dumps(with_wake("on")))
    world.statuses = [Reply(200, READY | {"wake": "on"})]
    done = init(answer="y\n")
    assert done.exit_code == 0 and WAKES not in done.output
    assert "They are on already" in done.output
    assert world.settings() == with_wake("on")
    assert "--provider claude_code" in done.output


def test_wakes_that_are_off_become_a_dry_run(world):
    world.file.write_text(json.dumps(with_wake("off")))
    assert init().exit_code == 0
    assert world.settings() == BASE


@pytest.mark.parametrize(
    "wake", [{"mode": "bogus"}, {"mode": "dry_run", "max_items": 99}, {"max_items": 99}]
)
def test_a_bad_wake_value_is_reported_and_left_alone(world, wake):
    settings = copy.deepcopy(BASE) | {"tasks": {}}
    settings["backlog"]["wake"] = wake
    world.file.write_text(json.dumps(settings))
    world.statuses = [Reply(200, READY | {"wake": "invalid_settings"})]
    done = init()
    assert done.exit_code == 0, done.output
    assert "backlog.wake has an invalid value" in done.output
    assert WAKES not in done.output
    assert world.settings()["backlog"]["wake"] == wake
    assert len(world.posts()) == 1


# ------------------------------------------------------------------ the journal


@pytest.mark.parametrize(
    ("value", "off"),
    # The last two aren't an "off" for the event store either: it reads them as not set.
    [(False, True), ("false", True), ("False", True), ("0", True), (True, False), ("1", False)]
    + [(None, False), (0, False)],
)
def test_a_journal_value_in_the_file_is_kept(world, value, off):
    world.file.write_text(json.dumps({"events": {"enabled": value, "retention_days": 3}}))
    assert settings_service.get_event_settings()["enabled"] is not off
    done = init()
    assert done.exit_code == 0, done.output
    assert world.settings()["events"] == {"enabled": value, "retention_days": 3}
    assert ("The event journal stays off" in done.output) == off


@pytest.mark.parametrize("value", ["false", "0", "FALSE"])
def test_a_journal_switched_off_by_the_environment_is_kept(world, monkeypatch, value):
    monkeypatch.setenv("CAO_EVENTS_ENABLED", value)
    done = init()
    assert done.exit_code == 0 and "events" not in world.settings()
    assert "CAO_EVENTS_ENABLED" in done.output and "history still works" in done.output
    assert len(world.posts()) == 1


# ------------------------------------------------------------------ the settings file


def test_other_settings_survive_also_when_someone_writes_in_between(world):
    world.file.write_text(json.dumps({"terminal": {"backend": "tmux"}, "tasks": {"x": 1}}))
    real = config_service.locked_atomic_rewrite

    def racing(target, compute, **kwargs):
        settings = json.loads(target.read_text())
        target.write_text(json.dumps(settings | {"server": {"max_terminals": 7}}))
        real(target, compute, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config_service, "locked_atomic_rewrite", racing)
        assert init().exit_code == 0
    expected = copy.deepcopy(BASE)
    expected["tasks"]["x"] = 1
    assert world.settings() == expected | {
        "terminal": {"backend": "tmux"},
        "server": {"max_terminals": 7},
    }


@pytest.mark.parametrize("value", [False, 1])
def test_a_plan_that_went_stale_is_refused(world, monkeypatch, value):
    # `false` where the plan saw nothing, and 1, which Python calls equal to true.
    if value == 1:
        world.file.write_text(json.dumps({"backlog": {"enabled": True}}))
    real = config_service.locked_atomic_rewrite
    other = json.dumps({"backlog": {"enabled": value}})

    def racing(target, compute, **kwargs):
        target.write_text(other)
        real(target, compute, **kwargs)

    monkeypatch.setattr(config_service, "locked_atomic_rewrite", racing)
    done = init()
    assert done.exit_code == 1 and "changed" in done.output
    assert world.file.read_text() == other and world.calls == []


def test_a_plan_without_changes_that_went_stale_is_refused(world, monkeypatch):
    world.file.write_text(json.dumps(BASE))
    real = config_service.apply_plan

    def racing(before, changes):
        world.file.write_text(json.dumps(with_wake("on")))
        real(before, changes)

    monkeypatch.setattr(config_service, "apply_plan", racing)
    done = init()
    assert done.exit_code == 1 and "changed after the plan" in done.output
    assert world.settings() == with_wake("on") and world.calls == []


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        "null",
        "",
        "\ufeff{}",
        '{"tasks": true}',
        '{"backlog": null}',
        '{"backlog": {"attempts": 1}}',
        '{"backlog": {"mcp": []}}',
        '{"backlog": {"wake": "dry_run"}}',
        '{"events": "off"}',
        "[" * 100_000,
        b"\xff{}",
    ],
)
def test_a_broken_settings_file_is_refused_and_left_alone(world, text):
    data = text if isinstance(text, bytes) else text.encode()
    world.file.write_bytes(data)
    done = init()
    assert done.exit_code == 1 and APPLY not in done.output
    assert "Traceback" not in done.output and "Error: " in done.output
    assert world.file.read_bytes() == data and world.calls == []
    assert init("--dry-run").exit_code == 1


@pytest.mark.parametrize("kind", ["link", "dangling", "directory", "fifo"])
def test_only_a_plain_settings_file_is_accepted(world, tmp_path, kind):
    target = tmp_path / "elsewhere.json"
    if kind == "link":
        target.write_text("{}")
    if kind in ("link", "dangling"):
        world.file.symlink_to(target)
    elif kind == "directory":
        world.file.mkdir()
    else:
        os.mkfifo(world.file)
    done = init()
    assert done.exit_code == 1 and APPLY not in done.output
    assert world.file.is_symlink() == (kind in ("link", "dangling"))
    assert target.exists() == (kind == "link") and world.calls == []
    assert "is a link or not a plain file" in done.output


def test_a_link_that_appears_after_the_plan_is_refused(world, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    real = config_service.locked_atomic_rewrite

    def racing(path, compute, **kwargs):
        path.symlink_to(target)
        real(path, compute, **kwargs)

    monkeypatch.setattr(config_service, "locked_atomic_rewrite", racing)
    assert init().exit_code == 1
    assert world.file.is_symlink() and target.read_text() == "{}" and world.calls == []


@pytest.mark.parametrize(
    "backlog",
    [{"attempts": {"external_ttl_seconds": 1}}, {"attempts": {}, "max_heavy": "2"}],
)
def test_attempt_settings_that_can_never_work_are_refused_before_the_question(world, backlog):
    text = json.dumps({"backlog": backlog})
    world.file.write_text(text)
    done = init()
    assert done.exit_code == 1 and APPLY not in done.output
    assert world.file.read_text() == text


def test_a_settings_write_that_fails_is_reported(world, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config_service, "locked_atomic_rewrite", full)
    done = init()
    assert done.exit_code == 1 and "No space left" in done.output
    assert "Traceback" not in done.output and world.calls == []


# ------------------------------------------------------------------ the folder, name and address


@pytest.mark.parametrize("name", ["", "Demo", "a_b", "a b", "x" * 65, "demo\n", "é"])
def test_a_name_outside_the_slug_rule_is_refused(world, name):
    done = init(name=name)
    assert done.exit_code == 1 and APPLY not in done.output


def test_the_name_rule_is_the_servers():
    from pydantic import ValidationError

    from cli_agent_orchestrator.cli.commands.workplace import NAME
    from cli_agent_orchestrator.services.backlog.models import SLUG_ADAPTER

    for name in ("a", "-", "a-1", "x" * 64, "x" * 65, "", "A", "a_b", "a\n", "é", "٣"):
        try:
            accepted = SLUG_ADAPTER.validate_python(name) == name
        except ValidationError:
            accepted = False
        assert bool(NAME.fullmatch(name)) == accepted, repr(name)


@pytest.mark.parametrize("root", ["", "missing", "file"])
def test_a_folder_that_is_not_there_is_refused(world, root):
    (world.folder / "file").write_text("x")
    done = init("--root", root)
    assert done.exit_code == 1 and APPLY not in done.output and tree(world.home) == []


@pytest.mark.parametrize("where", ["/", "home", "above"])
def test_a_folder_that_holds_your_home_gets_a_warning(world, monkeypatch, tmp_path, where):
    home = tmp_path / "people" / "me"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    root = {"/": "/", "home": str(home), "above": str(home.parent)}[where]
    assert "WARNING" in init("--root", root, "--dry-run").output
    assert "WARNING" not in init("--root", str(world.folder), "--dry-run").output


@pytest.mark.parametrize("host", ["192.0.2.7", "", "0.0.0.0", "example.test"])
def test_a_server_that_is_not_on_this_machine_is_refused(world, monkeypatch, host):
    monkeypatch.setenv("CAO_API_HOST", host)
    done = init()
    assert done.exit_code == 1 and "CAO_API_HOST" in done.output
    assert APPLY not in done.output and tree(world.home) == []


def test_a_bad_port_is_refused(world, monkeypatch):
    monkeypatch.setenv("CAO_API_PORT", "x\x1b[2J")
    done = init()
    assert done.exit_code == 1 and "CAO_API_PORT" in done.output and "\x1b" not in done.output


@pytest.mark.parametrize("invisible", ["", "\x1b[2J\n\u202e"])
def test_odd_characters_break_neither_a_command_nor_the_terminal(world, tmp_path, invisible):
    folder = tmp_path / f"a b'; touch pwned; '{invisible}$(id)"
    folder.mkdir()
    done = init("--root", str(folder))
    assert done.exit_code == 0, done.output
    assert "\x1b" not in done.output and "\u202e" not in done.output
    (line,) = [
        entry for entry in done.output.splitlines() if entry.strip().startswith("cao launch")
    ][-1:]
    shown = subprocess.run(
        ["bash", "-c", line.replace("cao launch", "printf '%s\\0'")],
        capture_output=True,
        cwd=tmp_path,
        check=True,
    ).stdout.split(b"\0")
    assert os.fsencode(str(folder)) in shown and not (tmp_path / "pwned").exists()
    assert world.posts() == [{"slug": "demo", "root": str(folder)}]


def test_a_folder_name_that_is_not_text_is_refused(world, tmp_path):
    os.mkdir(os.fsencode(tmp_path) + b"/bad\xff")
    done = init("--root", os.fsdecode(os.fsencode(tmp_path) + b"/bad\xff"))
    assert done.exit_code == 1 and APPLY not in done.output


# ------------------------------------------------------------------ waiting for the server


def test_it_waits_until_every_mode_is_effective(world):
    stale = [
        Unreachable("down"),
        Reply(404, {}),
        Reply(200, {"mode": "diagnostic"}),
        Reply(200, READY | {"mode": "other"}),
        Reply(200, {k: v for k, v in READY.items() if k != "attempts"}),
        Reply(200, {k: v for k, v in READY.items() if k != "agents"}),
        Reply(200, {k: v for k, v in READY.items() if k != "wake"}),
        Reply(200, READY | {"wake": "on"}),
        Reply(200, ValueError("not JSON")),
        Reply(200, []),
        Reply(503, READY),
        Reply(302, READY),
    ]
    world.statuses = [*stale, Reply(200, READY)]
    done = init()
    assert done.exit_code == 0, done.output
    assert world.slept == len(stale) and len(world.posts()) == 1
    assert done.output.count("In a second terminal") == 1
    assert done.output.count("Restart it") == 1


def test_a_server_that_is_missing_is_never_started(world, monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("init started a process")

    monkeypatch.setattr(subprocess, "Popen", never)
    monkeypatch.setattr(os, "system", never)
    world.statuses = [Unreachable("down")]
    done = init()
    assert done.exit_code == 1 and not isinstance(done.exception, AssertionError)
    assert 170 <= world.now <= 180 and world.posts() == []
    assert "settings are saved" in done.output
    assert f"cao workplace init demo --root {world.folder}" in done.output
    for _, _, kwargs in world.calls:
        assert 0 < sum(kwargs["timeout"]) <= 180 and kwargs["allow_redirects"] is False


def test_the_wait_includes_the_time_of_the_requests(world):
    world.statuses = [Unreachable("slow")]
    world.on_status = lambda: world.sleep(sum(world.calls[-1][2]["timeout"]))
    assert init().exit_code == 1
    assert world.now <= 180.001


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_ends_the_wait_at_once(world, status):
    world.statuses = [Reply(status, {})]
    done = init()
    assert done.exit_code == 1 and world.slept == 0 and world.posts() == []
    assert "settings are saved" in done.output


def test_a_missing_credential_ends_the_wait_and_only_its_name_is_shown(world, monkeypatch):
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "canary-" + "value")
    world.statuses = [api_http.AuthNotConfiguredError(api_http.NO_TOKEN_MESSAGE)]
    done = init()
    assert done.exit_code == 1 and world.slept == 0
    assert "CAO_AUTH_LOCAL_TOKEN" in done.output and "canary" not in done.output


def test_a_server_with_an_identity_provider_ends_the_wait(world):
    world.statuses = [Reply(200, {"mode": "effective", "attempts": "read_only"})]
    done = init()
    assert done.exit_code == 1 and world.slept == 0 and "identity provider" in done.output


def test_ctrl_c_while_waiting_says_how_to_go_on(world):
    world.statuses = [KeyboardInterrupt()]
    done = init()
    assert done.exit_code == 1 and "settings are saved" in done.output
    assert f"cao workplace init demo --root {world.folder}" in done.output
    assert world.settings() == BASE and world.posts() == []


def test_the_start_command_keeps_the_home_and_the_address(world, monkeypatch):
    world.statuses = [Unreachable("down"), Reply(200, READY)]
    monkeypatch.setenv("CAO_API_PORT", "4567")
    done = init()
    assert f"CAO_HOME_DIR={world.home} CAO_API_PORT=4567 cao-server" in done.output


# ------------------------------------------------------------------ registering


def test_a_folder_that_was_replaced_is_not_registered(world):
    def replace():
        world.folder.rename(world.folder.with_name("moved"))
        world.folder.mkdir()
        world.on_status = None

    world.on_status = replace
    done = init("--root", str(world.folder))
    assert done.exit_code == 1 and world.posts() == []
    assert "settings are saved" in done.output


def test_settings_changed_while_waiting_stop_the_registration(world):
    world.on_status = lambda: world.file.write_text(json.dumps(with_wake("on")))
    done = init()
    assert done.exit_code == 1 and world.posts() == []


def test_a_name_that_belongs_to_another_folder(world):
    world.register = Reply(409, {})
    done = init()
    assert done.exit_code == 1 and "another folder" in done.output
    assert "settings are saved" in done.output and "Start the conductor" not in done.output


@pytest.mark.parametrize("register", [Unreachable("lost"), Reply(422, {}), Reply(503, {})])
def test_a_registration_without_an_answer_can_be_repeated(world, register):
    world.register = register
    done = init()
    assert done.exit_code == 1 and "To finish, run" in done.output
    world.register = Reply(200, {"slug": "demo"})
    assert init().exit_code == 0


# ------------------------------------------------------------------ real processes


def environment(home, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAO_")}
    return env | {"HOME": str(home), "CAO_API_PORT": "1"} | extra


def program(*args):
    code = "from cli_agent_orchestrator.cli.main import cli; cli(prog_name='cao')"
    return [sys.executable, "-c", code, *args]


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["workplace", "--help"], 0),
        (["workplace", "init", "--help"], 0),
        (["workplace", "init", "demo", "--dry-run"], 0),
        (["workplace", "init", "demo"], 1),
        (["workplace", "init", "Bad Name", "--dry-run"], 1),
    ],
)
def test_without_a_home_nothing_is_created(tmp_path, args, code):
    home, folder = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    folder.mkdir()
    done = subprocess.run(
        program(*args),
        env=environment(home),
        cwd=folder,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == code, done.stdout + done.stderr
    assert tree(home) == [] and tree(folder) == []


# Python prints the question and then starts to read. A Ctrl-C between the two is only noted until the
# read returns, so Enter follows it. The code tells them apart: 1 is Ctrl-C or Ctrl-D, 0 is "no".
@pytest.mark.parametrize(
    ("answer", "code"), [(b"n\n", 0), (b"\n", 0), (b"\x03\n", 1), (b"\x04", 1)]
)
def test_a_person_who_declines_at_a_real_terminal_leaves_no_trace(tmp_path, answer, code):
    home, folder = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    folder.mkdir()
    master, slave = pty.openpty()
    process = subprocess.Popen(
        program("workplace", "init", "demo"),
        env=environment(home),
        cwd=folder,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        preexec_fn=_own_terminal,
    )
    os.close(slave)
    try:
        seen = read_until(master, b"[y/N]")
        os.write(master, answer)
        assert process.wait(30) == code
    finally:
        process.kill()
        process.wait(30)
        os.close(master)
    assert b"Apply these settings?" in seen
    assert tree(home) == [] and tree(folder) == []


def test_answers_typed_before_the_questions_do_not_count(tmp_path):
    home, folder = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    folder.mkdir()
    master, slave = pty.openpty()
    os.write(master, b"y\ny\n")
    process = subprocess.Popen(
        program("workplace", "init", "demo"),
        env=environment(home),
        cwd=folder,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        preexec_fn=_own_terminal,
    )
    os.close(slave)
    settings = home / ".aws" / "cli-agent-orchestrator" / "settings.json"
    try:
        read_until(master, b"[y/N]")
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(1)
        assert tree(home) == []
        os.write(master, b"y\ny\n")  # The second line comes before its question.
        read_until(master, b"by itself? [y/N]")
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(1)
        assert not settings.exists()
        os.write(master, b"n\n")
        read_until(master, b"In a second terminal")
        assert json.loads(settings.read_text())["backlog"]["wake"] == {"mode": "dry_run"}
    finally:
        process.kill()
        process.wait(30)
        os.close(master)


def _own_terminal():
    import fcntl
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def read_until(master, text, seconds=60):
    seen, deadline = b"", time.monotonic() + seconds
    while text not in seen:
        ready, _, _ = select.select([master], [], [], max(deadline - time.monotonic(), 0))
        assert ready, seen.decode(errors="replace")
        seen += os.read(master, 65536)
    return seen


def test_two_writers_at_once_both_keep_their_change(world):
    world.file.write_text("{}")
    barrier = threading.Barrier(2)

    def other():
        barrier.wait()
        for number in range(20):
            config_service._set_value(f"logging.k{number}", number)

    thread = threading.Thread(target=other)
    thread.start()
    from cli_agent_orchestrator.utils.workplace_plan import build_plan

    plan = build_plan({}, "")
    barrier.wait()
    config_service.apply_plan(plan.before, plan.changes)
    thread.join()
    expected = {f"k{number}": number for number in range(20)}
    assert world.settings() == copy.deepcopy(BASE) | {"logging": expected}


def test_the_command_name_is_one_constant():
    from cli_agent_orchestrator.cli.commands import workplace

    assert workplace.COMMAND == "cao workplace init"
    source = Path(workplace.__file__).parent
    for name in ("workplace.py", "launch.py"):
        text = (source / name).read_text()
        assert text.count("cao workplace init") == (1 if name == "workplace.py" else 0), name
