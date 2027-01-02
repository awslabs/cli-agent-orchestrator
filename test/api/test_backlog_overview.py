"""The backlog's two reads for a page: the list of workplaces, and one workplace at a glance."""

import json
import os
import sqlite3
from contextlib import contextmanager
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    PERSON,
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
from test.api.test_backlog_attempts import clock, feed, observe, rows  # noqa: F401
from test.api.test_backlog_conductor import (  # noqa: F401
    assign,
    attempt,
    cao,
    conducted,
    drop_row,
    idp,
    started,
    terminal,
    worker,
)
from test.api.test_backlog_github import SOURCE, file, pr, pr_check
from test.api.test_backlog_needs_you_feed import full_world
from test.api.test_backlog_wakes import DRY
from test.api.test_backlog_wakes import configure as configure_wakes
from test.api.test_backlog_wakes import small, tick
from uuid import uuid4

import pytest

from cli_agent_orchestrator.services.backlog import overview as overview_service
from cli_agent_orchestrator.services.backlog import refresh as backlog_refresh
from cli_agent_orchestrator.services.backlog import store
from cli_agent_orchestrator.services.backlog.tasks import epoch_ms
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

WORKPLACES = "/backlog/workplaces"
OVERVIEW = f"{WORKPLACE}/overview"
# What a row adds to the fields it shares with the single task, each checked against its source.
DERIVED = {"since", "ask", "dependencies", "pull_requests", "agent", "attempt"}


def overview(api, path=OVERVIEW):
    response = api.get(path)
    assert response.status_code == 200, response.text
    return response.json()


def needs(api):
    return {row["reason"]: row for row in overview(api)["needs_you"]}


def open_rows(api):
    return {row["key"]: row for row in overview(api)["open"]}


def history(api, item_id):
    return api.get(f"{WORKPLACE}/items/{item_id}/history").json()["events"]


def test_workplaces_are_listed_by_name(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        assert api.get(WORKPLACES).json() == {"workplaces": []}
        register(api, tmp_path, "zoo")
        register(api, tmp_path, "demo")
        assert api.get(WORKPLACES).json() == {
            "workplaces": [{"slug": "demo"}, {"slug": "zoo"}],
        }


def test_an_empty_workplace_before_and_after_its_first_refresh(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        empty = {
            "workplace": "demo",
            "counts": {},
            "open": [],
            "open_truncated": False,
            "done": [],
        } | {"needs_you": []}
        assert overview(api) == empty | {"computed_at": None}
        computed_at = refresh(api)["computed_at"]
        assert overview(api) == empty | {"computed_at": computed_at}


def test_open_rows_say_what_each_task_waits_for(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "first")
        add(api, "after")
        submit(api, "depend", key="after", dependency_key="first")
        add(api, "held")
        hold = submit(
            api, "hold", key="held", who="user", on="pr:owner/name:7:merged", ask="Merge it?"
        )
        add(api, "aside")
        submit(api, "park", key="aside", reason="After the release")
        for key in ("first", "after", "held", "aside"):
            approval(api, key)
        add(api, "new", {"all": [ARTIFACT, PERSON]}, group="release")
        refresh(api)
        found = open_rows(api)

    assert {key: (row["state"], row["rule"]) for key, row in found.items()} == {
        "first": ("ready", "eligible"),
        "after": ("queued", "dependency_pending"),
        "held": ("waiting", "active_hold"),
        "aside": ("queued", "parked"),
        "new": ("waiting", "approval_required"),
    }
    assert found["after"]["dependencies"] == [{"key": "first", "title": "Item first"}]
    assert found["after"]["dependency_count"] == 1
    (held,) = found["held"]["holds"]
    assert held["hold_id"] == hold["request_id"]
    assert (held["who"], held["ask"], held["ref"]) == (
        "user",
        "Merge it?",
        "pr:owner/name:7:merged",
    )
    assert found["aside"]["park_reason"] == "After the release"
    assert (found["new"]["group"], found["new"]["ask"]) == ("release", "Review the artifact")
    assert found["first"]["ask"] is None
    assert found["first"]["ready_since"] == found["first"]["since"]


def test_a_person_leaf_for_someone_else_is_not_an_ask(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "theirs", PERSON | {"who": "someone-else"})
        refresh(api)
        assert open_rows(api)["theirs"]["ask"] is None


def test_since_is_when_the_reason_changed_not_the_last_refresh(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        refresh(api)
        entered = clock[0]
        clock[0] += 60_000
        refresh(api)
        assert open_rows(api)["one"]["since"] == entered
        clock[0] += 60_000
        approval(api, "one")
        refresh(api)
        assert open_rows(api)["one"]["since"] == clock[0]


def test_a_github_wait_names_its_pull_requests(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        both = {"all": [pr_check(5), pr_check(5, kind="ci_green@1"), pr_check(6)]}
        add(api, "land", both)
        approval(api, "land")
        file(api, clock[0], facts={"prs": [pr(5, ci="pending"), pr(6)]})
        refresh(api)
        row = open_rows(api)["land"]
    repo = SOURCE.removeprefix("github:")
    assert row["rule"] == "github_pending"
    assert row["pull_requests"] == [{"repo": repo, "pr": 5}, {"repo": repo, "pr": 6}]


def test_done_lists_the_last_ten_newest_first_and_counts_all(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        (tmp_path / "artifact").write_text("evidence")
        # The keys run against the finishing order, so an order by key can't pass.
        for number in range(12, 0, -1):
            clock[0] += 1_000
            add(api, f"t{number:02d}")
            approval(api, f"t{number:02d}")
            refresh(api)
        add(api, "gone")
        submit(api, "cancel", key="gone")
        refresh(api)
        found = overview(api)
    assert [row["key"] for row in found["done"]] == [f"t{number:02d}" for number in range(1, 11)]
    assert set(found["done"][0]) == {"item_id", "key", "title", "done_at"}
    assert found["counts"] == {"done": 12, "cancelled": 1}
    assert found["open"] == []


def test_the_open_list_is_capped_and_says_so(isolated, tmp_path, monkeypatch):
    _, settings = isolated
    configure(settings)
    monkeypatch.setattr(overview_service, "OPEN_LIMIT", 2)
    with client() as api:
        register(api, tmp_path)
        add(api, "a")
        add(api, "b")
        refresh(api)
        assert overview(api)["open_truncated"] is False
        add(api, "c", priority=5)
        refresh(api)
        found = overview(api)
    assert found["open_truncated"] is True
    assert [row["key"] for row in found["open"]] == ["c", "a"]
    assert found["counts"] == {"waiting": 3}


def test_many_blockers_are_cut_but_counted(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "last")
        for number in range(7):
            add(api, f"p{number}")
            submit(api, "depend", key="last", dependency_key=f"p{number}")
            submit(api, "hold", key="last", who="user", on="none", ask=f"Question {number}")
        refresh(api)
        row = open_rows(api)["last"]
    assert (len(row["dependencies"]), row["dependency_count"]) == (5, 7)
    assert (len(row["holds"]), row["hold_count"]) == (5, 7)


def test_the_agent_is_named_while_it_holds_the_task(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        row = open_rows(api)["one"]
        assert (row["rule"], row["agent"]) == ("attempt_reserved", None)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        row = open_rows(api)["one"]
        assert row["rule"] == "attempt_active"
        assert row["agent"] == {"terminal_id": worker_id, "profile": "developer"}
        # The same reader finds both through the task that the single item names.
        task_id = show(api, "one")["attempt"]["task_id"]
        task = api.get(f"/tasks/{task_id}").json()
        assert task["assignee"] == worker_id
        assert abs(epoch_ms(task["updated_at"]) - row["attempt"]["assigned_at"]) < 1_000
        drop_row(database, worker_id)
        assert open_rows(api)["one"]["agent"] is None


@pytest.mark.parametrize("known", [False, True], ids=["no launch", "live launch"])
def test_an_attempt_never_names_the_next_worker_of_its_task(cao, tmp_path, known):
    """The task went to another worker, and no refresh has seen that yet."""
    from cli_agent_orchestrator.services import task_service

    with client() as api:
        launch = conducted(api, tmp_path)
        task_id = started(api)["task_id"]
        first, first_launch = worker(launch)
        assign(task_id, first, first_launch)
        refresh(api)
        assert open_rows(api)["one"]["agent"]["terminal_id"] == first
        assert task_service.terminal_ended(first) == 1
        assert open_rows(api)["one"]["agent"] is None
        second, second_launch = worker(launch)
        assign(task_id, second, second_launch if known else None)
        row = open_rows(api)["one"]
        assert (row["rule"], row["agent"]) == ("attempt_active", None)
        refresh(api)
        assert (open_rows(api)["one"]["agent"] or {}).get("terminal_id") == (
            second if known else None
        )


def test_an_attempt_ends_with_its_assignment_even_for_the_same_worker(cao, tmp_path):
    from cli_agent_orchestrator.services import task_service

    with client() as api:
        launch = conducted(api, tmp_path)
        task_id = started(api)["task_id"]
        worker_id, worker_launch = worker(launch)
        assign(task_id, worker_id, worker_launch)
        refresh(api)
        assert task_service.terminal_ended(worker_id) == 1
        assign(task_id, worker_id, worker_launch)
        assert open_rows(api)["one"]["agent"] is None
        refresh(api)
        assert open_rows(api)["one"]["agent"]["terminal_id"] == worker_id


def test_an_attempt_does_not_name_a_terminal_that_was_launched_again(cao, tmp_path):
    with client() as api:
        launch = conducted(api, tmp_path)
        task_id = started(api)["task_id"]
        worker_id, worker_launch = worker(launch)
        assign(task_id, worker_id, worker_launch)
        refresh(api)
        worker(launch, worker_id)
        assert open_rows(api)["one"]["agent"] is None


def test_an_attempt_cao_cannot_verify_names_no_agent(cao, tmp_path):
    with client() as api:
        conducted(api, tmp_path)
        body = started(api)
        worker_id, _ = worker(1)
        assign(body["task_id"], worker_id, None)
        refresh(api)
        row = open_rows(api)["one"]
        assert (row["rule"], row["agent"]) == ("attempt_unverified", None)


def test_an_external_attempt_has_no_agent_of_this_server(cao, tmp_path):
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        approval(api, "one")
        feed(api, 1)
        refresh(api)
        observe(api)
        refresh(api)
        row = open_rows(api)["one"]
        assert (row["rule"], row["agent"]) == ("attempt_external", None)
        assert set(row["attempt"]) == {"kind", "status", "opened_at", "assigned_at"}
        assert row["attempt"]["assigned_at"] is None


def test_a_row_shows_nothing_that_the_single_task_does_not(cao, tmp_path):
    with client() as api:
        launch = conducted(api, tmp_path, "one", "two", check={"all": [ARTIFACT, PERSON]})
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        submit(api, "depend", key="two", dependency_key="one")
        submit(api, "hold", key="two", who="user", on="item:one", ask="Later")
        refresh(api)
        found = open_rows(api)
        for key, row in found.items():
            single = show(api, key)
            assert {name: row[name] for name in row.keys() - DERIVED} == {
                name: single[name] for name in row.keys() - DERIVED
            }
            assert row["since"] in [event["created_at"] for event in history(api, row["item_id"])]
            assert row["ask"] == PERSON["ask"]
            assert [entry["key"] for entry in row["dependencies"]] == single["dependencies"]
            if row["attempt"]:
                live = attempt(api, single["attempt"]["attempt_id"])
                assert row["attempt"].items() - {
                    ("assigned_at", row["attempt"]["assigned_at"])
                } <= (live.items())
        assert found["two"]["holds"] and found["one"]["attempt"]


@pytest.mark.parametrize("wake", [None, DRY])
def test_late_is_shown_only_while_wakes_are_active(cao, tmp_path, clock, wake):
    _, settings, _ = cao
    configure_wakes(settings, wake)
    with client() as api:
        small(api, tmp_path, clock, "one", bound=False)
        tick(api, clock, 7 * 3_600)
        row = open_rows(api)["one"]
        if wake is None:
            assert "late" not in row
        else:
            assert row["late"] == show(api, "one")["late"]
            assert row["late"]["reason"] == "ready_too_long"


def test_a_late_task_is_shown_past_the_cap(cao, tmp_path, clock, monkeypatch):
    """Nothing else on the page names it, so the cap must not hide it."""
    monkeypatch.setattr(overview_service, "OPEN_LIMIT", 1)
    _, settings, _ = cao
    configure_wakes(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "old", "slow", bound=False)
        tick(api, clock, 7 * 3_600)
        for key in ("new", "top"):
            add(api, key, priority=5)
            approval(api, key)
        refresh(api)
        found = overview(api)
        assert [(row["key"], bool(row["late"])) for row in found["open"]] == [
            ("new", False),
            ("old", True),
            ("slow", True),
        ]
        assert found["counts"] == {"ready": 4}
        assert found["open_truncated"] is True
        monkeypatch.setattr(overview_service, "OPEN_LIMIT", 2)
        found = overview(api)
    assert [row["key"] for row in found["open"]] == ["new", "top", "old", "slow"]
    assert found["open_truncated"] is False


def test_what_needs_the_user_is_never_cut_by_a_cap(isolated, tmp_path, clock, monkeypatch):
    """With wakes off and attempts never on: older holds and a full list leave the question in."""
    monkeypatch.setattr(overview_service, "OPEN_LIMIT", 1)
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "first", priority=9)
        approval(api, "first")
        add(api, "one")
        approval(api, "one")
        for who in [f"worker-{number}" for number in range(6)] + ["user"]:
            clock[0] += 1_000
            submit(api, "hold", key="one", who=who, on="none", ask=f"A question for {who}")
            refresh(api)
        assert list(open_rows(api)) == ["first"]
        (row,) = overview(api)["needs_you"]
        holds = show(api, "one")["holds"]
    assert (row["reason"], row["title"], row["ask"]) == (
        "user_hold",
        "Item one",
        "A question for user",
    )
    assert row["action"] == f"cao backlog release --workplace demo one {holds[-1]['hold_id']}"


@pytest.mark.parametrize("wake", [None, DRY])
def test_what_needs_the_user_is_what_needs_you_says(cao, tmp_path, clock, wake):
    _, settings, _ = cao
    configure_wakes(settings, wake)
    with client() as api:
        full_world(api, tmp_path, clock)
        found = overview(api)
        rows = {row["id"]: row for row in found["needs_you"]}
        reasons = [row["reason"] for row in found["needs_you"]]
        shared = ["approval_required"] * 3 + ["person_accept", "user_hold"]
        assert reasons == (shared if wake is None else ["conductor_unbound"] + shared)
        titles = {row["item_id"]: row["title"] for row in found["open"]}
        for row in rows.values():
            assert row.get("title") == titles.get(row.get("item_id"))
        assert needs(api)["person_accept"]["ask"] == PERSON["ask"]
        if wake is not None:
            for row in api.get(f"{WORKPLACE}/needs-you").json()["items"]:
                if row["reason"] == "late":
                    assert row["id"] not in rows
                else:
                    assert row.items() <= rows[row["id"]].items()


def test_a_failed_delivery_has_no_row_once_attempts_are_off(cao, tmp_path):
    """Its command names an attempt, and with attempts off there is no such command."""
    database, settings, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        task_id = started(api)["task_id"]
        worker_id, worker_launch = worker(launch)
        assign(task_id, worker_id, worker_launch)
        refresh(api)
        with closing_transaction(sqlite3.connect(database)) as connection:
            connection.execute("UPDATE tasks SET state='done'")
            connection.commit()
        refresh(api)
        assert needs(api)["delivered_check_failing"]["title"] == "Item one"
    configure(settings)
    with client() as api:
        with closing_transaction(sqlite3.connect(database)) as connection:
            connection.execute("UPDATE backlog_projection SET rule='attempt_delivered'")
            connection.commit()
        assert overview(api)["needs_you"] == []


def test_an_approval_says_how_many_and_names_the_one_that_blocks_it(isolated, tmp_path):
    """The server refuses a whole group while one of its tasks has no check."""
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "checked", group="release")
        submit(api, "add", key="bare", title="Bare", group="release")
        add(api, "blocked", group="release")
        submit(api, "depend", key="blocked", dependency_key="checked")
        refresh(api)
        (row,) = overview(api)["needs_you"]
        assert (row["approves"], row["without_check"]) == (3, "Bare")
        assert row["without_check_key"] == "bare"
        assert row["invalid_check"] is row["invalid_check_key"] is None
        assert "action" not in row
        refused = submit(api, "approve", group="release")
        refresh(api)
        receipt = api.get(f"{WORKPLACE}/requests/{refused['request_id']}").json()
        assert (receipt["status"], receipt["reason"]) == ("rejected", "invalid_check")
        submit(api, "set_check", key="bare", check=ARTIFACT)
        refresh(api)
        (row,) = overview(api)["needs_you"]
        assert (row["approves"], row["without_check"]) == (3, None)
        assert row["action"] == "cao backlog approve --workplace demo --group=release"
        approval(api, "checked")
        refresh(api)
        assert needs(api)["approval_required"]["approves"] == 2


@pytest.mark.parametrize("group", [None, "release"])
def test_an_approval_has_no_command_once_a_check_no_longer_validates(isolated, tmp_path, group):
    """A check was valid when it was set, but its path now leads out of the workplace."""
    _, settings = isolated
    configure(settings)
    grouped = {} if group is None else {"group": group}
    root = tmp_path / "project"
    root.mkdir()
    with client() as api:
        register(api, root)
        add(api, "moved", **grouped)
        if group is not None:
            add(api, "fine", {"kind": "artifact_present@1", "path": "other"}, **grouped)
        refresh(api)
        (row,) = overview(api)["needs_you"]
        assert (row["without_check"], row["invalid_check"]) == (None, None)
        assert row["action"].startswith("cao backlog approve ")

        (root / "artifact").symlink_to(tmp_path / "elsewhere")
        (row,) = overview(api)["needs_you"]
        assert (row["without_check"], row["invalid_check"]) == (None, "Item moved")
        assert (row["without_check_key"], row["invalid_check_key"]) == (None, "moved")
        assert "action" not in row
        refused = submit(api, "approve", **(grouped or {"key": "moved"}))
        refresh(api)
        receipt = api.get(f"{WORKPLACE}/requests/{refused['request_id']}").json()
        assert (receipt["status"], receipt["reason"]) == ("rejected", "invalid_check")

        submit(api, "set_check", key="moved", check={"kind": "artifact_present@1", "path": "new"})
        refresh(api)
        (row,) = overview(api)["needs_you"]
        assert row["invalid_check"] is None
        assert row["action"].startswith("cao backlog approve ")


def test_a_check_that_cannot_be_read_blocks_only_its_own_approval(isolated, tmp_path, monkeypatch):
    """Python 3.12 follows links by recursion, so a long chain of them raises RecursionError."""
    _, settings = isolated
    configure(settings)
    resolve = os.path.realpath

    def limited(path, *args, **kwargs):
        if str(path).endswith("deep"):
            raise RecursionError
        return resolve(path, *args, **kwargs)

    with client() as api:
        register(api, tmp_path)
        add(api, "deep", {"kind": "artifact_present@1", "path": "deep"})
        add(api, "fine")
        refresh(api)
        monkeypatch.setattr(os.path, "realpath", limited)
        found = {row["key"]: row for row in overview(api)["needs_you"]}
        assert (found["deep"]["invalid_check_key"], "action" in found["deep"]) == ("deep", False)
        assert found["fine"]["invalid_check"] is None
        assert found["fine"]["action"] == "cao backlog approve --workplace demo fine"
        refused = submit(api, "approve", key="deep")
        refresh(api)
        receipt = api.get(f"{WORKPLACE}/requests/{refused['request_id']}").json()
        assert (receipt["status"], receipt["reason"]) == ("rejected", "invalid_check")


def test_one_answer_looks_at_a_fixed_number_of_conditions(isolated, tmp_path, clock, monkeypatch):
    """A row past the limit stays, says so, and keeps its command. A big group doesn't use it up."""
    monkeypatch.setattr(overview_service, "CONDITION_LIMIT", 3)
    _, settings = isolated
    configure(settings)
    double = {"all": [ARTIFACT, PERSON]}
    with client() as api:
        register(api, tmp_path)
        for key, check, group in (
            ("big-1", double, "big"),
            ("big-2", double, "big"),
            ("two", double, None),
            ("one", ARTIFACT, None),
            ("last", ARTIFACT, None),
        ):
            add(api, key, check, **({"group": group} if group else {}))
            refresh(api)
            clock[0] += 1_000
        validated = []
        validate = overview_service.facts.validated_hash
        monkeypatch.setattr(
            overview_service.facts,
            "validated_hash",
            lambda check, root: validated.append(check) or validate(check, root),
        )
        found = overview(api)["needs_you"]
        looked_at = list(validated)
        submit(api, "approve", group="big")
        refresh(api)
        assert "big-1" not in {row["key"] for row in overview(api)["needs_you"]}
    approve = "cao backlog approve --workplace demo"
    assert [(row["key"], row["not_checked"], row["action"]) for row in found] == [
        ("big-1", True, f"{approve} --group=big"),
        ("two", False, f"{approve} two"),
        ("one", False, f"{approve} one"),
        ("last", True, f"{approve} last"),
    ]
    assert [row["approves"] for row in found] == [2, 1, 1, 1]
    assert looked_at == [double, ARTIFACT]


def test_a_group_past_the_limit_still_says_that_a_check_is_missing(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(overview_service, "CONDITION_LIMIT", 0)
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "checked", group="release")
        submit(api, "add", key="bare", title="Bare", group="release")
        refresh(api)
        (row,) = overview(api)["needs_you"]
    assert (row["not_checked"], row["without_check_key"]) == (True, "bare")
    assert "action" not in row


def test_an_acceptance_shows_every_question_it_answers(isolated, tmp_path):
    """One acceptance passes every leaf for the same person, so no question may stay hidden."""
    _, settings = isolated
    configure(settings)
    asks = ["Is the text right?", "Is it easy to read?"]
    leaves = [PERSON | {"ask": ask} for ask in [*asks, asks[0]]]
    with client() as api:
        register(api, tmp_path)
        add(api, "page", {"all": leaves})
        approval(api, "page")
        refresh(api)
        row = needs(api)["person_accept"]
    assert (row["ask"], row["asks"]) == (asks[0], asks)


def test_the_page_can_tell_that_a_group_name_gets_no_command(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "a", group="my group")
        add(api, "b", group="hidden\x03name")
        add(api, "c")
        add(api, "d", group="a\\'; touch PWNED; #")
        refresh(api)
        found = {row["key"]: row for row in overview(api)["needs_you"]}
    assert {key: row["no_group_command"] for key, row in found.items()} == {
        "a": False,
        "b": True,
        "c": False,
        "d": True,
    }
    assert found["a"]["action"] == "cao backlog approve --workplace demo '--group=my group'"
    assert "action" not in found["b"] and "action" not in found["d"]
    assert found["d"]["group"] == "a\\'; touch PWNED; #"


def login(monkeypatch, subject, scope="cao:write"):
    """The headers of a caller that an identity provider knows as ``subject``."""
    from cli_agent_orchestrator.security import auth

    headers = idp(monkeypatch)
    claims = {"iss": "https://issuer.invalid", "sub": subject, "scope": scope}
    if subject is None:
        del claims["sub"]
    monkeypatch.setattr(auth, "verified_claims", lambda bearer: claims)
    return headers


def send(api, headers, body, path=f"{WORKPLACE}/requests"):
    return api.post(path, headers=headers | {"Idempotency-Key": uuid4().hex}, json=body)


def test_a_login_is_offered_no_command_that_the_server_would_refuse(
    isolated, tmp_path, monkeypatch
):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "new")
        for key, check in (("person", PERSON), ("held", ARTIFACT)):
            add(api, key, check=check)
            approval(api, key)
        hold = submit(api, "hold", key="held", who="user", on="none", ask="Which one?")
        refresh(api)
        assert all("action" in row for row in needs(api).values())
        person = show(api, "person")
        headers = login(monkeypatch, "reader")
        found = api.get(OVERVIEW, headers=headers).json()["needs_you"]
        assert sorted(row["reason"] for row in found) == [
            "approval_required",
            "person_accept",
            "user_hold",
        ]
        assert [row for row in found if "action" in row] == []
        # The server does refuse all three.
        assert send(api, headers, {"kind": "approve", "key": "new"}).status_code == 403
        accept = f"{WORKPLACE}/items/{person['item_id']}/accept"
        body = {"check_hash": person["check_hash"]}
        assert send(api, headers, body, accept).status_code == 403
        release = {"kind": "release", "key": "held", "hold_id": hold["request_id"]}
        receipt = send(api, headers, release).json()["request_id"]
        assert api.post(f"{WORKPLACE}/refresh", headers=headers).status_code == 200
        refused = api.get(f"{WORKPLACE}/requests/{receipt}", headers=headers).json()
        assert (refused["status"], refused["reason"]) == ("rejected", "hold_refused")


def test_a_login_may_release_only_the_hold_it_filed(isolated, tmp_path, monkeypatch):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "held")
        approval(api, "held")
        filer = login(monkeypatch, "filer")
        hold = {"kind": "hold", "key": "held", "who": "user", "on": "none", "ask": "Which one?"}
        hold_id = send(api, filer, hold).json()["request_id"]
        assert api.post(f"{WORKPLACE}/refresh", headers=filer).status_code == 200

        def offered(*reader):
            response = api.get(OVERVIEW, headers=login(monkeypatch, *reader))
            assert response.status_code == 200, response.text
            (row,) = response.json()["needs_you"]
            assert (row["reason"], row["ask"]) == ("user_hold", "Which one?")
            return row.get("action")

        command = f"cao backlog release --workplace demo held {hold_id}"
        assert offered("filer") == offered("filer", "cao:admin") == command
        # Someone else, a login that may only read, and one that names nobody.
        assert offered("other") is offered("filer", "cao:read") is offered(None) is None

        release = {"kind": "release", "key": "held", "hold_id": hold_id}
        filer = login(monkeypatch, "filer")
        receipt = send(api, filer, release).json()["request_id"]
        assert api.post(f"{WORKPLACE}/refresh", headers=filer).status_code == 200
        done = api.get(f"{WORKPLACE}/requests/{receipt}", headers=filer).json()
        assert done["status"] == "applied"


def test_a_long_list_needs_no_sql_variable_per_row(isolated, tmp_path, monkeypatch):
    """Older SQLite builds take at most 999 variables in one statement."""
    database, settings = isolated
    configure(settings)
    connect = backlog_refresh.connect

    @contextmanager
    def limited(*args, **kwargs):
        with connect(*args, **kwargs) as connection:
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
            yield connection

    count = 1_200
    with client() as api:
        register(api, tmp_path)
        with closing_transaction(sqlite3.connect(database)) as connection:
            connection.executemany(
                """INSERT INTO backlog_items (workplace, item_id, item_key, title, priority,
                       weight, created_by, created_at, version)
                   VALUES ('demo', ?, ?, ?, 0, 'light', 'seed', 1, 1)""",
                [(f"id-{n}", f"key-{n:04}", f"Task {n}") for n in range(count)],
            )
            connection.executemany(
                """INSERT INTO backlog_holds (workplace, hold_id, item_id, who, ask, created_by,
                       created_at)
                   VALUES ('demo', ?, ?, 'user', ?, 'seed', 1)""",
                [(f"hold-{n}", f"id-{n}", f"Question {n}") for n in range(count)],
            )
            # Each of the 500 open rows names 5 prerequisites and 5 holds of its own.
            connection.executemany(
                """INSERT INTO backlog_projection (workplace, item_id, state, rule, priority,
                       dependency_ids, hold_ids, computed_at)
                   VALUES ('demo', ?, 'waiting', 'active_hold', 0, ?, ?, 1)""",
                [
                    (
                        f"id-{n}",
                        json.dumps([f"id-{(n * 5 + k) % count}" for k in range(5)]),
                        json.dumps([f"hold-{(n + k) % count}" for k in range(5)]),
                    )
                    for n in range(count)
                ],
            )
            connection.commit()
        monkeypatch.setattr(backlog_refresh, "connect", limited)
        found = overview(api)
    assert len(found["needs_you"]) == count
    assert {row["title"] for row in found["needs_you"]} == {f"Task {n}" for n in range(count)}
    assert (len(found["open"]), found["open_truncated"]) == (500, True)
    last = found["open"][-1]
    assert [entry["title"] for entry in last["dependencies"]] == [
        f"Task {(499 * 5 + k) % count}" for k in range(5)
    ]
    assert [hold["ask"] for hold in last["holds"]] == [f"Question {499 + k}" for k in range(5)]


def test_one_answer_is_one_snapshot(isolated, tmp_path, monkeypatch):
    """A refresh that commits in the middle of the read changes neither the counts nor the rows."""
    database, settings = isolated
    configure(settings)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    original = store.workplace_status
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        refresh(api)

        def then_a_writer(*args):
            result = original(*args)
            monkeypatch.setattr(store, "workplace_status", original)
            with closing_transaction(sqlite3.connect(database)) as connection:
                connection.execute("UPDATE backlog_projection SET state='done', done_at=1")
                connection.commit()
            return result

        monkeypatch.setattr(store, "workplace_status", then_a_writer)
        during, later = overview(api), overview(api)
    assert (during["counts"], len(during["open"]), during["done"]) == ({"waiting": 1}, 1, [])
    assert (len(during["needs_you"]), later["needs_you"]) == (1, [])
    assert (later["counts"], later["open"], len(later["done"])) == ({"done": 1}, [], 1)


@pytest.mark.parametrize("path", [WORKPLACES, OVERVIEW])
def test_the_reads_take_the_access_rule_of_the_item_list(isolated, tmp_path, monkeypatch, path):
    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.security import auth

    _, settings = isolated
    configure(settings)
    items = f"{WORKPLACE}/items"
    with client() as api:
        register(api, tmp_path)
        for name in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "X-Original-Forwarded-For"):
            refused = api.get(path, headers={name: "127.0.0.1"})
            assert refused.status_code == 403
            assert refused.json() == api.get(items, headers={name: "127.0.0.1"}).json()
        away = TestClient(main.app, base_url="http://localhost", client=("192.0.2.7", 1))
        assert away.get(path).status_code == away.get(items).status_code == 403
        assert api.get(path).status_code == 200

        monkeypatch.setenv("CAO_AUTH_JWKS_URI", "http://test.invalid/jwks")
        monkeypatch.setenv("CAO_AUTH_ISSUER", "https://issuer.invalid")
        for scope, expected in (("cao:read", 200), ("other", 403)):
            claims = {"iss": "https://issuer.invalid", "sub": "reader", "scope": scope}
            monkeypatch.setattr(auth, "verified_claims", lambda token, claims=claims: claims)
            for target in (path, items):
                assert api.get(target).status_code == 401
                bearer = {"Authorization": "Bearer stub"}
                assert api.get(target, headers=bearer).status_code == expected


def test_off_diagnostic_and_unknown_workplaces(isolated, tmp_path):
    _, settings = isolated
    for backlog, tasks in ((False, True), (True, False)):
        configure(settings, backlog, tasks)
        with client() as api:
            assert api.get(WORKPLACES).status_code == 404
            assert api.get(OVERVIEW).status_code == 404
    configure(settings)
    with client() as api:
        assert api.get(f"{WORKPLACES}/missing/overview").status_code == 404
        assert api.get(f"{WORKPLACES}/Bad_Slug/overview").status_code == 422


def test_the_reads_write_nothing(isolated, tmp_path):
    database, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        refresh(api)

        def dump():
            with closing_transaction(sqlite3.connect(database)) as connection:
                return [line for line in connection.iterdump() if "backlog_" in line]

        before = dump()
        api.get(WORKPLACES)
        overview(api)
        assert dump() == before
