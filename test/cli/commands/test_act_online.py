"""``cao act status ID --online``, end to end: real temporary repositories and a fake ``gh``.

A small ``git`` on PATH sends the one fetch to a local repository instead of github.com, and writes down
how it was started. Everything else is the real git. Nothing here uses the network.
"""

import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from test.cli.commands.test_act import SECRET, FakeGh, Repo
from test.cli.commands.test_act import gh as gh  # noqa: F401 - a fixture
from test.cli.commands.test_act import repo as repo  # noqa: F401 - a fixture
from test.cli.commands.test_act_propose import Act
from test.cli.commands.test_act_propose import act as act  # noqa: F401 - a fixture

import pytest

from cli_agent_orchestrator.services.actions import (
    git_facts,
    proposals,
    snapshot,
    store,
    transport,
)
from cli_agent_orchestrator.services.actions.models import Unmeasured
from cli_agent_orchestrator.utils import git as git_runner

_GIT = """#!{python} -S
import json, os, subprocess, sys
real, remote, log = {real!r}, {remote!r}, {log!r}
args = sys.argv[1:]
if "fetch" in args:
    options = args[: args.index("fetch")]
    asked = "protocol=https\\nhost=github.com\\n\\n"
    login = subprocess.run([real, *options, "credential", "fill"], input=asked, text=True,
                           capture_output=True).stdout
    seen = {{"args": args, "env": dict(os.environ), "home": os.listdir(os.environ["HOME"]),
             "login": login}}
    with open(log, "a") as file:
        file.write(json.dumps(seen) + "\\n")
    os.environ["GIT_ALLOW_PROTOCOL"] += ":file"
    os.environ["GIT_TRACE_PACKET"] = log + ".packets"
    args = ["-c", f"url.{{remote}}.insteadOf=https://github.com/acme/shop.git", *args]
os.execv(real, [real, *args])
"""


class GitHub:
    """What the fake ``gh`` says and the repository that the fetch reaches."""

    def __init__(self, repo: Repo, gh: FakeGh, tmp_path: Path) -> None:
        self.gh, self.path = gh, tmp_path / "remote.git"
        self.work = Repo(tmp_path / "work", repo.home)
        repo.git("clone", "-q", str(self.path), str(self.work.path))
        self._log = tmp_path / "fetches"
        real = shutil.which("git")
        script = tmp_path / "bin" / "git"
        names = {"python": sys.executable, "real": real, "remote": str(self.path)}
        script.write_text(_GIT.format(**names, log=str(self._log)))
        script.chmod(0o755)
        # The login helper is the same program: it answers with the home that it sees.
        shutil.move(tmp_path / "bin" / "gh", tmp_path / "bin" / "gh-api")
        helper = tmp_path / "bin" / "gh"
        helper.write_text(
            '#!/bin/sh\nif [ "$1 $2" = "auth git-credential" ]; then\n'
            '  echo "username=$HOME"; echo "password=none"\n'
            f'else exec "{tmp_path}/bin/gh-api" "$@"; fi\n'
        )
        helper.chmod(0o755)

    def says(self, base: str | None, repository_id: str = "R_shop", **more) -> None:
        self.gh.says(base, **more)
        reply = json.loads(self.gh.reply_file.read_text())
        reply["data"]["repository"]["id"] = repository_id
        reply["data"]["viewer"] = {"login": "stan"}
        self.gh.reply_file.write_text(json.dumps(reply))

    def moves(self, files: dict | None = None) -> str:
        """Somebody else pushes to ``main``. The clone doesn't know it."""
        oid = self.work.commit("main moves", files or {"other.txt": "x\n"})
        self.work.git("push", "-q", "--force", "origin", "HEAD:main")
        self.says(oid)
        return oid

    @property
    def fetches(self) -> list[dict]:
        lines = self._log.read_text().splitlines() if self._log.exists() else []
        return [json.loads(line) for line in lines]

    @property
    def packets(self) -> str:
        return Path(f"{self._log}.packets").read_text()


@pytest.fixture
def github(act: Act, repo: Repo, gh: FakeGh, tmp_path: Path) -> GitHub:  # noqa: F811
    found = GitHub(repo, gh, tmp_path)
    found.says(repo.oid("main"))
    return found


def online(act: Act, action_id: str, exit_code: int = 0) -> str:  # noqa: F811
    return act.run("status", action_id, "--online", exit_code=exit_code)


# --- What it shows ----------------------------------------------------------------------------


def test_a_base_that_moved_is_fetched_and_everything_is_about_it(act, repo, github):
    old, action_id = repo.oid("main"), act.new()
    new = github.moves({"app.py": "zero\none\ntwo\n"})
    before = repo.git("for-each-ref"), repo.git("count-objects", "-v")
    rows, calls = act.rows(), len(github.gh.calls)
    output = online(act, action_id)
    assert "GitHub was asked just now, as stan\n" in output
    where = f"Base: {new}, where GitHub's main is now; it was {old} when this was proposed\n"
    assert where in output and "was then" not in output
    assert "1 file, about +2 −1 against GitHub's main" in output
    assert "Outgoing commits: 1\n" in output and "Secret scan: no pattern match" in output
    assert "Nothing was sent" in output and "approve" not in output
    commands = [line.split(": ", 1)[1] for line in output.splitlines() if " --no-pager " in line]
    assert len(commands) == 2
    for command in commands:
        assert new in command and old not in command
        assert set(git_facts.diff_options()) <= set(shlex.split(command))
        shown = subprocess.run(command, shell=True, capture_output=True, text=True, check=True)
        assert "+three" in shown.stdout
    # Nothing changes but the copy.
    assert (repo.git("for-each-ref"), repo.git("count-objects", "-v")) == before
    assert act.rows() == rows and len(act.events()) == 1
    [fetch] = github.fetches
    assert "push" not in fetch["args"]
    asked = github.gh.calls[calls:]  # Once more after the fetch: is it still that repository?
    assert len(asked) == 2
    assert all("viewer { login }" in call and "mutation" not in call for call in asked)


def test_a_base_that_did_not_move_needs_no_fetch(act, repo, github):
    output = online(act, act.new())
    assert f"Base: {repo.oid('main')}, where GitHub's main is now\n" in output
    assert github.fetches == [] and "viewer" not in github.gh.calls[0]


@pytest.mark.parametrize(
    "now, code",
    [
        ("branch", "blocker: destination_exists"),
        ("pull request", "blocker: pull_request_exists"),
        ("merged", "blocker: nothing_to_send"),
    ],
)
def test_it_says_what_stands_in_the_way_now(act, repo, github, now, code):
    action_id, main, head = act.new(), repo.oid("main"), repo.oid("fix/login")
    output = online(act, action_id)
    assert "blocker" not in output
    assert "Branch on GitHub: absent · open pull request: no\n" in output
    if now == "branch":
        github.says(main, destination=head)
    elif now == "pull request":
        github.says(main, pulls=(False,))
    else:
        github.says(head)
    output = online(act, action_id)
    assert code in output and output.count("blocker") == 1
    if now == "branch":
        assert "Branch on GitHub: present · open pull request: no\n" in output
    if now == "pull request":
        assert "Branch on GitHub: absent · open pull request: yes\n" in output
    # The numbers and the list are about the base, whatever the branch has.
    count = 0 if now == "merged" else 1
    assert f"Outgoing commits: {count}\n" in output
    assert output.count(f"  | {head[:12]} ") == count
    assert "blocker" not in act.run("status", action_id)
    assert act.rows()[0]["state"] == "asked"


def test_a_base_that_was_set_back_makes_older_commits_go_out(act, repo, github):
    first = repo.oid("main")
    repo.git("switch", "-q", "main")
    second = repo.commit("a key", {"key.txt": f"{SECRET}\n"})
    repo.git("push", "-q", "origin", "main")
    repo.git("switch", "-q", "-C", "fix/login")
    repo.commit("fix", {"app.py": "one\n"})
    github.says(second)
    action_id = act.new()
    github.says(first)
    output = online(act, action_id)
    assert "Outgoing commits: 2\n" in output and "blocker: secret_found" in output
    assert SECRET not in output


# --- Without the clone ------------------------------------------------------------------------


@pytest.mark.parametrize("fetched_before", [False, True])
def test_without_the_clone_the_history_comes_from_github(act, repo, github, fetched_before):
    action_id = act.new()
    if fetched_before:  # Then the copy has the newest base, but not what is behind it.
        github.moves()
        online(act, action_id)
    os.chdir(act.tmp_path)
    shutil.rmtree(repo.path)
    assert f"cao act status {action_id} --online" in act.run("status", action_id)
    output = online(act, action_id)
    assert "1 file, about +2 −1" in output and "Outgoing commits: 1\n" in output
    assert len(github.fetches) == 1 + fetched_before
    assert "1 file, about +2 −1" in act.run("status", action_id)


# --- When it can't be measured ----------------------------------------------------------------


def assert_unknown(output: str, why: str) -> None:
    assert "so their size and the secret scan are missing" in output and why in output
    assert "Secret scan:" not in output and " --no-pager " not in output
    assert "Title: Fix the login\n" in output and "  | Because it was slow.\n" in output


def test_another_repository_with_the_name_is_not_fetched(act, github):
    action_id = act.new()
    github.moves()
    github.says("1" * 40, repository_id="R_other")
    output = online(act, action_id, exit_code=3)
    assert_unknown(output, "repository_mismatch · acme/shop is another repository now")
    assert "1" * 40 not in output and "Branch on GitHub" not in output
    assert github.fetches == []


def test_github_that_does_not_answer(act, github):
    action_id = act.new()
    github.gh.exit_file.write_text("4")
    assert_unknown(online(act, action_id, exit_code=3), "gh failed with exit code 4")
    github.gh.exit_file.write_text("0")
    github.says(None)
    assert_unknown(online(act, action_id, exit_code=3), "not on GitHub any more")


@pytest.mark.parametrize(
    "missing, why",
    [
        ("copy", "objects_missing · the copy of "),
        ("access to the copy", "objects_missing · the copy of "),
        ("git", "git_failed · git was not found on PATH"),
        ("gh", "github_unavailable · gh was not found on PATH"),
    ],
)
def test_what_was_saved_is_not_shown_as_github_now(act, repo, github, monkeypatch, missing, why):
    """CAO stops before it has asked GitHub, so it knows nothing of GitHub's state now."""
    action_id, base = act.new(), repo.oid("main")
    calls, folder = len(github.gh.calls), act.home / "act" / "shop" / "actions" / action_id
    if missing == "copy":
        shutil.rmtree(folder)
    elif missing == "access to the copy":
        folder.chmod(0)
    else:
        programs, other = act.tmp_path / "programs", "gh" if missing == "git" else "git"
        programs.mkdir()
        (programs / other).symlink_to(act.tmp_path / "bin" / other)
        monkeypatch.setenv("PATH", str(programs))
    try:
        output = online(act, action_id, exit_code=3)
    finally:
        if folder.exists():
            folder.chmod(0o700)
    assert_unknown(output, f"incomplete: {why}")
    assert "GitHub was asked" not in output and "Branch on GitHub" not in output
    assert "open pull request" not in output and "is now" not in output
    assert f"Base: {base}, where GitHub's main was then\n" in output
    assert len(github.gh.calls) == calls and github.fetches == []


def test_a_fetch_that_fails_says_what_git_said(act, github):
    action_id = act.new()
    new = github.moves()
    shutil.move(github.path, act.tmp_path / "elsewhere.git")
    output = online(act, action_id, exit_code=3)
    assert_unknown(output, "incomplete: fetch_failed · git fetch failed with exit code 128: ")
    # What GitHub said before that stays.
    assert f"Base: {new}, where GitHub's main is now" in output
    assert "as stan\n" in output and "Branch on GitHub: absent" in output


def test_a_base_that_moves_again_in_between(act, github):
    action_id = act.new()
    reported = github.moves()
    github.moves({"other.txt": "y\n"})  # The fetch gets this one, and the reported one with it.
    github.says(reported)
    output = online(act, action_id, exit_code=3)
    assert_unknown(output, "base_moved · ")
    assert reported not in output


def after_the_fetch(monkeypatch, change) -> None:
    """Somebody changes GitHub between the fetch and the read that comes after it."""
    real = proposals.fetch_branch

    def fetch(*args):
        found = real(*args)
        change()
        return found

    monkeypatch.setattr(proposals, "fetch_branch", fetch)


def test_a_base_that_moves_after_the_fetch(act, github, monkeypatch):
    action_id, fetched = act.new(), github.moves()
    after_the_fetch(monkeypatch, lambda: github.says("1" * 40))
    output = online(act, action_id, exit_code=3)
    assert_unknown(output, "base_moved · GitHub's base branch moved while CAO read it; try again")
    assert fetched not in output and "is now" not in output


def test_the_branch_and_the_pull_request_are_as_after_the_fetch(act, repo, github, monkeypatch):
    action_id, new, head = act.new(), github.moves(), repo.oid("fix/login")
    after_the_fetch(monkeypatch, lambda: github.says(new, destination=head, pulls=(False,)))
    output = online(act, action_id)
    assert "Branch on GitHub: present · open pull request: yes\n" in output
    assert "blocker: destination_exists" in output and "blocker: pull_request_exists" in output


def test_a_missing_file_gets_no_command_that_fails(act, repo, github):
    action_id, blob = act.new(), repo.git("rev-parse", "main:app.py")
    (repo.path / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    output = online(act, action_id, exit_code=3)
    assert "incomplete: git_failed · " in output and " --no-pager " not in output


@pytest.mark.parametrize("viewer", [None, {"login": None}, {"login": ""}])
def test_an_unknown_account_is_said_and_the_rest_is_shown(act, repo, github, viewer):
    action_id = act.new()
    reply = json.loads(github.gh.reply_file.read_text())
    reply["data"]["viewer"] = viewer
    github.gh.reply_file.write_text(json.dumps(reply))
    output = online(act, action_id, exit_code=3)
    assert "GitHub was asked just now, as an unknown account\n" in output
    assert "incomplete: account_unknown · " in output and "Secret scan: no pattern" in output


def test_pull_requests_that_were_cut_off_are_not_measured(act, repo, github):
    action_id = act.new()
    github.says(repo.oid("main"), pulls=(True,), more=True)
    output = online(act, action_id, exit_code=3)
    assert "incomplete: github_truncated · " in output
    assert "Branch on GitHub: absent · open pull request: unknown\n" in output


def test_a_base_with_another_history_gets_no_command_that_fails(act, repo, github):
    action_id = act.new()
    github.work.git("switch", "-q", "--orphan", "new")
    github.moves()
    output = online(act, action_id, exit_code=3)
    assert "incomplete: merge_base_unclear · " in output and "Size unknown" in output
    assert "Changes: " not in output
    [command] = [line[9:] for line in output.splitlines() if line.startswith("History: ")]
    assert "+three" in subprocess.run(command, shell=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("missing", ["diff", "part of the scan", "list"])
def test_what_was_cut_short_is_not_measured(act, github, monkeypatch, missing):
    action_id = act.new()

    def fails(*_):
        raise Unmeasured("git_failed", "git did not finish: timeout")

    if missing == "part of the scan":
        monkeypatch.setattr(git_facts, "MAX_OBJECT_BYTES", 1)
    else:
        name = "measure_review_diff" if missing == "diff" else "outgoing_commits"
        monkeypatch.setattr(git_facts.LocalRepository, name, fails)
    output = online(act, action_id, exit_code=3)
    code = "scan_limit" if missing == "part of the scan" else "git_failed"
    assert f"incomplete: {code} · " in output
    assert "Secret scan: " in output and "Outgoing commits: 1\n" in output
    # After a git that failed nobody knows whether a command would work.
    assert output.count(" --no-pager ") == (2 if missing == "part of the scan" else 0)


def test_facts_that_are_known_stay_if_older_history_is_gone(act, repo, github):
    action_id, old = act.new(), repo.oid("main")
    github.work.git("switch", "-q", "--orphan", "new")
    new = github.moves()
    os.chdir(act.tmp_path)
    shutil.rmtree(repo.path)
    output = online(act, action_id, exit_code=3)
    assert_unknown(output, "incomplete: git_failed · ")
    assert output.count("incomplete: git_failed") == 1
    assert f"Base: {new}, where GitHub's main is now; it was {old}" in output
    assert "Branch on GitHub: absent" in output


def test_a_name_that_changes_hands_during_the_fetch(act, github, monkeypatch):
    action_id, new = act.new(), github.moves()
    after_the_fetch(monkeypatch, lambda: github.says(new, repository_id="R_other"))
    output = online(act, action_id, exit_code=3)
    assert_unknown(output, "is another repository now")
    assert new not in output


@pytest.mark.parametrize("when", ["before the fetch", "during the fetch"])
def test_a_copy_that_was_replaced_stops_it(act, github, monkeypatch, when):
    action_id = act.new()
    github.moves()
    name = "read_target" if when == "before the fetch" else "fetch_branch"
    folder = act.home / "act" / "shop" / "actions" / action_id
    real = getattr(proposals, name)

    def replaces(*args, **options):
        found = real(*args, **options)
        if not (act.tmp_path / "moved").exists():
            folder.rename(act.tmp_path / "moved")
            shutil.copytree(act.tmp_path / "moved", folder)
        return found

    monkeypatch.setattr(proposals, name, replaces)
    output = online(act, action_id, exit_code=1)
    assert "was replaced while CAO used it" in output and "Secret scan" not in output
    assert len(github.fetches) == (when == "during the fetch")


@pytest.mark.parametrize(
    "said, shown",
    [
        ("no\u034f \x1b[31m\\", "no\\u034f \\x1b[31m\\\\"),
        (f"no {SECRET}", "[hidden: matches a secret pattern]"),
    ],
)
def test_an_error_of_git_is_shown_escaped(said, shown):
    class Repository:
        def run(self, *_, **__):
            return subprocess.CompletedProcess([], 1, b"", f"first\n{said}\n".encode())

    with pytest.raises(Unmeasured) as error:
        transport.fetch_branch(Repository(), "acme/shop", "main", "gh", None)
    assert error.value.reason.detail == f"git fetch failed with exit code 1: {shown}"


def test_it_needs_one_proposal_that_waits(act, github):
    assert "--online needs the ID" in act.run("status", "--online", exit_code=2)
    action_id = act.new()
    act.run("reject", action_id)
    calls = len(github.gh.calls)
    assert "rejected" in online(act, action_id)
    assert len(github.gh.calls) == calls


# --- How git is started -----------------------------------------------------------------------


def test_git_gets_no_setting_of_the_user_and_only_gh_for_the_login(act, repo, github, monkeypatch):
    action_id = act.new()
    github.moves()
    (repo.home / ".netrc").write_text("machine github.com login other password none\n")
    wrong = '[url "https://example.invalid/"]\n  insteadOf = https://github.com/\n'
    (repo.home / ".gitconfig").write_text(wrong + "[credential]\n  helper = !exit 1\n")
    for name in ("GIT_ASKPASS", "SSH_ASKPASS", "GIT_SSL_NO_VERIFY", "GIT_TRACE_CURL"):
        monkeypatch.setenv(name, "/wrong")
    online(act, action_id)
    [fetch] = github.fetches
    seen = fetch["env"]
    assert fetch["home"] == [] and seen["HOME"] != str(repo.home)
    assert fetch["login"].splitlines()[-2:] == [f"username={repo.home}", "password=none"]
    assert seen["GIT_ALLOW_PROTOCOL"] == "https" and seen["GIT_TERMINAL_PROMPT"] == "0"
    assert seen["GIT_ASKPASS"] == "" and seen["GH_PROMPT_DISABLED"] == "1"
    assert not {"GIT_SSL_NO_VERIFY", "GIT_TRACE_CURL"} & seen.keys()
    assert "http.followRedirects=false" in fetch["args"]
    assert fetch["args"][-2:] == [
        "https://github.com/acme/shop.git",
        "+refs/heads/main:refs/cao/fetched",
    ]


def test_github_hears_of_no_other_commit_in_the_clone(act, repo, github):
    repo.git("switch", "-q", "-c", "private")
    private = repo.commit("not for others", {"plan.txt": "x\n"})
    repo.git("switch", "-q", "fix/login")
    action_id, base = act.new(), repo.oid("main")
    new = github.moves()
    online(act, action_id)
    assert f"want {new}" in github.packets and f"have {base}" in github.packets
    assert private not in github.packets and repo.oid("fix/login") not in github.packets


def test_ctrl_c_also_stops_the_program(tmp_path, monkeypatch):
    """It runs in a session of its own, so the terminal doesn't stop it."""
    started = tmp_path / "started"
    script = tmp_path / "slow"
    script.write_text(
        f'#!/bin/sh\necho $$ > "{started}.new"; mv "{started}.new" "{started}"\nsleep 60\n'
    )
    script.chmod(0o755)

    def interrupt() -> None:
        while not started.exists():
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        git_runner.run_git(
            [], prefix=(str(script),), timeout=30, new_session=True, output="bytes", max_output=9
        )
    with pytest.raises(ProcessLookupError):
        os.kill(int(started.read_text()), 0)


def test_a_program_that_was_waited_for_is_not_signalled(monkeypatch):
    """The number of its group can belong to another program by then."""
    killed = []
    monkeypatch.setattr(git_runner.os, "killpg", lambda *args: killed.append(args))

    class File:
        def __init__(self, file):
            self.file = file

        def read(self):
            raise SystemExit

        def __getattr__(self, name):
            return getattr(self.file, name)

    real = git_runner.tempfile.TemporaryFile
    monkeypatch.setattr(git_runner.tempfile, "TemporaryFile", lambda: File(real()))
    with pytest.raises(SystemExit):
        git_runner.run_git(
            [], prefix=("true",), timeout=30, new_session=True, output="bytes", max_output=9
        )
    assert killed == []


def test_the_clean_up_after_a_timeout_has_a_limit(tmp_path, monkeypatch):
    """A program that left the group can hold the pipe for as long as it wants."""
    monkeypatch.setattr(git_runner, "_CLEANUP_SECONDS", 0.2)
    pid = tmp_path / "pid"
    program = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(['sleep', '30'], start_new_session=True)\n"
        f"open({str(pid)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    begin = time.monotonic()
    outcome = git_runner.run_git(
        ["-c", program], prefix=(sys.executable, "-S"), timeout=2, new_session=True, output="bytes"
    )
    took = time.monotonic() - begin
    os.kill(int(pid.read_text()), signal.SIGKILL)
    assert outcome.kind == "timeout" and took < 15


# --- The copy and the clean-up ----------------------------------------------------------------


def test_a_copy_that_is_read_is_not_removed(act):
    action_id = act.new()
    with snapshot.open_copy("shop", action_id):
        output = act.run("reject", action_id)
        assert "is still there: it is in use or can't be removed" in output
        assert act.folders == [action_id]
    act.run("status")
    assert act.folders == []


def test_something_else_in_the_folder_is_named_as_the_reason(act):
    action_id = act.new()
    (act.home / "act" / "shop" / "actions" / action_id / "notes.txt").write_text("mine")
    output = act.run("reject", action_id)
    assert "CAO doesn't remove it, because something else is in the folder" in output
    assert "Move that away, or remove the folder yourself" in output
    assert "tries again" not in output + act.run("status", action_id)


@pytest.mark.parametrize("closed, mode", [("the copy", 0), ("the folder around it", 0o100)])
def test_a_copy_that_can_not_be_read_is_only_a_note(act, closed, mode):
    action_id = act.new()
    folder = act.home / "act" / "shop" / "actions"
    folder = folder / action_id if closed == "the copy" else folder
    folder.chmod(mode)
    try:
        waiting = act.run("status", action_id)
        assert f"the copy of {action_id} can't be read" in waiting
        assert "Title: Fix the login\n" in waiting
        for command in ("reject", "status"):
            output = act.run(command, action_id)
            assert "is still there: it can't be read (Permission denied)" in output
            assert "Give your user access to this path, or remove it yourself" in output
            assert "tries again" not in output
        assert "Nothing waits" in act.run("status")
        assert act.rows()[0]["outcome"] == "rejected"
    finally:
        folder.chmod(0o700)
    act.run("status")
    assert act.folders == []


def test_a_file_in_the_place_of_a_copy_is_for_the_person_to_remove(act):
    action_id = act.new()
    folder = act.home / "act" / "shop" / "actions" / action_id
    shutil.rmtree(folder)
    folder.write_text("mine")
    output = act.run("reject", action_id) + act.run("status", action_id)
    assert output.count("it isn't a folder, so CAO doesn't remove it. Remove it yourself") == 2
    assert "tries again" not in output and folder.read_text() == "mine"


def test_a_new_proposal_does_not_wait_for_the_clean_up(act):
    act.new()
    asked = []

    def is_waiting(workplace: str, action_id: str) -> bool:
        parent = os.open(act.home / "act" / "shop" / "actions", os.O_RDONLY)
        try:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)  # As the maker of a folder does.
        finally:
            os.close(parent)
        asked.append(action_id)
        return store.is_waiting(workplace, action_id)

    snapshot.sweep(is_waiting)
    assert asked == act.folders and len(asked) == 1
