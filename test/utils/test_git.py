"""The shared never-raises git runner: one test per hardening parameter.

Most tests put a fake ``git`` on ``PATH`` that reports what it was given (its argv, working
directory, environment or stdin), so each parameter is observed in the child itself.
"""

import locale
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from cli_agent_orchestrator.utils import git as git_runner
from cli_agent_orchestrator.utils.git import GitFailure, run_git, scrubbed_git_environment

PATHS = pytest.mark.parametrize("new_session", [False, True], ids=["run", "session"])


def _fake_git(directory: Path, body: str) -> Path:
    """A ``git`` script in ``directory`` running ``body`` under /bin/sh."""
    directory.mkdir(exist_ok=True)
    script = directory / "git"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return directory


def _on_path(monkeypatch, directory: Path) -> None:
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")


def _completed(outcome) -> subprocess.CompletedProcess:
    assert isinstance(outcome, subprocess.CompletedProcess), outcome
    return outcome


@PATHS
def test_the_argv_prefix_reaches_git(tmp_path, monkeypatch, new_session):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", 'for arg in "$@"; do echo "$arg"; done'))
    outcome = run_git(
        ["status", "--short"],
        prefix=["git", "--no-optional-locks", "-c", "core.fsmonitor=false"],
        timeout=10,
        new_session=new_session,
    )
    assert _completed(outcome).stdout.splitlines() == [
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "status",
        "--short",
    ]


def test_the_prefix_defaults_to_bare_git(tmp_path, monkeypatch):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", 'echo "$#:$*"'))
    assert _completed(run_git(["log"], timeout=10)).stdout == "1:log\n"


def test_a_dash_c_prefix_selects_the_repository(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=scrubbed_git_environment())
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outcome = run_git(
        ["rev-parse", "--show-toplevel"],
        prefix=["git", "-C", str(repo)],
        cwd=str(elsewhere),
        env=scrubbed_git_environment(),
        timeout=10,
    )
    assert Path(_completed(outcome).stdout.strip()) == repo.resolve()


@PATHS
def test_cwd_is_the_working_directory(tmp_path, monkeypatch, new_session):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "pwd -P"))
    work = tmp_path / "work"
    work.mkdir()
    outcome = run_git([], cwd=str(work), timeout=10, new_session=new_session)
    assert _completed(outcome).stdout.strip() == str(work.resolve())


def test_the_builder_drops_every_inherited_git_name(monkeypatch):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_CONFIG_PARAMETERS", "GIT_SOMETHING_NEW"):
        monkeypatch.setenv(name, "/redirect")
    monkeypatch.setenv("CAO_GIT_TEST_KEPT", "kept")
    environment = scrubbed_git_environment()
    assert {name for name in environment if name.startswith("GIT_")} == {
        "GIT_OPTIONAL_LOCKS",
        "GIT_TERMINAL_PROMPT",
    }
    assert environment["CAO_GIT_TEST_KEPT"] == "kept"


def test_the_builder_applies_the_safe_base(monkeypatch):
    for name in ("GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS", "LC_ALL", "LANG"):
        monkeypatch.setenv(name, "inherited")
    environment = scrubbed_git_environment()
    assert {name: environment[name] for name in ("GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS")} == {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    assert (environment["LC_ALL"], environment["LANG"]) == ("C", "C")


def test_the_builder_applies_caller_extras_after_the_scrub(monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    environment = scrubbed_git_environment({"GIT_ALLOW_PROTOCOL": "none", "GIT_NO_LAZY_FETCH": "1"})
    assert environment["GIT_ALLOW_PROTOCOL"] == "none"
    assert environment["GIT_NO_LAZY_FETCH"] == "1"
    assert environment["GIT_TERMINAL_PROMPT"] == "0"


def test_the_builder_returns_a_fresh_dict_each_call():
    first = scrubbed_git_environment()
    first["MUTATED"] = "1"
    assert "MUTATED" not in scrubbed_git_environment()


@PATHS
def test_a_given_environment_reaches_git_unchanged(tmp_path, monkeypatch, new_session):
    fake = _fake_git(
        tmp_path / "bin", 'echo "MARK=$MARK INHERITED=${CAO_GIT_TEST_INHERITED-unset}"'
    )
    monkeypatch.setenv("CAO_GIT_TEST_INHERITED", "yes")
    environment = {"PATH": str(fake), "MARK": "given"}
    calls = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def spy_run(argv, **kwargs):
        calls.append(kwargs["env"])
        return real_run(argv, **kwargs)

    def spy_popen(argv, **kwargs):
        calls.append(kwargs["env"])
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    outcome = run_git([], env=environment, timeout=10, new_session=new_session)
    assert _completed(outcome).stdout == "MARK=given INHERITED=unset\n"
    # The same object, so a caller that builds its environment once can see it is shared.
    assert calls and all(call is environment for call in calls)
    assert environment == {"PATH": str(fake), "MARK": "given"}


@PATHS
def test_no_environment_means_inherited(tmp_path, monkeypatch, new_session):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", 'echo "${CAO_GIT_TEST_INHERITED-unset}"'))
    monkeypatch.setenv("CAO_GIT_TEST_INHERITED", "yes")
    outcome = run_git([], timeout=10, new_session=new_session)
    assert _completed(outcome).stdout == "yes\n"


@PATHS
def test_a_timeout_is_the_timeout_failure(tmp_path, monkeypatch, new_session):
    sleep = shutil.which("sleep")
    assert sleep is not None
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", f"{sleep} 5\necho late"))
    started = time.monotonic()
    outcome = run_git([], timeout=0.5, new_session=new_session)
    assert isinstance(outcome, GitFailure)
    assert outcome.kind == "timeout"
    assert isinstance(outcome.error, subprocess.TimeoutExpired)
    assert time.monotonic() - started < 4


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_a_new_session_kills_the_whole_group_on_timeout(tmp_path, monkeypatch):
    sleep = shutil.which("sleep")
    assert sleep is not None
    pids = tmp_path / "pids"
    # The child inherits stdout, so it holds the pipe open after the fake git is killed: only a
    # kill of the whole process group lets the read end, within the bound.
    body = f'{sleep} 20 &\necho "$$ $!" > "{pids}"\nwait'
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", body))
    started = time.monotonic()
    outcome = run_git([], timeout=1, new_session=True)
    elapsed = time.monotonic() - started
    assert isinstance(outcome, GitFailure)
    assert outcome.kind == "timeout"
    assert elapsed < 10
    parent, child = (int(value) for value in pids.read_text().split())
    assert _gone(parent)
    assert _gone(child)


def test_ascii_output_that_is_not_ascii_is_the_decode_failure(tmp_path, monkeypatch):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", r"printf 'caf\303\251\n'"))
    outcome = run_git([], timeout=10, new_session=True, output="ascii")
    assert isinstance(outcome, GitFailure)
    assert outcome.kind == "undecodable"
    assert isinstance(outcome.error, UnicodeDecodeError)


def test_ascii_output_keeps_a_non_ascii_stderr_as_a_result(tmp_path, monkeypatch):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", r"echo ok; printf 'caf\303\251' >&2; exit 1"))
    outcome = _completed(run_git([], timeout=10, new_session=True, output="ascii"))
    assert (outcome.returncode, outcome.stdout, outcome.stderr) == (1, "ok\n", "caf\\xc3\\xa9")


@PATHS
def test_ascii_output_is_a_string(tmp_path, monkeypatch, new_session):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "echo plain"))
    outcome = run_git([], timeout=10, new_session=new_session, output="ascii")
    assert _completed(outcome).stdout == "plain\n"


def test_text_output_that_cannot_decode_is_the_decode_failure(tmp_path, monkeypatch):
    try:
        b"\xff".decode(locale.getpreferredencoding(False))
    except UnicodeDecodeError:
        pass
    else:
        pytest.skip("the locale's encoding decodes every byte")
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", r"printf '\377\n'"))
    outcome = run_git([], timeout=10)
    assert isinstance(outcome, GitFailure)
    assert outcome.kind == "undecodable"


@PATHS
@pytest.mark.parametrize(("output", "expected"), [("text", "a b\n"), ("bytes", b"a b\n")])
def test_text_and_bytes_output(tmp_path, monkeypatch, new_session, output, expected):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "echo a b\necho oops >&2"))
    outcome = _completed(run_git([], timeout=10, new_session=new_session, output=output))
    assert outcome.stdout == expected
    assert type(outcome.stderr) is type(expected)
    assert outcome.args == ["git"]


@PATHS
def test_a_missing_git_is_the_launch_failure(tmp_path, monkeypatch, new_session):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    outcome = run_git(["status"], timeout=10, new_session=new_session)
    assert isinstance(outcome, GitFailure)
    assert outcome.kind == "unavailable"
    assert isinstance(outcome.error, OSError)


@PATHS
def test_a_missing_working_directory_is_the_launch_failure(tmp_path, new_session):
    outcome = run_git(["status"], cwd=str(tmp_path / "absent"), timeout=10, new_session=new_session)
    assert isinstance(outcome, GitFailure)
    assert outcome.kind == "unavailable"


@PATHS
def test_an_unusable_argument_is_the_invalid_failure(new_session):
    outcome = run_git(["show", "bad\0argument"], timeout=10, new_session=new_session)
    assert isinstance(outcome, GitFailure)
    assert outcome.kind == "invalid"
    assert isinstance(outcome.error, ValueError)


@PATHS
def test_a_nonzero_exit_is_a_result_not_a_failure(tmp_path, monkeypatch, new_session):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "echo partial\necho why >&2\nexit 3"))
    outcome = _completed(run_git([], timeout=10, new_session=new_session))
    assert (outcome.returncode, outcome.stdout, outcome.stderr) == (3, "partial\n", "why\n")


@PATHS
def test_stdin_is_not_inherited(tmp_path, monkeypatch, new_session):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "cat"))
    read_end, write_end = os.pipe()
    os.write(write_end, b"leaked\n")
    os.close(write_end)
    saved = os.dup(0)
    try:
        os.dup2(read_end, 0)
        outcome = run_git([], timeout=10, new_session=new_session)
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(read_end)
    assert _completed(outcome).stdout == ""


def test_the_runner_calls_subprocess_run_without_a_session(monkeypatch):
    """Callers' tests patch ``subprocess.run``: the plain path must keep calling it."""
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    outcome = run_git(["status"], prefix=["git", "-c", "a=b"], cwd="/w", env={"A": "1"}, timeout=7)
    assert _completed(outcome).stdout == "ok"
    ((argv, kwargs),) = calls
    assert argv == ["git", "-c", "a=b", "status"]
    assert kwargs["cwd"] == "/w"
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == 7
    assert kwargs["env"] == {"A": "1"}
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_the_module_names_its_public_api():
    assert set(git_runner.__all__) == {
        "GitFailure",
        "GitOutput",
        "SAFE_GIT_ENVIRONMENT",
        "run_git",
        "scrubbed_git_environment",
    }


@PATHS
def test_given_stdin_bytes_reach_git(tmp_path, monkeypatch, new_session):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "cat"))
    outcome = run_git([], timeout=10, new_session=new_session, output="bytes", stdin=b"a\0\xff\n")
    assert _completed(outcome).stdout == b"a\0\xff\n"


def test_a_timeout_still_applies_while_stdin_is_fed(tmp_path, monkeypatch):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "sleep 30"))
    outcome = run_git([], timeout=0.5, new_session=True, output="bytes", stdin=b"x" * 1_000_000)
    assert isinstance(outcome, GitFailure) and outcome.kind == "timeout"


@PATHS
@pytest.mark.parametrize(
    "options",
    [{"stdin": b"x"}, {"stdin": b""}, {"max_output": 9}],
    ids=["stdin", "empty-stdin", "max-output"],
)
def test_text_output_goes_with_neither_stdin_nor_a_limit(
    tmp_path, monkeypatch, new_session, options
):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "cat"))
    outcome = run_git([], timeout=10, new_session=new_session, output="text", **options)
    assert isinstance(outcome, GitFailure) and outcome.kind == "invalid"


def test_a_limit_needs_a_session(tmp_path, monkeypatch):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "cat"))
    outcome = run_git([], timeout=10, output="bytes", max_output=9)
    assert isinstance(outcome, GitFailure) and outcome.kind == "invalid"


def test_output_up_to_the_limit_is_returned_and_more_is_a_failure(tmp_path, monkeypatch):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "cat; echo warned >&2; exit 3"))
    options = {"timeout": 10, "new_session": True, "output": "bytes", "max_output": 200_000}
    done = _completed(run_git([], stdin=b"x" * 200_000, **options))
    assert (done.stdout, done.stderr, done.returncode) == (b"x" * 200_000, b"warned\n", 3)
    outcome = run_git([], stdin=b"x" * 200_001, **options)
    assert isinstance(outcome, GitFailure) and outcome.kind == "too_large"


def test_a_slow_git_still_gets_all_of_its_input(tmp_path, monkeypatch):
    # More input than a pipe holds, and git starts to read after the first look at its output.
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "sleep 0.3; cat"))
    options = {"timeout": 5, "new_session": True, "output": "bytes", "max_output": 200_000}
    done = _completed(run_git([], stdin=b"x" * 200_000, **options))
    assert done.stdout == b"x" * 200_000


def test_endless_output_is_stopped_long_before_the_timeout(tmp_path, monkeypatch):
    # The child of git writes, so the whole group has to be stopped.
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "(while :; do echo line; done) & wait"))
    started = time.monotonic()
    outcome = run_git([], timeout=30, new_session=True, output="bytes", max_output=1000)
    assert isinstance(outcome, GitFailure) and outcome.kind == "too_large"
    assert time.monotonic() - started < 10


def test_a_timeout_still_applies_with_a_limit(tmp_path, monkeypatch):
    _on_path(monkeypatch, _fake_git(tmp_path / "bin", "sleep 30"))
    options = {"new_session": True, "output": "bytes", "max_output": 9}
    outcome = run_git([], timeout=0.5, stdin=b"x" * 1_000_000, **options)
    assert isinstance(outcome, GitFailure) and outcome.kind == "timeout"
