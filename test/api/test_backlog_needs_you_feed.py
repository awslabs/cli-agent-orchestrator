"""The backlog's rows in the shared ``GET /needs-you``, part 3d of slice 3 (#1648, for #1669).

Off by default: then the list is byte-identical to the one before this part, and the backlog isn't
read. On, each row of the backlog's own list is there as `kind`, `id` and `waiting_since` only.
"""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from test.api.test_backlog import (  # noqa: F401
    PERSON,
    WORKPLACE,
    client,
    isolated,
    register,
    submit,
)
from test.api.test_backlog_attempts import clock, rows  # noqa: F401
from test.api.test_backlog_conductor import cao, idp, next_id, terminal  # noqa: F401
from test.api.test_backlog_late import (
    HOUR,
    OFF_FIXTURES,
    execute,
    iso,
    needs,
    surfaces,
)
from test.api.test_backlog_wakes import (  # noqa: F401
    DRY,
    KEY_CANARY,
    OTHER,
    SECOND,
    T0,
    TITLE_CANARY,
    add,
    configure,
    own_needs_you,
    ready,
    small,
    start,
    tick,
)
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.api.backlog import serve
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.services import status_monitor as status_monitor_module
from cli_agent_orchestrator.services.backlog import migration, person_rows
from cli_agent_orchestrator.services.backlog import refresh as runtime
from cli_agent_orchestrator.services.backlog.wakes import WakeSettings
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

FEED = DRY | {"needs_you_feed": True}
GROUP_CANARY = "group canary; rm -rf ~"
ASK_CANARY = "Ask canary 7c2d"
BACKLOG_KINDS = {"backlog_item", "backlog_workplace"}


def shared(api):
    response = api.get("/needs-you")
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"items"}
    return response.json()["items"]


def subject(row):
    """The part of a shared id that names the row's item or group; None for a workplace."""
    if "group" in row:
        return "group-" + hashlib.sha256(row["group"].encode()).hexdigest()[:16]
    return row.get("item_id")


def refresh_other(api):
    assert api.post(f"{OTHER}/refresh").status_code == 200


def full_world(api, tmp_path, clock):
    """An unbound workplace with one row of every reason an item can show, late included."""
    start(api, tmp_path, clock, bound=False)
    ready(api, KEY_CANARY, title=TITLE_CANARY)
    ready(api, "person", check=PERSON)
    for key, group in (("g-1", GROUP_CANARY), ("g-2", GROUP_CANARY + " 2"), ("g-3", GROUP_CANARY)):
        add(api, key, group=group)
    add(api, "alone")
    ready(api, "held")
    submit(api, "hold", key="held", who="user", on="none", ask=ASK_CANARY)
    tick(api, clock, 0)
    tick(api, clock, 6 * HOUR)


@contextmanager
def no_backlog_read(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("the backlog was read")

    # A context: `undo` would also drop the fixtures' own database and settings.
    with monkeypatch.context() as patch:
        patch.setattr(runtime, "connect", forbidden)
        patch.setattr(person_rows, "rows", forbidden)
        yield


def assert_empty_without_a_backlog_read(api, monkeypatch):
    with no_backlog_read(monkeypatch):
        assert api.get("/needs-you").content == b'{"items":[]}'


def own_app(database, feed=True):
    """A second app with its own backlog database, wakes active, and the shared list's route."""
    with closing_transaction(sqlite3.connect(database)) as connection:
        event_store.migrate(connection)
    for migrate in (migration.migrate, migration.migrate_attempts, migration.migrate_wakes):
        migrate(database)
    attempts = runtime.AttemptSettings("effective", 900_000, 900_000, 2)
    wake = WakeSettings("dry_run", needs_you_feed=feed)
    made = FastAPI(lifespan=lambda app: serve("effective", app, database, attempts, wake))
    made.add_api_route("/needs-you", main.needs_you)
    return TestClient(made, base_url="http://localhost", client=("127.0.0.1", 12345))


# ------------------------------------------------------------------ off


@pytest.mark.parametrize("wake", [DRY, DRY | {"needs_you_feed": False}])
def test_with_the_feed_off_the_list_is_byte_identical_and_the_backlog_is_not_read(
    own_needs_you, tmp_path, clock, monkeypatch, wake
):
    """[74] Ready and late items are present."""
    _, settings, _ = own_needs_you
    configure(settings, wake)
    with client() as api:
        found = surfaces(api, tmp_path, clock)
        assert {row["reason"] for row in needs(api)} >= {"approval_required", "late", "user_hold"}
        assert_empty_without_a_backlog_read(api, monkeypatch)
    assert found["needs_you"] == json.loads((OFF_FIXTURES / "off.json").read_text())["needs_you"]


@pytest.mark.parametrize(
    ("wake", "attempts"),
    [
        ({"needs_you_feed": True}, True),
        ({"mode": "off", "needs_you_feed": True}, True),
        ({"mode": "on", "needs_you_feed": True}, True),
        ({"mode": "dry_run", "needs_you_feed": "true"}, True),
        (FEED, False),
    ],
    ids=["no-mode", "off", "unavailable", "invalid", "attempts-off"],
)
def test_without_active_wakes_the_feed_setting_changes_nothing(
    own_needs_you, tmp_path, clock, monkeypatch, wake, attempts
):
    _, settings, _ = own_needs_you
    configure(settings, wake, attempts=attempts)
    with client() as api:
        start(api, tmp_path, clock, bound=False)
        add(api, "draft")
        tick(api, clock, 0)
        assert_empty_without_a_backlog_read(api, monkeypatch)


@pytest.mark.parametrize(("backlog", "tasks"), [(False, True), (True, False)])
def test_with_the_backlog_off_the_feed_setting_changes_nothing(own_needs_you, backlog, tasks):
    _, settings, _ = own_needs_you
    settings.write_text(
        json.dumps(
            {
                "backlog": {"enabled": backlog, "attempts": {"enabled": True}, "wake": FEED},
                "tasks": {"enabled": tasks},
            }
        )
    )
    with client() as api:
        assert shared(api) == []


# ------------------------------------------------------------------ on


def test_every_backlog_row_is_listed_as_metadata_only(own_needs_you, tmp_path, clock):
    """[75] The same rows as the backlog's own list, with three keys and no text anyone wrote."""
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    with client() as api:
        full_world(api, tmp_path, clock)
        own = needs(api)
        listed = shared(api)
        text = api.get("/needs-you").text
    assert {row["reason"] for row in own} == {
        "conductor_unbound",
        "approval_required",
        "person_accept",
        "user_hold",
        "late",
    }
    assert {row["kind"] for row in listed} == BACKLOG_KINDS
    assert all(set(row) == {"kind", "id", "waiting_since"} for row in listed)
    assert sorted((row["kind"], row["waiting_since"]) for row in listed) == sorted(
        (row["kind"], row["waiting_since"]) for row in own
    )
    assert {row["id"] for row in listed} == {
        ":".join(filter(None, ["backlog:demo", subject(row), row["reason"]])) for row in own
    }
    for written in ("canary", "rm -rf", "g-1", "alone", "held", "cao backlog"):
        assert written not in text, written


def test_two_groups_have_two_ids_and_neither_shows_its_group(own_needs_you, tmp_path, clock):
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    with client() as api:
        full_world(api, tmp_path, clock)
        groups = [row for row in needs(api) if "group" in row]
        listed = [row["id"] for row in shared(api)]
    assert {row["group"] for row in groups} == {GROUP_CANARY, GROUP_CANARY + " 2"}
    assert len(listed) == len(set(listed))
    for row in groups:
        assert row["id"].endswith(row["group"]), "the backlog's own id names the group"
        assert f"backlog:demo:{subject(row)}:approval_required" in listed


def test_a_group_keeps_its_id_until_the_whole_group_is_approved(own_needs_you, tmp_path, clock):
    """Its time moves to the oldest item that is left."""
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    with client() as api:
        start(api, tmp_path, clock)
        add(api, "a-1", group="alpha")
        tick(api, clock, 0)
        clock[0] += 60 * SECOND
        add(api, "a-2", group="alpha")
        tick(api, clock, 0)
        (before,) = shared(api)
        submit(api, "approve", key="a-1")
        tick(api, clock, 0)
        (after,) = shared(api)
        submit(api, "approve", group="alpha")
        tick(api, clock, 0)
        assert shared(api) == []
    assert after["id"] == before["id"]
    assert [before["waiting_since"], after["waiting_since"]] == [iso(T0), iso(T0 + 60 * SECOND)]


def test_two_workplaces_with_the_same_key_have_their_own_rows(own_needs_you, tmp_path, clock):
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    root = tmp_path / "other"
    root.mkdir()
    with client() as api:
        small(api, tmp_path, clock, "ready", bound=False)
        add(api, "same")
        tick(api, clock, 60)
        register(api, root, slug="other")
        add(api, "same", path=OTHER)
        add(api, "ready", path=OTHER)
        submit(api, "approve", key="ready", path=OTHER)
        refresh_other(api)
        listed = shared(api)
        own = [needs(api), needs(api, OTHER)]
    assert [len(part) for part in own] == [2, 2]
    ids = [row["id"] for row in listed]
    assert len(ids) == len(set(ids)) == 4
    for slug in ("demo", "other"):
        assert f"backlog:{slug}:conductor_unbound" in ids
        assert sum(value.startswith(f"backlog:{slug}:") for value in ids) == 2


def test_with_no_workplace_the_list_is_empty(own_needs_you):
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    with client() as api:
        assert shared(api) == []


def test_mixed_kinds_are_listed_by_time(own_needs_you, tmp_path, clock, monkeypatch):
    """[76] A question, a plan and backlog rows, by parsed time and not by text or kind."""
    from cli_agent_orchestrator.clients import database as db_client

    database, settings, _ = own_needs_you
    configure(settings, FEED)
    plan = "plan-v1:" + "a" * 64
    with client() as api:
        start(api, tmp_path, clock)
        add(api, "first")
        tick(api, clock, 0)
        tick(api, clock, 60)
        add(api, "last")
        tick(api, clock, 60)
        asking = next_id()
        terminal(asking, cwd=str(tmp_path))
        monkeypatch.setitem(
            status_monitor_module.status_monitor._last_status,
            asking,
            TerminalStatus.WAITING_USER_ANSWER,
        )
        monkeypatch.setattr(db_client, "get_waiting_since", lambda *_args: {})
        # 30 s after "first", written with another offset: as text it would come last.
        moment = datetime.fromtimestamp(T0 / 1000 + 30, timezone(timedelta(hours=9)))
        between = moment.isoformat()
        execute(
            database,
            "INSERT INTO workflow_plan_request "
            "(plan_id,workflow_name,first_requested_at,last_requested_at) VALUES (?,'deploy',?,?)",
            plan,
            between,
            between,
        )
        listed = shared(api)
    assert [row["kind"] for row in listed] == [
        "backlog_item",
        "plan_approval",
        "backlog_item",
        "worker_question",
    ]
    assert [row["waiting_since"] for row in listed] == [
        iso(T0),
        between,
        iso(T0 + 120 * SECOND),
        None,
    ]


# ------------------------------------------------------------------ who gets the rows


@pytest.mark.parametrize(
    ("headers", "peer"),
    [
        ({"Forwarded": "for=127.0.0.1"}, "127.0.0.1"),
        ({"X-Forwarded-For": "127.0.0.1"}, "127.0.0.1"),
        ({}, "192.0.2.7"),
    ],
    ids=["forwarded", "x-forwarded-for", "not-loopback"],
)
@pytest.mark.parametrize("bearer", [None, "stub-shared-bearer"], ids=["auth-off", "shared-bearer"])
def test_a_caller_the_backlog_refuses_gets_the_list_without_its_rows(
    own_needs_you, tmp_path, clock, monkeypatch, headers, peer, bearer
):
    """As with the feed off: the other kinds are there, and the backlog isn't read."""
    database, settings, _ = own_needs_you
    configure(settings, FEED)
    if bearer is not None:
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", bearer)
        headers = headers | {"Authorization": "Bearer " + bearer}
    plan = "plan-v1:" + "a" * 64
    with client() as api:
        if bearer is not None:
            api.headers["Authorization"] = "Bearer " + bearer
        start(api, tmp_path, clock, bound=False)
        add(api, "draft")
        tick(api, clock, 0)
        execute(
            database,
            "INSERT INTO workflow_plan_request "
            "(plan_id,workflow_name,first_requested_at,last_requested_at) VALUES (?,'deploy',?,?)",
            plan,
            iso(T0),
            iso(T0),
        )
        assert [row["kind"] for row in shared(api)] == ["backlog_item", "plan_approval"]
        other = TestClient(main.app, base_url="http://localhost", client=(peer, 12345))
        assert other.get(f"{WORKPLACE}/needs-you", headers=headers).status_code == 403
        with no_backlog_read(monkeypatch):
            response = other.get("/needs-you", headers=headers)
        assert response.status_code == 200, response.text
        assert [(row["kind"], row["id"]) for row in response.json()["items"]] == [
            ("plan_approval", plan)
        ]
        assert len(shared(api)) == 2, "a direct caller still gets every row"


def test_with_a_login_the_list_follows_the_backlogs_own_route(own_needs_you, tmp_path, monkeypatch):
    """A login needs no direct connection there, and none here."""
    with own_app(tmp_path / "login.sqlite3") as api:
        register(api, tmp_path)
        add(api, "draft")
        assert api.post(f"{WORKPLACE}/refresh").status_code == 200
        credential = idp(monkeypatch)
        for headers in (credential, credential | {"X-Forwarded-For": "192.0.2.7"}):
            own = api.get(f"{WORKPLACE}/needs-you", headers=headers)
            listed = api.get("/needs-you", headers=headers)
            assert (own.status_code, listed.status_code) == (200, 200)
            assert len(own.json()["items"]) == len(listed.json()["items"]) == 1
        assert api.get(f"{WORKPLACE}/needs-you").status_code == 401
        assert api.get("/needs-you").status_code == 401


def test_a_server_with_a_login_has_no_active_wakes_and_so_no_rows(own_needs_you, monkeypatch):
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    credential = idp(monkeypatch)
    with client() as api:
        status = api.get("/backlog/status", headers=credential).json()
        assert (status["wake"], status["wake_reason"]) == ("unavailable", "attempts_not_effective")
        assert api.get(f"{WORKPLACE}/needs-you", headers=credential).status_code == 404
        with no_backlog_read(monkeypatch):
            assert api.get("/needs-you", headers=credential).json() == {"items": []}


# ------------------------------------------------------------------ faults, and only reading


@pytest.mark.parametrize("fault", [sqlite3.OperationalError("locked"), ValueError("secret text")])
def test_any_fault_in_the_backlog_is_a_503(own_needs_you, tmp_path, clock, monkeypatch, fault):
    """[76] Also a fault that isn't a database error, and its text isn't shown."""
    _, settings, _ = own_needs_you
    configure(settings, FEED)

    def broken(*_args):
        raise fault

    with client() as api:
        small(api, tmp_path, clock, "a-1")
        monkeypatch.setattr(person_rows, "rows", broken)
        response = api.get("/needs-you")
    assert response.status_code == 503
    assert response.json() == {"detail": "The needs-you list could not be read; try again."}


def test_one_unreadable_workplace_is_a_503_and_not_a_shorter_list(own_needs_you, tmp_path, clock):
    database, settings, _ = own_needs_you
    configure(settings, FEED)
    root = tmp_path / "other"
    root.mkdir()
    with client() as api:
        start(api, tmp_path, clock)
        add(api, "good")
        tick(api, clock, 0)
        register(api, root, slug="other")
        add(api, "bad", path=OTHER)
        refresh_other(api)
        assert len(shared(api)) == 2
        execute(database, "UPDATE backlog_projection SET hold_ids='{' WHERE workplace='other'")
        assert api.get("/needs-you").status_code == 503
        assert len(needs(api)) == 1, "the other workplace still has its own list"


def test_a_read_changes_nothing_and_no_row_reaches_the_record(own_needs_you, tmp_path, clock):
    """Every table is as before, so also `needs_you_record`, the journal and the history."""
    database, settings, _ = own_needs_you
    configure(settings, FEED)

    def dump():
        with closing_transaction(sqlite3.connect(database)) as connection:
            return list(connection.iterdump())

    with client() as api:
        full_world(api, tmp_path, clock)
        before = dump()
        assert len(shared(api)) >= 6
        assert dump() == before
    assert not [line for line in before if "needs_you.opened" in line]


def test_the_feed_opens_one_short_read_per_workplace(own_needs_you, tmp_path, clock, monkeypatch):
    """No write transaction, and no read that is held while the next workplace is read."""
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    root = tmp_path / "other"
    root.mkdir()
    opened = []
    original = runtime.connect

    with client() as api:
        start(api, tmp_path, clock)
        register(api, root, slug="other")

        def counted(database, transaction=None, **kwargs):
            opened.append(transaction)
            return original(database, transaction, **kwargs)

        monkeypatch.setattr(runtime, "connect", counted)
        assert shared(api) == []
        assert opened == [None, "read", "read"]


def test_each_app_lists_only_its_own_backlog(own_needs_you, tmp_path):
    """Two apps in one process, each with its own database; stopping one leaves the other."""

    def app(name, feed):
        return own_app(tmp_path / f"{name}.sqlite3", feed)

    def fill(api, slug):
        root = tmp_path / slug
        root.mkdir()
        register(api, root, slug=slug)
        path = f"/backlog/workplaces/{slug}"
        add(api, "draft", path=path)
        assert api.post(f"{path}/refresh").status_code == 200
        assert len(needs(api, path)) == 1

    def slugs(api):
        return [row["id"].split(":")[1] for row in shared(api)]

    with app("one", True) as one:
        fill(one, "one")
        with app("off", False) as off:
            fill(off, "off")
            assert (slugs(one), slugs(off)) == (["one"], [])
        with app("two", True) as two:
            fill(two, "two")
            assert (slugs(one), slugs(two)) == (["one"], ["two"])
        assert slugs(one) == ["one"]


def test_a_restart_with_the_feed_off_lists_nothing(own_needs_you, tmp_path, clock):
    _, settings, _ = own_needs_you
    configure(settings, FEED)
    with client() as api:
        start(api, tmp_path, clock)
        add(api, "draft")
        tick(api, clock, 0)
        assert len(shared(api)) == 1
    assert main.app.state.backlog_needs_you is None
    configure(settings, DRY)
    with client() as api:
        assert len(needs(api)) == 1
        assert shared(api) == []
