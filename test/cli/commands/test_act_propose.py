"""``cao act propose``, ``status`` and ``reject``, end to end: real temporary repositories, a real
database and a fake ``gh``. Nothing here uses the network.
"""

import fcntl
import json
import os
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from test.cli.commands.test_act import OTHER_SECRET, SECRET, FakeGh, Repo
from test.cli.commands.test_act import gh as gh  # noqa: F401 - a fixture
from test.cli.commands.test_act import repo as repo  # noqa: F401 - a fixture

import pytest
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import create_engine

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import event_store, secret_gate
from cli_agent_orchestrator.services.actions import git_facts, programs
from cli_agent_orchestrator.services.actions import rules as action_rules
from cli_agent_orchestrator.services.actions import snapshot, store
from cli_agent_orchestrator.services.actions.text import quoted
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

BODY = "Because it was slow.\n"


class Act:
    """Runs the commands, and reads what they left in CAO's home."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path, self.home = tmp_path, tmp_path / "cao"

    def run(self, *args: str, exit_code: int = 0) -> str:
        result = CliRunner().invoke(cli, ["act", *args])
        assert result.exit_code == exit_code, result.output
        return result.output

    def arguments(self, title: str = "Fix the login", body: str | None = BODY) -> list[str]:
        (self.tmp_path / "title").write_bytes(title.encode())
        args = ["propose", "open_pr", "--workplace", "shop", "--repo", "acme/shop"]
        args += ["--base", "main", "--branch", "fix/login"]
        args += ["--title-file", str(self.tmp_path / "title")]
        if body is not None:
            (self.tmp_path / "body").write_bytes(body.encode())
            args += ["--body-file", str(self.tmp_path / "body")]
        return args

    def propose(self, *extra: str, exit_code: int = 0, **texts) -> dict:
        output = self.run(*self.arguments(**texts), "--json", *extra, exit_code=exit_code)
        answer = json.loads(output)
        assert (answer["action"] is not None) == (exit_code == 0)
        return answer

    def new(self, **texts) -> str:
        return self.propose(**texts)["action"]["id"]

    def make_database(self) -> None:
        assert store.prepare(make=True)

    @property
    def folders(self) -> list[str]:
        parent = self.home / "act" / "shop" / "actions"
        return sorted(path.name for path in parent.iterdir()) if parent.exists() else []

    def rows(self) -> list[dict]:
        if not store.prepare():
            return []
        with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
            connection.row_factory = sqlite3.Row
            found = connection.execute("SELECT * FROM act_actions ORDER BY created_at, id")
            return [dict(row) for row in found]

    def events(self) -> list[dict]:
        found = event_store.read(kinds=["act.*"])["events"]
        return [{"event": event["kind"], **event["payload"]} for event in found]


@pytest.fixture
def act(repo: Repo, gh: FakeGh, tmp_path, monkeypatch) -> Act:  # noqa: F811
    """GitHub has ``main`` as the clone knows it, and no branch ``fix/login``."""
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "cao.db")
    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "cao.db")
    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    gh.says(repo.oid("main"))
    return Act(tmp_path)


def codes(answer: dict) -> set[str]:
    return {reason["code"] for reason in answer["reasons"]}


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- What is saved ----------------------------------------------------------------------------


def test_a_proposal_is_saved_exactly_and_nothing_is_sent(act, repo, gh, tmp_path):
    remote = Repo(tmp_path / "remote.git", repo.home)
    before = (repo.git("for-each-ref"), remote.git("for-each-ref"), repo.git("count-objects", "-v"))
    title, body = "Fix ünïcode \\n \x1b[31mred", "one\r\n\ttwo\\n\u202e three"
    old = os.umask(0)  # The folder is private whatever the user's umask is.
    try:
        answer = act.propose(title=title, body=body)
    finally:
        os.umask(old)
    [row] = act.rows()
    assert (row["title"], row["body"]) == (title, body)
    assert (row["head_oid"], row["base_oid"]) == (repo.oid("fix/login"), repo.oid("main"))
    assert (row["repo"], row["repo_id"], row["kind"]) == ("acme/shop", "R_shop", "open_pr")
    assert (row["base_ref"], row["destination_ref"]) == ("main", "fix/login")
    assert (row["state"], row["outcome"], row["launch_id"]) == ("asked", None, None)
    assert answer["mode"] == "proposal" and answer["decision"]["answer"] == "ask"
    expires = row["created_at"] + 3 * 24 * 60 * 60
    assert answer["action"] == {
        "id": row["id"],
        "state": "asked",
        "expires_at": expires,
        "new_base": None,
    }
    assert act.folders == [row["id"]]
    assert mode(act.home / "act" / "shop" / "actions" / row["id"]) == 0o700
    assert mode(act.home / "act" / "shop" / "actions") == 0o700
    assert mode(constants.DATABASE_FILE) == 0o600
    after = (repo.git("for-each-ref"), remote.git("for-each-ref"), repo.git("count-objects", "-v"))
    assert after == before
    [call] = gh.calls
    assert call.startswith("api\0graphql\0") and "mutation" not in call
    assert title not in call and row["head_oid"] not in call


def test_the_answer_makes_sense_by_itself(act):
    output = act.run(*act.arguments())
    action_id = act.rows()[0]["id"]
    until = f"Saved as {action_id} · waits for a person until "
    assert until in output and "nothing was sent" in output
    assert f"cao act status {action_id}" in output
    assert "approve" not in output


def test_an_event_has_ids_and_states_only(act):
    action_id = act.new()
    act.run("reject", action_id, "--reason", "Too big")
    same = {"action_id": action_id, "kind": "open_pr"}
    assert act.events() == [
        {"event": "act.asked", **same, "state": "asked"},
        {"event": "act.ended", **same, "state": "ended", "outcome": "rejected"},
    ]


def test_without_events_the_proposal_is_saved_too(act):
    ConfigService.set("events.enabled", False)
    act.run("reject", act.new())
    ConfigService.set("events.enabled", True)
    assert act.events() == [] and act.rows()[0]["outcome"] == "rejected"


def test_a_rule_that_allows_makes_no_difference(act):
    path = action_rules.workplace_folder("shop") / "rules.json"
    path.parent.mkdir(parents=True)
    rule = {"allow": "open_pr", "repo": "acme/shop"}
    path.write_text(json.dumps({"version": 1, "rules": [rule]}))
    assert action_rules.confirm_rules("shop", lambda shown: True)
    assert act.propose()["decision"]["answer"] == "allow"
    assert act.rows()[0]["state"] == "asked" and act.folders == [act.rows()[0]["id"]]


def test_the_launch_that_asks_is_kept(act, monkeypatch):
    launch = database.create_launch_record(
        "ab12cd34", "cao-x", "claude_code", "developer", None, None, None
    )
    monkeypatch.setenv("CAO_TERMINAL_ID", "ab12cd34")
    action_id = act.new()
    assert act.rows()[0]["launch_id"] == launch
    assert f"Asked by: launch {launch}, " in act.run("status", action_id)
    monkeypatch.setenv("CAO_TERMINAL_ID", "00000000")
    assert "Asked by: not known, " in act.run("status", act.new(title="Another"))


# --- The same proposal again ------------------------------------------------------------------


def test_the_same_proposal_gives_back_the_first_one(act, repo, gh):
    first = act.new()
    repo.git("switch", "-q", "main")
    gh.says(repo.commit("main moves", {"other.txt": "x\n"}))
    repo.git("switch", "-q", "fix/login")
    assert act.new() == first
    assert f"The same proposal is waiting already: {first}" in act.run(*act.arguments())
    assert act.folders == [first] and len(act.rows()) == 1 and len(act.events()) == 1


@pytest.mark.parametrize("change", ["title", "body", "no body", "commit", "ended"])
def test_anything_else_is_a_new_proposal(act, repo, change):
    first = act.new(body="")
    texts = {
        "title": {"title": "Fix the login."},
        "body": {"body": "\n"},
        "no body": {"body": None},
    }
    if change == "commit":
        repo.commit("one more", {"app.py": "one\n2\n3\n"})
    if change == "ended":
        act.run("reject", first)
    assert act.new(**{"body": "", **texts.get(change, {})}) != first
    assert len(act.rows()) == 2


def test_the_same_proposal_from_two_at_once_is_saved_once(act):
    arguments = [*act.arguments(), "--json"]
    program = (
        "import sys, time; from pathlib import Path\n"
        "from cli_agent_orchestrator.services.actions import store\n"
        "real, here = store.save, Path(sys.argv.pop(1))\n"
        "def save(action):\n"
        "    (here / action.id).touch()\n"
        "    while len(list(here.iterdir())) < 2: time.sleep(0.01)\n"
        "    return real(action)\n"
        "store.save = save\n"
        "from cli_agent_orchestrator.cli.main import cli\n"
        "cli(['act', *sys.argv[1:]])\n"
    )
    meeting = act.tmp_path / "meeting"
    meeting.mkdir()
    # Make the database first: two processes that both create it can fail, whatever they do then.
    create = "from cli_agent_orchestrator.clients.database import init_db; init_db()"
    subprocess.run([sys.executable, "-c", create], env=own_home(act), check=True, timeout=60)
    running = [
        subprocess.Popen(
            [sys.executable, "-c", program, str(meeting), *arguments],
            env=own_home(act),
            stdout=subprocess.PIPE,
        )
        for _ in range(2)
    ]
    try:
        printed = [process.communicate(timeout=60)[0] for process in running]
    finally:
        for process in running:
            process.kill()
    ids = {json.loads(output)["action"]["id"] for output in printed}
    assert len(ids) == 1
    folders = act.tmp_path / "own" / "act" / "shop" / "actions"
    assert {path.name for path in folders.iterdir()} == ids


def test_a_save_looks_and_writes_in_one_step(act, monkeypatch):
    real, tries = store._find, []

    def find(connection, where, *values, **options):
        if where.startswith("state = 'asked' AND"):
            # Another process can't save anything between the look and the write.
            with closing_transaction(sqlite3.connect(constants.DATABASE_FILE, timeout=0)) as other:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    other.execute("BEGIN IMMEDIATE")
            tries.append(where)
        return real(connection, where, *values, **options)

    def save(action):
        monkeypatch.setattr(store, "_find", find)
        return save_it(action)

    save_it = store.save
    monkeypatch.setattr(store, "save", save)
    act.new()
    assert len(tries) == 2


def own_home(act: Act) -> dict[str, str]:
    """The environment of a separate process, with a CAO home of its own."""
    home = act.tmp_path / "own"
    if not home.exists():
        home.mkdir()
        (home / "settings.json").write_text(json.dumps({"act": {"enabled": True}}))
    return {**os.environ, "CAO_HOME_DIR": str(home)}


# --- What is not saved ------------------------------------------------------------------------


def assert_nothing_is_left(act: Act) -> None:
    assert act.rows() == [] and act.folders == [] and act.events() == []


@pytest.mark.parametrize(
    "cause, code",
    [
        ("secret in the text", "secret_found"),
        ("secret in a commit", "secret_found"),
        ("branch exists", "destination_exists"),
        ("open pull request", "pull_request_exists"),
        ("no commits", "nothing_to_send"),
    ],
)
def test_a_refused_proposal_leaves_nothing(act, repo, gh, cause, code):
    main, texts = repo.oid("main"), {}
    if cause == "secret in the text":
        texts = {"body": f"key {SECRET}\n"}
    elif cause == "secret in a commit":
        repo.commit("key", {"key.txt": f"{SECRET}\n"})
        repo.commit("no key", {"key.txt": None})
    elif cause == "branch exists":
        gh.says(main, destination=main)
    elif cause == "open pull request":
        gh.says(main, pulls=(False,))
    else:
        repo.git("switch", "-q", "main")
    answer = act.propose(exit_code=1, **texts)
    assert code in answer["decision"]["reasons"]
    assert_nothing_is_left(act)
    assert "Nothing was saved" in act.run(*act.arguments(**texts), exit_code=1)


def test_a_base_that_is_not_here_names_the_command_that_fetches_it(act, gh):
    gh.says("1" * 40)
    answer = act.propose(exit_code=3)
    [reason] = [reason for reason in answer["reasons"] if reason["code"] == "base_not_local"]
    command = "git fetch https://github.com/acme/shop.git refs/heads/main"
    assert reason["detail"].endswith(f"Run this, then propose again: {command}")
    assert command in act.run(*act.arguments(), exit_code=3)
    assert_nothing_is_left(act)


@pytest.mark.parametrize("cause", ["gh fails", "no gh", "shallow", "no repository", "no commit"])
def test_an_unknown_fact_leaves_nothing(act, repo, gh, tmp_path, monkeypatch, cause):
    extra = []
    if cause == "gh fails":
        gh.exit_file.write_text("1")
        code = "github_read_failed"
    elif cause == "no gh":
        only_git = tmp_path / "only-git"
        only_git.mkdir()
        (only_git / "git").symlink_to(shutil.which("git"))
        monkeypatch.setenv("PATH", str(only_git))
        code = "github_unavailable"
    elif cause == "shallow":
        shallow = tmp_path / "shallow"
        repo.commit("second", {"app.py": "x\n"})
        repo.git("clone", "-q", "--depth", "1", f"file://{repo.path}", str(shallow))
        monkeypatch.chdir(shallow)
        gh.says(repo.oid("fix/login"))
        code = "history_shallow"
    elif cause == "no repository":
        monkeypatch.chdir(tmp_path)
        code = "repository_unreadable"
    else:
        extra, code = ["--head", "nowhere"], "revision_not_found"
    if cause == "no repository":
        # Without a repository the head can't be looked up; either name of the cause is true.
        assert codes(act.propose(*extra, exit_code=3)) <= {code, "revision_not_found"}
    else:
        assert code in codes(act.propose(*extra, exit_code=3))
    assert_nothing_is_left(act)


@pytest.mark.parametrize("found", [None, "", 7])
def test_a_reply_without_the_id_of_the_repository_is_not_enough(act, gh, found):
    reply = json.loads(gh.reply_file.read_text())
    reply["data"]["repository"]["id"] = found
    gh.reply_file.write_text(json.dumps(reply))
    assert "github_reply_invalid" in codes(act.propose(exit_code=3))
    assert_nothing_is_left(act)


def test_a_git_that_is_too_slow_saves_nothing(act, monkeypatch):
    monkeypatch.setattr(git_facts, "GIT_TIMEOUT_SECONDS", 0.0)
    output = act.run(*act.arguments(), exit_code=1)
    assert "nothing was saved: git did not check the branch name" in output
    assert act.folders == []


def test_a_name_like_a_secret_is_not_sent_to_github(act, repo, gh):
    arguments = act.arguments()
    arguments[arguments.index("fix/login")] = f"fix/{OTHER_SECRET}"
    output = act.run(*arguments, exit_code=3)
    assert gh.calls == [] and OTHER_SECRET not in output
    assert_nothing_is_left(act)


@pytest.mark.parametrize(
    "texts, said",
    [
        ({"title": "Fix it\n"}, "without a newline"),
        ({"title": " Fix it"}, "one line without spaces around it"),
        ({"title": ""}, "one line"),
        ({"title": "Fix\u2028it"}, "one line"),
        ({"title": "x" * 257}, "257 characters"),
        ({"body": "x" * 65537}, "65537 characters"),
        ({"title": "Fix\0it"}, "NUL"),
        ({"body": "a\0b"}, "NUL"),
    ],
)
def test_a_text_that_github_would_not_take_is_wrong_use(act, gh, texts, said):
    assert said in act.run(*act.arguments(**texts), exit_code=2)
    assert gh.calls == [] and act.folders == []


def test_the_longest_texts_are_saved(act):
    act.new(title="x" * 256, body="é" * 65536)
    assert len(act.rows()[0]["body"]) == 65536


def test_only_open_pr_and_only_when_switched_on(act, gh):
    arguments = act.arguments()
    arguments[1] = "push_branch"
    assert "KIND can be open_pr" in act.run(*arguments, exit_code=2)
    ConfigService.set("act.enabled", False)
    for args in (act.arguments(), ["status"], ["reject", "12345678"]):
        assert "act.enabled true" in act.run(*args, exit_code=2)
    assert gh.calls == [] and act.folders == [] and not constants.DATABASE_FILE.exists()


# --- A failure in the middle ------------------------------------------------------------------


def test_a_locked_database_saves_nothing(act, monkeypatch):
    act.make_database()
    monkeypatch.setattr(store, "_BUSY_SECONDS", 0.05)
    real = store.save

    def save(action):
        # Another process writes at the moment of the save.
        with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as other:
            other.execute("BEGIN IMMEDIATE")
            return real(action)

    monkeypatch.setattr(store, "save", save)
    output = act.run(*act.arguments(), exit_code=1)
    assert "nothing was saved: database is locked" in output
    assert_nothing_is_left(act)


def test_a_full_disk_saves_nothing(act, monkeypatch):
    act.make_database()
    real = sqlite3.connect

    def full(*args, **kwargs):
        connection = real(*args, **kwargs)
        pages = connection.execute("PRAGMA page_count").fetchone()[0]
        connection.execute(f"PRAGMA max_page_count = {pages}")
        return connection

    monkeypatch.setattr(store.sqlite3, "connect", full)
    output = act.run(*act.arguments(body="x" * 60_000), exit_code=1)
    monkeypatch.setattr(store.sqlite3, "connect", real)
    assert "nothing was saved: database or disk is full" in output
    assert_nothing_is_left(act)


@pytest.mark.parametrize("method", ["mkdir", "write_bytes"])
def test_a_folder_that_can_not_be_written_saves_nothing(act, monkeypatch, method):
    act.make_database()
    real = getattr(Path, method)

    def full(path, *args, **kwargs):
        if path.name in ("pack", "alternates"):
            raise OSError(28, "No space left on device")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, full)
    output = act.run(*act.arguments(), exit_code=1)
    assert "nothing was saved: No space left on device" in output
    assert_nothing_is_left(act)


def test_commits_that_can_not_be_copied_save_nothing(act, monkeypatch):
    real = git_facts.LocalRepository.copy_outgoing

    def copy(repository, head, base):
        [pack] = act.home.glob("act/shop/actions/*/.git/objects/pack")
        pack.rmdir()
        pack.write_text("in the way")
        real(repository, head, base)

    monkeypatch.setattr(git_facts.LocalRepository, "copy_outgoing", copy)
    assert "git_failed" in codes(act.propose(exit_code=3))
    assert_nothing_is_left(act)


def test_a_failed_event_takes_the_proposal_back(act, monkeypatch):
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(event_store, "append_transactional", fail)
        assert "disk I/O error" in act.run(*act.arguments(), exit_code=1)
    assert_nothing_is_left(act)
    action_id = act.new()
    monkeypatch.setattr(event_store, "append_transactional", fail)
    act.run("reject", action_id, exit_code=1)
    assert act.rows()[0]["title"] == "Fix the login" and act.folders == [action_id]


def test_a_killed_proposal_is_cleaned_up_by_the_next_command(act, gh):
    script = gh.log.parent / "gh"
    working = script.read_text()
    script.write_text("#!/bin/sh\nkill -9 $PPID\n")
    environment = own_home(act)
    start = "from cli_agent_orchestrator.cli.main import cli; cli()"
    command = [sys.executable, "-c", start, "act", *act.arguments()]
    assert subprocess.run(command, env=environment, timeout=60).returncode == -9
    folders = act.tmp_path / "own" / "act" / "shop" / "actions"
    [left] = [path.name for path in folders.iterdir()]
    script.write_text(working)
    done = subprocess.run(command, env=environment, timeout=60, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    [now] = [path.name for path in folders.iterdir()]
    assert now != left and f"Saved as {now}" in done.stdout


def test_a_database_that_others_can_read_is_not_used(act):
    act.make_database()
    constants.DATABASE_FILE.chmod(0o640)
    for args in (act.arguments(), ["status"], ["reject", "01234567"]):
        assert "other users can read" in act.run(*args, exit_code=1)
    constants.DATABASE_FILE.chmod(0o600)
    assert_nothing_is_left(act)


# --- Reading a proposal -----------------------------------------------------------------------


def test_a_person_sees_all_that_would_become_public(act, repo):
    repo.commit("second | commit\n\nmore", {"app.py": "1\n", ".github/ci.yml": "on: pull\n"})
    act.new(body="A text.\n\nNothing was sent\nTitle: not this\n\n")
    [row] = act.rows()
    output = act.run("status", row["id"])
    lines = output.splitlines()
    first, second = repo.oid("HEAD~1"), repo.oid("HEAD")
    assert lines[0] == "Open a pull request in acme/shop · fix/login → main"
    assert lines[1] == f"Proposal {row['id']} · waiting · workplace shop"
    assert f"Base: {repo.oid('main')}, where GitHub's main was then" in lines
    assert f"Head: {second}" in lines
    listed = lines.index("Outgoing commits: 2")
    assert lines[listed + 1 : listed + 3] == [
        f"  | {second[:12]} second | commit",
        f"  | {first[:12]} fix the login",
    ]
    assert any(line.startswith("notice: protected_path") for line in lines)
    assert "Title: Fix the login" in lines
    text = lines.index("Text:")
    assert lines[text + 1 : text + 6] == [
        "  | A text.",
        "  | ",
        "  | Nothing was sent",
        "  | Title: not this",
        "  | ",
    ]
    assert lines[-1] == "Nothing was sent"


def test_the_commands_that_it_names_show_the_change(act, repo):
    act.new()
    output = act.run("status", act.rows()[0]["id"])
    shown = {}
    for name in ("Changes", "History"):
        [command] = [line for line in output.splitlines() if line.startswith(f"{name}: ")]
        done = subprocess.run(
            shlex.split(command.partition(": ")[2]), capture_output=True, text=True, check=True
        )
        shown[name] = done.stdout
    assert "+three" in shown["Changes"]
    assert "+three" in shown["History"] and "fix the login" in shown["History"]


@pytest.mark.parametrize(
    "body, shown",
    [
        ("a\\nb", ["  | a\\\\nb", "(no newline at the end)"]),
        ("a\nb", ["  | a", "  | b", "(no newline at the end)"]),
        ("a\r\n\x1b[2J\x07\n", ["  | a\\r", "  | \\x1b[2J\\x07"]),
        ("a\u202eb\u200b\n", ["  | a\\u202eb\\u200b"]),
        ("a\x85b\u2028c\n", ["  | a\\x85b\\u2028c"]),
        ("→ é 漢 e\u0301\n", ["  | → é 漢 e\u0301"]),
        ("a\u034fb\ufe0f\n", ["  | a\\u034fb\\ufe0f"]),
        ("\n", ["  | "]),
    ],
)
def test_no_text_can_look_like_another(act, body, shown):
    lines = act.run("status", act.new(body=body)).splitlines()
    start = lines.index("Text:") + 1
    assert lines[start : start + len(shown)] == shown
    assert lines[start + len(shown)].startswith("A backslash is shown as two")


def test_control_characters_in_a_title_and_a_commit_are_escaped(act, repo):
    repo.commit("evil \x1b[2J\\ line", {"app.py": "1\n"})
    output = act.run("status", act.new(title="a\x1b]0;x\x07\\b"))
    assert "Title: a\\x1b]0;x\\x07\\\\b" in output
    assert "evil \\x1b[2J\\\\ line" in output
    assert "\x1b" not in output and "\x07" not in output


def test_no_text_and_an_empty_text_look_different(act):
    assert "Text: none\n" in act.run("status", act.new(body=None))
    assert "Text: empty\n" in act.run("status", act.new(body=""))


@given(st.text(alphabet=st.characters()))
def test_quoted_text_can_be_turned_back(text):
    """Invariant: quoting is reversible, so two different texts are never shown the same."""
    shown = quoted(text)
    assert shown.isprintable()
    assert shown.encode("latin-1", "backslashreplace").decode("unicode_escape") == text


def test_quoted_text_shows_every_invisible_character_of_the_secret_gate():
    for char in filter(secret_gate._INVISIBLE.match, map(chr, range(sys.maxunicode + 1))):
        assert quoted(char).isascii(), hex(ord(char))


def test_a_lookalike_of_a_secret_is_shown_with_its_place(act):
    output = act.run("status", act.new(body="set token = read_it_from_the_file()\n"))
    assert "Secret pattern bearer_token in body, line 1" in output
    assert "  | set token = read_it_from_the_file()" in output


def test_more_commits_than_are_shown_are_counted(act, repo):
    for number in range(50):
        repo.commit(f"change {number}", {"app.py": f"{number}\n"})
    output = act.run("status", act.new())
    assert "Outgoing commits: 51" in output and "  1 more; the history command" in output
    assert output.count("\n  | ") == 50 + 1  # The text has one line.


def test_the_copy_does_not_need_the_branch(act, repo):
    action_id = act.new()
    before = act.run("status", action_id)
    repo.git("switch", "-q", "main")
    repo.git("branch", "-D", "fix/login")
    repo.git("reflog", "expire", "--expire=now", "--all")
    head = act.rows()[0]["head_oid"]
    repo.git("gc", "-q", "--prune=now")
    gone = subprocess.run(["git", "cat-file", "-e", head], capture_output=True)
    assert gone.returncode != 0
    assert act.run("status", action_id) == before


def test_without_the_clone_the_text_stays_and_the_rest_is_said(act, repo, tmp_path, monkeypatch):
    action_id = act.new()
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(repo.path)
    output = act.run("status", action_id)
    assert "The commits can't be read, so their size and the secret scan are missing" in output
    assert f"the copy of {action_id} needs the clone" in output and "propose again" in output
    [row] = act.rows()
    assert f"Base: {row['base_oid']}" in output and f"Head: {row['head_oid']}" in output
    assert "Title: Fix the login" in output and "  | Because it was slow." in output
    assert "Secret scan" not in output and "Changes:" not in output
    act.run("reject", action_id)
    assert act.folders == []


def test_the_folder_that_was_the_current_one_can_be_gone(act, repo):
    action_id = act.new()
    shutil.rmtree(repo.path)
    assert "Title: Fix the login" in act.run("status", action_id)


def test_a_copy_that_was_changed_is_not_called_measured(act):
    action_id = act.new()
    folder = act.home / "act" / "shop" / "actions" / action_id / ".git" / "objects"
    shutil.rmtree(folder / "pack")
    (folder / "info" / "alternates").unlink()
    assert "The commits can't be read" in act.run("status", action_id)


@pytest.mark.parametrize("name", ["with space", "#hash", '"quoted"', "back\\slash", "ünï"])
def test_a_clone_with_an_unusual_path(act, repo, tmp_path, monkeypatch, name):
    moved = tmp_path / name
    repo.path.rename(moved)
    monkeypatch.chdir(moved)
    assert "Outgoing commits: 1" in act.run("status", act.new())


def test_a_clone_with_a_line_break_in_its_path_is_not_used(act, repo, tmp_path, monkeypatch):
    moved = tmp_path / "line\nbreak"
    repo.path.rename(moved)
    monkeypatch.chdir(moved)
    assert "has a line break" in act.run(*act.arguments(), exit_code=1)
    assert_nothing_is_left(act)


def test_a_worktree_and_a_strict_git_setting(act, repo, tmp_path, monkeypatch):
    repo.git("config", "--global", "safe.bareRepository", "explicit")
    repo.git("switch", "-q", "main")
    repo.git("worktree", "add", "-q", str(tmp_path / "tree"), "fix/login")
    monkeypatch.chdir(tmp_path / "tree")
    action_id = act.new()
    shutil.rmtree(tmp_path / "tree")
    assert "Outgoing commits: 1" in act.run("status", action_id)


# --- The list, rejecting and the end ----------------------------------------------------------


def test_the_list_shows_what_waits_and_reads_no_text(act, monkeypatch):
    assert act.run("status") == "Nothing waits for a person\n"
    first, second = act.new(), act.new(title="Another")
    read, real = [], store._find
    monkeypatch.setattr(
        store,
        "_find",
        lambda *args, **options: read.extend(found := real(*args, **options)) or found,
    )
    lines = act.run("status").splitlines()
    assert {line[:8] for line in lines} == {first, second}
    assert all("  open_pr  acme/shop · fix/login · until " in line for line in lines)
    assert read and {(action.title, action.body) for action in read} == {(None, None)}
    act.run("reject", first)
    assert [line[:8] for line in act.run("status").splitlines()] == [second]
    assert "Proposal " + first + " · rejected" in act.run("status", first)


@pytest.mark.parametrize("home", ["new", "old"])
def test_reading_changes_nothing_in_a_home_without_proposals(act, home):
    def content():
        with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
            return list(connection.iterdump())

    if home == "old":
        database.init_db()
        with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
            found = connection.execute("PRAGMA table_info(workflow_plan_request)").fetchall()
            marks = ", ".join("'2026-01-01T00:00:00+00:00'" for _ in found)
            connection.execute(f"INSERT INTO workflow_plan_request VALUES ({marks})")
        before = content()
    assert act.run("status") == "Nothing waits for a person\n"
    act.run("status", "01234567", exit_code=1)
    act.run("reject", "01234567", exit_code=1)
    if home == "old":
        assert content() == before
        database.init_db()
        assert content() != before  # A start of CAO does change this one.
    else:
        assert not constants.DATABASE_FILE.exists() and act.folders == []


def test_a_reject_removes_the_texts_and_the_copy(act):
    title, body = "A title to forget", "A text to forget\n" * 1000
    action_id = act.new(title=title, body=body)
    assert b"to forget" in constants.DATABASE_FILE.read_bytes()
    output = act.run("reject", action_id, "--reason", "Too big\x1b[2J")
    assert output == f"Rejected {action_id} · nothing was sent\n"
    [row] = act.rows()
    assert (row["state"], row["outcome"]) == ("ended", "rejected")
    assert (row["title"], row["body"]) == (None, None) and row["ended_at"] >= row["created_at"]
    assert act.folders == [] and b"to forget" not in constants.DATABASE_FILE.read_bytes()
    output = act.run("status", action_id)
    assert "rejected" in output and "Reason: Too big\\x1b[2J" in output
    assert "Title:" not in output


def test_only_a_waiting_proposal_can_be_rejected(act):
    action_id = act.new()
    act.run("reject", action_id)
    for wanted in (action_id, "12345678", "x'; DROP TABLE act_actions; --"):
        assert "is waiting" in act.run("reject", wanted, exit_code=1)
    assert "there is no proposal 12345678" in act.run("status", "12345678", exit_code=1)
    assert "500 characters" in act.run("reject", action_id, "--reason", "x" * 501, exit_code=2)
    assert len(act.rows()) == 1 and len(act.events()) == 2


def test_a_reason_with_a_key_is_refused_and_one_with_a_word_is_shown(act):
    action_id = act.new()
    output = act.run("reject", action_id, "--reason", f"has {SECRET}", exit_code=2)
    assert "aws_access_key" in output and SECRET not in output
    assert act.rows()[0]["state"] == "asked" and act.folders == [action_id]
    act.run("reject", action_id, "--reason", "set token = read_it_from_the_file()")
    assert "Reason: set token = read_it_from_the_file()" in act.run("status", action_id)


def test_a_copy_that_can_not_be_removed_is_said_and_removed_later(act, monkeypatch):
    action_id = act.new()
    with monkeypatch.context() as patch:
        patch.setattr(snapshot.shutil, "rmtree", lambda *args, **kwargs: None)
        for args in (["reject", action_id], ["status", action_id]):
            output = act.run(*args)
            assert f"The copy in {act.home}" in output and "tries again" in output
    assert act.folders == [action_id]
    assert "tries again" not in act.run("status", action_id)
    assert act.folders == []


@pytest.mark.parametrize("command", ["status", "reject", "propose"])
def test_after_three_days_a_proposal_ends_by_itself(act, monkeypatch, command):
    action_id = act.new()
    created, real = act.rows()[0]["created_at"], time.time
    monkeypatch.setattr(time, "time", lambda: created + 3 * 24 * 60 * 60 - 1)
    assert f"{action_id}  open_pr" in act.run("status")
    monkeypatch.setattr(time, "time", lambda: created + 3 * 24 * 60 * 60)
    if command == "reject":
        act.run("reject", action_id, exit_code=1)
    elif command == "propose":
        assert act.new() != action_id
    else:
        assert act.run("status") == "Nothing waits for a person\n"
    assert action_id not in act.folders  # The same command removes the copy, too.
    monkeypatch.setattr(time, "time", real)
    old = next(row for row in act.rows() if row["id"] == action_id)
    assert (old["outcome"], old["title"], old["body"]) == ("expired", None, None)
    assert {"event": "act.ended", "outcome": "expired"}.items() <= act.events()[1].items()


def test_a_sweep_keeps_what_waits_and_what_is_in_work(act):
    waiting = act.new()
    parent = act.home / "act" / "shop" / "actions"
    for name in ("0000aaaa", "0000bbbb"):
        (parent / name).mkdir()
    lock = os.open(parent / "0000bbbb", os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)
    act.run("status")
    assert act.folders == sorted([waiting, "0000bbbb"])
    os.close(lock)
    act.run("status")
    assert act.folders == [waiting]


def test_a_sweep_between_the_folder_and_its_lock_waits(act, monkeypatch):
    act.make_database()
    real, sweeps = os.mkdir, []

    def mkdir(path, *args, **kwargs):
        real(path, *args, **kwargs)
        if len(Path(path).name) == 8 and not sweeps:
            sweeps.append(threading.Thread(target=snapshot.sweep, args=(store.is_waiting,)))
            sweeps[0].start()
            sweeps[0].join(timeout=0.3)

    monkeypatch.setattr(os, "mkdir", mkdir)
    action_id = act.new()
    sweeps[0].join(timeout=30)
    assert act.folders == [action_id]


# --- The database and the programs ------------------------------------------------------------


def test_a_database_without_the_table_gets_it_and_keeps_its_rows(act):
    database.init_db()
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        tables = "SELECT name, sql FROM sqlite_master ORDER BY name"
        before = dict(connection.execute(tables))
        connection.execute(
            "INSERT INTO workflow_plan_approval VALUES ('plan', '2026-01-01', 'someone')"
        )
    action_id = act.new()
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        after = dict(connection.execute(tables))
        kept = connection.execute("SELECT plan_id FROM workflow_plan_approval").fetchall()
    assert set(after) - set(before) == {"act_actions", "sqlite_autoindex_act_actions_1"}
    assert {name: after[name] for name in before} == before and kept == [("plan",)]
    database.init_db()
    assert act.rows()[0]["id"] == action_id


def test_a_table_that_can_not_be_made_is_an_error(act, monkeypatch):
    def fail(connection):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "migrate", fail)
    assert "nothing was saved: disk I/O error" in act.run(*act.arguments(), exit_code=1)


def test_a_database_that_can_not_be_updated_saves_nothing(act, monkeypatch):
    """The launch IDs need a unique index. Here another index has its name already."""
    engine = create_engine(f"sqlite:///{constants.DATABASE_FILE}")
    monkeypatch.setattr(database, "engine", engine)
    database.init_db()
    name = "ux_launch_records_launch_uid"
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        connection.execute(f"DROP INDEX {name}")
        connection.execute(f"CREATE INDEX {name} ON launch_records (terminal_id)")
    try:
        output = act.run(*act.arguments(), exit_code=1)
    finally:
        engine.dispose()
    assert "nothing was saved: CAO could not update its database" in output
    assert f"index {name} already exists" in output
    assert act.rows() == [] and act.folders == []


def test_programs_are_absolute_and_not_from_the_repository(act, repo, tmp_path, monkeypatch):
    marker = tmp_path / "ran"
    inside, links, outside = repo.path / "tools", tmp_path / "links", tmp_path / "outside"
    for folder in (inside, links, outside):
        folder.mkdir()
    for name in ("git", "gh"):
        for folder in (inside, outside):
            (folder / name).write_text(f'#!/bin/sh\necho {name} >> "{marker}"\nexit 1\n')
            (folder / name).chmod(0o755)
        (links / name).symlink_to(inside / name)
    (repo.path / "deep").mkdir()
    monkeypatch.chdir(repo.path / "deep")
    first = ["../tools", "../../outside", str(inside), str(links), ""]
    monkeypatch.setenv("PATH", os.pathsep.join([*first, os.environ["PATH"]]))
    act.run("status", act.new())
    assert not marker.exists()
    assert os.path.isabs(programs.find_program("git"))


def test_without_git_nothing_is_saved_and_a_proposal_can_be_listed(act, tmp_path, monkeypatch):
    action_id = act.new()
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    said = "git was not found on PATH, outside this repository"
    assert f"nothing was saved: {said}" in act.run(*act.arguments(title="x"), exit_code=1)
    output = act.run("status", action_id)
    assert said in output and "Title: Fix the login" in output
    assert action_id in act.run("status")


# --- Findings of the first review -------------------------------------------------------------


def test_a_saved_proposal_keeps_its_copy_if_the_command_is_interrupted(act, monkeypatch):
    real = store.save

    def save(action):
        real(action)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(store, "save", save)
        act.run(*act.arguments(), exit_code=1)
    [row] = act.rows()
    assert row["state"] == "asked" and act.folders == [row["id"]]
    assert act.new() == row["id"]
    assert "Outgoing commits: 1" in act.run("status", row["id"])


def test_a_row_that_can_not_be_read_leaves_the_copy_for_later(act, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError("database is locked")

    def save(action):
        patch.setattr(store, "find_same", fail)
        fail()

    act.new()
    act.run("reject", act.rows()[0]["id"])
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", save)
        patch.setattr(store, "is_waiting", fail)
        assert "not clear whether" in act.run(*act.arguments(), exit_code=1)
    assert len(act.folders) == 1
    act.run("status")
    assert act.folders == []


def test_a_failed_clean_up_does_not_deny_what_was_saved(act, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "is_waiting", fail)
    action_id = act.new()
    assert act.folders == [action_id] == [act.rows()[0]["id"]]


def tables() -> set[str]:
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        return {name for name, in connection.execute("SELECT name FROM sqlite_master")}


@pytest.mark.parametrize("enabled", [False, True])
def test_a_start_of_cao_makes_no_table(act, monkeypatch, enabled):
    ConfigService.set("act.enabled", enabled)
    monkeypatch.setattr(store, "migrate", lambda *args: pytest.fail("not at a start"))
    database.init_db()
    assert "cao_events" in tables() and "act_actions" not in tables()


def test_a_home_that_was_switched_off_keeps_its_proposals(act):
    act.new()
    before = act.rows()
    ConfigService.set("act.enabled", False)
    database.init_db()
    assert act.rows() == before and act.folders == [before[0]["id"]]


@pytest.mark.parametrize("level", ["act", "act/shop", "act/shop/actions", "the proposal"])
@pytest.mark.parametrize("command", ["propose", "status", "reject"])
def test_no_command_follows_a_link(act, tmp_path, level, command):
    action_id = act.new()
    actions = act.home / "act" / "shop" / "actions"
    shutil.copytree(actions / action_id, actions / "deadbeef")  # Looks like a left-over copy.
    link = actions / action_id if level == "the proposal" else act.home / level
    link.rename(tmp_path / "outside")
    link.symlink_to(tmp_path / "outside")
    before = sorted((tmp_path / "outside").rglob("*"))
    if command == "propose":
        output = act.run(*act.arguments(title="Another"), exit_code=1)
    else:
        output = act.run(command, action_id, exit_code=1)
    assert "is a link" in output
    assert sorted((tmp_path / "outside").rglob("*")) == before and link.is_symlink()
    [row] = act.rows()
    assert (row["id"], row["state"]) == (action_id, "asked")


def test_a_link_inside_a_copy_is_not_read_and_its_target_stays(act, tmp_path):
    action_id = act.new()
    git = act.home / "act" / "shop" / "actions" / action_id / ".git"
    git.rename(tmp_path / "outside")
    git.symlink_to(tmp_path / "outside")
    before = sorted((tmp_path / "outside").rglob("*"))
    assert "is a link" in act.run("status", action_id, exit_code=1)
    act.run("reject", action_id)
    assert act.folders == [] and sorted((tmp_path / "outside").rglob("*")) == before


def test_only_the_folder_of_a_proposal_is_removed(act):
    act.run("reject", act.new())
    actions = act.home / "act" / "shop" / "actions"
    for name in ("notes", "0123abc", "0123ABCD", "0123abcd", "89abcdef"):
        (actions / name / ".git").mkdir(parents=True)
    (actions / "0123abcd" / "notes.txt").write_text("mine")
    (actions / "76543210").write_text("a file")
    act.run("status")
    assert act.folders == ["0123ABCD", "0123abc", "0123abcd", "76543210", "notes"]


def test_the_same_proposal_shows_what_was_saved_after_the_base_moved(act, repo, gh):
    old_base, first_commit = repo.oid("main"), repo.oid("HEAD")
    repo.commit("a second one", {"other.txt": "x\n"})
    first = act.propose()
    assert first["measurement"]["commits"] == 2 and first["action"]["new_base"] is None
    gh.says(first_commit)  # GitHub's main now has the first of the two commits.
    again = act.propose()
    assert again["measurement"] == first["measurement"]
    assert again["measurement"]["base"] == old_base == act.rows()[0]["base_oid"]
    assert again["action"] == {**first["action"], "new_base": first_commit}
    output = act.run(*act.arguments())
    assert f"GitHub's main has moved since, to {first_commit}" in output
    assert "Outgoing commits: 2" in output and first["action"]["id"] in output
    gh.says(old_base)
    assert "has moved" not in act.run(*act.arguments())


def shown_by(command: str, output: str) -> str:
    """What the ``git`` command prints that a status names. Nothing of the caller changes it."""
    [line] = [line for line in output.splitlines() if line.startswith(f"{command}: ")]
    arguments = shlex.split(line.partition(": ")[2])
    return subprocess.run(arguments, capture_output=True, text=True, check=True).stdout


def test_the_commands_show_the_diff_that_was_measured(act, repo, tmp_path, monkeypatch):
    repo.commit("hide", {".gitattributes": "app.py -diff\n", "app.py": "1\n2\n", "b.txt": "b\n"})
    marker, program = tmp_path / "ran", tmp_path / "program"
    program.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    program.chmod(0o755)
    action_id = act.new()
    for name, value in (
        ("diff.external", program),
        ("diff.noprefix", "true"),
        ("diff.x.textconv", program),
        ("core.pager", program),
        ("core.attributesFile", tmp_path / "attributes"),
    ):
        repo.git("config", "--global", name, str(value))
    (tmp_path / "attributes").write_text("*.txt diff=x\n")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(program))
    monkeypatch.setenv("GIT_DIR", str(repo.path / ".git"))
    output = act.run("status", action_id)
    assert "lines unknown" in output
    for command in ("Changes", "History"):
        shown = shown_by(command, output)
        assert "Binary files a/app.py and b/app.py differ" in shown and "\n+b\n" in shown
        assert "\n+2\n" not in shown
    assert not marker.exists()


def test_the_history_command_shows_what_a_merge_adds(act, repo, gh):
    repo.git("switch", "-q", "-c", "side", "main")
    repo.commit("side", {"side.txt": "side\n"})
    repo.git("switch", "-q", "fix/login")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "side")
    (repo.path / "side.txt").write_text("only in the merge\n")
    repo.git("commit", "-qam", "merge")
    assert "only in the merge" in shown_by("History", act.run("status", act.new()))


# --- Findings of the second review ------------------------------------------------------------


@pytest.mark.parametrize(
    "case", ["base has the commits", "base is not here", "other letters", "clone renamed", "pushed"]
)
def test_the_same_proposal_always_gives_back_the_one_that_waits(
    act, repo, gh, tmp_path, monkeypatch, case
):
    first = act.propose()
    action_id, base, head = first["action"]["id"], repo.oid("main"), repo.oid("HEAD")
    new_base, extra, exit_code = None, [], 0
    if case == "base has the commits":
        gh.says(new_base := head)
    elif case == "base is not here":
        gh.says(new_base := "1" * 40)
    elif case == "other letters":
        extra = ["--repo", "Acme/Shop"]
    elif case == "pushed":
        gh.says(base, destination=head)
    else:
        repo.path.rename(tmp_path / "renamed")
        monkeypatch.chdir(tmp_path / "renamed")
        exit_code = 3
    again = json.loads(act.run(*act.arguments(), *extra, "--json", exit_code=exit_code))
    assert again["action"] == {**first["action"], "new_base": new_base}
    assert again["decision"]["answer"] == "ask" and again["target"] == first["target"]
    output = act.run(*act.arguments(), *extra, exit_code=exit_code)
    assert f"The same proposal is waiting already: {action_id}" in output
    assert "Nothing was saved" not in output
    if case == "clone renamed":
        facts = again["measurement"]
        assert (facts["base"], facts["head"], facts["files"]) == (base, head, None)
        assert output.count(f"the copy of {action_id} needs the clone that it came from") == 1
    else:
        assert again["measurement"] == first["measurement"]
    assert act.folders == [action_id] and len(act.rows()) == len(act.events()) == 1


def test_a_proposal_that_waited_too_long_ends_also_if_the_next_one_is_refused(act, gh, monkeypatch):
    action_id = act.new()
    later = act.rows()[0]["created_at"] + 3 * 24 * 60 * 60
    monkeypatch.setattr(time, "time", lambda: later)
    gh.exit_file.write_text("1")
    act.propose(exit_code=3)
    assert act.rows()[0]["outcome"] == "expired" and action_id not in act.folders


def test_a_sweep_removes_only_what_it_has_locked(act, tmp_path, monkeypatch):
    parent, aside = act.home / "act" / "shop" / "actions", tmp_path / "aside"
    (parent / "0000aaaa").mkdir(parents=True)
    lock = os.open(parent / "0000aaaa", os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)
    real = os.listdir

    def listdir(folder):
        names = real(folder)
        if names == ["0000aaaa"] and not aside.exists():
            parent.rename(aside)  # Another folder takes the place of the one that is open.
            (parent / "0000aaaa").mkdir(parents=True)
        return names

    monkeypatch.setattr(os, "listdir", listdir)
    snapshot.sweep(lambda *_: False)
    assert (aside / "0000aaaa").is_dir()
    os.close(lock)


def test_a_sweep_leaves_a_folder_that_took_the_place_of_the_checked_one(act, tmp_path):
    copy, aside = act.home / "act" / "shop" / "actions" / "0000aaaa", tmp_path / "aside"
    (copy / ".git").mkdir(parents=True)

    def is_waiting(*_) -> bool:
        if not aside.exists():
            copy.rename(aside)
            (copy / ".git").mkdir(parents=True)
        return False

    snapshot.sweep(is_waiting)
    assert (copy / ".git").is_dir() and os.listdir(aside) == []


@pytest.mark.parametrize("error", [sqlite3.OperationalError("disk I/O error"), OSError("late")])
@pytest.mark.parametrize("readable", [True, False])
def test_an_error_after_the_save_does_not_say_that_nothing_was_saved(
    act, monkeypatch, error, readable
):
    real = store.save

    def fail(*args):
        raise sqlite3.OperationalError("database is locked")

    def save(action):
        real(action)
        if not readable:
            monkeypatch.setattr(store, "find_same", fail)
        raise error

    monkeypatch.setattr(store, "save", save)
    output = act.run(*act.arguments(), exit_code=0 if readable else 1)
    action_id = act.rows()[0]["id"]
    assert "nothing was saved" not in output.lower() and act.folders == [action_id]
    said = f"Saved as {action_id}" if readable else f"not clear whether {action_id} was saved"
    assert said in output


def test_the_id_of_another_proposal_is_not_taken_for_its_own(act, monkeypatch):
    """Another command can save the same id right after CAO looked whether it is free."""
    first = act.new()
    before = act.rows(), act.events()
    monkeypatch.setattr(snapshot.secrets, "token_hex", lambda _: first)
    monkeypatch.setattr(store, "is_used", lambda _: False)
    arguments = [*act.arguments(title="Another one"), "--workplace", "other"]
    output = act.run(*arguments, exit_code=1)
    assert "nothing was saved" in output.lower() and "Saved as" not in output
    assert (act.rows(), act.events()) == before
    # No copy is left there, and the first one still has its own.
    assert os.listdir(act.home / "act" / "other" / "actions") == []
    assert act.folders == [first]


@contextmanager
def seconds(limit: int) -> Iterator[None]:
    """Fail if it takes longer, also while it waits for a lock."""
    old = signal.signal(signal.SIGALRM, lambda *_: pytest.fail(f"took over {limit} seconds"))
    signal.alarm(limit)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


@pytest.mark.parametrize("state", ["asked", "ended"])
@pytest.mark.parametrize("title", ["Fix the login", "Another one"])
def test_a_new_proposal_never_gets_an_id_that_was_used(act, monkeypatch, state, title):
    """Its copy would be kept for the old one, or CAO would wait for a lock that it holds itself."""
    first, unused = act.new(), "0000beef"
    if state == "ended":
        act.run("reject", first)
    else:
        shutil.rmtree(act.home / "act" / "shop" / "actions" / first)
    monkeypatch.setattr(
        snapshot.secrets, "token_hex", lambda _, ids=iter([first, unused]): next(ids)
    )
    same = state == "asked" and title == "Fix the login"
    with seconds(10):  # The saved one can't be measured without its copy: 3.
        output = act.run(*act.arguments(title=title), exit_code=3 if same else 0)
    if same:
        assert f"is waiting already: {first}" in output and act.folders == []
    else:
        assert f"Saved as {unused}" in output and act.folders == [unused]
    assert {row["id"] for row in act.rows()} == ({first} if same else {first, unused})


def test_the_commands_have_the_full_ids(act, repo):
    output = act.run("status", act.new())
    base, head = repo.oid("main"), repo.oid("HEAD")
    options = " ".join(git_facts.diff_options())
    assert f"--attr-source={head} diff {options} {base}...{head}\n" in output
    assert f"--attr-source={head} log -c {options} {base}..{head}\n" in output
