"""``cao act check`` end to end: real temporary repositories and a fake ``gh`` that logs its calls.

Nothing here uses the network. Fake credentials are put together at run time.
"""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services.actions import git_facts
from cli_agent_orchestrator.services.actions.measure import measure_action
from cli_agent_orchestrator.services.actions.models import ActionIntent, Unmeasured
from cli_agent_orchestrator.services.config_service import ConfigService

SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"
OTHER_SECRET = "ghp_" + "a1" * 20


class Repo:
    """A clone of ``acme/shop`` whose ``origin`` is a local bare repository."""

    def __init__(self, path: Path, home: Path) -> None:
        self.path, self.home = path, home

    def git(self, *args: str, stdin: bytes | None = None, check: bool = True) -> str:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file")
        options = ["-c", "user.name=Test", "-c", "user.email=local", "-c", "commit.gpgsign=false"]
        done = subprocess.run(
            ["git", "-C", str(self.path), *options, *args],
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=check,
        )
        return done.stdout.decode("utf-8", "surrogateescape").strip()

    def commit(self, message: str, files: dict[str, str | bytes | None]) -> str:
        for name, content in files.items():
            target = self.path / name
            if content is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode() if isinstance(content, str) else content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.oid("HEAD")

    def oid(self, name: str) -> str:
        return self.git("rev-parse", name)


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Repo:
    """``main`` is on the remote. ``fix/login`` has one more commit: 1 file, +2 −1."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in [name for name in os.environ if name.startswith("GH_")]:
        monkeypatch.delenv(name)
    ConfigService.set("act.enabled", True)
    clone = Repo(tmp_path / "clone", home)
    clone.path.mkdir()
    clone.git("init", "-q", "-b", "main")
    clone.commit("first", {"app.py": "one\ntwo\n", ".github/ci.yml": "on: push\n"})
    clone.git("init", "-q", "--bare", "-b", "main", str(tmp_path / "remote.git"))
    clone.git("remote", "add", "origin", str(tmp_path / "remote.git"))
    clone.git("push", "-q", "origin", "main")
    clone.git("switch", "-q", "-c", "fix/login")
    clone.commit("fix the login", {"app.py": "one\n2\nthree\n"})
    monkeypatch.chdir(clone.path)
    return clone


class FakeGh:
    """A ``gh`` on PATH. It logs its arguments and prints a prepared reply."""

    def __init__(self, directory: Path) -> None:
        self.log, self.reply_file = directory / "log", directory / "reply"
        self.exit_file, self.environment = directory / "exit", directory / "environment"
        script = directory / "gh"
        script.write_text(
            "#!/bin/sh\n"
            f'env | grep ^GH_ | sort > "{self.environment}"\n'
            f'printf "%s\\0" "$@" >> "{self.log}"; printf "\\n--call--\\n" >> "{self.log}"\n'
            f'cat "{self.reply_file}"; exit "$(cat "{self.exit_file}")"\n'
        )
        script.chmod(0o755)
        self.exit_file.write_text("0")

    @property
    def calls(self) -> list[str]:
        return self.log.read_text().split("\n--call--\n")[:-1] if self.log.exists() else []

    def says(self, base, destination=None, pulls=(), more=False, name="acme/shop") -> None:
        def ref(oid):
            return None if oid is None else {"target": {"oid": oid}}

        repository = {
            "nameWithOwner": name,
            "base": ref(base),
            "destination": ref(destination),
            "pullRequests": {
                "nodes": [{"isCrossRepository": cross} for cross in pulls],
                "pageInfo": {"hasNextPage": more},
            },
        }
        self.reply_file.write_text(json.dumps({"data": {"repository": repository}}))


@pytest.fixture
def gh(tmp_path, monkeypatch) -> FakeGh:
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    fake = FakeGh(directory)
    fake.reply_file.write_text("")
    return fake


def run(*args: str, exit_code: int | None = None):
    result = CliRunner().invoke(cli, ["act", "check", *args])
    if exit_code is not None:
        assert result.exit_code == exit_code, result.output
    return result


TARGET = ("--workplace", "shop", "--repo", "acme/shop", "--base", "main", "--branch", "fix/login")


def check(kind: str, tmp_path: Path, *extra: str, title: str = "Fix it", body: str = "Because."):
    """Run a check with --json and return (exit code, answer)."""
    args = [kind, *TARGET, "--json", *extra]
    if kind == "open_pr":
        (tmp_path / "title.txt").write_text(title)
        (tmp_path / "body.txt").write_text(body)
        args += ["--title-file", str(tmp_path / "title.txt")]
        args += ["--body-file", str(tmp_path / "body.txt")]
    result = run(*args)
    assert result.exit_code in (0, 3), result.output
    answer = json.loads(result.stdout)
    complete = answer["measurement"]["status"] == "complete"
    assert result.exit_code == (0 if complete else 3)
    assert complete != any(r["effect"] == "incomplete" for r in answer["reasons"])
    return result.exit_code, answer


def effect(answer: dict, code: str) -> str:
    [found] = [reason["effect"] for reason in answer["reasons"] if reason["code"] == code]
    return found


def codes(answer: dict) -> set[str]:
    return {reason["code"] for reason in answer["reasons"]}


# --- The setting, wrong use, and what is not supported ---------------------------------------


def test_off_by_default_and_says_how_to_switch_it_on(tmp_path, monkeypatch, gh):
    assert ConfigService.get("act.enabled") is False
    assert ConfigService.get_config().act.enabled is False
    result = run("push_branch", *TARGET, "--online", exit_code=2)
    assert "cao config set act.enabled true" in result.output
    assert gh.calls == []


@pytest.mark.parametrize("path, value", [("act.enabled", "yes"), ("act.enabled", 1), ("act", {})])
def test_the_setting_takes_only_true_or_false(path, value):
    with pytest.raises(ValueError, match="act.enabled"):
        ConfigService.set(path, value)
    assert ConfigService.get("act.enabled") is False


def test_the_setting_is_listed(repo):
    assert ConfigService.list_all()["act.enabled"] is True


@pytest.mark.parametrize(
    "args, code",
    [
        (("comment", "--workplace", "shop", "--repo", "acme/shop"), "kind_not_supported"),
        (("edit_pr_text", "--workplace", "shop", "--repo", "acme/shop"), "kind_not_supported"),
        (("push_branch", *TARGET, "--repo", "gitlab.com/acme/shop"), "host_not_supported"),
    ],
)
def test_other_actions_get_a_not_supported_answer_and_read_nothing(repo, gh, args, code):
    result = run(*args, "--online", "--json", exit_code=3)
    answer = json.loads(result.stdout)
    assert codes(answer) == {code}
    assert answer["measurement"]["files"] is None
    assert answer["measurement"]["scan"] == "incomplete"
    assert gh.calls == []


def test_the_answer_names_the_base_and_the_push_repository(repo, tmp_path):
    target = check("push_branch", tmp_path)[1]["target"]
    assert (target["base_repo"], target["push_repo"]) == ("acme/shop", "acme/shop")


def test_a_caller_that_names_a_fork_gets_not_supported_and_nothing_is_read():
    # The command has no option for it. The scan leaves out what the base repository has, and a
    # fork may not have it, so the measurement itself refuses.
    intent = ActionIntent(
        *("shop", "push_branch", "github.com", "acme/shop", "main", "me/shop", "fix", "HEAD")
    )
    result = measure_action(intent, None, lambda intent: pytest.fail("GitHub was asked"))
    assert [reason.code for reason in result.reasons] == ["fork_not_supported"]
    assert not result.complete and result.scan == "incomplete"


@pytest.mark.parametrize(
    "args",
    [
        ("merge", *TARGET),
        ("push_branch", *TARGET, "--repo", "shop"),
        ("push_branch", *TARGET, "--workplace", "../shop"),
        ("push_branch", *TARGET, "--branch", "bad..name"),
        ("push_branch", *TARGET, "--branch", "-x"),
        ("push_branch", *TARGET, "--branch", "refs/heads/x"),
        ("push_branch", *TARGET, "--base", ""),
        ("push_branch", *TARGET, "--title-file", "app.py"),
        ("open_pr", *TARGET),
        ("open_pr", *TARGET, "--title-file", "missing.txt"),
        ("open_pr", *TARGET, "--title-file", "latin1.txt"),
    ],
)
def test_wrong_use_exits_2(repo, gh, args):
    (repo.path / "latin1.txt").write_bytes(b"caf\xe9")
    run(*args, "--online", exit_code=2)
    assert gh.calls == []


# --- Offline ---------------------------------------------------------------------------------


def test_offline_counts_against_the_local_base_and_calls_nothing(repo, gh, tmp_path):
    code, answer = check("open_pr", tmp_path, "--local-base", "origin/main")
    facts = answer["measurement"]
    assert code == 3 and gh.calls == []
    assert (facts["files"], facts["added"], facts["deleted"]) == (1, 2, 1)
    assert (facts["source"], facts["base_selector"]) == ("local", "origin/main")
    assert (facts["base"], facts["head"]) == (repo.oid("origin/main"), repo.oid("HEAD"))
    assert (facts["destination"], facts["open_pull_request"]) == ("unknown", "unknown")
    # What GitHub already has is not known, so an empty result is not a clean one.
    assert (facts["commits"], facts["scan"]) == (1, "incomplete")
    assert (facts["scan_coverage"], facts["findings"]) == ("incomplete", [])
    assert codes(answer) == {"offline", "base_assumed"}
    assert answer["decision"] is None


def test_offline_without_a_base_knows_no_size(repo, tmp_path):
    _, answer = check("push_branch", tmp_path)
    facts = answer["measurement"]
    assert (facts["files"], facts["added"], facts["fast_forward"]) == (None, None, None)
    # With nothing to leave out, the whole history counts as outgoing, .github included.
    assert codes(answer) == {"offline", "base_unknown", "protected_path"}
    assert facts["commits"] == 2


def test_the_text_output(repo, tmp_path):
    (tmp_path / "t").write_text("Fix the login\n")
    args = (*TARGET, "--local-base", "origin/main", "--title-file", str(tmp_path / "t"))
    assert run("open_pr", *args, exit_code=3).output.splitlines() == [
        "Preview · acme/shop · fix/login → main",
        "Title: Fix the login\\n",
        "1 file, about +2 −1 against local origin/main",
        "Outgoing commits: 1",
        "Secret scan: nothing found so far, but not everything was scanned",
        "Destination unknown",
        "incomplete: offline · GitHub was not asked; add --online for one read",
        "incomplete: base_assumed · what the local base holds was not scanned; "
        "GitHub may lack some of it",
        "Measurement incomplete · nothing was sent · exit 3",
    ]


def test_what_blocks_is_shown_first_and_counted_last(repo, gh, tmp_path):
    repo.commit("add", {"conf.txt": f"{SECRET}\n"})
    gh.says(repo.oid("main"))
    lines = run("push_branch", *TARGET, "--online", exit_code=0).output.splitlines()
    assert [line.split(" · ")[0] for line in lines[1:3]] == [
        "blocker: secret_found",
        "blocker: destination_absent",
    ]
    assert "2 files, about +3 −1 against GitHub's main" in lines
    assert "Secret scan: 1 added" in lines and "Fast-forward: unknown" in lines
    assert lines[-1] == "Measurement complete · nothing was sent · blockers: 2"
    assert sum("secret_found" in line for line in lines) == 1


def test_a_local_revision_named_github_is_not_a_read_of_github(repo, gh, tmp_path):
    repo.git("branch", "github", "origin/main")
    facts = check("open_pr", tmp_path, "--local-base", "github")[1]["measurement"]
    assert (facts["source"], facts["base_selector"]) == ("local", "github")
    gh.says(repo.oid("main"))
    facts = check("open_pr", tmp_path, "--online", "--local-base", "github")[1]["measurement"]
    assert (facts["source"], facts["base_selector"]) == ("github", None)


# --- Online ----------------------------------------------------------------------------------


@pytest.mark.parametrize("option", ["--branch", "--base", "--repo"])
def test_a_name_that_looks_like_a_secret_is_never_sent(repo, gh, tmp_path, option):
    value = f"acme/{SECRET}" if option == "--repo" else f"x/{SECRET}"
    gh.says(repo.oid("main"))
    code, answer = check("open_pr", tmp_path, "--online", *base_args(), option, value)
    facts = answer["measurement"]
    assert gh.calls == [] and code == 3
    assert {"target_not_checked", "secret_found"} <= codes(answer)
    assert "offline" not in codes(answer)
    assert effect(answer, "target_not_checked") == "incomplete"
    assert {finding["source"] for finding in facts["findings"]} == {"target"}
    assert (facts["destination"], facts["base_ref_state"]) == ("unknown", "unknown")
    assert facts["files"] == 1  # What is here is still measured.


def test_a_new_branch_is_complete_after_one_read(repo, gh, tmp_path):
    gh.says(repo.oid("main"))
    code, answer = check("open_pr", tmp_path, "--online", title="Private title")
    facts = answer["measurement"]
    assert code == 0 and answer["reasons"] == []
    assert (facts["source"], facts["destination"]) == ("github", "absent")
    assert (facts["base_ref_state"], facts["destination_oid"]) == ("present", None)
    assert (facts["scan"], facts["scan_coverage"]) == ("no_pattern_match", "complete")
    assert facts["counts"] == "estimate"
    assert facts["open_pull_request"] == "none"
    assert (facts["files"], facts["added"], facts["deleted"]) == (1, 2, 1)
    [call] = gh.calls
    args = call.split("\0")
    assert args[:4] == ["api", "graphql", "--hostname", "github.com"]
    assert "base=refs/heads/main" in args and "destination=refs/heads/fix/login" in args
    assert "mutation" not in call
    # gh would make requests of its own for these.
    assert gh.environment.read_text().split() == [
        "GH_NO_EXTENSION_UPDATE_NOTIFIER=1",
        "GH_NO_UPDATE_NOTIFIER=1",
        "GH_PROMPT_DISABLED=1",
        "GH_TELEMETRY=false",
    ]
    for private in ("Private title", "Because.", facts["head"], "shop\0--workplace"):
        assert private not in call


def test_an_existing_branch_or_request_blocks_opening(repo, gh, tmp_path):
    gh.says(repo.oid("main"), destination=repo.oid("main"), pulls=[False])
    code, answer = check("open_pr", tmp_path, "--online")
    assert code == 0
    assert codes(answer) == {"destination_exists", "pull_request_exists"}


def test_a_request_from_a_fork_with_the_same_branch_name_is_not_ours(repo, gh, tmp_path):
    gh.says(repo.oid("main"), pulls=[True])
    assert check("open_pr", tmp_path, "--online")[1]["reasons"] == []


def test_a_push_that_fast_forwards(repo, gh, tmp_path):
    gh.says(repo.oid("main"), destination=repo.oid("HEAD"))
    repo.commit("more", {"b.txt": "b\n"})
    code, answer = check("push_branch", tmp_path, "--online")
    facts = answer["measurement"]
    assert code == 0 and answer["reasons"] == []
    assert facts["fast_forward"] is True
    assert (facts["destination"], facts["destination_oid"]) == ("present", repo.oid("HEAD~1"))
    assert (facts["files"], facts["commits"]) == (2, 1)  # Two in the review, one still to send.


def test_a_push_that_does_not_fast_forward_is_a_blocker(repo, gh, tmp_path):
    old = repo.oid("HEAD")
    repo.git("commit", "-q", "--amend", "-m", "again")
    gh.says(repo.oid("main"), destination=old)
    code, answer = check("push_branch", tmp_path, "--online")
    assert code == 0 and answer["measurement"]["fast_forward"] is False
    assert codes(answer) == {"non_fast_forward"}


def test_a_push_to_a_branch_that_is_not_there_is_a_blocker(repo, gh, tmp_path):
    gh.says(repo.oid("main"))
    _, answer = check("push_branch", tmp_path, "--online")
    assert codes(answer) == {"destination_absent"}
    assert answer["measurement"]["fast_forward"] is None


def test_a_remote_tip_that_is_not_here_leaves_the_push_unknown(repo, gh, tmp_path):
    gh.says(repo.oid("main"), destination="1" * 40)
    code, answer = check("push_branch", tmp_path, "--online")
    assert code == 3 and answer["measurement"]["fast_forward"] is None
    assert codes(answer) == {"destination_not_local"}


def test_a_stale_tracking_ref_is_not_used_when_github_answers(repo, gh, tmp_path):
    stale = repo.oid("origin/main")
    repo.git("switch", "-q", "main")
    new = repo.commit("main moves", {"other.txt": "x\n"})
    repo.git("switch", "-q", "fix/login")
    repo.git("merge", "-q", "--no-edit", "main")
    assert repo.oid("origin/main") == stale
    _, offline = check("open_pr", tmp_path, "--local-base", "origin/main")
    assert offline["measurement"]["files"] == 2
    gh.says(new)
    code, online = check("open_pr", tmp_path, "--online", "--local-base", "origin/main")
    assert code == 0
    assert online["measurement"]["base"] == new
    assert online["measurement"]["files"] == 1  # Merged work of main is not ours.


def test_work_on_main_that_is_not_merged_is_not_counted_as_removed(repo, gh, tmp_path):
    repo.git("switch", "-q", "main")
    new = repo.commit("main moves", {"other.txt": "x\n"})
    repo.git("switch", "-q", "fix/login")
    gh.says(new)
    facts = check("open_pr", tmp_path, "--online")[1]["measurement"]
    assert (facts["files"], facts["added"], facts["deleted"]) == (1, 2, 1)


def test_a_github_base_that_is_not_here_falls_back_and_stays_incomplete(repo, gh, tmp_path):
    gh.says("2" * 40)
    code, answer = check("open_pr", tmp_path, "--online", "--local-base", "origin/main")
    assert code == 3
    assert codes(answer) == {"base_not_local", "base_assumed"}
    assert answer["measurement"]["source"] == "local"
    _, without = check("open_pr", tmp_path, "--online")
    assert without["measurement"]["files"] is None


def test_a_base_branch_that_is_not_on_github(repo, gh, tmp_path):
    gh.says(None)
    _, answer = check("open_pr", tmp_path, "--online")
    assert "base_absent" in codes(answer)
    assert answer["measurement"]["base_ref_state"] == "absent"


GOOD = {"nameWithOwner": "acme/shop", "base": None, "destination": None}
PULLS = {"nodes": [], "pageInfo": {"hasNextPage": False}}


def full_reply(without: str = "", **changes) -> str:
    """A reply that is right but for the one change."""
    repository = {**GOOD, "pullRequests": PULLS, **changes}
    repository.pop(without, None)
    return json.dumps({"data": {"repository": repository}})


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "[]",
        "null",
        '{"data": null}',
        '{"data": {"repository": null}}',
        json.dumps({"data": {"repository": GOOD}}),
        json.dumps({"data": {"repository": {"nameWithOwner": "acme/shop", "pullRequests": PULLS}}}),
        json.dumps({"data": {"repository": {**GOOD, "base": {}, "pullRequests": PULLS}}}),
        full_reply(base={"target": {"oid": "main"}}),
        full_reply(destination={"target": {"oid": None}}),
        full_reply(without="base"),
        full_reply(without="destination"),
        json.dumps(
            {"data": {"repository": {**GOOD, "base": {"target": {"oid": "x"}}, "pullRequests": {}}}}
        ),
        json.dumps({"data": {"repository": {**GOOD, "pullRequests": {"nodes": []}}}}),
        *(
            full_reply(pullRequests={**PULLS, "nodes": [{"isCrossRepository": value}]})
            for value in (None, "false", 0)
        ),
        *(
            full_reply(pullRequests={**PULLS, "pageInfo": {"hasNextPage": value}})
            for value in (None, "false", 0)
        ),
        *(full_reply(pullRequests={**PULLS, "nodes": value}) for value in ({}, "", None)),
    ],
)
def test_a_malformed_or_partial_reply_is_unknown_not_absent(repo, gh, tmp_path, reply):
    gh.reply_file.write_text(reply)
    code, answer = check("open_pr", tmp_path, "--online")
    assert code == 3 and "github_reply_invalid" in codes(answer)
    assert answer["measurement"]["destination"] == "unknown"
    assert answer["measurement"]["open_pull_request"] == "unknown"
    assert len(gh.calls) == 1


def test_a_failed_read_is_unknown_even_with_a_full_reply(repo, gh, tmp_path):
    gh.says(repo.oid("main"))
    gh.exit_file.write_text("1")
    _, answer = check("open_pr", tmp_path, "--online")
    assert "github_read_failed" in codes(answer)
    assert answer["measurement"]["destination"] == "unknown"


def test_a_reply_with_errors_is_unknown(repo, gh, tmp_path):
    gh.says(repo.oid("main"))
    reply = {**json.loads(gh.reply_file.read_text()), "errors": [{"message": "partial"}]}
    gh.reply_file.write_text(json.dumps(reply))
    assert "github_read_failed" in codes(check("open_pr", tmp_path, "--online")[1])


def test_another_repository_or_a_cut_off_list_is_unknown(repo, gh, tmp_path):
    gh.says(repo.oid("main"), name="acme/renamed")
    assert "repository_mismatch" in codes(check("open_pr", tmp_path, "--online")[1])
    gh.says(repo.oid("main"), pulls=[True], more=True)
    code, answer = check("open_pr", tmp_path, "--online")
    assert code == 3 and codes(answer) == {"github_truncated"}
    assert answer["measurement"]["open_pull_request"] == "unknown"


def test_an_endless_reply_is_not_read(repo, gh, tmp_path):
    gh.reply_file.write_text(" " * (1024 * 1024 + 1))
    _, answer = check("open_pr", tmp_path, "--online")
    assert "github_unavailable" in codes(answer)


def test_without_gh_the_target_is_unknown(repo, tmp_path, monkeypatch):
    only_git = tmp_path / "only-git"
    only_git.mkdir()
    git = subprocess.run(["which", "git"], capture_output=True, text=True, check=True).stdout
    (only_git / "git").symlink_to(git.strip())
    monkeypatch.setenv("PATH", str(only_git))
    assert "github_unavailable" in codes(check("push_branch", tmp_path, "--online")[1])


# --- What counts as the change ---------------------------------------------------------------


def base_args() -> tuple[str, ...]:
    return ("--local-base", "origin/main")


def test_a_rename_keeps_both_names_and_protects_either_side(repo, tmp_path):
    repo.git("mv", ".github/ci.yml", "moved.yml")
    repo.commit("out", {})
    _, answer = check("open_pr", tmp_path, *base_args())
    facts = answer["measurement"]
    assert (facts["files"], facts["added"]) == (2, 2)  # The rename adds no line.
    assert facts["protected_paths"] == [".github/ci.yml"]
    assert "protected_path" in codes(answer)
    repo.git("reset", "-q", "--hard", "origin/main")
    repo.git("mv", "app.py", ".github/app.py")
    repo.commit("in", {})
    facts = check("open_pr", tmp_path, *base_args())[1]["measurement"]
    assert facts["protected_paths"] == [".github/app.py"]


def test_the_change_itself_protects_the_old_name_of_a_rename(repo):
    # The history scan reports it too; this is the count's own list.
    repo.git("mv", ".github/ci.yml", "moved.yml")
    head = repo.commit("out", {})
    with git_facts.LocalRepository(str(repo.path)) as reader:
        diff = reader.measure_review_diff(repo.oid("main"), head)
    assert diff.protected == (".github/ci.yml",)


def test_local_settings_and_attributes_do_not_change_the_counts(repo, tmp_path):
    repo.git("mv", ".github/ci.yml", "moved.yml")
    repo.commit("more", {"b.txt": "b\n"})
    expected = check("open_pr", tmp_path, *base_args())
    (repo.path / ".git" / "info" / "attributes").write_text("* -diff\n")
    (repo.path / ".gitattributes").write_text("* -diff\n")  # Not committed.
    (repo.home / ".gitattributes").write_text("* -diff\n")
    (repo.home / ".gitconfig").write_text(
        f"[core]\n  attributesFile = {repo.home}/.gitattributes\n[diff]\n  renames = false\n"
    )
    repo.git("config", "diff.renameLimit", "1")
    repo.git("config", "diff.algorithm", "patience")
    repo.git("config", "diff.ignoreSubmodules", "all")
    assert "-\t-" in repo.git("diff-tree", "-r", "--numstat", "origin/main", "HEAD")
    assert check("open_pr", tmp_path, *base_args()) == expected
    assert expected[1]["measurement"]["added"] == 3


def test_committed_attributes_count_as_they_do_on_github(repo, tmp_path):
    repo.commit("generated", {".gitattributes": "*.py -diff\n"})
    (repo.path / ".gitattributes").unlink()
    _, answer = check("open_pr", tmp_path, *base_args())
    assert answer["measurement"]["uncounted_paths"] == ["app.py"]
    assert "lines_unknown" in codes(answer)


def test_a_reached_rename_limit_is_said(repo, tmp_path, monkeypatch):
    lines = "".join(f"line {number}\n" for number in range(20))
    repo.git("switch", "-q", "main")
    repo.commit("three", {f"{name}.txt": f"{name}\n{lines}" for name in "abc"})
    repo.git("push", "-q", "origin", "main")
    repo.git("switch", "-q", "-c", "renames")
    repo.commit(
        "rename and edit",
        {f"{name}.txt": None for name in "abc"}
        | {f"new-{name}.txt": f"{name}\n{lines}edited\n" for name in "abc"},
    )
    _, answer = check("open_pr", tmp_path, *base_args())
    assert answer["measurement"]["files"] == 3 and "rename_limit" not in codes(answer)
    monkeypatch.setattr(git_facts, "RENAME_LIMIT", 1)
    _, answer = check("open_pr", tmp_path, *base_args())
    assert effect(answer, "rename_limit") == "incomplete"


def test_a_diff_driver_in_the_user_settings_does_not_change_the_counts(repo, tmp_path):
    repo.commit("attributes", {".gitattributes": "*.py diff=custom\n"})
    (repo.home / ".gitconfig").write_text('[diff "custom"]\n  binary = true\n')
    assert "-\t-" in repo.git("diff-tree", "-r", "--numstat", "origin/main", "HEAD")
    facts = check("open_pr", tmp_path, *base_args())[1]["measurement"]
    assert (facts["added"], facts["uncounted_paths"]) == (3, [])


def test_a_submodule_counts_as_a_file_and_its_content_is_not_read(repo, gh, tmp_path):
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},lib")
    repo.git("commit", "-q", "-m", "add a submodule")
    gh.says(repo.oid("main"))
    code, answer = check("open_pr", tmp_path, "--online")
    assert code == 0 and answer["reasons"] == []
    assert answer["measurement"]["files"] == 2


def test_a_linked_worktree_reads_the_same(repo, tmp_path, monkeypatch, leak):
    expected = check("open_pr", tmp_path, *base_args())
    repo.git("worktree", "add", "-q", "--detach", str(tmp_path / "linked"), "fix/login")
    monkeypatch.chdir(tmp_path / "linked")
    assert check("open_pr", tmp_path, *base_args()) == expected


def test_a_github_change_that_was_undone_is_still_reported(repo, tmp_path):
    repo.commit("change ci", {".github/ci.yml": "on: pull_request\n"})
    repo.commit("undo", {".github/ci.yml": "on: push\n"})
    facts = check("open_pr", tmp_path, *base_args())[1]["measurement"]
    assert facts["files"] == 1 and facts["protected_paths"] == [".github/ci.yml"]


def test_a_github_change_merged_from_main_is_not_ours(repo, gh, tmp_path):
    repo.git("switch", "-q", "main")
    new = repo.commit("ci on main", {".github/ci.yml": "on: pull_request\n"})
    repo.git("switch", "-q", "fix/login")
    repo.git("merge", "-q", "--no-edit", "main")
    gh.says(new)
    assert check("open_pr", tmp_path, "--online")[1]["reasons"] == []


def test_a_change_made_inside_a_merge_is_ours(repo, gh, tmp_path):
    repo.git("switch", "-q", "main")
    new = repo.commit("main moves", {"other.txt": "x\n"})
    repo.git("switch", "-q", "fix/login")
    repo.git("merge", "-q", "--no-commit", "main")
    repo.commit("merge", {".github/ci.yml": f"key: {SECRET}\n"})
    repo.commit("undo", {".github/ci.yml": "on: push\n"})
    gh.says(new)
    _, answer = check("open_pr", tmp_path, "--online")
    assert codes(answer) == {"secret_found", "protected_path"}
    [finding] = answer["measurement"]["findings"]
    assert (finding["path"], finding["commit"]) == (".github/ci.yml", repo.oid("HEAD~1"))


def test_unusual_path_bytes_are_counted_and_escaped(repo, tmp_path):
    names = [b"new\nline", b"tab\there", b"\xff\xfe", b'"quote"', b" lead"]
    for name in names:
        with open(os.path.join(os.fsencode(repo.path), name), "wb") as file:
            file.write(b"\0binary")
    repo.commit("odd names", {})
    result = run("push_branch", *TARGET, *base_args(), "--json", exit_code=3)
    facts = json.loads(result.stdout)["measurement"]
    assert facts["files"] == 1 + len(names)
    assert set(facts["uncounted_paths"]) == {
        "new\\nline",
        "tab\\there",
        "\\udcff\\udcfe",
        '"quote"',
        " lead",
    }


def test_a_binary_file_has_no_line_count_and_is_not_zero(repo, tmp_path):
    repo.commit("image", {"image.bin": b"\0\1\2"})
    code, answer = check("open_pr", tmp_path, *base_args())
    facts = answer["measurement"]
    assert code == 3
    assert (facts["files"], facts["added"], facts["deleted"]) == (2, None, None)
    assert facts["uncounted_paths"] == ["image.bin"]
    assert {"lines_unknown", "content_opaque"} <= codes(answer)
    assert facts["scan"] == "incomplete"
    assert "2 files, lines unknown" in run("push_branch", *TARGET, *base_args()).output


@pytest.mark.parametrize(
    "content",
    ["version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 9\n", b"caf\xe9\n"],
    ids=["lfs-pointer", "latin-1"],
)
def test_content_that_a_text_scan_does_not_cover_is_incomplete(repo, tmp_path, content):
    repo.commit("data", {"data": content})
    _, answer = check("open_pr", tmp_path, *base_args())
    assert "content_opaque" in codes(answer)
    assert answer["measurement"]["scan"] == "incomplete"


# --- Secrets ---------------------------------------------------------------------------------


def outputs(*args: str) -> str:
    return run(*args).output + run(*args, "--json").output


def test_a_secret_that_a_later_commit_removed_is_found_where_it_was_added(repo, gh, tmp_path):
    added = repo.commit("add config", {"conf/app.env": f"a\nid = {SECRET}\n"})
    repo.commit("remove it", {"conf/app.env": None})
    gh.says(repo.oid("main"), destination=repo.oid("main"))
    code, answer = check("push_branch", tmp_path, "--online")
    facts = answer["measurement"]
    assert code == 0 and facts["files"] == 1  # The change itself looks clean.
    assert facts["scan"] == "pattern_found" and codes(answer) == {"secret_found"}
    assert facts["findings"] == [
        {
            "pattern": "aws_access_key",
            "source": "file",
            "commit": added,
            "path": "conf/app.env",
            "line": 2,
        }
    ]
    assert SECRET not in outputs("push_branch", *TARGET, "--online")


def test_each_commit_that_adds_a_secret_is_named_and_no_other(repo, tmp_path):
    first = repo.commit("add", {"a.txt": f"{SECRET}\n"})
    repo.commit("edit another line", {"a.txt": f"{SECRET}\nmore\n"})
    repo.commit("remove", {"a.txt": None})
    again = repo.commit("again", {"b.txt": f"{SECRET}\n"})
    facts = check("push_branch", tmp_path, *base_args())[1]["measurement"]
    assert [(f["commit"], f["path"]) for f in facts["findings"]] == [
        (first, "a.txt"),
        (again, "b.txt"),
    ]
    assert facts["matches_before"] == 0


KEY = "-----BEGIN " + "PRIVATE KEY-----\n{}\n-----END " + "PRIVATE KEY-----\n"
SPLIT = "pass" + "word:\n  hunter2hunter2\n"


@pytest.fixture
def scan(repo, gh, tmp_path):
    """Put ``base`` on main, then commit each version; return the facts of an online check."""

    def scan(base: dict, *versions: dict) -> dict:
        repo.git("switch", "-q", "main")
        repo.commit("base", base)
        repo.git("switch", "-q", "-C", "fix/login")
        for version in versions:
            repo.commit("change", version)
        gh.says(repo.oid("main"))
        return check("open_pr", tmp_path, "--online")[1]["measurement"]

    return scan


@pytest.mark.parametrize(
    "base, version",
    [
        (f"one\n{SECRET}\n", f"new line\none\n{SECRET}\n"),
        (f"{SPLIT}end\n", f"start\n{SPLIT}"),
        (KEY.format("abc"), "start\n" + KEY.format("abc")),
        (f"[a]\n{SECRET}\n[b]\nb\n[c]\n", f"[a]\n[b]\nb\n[c]\n{SECRET}\n"),
    ],
    ids=["one-line", "two-lines", "key", "moved-within-the-file"],
)
def test_a_match_that_was_there_before_is_only_counted(scan, base, version):
    facts = scan({"a.txt": base}, {"a.txt": version})
    assert facts["findings"] == [] and facts["matches_before"] == 1
    assert facts["scan"] == "no_pattern_match"
    output = run("push_branch", *TARGET, "--online").output
    assert "Secret scan: no pattern match; matches that were there before: 1\n" in output


@pytest.mark.parametrize(
    "base, version, line",
    [
        (f"id {SECRET}\n", f"my id {SECRET}\n", 1),
        (f"{SECRET}\n", f"{SECRET}\n{SECRET}\n", 2),
        (f"[a]\n{SECRET}\n[b]\n", f"[a]\n{SECRET}\n[b]\n{SECRET}\n", 4),
        (f"[a]\n{SECRET}\n[b]\n", f"{SECRET}\n[a]\n[b]\n{SECRET}\n", 4),
        (SPLIT.replace("pass", "x"), SPLIT, 1),
        (SPLIT, SPLIT.replace("hunter2", "hunter3"), 1),
        (KEY.format("abc"), KEY.format("abd"), 1),
    ],
    ids=[
        "edited-line",
        "second-copy",
        "copy-elsewhere",
        "moved-and-copied",
        "first-line-edited",
        "second-line-edited",
        "key-body",
    ],
)
def test_a_match_whose_lines_changed_is_added(scan, base, version, line):
    facts = scan({"a.txt": base}, {"a.txt": version})
    assert [(f["path"], f["line"]) for f in facts["findings"]] == [("a.txt", line)]


def test_a_known_match_at_a_new_path_is_added(scan):
    facts = scan({"a.txt": f"{SECRET}\n"}, {"a.txt": None, "b.txt": f"{SECRET}\n"})
    assert [f["path"] for f in facts["findings"]] == ["b.txt"]


def test_a_match_is_counted_once_over_many_commits(scan):
    old = f"{SECRET}\n"
    versions = [{"a.txt": f"{old}{end}"} for end in ("x\n", "y\n", "", "z\n")]
    facts = scan({"a.txt": old}, *versions)
    assert (facts["findings"], facts["matches_before"]) == ([], 1)


def test_a_match_is_counted_once_over_two_branches(repo, scan, tmp_path):
    lines = "".join(f"{number}\n" for number in range(20))
    scan({"a.txt": f"{lines}{SECRET}\n{lines}"}, {"a.txt": f"top\n{lines}{SECRET}\n{lines}"})
    repo.git("switch", "-q", "-c", "other", "main")
    repo.commit("end", {"a.txt": f"{lines}{SECRET}\n{lines}end\n"})
    repo.git("merge", "-q", "--no-edit", "fix/login")
    facts = check("open_pr", tmp_path, "--online")[1]["measurement"]
    assert facts["commits"] == 3  # Two edits and the merge.
    assert (facts["findings"], facts["matches_before"]) == ([], 1)


def test_a_file_name_that_was_there_before_is_only_counted(scan):
    name = f"{SECRET}.txt"
    facts = scan({name: "x\n"}, {name: "y\n"}, {name: "z\n"})
    assert (facts["findings"], facts["matches_before"]) == ([], 1)


def test_an_earlier_version_that_cannot_be_read_hides_nothing(scan, monkeypatch):
    monkeypatch.setattr(git_facts, "MAX_OBJECT_BYTES", 1000)
    facts = scan({"a.txt": f"{SECRET}\n" + "x\n" * 600}, {"a.txt": f"{SECRET}\n"})
    assert [f["path"] for f in facts["findings"]] == ["a.txt"]


def test_a_cut_off_list_of_commits_hides_nothing(repo, scan, monkeypatch):
    # The first commit adds the secret and is not listed. The last one restores its version.
    versions = [{"a.txt": f"{SECRET}\n{end}"} for end in ("", "x\n", "")]
    monkeypatch.setattr(git_facts, "MAX_COMMITS", 2)
    facts = scan({"b.txt": "b\n"}, *versions)
    assert facts["scan_coverage"] == "incomplete" and facts["commits"] is None
    assert [f["commit"] for f in facts["findings"]] == [repo.oid("HEAD~1")]


def test_a_secret_added_while_a_conflict_is_solved(repo, gh, tmp_path):
    repo.git("switch", "-q", "main")
    new = repo.commit("main moves", {"app.py": f"{SECRET}\nmain\n"})
    repo.git("switch", "-q", "fix/login")
    repo.git("merge", "-q", "--no-commit", "main", check=False)
    merge = repo.commit("merge", {"app.py": f"{SECRET}\nboth {OTHER_SECRET}\n"})
    gh.says(new)
    facts = check("open_pr", tmp_path, "--online")[1]["measurement"]
    assert [(f["pattern"], f["commit"]) for f in facts["findings"]] == [("github_pat", merge)]
    assert facts["matches_before"] == 1


def test_every_matching_line_is_listed(repo, tmp_path):
    repo.commit("two", {"a.txt": f"{SECRET}\nfine\n{OTHER_SECRET}\n"})
    findings = check("push_branch", tmp_path, *base_args())[1]["measurement"]["findings"]
    assert [(f["pattern"], f["line"]) for f in findings] == [
        ("aws_access_key", 1),
        ("github_pat", 3),
    ]


def test_a_match_over_two_lines_has_its_first_line(repo, tmp_path):
    repo.commit("split", {"a.txt": "pass" + "word:\n  hunter2hunter2\n"})
    [finding] = check("push_branch", tmp_path, *base_args())[1]["measurement"]["findings"]
    assert (finding["pattern"], finding["line"]) == ("secret_assignment", 1)


def test_a_secret_in_a_commit_message_or_a_file_name(repo, tmp_path):
    commit = repo.commit(f"use {SECRET}", {f"{OTHER_SECRET}.txt": b"\0"})
    _, answer = check("push_branch", tmp_path, *base_args())
    found = {(f["pattern"], f["source"], f["commit"]) for f in answer["measurement"]["findings"]}
    assert found == {("aws_access_key", "commit", commit), ("github_pat", "file_name", commit)}
    shown = outputs("push_branch", *TARGET, *base_args())
    assert SECRET not in shown and OTHER_SECRET not in shown


def test_a_secret_in_the_title_the_text_or_a_name(repo, tmp_path):
    (tmp_path / "t").write_text(f"Use {SECRET}")
    (tmp_path / "b").write_text(f"one\ntwo {OTHER_SECRET}\n")
    args = ["open_pr", *TARGET, *base_args(), "--branch", f"x/{SECRET}"]
    args += ["--title-file", str(tmp_path / "t"), "--body-file", str(tmp_path / "b")]
    facts = json.loads(run(*args, "--json", exit_code=3).stdout)["measurement"]
    assert [(f["source"], f["pattern"], f["line"]) for f in facts["findings"]] == [
        ("target", "aws_access_key", None),
        ("title", "aws_access_key", 1),
        ("body", "github_pat", 2),
    ]
    shown = outputs(*args)
    assert SECRET not in shown and OTHER_SECRET not in shown
    assert "Title: [hidden" in shown


def test_control_characters_never_reach_the_terminal(repo, tmp_path):
    (tmp_path / "t").write_text("a\x1b[2Jb\u202ec\nd")
    args = ("open_pr", *TARGET, "--title-file", str(tmp_path / "t"))
    assert "Title: a\\x1b[2Jb\\u202ec\\nd" in run(*args).output


def test_long_lists_of_matches_say_how_many_are_left_out(repo, tmp_path):
    repo.commit("many", {"a.txt": f"{SECRET}\n" * 23})
    output = run("push_branch", *TARGET, *base_args()).output
    assert output.count("Secret pattern") == 20 and "3 more matches" in output


# --- Repositories that hide something --------------------------------------------------------


@pytest.fixture
def leak(repo) -> str:
    """A secret in an outgoing commit that the final change doesn't show."""
    added = repo.commit("add", {"conf.txt": f"{SECRET}\n"})
    repo.commit("remove", {"conf.txt": None})
    return added


def assert_leak_found(tmp_path: Path, leak: str) -> dict:
    _, answer = check("push_branch", tmp_path, *base_args())
    assert [f["commit"] for f in answer["measurement"]["findings"]] == [leak]
    return answer


def test_a_graft_does_not_hide_a_commit(repo, tmp_path, leak):
    grafts = repo.path / ".git" / "info" / "grafts"
    grafts.write_text(f"{repo.oid('HEAD')} {repo.oid('origin/main')}\n")
    assert leak not in repo.git("rev-list", "HEAD")
    assert_leak_found(tmp_path, leak)


def test_a_replace_ref_does_not_hide_a_commit(repo, tmp_path, leak):
    repo.git("replace", "--graft", "HEAD", "origin/main")
    assert leak not in repo.git("rev-list", "HEAD")
    assert_leak_found(tmp_path, leak)


@pytest.mark.parametrize("trick", ["graft", "replace"])
@pytest.mark.parametrize("name", ["HEAD~1", "HEAD", "fix/login", "fix/login~1", "v1", "v1~1"])
def test_a_name_is_looked_up_without_grafts_and_replace_refs(repo, tmp_path, trick, name):
    # Three commits: the trick makes the first one the parent of the last one.
    repo.commit("third", {"b.txt": "b\n"})
    repo.git("tag", "-a", "-m", "one", "v1")
    middle, last, first = repo.oid("HEAD~1"), repo.oid("HEAD"), repo.oid("main")
    if trick == "graft":
        (repo.path / ".git" / "info" / "grafts").write_text(f"{last} {first}\n")
    else:
        repo.git("replace", "--graft", last, first)
    assert repo.oid("HEAD~1") == first  # The trick works on plain git.
    expected = middle if name.endswith("~1") else last
    facts = check("push_branch", tmp_path, "--head", name, "--local-base", "main")[1]["measurement"]
    assert facts["head"] == expected
    facts = check("push_branch", tmp_path, "--local-base", name)[1]["measurement"]
    assert facts["base"] == expected


def test_a_replaced_tag_still_names_its_own_commit(repo, tmp_path):
    repo.git("tag", "-a", "-m", "one", "one", "HEAD")
    repo.git("tag", "-a", "-m", "two", "two", "origin/main")
    repo.git("replace", repo.oid("one"), repo.oid("two"))
    assert repo.oid("one^{commit}") == repo.oid("origin/main")
    _, answer = check("push_branch", tmp_path, "--head", "one", *base_args())
    assert answer["measurement"]["head"] == repo.oid("HEAD")


def test_a_shallow_clone_knows_no_size_but_still_scans(repo, tmp_path, leak, monkeypatch):
    shallow = Repo(tmp_path / "shallow", repo.home)
    shallow.path.mkdir()
    source = f"file://{repo.path}"
    shallow.git("clone", "-q", "--depth", "2", "-b", "fix/login", source, ".")
    monkeypatch.chdir(shallow.path)
    _, answer = check("push_branch", tmp_path, "--local-base", "HEAD~1")
    assert effect(answer, "history_shallow") == "incomplete"
    assert answer["measurement"]["files"] is None
    _, answer = check("push_branch", tmp_path)
    assert answer["measurement"]["scan"] == "pattern_found"


def test_a_shallow_clone_never_says_no_pattern_match(repo, gh, tmp_path, monkeypatch):
    shallow = Repo(tmp_path / "shallow", repo.home)
    shallow.path.mkdir()
    shallow.git("clone", "-q", "--depth", "1", "-b", "fix/login", f"file://{repo.path}", ".")
    monkeypatch.chdir(shallow.path)
    gh.says(None, destination=repo.oid("HEAD"))
    for extra in ((), ("--online",)):
        facts = check("push_branch", tmp_path, *extra)[1]["measurement"]
        assert facts["findings"] == []
        assert (facts["scan"], facts["scan_coverage"]) == ("incomplete", "incomplete")


def test_a_shallow_clone_can_show_a_fast_forward_but_not_deny_one(repo, gh, tmp_path, monkeypatch):
    repo.commit("more", {"b.txt": "b\n"})
    shallow = Repo(tmp_path / "shallow", repo.home)
    shallow.path.mkdir()
    shallow.git("clone", "-q", "--depth", "2", "-b", "fix/login", f"file://{repo.path}", ".")
    shallow.git("fetch", "-q", "--depth", "1", "origin", "main")
    monkeypatch.chdir(shallow.path)
    gh.says(None, destination=repo.oid("HEAD~1"))
    assert check("push_branch", tmp_path, "--online")[1]["measurement"]["fast_forward"] is True
    gh.says(None, destination=repo.oid("main"))
    _, answer = check("push_branch", tmp_path, "--online")
    assert answer["measurement"]["fast_forward"] is None
    assert "non_fast_forward" not in codes(answer)


def test_missing_objects_are_not_fetched_and_leave_the_scan_incomplete(
    repo, tmp_path, leak, monkeypatch
):
    repo.git("config", "uploadpack.allowFilter", "true")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    partial = Repo(tmp_path / "partial", repo.home)
    partial.path.mkdir()
    source = f"file://{repo.path}"
    partial.git("clone", "-q", "--filter=blob:none", "-b", "fix/login", source, ".")
    monkeypatch.chdir(partial.path)
    before = snapshot(partial.path)
    _, answer = check("push_branch", tmp_path, "--local-base", "HEAD~3")
    assert "objects_missing" in codes(answer)
    assert answer["measurement"]["scan"] == "incomplete"
    assert snapshot(partial.path) == before


def test_a_lost_tree_is_a_failed_read_not_an_empty_one(repo, tmp_path):
    tree = repo.oid("HEAD^{tree}")
    (repo.path / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    _, answer = check("push_branch", tmp_path, *base_args())
    assert "git_failed" in codes(answer)
    assert (answer["measurement"]["files"], answer["measurement"]["commits"]) == (None, None)


@pytest.mark.parametrize(
    "limit, value, reason",
    [
        ("MAX_COMMITS", 1, "scan_limit"),
        ("MAX_OUTPUT_BYTES", 2_000, "scan_limit"),
        ("MAX_OBJECT_BYTES", 8, "scan_limit"),
        ("MAX_TOTAL_BYTES", 8, "scan_limit"),
        ("MAX_TOTAL_BYTES", 300, "scan_limit"),  # Each object fits, but not all together.
        ("GIT_TIMEOUT_SECONDS", 0.0, "repository_unreadable"),
    ],
)
def test_a_reached_limit_is_said(repo, tmp_path, monkeypatch, limit, value, reason):
    repo.commit("more", {f"{number}.txt": "0123456789\n" for number in range(20)})
    if limit != "GIT_TIMEOUT_SECONDS":
        assert reason not in codes(check("push_branch", tmp_path, *base_args())[1])
        monkeypatch.setattr(git_facts, limit, value)
        _, answer = check("push_branch", tmp_path, *base_args())
    else:
        monkeypatch.setattr(git_facts, "is_branch_name", lambda name: True)
        monkeypatch.setattr(git_facts, limit, value)
        _, answer = check("push_branch", tmp_path, *base_args())
    assert reason in codes(answer) and answer["measurement"]["scan"] == "incomplete"
    if limit == "MAX_COMMITS":
        assert answer["measurement"]["commits"] is None


def test_small_batches_read_the_same_content(repo, tmp_path, monkeypatch):
    repo.commit("more", {f"{n}.txt": f"{n} {SECRET}\n" for n in range(5)})
    expected = check("push_branch", tmp_path, *base_args())
    calls = []
    real = git_facts.run_git
    monkeypatch.setattr(
        git_facts, "run_git", lambda args, **kwargs: calls.append(args) or real(args, **kwargs)
    )
    monkeypatch.setattr(git_facts, "_BATCH_BYTES", 1)
    assert check("push_branch", tmp_path, *base_args()) == expected
    assert len([args for args in calls if tuple(args) == ("cat-file", "--batch")]) == 8
    assert len(expected[1]["measurement"]["findings"]) == 5


def test_an_ambiguous_or_unknown_revision_is_not_guessed(repo, tmp_path):
    _, answer = check("push_branch", tmp_path, "--head", "nowhere", *base_args())
    assert "revision_not_found" in codes(answer) and answer["measurement"]["head"] is None
    _, answer = check("push_branch", tmp_path, "--head", "--all", *base_args())
    assert "revision_not_found" in codes(answer)
    repo.git("tag", "origin/main", "HEAD")
    repo.git("config", "core.warnAmbiguousRefs", "false")
    _, answer = check("push_branch", tmp_path, *base_args())
    assert "revision_ambiguous" in codes(answer) and answer["measurement"]["files"] is None


def test_a_listing_that_was_cut_off_is_a_failed_read():
    assert git_facts._fields(b"") == [] and git_facts._fields(b"a\0b\0") == [b"a", b"b"]
    with pytest.raises(Unmeasured, match="git_failed"):
        git_facts._fields(b"a\0b")


@pytest.mark.parametrize("selector", ["", "-x", "--all", "a\nb", "a\0b"])
def test_a_revision_that_could_be_an_option_never_reaches_git(repo, monkeypatch, selector):
    monkeypatch.setattr(git_facts, "run_git", lambda *args, **kwargs: pytest.fail("git ran"))
    with git_facts.LocalRepository(str(repo.path)) as reader:
        with pytest.raises(Unmeasured, match="revision_not_found"):
            reader.resolve_head(selector)


def test_unrelated_or_criss_cross_histories_have_no_size(repo, tmp_path):
    repo.git("switch", "-q", "--orphan", "alone")
    repo.commit("alone", {"z": "z\n"})
    _, answer = check("push_branch", tmp_path, *base_args())
    assert "merge_base_unclear" in codes(answer) and answer["measurement"]["files"] is None
    assert answer["measurement"]["commits"] == 1  # The scan doesn't need a size.

    repo.git("switch", "-q", "-c", "left", "main")
    left = repo.commit("left", {"left": "l\n"})
    repo.git("switch", "-q", "-c", "right", "main")
    right = repo.commit("right", {"right": "r\n"})
    repo.git("merge", "-q", "--no-edit", left)
    repo.git("switch", "-q", "left")
    repo.git("merge", "-q", "--no-edit", right)
    _, answer = check("push_branch", tmp_path, "--local-base", "right")
    assert "merge_base_unclear" in codes(answer) and answer["measurement"]["files"] is None


def test_outside_a_repository(repo, tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    _, answer = check("push_branch", tmp_path)
    assert "repository_unreadable" in codes(answer)


# --- A check changes nothing -----------------------------------------------------------------


def snapshot(root: Path) -> dict[str, tuple]:
    """Every file and folder below ``root``, .git included: mode, time and content."""
    seen = {}
    for path in [root, *root.rglob("*")]:
        stat = path.lstat()
        content = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        seen[str(path)] = (stat.st_mode, stat.st_mtime_ns, stat.st_ino, content)
    return seen


def test_a_check_changes_nothing_and_runs_no_repository_program(repo, gh, tmp_path, leak):
    marker = tmp_path / "ran"
    script = tmp_path / "program"
    script.write_text(f'#!/bin/sh\necho "$0 $*" >> "{marker}"\ncat "$1" 2>/dev/null\n')
    script.chmod(0o755)
    hook = repo.path / ".git" / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(script.read_text())
    hook.chmod(0o755)
    for key in ("core.fsmonitor", "diff.external", "diff.x.command", "diff.x.textconv"):
        repo.git("config", key, str(script))
    (repo.path / ".git" / "info" / "attributes").write_text("* diff=x\n")
    (repo.path / "app.py").write_text("not committed\n")
    (repo.path / "untracked").write_text("x\n")
    os.utime(repo.path / ".github" / "ci.yml", (1, 1))  # A stale index entry, tempting to refresh.
    home = snapshot(repo.home)
    gh.says(repo.oid("main"), destination=repo.oid("HEAD~2"))
    marker.unlink(missing_ok=True)
    before = snapshot(repo.path)
    code, answer = check("push_branch", tmp_path, "--online", *base_args())
    check("open_pr", tmp_path, *base_args())
    assert code == 0 and answer["measurement"]["files"] == 1
    assert snapshot(repo.path) == before
    assert snapshot(repo.home) == home
    assert not marker.exists()
    assert sorted(path.name for path in Path(gh.log).parent.iterdir()) == [
        "environment",
        "exit",
        "gh",
        "log",
        "reply",
    ]


def test_no_transport_is_allowed_even_one_called_none(repo, tmp_path, monkeypatch):
    # As with a git that does not know GIT_NO_LAZY_FETCH and fetches a missing object by itself.
    monkeypatch.delitem(git_facts._ENVIRONMENT, "GIT_NO_LAZY_FETCH")
    programs, marker = tmp_path / "programs", tmp_path / "ran"
    programs.mkdir()
    (programs / "git-remote-none").write_text(f'#!/bin/sh\necho ran > "{marker}"\n')
    (programs / "git-remote-none").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    repo.git("config", "remote.origin.url", "none::x")
    repo.git("config", "remote.origin.promisor", "true")
    repo.git("config", "extensions.partialClone", "origin")
    repo.git("config", "core.repositoryFormatVersion", "1")
    subprocess.run(
        ["git", "cat-file", "-e", "3" * 40], env={**os.environ, "GIT_ALLOW_PROTOCOL": "none"}
    )
    assert marker.exists()  # The trap works.
    marker.unlink()
    check("push_branch", tmp_path, "--head", "3" * 40, *base_args())
    assert not marker.exists()


def test_the_temporary_folder_is_removed_and_a_failure_is_said(repo, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(git_facts.tempfile, "tempdir", str(scratch))
    with git_facts.LocalRepository(str(repo.path)) as reader:
        assert reader.has_commit(repo.oid("HEAD"))
        assert len(list(scratch.iterdir())) == 1
    assert list(scratch.iterdir()) == []

    def full(self, text):
        raise OSError("no space")

    monkeypatch.setattr(git_facts.Path, "write_text", full)
    result = run("push_branch", *TARGET, *base_args(), "--json", exit_code=3)
    assert "git_failed" in codes(json.loads(result.stdout))
    assert list(scratch.iterdir()) == []


def test_every_git_call_is_a_known_read_with_the_safe_settings(repo, tmp_path, monkeypatch):
    calls = []
    real = git_facts.run_git

    def spy(args, **kwargs):
        calls.append((list(args), list(kwargs.get("prefix", ())), kwargs["env"]))
        return real(args, **kwargs)

    monkeypatch.setattr(git_facts, "run_git", spy)
    monkeypatch.setenv("GIT_DIR", "/nowhere")
    check("push_branch", tmp_path, *base_args())
    reads = {"rev-parse", "cat-file", "merge-base", "rev-list", "diff-tree", "check-ref-format"}
    assert {args[0] for args, _, _ in calls} <= reads
    for args, prefix, env in calls:
        # Only names are looked up in the repository; all else runs in the borrowed folder.
        here = args[0] in ("rev-parse", "check-ref-format")
        assert ("GIT_DIR" not in env) if here else env["GIT_DIR"] != "/nowhere"
        if not here:
            assert (env["GIT_CONFIG_NOSYSTEM"], env["GIT_ATTR_NOSYSTEM"]) == ("1", "1")
        if args[0] == "check-ref-format":
            continue
        assert prefix[prefix.index("-c") :] == [
            *("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"),
            *("-c", "core.commitGraph=false", "-c", "core.warnAmbiguousRefs=true"),
            *("-c", "core.attributesFile=/dev/null"),
        ]
        assert env["GIT_ALLOW_PROTOCOL"] == "" and env["GIT_NO_LAZY_FETCH"] == "1"
        if args[0] == "diff-tree":
            assert "--no-ext-diff" in args
