"""Work that comes back to the workplace, and work that stays undone, always wakes the conductor.

A pull request comes back when a check of its own fails, when a reviewer asks for changes, or when
it ends without passing the item's check. Each such event wakes once, and a wake that never arrived
is tried again. After that, and after an item's last normal wake, a slow reminder follows.
"""

import json
import re
import sqlite3
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    PERSON,
    client,
    isolated,
    refresh,
    register,
    show,
    submit,
)
from test.api.test_backlog_attempts import clock, rows  # noqa: F401
from test.api.test_backlog_claim import claimed, keys
from test.api.test_backlog_conductor import cao  # noqa: F401
from test.api.test_backlog_github import (
    approved_check,
)
from test.api.test_backlog_github import body as observation
from test.api.test_backlog_github import (
    file,
    issue,
    outcome,
    post,
    pr,
    pr_check,
    read_github,
    status,
)
from test.api.test_backlog_late import bound_world, deliver
from test.api.test_backlog_messages import (  # noqa: F401
    box,
    inbox,
    mark,
    outcomes,
    rebind,
    settle,
    typed,
)
from test.api.test_backlog_wakes import (
    configure,
    decisions,
    last_woken,
    ledger,
    preview,
    ready,
    skip_next_pass,
    small,
    start,
    tick,
    wake_events,
    woken,
)
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401
from typing import Literal

import pytest
from pydantic import BaseModel, ConfigDict

from cli_agent_orchestrator.hooks import stop_hook
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.services.backlog import wakes as wake_rules
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

DRY = {"mode": "dry_run"}
ON = {"mode": "on"}
SENDING = {"mode": "on", "message": True}
NEXT = "fedcba9876543210fedcba9876543210fedcba98"
HOUR = 3_600
DAY = 24 * HOUR


def read(api, clock, seconds, *prs):
    """Time passes, a reader files the pull requests as they are now, and a refresh follows."""
    clock[0] += seconds * 1_000
    file(api, clock[0], facts={"prs": list(prs)})
    return refresh(api)


def asked(clock, **fields):
    """A pull request whose newest commit has a standing request for changes, made just now."""
    return pr(changes_requested_at=clock[0], review_at=clock[0], **fields)


@pytest.fixture
def dry(cao, tmp_path, clock):
    """``(database, settings)``: wakes simulated, so each wake is one row in the ledger."""
    database, settings, _ = cao
    configure(settings, DRY)
    return database, settings


def world(api, tmp_path, clock, check=None, *, key="one", **fields):
    """A workplace whose one item waits for pull request 5, which waits for somebody else."""
    start(api, tmp_path, clock)
    approved_check(api, key, check or pr_check(), **fields)
    read(api, clock, 0, pr(ci="pending"))


# ------------------------------------------------------------------ a pull request that comes back


def test_a_failed_check_on_the_pull_request_wakes_once(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        assert ledger(database) == []
        read(api, clock, 300, pr(ci="red"))
        assert last_woken(database) == ["one"]
        # The item still waits for its pull request: only the wake is new.
        assert outcome(api)[:2] == ("waiting", "github_pending")
        for _ in range(8):
            read(api, clock, 1_800, pr(ci="red"))
        assert len(ledger(database)) == 1
        assert decisions(api) == {"one": "episode_cap"}


def test_a_request_for_changes_wakes_once(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        returned = asked(clock, ci="green")
        read(api, clock, 300, returned)
        assert last_woken(database) == ["one"]
        assert outcome(api)[:2] == ("waiting", "github_pending")
        for _ in range(8):
            read(api, clock, 1_800, returned)
        assert len(ledger(database)) == 1


@pytest.mark.parametrize("ci", ["green", "pending", "red_shared", "incomplete", None])
def test_a_pull_request_that_waits_for_somebody_else_wakes_nobody(dry, tmp_path, clock, ci):
    """A review and a comment alone don't say that the next step is ours."""
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        known = {"ci": ci} if ci is not None else {}
        for _ in range(3):
            read(api, clock, 1_800, pr(review_at=clock[0], comment_at=clock[0], **known))
        assert ledger(database) == []
        assert decisions(api) == {}


def test_the_same_failure_after_a_rerun_is_the_same_event(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        read(api, clock, 1_800, pr(ci="pending"))
        assert decisions(api) == {}
        read(api, clock, 1_800, pr(ci="red"))
        assert len(ledger(database)) == 1
        # A new commit that fails is a new event.
        read(api, clock, 1_800, pr(ci="pending", head=NEXT))
        read(api, clock, 300, pr(ci="red", head=NEXT))
        assert len(ledger(database)) == 2


def test_each_new_request_wakes_and_an_answered_one_does_not(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        first = asked(clock, ci="green")
        read(api, clock, 300, first)
        # Pushed: the reviewer has to look again, so the reader leaves the request out.
        answered = pr(ci="pending", head=NEXT, review_at=first["review_at"])
        read(api, clock, 1_800, answered)
        assert decisions(api) == {} and len(ledger(database)) == 1
        read(api, clock, 1_800, asked(clock, ci="green", head=NEXT))
        assert len(ledger(database)) == 2


def test_a_request_and_a_failure_are_two_events_in_two_wakes(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        both = asked(clock, ci="red")
        read(api, clock, 300, both)
        assert len(preview(api)["items"]) == 2
        read(api, clock, 300, both)
        read(api, clock, 300, both)
        assert [woken(database, row[0]) for row in ledger(database)] == [["one"], ["one"]]


def test_readings_that_stop_neither_wake_nor_forget_the_event(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        tick(api, clock, 2 * HOUR)
        assert outcome(api)[:2] == ("unknown", "source_unavailable")
        assert decisions(api) == {}
        read(api, clock, 300, pr(ci="red"))
        assert len(ledger(database)) == 1


CI = pr_check(kind="ci_green@1")
ELSEWHERE = "fedcba9876543210"


@pytest.mark.parametrize(
    ("check", "fields", "why"),
    [
        (pr_check(), {"state": "closed", "ci": "green"}, "closed without a merge"),
        (CI, {"state": "closed", "ci": "pending"}, "closed without a merge"),
        ({"any": [pr_check(), PERSON]}, {"state": "closed"}, "closed without a merge"),
        ({"all": [CI, pr_check()]}, {"state": "merged", "ci": "red"}, "merged, but the check"),
        (CI, {"state": "merged", "ci": "red_shared"}, "merged, but the check"),
        (CI, {"state": "merged", "ci": "incomplete"}, "merged, but the check"),
        (pr_check(), {"state": "merged", "base": ELSEWHERE}, "merged, but the check"),
    ],
)
def test_a_pull_request_that_ended_without_passing_wakes_once_and_is_remembered(
    dry, tmp_path, clock, check, fields, why
):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock, check)
        read(api, clock, 300, pr(**fields))
        assert last_woken(database) == ["one"]
        (entry,) = preview(api)["items"]
        assert entry["returned"].startswith(f"owner/repo#5, {why}")
        read(api, clock, 1_800, pr(**fields))
        assert len(ledger(database)) == 1
        read(api, clock, DAY, pr(**fields))
        assert len(ledger(database)) == 2


def test_a_merge_whose_checks_still_run_wakes_nobody(dry, tmp_path, clock):
    """They can still pass. An old request for changes is over with the merge."""
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock, CI)
        read(api, clock, 300, asked(clock, ci="pending", state="merged"))
        assert ledger(database) == []


def test_a_closed_pull_request_is_quiet_while_another_one_can_still_pass(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        start(api, tmp_path, clock)
        approved_check(api, "one", {"any": [pr_check(), pr_check(6)]})
        read(api, clock, 0, pr(state="closed"), pr(6, ci="pending"))
        assert ledger(database) == []
        # Now no branch is left.
        read(api, clock, 300, pr(state="closed"), pr(6, state="closed"))
        assert last_woken(database) == ["one"]


def test_a_delivered_item_comes_back_with_its_pull_request(dry, tmp_path, clock):
    """The usual order: a worker reports, its pull request waits, then a review asks for more."""
    database, _ = dry
    with client() as api:
        bound_world(api, tmp_path, clock)
        approved_check(api, "one", {"all": [ARTIFACT, pr_check()]})
        read(api, clock, 0, pr(ci="pending"))
        deliver(api, database, tmp_path, "one")
        before = len(ledger(database))
        read(api, clock, 1_800, pr(ci="green"))
        assert len(ledger(database)) == before
        read(api, clock, 300, asked(clock, ci="green"))
        assert len(ledger(database)) == before + 1
        assert outcome(api)[:2] == ("waiting", "attempt_delivered")


def test_a_fix_ci_item_still_wakes_as_ready_work_and_only_as_that(dry, tmp_path, clock):
    database, _ = dry
    ci = pr_check(kind="ci_green@1")
    with client() as api:
        world(api, tmp_path, clock, {"any": [ci, {"all": [ARTIFACT, ci]}]})
        read(api, clock, 300, pr(ci="red"))
        assert outcome(api)[:2] == ("ready", "eligible")
        assert [entry["decision"] for entry in preview(api)["items"]] == ["spacing"]


FIX_CI = {"any": [CI, {"all": [ARTIFACT, CI]}]}


def test_a_failure_that_a_fix_ci_item_handles_is_told_by_that_item_only(dry, tmp_path, clock):
    """One item waits for the merge, and another one asks a worker to fix its CI."""
    database, _ = dry
    with client() as api:
        bound_world(api, tmp_path, clock)
        approved_check(api, "merge", pr_check())
        approved_check(api, "fix", FIX_CI)
        read(api, clock, 0, pr(ci="pending"))
        read(api, clock, 300, pr(ci="red"))
        assert [woken(database, row[0]) for row in ledger(database)] == [["fix"]]
        assert set(decisions(api)) == {"fix"}
        # A worker is on it. Once it has delivered and the check still fails, one item says so.
        deliver(api, database, tmp_path, "fix")
        read(api, clock, 300, pr(ci="red"))
        assert [woken(database, row[0]) for row in ledger(database)] == [["fix"], ["fix"]]
        # Green ends the fix-CI item. The review is the other one's to tell.
        read(api, clock, 300, asked(clock, ci="green", head=NEXT))
        assert last_woken(database) == ["merge"]


def test_a_restart_tells_nothing_again(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
    with client() as api:
        read(api, clock, 1_800, pr(ci="red"))
        assert len(ledger(database)) == 1


@pytest.mark.parametrize("blocked", ["park", "hold", "unapproved", "another"])
def test_a_fix_ci_item_that_cannot_run_hides_nothing(dry, tmp_path, clock, blocked):
    database, _ = dry
    with client() as api:
        start(api, tmp_path, clock)
        approved_check(api, "merge", pr_check())
        if blocked == "unapproved":
            submit(api, "add", key="fix", title="Fix", check=FIX_CI)
        elif blocked == "another":
            other = pr_check(6, kind="ci_green@1")
            approved_check(api, "fix", {"any": [other, {"all": [ARTIFACT, other]}]})
        else:
            approved_check(api, "fix", FIX_CI)
        if blocked == "park":
            submit(api, "park", key="fix", reason="later")
        if blocked == "hold":
            submit(api, "hold", key="fix", who="user", on="none", ask="Wait")
        read(api, clock, 0, pr(ci="red"), pr(6, ci="pending"))
        assert last_woken(database) == ["merge"]


@pytest.mark.parametrize(
    ("who", "ref", "wakes"),
    [
        ("reviewer", "pr:owner/repo:5:review", 1),
        ("reviewer", "pr:owner/repo:5:merged", 1),
        ("reviewer", "pr:owner/repo:6:review", 0),
        ("reviewer", "none", 0),
        ("user", "pr:owner/repo:5:merged", 0),
        ("user", "none", 0),
    ],
)
def test_a_hold_keeps_it_quiet_unless_it_waits_for_that_pull_request(
    dry, tmp_path, clock, who, ref, wakes
):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        submit(api, "hold", key="one", who=who, on=ref, ask="Waiting")
        read(api, clock, 300, pr(ci="red"), pr(6, ci="green"))
        assert outcome(api)[:2] == ("waiting", "active_hold")
        assert len(ledger(database)) == wakes


def test_a_heavy_item_comes_back_while_every_heavy_slot_is_taken(cao, tmp_path, clock):
    """Nothing starts, so the slots don't matter."""
    database, settings, _ = cao
    configure(settings, DRY, max_heavy=0)
    with client() as api:
        world(api, tmp_path, clock, weight="heavy")
        read(api, clock, 300, pr(ci="red"))
        assert last_woken(database) == ["one"]


def test_blocked_and_unapproved_items_stay_quiet(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        start(api, tmp_path, clock)
        approved_check(api, "parked", pr_check())
        submit(api, "park", key="parked", reason="later")
        approved_check(api, "behind", pr_check())
        approved_check(api, "first", pr_check(6))
        submit(api, "depend", key="behind", dependency_key="first")
        submit(api, "add", key="new", title="New", check=pr_check())
        read(api, clock, 0, pr(ci="red"), pr(6, ci="pending"))
        assert ledger(database) == []


# ------------------------------------------------------------------ a pull request named by a hold


def publishing(api, tmp_path, clock, *holds, key="publish"):
    """A publish item: its check is a file, and only its hold names the pull request."""
    start(api, tmp_path, clock)
    publish(api, key, *holds)
    read(api, clock, 0, pr(ci="pending"), pr(6, ci="pending"))


def publish(api, key, *holds):
    approved_check(api, key, {"kind": "artifact_present@1", "path": f"{key}.json"})
    for who, ref in holds or [("maintainers", "pr:owner/repo:5:merged")]:
        submit(api, "hold", key=key, who=who, on=ref, ask="Merge it")


@pytest.mark.parametrize("event", ["merged", "review"])
@pytest.mark.parametrize("why", ["a check failed", "changes requested"])
def test_a_publish_item_comes_back_with_the_pull_request_it_waits_for(
    dry, tmp_path, clock, why, event
):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock, ("maintainers", f"pr:owner/repo:5:{event}"))
        assert ledger(database) == []
        clock[0] += 300_000
        back = pr(ci="red") if why == "a check failed" else pr(changes_requested_at=clock[0])
        read(api, clock, 0, back, pr(6))
        assert last_woken(database) == ["publish"]
        (entry,) = preview(api)["items"]
        assert entry["returned"] == f"owner/repo#5, {why}"
        assert outcome(api, "publish")[:2] == ("waiting", "active_hold")
        for _ in range(4):
            read(api, clock, 1_800, back, pr(6))
        assert len(ledger(database)) == 1
        read(api, clock, DAY, back, pr(6))
        assert len(ledger(database)) == 2


@pytest.mark.parametrize("gone", [False, True])
def test_a_publish_item_hears_once_that_its_pull_request_closed_unmerged(
    dry, tmp_path, clock, gone
):
    """The close ends the hold and the item is ready, but it isn't told again as ready work.

    Nothing waits for the pull request any more, so a feeder may stop reading it.
    """
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock)
        read(api, clock, 300, pr(state="closed"), pr(6))
        assert outcome(api, "publish")[:2] == ("ready", "eligible")
        assert last_woken(database) == ["publish"]
        assert preview(api)["items"][0]["returned"] == "owner/repo#5, closed without a merge"
        later = [pr(6)] if gone else [pr(state="closed"), pr(6)]
        for _ in range(13):
            read(api, clock, 1_800, *later)
        assert len(ledger(database)) == 1
        # Its state is as before, so a person still sees it as late, and `show` has its wake.
        assert show(api, "publish")["late"]["reason"] == "ready_too_long"
        assert show(api, "publish")["wake"]["wake_count"] == 1
        read(api, clock, DAY, *later)
        assert last_woken(database) == ["publish"] and len(ledger(database)) == 2


def test_a_publish_item_whose_pull_request_merged_wakes_as_ready_work(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock)
        for _ in range(4):
            read(api, clock, 1_800, pr(state="merged", ci="green"), pr(6))
        assert [woken(database, row[0]) for row in ledger(database)] == [["publish"]] * 3
        assert "returned" not in preview(api)["items"][0]


@pytest.mark.parametrize(
    "holds",
    [
        [("somebody", "issue:owner/repo:7:comment")],
        [("somebody", "pr:owner/repo:5:comment")],
        [("user", "pr:owner/repo:5:merged")],
        [("maintainers", "pr:owner/repo:5:merged"), ("user", "none")],
        [("maintainers", "pr:owner/repo:5:merged"), ("worker", "none")],
        [("maintainers", "pr:owner/repo:6:merged")],
    ],
)
def test_other_holds_keep_a_publish_item_quiet(dry, tmp_path, clock, holds):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock, *holds)
        read(api, clock, 300, asked(clock, ci="red"), pr(6, ci="pending"))
        assert ledger(database) == []


@pytest.mark.parametrize("ci", ["red_shared", "pending", "incomplete", "green", None])
def test_a_publish_item_is_quiet_while_somebody_else_has_the_next_step(dry, tmp_path, clock, ci):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock)
        read(api, clock, 300, pr(comment_at=clock[0], **({"ci": ci} if ci else {})))
        assert ledger(database) == []


def test_a_publish_item_that_waits_for_two_pull_requests_hears_of_each(dry, tmp_path, clock):
    database, _ = dry
    both = [("maintainers", f"pr:owner/repo:{number}:merged") for number in (5, 6)]
    with client() as api:
        publishing(api, tmp_path, clock, *both)
        read(api, clock, 300, pr(ci="pending"), pr(6, ci="red"))
        (entry,) = preview(api)["items"]
        assert entry["returned"] == "owner/repo#6, a check failed"
        assert len(ledger(database)) == 1


@pytest.mark.parametrize("by", ["hold", "check"])
def test_a_pull_request_of_somebody_else_asks_for_nothing(dry, tmp_path, clock, by):
    """CAO can't see that from a hold or a check. The reader can, and says so with ``ours``."""
    database, _ = dry
    with client() as api:
        if by == "hold":
            publishing(api, tmp_path, clock)
        else:
            world(api, tmp_path, clock)
        read(api, clock, 300, asked(clock, ci="red", ours=False))
        assert ledger(database) == []
        read(api, clock, 300, asked(clock, ci="red", ours=True))
        assert len(ledger(database)) == 1


@pytest.mark.parametrize("state", ["open", "closed", "merged"])
@pytest.mark.parametrize("by", ["check", "fix", "review"])
def test_a_pull_request_of_somebody_else_is_quiet_unless_an_own_check_is_stuck(
    dry, tmp_path, clock, by, state
):
    database, _ = dry
    with client() as api:
        if by == "review":
            publishing(api, tmp_path, clock, ("maintainers", "pr:owner/repo:5:review"))
        else:
            world(api, tmp_path, clock, pr_check() if by == "check" else FIX_CI)
        theirs = dict(ci="red", ours=False, state=state)
        if state == "merged" and by == "check":
            # Into another branch than the check names, so the check can't pass.
            theirs["base"] = "f" * 16
        for _ in range(3):
            read(api, clock, 1_800, pr(**theirs))
        # An own check that waits for a closed one is told, because the item can't finish.
        told = state == "closed" and by != "review"
        assert len(ledger(database)) == told
        if by == "fix" and state == "open":
            assert decisions(api) == {"one": "not_ours"}
            read(api, clock, 300, pr(ci="red"))
            assert last_woken(database) == ["one"]


def test_one_merge_is_one_event_whatever_it_is_called(dry, tmp_path, clock):
    """The hold and the check have other words for the same merge."""
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock, ("maintainers", "pr:owner/repo:5:review"))
        merged = pr(state="merged", ci="red")
        read(api, clock, 300, merged)
        assert last_woken(database) == ["publish"]
        approved_check(api, "green", CI)
        for _ in range(3):
            read(api, clock, 1_800, merged)
        assert len(ledger(database)) == 1
        (why,) = [entry["returned"] for entry in preview(api)["items"] if "returned" in entry]
        assert why == "owner/repo#5, merged, but the check doesn't pass"


@pytest.mark.parametrize("check", [pr_check(), FIX_CI])
def test_a_check_on_a_pull_request_of_somebody_else_hears_once_that_it_closed(
    dry, tmp_path, clock, check
):
    """The item can't finish any more. What happens before the close is the other side's to fix."""
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock, check)
        read(api, clock, 1_800, asked(clock, ci="red", ours=False))
        assert ledger(database) == []
        closed = pr(state="closed", ci="red", ours=False)
        for _ in range(4):
            read(api, clock, 1_800, closed)
        assert len(ledger(database)) == 1
        assert preview(api)["items"][0]["returned"] == "owner/repo#5, closed without a merge"
        read(api, clock, DAY, closed)
        assert len(ledger(database)) == 2


def test_an_event_has_one_teller(dry, tmp_path, clock):
    """The item that names the pull request in its check, or else one of those that only wait."""
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock, key="a-1")
        publish(api, "b-1")
        read(api, clock, 1, pr(ci="red"))
        assert [woken(database, row[0]) for row in ledger(database)] == [["a-1"]]
        approved_check(api, "merge", pr_check())
        read(api, clock, 1_800, pr(ci="red", head=NEXT))
        assert last_woken(database) == ["merge"]
        assert set(decisions(api)) == {"a-1", "b-1", "merge"}
        # Its own hold on the user keeps the pull request quiet. The others don't go round it.
        submit(api, "hold", key="merge", who="user", on="none", ask="Wait")
        before = len(ledger(database))
        read(api, clock, 1_800, asked(clock, ci="red", head=NEXT))
        assert len(ledger(database)) == before


@pytest.mark.parametrize("size", [1, 3])
def test_two_items_that_wait_for_one_merge_hear_of_an_event_once(cao, tmp_path, clock, size):
    database, settings, _ = cao
    configure(settings, DRY | {"max_items": size})
    with client() as api:
        start(api, tmp_path, clock)
        approved_check(api, "a-1", pr_check())
        approved_check(api, "b-1", pr_check())
        read(api, clock, 0, pr(ci="pending"))
        for _ in range(4):
            read(api, clock, 1_800, pr(ci="red"))
        assert [woken(database, row[0]) for row in ledger(database)] == [["a-1"]]
        # The one that told it is gone, and the event is still the same.
        submit(api, "cancel", key="a-1")
        read(api, clock, 1_800, pr(ci="red"))
        assert len(ledger(database)) == 1
        read(api, clock, DAY, pr(ci="red"))
        assert last_woken(database) == ["b-1"]


def test_an_item_that_cannot_tell_an_event_leaves_it_to_the_other(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        start(api, tmp_path, clock)
        approved_check(api, "a-1", pr_check())
        approved_check(api, "b-1", pr_check())
        submit(api, "park", key="a-1", reason="Later")
        read(api, clock, 300, pr(ci="red"))
        assert last_woken(database) == ["b-1"]


def test_an_item_added_later_does_not_tell_the_event_again(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        assert last_woken(database) == ["publish"]
        approved_check(api, "merge", pr_check())
        for _ in range(3):
            read(api, clock, 1_800, pr(ci="red"))
        assert len(ledger(database)) == 1


@pytest.mark.parametrize(
    "state, why",
    [
        ("closed", "closed without a merge"),
        ("merged", "merged, but the hold still waits for a review"),
    ],
)
def test_a_hold_on_a_review_that_cannot_come_wakes_once(dry, tmp_path, clock, state, why):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock, ("maintainers", "pr:owner/repo:5:review"))
        ended = pr(state=state)
        for _ in range(4):
            read(api, clock, 1_800, ended)
        assert [woken(database, row[0]) for row in ledger(database)] == [["publish"]]
        (entry,) = preview(api)["items"]
        assert entry["returned"] == f"owner/repo#5, {why}"


def test_a_fix_ci_item_and_a_publish_item_tell_each_event_once(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock)
        approved_check(api, "fix", FIX_CI)
        approved_check(api, "merge", pr_check())
        read(api, clock, 300, pr(ci="red"))
        assert [woken(database, row[0]) for row in ledger(database)] == [["fix"]]
        read(api, clock, 1_800, asked(clock, ci="pending", head=NEXT))
        assert [woken(database, row[0]) for row in ledger(database)] == [["fix"], ["merge"]]


def test_a_blocked_fix_ci_item_leaves_the_failure_to_the_publish_item(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        publishing(api, tmp_path, clock)
        approved_check(api, "fix", FIX_CI)
        submit(api, "park", key="fix", reason="later")
        read(api, clock, 300, pr(ci="red"))
        assert last_woken(database) == ["publish"]


# ------------------------------------------------------------------ nothing is forgotten


def test_a_returned_pull_request_gets_a_slow_reminder(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        read(api, clock, DAY - 1, pr(ci="red"))
        assert len(ledger(database)) == 1
        read(api, clock, 1, pr(ci="red"))
        assert len(ledger(database)) == 2
        read(api, clock, HOUR, pr(ci="red"))
        assert len(ledger(database)) == 2


def test_after_its_last_wake_an_item_gets_a_slow_reminder(dry, tmp_path, clock, caplog):
    database, _ = dry
    with client() as api:
        small(api, tmp_path, clock, "one")
        for _ in range(2):
            tick(api, clock, 1_800)
        assert len(ledger(database)) == 3
        tick(api, clock, DAY - 1)
        assert len(ledger(database)) == 3
        assert decisions(api) == {"one": "episode_cap"}
        assert show(api, "one")["late"]["reason"] == "woken_not_started"
        for reminder in range(10):
            tick(api, clock, 1 if reminder == 0 else DAY)
            assert len(ledger(database)) == 4 + reminder
        assert show(api, "one")["late"]["reason"] == "woken_not_started"
    # Every event has its count, also past the largest `max_per_episode`.
    counted = [payload["wake_count"] for _, _, payload in wake_events(database, "wake_item")]
    assert counted == list(range(1, 14))
    assert "out of range" not in caplog.text


def test_reminders_come_after_fresh_work(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_items": 2, "max_per_episode": 1})
    with client() as api:
        small(api, tmp_path, clock, "old-1", "old-2", priority=5)
        clock[0] += (DAY - 1) * 1_000
        ready(api, "new")
        tick(api, clock, 1)
        assert last_woken(database) == ["new", "old-1", "old-2"]


def test_one_wake_a_day_has_the_reminders_and_it_has_them_all(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_items": 1})
    with client() as api:
        start(api, tmp_path, clock)
        for number in (5, 6, 7):
            approved_check(api, f"pr-{number}", pr_check(number))
        for number in (5, 6, 7):
            # Each is told an hour after the one before.
            red = [pr(n, ci="red" if n <= number else "pending") for n in (5, 6, 7)]
            read(api, clock, HOUR, *red)
        assert len(ledger(database)) == 3
        read(api, clock, DAY - 2 * HOUR, *red)
        assert len(ledger(database)) == 4
        assert last_woken(database) == ["pr-5", "pr-6", "pr-7"]
        for _ in range(23):
            read(api, clock, HOUR, *red)
        assert len(ledger(database)) == 4
        # A new event is told at once. The reminders keep their day.
        read(api, clock, 300, *red[:2], asked(clock, pr=7, ci="red"))
        assert last_woken(database) == ["pr-7"] and len(ledger(database)) == 5
        read(api, clock, HOUR, *red)
        assert len(ledger(database)) == 6 and len(last_woken(database)) == 3


def test_reminders_that_do_not_fit_the_line_come_first_the_next_day(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, ON | {"max_per_episode": 1, "max_items": 10}, mcp=True)
    names = [f"{number:02}-{'x' * 50}" for number in range(10)]
    with client() as api:
        small(api, tmp_path, clock, *names)
        while keys(claimed(api)):
            tick(api, clock, 300)
        tick(api, clock, DAY)
        first = keys(claimed(api))
        assert 0 < len(first) < len(names)
        tick(api, clock, HOUR)
        assert keys(claimed(api)) == []
        tick(api, clock, DAY - HOUR)
        second = keys(claimed(api))
        assert not set(first) & set(second[: len(names) - len(first)])


# ------------------------------------------------------------------ what the conductor reads


def test_the_hook_says_what_came_back(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        world(api, tmp_path, clock)
        ready(api, "fresh", priority=-1)
        read(api, clock, 300, asked(clock, ci="green"))
        body = claimed(api, key="stop-1")
        assert keys(body) == ["one", "fresh"]
        assert body["items"][0]["returned"] == "owner/repo#5, changes requested"
        assert "returned" not in body["items"][1]
        lines = body["text"].split("\n")
        assert re.fullmatch(
            r'ready: fresh \(light\) "Item fresh"; '
            r'came back: one \(owner/repo#5, changes requested\) "[^"]+" '
            r"\[backlog demo wake [0-9a-f]{12}, as of \d\d:\d\dZ\]",
            lines[0],
        )
        assert "--state ready" in lines[1]
        assert "backlog_start" in lines[2]
        assert claimed(api, key="stop-1") == body
        read(api, clock, 1_800, asked(clock, ci="green", head=NEXT))
        shown = show(api, "one")
        assert shown["episode_id"] is None
        assert (shown["wake"]["wake_count"], shown["wake"]["last_path"]) == (0, None)
        again = claimed(api)
        assert keys(again) == ["one", "fresh"]
        shown = show(api, "one")["wake"]
        assert (shown["wake_count"], shown["last_path"]) == (1, "stop_hook")


def test_a_note_with_only_returned_work_does_not_ask_for_a_start(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        text = claimed(api)["text"]
    assert text.startswith("came back: one (owner/repo#5, a check failed) ")
    assert "--state ready" not in text
    assert stop_hook.ask(text) == stop_hook.ASK_RETURNED
    assert stop_hook.ask('ready: one (light) "x"') == stop_hook.ASK


def test_a_message_goes_back_when_the_pull_request_is_answered(cao, box, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        assert outcomes(database) == ["queued"]
        assert inbox(database)[0][4].startswith("came back: one (owner/repo#5, a check failed)")
        read(api, clock, 60, pr(ci="pending", head=NEXT))
        assert outcomes(database) == ["withdrawn"]
        # Nobody saw that one, so the next failure is told at once, and only once when it's typed.
        read(api, clock, 60, pr(ci="red", head=NEXT))
        typed(database)
        settle(api, clock)
        assert outcomes(database) == ["withdrawn", "pasted"]
        read(api, clock, 1_800, pr(ci="red", head=NEXT))
        assert len(outcomes(database)) == 2


def test_a_waiting_message_never_names_an_event_that_is_over(cao, box, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    with client() as api:
        start(api, tmp_path, clock)
        approved_check(api, "one", pr_check())
        approved_check(api, "two", pr_check(6))
        read(api, clock, 300, pr(ci="red"), pr(6, ci="red"))
        assert "owner/repo#5" in inbox(database)[0][4] and "owner/repo#6" in inbox(database)[0][4]
        # A push answers the first one. The note about both goes, and one about the second follows.
        for _ in range(2):
            read(api, clock, 60, pr(ci="pending", head=NEXT), pr(6, ci="red"))
        assert outcomes(database) == ["withdrawn", "queued"]
        assert "owner/repo#5" not in inbox(database)[1][4]
        assert "owner/repo#6" in inbox(database)[1][4]


def undelivered(database, how):
    """The newest message fails in the inbox, or its row is gone before it was typed."""
    if how == "failed":
        mark(database, MessageStatus.FAILED)
    else:
        with closing_transaction(sqlite3.connect(database)) as connection:
            connection.execute("DELETE FROM inbox WHERE id=(SELECT MAX(id) FROM inbox)")


@pytest.mark.parametrize("how", ["failed", "lost"])
def test_a_wake_that_never_arrived_is_tried_again_after_the_spacing(cao, box, tmp_path, clock, how):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    red = pr(ci="red")
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, red)
        undelivered(database, how)
        read(api, clock, 60, red)
        assert outcomes(database) == [how]
        read(api, clock, 1_799, red)
        assert outcomes(database) == [how]
        read(api, clock, 1, red)
        assert outcomes(database) == [how, "queued"]
        typed(database)
        settle(api, clock)
        # This one arrived, so the event is told.
        for _ in range(3):
            read(api, clock, 1_800, red)
        assert outcomes(database) == [how, "pasted"]
        read(api, clock, DAY, red)
        assert outcomes(database) == [how, "pasted", "queued"]
        # A reminder that fails isn't a new event: the next one is a day later.
        undelivered(database, how)
        read(api, clock, 60, red)
        read(api, clock, 3_600, red)
        assert outcomes(database) == [how, "pasted", how]


def test_an_event_has_three_tries_and_then_the_daily_reminder(cao, box, tmp_path, clock):
    database, settings, _ = cao
    # The setting is for ready work. It gives an event neither more tries nor fewer.
    configure(settings, SENDING | {"max_per_episode": 5}, mcp=True)
    red = pr(ci="red")
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, red)
        for _ in range(3):
            undelivered(database, "failed")
            read(api, clock, 60, red)
            read(api, clock, 1_800, red)
        for _ in range(3):
            read(api, clock, 2 * HOUR, red)
        assert outcomes(database) == ["failed"] * 3
        assert decisions(api) == {"one": "episode_cap"}
        read(api, clock, DAY, red)
        assert outcomes(database) == ["failed"] * 3 + ["queued"]


def test_one_wake_per_episode_still_leaves_an_event_its_tries(cao, box, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, SENDING | {"max_per_episode": 1}, mcp=True)
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        undelivered(database, "failed")
        read(api, clock, 60, pr(ci="red"))
        read(api, clock, 1_800, pr(ci="red"))
        assert outcomes(database) == ["failed", "queued"]


def test_the_hook_hands_over_what_a_failed_message_did_not(cao, box, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        undelivered(database, "failed")
        read(api, clock, 60, pr(ci="red"))
        assert keys(claimed(api)) == []
        # Past the spacing the pass stores the second try, and the hook takes it over.
        read(api, clock, 1_800, pr(ci="red"))
        assert keys(claimed(api)) == ["one"]
        assert sorted(outcomes(database)) == ["failed", "withdrawn"]
        read(api, clock, 1_800, pr(ci="red"))
        assert keys(claimed(api)) == [] and len(outcomes(database)) == 2


def test_a_new_conductor_is_told_once_what_the_old_one_never_got(cao, box, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    red = pr(ci="red")
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, red)
        undelivered(database, "failed")
        read(api, clock, 60, red)
        rebind(api, tmp_path)
        read(api, clock, 1_800, red)
        assert outcomes(database) == ["failed", "queued"]
        typed(database)
        settle(api, clock)
        for _ in range(3):
            read(api, clock, 1_800, red)
        assert outcomes(database) == ["failed", "pasted"]


def test_the_hook_takes_over_a_waiting_message(cao, box, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        assert keys(claimed(api)) == ["one"]
        assert outcomes(database) == ["withdrawn"] + outcomes(database)[1:]
        read(api, clock, 1_800, pr(ci="red"))
        assert keys(claimed(api)) == []


def test_a_claim_before_the_pass_remembers_an_event_it_told(cao, tmp_path, clock):
    """The event closed and came back, and no pass has opened it again yet."""
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="red"))
        assert keys(claimed(api)) == ["one"]
        read(api, clock, 1_800, pr(ci="pending"))
        skip_next_pass(engines, database)
        read(api, clock, 300, pr(ci="red"))
        assert keys(claimed(api)) == []


def test_failed_wakes_of_a_cancelled_item_do_not_count_for_the_next_conductor(
    cao, box, tmp_path, clock
):
    database, settings, _ = cao
    configure(settings, SENDING, mcp=True)
    red = pr(ci="red")
    with client() as api:
        start(api, tmp_path, clock)
        approved_check(api, "a-1", pr_check())
        approved_check(api, "b-1", pr_check())
        read(api, clock, 300, red)
        for attempt in range(3):
            undelivered(database, "failed")
            read(api, clock, 60, red)
            if attempt < 2:
                read(api, clock, 1_800, red)
        assert outcomes(database) == ["failed"] * 3
        submit(api, "cancel", key="a-1")
        rebind(api, tmp_path)
        read(api, clock, 1_800, red)
        assert outcomes(database) == ["failed"] * 3 + ["queued"]
        assert "came back: b-1 " in inbox(database)[-1][4]


# ------------------------------------------------------------------ the new fact


def test_an_old_reader_leaves_the_request_unknown_and_wakes_nobody(dry, tmp_path, clock):
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, pr(ci="green", review_at=clock[0]))
        assert ledger(database) == []


@pytest.mark.parametrize(
    ("value", "accepted"), [(None, True), (1, True), (-1, False), ("x", False)]
)
def test_the_request_time_is_an_epoch_or_null(isolated, tmp_path, clock, value, accepted):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        response = post(
            api, observation(clock[0], facts={"prs": [pr(ci="green", changes_requested_at=value)]})
        )
        assert (response.status_code == 202) is accepted
        if accepted:
            refresh(api)
            assert status(api, response.json())["status"] == "applied"


def test_with_wakes_off_a_returned_pull_request_changes_nothing(isolated, tmp_path, clock):
    database, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        approved_check(api, "one", pr_check())
        read(api, clock, 0, pr(ci="pending"))
        before = show(api, "one")
        read(api, clock, 300, asked(clock, ci="red"))
        assert show(api, "one") == before | {"computed_at": clock[0]}
    assert rows(database, "SELECT name FROM sqlite_master WHERE name GLOB 'backlog_wake*'") == []


def test_the_reminder_is_slower_than_every_spacing_a_user_can_choose():
    assert wake_rules.REMIND_MS >= 86_400_000


# ------------------------------------------------------------------ going back to 2.8.0


class _Body280(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _PullRequest280(_Body280):
    """A stored pull request as 2.8.0 reads it. Don't add a field: 2.8.0 won't know it either."""

    pr: int
    state: Literal["open", "closed", "merged"]
    base: str
    head: str
    ci: Literal["green", "red", "red_shared", "pending", "incomplete"] | None = None
    review_at: int | None = None
    comment_at: int | None = None


class _Issue280(_Body280):
    issue: int
    state: Literal["open", "closed"]
    comment_at: int | None = None


class _Facts280(_Body280):
    prs: list[_PullRequest280] = []
    issues: list[_Issue280] = []


def stored(database):
    return rows(database, "SELECT facts_generation, facts FROM backlog_github_facts")[0]


def test_stored_facts_stay_readable_for_2_8_0(dry, tmp_path, clock):
    """It refuses a stored row with a field it doesn't know, and then every refresh fails."""
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        returned = asked(clock, ci="green")
        clock[0] += 300_000
        others = [pr(6, ci="red", ours=True), pr(8, ours=False)]
        file(api, clock[0], facts={"prs": [returned, *others], "issues": [issue(7)]})
        refresh(api)
        _, raw = stored(database)
        old = _Facts280.model_validate_json(raw)
        assert [(entry.pr, entry.ci) for entry in old.prs] == [
            (5, "green"),
            (6, "red"),
            (8, None),
        ]
        # This version still has the request, also in the next refresh and after a confirmation.
        file(api, clock[0] + 1, unchanged_since=clock[0])
        refresh(api)
        shown = read_github(api)["repos"]["owner/repo"]["facts"]["prs"]
        assert shown[0]["changes_requested_at"] == returned["changes_requested_at"]
        assert "changes_requested_at" not in shown[1]
        assert [entry.get("ours") for entry in shown] == [None, True, False]
        assert last_woken(database) == ["one"]


def test_a_request_from_before_2_8_0_wrote_is_not_mixed_into_its_facts(dry, tmp_path, clock):
    """2.8.0 replaces the facts only. Back on this version, the old request is over."""
    database, _ = dry
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, asked(clock, ci="green"))
        generation, _ = stored(database)
        with closing_transaction(sqlite3.connect(database)) as connection:
            facts = json.dumps({"prs": [pr(ci="pending")], "issues": []})
            connection.execute(
                """UPDATE backlog_github_facts SET facts=?, facts_generation=facts_generation+1,
                   confirmed_generation=confirmed_generation+1""",
                (facts,),
            )
            connection.execute("UPDATE backlog_sources SET generation=generation+1")
            connection.commit()
        assert stored(database)[0] == generation + 1
        assert "changes_requested_at" not in json.dumps(read_github(api)["repos"])
        refresh(api)
        assert decisions(api) == {}


def test_a_request_that_is_answered_is_gone_from_the_store(dry, tmp_path, clock):
    with client() as api:
        world(api, tmp_path, clock)
        read(api, clock, 300, asked(clock, ci="green"))
        read(api, clock, 300, pr(ci="green", head=NEXT))
        assert "changes_requested_at" not in json.dumps(read_github(api)["repos"])
