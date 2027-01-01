"""Exercise operator recovery paths for backlog waits."""

import logging
from test.api.test_backlog import (  # noqa: F401
    WORKPLACE,
    client,
    isolated,
    refresh,
    show,
    status,
    submit,
)
from test.api.test_backlog_agents import agent_submit
from test.api.test_backlog_attempts import clock  # noqa: F401
from test.api.test_backlog_conductor import cao  # noqa: F401
from test.api.test_backlog_conductor import (
    CONDUCTOR,
    bind,
    drop_row,
    end_launch,
)
from test.api.test_backlog_conductor import start as start_work
from test.api.test_backlog_conductor import terminal
from test.api.test_backlog_github import approved_check
from test.api.test_backlog_github import file as observe_github
from test.api.test_backlog_github import pr, pr_check
from test.api.test_backlog_late import needs
from test.api.test_backlog_wakes import configure, preview, ready, small
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401

import pytest


@pytest.fixture
def wake_database(cao):
    database, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)
    return database


def test_an_agent_cannot_release_a_user_hold_it_filed(wake_database, tmp_path, clock):
    with client() as api:
        small(api, tmp_path, clock, "held", "other")
        hold = agent_submit(
            api, CONDUCTOR, "hold", key="held", who="user", on="none", ask="Approve?"
        )
        refresh(api)
        hold_id = hold["request_id"]
        assert status(api, hold)["status"] == "applied"

        released = agent_submit(api, CONDUCTOR, "release", key="held", hold_id=hold_id)
        wrong_item = submit(api, "release", key="other", hold_id=hold_id)
        refresh(api)
        assert status(api, released)["reason"] == "hold_refused"
        assert status(api, wrong_item)["reason"] == "unknown_hold"
        assert show(api, "held")["rule"] == "active_hold"

        (row,) = needs(api)
        assert row["reason"] == "user_hold"
        assert row["action"] == f"cao backlog release --workplace demo held {hold_id}"
        assert api.get(f"{WORKPLACE}/overview").json()["needs_you"][0]["action"] == row["action"]
        confirmed = submit(api, "release", key="held", hold_id=hold_id)
        refresh(api)
        assert status(api, confirmed)["status"] == "applied"
        assert show(api, "held")["state"] == "ready"


@pytest.mark.parametrize("blocker", ["dependency", "hold"])
def test_a_cancelled_prerequisite_needs_an_operator(wake_database, tmp_path, clock, blocker):
    with client() as api:
        small(api, tmp_path, clock, "first")
        ready(api, "second")
        if blocker == "dependency":
            submit(api, "depend", key="second", dependency_key="first")
            recover = {"kind": "undepend", "key": "second", "dependency_key": "first"}
        else:
            hold = submit(
                api, "hold", key="second", who="team", on="item:first", ask="Wait for first"
            )
            recover = {"kind": "release", "key": "second", "hold_id": hold["request_id"]}
        submit(api, "cancel", key="first")
        refresh(api)

        assert show(api, "first")["state"] == "cancelled"
        assert show(api, "second")["state"] == ("queued" if blocker == "dependency" else "waiting")
        assert preview(api)["would_send"] == []
        started = start_work(api, key="second")
        assert started.status_code == 409

        (row,) = needs(api)
        assert (row["key"], row["reason"], row["cancelled_prerequisite"]) == (
            "second",
            "dependency_cancelled",
            "first",
        )
        command = "cao backlog undepend --workplace demo second first"
        if blocker == "hold":
            command = f"cao backlog release --workplace demo second {hold['request_id']}"
        assert row["action"] == command

        submit(api, **recover)
        refresh(api)
        assert needs(api) == []
        assert show(api, "second")["state"] == "ready"


def test_an_unbound_workplace_is_visible_without_ready_work(wake_database, tmp_path, clock):
    with client() as api:
        small(api, tmp_path, clock, bound=False)
        assert needs(api) == []
        ready(api, "held")
        submit(api, "hold", key="held", who="team", on="none", ask="Wait for the team")
        refresh(api)
        assert show(api, "held")["state"] == "waiting"
        (row,) = needs(api)
        assert row["reason"] == "conductor_unbound"
        assert row["ready_count"] == 0
        assert row["action"] == "cao conductor backlog set --workplace demo"
        status = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
        assert status["conductor_gate"] == "unbound"
        assert status["conductor_action"] == row["action"]


def test_a_pull_request_with_a_failed_check_still_needs_a_conductor(wake_database, tmp_path, clock):
    with client() as api:
        small(api, tmp_path, clock, bound=False)
        approved_check(api, "reviewed", pr_check())
        observe_github(api, clock[0], facts={"prs": [pr(ci="pending")]})
        refresh(api)

        clock[0] += 1_000
        observe_github(api, clock[0], facts={"prs": [pr(ci="red")]})
        refresh(api)
        item = show(api, "reviewed")
        assert (item["state"], item["rule"]) == ("waiting", "github_pending")
        (row,) = needs(api)
        assert (row["reason"], row["ready_count"]) == ("conductor_unbound", 0)
        assert row["action"] == "cao conductor backlog set --workplace demo"
        assert preview(api)["would_send"] == []


@pytest.mark.parametrize("gate", ["ended", "missing"])
def test_lost_conductor_is_visible_without_ready_work(wake_database, tmp_path, clock, caplog, gate):
    with caplog.at_level(logging.WARNING), client() as api:
        small(api, tmp_path, clock, "held")
        submit(api, "hold", key="held", who="team", on="none", ask="Wait for the team")
        refresh(api)
        assert show(api, "held")["state"] == "waiting"
        assert needs(api) == []
        if gate == "ended":
            end_launch(CONDUCTOR)
        else:
            drop_row(wake_database, CONDUCTOR)
        refresh(api)
        refresh(api)

        (row,) = needs(api)
        assert row["reason"] == "conductor_unbound"
        assert row["ready_count"] == 0
        status = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
        assert status["conductor_gate"] == gate
        assert status["conductor_action"] == "cao conductor backlog set --workplace demo"
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Backlog conductor needs rebinding")
        ]
        (warning,) = warnings
        assert f"state={gate}" in warning

        terminal("a1b2c3d4", cwd=str(tmp_path))
        _, receipt = bind(api, {"terminal_id": "a1b2c3d4"})
        assert receipt["status"] == "applied"
        assert needs(api) == []
        status = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
        assert status["conductor_gate"] == "live"
        assert "conductor_action" not in status
