"""The ``git_contains@1`` leaf through the public backlog API, with the flag on and off."""

import logging
import os
import sqlite3
import subprocess
from test.api.test_backlog import (  # noqa: F401
    WORKPLACE,
    add,
    approval,
    client,
    configure,
    isolated,
    refresh,
    register,
    show,
    submit,
)
from test.api.test_backlog_conductor import cao, conducted, start  # noqa: F401

import pytest

from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

REPO_CANARY = "repo-canary-3f1d"
REF_CANARY = "ref-canary-9c2e"
MISSING = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def git_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    return home


def git(directory, *args, home):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"})
    return subprocess.run(
        [
            "git",
            "-C",
            str(directory),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=local",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        text=True,
        env=environment,
        check=True,
    ).stdout.strip()


def make_repo(path, home, branch="main"):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", branch, home=home)
    git(path, "commit", "-q", "--allow-empty", "-m", "first", home=home)
    return git(path, "rev-parse", "HEAD", home=home)


def test_an_approval_naming_the_kind_is_applied_and_latches_done(isolated, tmp_path, git_home):
    _, settings = isolated
    configure(settings)
    head = make_repo(tmp_path / REPO_CANARY, git_home, REF_CANARY)
    check = {"kind": "git_contains@1", "repo": REPO_CANARY, "commit": head, "ref": REF_CANARY}
    with client() as api:
        register(api, tmp_path)
        added = add(api, "kit:git", check)
        approved = approval(api, "kit:git")
        refresh(api)
        for receipt in (added, approved):
            found = api.get(f"{WORKPLACE}/requests/{receipt['request_id']}").json()
            assert found["status"] == "applied"
        item = show(api, "kit:git")
        assert (item["state"], item["rule"], item["check_result"]) == (
            "done",
            "check_passed",
            "pass",
        )
        assert item["check"] == check


def test_a_malformed_leaf_is_refused_at_the_wire(isolated, tmp_path, git_home):
    _, settings = isolated
    configure(settings)
    head = make_repo(tmp_path / "repo", git_home)
    with client() as api:
        register(api, tmp_path)
        for check in (
            {"kind": "git_contains@1", "repo": "repo", "commit": head[:12]},
            {"kind": "git_contains@1", "repo": "repo", "commit": head, "ref": "-main"},
            {"kind": "git_contains@1", "repo": "../repo", "commit": head},
            {"kind": "git_contains@1", "repo": "repo", "commit": head, "remote": "origin"},
        ):
            response = api.post(
                f"{WORKPLACE}/requests",
                json={"kind": "add", "key": "bad", "title": "Bad", "check": check},
                headers={"Idempotency-Key": os.urandom(8).hex()},
            )
            assert response.status_code == 422, check


def test_with_the_backlog_off_nothing_accepts_the_kind(isolated, tmp_path, git_home):
    _, settings = isolated
    configure(settings, backlog=False, tasks=True)
    head = make_repo(tmp_path / "repo", git_home)
    check = {"kind": "git_contains@1", "repo": "repo", "commit": head}
    with client() as api:
        response = api.post(
            f"{WORKPLACE}/requests",
            json={"kind": "add", "key": "one", "title": "One", "check": check},
            headers={"Idempotency-Key": "off"},
        )
        assert response.status_code == 404
        openapi = api.get("/openapi.json")
        assert "git_contains" not in openapi.text
        assert not [path for path in openapi.json()["paths"] if path.startswith("/backlog")]


def test_git_facts_never_reach_history_events_or_logs(isolated, tmp_path, git_home, caplog):
    database, settings = isolated
    configure(settings)
    repo = tmp_path / REPO_CANARY
    head = make_repo(repo, git_home, REF_CANARY)
    git(repo, "switch", "-q", "-c", "side", home=git_home)
    git(repo, "commit", "-q", "--allow-empty", "-m", "side", home=git_home)
    side = git(repo, "rev-parse", "HEAD", home=git_home)
    caplog.set_level(logging.DEBUG)
    with client() as api:
        register(api, tmp_path)
        for key, commit_sha, ref in (
            ("on", head, REF_CANARY),
            ("off", side, REF_CANARY),
            ("ref", head, "nope-" + REF_CANARY),
        ):
            add(
                api,
                key,
                {"kind": "git_contains@1", "repo": REPO_CANARY, "commit": commit_sha, "ref": ref},
            )
            approval(api, key)
        refresh(api)
        assert show(api, "on")["state"] == "done"
        assert (show(api, "off")["state"], show(api, "off")["check_result"]) == ("ready", "fail")
        assert show(api, "ref")["state"] == "unknown"
    with closing_transaction(sqlite3.connect(database)) as connection:
        payloads = [
            payload
            for table in ("backlog_history", "cao_events")
            for (payload,) in connection.execute(f"SELECT payload FROM {table}")
        ]
        mirrored = connection.execute(
            "SELECT COUNT(*) FROM cao_events WHERE kind='backlog.check_evaluated'"
        ).fetchone()[0]
    assert mirrored >= 3
    for payload in payloads:
        for canary in (REPO_CANARY, REF_CANARY, head, side, str(tmp_path)):
            assert canary not in payload
        assert len(payload.encode()) < 4096
    for canary in (REPO_CANARY, REF_CANARY, head, side):
        assert canary not in caplog.text


@pytest.mark.parametrize("shape", ["git", "git_and_person"])
def test_start_refuses_an_item_with_no_artifact_leaf_as_no_worker_check(
    cao, tmp_path, git_home, shape
):
    from test.api.test_backlog import PERSON

    database, _, _ = cao
    make_repo(tmp_path, git_home)
    git_leaf = {
        "kind": "git_contains@1",
        "repo": ".",
        "commit": MISSING,
    }
    check = git_leaf if shape == "git" else {"all": [git_leaf, PERSON]}
    with client() as api:
        conducted(api, tmp_path, check=check)
        assert show(api, "one")["state"] == "ready"
        refused = start(api)
        assert refused.status_code == 409, refused.text
        assert refused.json()["reason"] == "no_worker_check"
        assert show(api, "one")["state"] == "ready"
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM backlog_attempts").fetchone()[0] == 0
