"""Backlog late items and needs-you rows, part 3a-2 of slice 3 (#1648).

Late is an overlay on a ready episode: the wake pass stores it and never changes the item's state,
rule or episode. Needs-you rows are built at read time. Both exist only while wakes are active.
With wakes off, invalid or unavailable, every surface is byte-identical to the fixtures captured
on the 3a-1 head (``test/fixtures/backlog_late_off``).
"""

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    PERSON,
    WORKPLACE,
    approval,
    client,
    isolated,
    refresh,
    register,
    show,
    submit,
)
from test.api.test_backlog_attempts import (  # noqa: F401
    clock,
    feed,
    observe,
    rows,
    tables,
)
from test.api.test_backlog_conductor import (  # noqa: F401
    CONDUCTOR,
    SESSION,
    assign,
    cao,
    conductor_put,
    end_launch,
    started,
    terminal,
    worker,
)
from test.api.test_backlog_wakes import (  # noqa: F401
    DRY,
    KEY_CANARY,
    OTHER,
    SECOND,
    T0,
    TITLE_CANARY,
    WAKE_TABLES,
    _snapshot,
    add,
    build_world,
    configure,
    engine,
    ledger,
    normalise,
    outputs,
    own_needs_you,
    preview,
    ready,
    small,
    start,
    tick,
    wake_events,
)
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401
from uuid import uuid4

import click
import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services.backlog.refresh import RefreshLoop, active_loop
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

OFF_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "backlog_late_off"
HOUR = 3_600
NEEDS_YOU = f"{WORKPLACE}/needs-you"
NEEDS_YOU_ROUTE = "/backlog/workplaces/{workplace}/needs-you"
_REAL_REFRESH_DUE = RefreshLoop.__dict__["_refresh_due"]
# variant: (wake block, mcp enabled, fixture)
OFF_VARIANTS = {
    "absent": (None, False, "off"),
    "off": ({"mode": "off"}, False, "off"),
    "late_out_of_range": ({"mode": "dry_run", "late_ready_hours": 0}, False, "invalid_settings"),
    "not_an_object": ("dry_run", False, "invalid_settings"),
    "mcp_off": ({"mode": "on"}, False, "unavailable_mcp_off"),
}


# ------------------------------------------------------------------ helpers


def as_on(engines, **fields):
    """Run a dry-run server's coordinator in `on`, without a restart."""
    current = engine(engines)
    current.wakes = replace(current.wakes, mode="on", **fields)


def needs(api, base=WORKPLACE):
    response = api.get(f"{base}/needs-you")
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"items"}
    return response.json()["items"]


def reasons(api, base=WORKPLACE):
    return [(row["reason"], row.get("key")) for row in needs(api, base)]


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds")


def late_of(api, key):
    """The item's `late`, which `show` and `list` must agree on."""
    shown = show(api, key)["late"]
    (listed,) = api.get(f"{WORKPLACE}/items", params={"key": key}).json()["items"]
    assert listed["late"] == shown
    return shown


def late_events(database):
    return [
        (json.loads(payload)["late_reason"], json.loads(payload)["simulated"])
        for (payload,) in rows(
            database,
            "SELECT payload FROM backlog_history WHERE kind='backlog.late' ORDER BY sequence",
        )
    ]


def late_columns(database, key):
    """(late_at, late_reason, dry_run_late_at, dry_run_late_reason) of the item's open episode."""
    (found,) = rows(
        database,
        """SELECT e.late_at, e.late_reason, e.dry_run_late_at, e.dry_run_late_reason
           FROM backlog_wake_episodes e JOIN backlog_items i
           ON i.workplace=e.workplace AND i.item_id=e.item_id
           WHERE i.workplace='demo' AND i.item_key=? AND e.closed_at IS NULL""",
        key,
    )
    return found


def execute(database, sql, *args):
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(sql, args)
        connection.commit()


def real_wakes(database, key, count, at):
    """What a later part's real wakes leave on the open episode."""
    execute(
        database,
        """UPDATE backlog_wake_episodes SET wake_count=?, last_wake_at=?, last_path='stop_hook'
           WHERE closed_at IS NULL AND item_id=(SELECT item_id FROM backlog_items WHERE item_key=?)""",
        count,
        at,
        key,
    )


def deliver(api, database, tmp_path, key, path="artifact", *, keep=True):
    """Start, assign and finish the item's task, so its attempt is `delivered`.

    The task's artifact exists when the worker reports. ``keep=False`` removes it before the
    refresh, so the item's own check fails.
    """
    ((launch,),) = rows(database, "SELECT launch_id FROM backlog_conductors")
    body = started(api, key)
    worker_id, worker_launch = worker(launch)
    assign(body["task_id"], worker_id, worker_launch)
    refresh(api)
    (tmp_path / path).write_text("done")
    report = api.post(
        f"/tasks/{body['task_id']}/status",
        params={"caller_id": worker_id},
        json={"worker_status": "reported_done", "evidence": []},
    )
    assert report.status_code == 200, report.text
    if not keep:
        (tmp_path / path).unlink()
    refresh(api)
    item = show(api, key)
    assert (item["state"], item["rule"]) == ("waiting", "attempt_delivered")
    return body["attempt_id"]


def bound_world(api, tmp_path, clock, *keys, **fields):
    """`small` on the fixture clock's real start time, which task assignments need."""
    register(api, tmp_path)
    terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
    assert conductor_put(api).status_code == 202
    for key in keys:
        ready(api, key, **fields)
    refresh(api)


def accept(api, key):
    item = show(api, key)
    response = api.post(
        f"{WORKPLACE}/items/{item['item_id']}/accept",
        json={"check_hash": item["check_hash"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code in {200, 202}, response.text
    refresh(api)


def surfaces(api, tmp_path, clock) -> dict[str, str]:
    """`outputs`, plus the filtered lists, both needs-you routes, the route table and the leaf.

    The world is 7 hours old, so with wakes active its ready items would be late, and one item
    waits for the user.
    """
    build_world(api, tmp_path, clock)
    submit(api, "hold", key="l-b", who="user", on="none", ask="Pick a name")
    tick(api, clock, 7 * HOUR, generation=3)
    found = outputs(api)
    for name, params in (("list_ready", {"state": "ready"}), ("list_key", {"key": "l-a"})):
        found[name] = normalise(api.get(f"{WORKPLACE}/items", params=params).text)
    response = api.get(NEEDS_YOU)
    found["backlog_needs_you"] = f"{response.status_code} {response.text}"
    paths = api.get("/openapi.json").json()["paths"]
    found["routes"] = json.dumps(
        sorted(
            [path, sorted(paths[path])] for path in paths if re.search("backlog|needs-you", path)
        )
    )
    called = CliRunner().invoke(cli, ["backlog", "needs-you", "--workplace", "demo"])
    found["leaf"] = f"{called.exit_code} {called.output}"
    return found


# ------------------------------------------------------------------ A. off is the 3a-1 head


@pytest.mark.parametrize("variant", sorted(OFF_VARIANTS))
def test_off_invalid_and_unavailable_match_the_3a1_head(own_needs_you, tmp_path, clock, variant):
    database, settings, _ = own_needs_you
    wake, mcp, fixture = OFF_VARIANTS[variant]
    configure(settings, wake, mcp=mcp)
    with client() as api:
        found = surfaces(api, tmp_path, clock)
    assert not tables(database) & WAKE_TABLES
    assert late_events(database) == []
    assert found == json.loads((OFF_FIXTURES / f"{fixture}.json").read_text())


def test_a_scheduled_pass_before_the_source_update_stales_the_attempt(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY | {"late_ready_hours": 0})
    with client() as api:
        build_world(api, tmp_path, clock)
        assert show(api, "h-live")["attempt"]["status"] == "active"
        clock[0] += 7 * HOUR * SECOND
        loop = active_loop()
        assert loop is not None and api.portal is not None
        api.portal.call(_REAL_REFRESH_DUE, loop, ["demo"])

        item = show(api, "h-live")
        assert item["computed_at"] == clock[0]
        assert (item["state"], item["rule"]) == ("unknown", "attempt_stale")
        assert item["attempt"]["status_reason"] == "source_unavailable"

        feed(api, 3)
        refresh(api)
        assert show(api, "h-live")["attempt"]["status"] == "stale"


@pytest.mark.parametrize(
    ("wake", "visible"), [(None, False), ({"mode": "bogus"}, False), (DRY, True)]
)
def test_the_needs_you_leaf_is_found_only_while_wakes_are_active(isolated, wake, visible):
    _, settings = isolated
    configure(settings, wake)
    listed = CliRunner().invoke(cli, ["backlog", "--help"])
    assert bool(re.search(r"^\s+needs-you\s", listed.output, re.M)) is visible
    called = CliRunner().invoke(cli, ["backlog", "needs-you", "--help"])
    assert called.exit_code == (0 if visible else 2), called.output


def test_a_hidden_needs_you_leaf_is_never_suggested(isolated):
    """Click suggests from every registered command, and off must read as if this one didn't exist."""
    _, settings = isolated
    # Click suggests commands from 8.4 on. Older versions we allow only say there's no such command.
    suggests = hasattr(click.exceptions, "NoSuchCommand")

    def typed(name):
        return CliRunner().invoke(cli, ["backlog", name]).output

    configure(settings, None)
    for name in ("needs-you", "need-you"):
        assert typed(name).endswith(f"No such command '{name}'.\n")
    assert ("'approve'" in typed("aprove")) is suggests
    # After `--` Click parses an option-like name again and empties the arguments.
    mistyped = CliRunner().invoke(cli, ["backlog", "--", "--hlep"])
    assert mistyped.exit_code == 2
    old, new = ": --hlep Did you mean --help?", " '--hlep'. Did you mean '--help'?"
    assert mistyped.output.endswith(f"No such option{new if suggests else old}\n")
    configure(settings, DRY)
    assert ("Did you mean 'needs-you'?" in typed("need-you")) is suggests


# ------------------------------------------------------------------ G. the late overlay


def test_a_capped_item_is_late_once_its_last_wake_is_spacing_old(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 2})
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 1_800)
        assert show(api, "a-1")["wake"]["wake_count"] == 2
        tick(api, clock, 1_799)
        assert late_of(api, "a-1") is None and late_events(database) == []
        tick(api, clock, 1)
        assert late_of(api, "a-1") == {
            "reason": "woken_not_started",
            "since": clock[0],
            "simulated": True,
        }
    assert late_events(database) == [("woken_not_started", True)]


@pytest.mark.parametrize(("wake", "hours"), [({}, 6), ({"late_ready_hours": 2}, 2)])
def test_an_item_never_woken_is_late_after_the_late_hours(cao, tmp_path, clock, wake, hours):
    database, settings, _ = cao
    configure(settings, DRY | wake, max_heavy=0)
    with client() as api:
        small(api, tmp_path, clock, "a-1", weight="heavy")
        tick(api, clock, hours * HOUR - 1)
        assert late_of(api, "a-1") is None
        tick(api, clock, 1)
        assert show(api, "a-1")["wake"]["wake_count"] == 0
        assert late_of(api, "a-1") == {
            "reason": "ready_too_long",
            "since": clock[0],
            "simulated": True,
        }
    assert late_events(database) == [("ready_too_long", True)]


def test_woken_not_started_wins_when_both_hold(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 1, "late_ready_hours": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, HOUR)
        assert late_of(api, "a-1")["reason"] == "woken_not_started"
    assert late_events(database) == [("woken_not_started", True)]


def test_a_too_long_item_that_is_then_capped_changes_reason_once_and_keeps_its_time(
    cao, tmp_path, clock
):
    """`late` is written once per episode, reason and mode, and a new episode starts again."""
    database, settings, _ = cao
    configure(settings, DRY | {"late_ready_hours": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 1_800)
        tick(api, clock, 1_800)
        since = clock[0]
        assert show(api, "a-1")["wake"]["wake_count"] == 3
        assert late_of(api, "a-1") == {
            "reason": "ready_too_long",
            "since": since,
            "simulated": True,
        }
        tick(api, clock, 1_800)
        assert late_of(api, "a-1") == {
            "reason": "woken_not_started",
            "since": since,
            "simulated": True,
        }
        for _ in range(3):
            tick(api, clock, HOUR)
        assert late_events(database) == [("ready_too_long", True), ("woken_not_started", True)]
        submit(api, "park", key="a-1", reason="Later")
        tick(api, clock, 10)
        assert late_of(api, "a-1") is None
        submit(api, "unpark", key="a-1")
        tick(api, clock, 10)
        assert late_of(api, "a-1") is None
        tick(api, clock, HOUR)
        assert late_of(api, "a-1") == {
            "reason": "ready_too_long",
            "since": clock[0],
            "simulated": True,
        }
    assert late_events(database)[2:] == [("ready_too_long", True)]


def test_a_capped_late_item_never_goes_back_to_ready_too_long(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 1, "late_ready_hours": 1}, max_heavy=1)
    with client() as api:
        start(api, tmp_path, clock)
        feed(api, 1)
        ready(api, "a-1", weight="heavy", priority=1)
        ready(api, "taken", weight="heavy")
        refresh(api)
        tick(api, clock, 1_800)
        assert late_of(api, "a-1")["reason"] == "woken_not_started"
        since = clock[0]
        feed(api, 2)
        observe(api, "taken", ref="ext-1", generation=2)
        tick(api, clock, 1_800)
        found = {item["key"]: item["decision"] for item in preview(api)["items"]}
        assert found["a-1"] == "heavy_capacity"
        assert late_of(api, "a-1") == {
            "reason": "woken_not_started",
            "since": since,
            "simulated": True,
        }
    assert late_events(database)[0] == ("woken_not_started", True)
    assert ("ready_too_long", True) not in late_events(database)


def test_late_never_changes_the_projection_or_anything_outside_the_wake_tables(
    cao, tmp_path, clock, monkeypatch
):
    from cli_agent_orchestrator.services.backlog import wakes

    database, settings, _ = cao
    configure(settings, DRY)
    original = wakes.after_refresh
    unchanged = []

    def outside():
        return {table: found for table, found in _snapshot(database).items() if table != "history"}

    def bracketed(*args, **kwargs):
        before = outside()
        original(*args, **kwargs)
        unchanged.append(outside() == before)

    monkeypatch.setattr(wakes, "after_refresh", bracketed)
    fields = ("state", "rule", "ready_since", "episode_id")
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        first = [show(api, "a-1")[field] for field in fields]
        tick(api, clock, 6 * HOUR)
        assert late_of(api, "a-1") is not None
        assert [show(api, "a-1")[field] for field in fields] == first
        assert first[:3] == ["ready", "eligible", T0]
    assert len(unchanged) == 2 and all(unchanged), unchanged


def test_a_suspended_episode_hides_late_and_shows_the_same_one_after(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        start(api, tmp_path, clock)
        feed(api, 1)
        ready(api, "src", source_key="feed")
        refresh(api)
        tick(api, clock, 6 * HOUR, generation=2)
        late = late_of(api, "src")
        assert late is not None and reasons(api) == [("late", "src")]
        tick(api, clock, 601)
        assert show(api, "src")["rule"] == "source_unavailable"
        assert late_of(api, "src") is None and reasons(api) == []
        tick(api, clock, 60, generation=3)
        assert late_of(api, "src") == late and reasons(api) == [("late", "src")]
    assert len(late_events(database)) == 1


def test_a_start_ends_late_at_once(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 6 * HOUR)
        assert reasons(api) == [("late", "a-1")]
        started(api, "a-1")
        assert late_of(api, "a-1") is None and reasons(api) == []


def test_an_item_whose_attempt_is_already_live_is_not_marked_late(cao, tmp_path, clock):
    """An attempt the pass finds in its own transaction means the item was started."""
    from test.api.test_backlog_wakes import _reserve_after_refresh

    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        _reserve_after_refresh(engines, database, "a-1")
        tick(api, clock, 6 * HOUR)
    assert late_events(database) == []


def test_a_last_wake_ahead_of_the_clock_counts_as_elapsed_for_late(cao, tmp_path, clock):
    """The same rule as wake spacing: a last wake later than now is elapsed."""
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 2, "late_ready_hours": 24})
    with client() as api:
        small(api, tmp_path, clock, "woken")
        tick(api, clock, 12 * HOUR)
        assert late_events(database) == []
        clock[0] = T0 + 60 * SECOND
        refresh(api)
        assert late_of(api, "woken")["reason"] == "woken_not_started"


@pytest.mark.parametrize("step", [1, 12 * HOUR * SECOND])
def test_a_ready_time_ahead_of_the_clock_is_age_zero(cao, tmp_path, clock, step):
    """A mark lasts for the episode, so a clock that steps back must not mark a fresh item."""
    database, settings, _ = cao
    configure(settings, DRY, max_heavy=0)
    with client() as api:
        small(api, tmp_path, clock, "a-1", weight="heavy")
        clock[0] -= step
        refresh(api)
        assert late_of(api, "a-1") is None and late_events(database) == []
        clock[0] = T0
        tick(api, clock, 6 * HOUR - 1)
        assert late_of(api, "a-1") is None
        tick(api, clock, 1)
        assert late_of(api, "a-1")["reason"] == "ready_too_long"


# ------------------------------------------------------------------ D and H. modes and events


def test_dry_run_late_never_becomes_real_late(cao, tmp_path, clock):
    """P1-3: dry-run caps the item and marks it late; `on` starts from nothing."""
    database, settings, engines = cao
    configure(settings, DRY | {"max_per_episode": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 1_800)
        simulated = clock[0]
        assert late_columns(database, "a-1") == (None, None, simulated, "woken_not_started")
        assert reasons(api) == [("late", "a-1")]
        as_on(engines)
        assert late_of(api, "a-1") is None and reasons(api) == []
        assert show(api, "a-1")["wake"]["wake_count"] == 0
        tick(api, clock, 10)
        assert late_of(api, "a-1") is None and len(late_events(database)) == 1
        real_wakes(database, "a-1", 1, clock[0])
        tick(api, clock, 1_800)
        assert late_of(api, "a-1") == {
            "reason": "woken_not_started",
            "since": clock[0],
            "simulated": False,
        }
        assert late_columns(database, "a-1") == (
            clock[0],
            "woken_not_started",
            simulated,
            "woken_not_started",
        )
        (row,) = needs(api)
        assert row["reason"] == "late" and "simulated" not in row
        assert row["waiting_since"] == iso(clock[0])
    assert late_events(database) == [("woken_not_started", True), ("woken_not_started", False)]


def test_a_late_event_carries_only_its_fields(cao, tmp_path, clock):
    from cli_agent_orchestrator.services.backlog import history

    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 6 * HOUR)
        item = show(api, "a-1")
    ((item_id, payload),) = rows(
        database, "SELECT item_id, payload FROM backlog_history WHERE kind='backlog.late'"
    )
    found = json.loads(payload)
    history.BacklogEvent.model_validate(found)
    found.pop("history_id")
    assert item_id == item["item_id"]
    assert found == {
        "late_reason": "ready_too_long",
        "episode_id": item["episode_id"],
        "ready_since": T0,
        "simulated": True,
    }
    assert rows(database, "SELECT COUNT(*) FROM cao_events WHERE kind='backlog.late'") == [(1,)]


@pytest.mark.parametrize("field", ["title", "key", "ask", "action", "terminal_id", "session_name"])
def test_a_banned_field_fails_late_event_validation(field):
    from cli_agent_orchestrator.services.backlog import history

    known = {"late_reason": "ready_too_long", "episode_id": str(uuid4()), "simulated": True}
    history.BacklogEvent(history_id=str(uuid4()), **known)
    with pytest.raises(ValidationError):
        history.BacklogEvent(history_id=str(uuid4()), **known, **{field: "x"})
    with pytest.raises(ValidationError):
        history.BacklogEvent(history_id=str(uuid4()), late_reason="slow")
    with pytest.raises(ValueError):
        history.record(None, "demo", 1, "late", mirror=False, **known, **{field: "x"})


def test_a_quiet_pass_with_a_late_item_writes_nothing(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 1_800)
        tick(api, clock, 6 * HOUR)

        def state():
            return (
                [rows(database, f"SELECT * FROM {table}") for table in sorted(WAKE_TABLES)],
                wake_events(database),
                late_events(database),
            )

        before = state()
        assert len(before[2]) == 1
        for _ in range(2):
            tick(api, clock, 10)
        assert state() == before


def test_marking_an_item_late_moves_last_change_at(cao, tmp_path, clock):
    """With the skip reason unchanged, the late mark alone is a change."""
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 1_799)
        tick(api, clock, 1)
        status = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
    assert status["last_skip_reason"] == "no_wake_ready"
    assert status["last_change_at"] == clock[0]


# ------------------------------------------------------------------ G. needs-you rows


def test_every_reason_is_listed_in_order_with_its_action(cao, tmp_path, clock):
    """One workplace meets every 3a-2 reason: §5.2's order, exact fields and one row per item."""
    database, settings, _ = cao
    configure(settings, DRY, max_heavy=0)
    failing = {"kind": "artifact_present@1", "path": "failing"}
    # Its own path: the artifact its worker leaves must not pass the other items' checks.
    mixed = {"kind": "artifact_present@1", "path": "mixed"}
    with client() as api:
        bound_world(api, tmp_path, clock)
        ready(api, "b-late", weight="heavy")
        ready(api, "a-late", weight="heavy")
        ready(api, "person", check=PERSON)
        ready(api, "mixed", check={"all": [mixed, PERSON]})
        ready(api, "failing", check=failing)
        add(api, "g-1", group="g1")
        add(api, "solo")
        ready(api, "held")
        refresh(api)
        first = clock[0]
        clock[0] += SECOND
        deliver(api, database, tmp_path, "mixed", "mixed")
        clock[0] += SECOND
        attempt = deliver(api, database, tmp_path, "failing", "failing", keep=False)
        clock[0] += SECOND
        add(api, "g-0", group="g1")
        hold = submit(api, "hold", key="held", who="user", on="none", ask="Pick a name")
        refresh(api)
        end_launch(CONDUCTOR)
        clock[0] += SECOND
        refresh(api)
        unbound = clock[0]
        tick(api, clock, 6 * HOUR)
        found = needs(api)
        ids = {
            item["key"]: item["item_id"] for item in api.get(f"{WORKPLACE}/items").json()["items"]
        }

    def item(key, reason, since, action, suffix="", **more):
        return {
            "kind": "backlog_item",
            "id": f"backlog:demo:{ids[key]}:{reason}{suffix}",
            "waiting_since": iso(since),
            "workplace": "demo",
            "item_id": ids[key],
            "key": key,
            "reason": reason,
            "who": "user",
            "action": action,
            **more,
        }

    cao_backlog = "cao backlog {} --workplace demo {}".format
    assert found == [
        {
            "kind": "backlog_workplace",
            "id": "backlog:demo:conductor_unbound",
            "waiting_since": iso(unbound),
            "workplace": "demo",
            "reason": "conductor_unbound",
            "who": "user",
            "action": "cao conductor backlog set --workplace demo",
        },
        item(
            "g-1",
            "approval_required",
            first,
            cao_backlog("approve", "--group=g1"),
            ":g1",
            group="g1",
        ),
        item("solo", "approval_required", first, cao_backlog("approve", "solo")),
        item("person", "person_accept", first, cao_backlog("accept", "person")),
        item("mixed", "person_accept", first + SECOND, cao_backlog("accept", "mixed")),
        item(
            "failing",
            "delivered_check_failing",
            first + 2 * SECOND,
            cao_backlog("close-attempt", f"failing {attempt}"),
        ),
        item(
            "held",
            "user_hold",
            first + 3 * SECOND,
            cao_backlog("release", f"held {hold['request_id']}"),
            ask="Pick a name",
        ),
        item("a-late", "late", clock[0], cao_backlog("show", "a-late"), simulated=True),
        item("b-late", "late", clock[0], cao_backlog("show", "b-late"), simulated=True),
    ]
    for row in found:
        assert datetime.fromisoformat(row["waiting_since"]).utcoffset().total_seconds() == 0


def test_rows_of_one_reason_sort_by_time_before_key(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY, max_heavy=0)
    with client() as api:
        small(api, tmp_path, clock, "z-old", weight="heavy")
        clock[0] += 60 * SECOND
        ready(api, "a-new", weight="heavy")
        refresh(api)
        tick(api, clock, 6 * HOUR - 60)
        tick(api, clock, 60)
        assert reasons(api) == [("late", "z-old"), ("late", "a-new")]


def test_an_item_that_meets_two_reasons_is_listed_under_the_first(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    failing = {"kind": "artifact_present@1", "path": "failing"}
    with client() as api:
        bound_world(api, tmp_path, clock, "mixed", check={"all": [ARTIFACT, PERSON]})
        ready(api, "failing", check=failing)
        ready(api, "person", check=PERSON)
        refresh(api)
        deliver(api, database, tmp_path, "mixed")
        deliver(api, database, tmp_path, "failing", "failing", keep=False)
        for key in ("mixed", "failing"):
            submit(api, "hold", key=key, who="user", on="none", ask="Look")
        tick(api, clock, 6 * HOUR)
        assert late_of(api, "person")["reason"] == "ready_too_long"
        assert reasons(api) == [
            ("person_accept", "mixed"),
            ("person_accept", "person"),
            ("delivered_check_failing", "failing"),
        ]


def test_one_approval_row_per_group_from_its_oldest_item(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        start(api, tmp_path, clock)
        add(api, "z-first", group="my group")
        refresh(api)
        clock[0] += 60 * SECOND
        add(api, "a-second", group="my group")
        add(api, "other", group="g2")
        refresh(api)
        tick(api, clock, 300)
        found = needs(api)
    assert [(row["key"], row["waiting_since"]) for row in found] == [
        ("z-first", iso(T0)),
        ("other", iso(T0 + 60 * SECOND)),
    ]
    assert found[0]["id"].endswith(":approval_required:my group")
    assert found[0]["action"] == "cao backlog approve --workplace demo '--group=my group'"
    assert [row["group"] for row in found] == ["my group", "g2"]
    assert found[1]["action"] == "cao backlog approve --workplace demo --group=g2"


@pytest.mark.parametrize("name", ["release", "my group", "my   group", "-x", "a.b_c:d/e-f 2"])
def test_a_pasted_group_command_names_the_real_group_in_every_shell(cao, tmp_path, clock, name):
    """People paste `action` into a shell, and not every shell follows POSIX."""
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        start(api, tmp_path, clock)
        add(api, "draft", group=name)
        refresh(api)
        (row,) = needs(api)
    # A program, not a shell function: each shell defines functions in its own way.
    stand_in = tmp_path / "bin" / "cao"
    stand_in.parent.mkdir()
    stand_in.write_text("#!/bin/sh\nprintf '%s\\0' \"$@\"\n")
    stand_in.chmod(0o755)
    env = os.environ | {"PATH": f"{stand_in.parent}{os.pathsep}{os.environ['PATH']}"}
    shells = [s for s in ("sh", "bash", "dash", "zsh", "fish", "tcsh") if shutil.which(s)]
    assert "sh" in shells
    for shell in shells:
        ran = subprocess.run([shell, "-c", row["action"]], env=env, capture_output=True, check=True)
        words = ran.stdout.decode().split("\0")[:-1]
        assert words == ["backlog", "approve", "--workplace", "demo", f"--group={name}"], shell


@pytest.mark.parametrize(
    "text",
    [
        # fish reads the backslash and the quote as one escaped quote, which ends the quoting.
        "a\\'; touch PWNED; #",
        "back\\slash",
        "it's",
        "wow!",
        "$HOME",
        "$(touch PWNED)",
        "`touch PWNED`",
        "a;b",
        "touch PWNED #",
        "<group>",
        "~",
        "é",
        "a\u00a0b",
        "echo hi\ntouch PWNED #",
        "a\x03b",
        "a\x1b[31mb",
        "a\u202eb",
    ],
)
def test_written_text_that_a_shell_could_read_differently_gets_no_command(
    cao, tmp_path, clock, text
):
    """The group and a hold's ask stay in their own fields."""
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        hold = submit(api, "hold", key="a-1", who="user", on="none", ask=text)
        add(api, "draft", group=text)
        refresh(api)
        approve, release = needs(api)
    assert (approve["reason"], approve["group"]) == ("approval_required", text)
    assert "action" not in approve
    assert release["ask"] == text
    assert release["action"] == f"cao backlog release --workplace demo a-1 {hold['request_id']}"


def test_an_approval_row_dates_from_when_the_item_entered_the_rule(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        start(api, tmp_path, clock)
        add(api, "a-1")
        hold = submit(api, "hold", key="a-1", who="agent", on="none", ask="Wait")
        refresh(api)
        assert reasons(api) == []
        submit(api, "release", key="a-1", hold_id=hold["request_id"])
        tick(api, clock, 60)
        tick(api, clock, 300)
        (row,) = needs(api)
        assert (row["reason"], row["waiting_since"]) == ("approval_required", iso(T0 + 60 * SECOND))


@pytest.mark.parametrize(
    ("check", "keep", "accepted", "listed"),
    [
        ({"all": [ARTIFACT, PERSON]}, True, False, True),
        ({"all": [ARTIFACT, PERSON]}, False, False, False),
        ({"any": [ARTIFACT, PERSON]}, False, False, True),
        ({"all": [ARTIFACT, PERSON]}, False, True, False),
        ({"all": [ARTIFACT, PERSON, PERSON | {"who": "someone-else"}]}, True, False, False),
    ],
)
def test_a_person_row_only_when_accepting_can_change_the_outcome(
    cao, tmp_path, clock, check, keep, accepted, listed
):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        bound_world(api, tmp_path, clock, "a-1", check=check)
        deliver(api, database, tmp_path, "a-1", keep=keep)
        if accepted:
            accept(api, "a-1")
            assert show(api, "a-1")["rule"] == "attempt_delivered"
        assert reasons(api) == ([("person_accept", "a-1")] if listed else [])


def test_a_ready_person_only_item_no_one_here_can_accept_is_late_not_person(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", check=PERSON | {"who": "someone-else"})
        assert reasons(api) == []
        tick(api, clock, 6 * HOUR)
        assert reasons(api) == [("late", "a-1")]


def test_a_delivered_row_keeps_its_time_across_a_source_outage(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        register(api, tmp_path)
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        assert conductor_put(api).status_code == 202
        feed(api, 1)
        ready(api, "mixed", check={"all": [ARTIFACT, PERSON]}, source_key="feed")
        refresh(api)
        deliver(api, database, tmp_path, "mixed")
        delivered = clock[0]
        tick(api, clock, 601)
        assert show(api, "mixed")["rule"] == "source_unavailable" and reasons(api) == []
        tick(api, clock, 60, generation=2)
        (row,) = needs(api)
        assert (row["reason"], row["waiting_since"]) == ("person_accept", iso(delivered))


def test_a_ready_item_a_worker_can_finish_is_not_a_person_row(cao, tmp_path, clock):
    """Accepting would pass this check, but a worker can too, so it waits for no one."""
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", check={"any": [ARTIFACT, PERSON]})
        assert reasons(api) == []


def test_rows_whose_history_is_gone_date_from_the_last_refresh(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        bound_world(api, tmp_path, clock, "mixed", check={"all": [ARTIFACT, PERSON]})
        add(api, "draft")
        deliver(api, database, tmp_path, "mixed")
        tick(api, clock, 60)
        execute(
            database,
            """DELETE FROM backlog_history
               WHERE kind IN ('backlog.state_changed','backlog.attempt_delivered')""",
        )
        assert [(row["key"], row["waiting_since"]) for row in needs(api)] == [
            ("draft", iso(clock[0])),
            ("mixed", iso(clock[0])),
        ]


@pytest.mark.parametrize("who", ["User", "USER", "agent"])
def test_only_a_hold_on_exactly_user_is_a_user_hold(cao, tmp_path, clock, who):
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        submit(api, "hold", key="a-1", who=who, on="none", ask="Wait")
        tick(api, clock, 10)
        assert show(api, "a-1")["rule"] == "active_hold"
        assert reasons(api) == []


def test_two_user_holds_give_one_row_and_a_released_one_none(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        old = submit(api, "hold", key="a-1", who="user", on="none", ask="First")
        refresh(api)
        clock[0] += SECOND
        new = submit(api, "hold", key="a-1", who="user", on="none", ask="Second")
        refresh(api)
        (row,) = needs(api)
        assert row["ask"] == "First" and old["request_id"] in row["action"]
        submit(api, "release", key="a-1", hold_id=old["request_id"])
        refresh(api)
        (row,) = needs(api)
        assert row["ask"] == "Second" and new["request_id"] in row["action"]
        submit(api, "release", key="a-1", hold_id=new["request_id"])
        refresh(api)
        assert reasons(api) == []


def test_an_unbound_conductor_folds_the_too_long_rows_in_on(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2", "a-3", bound=False)
        as_on(engines)
        (row,) = needs(api)
        assert row["reason"] == "conductor_unbound" and "ready_count" not in row
        real_wakes(database, "a-3", 3, clock[0])
        tick(api, clock, 6 * HOUR)
        found = needs(api)
        assert [(r["reason"], r.get("key")) for r in found] == [
            ("conductor_unbound", None),
            ("late", "a-3"),
        ]
        assert found[0]["ready_count"] == 2 and found[0]["waiting_since"] == iso(T0)
        # Bound again, each late item has its own row.
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        assert conductor_put(api).status_code == 202
        tick(api, clock, 10)
        assert reasons(api) == [("late", "a-1"), ("late", "a-2"), ("late", "a-3")]


def test_an_unbound_conductor_folds_nothing_in_a_dry_run(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2", bound=False)
        tick(api, clock, 6 * HOUR)
        found = needs(api)
    assert [(row["reason"], row.get("simulated")) for row in found] == [
        ("conductor_unbound", None),
        ("late", True),
        ("late", True),
    ]
    assert "ready_count" not in found[0]


def test_the_unbound_row_needs_a_pass_and_open_work(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        as_on(engines)
        tick(api, clock, 6 * HOUR)
        assert reasons(api) == [("late", "a-1")]
        cleared = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": uuid4().hex})
        assert cleared.status_code == 202
        # The clear is pending: no pass has found the workplace unbound, so nothing is folded.
        assert preview(api)["conductor_gate"] == "unbound"
        assert reasons(api) == [("late", "a-1")]
        tick(api, clock, 10)
        assert reasons(api) == [("conductor_unbound", None)]
        submit(api, "park", key="a-1", reason="Later")
        tick(api, clock, 10)
        assert rows(database, "SELECT unbound_since FROM backlog_wake_workplace") != [(None,)]
        assert needs(api) == []


def test_a_live_conductor_has_no_unbound_row_whatever_was_stored(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        execute(database, "UPDATE backlog_wake_workplace SET unbound_since=?", T0)
        assert reasons(api) == []


def test_another_workplace_keeps_its_own_late_items_and_rows(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY, max_heavy=0)
    root = tmp_path / "other"
    root.mkdir()
    with client() as api:
        small(api, tmp_path, clock, "same", weight="heavy")
        register(api, root, slug="other")
        for key, fields in (("same", {"weight": "heavy"}), ("person", {"check": PERSON})):
            add(api, key, path=OTHER, **fields)
            submit(api, "approve", key=key, path=OTHER)
        add(api, "held", path=OTHER)
        add(api, "draft", group="g1", path=OTHER)
        submit(api, "hold", key="held", who="user", on="none", ask="Look", path=OTHER)
        assert api.post(f"{OTHER}/refresh").status_code == 200
        clock[0] += 6 * HOUR * SECOND
        assert api.post(f"{OTHER}/refresh").status_code == 200
        assert reasons(api, OTHER) == [
            ("conductor_unbound", None),
            ("approval_required", "draft"),
            ("person_accept", "person"),
            ("user_hold", "held"),
            ("late", "same"),
        ]
        assert {row["workplace"] for row in needs(api, OTHER)} == {"other"}
        assert reasons(api) == [] and late_of(api, "same") is None
        refresh(api)
        assert reasons(api) == [("late", "same")]
        assert needs(api)[0]["item_id"] == show(api, "same")["item_id"]
    assert len(late_events(database)) == 3


def test_each_unbound_workplace_keeps_its_own_time(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY)
    root = tmp_path / "other"
    root.mkdir()
    with client() as api:
        small(api, tmp_path, clock, "a-1", bound=False)
        clock[0] += 60 * SECOND
        register(api, root, slug="other")
        add(api, "b-1", path=OTHER)
        submit(api, "approve", key="b-1", path=OTHER)
        assert api.post(f"{OTHER}/refresh").status_code == 200
        assert [row["waiting_since"] for row in needs(api)] == [iso(T0)]
        assert [row["waiting_since"] for row in needs(api, OTHER)] == [iso(T0 + 60 * SECOND)]


def test_a_needs_you_read_writes_nothing(cao, tmp_path, clock, monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", bound=False)
        clock[0] += 6 * HOUR * SECOND
        changes = []
        original = runtime.connect

        class Counted:
            def __init__(self, *args, **kwargs):
                self.manager = original(*args, **kwargs)

            def __enter__(self):
                self.connection = self.manager.__enter__()
                return self.connection

            def __exit__(self, *exc):
                changes.append((self.connection.total_changes, self.connection.in_transaction))
                return self.manager.__exit__(*exc)

        def state():
            return (
                rows(database, "SELECT MAX(seq) FROM cao_events"),
                rows(database, "SELECT MAX(sequence) FROM backlog_history"),
                [rows(database, f"SELECT * FROM {table}") for table in sorted(WAKE_TABLES)],
            )

        before = state()
        monkeypatch.setattr(runtime, "connect", Counted)
        # The item is old enough to be late, but only a pass marks it.
        assert reasons(api) == [("conductor_unbound", None)]
        assert late_of(api, "a-1") is None
        monkeypatch.setattr(runtime, "connect", original)
        assert changes and set(changes) == {(0, True)}
        assert state() == before


def test_the_needs_you_route_has_the_backlog_read_guards(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert api.get(NEEDS_YOU).json() == {"items": []}
        assert api.get("/backlog/workplaces/missing/needs-you").status_code == 404
        assert api.get("/backlog/workplaces/Bad_Slug/needs-you").status_code == 422
        assert api.get(NEEDS_YOU, headers={"X-Forwarded-For": "10.0.0.1"}).status_code == 403
        assert NEEDS_YOU_ROUTE in api.get("/openapi.json").json()["paths"]


def test_events_logs_and_wake_rows_carry_no_text_and_rows_only_their_fields(
    cao, tmp_path, clock, caplog
):
    ask = "Ask canary 71c0"
    database, settings, _ = cao
    configure(settings, DRY)
    with caplog.at_level(logging.DEBUG):
        with client() as api:
            small(api, tmp_path, clock, KEY_CANARY, title=TITLE_CANARY)
            add(api, "held", title=TITLE_CANARY)
            submit(api, "hold", key="held", who="user", on="none", ask=ask)
            end_launch(CONDUCTOR)
            tick(api, clock, 6 * HOUR)
            found = needs(api)
    base = {"kind", "id", "waiting_since", "workplace", "reason", "who", "action"}
    assert [set(row) - base for row in found] == [
        set(),
        {"item_id", "key", "ask"},
        {"item_id", "key", "simulated"},
    ]
    for canary in (TITLE_CANARY, CONDUCTOR, SESSION, str(tmp_path)):
        assert canary not in json.dumps(found), canary
    stored = [repr(rows(database, f"SELECT * FROM {table}")) for table in sorted(WAKE_TABLES)]
    for table in ("backlog_history", "cao_events"):
        events = rows(database, f"SELECT payload FROM {table} WHERE kind='backlog.late'")
        assert len(events) == 1
        stored.append(repr(events))
    logs = [r.getMessage() for r in caplog.records if r.name.startswith("cli_agent_orchestrator")]
    for canary in (TITLE_CANARY, KEY_CANARY, ask, CONDUCTOR, SESSION):
        assert not any(canary in text for text in stored), canary
    for canary in (TITLE_CANARY, KEY_CANARY, ask):
        assert not any(canary in line for line in logs), canary


def test_the_needs_you_leaf_prints_rows_and_json(cao, tmp_path, clock, monkeypatch):
    from cli_agent_orchestrator.utils import api_http

    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", bound=False)
        # A bell and a line break, then a direction override and a C1 escape: not only ASCII.
        add(api, "draft", group="g\x1b[31m\x07\n1\u202e\x9b2")
        add(api, "odd", group="é!")
        ready(api, "held")
        submit(api, "hold", key="held", who="user", on="none", ask="Pick\n$(touch x)\u202e\x9b")
        tick(api, clock, 6 * HOUR)

        def get(target, **kwargs):
            kwargs.pop("allow_redirects", None)
            kwargs.pop("timeout", None)
            return api.get("/backlog" + target.split("/backlog", 1)[-1], **kwargs)

        monkeypatch.setattr(api_http, "get", get)
        command = ["backlog", "needs-you", "--workplace", "demo"]
        raw = CliRunner().invoke(cli, [*command, "--json"])
        assert raw.exit_code == 0, raw.output
        assert json.loads(raw.output)["items"] == needs(api)
        text = CliRunner().invoke(cli, command)
        assert text.exit_code == 0, text.output
        # Split on line breaks only: `splitlines` would also split on what the filter removes.
        lines = text.output.removesuffix("\n").split("\n")
        assert [line.split("  ")[:2] for line in lines if not line.startswith(" ")] == [
            ["conductor_unbound", "demo"],
            ["approval_required", "draft"],
            ["approval_required", "odd"],
            ["user_hold", "held"],
            ["late", "a-1"],
        ]
        assert lines[0].endswith("  cao conductor backlog set --workplace demo")
        # Text someone wrote has its own line, apart from the command, with no control character.
        for line in (lines[1], lines[3]):
            assert line.endswith("  no command for this group name: approve its items by key")
        assert (lines[2], lines[4]) == ("    group: g?[31m??1??2", "    group: é!")
        assert "cao backlog release --workplace demo held " in lines[5]
        assert lines[6] == "    ask: Pick?$(touch x)??"
        assert "(simulated)" in lines[7] and "(simulated)" not in lines[0]
        assert len(lines) == 8
        # `list` still prints with the extra `late` field.
        listed = CliRunner().invoke(cli, ["backlog", "list", "--workplace", "demo"])
        assert listed.exit_code == 0 and "a-1  ready" in listed.output
        empty = CliRunner().invoke(cli, ["backlog", "needs-you", "--workplace", "Bad_Slug"])
        assert empty.exit_code == 1 and "invalid workplace slug" in empty.output
