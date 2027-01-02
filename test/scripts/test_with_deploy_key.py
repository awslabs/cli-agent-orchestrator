"""``scripts/with_deploy_key.sh``: the key is on disk only while the one command runs.

These run the script with a fake ``ssh`` first on ``PATH``, which is what its
``GIT_SSH_COMMAND`` calls. The fake records its arguments and the state of the key file, then
serves a local bare repository, so the pushes are real and nothing leaves the machine.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "with_deploy_key.sh"
KNOWN_HOSTS = REPO_ROOT / "scripts" / "github_known_hosts"
RELEASE_COMMIT = REPO_ROOT / "scripts" / "release_commit.py"
REMOTE = "git@github.com:awslabs/cli-agent-orchestrator.git"
FAKE_KEY = "not a real key\nsecond line"
RELEASE_FILES = (
    "pyproject.toml",
    "uv.lock",
    "CHANGELOG.md",
    ".devcontainer/features/cao/devcontainer-feature.json",
)

FAKE_SSH = """#!{python}
import json, os, stat, subprocess, sys, time
args = sys.argv[1:]
key = args[args.index("-i") + 1]
with open(os.environ["FAKE_SSH_LOG"], "a") as log:
    log.write(json.dumps({{
        "args": args,
        "key_file": key,
        "mode": stat.S_IMODE(os.stat(key).st_mode),
        "key": open(key).read(),
        "env": sorted(os.environ),
    }}) + "\\n")
if os.environ.get("FAKE_SSH") == "refuse":
    sys.exit(255)
if os.environ.get("FAKE_SSH") == "hang":
    print("connected", file=sys.stderr, flush=True)
    time.sleep(60)
service = args[-1].split()[0]
sys.exit(subprocess.call([service, os.environ["FAKE_SSH_REPO"]]))
"""


class Runner:
    """A bare repository behind the fake ``ssh``, and a clone with a release commit to push."""

    def __init__(self, tmp: Path) -> None:
        self.origin, self.clone = tmp / "origin.git", tmp / "clone"
        self.temp, self.log = tmp / "runner temp", tmp / "ssh.log"
        self.temp.mkdir()
        fake = tmp / "bin" / "ssh"
        fake.parent.mkdir()
        fake.write_text(FAKE_SSH.format(python=sys.executable), encoding="utf-8")
        fake.chmod(0o755)
        identity = {
            f"GIT_{role}_{field}": value
            for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", "Test"), ("EMAIL", "test@example.invalid"))
        }
        self.env = {
            "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            **identity,
            "RUNNER_TEMP": str(self.temp),
            "DEPLOY_KEY": FAKE_KEY,
            "FAKE_SSH_LOG": str(self.log),
            "FAKE_SSH_REPO": str(self.origin),
        }
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=tmp)
        self.git("init", "-q", "-b", "main", str(self.clone), cwd=tmp)
        self.write_release_files("1.0.0\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "chore: init")
        self.git("push", "-q", str(self.origin), "HEAD:refs/heads/main")
        self.base = self.git("rev-parse", "HEAD")
        self.write_release_files("1.0.1\n")
        self.git("commit", "-q", "-a", "-m", "chore: release v1.0.1")
        self.head = self.git("rev-parse", "HEAD")

    def write_release_files(self, text: str) -> None:
        for rel in RELEASE_FILES:
            path = self.clone / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.clone,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def with_key(
        self, *command: str, script: Path = SCRIPT, **env: str
    ) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            ["bash", str(script), *command],
            cwd=self.clone,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def release(self, **env: str) -> "subprocess.CompletedProcess[str]":
        """The command release.yml runs."""
        push = ("push", "--version", "1.0.1", "--commit", self.head, "--base", self.base)
        command = (sys.executable, str(RELEASE_COMMIT), *push, "--remote", REMOTE)
        return self.with_key(*command, **env)

    def refs(self) -> Dict[str, str]:
        lines = self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.origin)
        return dict(line.split() for line in lines.splitlines())

    def calls(self) -> List[Dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def reject_on_server(self, ref_prefix: str) -> None:
        """A per-ref ``update`` hook: without ``--atomic``, the other ref would still land."""
        hook = self.origin / "hooks" / "update"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f'#!/bin/sh\ncase "$1" in {ref_prefix}*) exit 1;; esac\n', encoding="utf-8")
        hook.chmod(0o755)

    def assert_key_was_used_and_is_gone(self) -> None:
        (call,) = self.calls()
        assert call["mode"] == 0o600
        assert call["key"] == FAKE_KEY + "\n"
        assert Path(call["key_file"]).parent == self.temp
        assert list(self.temp.iterdir()) == []


@pytest.fixture
def runner(tmp_path: Path) -> Runner:
    return Runner(tmp_path)


def test_the_release_push_lands_both_refs_and_the_key_is_gone(runner):
    result = runner.release()
    assert result.returncode == 0, result.stdout + result.stderr
    assert runner.refs() == {"refs/heads/main": runner.head, "refs/tags/v1.0.1": runner.head}
    runner.assert_key_was_used_and_is_gone()


@pytest.mark.parametrize("rejected", ["refs/tags/", "refs/heads/main"])
def test_a_rejected_ref_lands_neither_and_the_key_is_gone(runner, rejected):
    runner.reject_on_server(rejected)
    assert runner.release().returncode == 1
    assert runner.refs() == {"refs/heads/main": runner.base}
    runner.assert_key_was_used_and_is_gone()


def test_a_failed_connection_fails_the_step_and_the_key_is_gone(runner):
    assert runner.release(FAKE_SSH="refuse").returncode == 1
    assert runner.refs() == {"refs/heads/main": runner.base}
    runner.assert_key_was_used_and_is_gone()


def test_the_proofs_dry_run_uses_the_key_and_pushes_nothing(runner):
    ref = f"{runner.head}:refs/heads/release-key-proof-dry-run"
    result = runner.with_key("git", "push", "--dry-run", REMOTE, ref)
    assert result.returncode == 0, result.stderr
    assert runner.refs() == {"refs/heads/main": runner.base}
    assert runner.calls()[0]["args"][-1].startswith("git-receive-pack ")
    runner.assert_key_was_used_and_is_gone()


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_cancelled_step_removes_the_key(runner, sent):
    """The signal goes to the whole process group, so the fake ``ssh`` ends too."""
    process = subprocess.Popen(
        ["bash", str(SCRIPT), "git", "ls-remote", REMOTE],
        cwd=runner.clone,
        env={**runner.env, "FAKE_SSH": "hang"},
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert process.stderr is not None
        assert process.stderr.readline() == "connected\n"
        assert len(list(runner.temp.iterdir())) == 1
        os.killpg(process.pid, sent)
        assert process.wait(timeout=30) != 0
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
    runner.assert_key_was_used_and_is_gone()


def test_without_the_trap_these_tests_would_see_the_key_left_behind(runner, tmp_path):
    text = SCRIPT.read_text(encoding="utf-8")
    (trap,) = [line for line in text.splitlines() if line.startswith("trap ")]
    changed = tmp_path / "without_trap.sh"
    changed.write_text(text.replace(f"{trap}\n", ""), encoding="utf-8")
    assert runner.with_key("true", script=changed).returncode == 0
    assert len(list(runner.temp.iterdir())) == 1


def test_ssh_uses_only_this_key_and_only_the_pinned_hosts(runner):
    runner.release()
    (call,) = runner.calls()
    args = call["args"]
    options = {args[i + 1] for i, arg in enumerate(args) if arg == "-o"}
    assert args[args.index("-F") + 1] == os.devnull
    assert "git@github.com" in args
    assert options - {"SendEnv=GIT_PROTOCOL"} == {
        "IdentitiesOnly=yes",
        "IdentityAgent=none",
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        f"UserKnownHostsFile={KNOWN_HOSTS}",
        "GlobalKnownHostsFile=/dev/null",
    }
    assert "DEPLOY_KEY" not in call["env"]


def test_the_key_is_never_printed(runner):
    result = runner.release()
    assert "not a real key" not in result.stdout + result.stderr


def test_the_commands_exit_status_is_the_steps(runner):
    assert runner.with_key("sh", "-c", "exit 7").returncode == 7
    assert list(runner.temp.iterdir()) == []


@pytest.mark.parametrize("key", ["", None])
def test_an_empty_key_is_refused_before_the_command_runs(runner, key):
    if key is None:
        del runner.env["DEPLOY_KEY"]
    else:
        runner.env["DEPLOY_KEY"] = key
    result = runner.release()
    assert result.returncode == 1
    assert "DEPLOY_KEY is empty" in result.stdout
    assert runner.calls() == []
    assert runner.refs() == {"refs/heads/main": runner.base}


def test_no_command_is_a_usage_error(runner):
    assert runner.with_key().returncode == 2


def test_the_pinned_host_keys_are_the_ones_github_publishes():
    """The fingerprints on the docs page that scripts/github_known_hosts names, 2026-12-29."""
    lines = KNOWN_HOSTS.read_text(encoding="utf-8").splitlines()
    entries = [line.split() for line in lines if line and not line.startswith("#")]
    found = {}
    for host, kind, key in entries:
        assert host == "github.com"
        digest = hashlib.sha256(base64.b64decode(key)).digest()
        found[kind] = base64.b64encode(digest).decode().rstrip("=")
    assert found == {
        "ssh-ed25519": "+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
        "ecdsa-sha2-nistp256": "p2QAMXNIC1TJYWeIOttrVc98/R1BUFWu3/LiyKgUfQM",
        "ssh-rsa": "uNiVztksCsDhcc0u9e8BujQXVUpKZIDTMczCvj3tD2s",
    }
