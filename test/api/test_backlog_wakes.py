"""Backlog wakes, part 3a-1: activation, the ledger, the dry-run pass and the preview (#1648).

The wake rule's gates, its episodes and its ledger, simulated with ``backlog.wake.mode: dry_run``.
3a-1 never delivers: no inbox row, no claim route and no hook. With the mode absent or ``off``
every surface is byte-identical to the fixtures captured at the 2c merge
(``test/fixtures/backlog_wakes_off``).
"""

import json
import logging
import re
import sqlite3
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
    backlog_paths,
    clock,
    feed,
    observe,
    rows,
    tables,
)
from test.api.test_backlog_conductor import (  # noqa: F401
    CONDUCTOR,
    cao,
    conductor_put,
    end_launch,
    terminal,
)
from uuid import uuid4

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "backlog_wakes_off"
T0 = 1_766_300_000_000
SECOND = 1_000
WAKE_TABLES = {
    "backlog_wake_episodes",
    "backlog_wakes",
    "backlog_wake_items",
    "backlog_wake_workplace",
}
WAKE_ROUTES = {
    "/backlog/workplaces/{workplace}/wakes",
    "/backlog/workplaces/{workplace}/wakes/preview",
    "/backlog/workplaces/{workplace}/needs-you",
}
WORLD_KEYS = ("g-1", "h-a", "h-b", "h-live", "l-a", "l-b", "l-c", "p-1")
DRY = {"mode": "dry_run"}
TITLE_CANARY = "Wake title canary 4f1e"
KEY_CANARY = "roadmap:wakecanary"


@pytest.fixture(autouse=True)
def only_the_tests_own_passes(monkeypatch):
    """Keep the server's background refresh from running a wake pass between a test's steps.

    Its first pass starts with the server and can run late, after the conductor's bind. It then
    writes a skip or uses up a one-shot hook. Every test here calls the refreshes it needs.
    """
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    async def no_pass(self, workplaces=None):
        pass

    monkeypatch.setattr(runtime.RefreshLoop, "_refresh_due", no_pass)


# ------------------------------------------------------------------ settings and the world


def configure(settings, wake=None, *, mcp=False, max_heavy=2, ttl=86_400, attempts=True):
    block: dict = {"enabled": True, "max_heavy": max_heavy}
    if attempts:
        block["attempts"] = {"enabled": True, "external_ttl_seconds": ttl}
    if mcp:
        block["mcp"] = {"enabled": True}
    if wake is not None:
        block["wake"] = wake
    settings.write_text(
        json.dumps({"backlog": block, "tasks": {"enabled": True}, "events": {"enabled": True}})
    )


def add(api, key, *, weight="light", priority=0, check=ARTIFACT, title=None, **fields):
    return submit(
        api,
        "add",
        key=key,
        title=title or f"Item {key}",
        check=check,
        weight=weight,
        priority=priority,
        **fields,
    )


def ready(api, key, **fields):
    add(api, key, **fields)
    approval(api, key)


def start(api, tmp_path, clock, *, bound=True):
    """A registered workplace at T0 whose bind (when ``bound``) applies at the next refresh."""
    clock[0] = T0
    register(api, tmp_path)
    if bound:
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        response = conductor_put(api)
        assert response.status_code == 202, response.text


def build_world(api, tmp_path, clock, *, bound=True):
    """§8.3 `wake_world`: three light, two heavy, one approval, one person-only and one live heavy.

    l-c reads the one source. h-live carries the heavy external attempt, so `max_heavy=2` leaves
    one heavy slot. The conductor's bind applies at the first refresh unless ``bound`` is false.
    """
    start(api, tmp_path, clock, bound=bound)
    feed(api, 1)
    ready(api, "l-a", priority=2)
    ready(api, "h-a", weight="heavy")
    ready(api, "h-live", weight="heavy")
    add(api, "g-1", group="g1")
    refresh(api)
    observe(api, "h-live", ref="ext-1")
    clock[0] += 60 * SECOND
    ready(api, "l-b", priority=2)
    ready(api, "h-b", weight="heavy")
    refresh(api)
    clock[0] += 60 * SECOND
    ready(api, "l-c", priority=1, source_key="feed")
    ready(api, "p-1", check=PERSON)
    feed(api, 2)
    refresh(api)


_PATTERNS = (
    ("uuid", re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")),
    ("hex64", re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")),
)


def normalise(text: str) -> str:
    """Stable ids for one document: each UUID and digest becomes a numbered placeholder."""
    text = re.sub(r'"duration_ms":\d+', '"duration_ms":0', text)
    for name, pattern in _PATTERNS:
        seen: dict[str, str] = {}

        def stable(match, seen=seen, name=name):
            return seen.setdefault(match.group(0), f"<{name}:{len(seen)}>")

        text = pattern.sub(stable, text)
    return text


def outputs(api) -> dict[str, str]:
    """Every flag-off surface §8.3 pins: status, list, show, `/needs-you`, routes and help."""

    def text(path, **params):
        response = api.get(path, params=params)
        assert response.status_code == 200, (path, response.text)
        return response.text

    listed = api.get(f"{WORKPLACE}/items").json()["items"]
    found = {
        "status": text("/backlog/status"),
        "status_demo": text("/backlog/status", workplace="demo"),
        "list": text(f"{WORKPLACE}/items"),
        "needs_you": text("/needs-you"),
        "paths": json.dumps(sorted(backlog_paths(api))),
        "help": CliRunner().invoke(cli, ["backlog", "--help"]).output,
    }
    for item in listed:
        found["show_" + item["key"]] = text(f"{WORKPLACE}/items/{item['item_id']}")
    return {name: normalise(value) for name, value in found.items()}


def fixtures() -> dict[str, str]:
    return {path.stem: path.read_text() for path in sorted(FIXTURES.glob("*.txt"))}


@pytest.fixture
def own_needs_you(cao, monkeypatch, request):
    """`cao`, with `/needs-you` reading only this test's database and an empty status cache.

    `cao` moves the backlog and terminal rows, but refused workflow plans are read through the
    `DATABASE_FILE` that `plan_requests` and `approval_store` imported, and terminal questions
    through the status monitor's cache. Under xdist another test's plans would land in the
    byte comparison.
    """
    from sqlalchemy import create_engine

    from cli_agent_orchestrator.clients import database as db_client
    from cli_agent_orchestrator.services import approval_store, plan_requests
    from cli_agent_orchestrator.services import status_monitor as status_monitor_module

    database = cao[0]
    engine = create_engine(f"sqlite:///{database}", connect_args={"check_same_thread": False})
    request.addfinalizer(engine.dispose)
    monkeypatch.setattr(db_client, "engine", engine)
    monkeypatch.setattr(approval_store, "DATABASE_FILE", database, raising=False)
    monkeypatch.setattr(plan_requests, "DATABASE_FILE", database, raising=False)
    monkeypatch.setattr(status_monitor_module.status_monitor, "_last_status", {})
    db_client._migrate_workflow_plan_approval()
    db_client._migrate_workflow_plan_request()
    return cao


def without_wake(text: str) -> str:
    value = json.loads(text)
    value.pop("wake", None)
    value.pop("wake_reason", None)
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def show_text(api, key):
    return api.get(f"{WORKPLACE}/items/{show(api, key)['item_id']}").text


def engine(engines):
    return engines[-1]


def preview(api):
    response = api.get(f"{WORKPLACE}/wakes/preview")
    assert response.status_code == 200, response.text
    return response.json()


def decisions(api):
    return {item["key"]: item["decision"] for item in preview(api)["items"]}


def ledger(database, path="dry_run"):
    return rows(
        database,
        "SELECT wake_id, status, conductor_gate, conductor_launch_id, refresh_id, created_at "
        "FROM backlog_wakes WHERE path=? ORDER BY created_at",
        path,
    )


def woken(database, wake_id):
    return [
        key
        for (key,) in rows(
            database,
            """SELECT i.item_key FROM backlog_wake_items w JOIN backlog_items i
               ON i.workplace=w.workplace AND i.item_id=w.item_id
               WHERE w.wake_id=? ORDER BY w.position""",
            wake_id,
        )
    ]


def newest_woken(database):
    """The keys of the wake recorded last, in history order, whatever the clock said."""
    sent = wake_events(database, "wake_sent")
    assert sent, "expected a wake_sent event"
    return woken(database, sent[-1][2]["wake_id"])


def last_woken(database):
    found = ledger(database)
    assert found, "expected a dry-run ledger row"
    return woken(database, found[-1][0])


def episode(database, key):
    return rows(
        database,
        """SELECT e.episode_id, e.wake_count, e.last_wake_at, e.dry_run_count, e.dry_run_last_at,
                  e.closed_at
           FROM backlog_wake_episodes e JOIN backlog_items i
           ON i.workplace=e.workplace AND i.item_id=e.item_id
           WHERE i.item_key=? ORDER BY e.ready_since, e.rowid""",
        key,
    )


def wake_events(database, kind=None):
    found = rows(
        database,
        "SELECT kind, item_id, payload FROM backlog_history WHERE kind GLOB 'backlog.wake_*' "
        "ORDER BY sequence",
    )
    return [
        (k, item_id, json.loads(payload))
        for k, item_id, payload in found
        if kind is None or k == "backlog." + kind
    ]


def tick(api, clock, seconds, generation=None):
    clock[0] += seconds * SECOND
    if generation is not None:
        feed(api, generation)
    return refresh(api)


def small(api, tmp_path, clock, *keys, bound=True, **fields):
    """One registered workplace with light, source-free ready items, all applied in one refresh."""
    start(api, tmp_path, clock, bound=bound)
    for key in keys:
        ready(api, key, **fields)
    return refresh(api)


def skip_next_pass(engines, database):
    """Move ``input_revision`` under the next pass, so it selects nothing and creates nothing."""

    def move(slug):
        engine(engines).pause_before_wake = None
        with closing_transaction(sqlite3.connect(database)) as connection:
            connection.execute(
                "UPDATE backlog_workplaces SET input_revision=input_revision+1 WHERE slug=?",
                (slug,),
            )
            connection.commit()

    engine(engines).pause_before_wake = move


def heavy_world(api, tmp_path, clock):
    """h-live's external attempt is live; h-a and h-b become ready together 300 s later."""
    start(api, tmp_path, clock)
    feed(api, 1)
    ready(api, "h-live", weight="heavy")
    refresh(api)
    observe(api, "h-live", ref="ext-1")
    ready(api, "h-a", weight="heavy")
    ready(api, "h-b", weight="heavy")
    tick(api, clock, 300)


# ------------------------------------------------------------------ A. flag off is the 2c merge


@pytest.mark.parametrize("variant", ["absent", "off"])
def test_flag_off_is_byte_identical_to_the_2c_merge(own_needs_you, tmp_path, clock, variant):
    database, settings, _ = own_needs_you
    configure(settings, None if variant == "absent" else {"mode": "off"})
    with client() as api:
        build_world(api, tmp_path, clock)
        found = outputs(api)
        assert backlog_paths(api).isdisjoint(WAKE_ROUTES)
    assert found == fixtures()
    assert not tables(database) & WAKE_TABLES
    assert rows(database, "SELECT * FROM backlog_component_schema WHERE component='wakes'") == []
    assert wake_events(database) == []


@pytest.mark.parametrize(
    ("variant", "wake", "mode", "reason"),
    [
        ("bogus", {"mode": "bogus"}, "invalid_settings", None),
        ("non_string", {"mode": True}, "invalid_settings", None),
        ("max_items", {"mode": "dry_run", "max_items": 11}, "invalid_settings", None),
        ("message", {"mode": "dry_run", "message": "true"}, "invalid_settings", None),
        ("mcp_off", {"mode": "on"}, "unavailable", "mcp_off"),
        ("not_object", "dry_run", "invalid_settings", None),
    ],
)
def test_unavailable_and_invalid_differ_from_off_only_in_status(
    own_needs_you, tmp_path, clock, variant, wake, mode, reason
):
    database, settings, _ = own_needs_you
    configure(settings, wake)
    with client() as api:
        build_world(api, tmp_path, clock)
        found = outputs(api)
        for path in ("/backlog/status", "/backlog/status?workplace=demo"):
            body = api.get(path).json()
            assert body["wake"] == mode
            assert body.get("wake_reason") == reason
            assert ("wake_reason" in body) is (reason is not None)
    expected = fixtures()
    for name in ("status", "status_demo"):
        assert without_wake(found.pop(name)) == without_wake(expected.pop(name))
    assert found == expected
    assert not tables(database) & WAKE_TABLES
    assert wake_events(database) == []


def test_on_in_a_3a1_binary_is_unavailable_with_no_delivery_path(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, {"mode": "on"}, mcp=True)
    with client() as api:
        build_world(api, tmp_path, clock)
        body = api.get("/backlog/status").json()
        assert (body["wake"], body["wake_reason"]) == ("unavailable", "no_delivery_path")
        assert backlog_paths(api).isdisjoint(WAKE_ROUTES)
    assert not tables(database) & WAKE_TABLES


def test_wakes_need_effective_attempts(isolated, tmp_path):
    _, settings = isolated
    settings.write_text(
        json.dumps(
            {
                "backlog": {
                    "enabled": True,
                    "attempts": {"enabled": True, "external_ttl_seconds": 0},
                    "wake": DRY,
                },
                "tasks": {"enabled": True},
            }
        )
    )
    with client() as api:
        body = api.get("/backlog/status").json()
    assert body["attempts"] == "invalid_settings"
    assert (body["wake"], body["wake_reason"]) == ("unavailable", "attempts_not_effective")


@pytest.mark.parametrize("wake", [None, {"mode": "off"}, {"mode": "bogus"}, {"mode": "on"}])
def test_no_wake_route_answers_unlike_an_unknown_path(cao, tmp_path, clock, wake):
    _, settings, _ = cao
    configure(settings, wake)
    with client() as api:
        small(api, tmp_path, clock, "one", bound=False)
        unknown = api.get(f"{WORKPLACE}/nothing-here")
        for suffix in ("/wakes", "/wakes/preview", "/needs-you"):
            response = api.get(WORKPLACE + suffix)
            assert (response.status_code, response.content) == (
                unknown.status_code,
                unknown.content,
            )


@pytest.mark.parametrize(
    ("wake", "visible"),
    [(None, False), ({"mode": "off"}, False), ({"mode": "bogus"}, False), (DRY, True)],
)
def test_the_wakes_leaf_is_found_only_while_wakes_are_active(isolated, wake, visible):
    _, settings = isolated
    configure(settings, wake)
    runner = CliRunner()
    listed = runner.invoke(cli, ["backlog", "--help"])
    assert listed.exit_code == 0, listed.output
    assert bool(re.search(r"^\s+wakes\s", listed.output, re.M)) is visible
    called = runner.invoke(cli, ["backlog", "wakes", "--help"])
    if visible:
        assert called.exit_code == 0, called.output
    else:
        assert called.exit_code == 2
        assert "No such command" in called.output


def test_the_wakes_leaf_hides_with_attempts_off(isolated):
    _, settings = isolated
    configure(settings, DRY, attempts=False)
    called = CliRunner().invoke(cli, ["backlog", "wakes", "--help"])
    assert called.exit_code == 2 and "No such command" in called.output


@pytest.mark.parametrize(
    ("wake", "count"),
    [
        (None, 156),
        ({"mode": "off"}, 156),
        ({"mode": "bogus"}, 156),
        ({"mode": "on"}, 156),
        (DRY, 158),
    ],
)
def test_click_leaf_count_follows_the_wakes_predicate(isolated, wake, count):
    from test.test_command_catalog_matches_click import _click_leaves

    _, settings = isolated
    configure(settings, wake)
    assert len(_click_leaves()) == count


# ------------------------------------------------------------------ B. migration


def test_dry_run_creates_the_wake_tables_and_component_row(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
    assert WAKE_TABLES <= tables(database)
    assert rows(
        database, "SELECT version FROM backlog_component_schema WHERE component='wakes'"
    ) == [(1,)]
    assert rows(database, "SELECT version FROM backlog_schema") == [(1,)]


def test_an_incompatible_wake_table_stops_the_server(cao, tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database, settings, _ = cao
    configure(settings, DRY)
    migration.migrate(database)
    migration.migrate_attempts(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE backlog_wakes (workplace TEXT, wake_id TEXT)")
        connection.commit()
    with pytest.raises(RuntimeError, match="backlog schema migration failed"):
        with client():
            pass


def test_a_stored_newer_wakes_version_is_served_and_unknown_rows_count_for_nobody(
    cao, tmp_path, clock
):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE backlog_component_schema SET version=2 WHERE component='wakes'")
        connection.execute(
            """INSERT INTO backlog_wakes (workplace,wake_id,path,status,conductor_launch_id,
               conductor_gate,created_at,server_instance_id) VALUES
               ('demo',?,'message','future_status',1,'live',?,'x')""",
            ("f" * 32, T0 - 1),
        )
        connection.commit()
    with client() as api:
        status = api.get("/backlog/status", params={"workplace": "demo"}).json()
        assert status["wake"]["outstanding"] is None
        listed = api.get(f"{WORKPLACE}/wakes").json()["wakes"]
        assert "f" * 32 not in {wake["wake_id"] for wake in listed}
    assert rows(
        database, "SELECT status, version FROM backlog_wakes WHERE wake_id=?", "f" * 32
    ) == [("future_status", 0)]
    assert rows(
        database, "SELECT version FROM backlog_component_schema WHERE component='wakes'"
    ) == [(2,)]


def test_the_launch_id_reads_back_as_int_and_an_outstanding_row_is_current(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
        ((wake_id, _, gate, launch, _, _),) = ledger(database)
        bound = api.get(f"{WORKPLACE}/conductor").json()
        assert gate == "live"
        assert type(launch) is int
        with closing_transaction(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            from cli_agent_orchestrator.services.backlog import conductor

            assert conductor.live_binding(connection, "demo") == launch
            connection.execute(
                """INSERT INTO backlog_wakes (workplace,wake_id,path,status,conductor_launch_id,
                   conductor_gate,created_at,server_instance_id) VALUES
                   ('demo',?,'message','queued',?,'live',?,'x')""",
                ("a" * 32, launch, clock[0]),
            )
            connection.commit()
        status = api.get("/backlog/status", params={"workplace": "demo"}).json()
        assert status["wake"]["outstanding"] == "a" * 32
        assert bound["conductor"] == "live"


# ------------------------------------------------------------------ C. the gates


def test_the_world_preview_reports_each_first_failing_gate(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_items": 10})
    with client() as api:
        build_world(api, tmp_path, clock)
        # The first refresh woke l-a, h-a and h-live, while h-live's attempt was not yet seen.
        assert [woken(database, wake_id) for wake_id, *_ in ledger(database)] == [
            ["l-a", "h-a", "h-live"]
        ]
        body = preview(api)
        found = {item["key"]: item for item in body["items"]}
        assert body["mode"] == "dry_run" and body["as_of"] == clock[0]
        assert body["conductor_gate"] == "live"
        assert body["workplace_gate"] == "conductor_spacing" and body["would_send"] == []
        assert {key: found[key]["decision"] for key in found} == {
            "l-a": "spacing",
            "l-b": "would_wake",
            "l-c": "would_wake",
            "h-a": "spacing",
            "h-b": "would_wake",
            "p-1": "no_worker_check",
        }
        assert [found[key]["ready_before_counts"] for key in ("l-a", "h-a", "p-1")] == [
            True,
            True,
            False,
        ]
        assert found["l-a"]["wake_count"] == 1 and found["h-b"]["wake_count"] == 0
        assert {"item_id", "weight", "priority", "ready_since", "episode_id"} <= set(found["l-a"])
        assert [item["key"] for item in body["items"]] == [
            "l-a",
            "l-b",
            "l-c",
            "h-a",
            "h-b",
            "p-1",
        ]
        tick(api, clock, 180)
        assert last_woken(database) == ["l-b", "l-c", "h-b"]


def test_a_suspended_episode_is_not_ready(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        start(api, tmp_path, clock)
        feed(api, 1)
        ready(api, "src", source_key="feed")
        ready(api, "plain")
        refresh(api)
        assert last_woken(database) == ["plain", "src"]
        before = episode(database, "src")
        tick(api, clock, 1_801)
        item = show(api, "src")
        assert (item["state"], item["rule"]) == ("unknown", "source_unavailable")
        assert decisions(api)["src"] == "not_ready"
        assert last_woken(database) == ["plain"]
        # The suspended episode keeps its row and its count.
        assert episode(database, "src") == before
        tick(api, clock, 1, generation=2)
        assert show(api, "src")["episode_id"] == before[0][0]
        assert episode(database, "src")[0][3] == 1


def test_an_attempt_reserved_after_the_refresh_is_attempt_live(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:

        def reserve(slug):
            engine(engines).pause_before_wake = None
            with closing_transaction(sqlite3.connect(database)) as connection:
                (item_id,) = connection.execute(
                    "SELECT item_id FROM backlog_items WHERE item_key='one'"
                ).fetchone()
                connection.execute(
                    """INSERT INTO backlog_requests
                       (workplace,request_id,fingerprint,actor,trust,channel,intent,received_at)
                       VALUES ('demo',?,'f','local-operator','advisory','http','{}',1)""",
                    ("e" * 64,),
                )
                connection.execute(
                    """INSERT INTO backlog_attempts
                       (workplace,attempt_id,item_id,request_id,kind,status,opened_by,weight,actor,
                        trust,opened_at,version)
                       VALUES ('demo',?,?,?,'task','reserved','start','light','local-operator',
                               'advisory',1,1)""",
                    ("e" * 64, item_id, "e" * 64),
                )
                connection.commit()

        engine(engines).pause_before_wake = reserve
        small(api, tmp_path, clock, "one", "two")
        assert show(api, "one")["state"] == "ready"
        assert last_woken(database) == ["two"]
        assert decisions(api)["one"] == "attempt_live"


def test_a_person_only_item_is_never_woken(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "person", check=PERSON)
        for _ in range(5):
            assert decisions(api) == {"person": "no_worker_check"}
            tick(api, clock, 1_800)
        assert ledger(database) == []
        assert episode(database, "person")[0][3] == 0


def test_a_source_that_expires_between_the_refresh_and_the_pass_is_source_unavailable(
    cao, tmp_path, clock
):
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:
        start(api, tmp_path, clock)
        feed(api, 1)
        refresh(api)
        clock[0] += 590 * SECOND
        ready(api, "src", source_key="feed")
        ready(api, "plain")

        def expire(slug):
            engine(engines).pause_before_wake = None
            clock[0] += 20 * SECOND

        engine(engines).pause_before_wake = expire
        refresh(api)
        assert show(api, "src")["state"] == "ready"
        assert last_woken(database) == ["plain"]
        assert decisions(api)["src"] == "source_unavailable"


# At exactly SOURCE_TTL_MS the projection is stale, as a source is unavailable at its TTL.
@pytest.mark.parametrize(("age", "stale"), [(599, False), (600, True), (601, True)])
def test_a_projection_older_than_the_source_ttl_is_stale(cao, tmp_path, clock, age, stale):
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:

        def age_it(slug):
            engine(engines).pause_before_wake = None
            clock[0] += age * SECOND

        engine(engines).pause_before_wake = age_it
        small(api, tmp_path, clock, "one")
        assert (ledger(database) == []) is stale
        assert decisions(api)["one"] == ("projection_stale" if stale else "spacing")


def test_the_heavy_gate_counts_live_and_already_selected_heavy_items(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        heavy_world(api, tmp_path, clock)
        assert show(api, "h-live")["state"] == "working"
    assert [woken(database, wake_id) for wake_id, *_ in ledger(database)] == [["h-live"], ["h-a"]]


def test_the_heavy_gate_closes_at_zero_free_slots(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY, max_heavy=1)
    with client() as api:
        heavy_world(api, tmp_path, clock)
        found = {item["key"]: item for item in preview(api)["items"]}
        assert {key: found[key]["decision"] for key in found} == {
            "h-a": "heavy_capacity",
            "h-b": "heavy_capacity",
        }
        assert {found[key]["ready_before_counts"] for key in found} == {False}
    assert [woken(database, wake_id) for wake_id, *_ in ledger(database)] == [["h-live"]]


def test_the_episode_cap_allows_the_third_wake_and_refuses_the_fourth(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
        for wakes in (2, 3):
            tick(api, clock, 1_800)
            assert len(ledger(database)) == wakes
        tick(api, clock, 1_800)
        assert len(ledger(database)) == 3
        assert decisions(api) == {"one": "episode_cap"}
        assert episode(database, "one")[0][3] == 3
        assert preview(api)["items"][0]["ready_before_counts"] is True


def test_item_spacing_refuses_at_1799_seconds_and_allows_at_1800(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
        tick(api, clock, 1_799)
        assert len(ledger(database)) == 1
        assert decisions(api) == {"one": "spacing"}
        tick(api, clock, 1)
        assert len(ledger(database)) == 2


def test_selection_orders_by_priority_then_age_then_key_bytes(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, DRY | {"max_items": 10})
    with client() as api:
        start(api, tmp_path, clock)
        ready(api, "old-low", priority=0)
        ready(api, "z-old", priority=1)
        skip_next_pass(engines, database)
        refresh(api)
        clock[0] += SECOND
        for key in ("b-1", "B-2", "a-3"):
            ready(api, key, priority=1)
        ready(api, "new-high", priority=5)
        refresh(api)
    assert last_woken(database) == ["new-high", "z-old", "B-2", "a-3", "b-1", "old-low"]


def test_max_items_caps_the_selection(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:
        skip_next_pass(engines, database)
        small(api, tmp_path, clock, "a-1", "a-2", "a-3", "a-4", "a-5")
        found = preview(api)
        assert found["workplace_gate"] is None
        assert found["would_send"] == [item["item_id"] for item in found["items"][:3]]
        assert {item["decision"] for item in found["items"]} == {"would_wake"}
        tick(api, clock, 1)
    assert last_woken(database) == ["a-1", "a-2", "a-3"]


def test_min_interval_holds_the_simulated_conductor_for_300_seconds(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_items": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        assert last_woken(database) == ["a-1"]
        tick(api, clock, 299)
        assert len(ledger(database)) == 1
        body = preview(api)
        assert body["workplace_gate"] == "conductor_spacing" and body["would_send"] == []
        assert decisions(api) == {"a-1": "spacing", "a-2": "would_wake"}
        tick(api, clock, 1)
        assert last_woken(database) == ["a-2"]
    found = ledger(database)
    assert found[1][5] - found[0][5] == 300 * SECOND


def _on_preview(database, now, **fields):
    """The preview as an `on` binary computes it. A 3a-1 binary can't reach `on` (§10)."""
    from cli_agent_orchestrator.services.backlog import wakes
    from cli_agent_orchestrator.services.backlog.migration import connect

    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("UPDATE backlog_projection SET computed_at=?", (now,))
        connection.commit()
    settings = wakes.WakeSettings("on", **fields)
    with connect(database, "read") as connection:
        return wakes.preview(connection, "demo", settings, 2, now)


def _real_wake(database, launch, at, key="a-1"):
    """A real wake as 3c's claim records it: counts, times and the conductor's last wake."""
    with closing_transaction(sqlite3.connect(database)) as connection:
        (item_id,) = connection.execute(
            "SELECT item_id FROM backlog_items WHERE item_key=?", (key,)
        ).fetchone()
        connection.execute(
            """UPDATE backlog_wake_episodes SET wake_count=wake_count+1, last_wake_at=?,
               last_path='stop_hook' WHERE item_id=? AND closed_at IS NULL""",
            (at, item_id),
        )
        connection.execute(
            """UPDATE backlog_wake_workplace SET last_real_wake_at=?, last_real_wake_launch_id=?
               WHERE workplace='demo'""",
            (at, launch),
        )
        connection.commit()


def test_min_interval_in_on_holds_only_the_launch_that_was_woken(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
    ((_, _, gate, bound, _, _),) = ledger(database)
    assert gate == "live"
    _real_wake(database, bound, T0)
    held = _on_preview(database, T0 + 299 * SECOND)
    assert held["conductor_gate"] == "live"
    assert held["workplace_gate"] == "conductor_spacing" and held["would_send"] == []
    assert _on_preview(database, T0 + 300 * SECOND)["workplace_gate"] is None
    _real_wake(database, bound + 1000, T0)
    assert _on_preview(database, T0 + 299 * SECOND)["workplace_gate"] is None


def test_on_reads_the_real_columns_never_the_dry_run_ones(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
    ((_, _, _, bound, _, _),) = ledger(database)
    # Dry-run spaced and counted a-1 just now; the real columns have never woken it.
    found = _on_preview(database, T0 + 60 * SECOND, max_per_episode=1)
    assert [(item["decision"], item["wake_count"]) for item in found["items"]] == [
        ("would_wake", 0)
    ]
    _real_wake(database, bound, T0 + 60 * SECOND)
    later = _on_preview(database, T0 + (60 + 1_799) * SECOND)
    assert [(item["decision"], item["wake_count"]) for item in later["items"]] == [("spacing", 1)]
    at = _on_preview(database, T0 + (60 + 1_800) * SECOND)
    assert at["items"][0]["decision"] == "would_wake"


def test_on_with_an_unbound_conductor_closes_the_workplace_gate(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", bound=False)
    found = _on_preview(database, T0)
    assert (found["conductor_gate"], found["workplace_gate"]) == ("unbound", "conductor_unbound")
    assert found["would_send"] == []
    assert found["items"][0]["decision"] == "would_wake"


def test_ready_before_counts_is_gates_one_to_six(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        tick(api, clock, 1)
        ready(api, "person", check=PERSON)
        tick(api, clock, 1_800)
        found = {item["key"]: item for item in preview(api)["items"]}
    assert {key: (found[key]["decision"], found[key]["ready_before_counts"]) for key in found} == {
        "a-1": ("episode_cap", True),
        "a-2": ("episode_cap", True),
        "person": ("no_worker_check", False),
    }


# ------------------------------------------------------------------ C2. order, scoping, quiet passes

OTHER = "/backlog/workplaces/other"


def _reserve_after_refresh(engines, database, key):
    """A hook that reserves a task attempt for ``key`` after the refresh commits."""

    def reserve(slug):
        engine(engines).pause_before_wake = None
        with closing_transaction(sqlite3.connect(database)) as connection:
            (item_id,) = connection.execute(
                "SELECT item_id FROM backlog_items WHERE item_key=?", (key,)
            ).fetchone()
            connection.execute(
                """INSERT INTO backlog_requests
                   (workplace,request_id,fingerprint,actor,trust,channel,intent,received_at)
                   VALUES ('demo',?,'f','local-operator','advisory','http','{}',1)""",
                ("e" * 64,),
            )
            connection.execute(
                """INSERT INTO backlog_attempts
                   (workplace,attempt_id,item_id,request_id,kind,status,opened_by,weight,actor,
                    trust,opened_at,version)
                   VALUES ('demo',?,?,?,'task','reserved','start','light','local-operator',
                           'advisory',1,1)""",
                ("e" * 64, item_id, "e" * 64),
            )
            connection.commit()

    engine(engines).pause_before_wake = reserve


def test_a_person_only_item_with_a_live_attempt_reads_attempt_live(cao, tmp_path, clock):
    """Gate 2 comes before gate 3: an item failing both reports the earlier one."""
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:
        _reserve_after_refresh(engines, database, "person")
        small(api, tmp_path, clock, "person", check=PERSON)
        assert decisions(api) == {"person": "attempt_live"}


def test_gates_four_five_and_six_report_in_order(cao, tmp_path, clock):
    """A heavy item with no slot, a stale projection and an expired source reads the source."""
    database, settings, engines = cao
    configure(settings, DRY, max_heavy=0)
    with client() as api:
        start(api, tmp_path, clock)
        feed(api, 1)
        ready(api, "h-src", weight="heavy", source_key="feed")
        ready(api, "h-stale", weight="heavy")
        ready(api, "h-plain", weight="heavy")

        def age_it(slug):
            engine(engines).pause_before_wake = None
            clock[0] += 610 * SECOND

        engine(engines).pause_before_wake = age_it
        refresh(api)
        assert ledger(database) == []
        found = decisions(api)
        assert found["h-src"] == "source_unavailable"
        assert found["h-stale"] == "projection_stale"
        # Refreshed now, the same heavy item fails only gate 6.
        refresh(api)
        assert decisions(api)["h-plain"] == "heavy_capacity"


def test_a_capped_item_inside_its_spacing_reads_episode_cap(cao, tmp_path, clock):
    """Gate 7 comes before gate 8."""
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 1})
    with client() as api:
        small(api, tmp_path, clock, "one")
        assert len(ledger(database)) == 1
        tick(api, clock, 10)
        assert decisions(api) == {"one": "episode_cap"}


def test_another_workplaces_heavy_attempts_and_sources_do_not_count(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, DRY, max_heavy=1)
    other_root = tmp_path / "other"
    other_root.mkdir()
    with client() as api:
        start(api, tmp_path, clock)
        # This workplace's source row comes first, so a read across workplaces would find the
        # other workplace's fresher row last, whichever order SQLite returns them in.
        feed(api, 1)
        refresh(api)
        register(api, other_root, slug="other")
        submit(
            api,
            "observe_source",
            path=OTHER,
            source_key="feed",
            source_generation=1,
            source_health="healthy",
        )
        add(api, "o-heavy", weight="heavy", source_key="feed", path=OTHER)
        submit(api, "approve", key="o-heavy", path=OTHER)
        assert api.post(f"{OTHER}/refresh").status_code == 200
        submit(
            api,
            "observe_attempt",
            path=OTHER,
            key="o-heavy",
            source_key="feed",
            source_generation=1,
            external_ref="ext-other",
            observation="open",
        )
        assert api.post(f"{OTHER}/refresh").status_code == 200
        clock[0] += 590 * SECOND
        # The other workplace's same-named source is fresh; this one's expires before the pass.
        submit(
            api,
            "observe_source",
            path=OTHER,
            source_key="feed",
            source_generation=2,
            source_health="healthy",
        )
        assert api.post(f"{OTHER}/refresh").status_code == 200
        ready(api, "d-heavy", weight="heavy")
        ready(api, "d-src", source_key="feed")

        def expire(slug):
            engine(engines).pause_before_wake = None
            clock[0] += 20 * SECOND

        engine(engines).pause_before_wake = expire
        refresh(api)
        assert rows(
            database,
            "SELECT COUNT(*) FROM backlog_attempts WHERE workplace='other' AND closed_at IS NULL",
        ) == [(1,)]
        here = rows(
            database,
            """SELECT wake_id FROM backlog_wakes WHERE workplace='demo'
               ORDER BY created_at DESC LIMIT 1""",
        )
        assert here, "d-heavy has a free heavy slot here and should wake"
        assert woken(database, here[0][0]) == ["d-heavy"]
        assert decisions(api)["d-src"] == "source_unavailable"


def test_a_ledger_item_keeps_the_previous_wake_time(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
        first = clock[0]
        tick(api, clock, 1_800)
    assert (
        rows(
            database,
            """SELECT i.prior_last_wake_at FROM backlog_wake_items i JOIN backlog_wakes w
           ON w.workplace=i.workplace AND w.wake_id=i.wake_id ORDER BY w.created_at""",
        )
        == [(None,), (first,)]
    )


def test_unbound_since_is_set_while_unbound_and_cleared_by_a_live_bind(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one", bound=False)
        assert rows(database, "SELECT unbound_since FROM backlog_wake_workplace") == [(T0,)]
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        assert conductor_put(api).status_code == 202
        tick(api, clock, 10)
        assert rows(database, "SELECT unbound_since FROM backlog_wake_workplace") == [(None,)]


def test_a_held_item_is_in_the_preview_as_not_ready(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one", "held")
        submit(api, "hold", key="held", who="user", on="none", ask="Wait")
        tick(api, clock, 10)
        assert show(api, "held")["state"] != "ready"
        assert decisions(api) == {"one": "spacing", "held": "not_ready"}


def test_a_start_writes_no_wake_row(cao, tmp_path, clock):
    """§2.2: no wake pass after start's pre-pass, even when one would wake."""
    from test.api.test_backlog_conductor import started

    database, settings, _ = cao
    configure(settings, DRY, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "one", "two")
        clock[0] += 1_800 * SECOND
        before = (ledger(database), wake_events(database))
        started(api, "one")
        assert (ledger(database), wake_events(database)) == before


def test_a_quiet_pass_writes_nothing(cao, tmp_path, clock):
    """Same skip reason, nothing new: the workplace row, episodes and history don't move."""
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
        tick(api, clock, 10)

        def state():
            return (
                rows(database, "SELECT * FROM backlog_wake_workplace"),
                rows(database, "SELECT * FROM backlog_wake_episodes"),
                wake_events(database),
            )

        before = state()
        assert before[0][0][0] == "demo"
        tick(api, clock, 10)
        assert state() == before


def test_the_conductor_gate_needs_the_launch_still_live(cao, tmp_path, clock):
    """`observed` alone isn't enough: an ended launch reads as not live before any refresh."""
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
        assert preview(api)["conductor_gate"] == "live"
        end_launch(CONDUCTOR)
        assert rows(database, "SELECT observed FROM backlog_conductors") == [("live",)]
        assert preview(api)["conductor_gate"] != "live"


def test_a_repeated_skip_reason_after_a_wake_is_recorded_again(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")
        tick(api, clock, 10)
        tick(api, clock, 1_800)
        assert len(ledger(database)) == 2
        tick(api, clock, 10)
    assert [payload["skip_reason"] for *_, payload in wake_events(database, "wake_skipped")] == [
        "conductor_spacing",
        "conductor_spacing",
    ]


@pytest.mark.parametrize("restart", [False, True])
def test_a_wake_time_ahead_of_the_clock_counts_as_elapsed(cao, tmp_path, clock, restart):
    """P2-2: wake, clock +24 h, wake, clock back. The next pass wakes; the episode cap holds."""
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 86_400)
        assert [woken(database, wake_id) for wake_id, *_ in ledger(database)] == [
            ["a-1"],
            ["a-1"],
        ]
        clock[0] = T0 + 60 * SECOND
        ready(api, "b-1")
        if not restart:
            refresh(api)
    if restart:
        with client() as api:
            refresh(api)
    # The ledger sorts by time, and this wake's time is earlier: find it in history order.
    assert len(ledger(database)) == 3 and newest_woken(database) == ["a-1", "b-1"]
    with client() as api:
        tick(api, clock, 1_800)
        assert len(ledger(database)) == 4 and newest_woken(database) == ["b-1"]
        assert decisions(api)["a-1"] == "episode_cap"


def test_a_pending_clear_or_bind_reads_unbound_before_the_next_refresh(cao, tmp_path, clock):
    """P3-1: preview and status agree with the next pass, which 2c's F1 rule makes unbound."""
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "one")

        def gates():
            status = api.get("/backlog/status", params={"workplace": "demo"}).json()
            return preview(api)["conductor_gate"], status["wake"]["conductor_gate"]

        assert gates() == ("live", "live")
        cleared = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": uuid4().hex})
        assert cleared.status_code == 202, cleared.text
        assert gates() == ("unbound", "unbound")
        tick(api, clock, 10)
        assert gates() == ("unbound", "unbound")
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        assert conductor_put(api).status_code == 202
        assert gates() == ("unbound", "unbound")
        tick(api, clock, 10)
        assert gates() == ("live", "live")
        # A bind that replaces a live binding is pending too.
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        assert conductor_put(api).status_code == 202
        assert gates() == ("unbound", "unbound")


# ------------------------------------------------------------------ D. ledger and episodes


def test_a_new_episode_starts_at_zero(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_per_episode": 1})
    with client() as api:
        small(api, tmp_path, clock, "one")
        submit(api, "park", key="one", reason="later")
        tick(api, clock, 1)
        first = episode(database, "one")
        assert len(first) == 1 and first[0][5] is not None and first[0][3] == 1
        submit(api, "unpark", key="one")
        tick(api, clock, 300)
        second = episode(database, "one")
        assert len(second) == 2 and second[1][3] == 1 and second[1][5] is None
        assert second[0][0] != second[1][0]
    assert len(ledger(database)) == 2


def test_a_live_attempt_closes_the_episode_row(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        start(api, tmp_path, clock)
        feed(api, 1)
        ready(api, "one")
        refresh(api)
        assert episode(database, "one")[0][5] is None
        observe(api, "one", ref="ext-9")
        tick(api, clock, 1)
        assert show(api, "one")["state"] == "working"
        assert episode(database, "one")[0][5] == clock[0]
        assert decisions(api) == {}


SLICE_ROWS = (
    "backlog_items",
    "backlog_projection",
    "backlog_attempts",
    "backlog_requests",
    "backlog_request_outcomes",
    "backlog_workplaces",
    "backlog_conductors",
    "inbox",
)


def _snapshot(database):
    with closing_transaction(sqlite3.connect(database)) as connection:
        found = {
            table: sorted(map(repr, connection.execute(f"SELECT * FROM {table}")))
            for table in SLICE_ROWS
        }
        found["history"] = [
            kind
            for (kind,) in connection.execute(
                "SELECT kind FROM backlog_history WHERE kind NOT GLOB 'backlog.wake_*'"
            )
        ]
        return found


def test_a_dry_run_pass_writes_only_dry_run_rows_and_columns(cao, tmp_path, clock, monkeypatch):
    from cli_agent_orchestrator.services.backlog import wakes as wake_module

    database, settings, _ = cao
    configure(settings, DRY)
    original = wake_module.after_refresh
    unchanged = []

    def bracketed(*args, **kwargs):
        # Every pass, the first included: a row written once and never again shows here too.
        before = _snapshot(database)
        original(*args, **kwargs)
        unchanged.append(_snapshot(database) == before)

    monkeypatch.setattr(wake_module, "after_refresh", bracketed)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        tick(api, clock, 1_800)
    assert len(unchanged) >= 2 and all(unchanged), unchanged
    assert [status for _, status, *_ in ledger(database)] == ["dry_run", "dry_run"]
    assert rows(database, "SELECT path, status FROM backlog_wakes WHERE path!='dry_run'") == []
    for key in ("a-1", "a-2"):
        ((_, real, real_at, dry, dry_at, _),) = episode(database, key)
        assert (real, real_at, dry, dry_at) == (0, None, 2, clock[0])
    assert (
        rows(
            database,
            """SELECT last_real_wake_at, last_real_wake_launch_id, dry_run_last_wake_at
           FROM backlog_wake_workplace""",
        )
        == [(None, None, clock[0])]
    )
    assert rows(database, "SELECT COUNT(*) FROM inbox") == [(0,)]


def test_a_preview_writes_nothing(cao, tmp_path, clock, monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        tick(api, clock, 10)
        changes = []
        original = runtime.connect

        class Counted:
            def __init__(self, *args, **kwargs):
                self.manager = original(*args, **kwargs)

            def __enter__(self):
                self.connection = self.manager.__enter__()
                return self.connection

            def __exit__(self, *exc):
                changes.append(self.connection.total_changes)
                return self.manager.__exit__(*exc)

        def state():
            return (
                rows(database, "SELECT MAX(seq) FROM cao_events"),
                rows(database, "SELECT MAX(sequence) FROM backlog_history"),
                {table: rows(database, f"SELECT * FROM {table}") for table in WAKE_TABLES},
            )

        before = state()
        clock[0] += 400 * SECOND
        monkeypatch.setattr(runtime, "connect", Counted)
        body = preview(api)
        monkeypatch.setattr(runtime, "connect", original)
        assert len(body["items"]) == 2 and body["workplace_gate"] is None
        assert changes == [0]
        assert state() == before


def test_a_moved_input_revision_makes_the_pass_write_no_wake(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, DRY)
    with client() as api:
        skip_next_pass(engines, database)
        small(api, tmp_path, clock, "a-1")
        assert ledger(database) == []
        assert episode(database, "a-1") == []
        skipped = [p["skip_reason"] for _, _, p in wake_events(database, "wake_skipped")]
        assert skipped == ["projection_moved"]
        tick(api, clock, 1)
        assert last_woken(database) == ["a-1"]


def test_a_pass_that_raises_leaves_the_refresh_a_success(cao, tmp_path, clock, monkeypatch, caplog):
    from cli_agent_orchestrator.services.backlog import wakes

    database, settings, _ = cao
    configure(settings, DRY)

    def broken(*args, **kwargs):
        raise RuntimeError("wake pass canary")

    monkeypatch.setattr(wakes, "evaluate", broken)
    with client() as api:
        with caplog.at_level(logging.WARNING):
            receipt = small(api, tmp_path, clock, "a-1")
        assert receipt["refresh_id"]
        assert show(api, "a-1")["state"] == "ready"
    assert ledger(database) == []
    skipped = [p["skip_reason"] for _, _, p in wake_events(database, "wake_skipped")]
    assert skipped == ["pass_error"]
    assert "wake pass canary" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_one_ledger_row_per_refresh_and_path(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
    ((_, _, _, _, refresh_id, _),) = ledger(database)
    assert refresh_id is not None
    with closing_transaction(sqlite3.connect(database)) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                """INSERT INTO backlog_wakes (workplace,wake_id,path,status,conductor_gate,
                   refresh_id,created_at,server_instance_id) VALUES
                   ('demo',?,'dry_run','dry_run','live',?,1,'x')""",
                (uuid4().hex, refresh_id),
            )


def test_dry_run_on_an_unbound_workplace_still_simulates(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2", bound=False)
        clock[0] += 300 * SECOND
        found = preview(api)
        assert (found["conductor_gate"], found["workplace_gate"]) == ("unbound", None)
        assert {item["key"]: item["decision"] for item in found["items"]} == {
            "a-1": "spacing",
            "a-2": "spacing",
        }
    ((_, status, gate, launch, _, _),) = ledger(database)
    assert (status, gate, launch) == ("dry_run", "unbound", None)
    assert last_woken(database) == ["a-1", "a-2"]


# ------------------------------------------------------------------ routes, status and show


def test_a_clear_filed_before_the_refresh_leaves_its_wake_pass_unbound(cao, tmp_path, clock):
    """2c's F1 rule: a pending clear means no bound conductor. The pass runs after the refresh
    has applied it, and reads the binding from the database, never the request snapshot."""
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        cleared = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": uuid4().hex})
        assert cleared.status_code == 202, cleared.text
        tick(api, clock, 1_800)
        assert preview(api)["conductor_gate"] == "unbound"
    first, second = ledger(database)
    assert first[2] == "live" and isinstance(first[3], int)
    assert second[2:4] == ("unbound", None)
    sent = [
        json.loads(payload)
        for (payload,) in rows(
            database,
            "SELECT payload FROM backlog_history WHERE kind='backlog.wake_sent' ORDER BY sequence",
        )
    ]
    assert "conductor_launch_id" in sent[0] and "conductor_launch_id" not in sent[1]


def test_the_ledger_route_pages_newest_first(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY | {"max_items": 1})
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2", "a-3")
        tick(api, clock, 300)
        tick(api, clock, 300)
        body = api.get(f"{WORKPLACE}/wakes", params={"limit": 2}).json()
        assert [[item["key"] for item in wake["items"]] for wake in body["wakes"]] == [
            ["a-3"],
            ["a-2"],
        ]
        assert body["next_cursor"] == body["wakes"][-1]["created_at"]
        rest = api.get(f"{WORKPLACE}/wakes", params={"after": body["next_cursor"]}).json()
        assert [[item["key"] for item in wake["items"]] for wake in rest["wakes"]] == [["a-1"]]
        assert rest["next_cursor"] is None
        first = rest["wakes"][0]
        assert first["path"] == first["status"] == "dry_run"
        assert first["conductor_gate"] == "live"
        assert "conductor_terminal_id" not in first
        assert api.get(f"{WORKPLACE}/wakes", params={"limit": 201}).status_code == 422
        assert api.get("/backlog/workplaces/other/wakes").status_code == 404


def test_status_reports_the_wake_mode_and_the_workplace(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert api.get("/backlog/status").json()["wake"] == "dry_run"
        found = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
        assert found == {
            "mode": "dry_run",
            "conductor_gate": "live",
            "workplace_gate": "conductor_spacing",
            "message_path": "off",
            "last_change_at": clock[0],
            "last_skip_reason": None,
            "outstanding": None,
        }


def test_show_carries_the_simulated_wake_while_active(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        item = show(api, "a-1")
    assert item["wake"] == {
        "episode_id": item["episode_id"],
        "wake_count": 1,
        "last_wake_at": T0,
        "last_path": "dry_run",
        "last_outcome": "dry_run",
        "simulated": True,
    }


def test_the_wakes_leaf_reads_the_ledger_and_the_preview(cao, tmp_path, clock, monkeypatch):
    from cli_agent_orchestrator.utils import api_http

    _, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")

        def get(target, **kwargs):
            kwargs.pop("allow_redirects", None)
            kwargs.pop("timeout", None)
            return api.get("/backlog" + target.split("/backlog", 1)[-1], **kwargs)

        monkeypatch.setattr(api_http, "get", get)
        runner = CliRunner()
        listed = runner.invoke(cli, ["backlog", "wakes", "--workplace", "demo", "--json"])
        assert listed.exit_code == 0, listed.output
        assert [wake["status"] for wake in json.loads(listed.output)["wakes"]] == ["dry_run"]
        text = runner.invoke(cli, ["backlog", "wakes", "--workplace", "demo"])
        assert text.exit_code == 0 and "dry_run" in text.output and "a-1" in text.output
        shown = runner.invoke(cli, ["backlog", "wakes", "--workplace", "demo", "--preview"])
        assert shown.exit_code == 0, shown.output
        assert "a-1" in shown.output and "spacing" in shown.output
        as_json = runner.invoke(
            cli, ["backlog", "wakes", "--workplace", "demo", "--preview", "--json"]
        )
        assert json.loads(as_json.output)["mode"] == "dry_run"


# ------------------------------------------------------------------ H. events


def test_every_wake_event_validates_and_carries_only_its_fields(cao, tmp_path, clock):
    from cli_agent_orchestrator.services.backlog.history import FIELDS, BacklogEvent

    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        tick(api, clock, 1)
    found = wake_events(database)
    kinds = [kind for kind, _, _ in found]
    assert kinds[:3] == ["backlog.wake_sent", "backlog.wake_item", "backlog.wake_item"]
    assert kinds[3:] == ["backlog.wake_skipped"]
    for kind, item_id, payload in found:
        BacklogEvent.model_validate(payload)
        assert set(payload) - {"history_id"} <= FIELDS[kind.removeprefix("backlog.")]
        assert (item_id is not None) is (kind == "backlog.wake_item")
    sent = found[0][2]
    assert sent["path"] == "dry_run" and sent["item_count"] == 2 and sent["simulated"] is True
    assert type(sent["conductor_launch_id"]) is int
    assert [payload["wake_count"] for _, _, payload in found[1:3]] == [1, 1]
    mirrored = rows(
        database, "SELECT kind FROM cao_events WHERE kind GLOB 'backlog.wake_*' ORDER BY seq"
    )
    assert [kind for (kind,) in mirrored] == kinds


@pytest.mark.parametrize(
    "field",
    [
        "title",
        "key",
        "item_key",
        "text",
        "reason_text",
        "terminal_id",
        "conductor_terminal_id",
        "session_name",
        "session_id",
        "transcript_path",
        "idempotency_key",
        "error",
        "caller_id",
    ],
)
def test_a_banned_field_fails_wake_event_validation(field):
    from cli_agent_orchestrator.services.backlog import history

    with pytest.raises(ValidationError):
        history.BacklogEvent(history_id=str(uuid4()), wake_id="a" * 32, **{field: "x"})
    with pytest.raises(ValueError):
        history.record(None, "demo", 1, "wake_sent", mirror=False, wake_id="a" * 32, **{field: "x"})


def test_wake_skipped_is_written_only_when_the_reason_changes(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        for _ in range(3):
            tick(api, clock, 10)
        skipped = [p["skip_reason"] for _, _, p in wake_events(database, "wake_skipped")]
        assert skipped == ["conductor_spacing"]
        tick(api, clock, 300)
        for _ in range(2):
            tick(api, clock, 10)
        skipped = [p["skip_reason"] for _, _, p in wake_events(database, "wake_skipped")]
        assert skipped == ["conductor_spacing", "no_wake_ready"]
        tick(api, clock, 1_800)
        assert len(ledger(database)) == 2
        tick(api, clock, 10)
        skipped = [p["skip_reason"] for _, _, p in wake_events(database, "wake_skipped")]
        assert skipped == ["conductor_spacing", "no_wake_ready", "conductor_spacing"]


def test_wake_rows_events_routes_and_logs_carry_no_titles_keys_or_terminal_ids(
    cao, tmp_path, clock, caplog
):
    database, settings, _ = cao
    configure(settings, DRY)
    with caplog.at_level(logging.DEBUG):
        with client() as api:
            start(api, tmp_path, clock)
            ready(api, KEY_CANARY, title=TITLE_CANARY)
            refresh(api)
            tick(api, clock, 10)
            answers = [
                api.get(f"{WORKPLACE}/wakes").text,
                api.get(f"{WORKPLACE}/wakes/preview").text,
                api.get("/backlog/status", params={"workplace": "demo"}).text,
                show_text(api, KEY_CANARY),
            ]
    assert len(ledger(database)) == 1
    stored = [repr(rows(database, f"SELECT * FROM {table}")) for table in sorted(WAKE_TABLES)] + [
        payload
        for (payload,) in rows(
            database, "SELECT payload FROM cao_events WHERE kind GLOB 'backlog.wake_*'"
        )
    ]
    stored += [json.dumps(payload) for _, _, payload in wake_events(database)]
    for canary in (TITLE_CANARY, KEY_CANARY, CONDUCTOR, str(tmp_path)):
        assert not any(canary in text for text in stored), canary
    for canary in (TITLE_CANARY, CONDUCTOR, str(tmp_path)):
        assert not any(canary in text for text in answers[:3]), canary
    assert '"wake":' in answers[3] and CONDUCTOR not in answers[3]
    wake_logs = [r.getMessage() for r in caplog.records if "wake" in r.getMessage().lower()]
    for canary in (TITLE_CANARY, KEY_CANARY, CONDUCTOR):
        assert not any(canary in line for line in wake_logs), canary
