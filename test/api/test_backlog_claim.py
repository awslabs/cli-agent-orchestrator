"""Backlog wakes, part 3c: `on`, the claim route and what it hands over (#1648).

The claim is the only path that delivers in this binary. Every limit the dry run simulates (the
episode cap, item spacing, the interval per launch) must hold for it, over a restart, over a replay
and with two callers at once. The hook script itself is tested in ``test/hooks``.
"""

import dataclasses
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    WORKPLACE,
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
    rows,
    tables,
)
from test.api.test_backlog_conductor import (  # noqa: F401
    CONDUCTOR,
    SESSION,
    cao,
    conductor_put,
    end_launch,
    idp,
    terminal,
    worker,
)
from test.api.test_backlog_late import execute, late_events, needs, surfaces
from test.api.test_backlog_wakes import (  # noqa: F401
    DRY,
    KEY_CANARY,
    OTHER,
    SECOND,
    T0,
    TITLE_CANARY,
    WAKE_TABLES,
    build_world,
    configure,
    decisions,
    engine,
    normalise,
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

import pytest

from cli_agent_orchestrator.hooks import stop_hook
from cli_agent_orchestrator.services.backlog import wakes as wake_rules
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

ON = {"mode": "on"}
CLAIM = f"{WORKPLACE}/wakes/claim"
CLAIM_ROUTE = "/backlog/workplaces/{workplace}/wakes/claim"
DRY_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "backlog_claim_dry_run.json"
SLICE_TABLES = ("backlog_items", "backlog_projection", "backlog_attempts", "backlog_requests")


# ------------------------------------------------------------------ helpers


def claim(api, caller=CONDUCTOR, key=None, *, base=WORKPLACE, **kwargs):
    params = {} if caller is None else {"caller_id": caller}
    headers = {"Idempotency-Key": key or uuid4().hex} | kwargs.pop("headers", {})
    return api.post(f"{base}/wakes/claim", params=params, headers=headers, **kwargs)


def claimed(api, *args, **kwargs):
    response = claim(api, *args, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def keys(body):
    return [item["key"] for item in body["items"]]


def hook(api):
    return api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"].get("hook")


def wake_rows(database):
    return rows(
        database,
        """SELECT path, status, conductor_launch_id, conductor_gate, idempotency_key, refresh_id,
                  conductor_terminal_id, created_at FROM backlog_wakes ORDER BY rowid""",
    )


def everything(database):
    """Every backlog and event row, so 'writes nothing' means nothing at all."""
    with closing_transaction(sqlite3.connect(database)) as connection:
        names = [
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND (name GLOB 'backlog_*' OR name='cao_events') ORDER BY name"
            )
        ]
        return {name: connection.execute(f"SELECT * FROM {name}").fetchall() for name in names}


def counts(database, key):
    """The open episode's (wake_count, last_wake_at, last_path, dry_run_count, dry_run_last_at)."""
    (found,) = rows(
        database,
        """SELECT e.wake_count, e.last_wake_at, e.last_path, e.dry_run_count, e.dry_run_last_at
           FROM backlog_wake_episodes e JOIN backlog_items i
           ON i.workplace=e.workplace AND i.item_id=e.item_id
           WHERE i.item_key=? AND e.closed_at IS NULL""",
        key,
    )
    return found


def dry_surfaces(api, tmp_path, clock):
    """`surfaces`, with the ledger and the preview."""
    found = surfaces(api, tmp_path, clock)
    found["wakes"] = api.get(f"{WORKPLACE}/wakes").text
    found["preview"] = api.get(f"{WORKPLACE}/wakes/preview").text
    found["backlog_needs_you"] = normalise(found["backlog_needs_you"])
    seen: dict[str, str] = {}
    for name in ("wakes", "preview"):
        found[name] = normalise(
            re.sub(
                r'(?<=")[0-9a-f]{32}(?=")',
                lambda match: seen.setdefault(match.group(0), f"<wake:{len(seen)}>"),
                found[name],
            )
        )
    return found


# ------------------------------------------------------------------ off, dry run and activation


def test_dry_run_reads_as_it_did_before_the_claim(own_needs_you, tmp_path, clock):
    """Captured on the commit before 3c. Only the claim route is new."""
    database, settings, _ = own_needs_you
    configure(settings, DRY)
    with client() as api:
        found = dry_surfaces(api, tmp_path, clock)
    routes = json.loads(found.pop("routes"))
    expected = json.loads(DRY_FIXTURE.read_text())
    paths = json.loads(found.pop("paths"))
    paths.remove(CLAIM_ROUTE)
    assert paths == json.loads(expected.pop("paths"))
    assert [entry for entry in routes if entry[0] != CLAIM_ROUTE] == json.loads(
        expected.pop("routes")
    )
    assert [CLAIM_ROUTE, ["post"]] in routes
    assert found == expected
    assert rows(database, "SELECT DISTINCT path FROM backlog_wakes") == [("dry_run",)]


def test_on_is_active_with_the_mcp_switch(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        build_world(api, tmp_path, clock)
        body = api.get("/backlog/status").json()
        assert body["wake"] == "on" and "wake_reason" not in body
        assert CLAIM_ROUTE in backlog_paths(api)
        detail = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
        assert (detail["mode"], detail["message_path"]) == ("on", "off")
    assert WAKE_TABLES <= tables(database)


@pytest.mark.parametrize(
    ("wake", "mcp"),
    [(None, True), ({"mode": "off"}, True), ({"mode": "bogus"}, True), (ON, False)],
)
def test_without_active_wakes_the_claim_answers_as_an_unknown_path(cao, tmp_path, clock, wake, mcp):
    _, settings, _ = cao
    configure(settings, wake, mcp=mcp)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        unknown = api.post(f"{WORKPLACE}/nothing/here")
        response = claim(api)
        assert (response.status_code, response.content) == (unknown.status_code, unknown.content)
        assert response.status_code == 404


def test_a_pass_in_on_writes_no_wake_row(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON | {"message": True}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, 7 * 3_600)
        assert wake_rows(database) == []
        assert counts(database, "a-1") == (0, None, None, 0, None)
        # The pass still keeps the real late mark current.
        assert late_events(database) == [("ready_too_long", False)]
        assert show(api, "a-1")["late"]["simulated"] is False


# ------------------------------------------------------------------ F. the claim


def test_the_conductors_claim_hands_over_ready_work_and_counts_it(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        start(api, tmp_path, clock)
        ready(api, "a-1", title='Fix the "doctor" sweep', priority=1)
        ready(api, "b-1", weight="heavy", title="Port the hook")
        refresh(api)
        bound = rows(database, "SELECT launch_id FROM backlog_conductors")[0][0]
        clock[0] += 5 * SECOND
        body = claimed(api, key="stop-1")
        shown = show(api, "a-1")
    assert set(body) == {"wake_id", "items", "text"}
    assert re.fullmatch("[0-9a-f]{32}", body["wake_id"])
    assert body["items"] == [
        {
            "key": "a-1",
            "weight": "light",
            "title": 'Fix the "doctor" sweep',
            "episode_id": shown["episode_id"],
            "wake_count": 1,
        },
        {
            "key": "b-1",
            "weight": "heavy",
            "title": "Port the hook",
            "episode_id": body["items"][1]["episode_id"],
            "wake_count": 1,
        },
    ]
    stamp = time.strftime("%H:%MZ", time.gmtime(clock[0] / 1000))
    assert body["text"] == (
        'ready: a-1 (light) "Fix the \\"doctor\\" sweep"; b-1 (heavy) "Port the hook" '
        f"[backlog demo wake {body['wake_id'][:12]}, as of {stamp}]\n"
        "This list may be out of date by the time you read it; "
        "check backlog_list or `cao backlog list --state ready --workplace demo`."
    )
    # No delivery address is stored: a claim needs none.
    assert wake_rows(database) == [
        ("stop_hook", "claimed", bound, "live", "stop-1", None, None, clock[0])
    ]
    for key in ("a-1", "b-1"):
        assert counts(database, key) == (1, clock[0], "stop_hook", 0, None)
    assert (
        rows(
            database,
            """SELECT last_real_wake_at, last_real_wake_launch_id, dry_run_last_wake_at,
                  last_skip_reason, last_change_at FROM backlog_wake_workplace""",
        )
        == [(clock[0], bound, None, None, clock[0])]
    )
    assert shown["wake"] == {
        "episode_id": shown["episode_id"],
        "wake_count": 1,
        "last_wake_at": clock[0],
        "last_path": "stop_hook",
        "last_outcome": "claimed",
    }


def test_a_claim_records_its_events_without_naming_anything(cao, tmp_path, clock, caplog):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with caplog.at_level(logging.DEBUG), client() as api:
        start(api, tmp_path, clock)
        ready(api, KEY_CANARY, title=TITLE_CANARY)
        refresh(api)
        body = claimed(api, key="stop-key-canary")
        bound = rows(database, "SELECT launch_id FROM backlog_conductors")[0][0]
    assert TITLE_CANARY in body["text"] and KEY_CANARY in body["text"]
    assert CONDUCTOR not in json.dumps(body) and SESSION not in json.dumps(body)
    (sent,), (item,) = wake_events(database, "wake_sent"), wake_events(database, "wake_item")
    for _, _, payload in (sent, item):
        payload.pop("history_id")
    assert sent[2] == {
        "wake_id": body["wake_id"],
        "path": "stop_hook",
        "item_count": 1,
        "conductor_launch_id": bound,
        "simulated": False,
    }
    assert item[1] is not None
    assert item[2] == {
        "wake_id": body["wake_id"],
        "episode_id": body["items"][0]["episode_id"],
        "wake_count": 1,
        "path": "stop_hook",
        "simulated": False,
    }
    recorded = [
        text
        for (text,) in rows(
            database,
            "SELECT payload FROM backlog_history WHERE kind GLOB 'backlog.wake_*' "
            "UNION ALL SELECT payload FROM cao_events WHERE kind GLOB 'backlog.wake_*'",
        )
    ]
    assert len(recorded) == 4
    logged = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("cli_agent_orchestrator")
    ]
    for canary in (TITLE_CANARY, KEY_CANARY, CONDUCTOR, SESSION, "stop-key-canary"):
        assert not any(canary in text for text in recorded + logged), canary


def test_a_claim_never_touches_items_projection_attempts_or_requests(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        build_world(api, tmp_path, clock)
        before = everything(database)
        assert keys(claimed(api)) == ["l-a", "l-b", "l-c"]
        after = everything(database)
    for table in (*SLICE_TABLES, "backlog_workplaces"):
        assert after[table] == before[table], table


def test_a_replay_gives_the_same_answer_and_writes_nothing(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        first = claimed(api, key="stop-1")
        clock[0] += 1_800 * SECOND
        feed(api, 1)
        refresh(api)
        second = claimed(api, key="stop-2")
        assert [item["wake_count"] for item in second["items"]] == [2, 2]
        before = everything(database)
        assert claimed(api, key="stop-1") == first
        assert claimed(api, key="stop-2") == second
        assert everything(database) == before
        assert hook(api)["last_result"] == "replay"
        # A lost answer can be asked for again even while a refresh runs.
        lock = engine(engines)._lock("demo")
        assert lock.acquire(timeout=0)
        try:
            assert claimed(api, key="stop-1") == first
        finally:
            lock.release()
        # A replay neither frees nor extends a limit.
        assert claimed(api) == {"items": []}


def test_one_key_in_two_workplaces_is_two_claims(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    root, caller = tmp_path / "other", f"{0xC0000002:08x}"
    root.mkdir()
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        register(api, root, slug="other")
        terminal(caller, "cao-other", profile="cao_conductor", cwd=str(root))
        bound = api.put(
            f"{OTHER}/conductor",
            json={"session": "cao-other"},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert bound.status_code == 202, bound.text
        submit(api, "add", key="b-1", title="B", check=ARTIFACT, path=OTHER)
        submit(api, "approve", key="b-1", path=OTHER)
        assert api.post(f"{OTHER}/refresh").status_code == 200
        first = claimed(api, key="stop-1")
        second = claimed(api, caller, key="stop-1", base=OTHER)
        assert (keys(first), keys(second)) == (["a-1"], ["b-1"])
        assert first["wake_id"] != second["wake_id"]
        assert claimed(api, key="stop-1") == first
        assert claimed(api, caller, key="stop-1", base=OTHER) == second
    assert len(wake_rows(database)) == 2


@pytest.mark.parametrize("caller", ["worker", "unknown", "absent", "empty", "launch_id"])
def test_a_caller_that_is_not_the_conductor_gets_nothing_without_a_lock_or_a_write(
    cao, tmp_path, clock, caller
):
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        stored = claimed(api, key="stop-1")
        assert stored["items"]
        bound = rows(database, "SELECT launch_id FROM backlog_conductors")[0][0]
        worker_id, _ = worker(bound)
        name = {
            "worker": worker_id,
            "unknown": f"{0xDEADBEEF:08x}",
            "absent": None,
            "empty": "",
            "launch_id": str(bound),
        }[caller]
        before, seen = everything(database), hook(api)
        lock = engine(engines)._lock("demo")
        assert lock.acquire(timeout=0)
        try:
            # A stored key tells such a caller nothing either. With a try at the lock, the
            # second answer would say `busy`.
            assert claimed(api, name, key="stop-1") == {"items": []}
            assert claimed(api, name) == {"items": []}
        finally:
            lock.release()
        assert everything(database) == before
        assert hook(api) == seen


@pytest.mark.parametrize("state", ["unbound", "ended", "reused", "row_gone", "clear_pending"])
def test_no_live_conductor_gets_nothing_and_writes_nothing(cao, tmp_path, clock, state):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", bound=state != "unbound")
        if state == "ended":
            end_launch(CONDUCTOR)
        elif state == "reused":
            # A new launch in the same terminal id isn't the one that was bound.
            end_launch(CONDUCTOR)
            terminal(CONDUCTOR, profile="developer", cwd=str(tmp_path))
        elif state == "row_gone":
            execute(database, "DELETE FROM terminals WHERE id=?", CONDUCTOR)
        elif state == "clear_pending":
            cleared = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": "c"})
            assert cleared.status_code == 202
        before = everything(database)
        assert claimed(api) == {"items": []}
        assert everything(database) == before
        assert hook(api)["calls_since_start"] == 0


def test_an_unregistered_workplace_gets_nothing(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert claimed(api, base="/backlog/workplaces/nowhere") == {"items": []}
        assert claim(api, base="/backlog/workplaces/Bad_Slug").status_code == 422


@pytest.mark.parametrize("key", [None, "", "has space", "x" * 129])
def test_a_claim_needs_a_valid_key(cao, tmp_path, clock, key):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        before = everything(database)
        headers = {} if key is None else {"Idempotency-Key": key}
        response = api.post(CLAIM, params={"caller_id": CONDUCTOR}, headers=headers)
        assert response.status_code == 400, response.text
        assert everything(database) == before


def test_a_claim_must_come_straight_from_this_machine(cao, tmp_path, clock):
    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api import main

    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        before = everything(database)
        for name in ("X-Forwarded-For", "Forwarded", "X-Real-IP"):
            assert claim(api, headers={name: "127.0.0.1"}).status_code == 403, name
        away = TestClient(main.app, base_url="http://localhost", client=("10.0.0.9", 1))
        assert claim(away).status_code == 403
        assert everything(database) == before
        assert hook(api)["calls_since_start"] == 0


def test_a_claim_is_refused_with_an_identity_provider(cao, tmp_path, clock, monkeypatch):
    """The binary reads the auth mode per request, so a route mounted before is refused too."""
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        before = everything(database)
        response = claim(api, headers=idp(monkeypatch))
        assert response.status_code == 403
        assert everything(database) == before


def test_a_claim_needs_the_local_token_when_one_is_set(cao, tmp_path, clock, monkeypatch):
    _, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-canary")
        assert claim(api).status_code == 401
        assert keys(claimed(api, headers={"Authorization": "Bearer local-canary"})) == ["a-1"]


def test_a_dry_run_claim_hands_over_nothing_and_writes_nothing(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert hook(api) is None
        before = everything(database)
        assert claimed(api) == {"items": [], "mode": "dry_run"}
        assert claimed(api, f"{0xDEADBEEF:08x}") == {"items": []}
        assert everything(database) == before
        # So a dry run shows that the hook reaches the server.
        assert hook(api) == {
            "last_call_at": clock[0],
            "last_result": "dry_run",
            "calls_since_start": 1,
        }


def test_a_busy_workplace_answers_within_the_hooks_budget(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        before = everything(database)
        lock = engine(engines)._lock("demo")
        assert lock.acquire(timeout=0)
        try:
            began = time.monotonic()
            assert claimed(api) == {"items": [], "reason": "busy"}
            assert 0.4 < time.monotonic() - began < 2.0
        finally:
            lock.release()
        assert everything(database) == before
        assert hook(api)["last_result"] == "busy"
        # The lock was given back: the next claim works.
        assert keys(claimed(api)) == ["a-1"]
        assert lock.acquire(timeout=0)
        lock.release()


def test_a_busy_database_answers_within_the_hooks_budget(cao, tmp_path, clock, caplog):
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        with closing_transaction(sqlite3.connect(database, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            began = time.monotonic()
            assert claimed(api) == {"items": [], "reason": "busy"}
            assert time.monotonic() - began < 2.0
            other.execute("ROLLBACK")
        assert wake_rows(database) == []
        assert keys(claimed(api)) == ["a-1"]


@pytest.mark.parametrize("where", ["claimant", "evaluate", "record"])
def test_a_fault_answers_error_rolls_back_and_logs_only_its_type(
    cao, tmp_path, clock, caplog, monkeypatch, where
):
    from cli_agent_orchestrator.services.backlog import history, wakes

    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        before = everything(database)

        def fail(*args, **kwargs):
            raise RuntimeError(f"secret-canary {CONDUCTOR}")

        target = history if where == "record" else wakes
        with monkeypatch.context() as patched, caplog.at_level(logging.DEBUG):
            patched.setattr(target, where, fail)
            assert claimed(api) == {"items": [], "reason": "error"}
        assert everything(database) == before
        lines = [record.getMessage() for record in caplog.records]
        assert "Backlog wake claim failed (RuntimeError)" in lines
        assert not any("secret-canary" in line for line in lines)
        calls = {"last_result": "error", "calls_since_start": 1, "last_call_at": clock[0]}
        never = {"last_result": None, "calls_since_start": 0, "last_call_at": None}
        assert hook(api) == (never if where == "claimant" else calls)
        assert keys(claimed(api)) == ["a-1"]


# ------------------------------------------------------------------ the limits in `on`


def test_the_limits_hold_in_on_across_restarts(cao, tmp_path, clock):
    """2 items, 2 wakes each per episode, 1,800 s apart, and 300 s between any two wakes."""
    database, settings, _ = cao
    configure(settings, ON | {"max_per_episode": 2, "max_items": 1}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        assert keys(claimed(api)) == ["a-1"]
        assert claimed(api) == {"items": []}
        assert preview(api)["workplace_gate"] == "conductor_spacing"
    handed = {}
    for second in (299, 360, 900, 1_799, 1_860, 2_100, 2_160, 4_000, 8_000):
        clock[0] = T0 + second * SECOND
        # A new server each time: no limit may live only in memory.
        with client() as api:
            refresh(api)
            handed[second] = keys(claimed(api))
    assert {second: found for second, found in handed.items() if found} == {
        360: ["b-1"],
        1_860: ["a-1"],
        2_160: ["b-1"],
    }
    assert [counts(database, key)[0] for key in ("a-1", "b-1")] == [2, 2]


@pytest.mark.parametrize(("after", "found"), [(299, []), (300, ["b-1"])])
def test_the_interval_holds_to_the_second(cao, tmp_path, clock, after, found):
    _, settings, _ = cao
    configure(settings, ON | {"max_items": 1}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        assert keys(claimed(api)) == ["a-1"]
        clock[0] += after * SECOND
        assert keys(claimed(api)) == found


def test_two_sessions_claiming_at_once_get_the_work_once(cao, tmp_path, clock, monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        # A clock that moves: a claim that read the time before it had the lock would see the
        # other claim in the future, which counts as elapsed.
        base = time.monotonic_ns()
        monkeypatch.setattr(
            runtime, "now_ms", lambda: T0 + (time.monotonic_ns() - base) // 1_000_000
        )
        gate = threading.Barrier(8)
        answers = []

        def one():
            gate.wait()
            answers.append(claimed(api))

        threads = [threading.Thread(target=one) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
    assert len(answers) == 8
    assert sorted(keys(answer) for answer in answers if answer["items"]) == [["a-1", "a-2"]]
    assert len(wake_rows(database)) == 1
    assert counts(database, "a-1")[0] == 1


def while_waiting(api, engines, change, callers=1):
    """Answers to claims with one key that all wait for the lock while ``change()`` happens."""
    coordinator = engine(engines)
    real = coordinator._lock("demo")
    waiting = threading.Semaphore(0)

    class Lock:
        def acquire(self, timeout):
            waiting.release()
            return real.acquire(timeout=5)

        def release(self):
            real.release()

    answers = []
    assert real.acquire(timeout=0)
    try:
        coordinator._lock = lambda slug: Lock()
        threads = [
            threading.Thread(target=lambda: answers.append(claimed(api, key="stop-same")))
            for _ in range(callers)
        ]
        for thread in threads:
            thread.start()
        for _ in threads:
            assert waiting.acquire(timeout=10)
        change()
    finally:
        del coordinator._lock
        real.release()
    for thread in threads:
        thread.join(10)
    assert len(answers) == callers
    return answers


def test_a_claim_reads_the_time_once_it_has_the_lock(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")

        def later():
            clock[0] += 7 * SECOND

        (answer,) = while_waiting(api, engines, later)
    assert keys(answer) == ["a-1"]
    assert wake_rows(database)[0][-1] == T0 + 7 * SECOND


def test_two_claims_with_one_key_get_one_answer(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        first, second = while_waiting(api, engines, lambda: None, callers=2)
    assert first == second and keys(first) == ["a-1"]
    assert len(wake_rows(database)) == 1


def test_a_conductor_that_ends_while_its_claim_waits_gets_nothing(cao, tmp_path, clock):
    database, settings, engines = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert while_waiting(api, engines, lambda: end_launch(CONDUCTOR)) == [{"items": []}]
    assert wake_rows(database) == []


def test_a_claim_before_the_first_pass_still_counts(cao, tmp_path, clock):
    """An episode's row is made by the pass. A claim that gets there first must make it too."""
    database, settings, _ = cao
    configure(settings, ON | {"max_per_episode": 1}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        execute(database, "DELETE FROM backlog_wake_episodes")
        assert keys(claimed(api)) == ["a-1"]
        assert counts(database, "a-1")[:3] == (1, clock[0], "stop_hook")
        clock[0] += 600 * SECOND
        refresh(api)
        assert claimed(api) == {"items": []}


def test_a_claim_reads_the_gates_now_not_at_the_refresh(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        clock[0] += 601 * SECOND
        before = everything(database)
        assert claimed(api) == {"items": []}
        assert everything(database) == before
        assert decisions(api) == {"a-1": "projection_stale"}


def test_a_started_item_is_not_handed_over(cao, tmp_path, clock):
    from test.api.test_backlog_conductor import started

    _, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "a-2")
        started(api, "a-1")
        assert keys(claimed(api)) == ["a-2"]


def test_a_new_launch_is_not_held_by_the_old_ones_interval(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, ON | {"max_items": 1}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        assert keys(claimed(api)) == ["a-1"]
        end_launch(CONDUCTOR)
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        assert conductor_put(api).status_code == 202
        clock[0] += 10 * SECOND
        refresh(api)
        assert keys(claimed(api)) == ["b-1"]


def test_dry_run_and_real_columns_never_mix(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, DRY)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert counts(database, "a-1") == (0, None, None, 1, T0)
    configure(settings, ON, mcp=True)
    clock[0] += 60 * SECOND
    with client() as api:
        refresh(api)
        # The simulated wake a minute ago holds back nothing real.
        assert claimed(api)["items"][0]["wake_count"] == 1
        assert counts(database, "a-1") == (1, clock[0], "stop_hook", 1, T0)
        assert show(api, "a-1")["wake"]["wake_count"] == 1
    configure(settings, DRY)
    clock[0] += 1_800 * SECOND
    with client() as api:
        refresh(api)
        assert counts(database, "a-1") == (1, clock[0] - 1_800 * SECOND, "stop_hook", 2, clock[0])
        assert claimed(api) == {"items": [], "mode": "dry_run"}


def test_a_claim_lets_the_next_repeated_skip_show_again(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        for _ in range(2):
            assert claimed(api)["items"]
            tick(api, clock, 10)
            tick(api, clock, 10)
            clock[0] += 1_800 * SECOND
            refresh(api)
    skipped = [p["skip_reason"] for _, _, p in wake_events(database, "wake_skipped")]
    assert skipped == ["conductor_spacing", "conductor_spacing"]


def test_a_capped_item_is_late_in_on_and_needs_you_says_so(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON | {"max_per_episode": 1}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert claimed(api)["items"]
        tick(api, clock, 1_800)
        assert claimed(api) == {"items": []}
        assert [(row["reason"], row["key"]) for row in needs(api)] == [("late", "a-1")]
    assert late_events(database) == [("woken_not_started", False)]


# ------------------------------------------------------------------ a message the conductor hasn't seen


def outstanding(database, key, launch, at, status="queued", path="message"):
    """What a later binary's undelivered message leaves behind."""
    wake_id = uuid4().hex
    execute(
        database,
        """INSERT INTO backlog_wakes (workplace,wake_id,path,status,conductor_launch_id,
           conductor_gate,created_at,server_instance_id) VALUES ('demo',?,?,?,?,'live',?,'x')""",
        wake_id,
        path,
        status,
        launch,
        at,
    )
    execute(
        database,
        """INSERT INTO backlog_wake_items (workplace,wake_id,item_id,episode_id,position,weight)
           SELECT 'demo', ?, p.item_id, p.episode_id, 1, 'light' FROM backlog_projection p
           JOIN backlog_items i ON i.workplace=p.workplace AND i.item_id=p.item_id
           WHERE i.item_key=?""",
        wake_id,
        key,
    )
    execute(
        database,
        """UPDATE backlog_wake_episodes SET wake_count=1, last_wake_at=?, last_path='message'
           WHERE item_id=(SELECT item_id FROM backlog_items WHERE item_key=?)""",
        at,
        key,
    )
    return wake_id


@pytest.mark.parametrize(
    ("status", "same_launch", "exempt"),
    [
        ("queued", True, True),
        ("enqueuing", True, True),
        ("pasted", True, False),
        ("queued", False, False),
    ],
)
def test_an_unseen_message_does_not_hide_its_item_from_the_claim(
    cao, tmp_path, clock, status, same_launch, exempt
):
    database, settings, _ = cao
    configure(settings, ON | {"min_interval_seconds": 60}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        bound = rows(database, "SELECT launch_id FROM backlog_conductors")[0][0]
        outstanding(database, "a-1", bound if same_launch else bound + 1_000, T0, status)
        clock[0] += 60 * SECOND
        # Only the claim is exempt: the preview shows the plain rule.
        assert decisions(api) == {"a-1": "spacing"}
        assert keys(claimed(api)) == (["a-1"] if exempt else [])
        # The claim was its first real view, so spacing counts from here on.
        clock[0] += 60 * SECOND
        assert claimed(api) == {"items": []}


def test_a_message_taken_back_is_not_in_the_count(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        bound = rows(database, "SELECT launch_id FROM backlog_conductors")[0][0]
        outstanding(database, "a-1", bound, T0, "withdrawn")
        execute(database, "UPDATE backlog_wake_episodes SET wake_count=0, last_wake_at=NULL")
        assert claimed(api)["items"][0]["wake_count"] == 1
        assert counts(database, "a-1")[0] == 1


def test_a_claim_clears_a_failing_message_path_but_not_a_stalled_one(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        for path, left in (("failing", "ok"), ("stalled", "stalled")):
            execute(
                database,
                """INSERT INTO backlog_wake_workplace (workplace, message_path, consecutive_failures)
                   VALUES ('demo',?,3) ON CONFLICT (workplace) DO UPDATE SET
                   message_path=excluded.message_path, consecutive_failures=3""",
                path,
            )
            assert claimed(api)["items"]
            assert rows(
                database, "SELECT message_path, consecutive_failures FROM backlog_wake_workplace"
            ) == [(left, 0)]
            clock[0] += 1_800 * SECOND
            refresh(api)


# ------------------------------------------------------------------ the text


@pytest.mark.parametrize(
    ("title", "shown"),
    [
        ("a\nb\r\tc", '"a b  c"'),
        ("x\x1b[31mred\x9bm\x7f.", '"x [31mred m ."'),
        ('say "hi" \\ bye', '"say \\"hi\\" \\\\ bye"'),
        ("left\u202eright\u2028next\u200b.", '"left right next ."'),
        ("naïve café ✓", '"naïve café ✓"'),
        ("t" * 160, '"' + "t" * 60 + '"'),
        ('"' * 60 + "tail", '"' + '\\"' * 60 + '"'),
    ],
)
def test_titles_are_cleaned_cut_and_quoted(cao, tmp_path, clock, title, shown):
    _, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        start(api, tmp_path, clock)
        ready(api, "a-1", title=title)
        refresh(api)
        text = claimed(api)["text"]
    first, second = text.split("\n")
    assert first.startswith(f"ready: a-1 (light) {shown} [backlog demo wake ")
    assert first.isprintable()
    assert second.startswith("This list may be out of date")


def test_an_item_that_does_not_fit_the_line_waits_for_the_next_claim(cao, tmp_path, clock):
    """A counted wake must have been shown: nothing is cut out of the list it was counted for."""
    database, settings, _ = cao
    configure(settings, ON | {"max_items": 10}, mcp=True)
    names = [f"{index:02d}-" + "k" * 100 for index in range(10)]
    with client() as api:
        start(api, tmp_path, clock)
        for name in names:
            ready(api, name, title="t" * 60)
        refresh(api)
        would = preview(api)["would_send"]
        body = claimed(api)
        first = body["text"].split("\n")[0]
        assert 0 < len(body["items"]) < 10 and len(would) == len(body["items"])
        assert len(first) <= 600 < len(first) + len(f'; {names[0]} (light) "{"t" * 60}"')
        assert keys(body) == names[: len(body["items"])]
        assert all(f"{key} (light)" in first for key in keys(body))
        assert re.search(r" \[backlog demo wake [0-9a-f]{12}, as of \d\d:\d\dZ\]$", first)
        for index, name in enumerate(names):
            assert counts(database, name)[0] == (1 if index < len(body["items"]) else 0)
        clock[0] += 300 * SECOND
        assert keys(claimed(api))[0] == names[len(body["items"])]


def test_the_longest_slug_counts_no_hidden_item_and_leaves_the_note_whole(cao, tmp_path, clock):
    """The slug is in both lines of the note, and the hook cuts what it prints at MAX_REASON."""
    database, settings, _ = cao
    configure(settings, ON | {"max_items": 10}, mcp=True)
    slug = "w" * 64
    base = f"/backlog/workplaces/{slug}"
    names = [f"{index:02d}-" + "k" * 100 for index in range(10)]
    clock[0] = T0
    with client() as api:
        register(api, tmp_path, slug=slug)
        terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
        headers = {"Idempotency-Key": uuid4().hex}
        bound = api.put(f"{base}/conductor", json={"session": SESSION}, headers=headers)
        assert bound.status_code == 202, bound.text
        for name in names:
            submit(api, "add", key=name, title="t" * 60, check=ARTIFACT, path=base)
            submit(api, "approve", key=name, path=base)
        assert api.post(f"{base}/refresh").status_code == 200
        body = claimed(api, base=base)
    first, second = body["text"].split("\n")
    shown = [name for name in names if name in first]
    assert 0 < len(shown) < 10 and keys(body) == shown and len(first) <= 600
    assert [counts(database, name)[0] for name in names] == [int(name in shown) for name in names]
    assert second.endswith(f"`cao backlog list --state ready --workplace {slug}`.")
    # Also when the first line is full.
    assert 600 + len(f"\n{second}{stop_hook.ASK}") <= stop_hook.MAX_REASON


@pytest.mark.parametrize("slug", ["demo", "w" * 64])
@pytest.mark.parametrize(("extra", "fits"), [(0, 2), (1, 1)])
def test_the_line_holds_600_characters_and_not_one_more(extra, fits, slug):
    def item(key):
        return wake_rules.Candidate(**{**blank, "key": key, "weight": "light", "title": "t"})

    blank = {field.name: None for field in dataclasses.fields(wake_rules.Candidate)}
    one = len(wake_rules._line(slug, "0" * 12, [wake_rules._entry("a", "light", "t")], 0))
    second = 600 - one - len('; (light) "t"') - 1 + extra
    found = wake_rules._fitting(slug, [item("a"), item("k" * second)])
    assert len(found) == fits


# ------------------------------------------------------------------ the hook's own counters


def test_status_shows_whether_the_hook_runs(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, ON, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert hook(api) == {"last_call_at": None, "last_result": None, "calls_since_start": 0}
        assert claimed(api)["items"]
        assert hook(api) == {"last_call_at": T0, "last_result": "items", "calls_since_start": 1}
        clock[0] += SECOND
        claimed(api)
        assert hook(api) == {
            "last_call_at": T0 + SECOND,
            "last_result": "empty",
            "calls_since_start": 2,
        }
        # A dead or foreign caller never makes the hook look alive.
        claimed(api, f"{0xDEADBEEF:08x}")
        assert hook(api)["calls_since_start"] == 2
        assert "hook" not in api.get("/backlog/status").json()
    with client() as api:
        assert hook(api)["calls_since_start"] == 0
