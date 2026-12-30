"""``cao act propose``, ``status`` and ``reject``, end to end: real temporary repositories, a real
database and a fake ``gh``. Nothing here uses the network.
"""

import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from test.cli.commands.test_act import OTHER_SECRET, SECRET, FakeGh, Repo
from test.cli.commands.test_act import gh as gh  # noqa: F401 - a fixture
from test.cli.commands.test_act import repo as repo  # noqa: F401 - a fixture

import pytest
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import event_store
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

    @property
    def folders(self) -> list[str]:
        parent = self.home / "act" / "shop" / "actions"
        return sorted(path.name for path in parent.iterdir()) if parent.exists() else []

    def rows(self) -> list[dict]:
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
    assert answer["action"] == {"id": row["id"], "state": "asked", "expires_at": expires}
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


def test_the_launch_that_asks_is_named(act, monkeypatch):
    launch = database.create_launch_record(
        "ab12cd34", "cao-x", "claude_code", "developer", None, None, None
    )
    monkeypatch.setenv("CAO_TERMINAL_ID", "ab12cd34")
    action_id = act.new()
    assert act.rows()[0]["launch_id"] == launch
    assert f"Asked by: launch {launch} (developer), " in act.run("status", action_id)
    monkeypatch.setenv("CAO_TERMINAL_ID", "00000000")
    other = act.new(title="Another")
    assert "Asked by: not known (no launch of CAO), " in act.run("status", other)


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

    def find(connection, where, *values):
        if where.startswith("state = 'asked' AND"):
            # Another process can't save anything between the look and the write.
            with closing_transaction(sqlite3.connect(constants.DATABASE_FILE, timeout=0)) as other:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    other.execute("BEGIN IMMEDIATE")
            tries.append(where)
        return real(connection, where, *values)

    monkeypatch.setattr(store, "_find", find)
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
    act.run("status")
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
    act.run("status")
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
    act.run("status")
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
    real = snapshot.create_snapshot

    def read_only(clone, workplace):
        context = real(clone, workplace)
        copy = context.__enter__()
        (copy.path / ".git" / "objects" / "pack").rmdir()
        (copy.path / ".git" / "objects" / "pack").write_text("in the way")

        class Same:
            __enter__ = staticmethod(lambda: copy)
            __exit__ = staticmethod(context.__exit__)

        return Same()

    monkeypatch.setattr(snapshot, "create_snapshot", read_only)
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


def test_a_database_that_others_can_read_is_not_used(act, monkeypatch):
    act.run("status")
    monkeypatch.setattr(database, "_restrict_db_file_permissions", lambda: None)
    constants.DATABASE_FILE.chmod(0o640)
    assert "other users can read" in act.run(*act.arguments(), exit_code=1)
    constants.DATABASE_FILE.chmod(0o600)
    assert_nothing_is_left(act)


def test_a_linked_folder_is_not_used(act, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (act.home / "act").mkdir(parents=True)
    (act.home / "act" / "shop").symlink_to(elsewhere)
    assert "is a link" in act.run(*act.arguments(), exit_code=1)
    assert list((elsewhere / "actions").iterdir()) == [] and act.rows() == []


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
    assert f"GitHub's main was at {repo.oid('main')} then" in lines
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
        ("→ é 漢\n", ["  | → é 漢"]),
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


def test_no_text_and_an_empty_text_are_both_none(act):
    for body in (None, ""):
        assert "Text: none" in act.run("status", act.new(body=body))


@given(st.text(alphabet=st.characters()))
def test_quoted_text_can_be_turned_back(text):
    """Invariant: quoting is reversible, so two different texts are never shown the same."""
    shown = quoted(text)
    assert shown.isprintable()
    assert shown.encode("latin-1", "backslashreplace").decode("unicode_escape") == text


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
    assert "Reject this and propose it again" in output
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


def test_the_list_shows_what_waits(act):
    assert act.run("status") == "Nothing waits for a person\n"
    first = act.new()
    second = act.new(title="Another")
    lines = act.run("status").splitlines()
    assert {line[:8] for line in lines} == {first, second}
    assert all("waiting   open_pr  acme/shop · fix/login · until " in line for line in lines)
    act.run("reject", first)
    lines = act.run("status").splitlines()
    assert [line[:8] for line in lines] == [second, "1 ended;"]
    assert f"{first}  rejected  open_pr  acme/shop · fix/login\n" in act.run("status", "--all")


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


def test_a_copy_that_can_not_be_removed_is_said_and_removed_later(act, monkeypatch):
    action_id = act.new()
    with monkeypatch.context() as patch:
        patch.setattr(snapshot.shutil, "rmtree", lambda *args, **kwargs: None)
        assert "could not be removed" in act.run("reject", action_id)
    assert act.folders == [action_id]
    act.run("status")
    assert act.folders == []


@pytest.mark.parametrize("command", ["status", "reject", "propose"])
def test_after_three_days_a_proposal_ends_by_itself(act, monkeypatch, command):
    action_id = act.new()
    created, real = act.rows()[0]["created_at"], time.time
    monkeypatch.setattr(time, "time", lambda: created + 3 * 24 * 60 * 60 - 1)
    assert f"{action_id}  waiting" in act.run("status")
    monkeypatch.setattr(time, "time", lambda: created + 3 * 24 * 60 * 60)
    if command == "reject":
        act.run("reject", action_id, exit_code=1)
    elif command == "propose":
        assert act.new() != action_id
    else:
        assert "Nothing waits for a person\n1 ended" in act.run("status")
    monkeypatch.setattr(time, "time", real)
    old = next(row for row in act.rows() if row["id"] == action_id)
    assert (old["outcome"], old["title"], old["body"]) == ("expired", None, None)
    assert {"event": "act.ended", "outcome": "expired"}.items() <= act.events()[1].items()
    act.run("status")
    assert action_id not in act.folders


def test_a_sweep_keeps_what_waits_and_what_is_in_work(act, tmp_path):
    waiting = act.new()
    parent = act.home / "act" / "shop" / "actions"
    outside = tmp_path / "outside"
    for folder in (parent / "leftover", parent / "in-work", outside):
        folder.mkdir()
    (parent / "link").symlink_to(outside)
    lock = snapshot._lock(parent / "in-work")
    act.run("status")
    assert act.folders == sorted([waiting, "in-work", "link"]) and outside.is_dir()
    os.close(lock)
    act.run("status")
    assert act.folders == sorted([waiting, "link"])


# --- The database and the programs ------------------------------------------------------------


def test_a_database_without_the_table_gets_it_and_keeps_its_rows(act, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(database, "_migrate_act_actions", lambda: None)
        database.init_db()
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        tables = "SELECT name, sql FROM sqlite_master ORDER BY name"
        before = dict(connection.execute(tables))
        assert "act_actions" not in before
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
