"""Conductor binding and task-linked attempts behind ``backlog.attempts.enabled`` (#1648 slice 2b)."""

import json
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    PERSON,
    WORKPLACE,
    add,
    approval,
    client,
    isolated,
    refresh,
    register,
    show,
    status,
    submit,
)
from test.api.test_backlog_attempts import (  # noqa: F401
    ATTEMPT_PATHS,
    SLICE1_PATHS,
    backlog_paths,
    clock,
    rows,
    tables,
)
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401
from uuid import uuid4

import click
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.staticfiles import StaticFiles

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

CONDUCTOR_PATHS = {
    "/backlog/workplaces/{workplace}/items/{item_id}/start",
    "/backlog/workplaces/{workplace}/conductor",
    "/backlog/workplaces/{workplace}/conductor/candidates",
}
CONDUCTOR = f"{0xC0000001:08x}"
SESSION = "cao-conductor"
BRIEF_CANARY = "brief-canary-text: build the widget"
TITLE_CANARY = "Title canary 5b2e"
_ids = count(0x10)


def next_id() -> str:
    return f"{next(_ids):08x}"


def configure(settings, attempts=True, *, reservation=None, max_heavy=None, events=True):
    block: dict = {"enabled": True}
    if attempts is not None:
        block["attempts"] = {"enabled": attempts}
        if reservation is not None:
            block["attempts"]["reservation_seconds"] = reservation
    if max_heavy is not None:
        block["max_heavy"] = max_heavy
    settings.write_text(
        json.dumps({"backlog": block, "tasks": {"enabled": True}, "events": {"enabled": events}})
    )


@pytest.fixture
def cao(isolated, monkeypatch):
    """The backlog's database also holds real CAO terminal, launch, edge and task rows."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cli_agent_orchestrator.api import main
    from cli_agent_orchestrator.clients import database as db_client
    from cli_agent_orchestrator.services import task_service
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    database, settings = isolated
    engine = create_engine(f"sqlite:///{database}", connect_args={"check_same_thread": False})
    db_client.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(db_client, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(event_store, "DATABASE_FILE", database)
    task_service.migrate()
    engines = []
    original = runtime.RefreshCoordinator.__init__

    def capture(self, *args, **kwargs):
        original(self, *args, **kwargs)
        engines.append(self)

    monkeypatch.setattr(runtime.RefreshCoordinator, "__init__", capture)
    # The lifespan runs the retention cleanup in a thread, and it ends by releasing tasks whose
    # terminal row is gone. Tests here delete rows themselves, so a slow thread released their
    # task mid-test. The release the lifespan runs before serving stays in place.
    monkeypatch.setattr(main, "cleanup_old_data", lambda: None)
    configure(settings)
    try:
        yield database, settings, engines
    finally:
        engine.dispose()


def terminal(
    terminal_id,
    session=SESSION,
    *,
    profile="developer",
    cwd=None,
    parent=None,
    source=None,
    primitive=None,
    root_reason=None,
    edge=True,
    row=True,
):
    """A terminal row (once) and a new launch record with its spawn edge, as CAO writes them."""
    from cli_agent_orchestrator.clients import database as db_client

    if row:
        with db_client.SessionLocal() as db:
            if db.get(db_client.TerminalModel, terminal_id) is None:
                db.add(
                    db_client.TerminalModel(
                        id=terminal_id,
                        tmux_session=session,
                        tmux_window="w",
                        provider="claude_code",
                        agent_profile=profile,
                        working_directory=cwd,
                    )
                )
                db.commit()
    if parent is not None:
        source = source or "caller"
        primitive = primitive or "assign"
    elif source is None:
        source, primitive, root_reason = "root", "operator_launch", "operator"
    spawn = (
        db_client.SpawnEdgeInput(
            primitive=primitive or "unknown",
            parent_source=source,
            parent_terminal_id=parent[0] if parent else None,
            parent_launch_id=parent[1] if parent else None,
            root_reason=root_reason,
            run_id=None,
            trace_id=uuid4().hex,
            span_id=uuid4().hex[:16],
            parent_span_id=None,
        )
        if edge
        else None
    )
    launch_id = db_client.create_launch_record(
        terminal_id,
        session,
        "claude_code",
        profile,
        "profile",
        None,
        None,
        spawn_edge=spawn,
    )
    assert launch_id is not None
    return launch_id


def end_launch(terminal_id, reason="session_teardown"):
    from cli_agent_orchestrator.clients import database as db_client

    db_client.finalize_launch_records([terminal_id], reason)


def drop_row(database, terminal_id):
    """Delete only the terminals row: a teardown whose stamp and task release both failed."""
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute("DELETE FROM terminals WHERE id=?", (terminal_id,))
        connection.commit()


def conductor_put(api, body=None, key=None, query=""):
    return api.put(
        f"{WORKPLACE}/conductor{query}",
        json={"session": SESSION} if body is None else body,
        headers={"Idempotency-Key": key or uuid4().hex},
    )


def bind(api, body=None, key=None):
    response = conductor_put(api, body, key)
    assert response.status_code in {200, 202}, response.text
    refresh(api)
    receipt = api.get(f"{WORKPLACE}/requests/{response.json()['request_id']}").json()
    return response.json(), receipt


def conductor(api):
    response = api.get(f"{WORKPLACE}/conductor")
    assert response.status_code == 200, response.text
    return response.json()


def start(api, key="one", caller=CONDUCTOR, text=BRIEF_CANARY, request_key=None):
    item_id = show(api, key)["item_id"]
    return api.post(
        f"{WORKPLACE}/items/{item_id}/start",
        params={} if caller is None else {"caller_id": caller},
        json={"expected_output": text},
        headers={"Idempotency-Key": request_key or uuid4().hex},
    )


def started(api, key="one", **kwargs):
    response = start(api, key, **kwargs)
    assert response.status_code in {200, 201}, response.text
    return response.json()


def conducted(api, tmp_path, *keys, check=ARTIFACT, **fields):
    """A registered workplace with approved ready items and a bound, live conductor."""
    register(api, tmp_path)
    for key in keys or ("one",):
        add(api, key, check=check, **fields)
        approval(api, key)
    refresh(api)
    launch = terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
    bind(api)
    assert conductor(api)["conductor"] == "live"
    return launch


def worker(conductor_launch, terminal_id=None, session=SESSION, **kwargs):
    terminal_id = terminal_id or next_id()
    return terminal_id, terminal(
        terminal_id, session, parent=(CONDUCTOR, conductor_launch), **kwargs
    )


def assign(task_id, worker_id, launch_id, actor=CONDUCTOR):
    from cli_agent_orchestrator.services import task_service

    return task_service.assign(task_id, actor=actor, assignee=worker_id, worker_launch_id=launch_id)


def attempt(api, attempt_id):
    response = api.get(f"{WORKPLACE}/attempts/{attempt_id}")
    assert response.status_code == 200, response.text
    return response.json()


def rule(api, key="one"):
    item = show(api, key)
    return item["state"], item["rule"]


def history_kinds(database):
    return [
        kind for (kind,) in rows(database, "SELECT kind FROM backlog_history ORDER BY sequence")
    ]


def task_row(database, task_id):
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        return dict(connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())


def idp(monkeypatch):
    from cli_agent_orchestrator.security import auth

    monkeypatch.setenv("CAO_AUTH_JWKS_URI", "http://test.invalid/jwks")
    monkeypatch.setenv("CAO_AUTH_ISSUER", "https://issuer.invalid")
    monkeypatch.setattr(
        auth,
        "verified_claims",
        lambda bearer: {"iss": "https://issuer.invalid", "sub": "w", "scope": "cao:write"},
    )
    return {"Authorization": "Bearer stub"}


# ---------------------------------------------------------------- start


def test_start_reserves_links_and_assign_activates(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        first = show(api, "one")
        response = start(api)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["status"] == "reserved"
        assert body["attempt_id"] == body["request_id"]
        assert body["next"] == f"assign(task_id={body['task_id']})"
        assert body["reserved_until"] > 0
        # The start wrote the projection itself: a list straight after start never offers it.
        assert rule(api) == ("working", "attempt_reserved")
        listed = api.get(f"{WORKPLACE}/items", params={"state": "ready"}).json()["items"]
        assert listed == []
        working = api.get(f"{WORKPLACE}/items", params={"state": "working"}).json()["items"]
        assert [item["key"] for item in working] == ["one"]
        assert show(api, "one")["episode_id"] is None
        task = task_row(database, body["task_id"])
        assert task["owner"] == CONDUCTOR
        assert task["state"] == "ready"
        assert task["working_directory"] == str(tmp_path.resolve())
        assert json.loads(task["done_check"]) == ARTIFACT
        reserved = attempt(api, body["attempt_id"])
        assert reserved["task_id"] == body["task_id"]
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert rule(api) == ("working", "attempt_active")
        active = attempt(api, body["attempt_id"])
        assert active["status"] == "active"
        assert active["worker_launch_id"] == worker_launch
        assert active["assignment_id"]
        assert show(api, "one")["attempt"]["attempt_id"] == body["attempt_id"]
        assert first["episode_id"] is not None
    kinds = history_kinds(database)
    for kind in ("attempt_reserved", "attempt_linked", "attempt_activated"):
        assert "backlog." + kind in kinds
    reserved_event = [
        json.loads(payload)
        for kind, payload in rows(database, "SELECT kind, payload FROM backlog_history")
        if kind == "backlog.attempt_reserved"
    ][0]
    assert reserved_event["episode_id"] == first["episode_id"]
    assert reserved_event["ready_since"] == first["ready_since"]


def test_two_concurrent_starts_give_one_live_attempt(cao, tmp_path):
    database, _, engines = cao
    with client() as api:
        conducted(api, tmp_path)
        item_id = show(api, "one")["item_id"]
        engine = engines[-1]
        barrier = threading.Barrier(2)
        results = []

        def run(key):
            barrier.wait()
            results.append(engine.start("demo", item_id, key, "Build", CONDUCTOR))

        threads = [threading.Thread(target=run, args=(key,)) for key in ("left", "right")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        codes = sorted(code for code, _ in results)
        assert codes[0] == 201
        assert codes[1] in {409}
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts WHERE closed_at IS NULL") == [(1,)]
    assert rows(database, "SELECT COUNT(*) FROM tasks") == [(1,)]


class ContendedLock:
    """A workplace lock that reports when a second caller has to wait for it."""

    def __init__(self):
        self._lock = threading.Lock()
        self.contended = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if self._lock.acquire(blocking=False):
            return True
        self.contended.set()
        return self._lock.acquire(blocking, timeout) if blocking else False

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def _creates_by_thread(monkeypatch, gate=None):
    """Record which thread creates each task; optionally hold every create until `gate` is set."""
    from cli_agent_orchestrator.services import task_service

    create, callers = task_service.create, []

    def spy(*args, **kwargs):
        callers.append(threading.current_thread().name)
        if gate is not None:
            assert gate.wait(20)
        return create(*args, **kwargs)

    monkeypatch.setattr(task_service, "create", spy)
    return callers


def test_same_key_replay_waits_for_the_guard_and_returns_the_linked_task(
    cao, tmp_path, monkeypatch
):
    database, _, engines = cao
    callers = _creates_by_thread(monkeypatch)
    with client() as api:
        conducted(api, tmp_path)
        item_id = show(api, "one")["item_id"]
        engine = engines[-1]
        reserved, go, waiting = threading.Event(), threading.Event(), threading.Event()

        def pause(attempt_id):
            reserved.set()
            assert go.wait(20)

        engine.pause_after_reserve = pause
        engine.pause_before_guard_wait = lambda request_id: waiting.set()
        results = {}
        first = threading.Thread(
            name="first",
            target=lambda: results.setdefault(
                "first", engine.start("demo", item_id, "same", "Build", CONDUCTOR)
            ),
        )
        first.start()
        assert reserved.wait(20)
        engine.pause_after_reserve = None
        replay = threading.Thread(
            name="replay",
            target=lambda: results.setdefault(
                "replay", engine.start("demo", item_id, "same", "Build", CONDUCTOR)
            ),
        )
        replay.start()
        # The replay has reached the guard while the first call is still paused before its task.
        assert waiting.wait(20)
        assert "replay" not in results
        go.set()
        first.join(30)
        replay.join(30)
        engine.pause_before_guard_wait = None
        (code, body), (replay_code, replay_body) = results["first"], results["replay"]
        assert (code, replay_code) == (201, 200)
        assert body["task_id"] and replay_body["task_id"] == body["task_id"]
        assert replay_body["status"] == "reserved"
    # Only the first call ever creates a task: the replay waited instead of racing it.
    assert callers == ["first"]
    assert rows(database, "SELECT COUNT(*) FROM tasks") == [(1,)]


def test_a_replay_queued_on_the_workplace_lock_finds_the_guard_registered(
    cao, tmp_path, monkeypatch
):
    # The replay waits on the workplace lock while transaction 1 runs. The guard is registered
    # before that lock is released, so the replay never sees a reserved row with no guard and
    # never creates a task alongside the first call's. The first call's create is held until
    # the replay is seen waiting on the guard, so no step depends on a sleep.
    database, _, engines = cao
    waiting = threading.Event()
    callers = _creates_by_thread(monkeypatch, gate=waiting)
    with client() as api:
        conducted(api, tmp_path)
        item_id = show(api, "one")["item_id"]
        engine = engines[-1]
        lock = ContendedLock()
        engine._locks["demo"] = lock
        results = {}
        replay = threading.Thread(
            name="replay",
            target=lambda: results.setdefault(
                "replay", engine.start("demo", item_id, "same", "Build", CONDUCTOR)
            ),
        )

        def queue_replay(slug):
            engine.pause_before_reserve = None
            replay.start()
            assert lock.contended.wait(20)

        engine.pause_before_reserve = queue_replay
        engine.pause_before_guard_wait = lambda request_id: waiting.set()
        # Right after the workplace lock is released, hold the first call until the replay has
        # looked up the guard: a guard registered only after the release would be missing.
        engine.pause_after_unlock = lambda request_id: waiting.wait(20)
        threading.current_thread().name, name = "first", threading.current_thread().name
        try:
            results["first"] = engine.start("demo", item_id, "same", "Build", CONDUCTOR)
        finally:
            threading.current_thread().name = name
        replay.join(30)
        engine.pause_before_guard_wait = engine.pause_after_unlock = None
        (code, body), (replay_code, replay_body) = results["first"], results["replay"]
        assert (code, replay_code) == (201, 200)
        assert replay_body["task_id"] == body["task_id"]
    assert callers == ["first"]
    assert rows(database, "SELECT COUNT(*) FROM tasks") == [(1,)]


def test_replay_after_a_restart_before_linking_creates_and_links_one_task(cao, tmp_path):
    database, _, engines = cao
    with client() as api:
        conducted(api, tmp_path)
        item_id = show(api, "one")["item_id"]
        engine = engines[-1]

        def crash(attempt_id):
            raise SystemExit("simulated restart between transaction 1 and the task")

        engine.pause_after_reserve = crash
        with pytest.raises(SystemExit):
            engine.start("demo", item_id, "crash", "Build", CONDUCTOR)
        engine.pause_after_reserve = None
        code, body = engine.start("demo", item_id, "crash", "Build", CONDUCTOR)
        assert code == 200
        assert body["status"] == "reserved" and body["task_id"]
        again_code, again = engine.start("demo", item_id, "crash", "Build", CONDUCTOR)
        assert (again_code, again["task_id"]) == (200, body["task_id"])
        from cli_agent_orchestrator.services.backlog.requests import RequestConflict

        with pytest.raises(RequestConflict):
            engine.start("demo", item_id, "crash", "Other text", CONDUCTOR)
    assert rows(database, "SELECT COUNT(*) FROM tasks") == [(1,)]


@pytest.mark.parametrize("persistent", [False, True])
def test_feeder_request_between_prepass_and_reservation(cao, tmp_path, persistent):
    database, _, engines = cao
    with client() as api:
        conducted(api, tmp_path)
        engine = engines[-1]
        calls = []

        def feeder(slug):
            calls.append(slug)
            if persistent or len(calls) == 1:
                submit(api, "prioritise", key="one", priority=len(calls))

        engine.pause_before_reserve = feeder
        before = rows(database, "SELECT COUNT(*) FROM backlog_attempts")
        requests_before = rows(
            database, "SELECT COUNT(*) FROM backlog_requests WHERE intent GLOB '*\"start\"*'"
        )
        response = start(api)
        engine.pause_before_reserve = None
        assert len(calls) == 2
        if persistent:
            assert response.status_code == 409
            assert response.json()["reason"] == "busy"
            assert rows(database, "SELECT COUNT(*) FROM backlog_attempts") == before
            assert (
                rows(
                    database,
                    "SELECT COUNT(*) FROM backlog_requests WHERE intent GLOB '*\"start\"*'",
                )
                == requests_before
            )
        else:
            assert response.status_code == 201, response.text


def test_hold_filed_just_before_start_refuses_item_not_ready(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        submit(api, "hold", key="one", who="user", on="none", ask="Wait for me")
        response = start(api)
        assert response.status_code == 409
        assert response.json()["reason"] == "item_not_ready"
        receipt = api.get(f"{WORKPLACE}/requests/{response.json()['request_id']}").json()
        assert (receipt["status"], receipt["reason"]) == ("rejected", "item_not_ready")
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts") == [(0,)]
    assert rows(database, "SELECT COUNT(*) FROM tasks") == [(0,)]


@pytest.mark.parametrize("caller", ["worker", "unknown", "absent", "unbound", "idp"])
def test_non_conductor_and_idp_starts_are_refused_with_zero_rows(
    cao, tmp_path, monkeypatch, caller
):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        worker_id, _ = worker(launch)
        if caller == "unbound":
            cleared = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": "clear"})
            assert cleared.status_code in {200, 202}
            refresh(api)
            assert conductor(api)["conductor"] == "unbound"
    before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
    headers = idp(monkeypatch) if caller == "idp" else {}
    with client() as api:
        item_id = rows(database, "SELECT item_id FROM backlog_items")[0][0]
        params = {
            "worker": {"caller_id": worker_id},
            "unknown": {"caller_id": f"{0xDEADBEEF:08x}"},
        }.get(caller, {} if caller == "absent" else {"caller_id": CONDUCTOR})
        response = api.post(
            f"{WORKPLACE}/items/{item_id}/start",
            params=params,
            json={"expected_output": "Build"},
            headers={**headers, "Idempotency-Key": "refused"},
        )
        assert response.status_code == 403, response.text
        if caller == "idp":
            assert response.json()["detail"] == "agent identity unavailable"
        else:
            assert response.json()["detail"] == "conductor required"
    assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before
    assert rows(database, "SELECT COUNT(*) FROM tasks") == [(0,)]


@pytest.mark.parametrize("max_heavy", [1, 2])
def test_heavy_cap_counts_every_live_heavy_attempt(cao, tmp_path, max_heavy):
    _, settings, _ = cao
    configure(settings, max_heavy=max_heavy)
    with client() as api:
        conducted(api, tmp_path, "h1", "h2", "h3", weight="heavy")
        add(api, "light")
        approval(api, "light")
        refresh(api)
        for key in ("h1", "h2", "h3")[:max_heavy]:
            assert start(api, key).status_code == 201
        refused = start(api, ("h1", "h2", "h3")[max_heavy])
        assert refused.status_code == 409
        assert refused.json()["reason"] == "heavy_capacity"
        assert start(api, "light").status_code == 201


def test_home_directory_root_is_task_refused_and_closes_the_attempt(cao, tmp_path, monkeypatch):
    database, _, _ = cao
    monkeypatch.setenv("HOME", str(tmp_path))
    with client() as api:
        conducted(api, tmp_path)
        response = start(api)
        assert response.status_code == 409
        assert response.json()["reason"] == "task_refused"
        (closed,) = rows(database, "SELECT status, close_reason, task_id FROM backlog_attempts")
        assert closed == ("closed", "task_refused", None)
        refresh(api)
        assert rule(api) == ("ready", "eligible")


def test_a_same_key_replay_of_a_refused_start_is_409_with_the_close_reason(
    cao, tmp_path, monkeypatch
):
    # A conductor that lost the first 409 must learn the start was refused, not get a 2xx.
    monkeypatch.setenv("HOME", str(tmp_path))
    with client() as api:
        conducted(api, tmp_path)
        first = start(api, request_key="refused-once")
        assert first.status_code == 409, first.text
        assert first.json()["reason"] == "task_refused"
        replay = start(api, request_key="refused-once")
        assert replay.status_code == 409, replay.text
        body = replay.json()
        assert body["reason"] == "task_refused"
        assert body["request_id"] == first.json()["request_id"]
        assert body["detail"]


def test_an_attempt_closed_by_a_refresh_during_task_creation_is_409_not_201(
    cao, tmp_path, monkeypatch, clock
):
    from cli_agent_orchestrator.services import task_service

    database, settings, engines = cao
    configure(settings, reservation=60)
    create = task_service.create

    def expire_then_create(*args, **kwargs):
        # A refresh between task creation and the link closes the reserved attempt.
        clock[0] += 61_000
        engines[-1].refresh("demo")
        return create(*args, **kwargs)

    with client() as api:
        conducted(api, tmp_path)
        monkeypatch.setattr(task_service, "create", expire_then_create)
        response = start(api, request_key="closed-mid-create")
        assert response.status_code == 409, response.text
        body = response.json()
        assert body["reason"] == "reservation_expired"
        assert body["detail"]
        assert attempt(api, body["request_id"])["close_reason"] == "reservation_expired"
        monkeypatch.setattr(task_service, "create", create)
        replay = start(api, request_key="closed-mid-create")
        assert replay.status_code == 409, replay.text
        assert replay.json()["reason"] == "reservation_expired"


def test_a_replay_of_a_linked_start_still_answers_200_with_its_task(cao, tmp_path):
    with client() as api:
        conducted(api, tmp_path)
        first = start(api, request_key="linked")
        assert first.status_code == 201, first.text
        replay = start(api, request_key="linked")
        assert replay.status_code == 200, replay.text
        assert replay.json()["task_id"] == first.json()["task_id"]
        assert replay.json()["status"] == "reserved"
        assert "reason" not in replay.json()


def test_derived_task_check_drops_person_leaves():
    from cli_agent_orchestrator.services.backlog.tasks import derived_check

    other = {"kind": "artifact_present@1", "path": "other"}
    assert derived_check(PERSON) is None
    assert derived_check({"all": [PERSON, {"any": [PERSON]}]}) is None
    assert derived_check({"all": [ARTIFACT, PERSON]}) == ARTIFACT
    assert derived_check({"any": [PERSON, {"all": [ARTIFACT, PERSON, other]}]}) == {
        "all": [ARTIFACT, other]
    }
    assert derived_check(ARTIFACT) == ARTIFACT


def test_person_only_is_no_worker_check_and_mixed_gives_artifact_leaves_only(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path, "mixed", check={"all": [ARTIFACT, PERSON]})
        add(api, "person", check=PERSON)
        approval(api, "person")
        refresh(api)
        refused = start(api, "person")
        assert refused.status_code == 409
        assert refused.json()["reason"] == "no_worker_check"
        body = started(api, "mixed")
        task = task_row(database, body["task_id"])
        assert json.loads(task["done_check"]) == ARTIFACT
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        (tmp_path / "artifact").write_text("done")
        report = api.post(
            f"/tasks/{body['task_id']}/status",
            params={"caller_id": worker_id},
            json={"worker_status": "reported_done", "evidence": []},
        )
        assert report.status_code == 200, report.text
        assert task_row(database, body["task_id"])["state"] == "done"
        refresh(api)
        assert rule(api, "mixed") == ("waiting", "attempt_delivered")
        refresh(api)
        assert rule(api, "mixed") == ("waiting", "attempt_delivered")
        item = show(api, "mixed")
        accepted = api.post(
            f"{WORKPLACE}/items/{item['item_id']}/accept",
            json={"check_hash": item["check_hash"]},
            headers={"Idempotency-Key": "accept"},
        )
        assert accepted.status_code in {200, 202}
        refresh(api)
        assert rule(api, "mixed") == ("done", "check_passed")
        assert attempt(api, body["attempt_id"])["close_reason"] == "item_final"


# ---------------------------------------------------------------- reconcile


def test_worker_end_releases_the_task_and_the_item_is_ready_again(cao, tmp_path):
    from cli_agent_orchestrator.clients import database as db_client

    with client() as api:
        launch = conducted(api, tmp_path)
        before = show(api, "one")
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert rule(api) == ("working", "attempt_active")
        assert db_client.delete_terminal(worker_id, end_reason="session_teardown")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("ready", "eligible")
        assert item["episode_id"] not in (None, before["episode_id"])
        assert attempt(api, body["attempt_id"])["close_reason"] == "task_released"


def test_task_done_racing_facts_is_delivered_never_ready(cao, tmp_path):
    from cli_agent_orchestrator.services import task_service

    database, _, engines = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        engine = engines[-1]

        def race(slug):
            (tmp_path / "artifact").write_text("done")
            task_service.report_status(
                body["task_id"], actor=worker_id, worker_status="reported_done"
            )

        engine.pause_before_write = race
        refresh(api)
        engine.pause_before_write = None
        assert task_row(database, body["task_id"])["state"] == "done"
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("waiting", "attempt_delivered")
        assert item["attempt"]["status"] == "delivered"
        refresh(api)
        assert rule(api) == ("done", "check_passed")
        assert attempt(api, body["attempt_id"])["close_reason"] == "item_final"
    states = [
        json.loads(payload)["state"]
        for kind, payload in rows(database, "SELECT kind, payload FROM backlog_history")
        if kind == "backlog.state_changed"
    ]
    assert "ready" not in states[states.index("working") :]


@pytest.mark.parametrize("action", ["hold", "cancel"])
def test_task_held_or_cancelled_with_the_worker_live_is_unverified(cao, tmp_path, action):
    from cli_agent_orchestrator.clients import database as db_client
    from cli_agent_orchestrator.services import task_service

    reason = {"hold": "task_held", "cancel": "task_cancelled"}[action]
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        getattr(task_service, action)(body["task_id"], actor=CONDUCTOR)
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("unknown", "attempt_unverified")
        assert item["attempt"]["status_reason"] == reason
        refresh(api)
        assert rule(api) == ("unknown", "attempt_unverified")
        assert db_client.delete_terminal(worker_id, end_reason="session_teardown")
        refresh(api)
        assert rule(api) == ("ready", "eligible")
        assert attempt(api, body["attempt_id"])["close_reason"] == reason


def test_reused_terminal_id_with_a_failed_launch_record_is_launch_stale(cao, tmp_path):
    from cli_agent_orchestrator.clients import database as db_client

    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, old_launch = worker(launch)
        end_launch(worker_id)
        drop_row(database, worker_id)
        # The new incarnation's terminal row exists, but its launch record failed to write.
        terminal(worker_id)
        end_launch(worker_id)
        newest = db_client.get_launch_record(worker_id)
        assert newest["ended_at"] is not None
        assign(body["task_id"], worker_id, newest["id"])
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("unknown", "attempt_unverified")
        assert item["attempt"]["status_reason"] == "launch_stale"
        assert attempt(api, body["attempt_id"])["closed_at"] is None
        assert old_launch < newest["id"]


def test_an_active_launch_that_ended_with_its_row_gone_closes_launch_ended(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        drop_row(database, worker_id)
        end_launch(worker_id)
        assert task_row(database, body["task_id"])["state"] == "assigned"
        refresh(api)
        assert rule(api) == ("ready", "eligible")
        assert attempt(api, body["attempt_id"])["close_reason"] == "launch_ended"


@pytest.mark.parametrize("then", ["row_deleted", "task_released"])
def test_launch_failed_with_the_row_kept_is_launch_ended_row_kept(cao, tmp_path, then):
    from cli_agent_orchestrator.services import task_service

    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        end_launch(worker_id, "launch_failed")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("unknown", "attempt_unverified")
        assert item["attempt"]["status_reason"] == "launch_ended_row_kept"
        if then == "row_deleted":
            drop_row(database, worker_id)
            expected = "launch_ended"
        else:
            task_service.terminal_ended(worker_id)
            expected = "task_released"
        refresh(api)
        assert rule(api) == ("ready", "eligible")
        assert attempt(api, body["attempt_id"])["close_reason"] == expected


def test_newer_open_launch_for_a_reused_id_is_launch_ended_row_kept(cao, tmp_path):
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        terminal(worker_id, parent=(CONDUCTOR, launch))
        refresh(api)
        item = show(api, "one")
        assert item["attempt"]["status_reason"] == "launch_ended_row_kept"


def test_an_older_open_launch_is_not_live_when_the_current_one_failed(cao, tmp_path):
    """The terminal row names its launch: that one ended, so the older one is over too."""
    from cli_agent_orchestrator.clients import database as db_client

    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert show(api, "one")["attempt"]["status_reason"] != "launch_ended_row_kept"
        terminal(worker_id, parent=(CONDUCTOR, launch))
        with db_client.SessionLocal() as db:
            newest = db.get(
                db_client.LaunchRecordModel, db_client.get_launch_record(worker_id)["id"]
            )
            newest.launch_uid = db.get(db_client.TerminalModel, worker_id).launch_uid = "uid-2"
            newest.ended_at, newest.end_reason = datetime.now(timezone.utc), "launch_failed"
            db.commit()
        refresh(api)
        assert show(api, "one")["attempt"]["status_reason"] == "launch_ended_row_kept"


@pytest.mark.parametrize("case", ["launch_null", "launch_mismatch", "launch_missing"])
def test_unverifiable_worker_launches(cao, tmp_path, case):
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        other_id, other_launch = worker(launch)
        launch_id = {
            "launch_null": None,
            "launch_mismatch": other_launch,
            "launch_missing": 99_999,
        }[case]
        assign(body["task_id"], worker_id, launch_id)
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("unknown", "attempt_unverified")
        assert item["attempt"]["status_reason"] == case


def test_a_dependency_release_row_changes_nothing(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        with closing_transaction(sqlite3.connect(database)) as connection:
            for task_id in (body["task_id"], str(uuid4())):
                connection.execute(
                    "INSERT INTO task_events VALUES (?,?,?,?,?,?)",
                    (
                        str(uuid4()),
                        task_id,
                        "task.released",
                        CONDUCTOR,
                        "2026-12-18T00:00:00+00:00",
                        json.dumps({"state": "ready"}),
                    ),
                )
            connection.commit()
        refresh(api)
        assert rule(api) == ("working", "attempt_active")


# ---------------------------------------------------------------- reservation


def _assigned_at(database, task_id, created_at):
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE task_events SET created_at=? WHERE task_id=? AND kind='task.assigned'",
            (created_at, task_id),
        )
        connection.commit()


def _iso(ms):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def test_reservation_expires_without_an_assignment(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, reservation=60)
    with client() as api:
        conducted(api, tmp_path)
        body = started(api)
        clock[0] += 59_000
        refresh(api)
        assert rule(api) == ("working", "attempt_reserved")
        clock[0] += 1_000
        refresh(api)
        assert rule(api) == ("ready", "eligible")
        assert attempt(api, body["attempt_id"])["close_reason"] == "reservation_expired"


def test_reservation_expiry_never_closes_an_active_attempt(cao, tmp_path, clock):
    _, settings, _ = cao
    configure(settings, reservation=60)
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert rule(api) == ("working", "attempt_active")
        clock[0] += 120_000
        refresh(api)
        assert rule(api) == ("working", "attempt_active")
        active = attempt(api, body["attempt_id"])
        assert (active["status"], active["close_reason"]) == ("active", None)


def test_an_assignment_before_the_deadline_seen_after_it_keeps_one_row(cao, tmp_path, clock):
    database, settings, _ = cao
    configure(settings, reservation=60)
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        _assigned_at(database, body["task_id"], _iso(body["reserved_until"] - 1_000))
        clock[0] = body["reserved_until"] + 120_000
        refresh(api)
        assert rule(api) == ("working", "attempt_active")
        assert attempt(api, body["attempt_id"])["status"] == "active"
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts") == [(1,)]


@pytest.mark.parametrize("created_at", ["late", "not-a-time"])
def test_a_late_assignment_after_expiry_is_adopted_in_the_same_pass(
    cao, tmp_path, clock, created_at
):
    database, settings, _ = cao
    configure(settings, reservation=60)
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        stamp = _iso(body["reserved_until"] + 1_000) if created_at == "late" else created_at
        _assigned_at(database, body["task_id"], stamp)
        clock[0] = body["reserved_until"] + 120_000
        refresh(api)
        assert attempt(api, body["attempt_id"])["close_reason"] == "reservation_expired"
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("working", "attempt_active")
        assert item["attempt"]["opened_by"] == "late_assignment"
        assert item["attempt"]["task_id"] == body["task_id"]
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts WHERE closed_at IS NULL") == [(1,)]


def test_a_late_assignment_beside_a_live_attempt_is_a_conflict_until_one_ends(cao, tmp_path, clock):
    from cli_agent_orchestrator.clients import database as db_client

    database, settings, _ = cao
    configure(settings, reservation=60)
    with client() as api:
        launch = conducted(api, tmp_path)
        old = started(api)
        clock[0] = old["reserved_until"] + 1
        refresh(api)
        assert rule(api) == ("ready", "eligible")
        new = started(api)
        worker_id, worker_launch = worker(launch)
        assign(old["task_id"], worker_id, worker_launch)
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("unknown", "attempt_conflict")
        assert item["attempt"]["attempt_id"] == new["attempt_id"]
        assert "backlog.attempt_conflict" in history_kinds(database)
        assert db_client.delete_terminal(worker_id, end_reason="session_teardown")
        refresh(api)
        assert rule(api) == ("working", "attempt_reserved")


# ---------------------------------------------------------------- conductor


def test_set_resolves_the_current_launch_and_liveness_follows_the_rows(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        shown = conductor(api)
        assert shown["binding"]["launch_id"] == launch
        assert shown["binding"]["terminal_id"] == CONDUCTOR
        assert shown["binding"]["session_name"] == SESSION
        assert shown["binding"]["observed"] == "live"
        # The terminal relaunches: a newer open launch for the same id.
        terminal(CONDUCTOR, profile="cao_conductor")
        refresh(api)
        assert conductor(api)["conductor"] == "ended"
        assert start(api).status_code == 403
        status_body = api.get("/backlog/status", params={"workplace": "demo"}).json()
        assert status_body["conductor"] == "ended"


@pytest.mark.parametrize("case", ["ended_and_gone", "row_gone_stamp_failed", "launch_failed"])
def test_ended_wins_over_missing(cao, tmp_path, case):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        if case == "ended_and_gone":
            end_launch(CONDUCTOR)
            drop_row(database, CONDUCTOR)
            expected = "ended"
        elif case == "row_gone_stamp_failed":
            drop_row(database, CONDUCTOR)
            expected = "missing"
        else:
            end_launch(CONDUCTOR, "launch_failed")
            expected = "ended"
        refresh(api)
        assert conductor(api)["conductor"] == expected
        assert conductor(api)["binding"]["observed"] == expected
        assert start(api).status_code == 403


def test_rebinding_to_another_launch_closes_only_reserved_attempts(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path, "one", "two")
        reserved = started(api, "one")
        active = started(api, "two")
        worker_id, worker_launch = worker(launch)
        assign(active["task_id"], worker_id, worker_launch)
        refresh(api)
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        bind(api, {"terminal_id": other})
        assert conductor(api)["binding"]["terminal_id"] == other
        assert attempt(api, reserved["attempt_id"])["close_reason"] == "conductor_changed"
        assert attempt(api, active["attempt_id"])["status"] == "active"
    assert "backlog.conductor_bound" in history_kinds(database)


def test_set_for_a_terminal_without_an_open_launch_is_409_with_zero_rows(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        lost = next_id()
        terminal(lost)
        end_launch(lost)
        before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        for body in ({"terminal_id": lost}, {"terminal_id": f"{0xABCDEF12:08x}"}):
            response = conductor_put(api, body)
            assert response.status_code == 409
            assert response.json()["reason"] == "no_live_launch"
        assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before


@pytest.mark.parametrize(
    "body",
    [
        {"session": SESSION, "terminal_id": CONDUCTOR},
        {},
        {"session": SESSION, "launch_id": 1},
        {"terminal_id": CONDUCTOR.upper()},
        {"session": "bad name!"},
        {"session": "x" * 129},
    ],
)
def test_conductor_put_body_rules(cao, tmp_path, body):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        assert conductor_put(api, body).status_code == 422
        assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before


def test_conductor_writes_refuse_caller_id_and_idp(cao, tmp_path, monkeypatch):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        assert conductor_put(api, query=f"?caller_id={CONDUCTOR}").status_code == 403
        cleared = api.delete(
            f"{WORKPLACE}/conductor?caller_id={CONDUCTOR}", headers={"Idempotency-Key": "c"}
        )
        assert cleared.status_code == 403
        candidates = api.get(f"{WORKPLACE}/conductor/candidates", params={"caller_id": "x"})
        assert candidates.status_code == 403
    headers = idp(monkeypatch)
    with client() as api:
        response = api.put(
            f"{WORKPLACE}/conductor",
            json={"session": SESSION},
            headers={**headers, "Idempotency-Key": "idp"},
        )
        assert response.status_code == 403
        assert api.get(f"{WORKPLACE}/conductor/candidates", headers=headers).status_code == 403
        assert api.get(f"{WORKPLACE}/conductor", headers=headers).status_code == 200
    assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before


def _session_case(tmp_path, case):
    """Build one session layout. Return the terminal the session must bind, or None."""
    from cli_agent_orchestrator.clients import database as db_client

    launch = terminal(CONDUCTOR, profile="cao_conductor", cwd=str(tmp_path))
    expected = CONDUCTOR
    if case == "workers":
        worker(launch)
        worker(launch)
    elif case == "second_root":
        terminal(next_id(), primitive="operator_add", source="root", root_reason="operator")
        expected = None
    elif case == "only_workers":
        end_launch(CONDUCTOR)
        worker(launch)
        expected = None
    elif case == "no_edge":
        end_launch(CONDUCTOR)
        terminal(next_id(), edge=False)
        expected = None
    elif case == "shell_env_and_unknown_root":
        worker(launch, source="shell_env", primitive="operator_launch")
        terminal(next_id(), source="root", primitive="operator_launch", root_reason="unknown")
    elif case == "workflow_run_child":
        terminal(next_id(), source="workflow_run", primitive="workflow_step")
    elif case == "forged_caller":
        terminal(next_id(), parent=(f"{0xDEADBEEF:08x}", None))
    elif case == "root_source_with_parent":
        # A `root` source that still names a parent is not a root: all three columns count.
        terminal(
            next_id(),
            parent=(CONDUCTOR, launch),
            source="root",
            primitive="operator_launch",
            root_reason="operator",
        )
    elif case == "operator_reason_other_primitive":
        # `root_reason='operator'` alone is not enough: the primitive is the fifth column.
        terminal(next_id(), source="root", primitive="scheduled_flow", root_reason="operator")
    elif case == "older_root_launch":
        mixed = next_id()
        terminal(mixed)
        terminal(mixed, parent=(CONDUCTOR, launch))
    elif case == "other_session_root":
        end_launch(CONDUCTOR)
        terminal(next_id(), "cao-elsewhere", profile="cao_conductor")
        worker(launch)
        expected = None
    elif case == "non_operator_roots":
        end_launch(CONDUCTOR)
        for reason, primitive in (
            ("scheduled_flow", "scheduled_flow"),
            ("remote_inbound", "remote_handoff"),
            ("unknown", "unknown"),
        ):
            terminal(next_id(), source="root", primitive=primitive, root_reason=reason)
        expected = None
    assert db_client.get_launch_record(CONDUCTOR) is not None
    return expected


SESSION_CASES = [
    "workers",
    "second_root",
    "only_workers",
    "no_edge",
    "shell_env_and_unknown_root",
    "workflow_run_child",
    "forged_caller",
    "root_source_with_parent",
    "operator_reason_other_primitive",
    "older_root_launch",
    "other_session_root",
    "non_operator_roots",
]


@pytest.mark.parametrize("case", SESSION_CASES)
def test_session_resolution_counts_only_live_operator_roots(cao, tmp_path, case):
    database, _, _ = cao
    with client() as api:
        register(api, tmp_path)
        expected = _session_case(tmp_path, case)
        before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        response = conductor_put(api, {"session": "conductor"})
        if expected is not None:
            assert response.status_code == 202, response.text
            assert response.json()["resolved"]["terminal_id"] == expected
            assert response.json()["resolved"]["session"] == SESSION
            assert response.json()["resolved"]["working_directory"] == str(tmp_path)
            refresh(api)
            assert conductor(api)["binding"]["terminal_id"] == expected
            return
        assert response.status_code == 409, response.text
        body = response.json()
        assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before
        assert body["session"] == SESSION and body["session_found"] is True
        reasons = sorted(entry["reason"] for entry in body["terminals"])
        assert all("working_directory" in entry for entry in body["terminals"])
        if case == "second_root":
            assert body["reason"] == "several_root_terminals"
            assert reasons == ["root", "root"]
        else:
            assert body["reason"] == "no_root_terminal"
            assert "root" not in reasons
        if case == "no_edge":
            assert "no_edge" in reasons
        if case == "only_workers":
            assert "no_open_launch" in reasons and "child:caller" in reasons
        if case == "non_operator_roots":
            assert {"root:scheduled_flow", "root:remote_inbound", "root:unknown"} <= set(reasons)


@pytest.mark.parametrize("case", ["shell_env_and_unknown_root", "workflow_run_child"])
def test_session_listing_labels_non_candidates(cao, tmp_path, case):
    with client() as api:
        register(api, tmp_path)
        _session_case(tmp_path, case)
        end_launch(CONDUCTOR)
        body = conductor_put(api, {"session": SESSION}).json()
        reasons = {entry["reason"] for entry in body["terminals"]}
        if case == "workflow_run_child":
            assert "child:workflow_run" in reasons
        else:
            assert {"child:shell_env", "root:unknown"} <= reasons


@pytest.mark.parametrize("name", ["nosuchsession", "cao-nosuchsession"])
def test_unknown_session_is_no_root_terminal_with_session_found_false(cao, tmp_path, name):
    database, _, _ = cao
    with client() as api:
        register(api, tmp_path)
        response = conductor_put(api, {"session": name})
        assert response.status_code == 409
        body = response.json()
        assert body["reason"] == "no_root_terminal"
        assert (body["terminals"], body["session_found"]) == ([], False)
        assert body["detail"]
    assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == [(0,)]


@pytest.mark.parametrize("selector", ["session", "terminal_id"])
def test_a_same_launch_rebind_is_unchanged_and_closes_nothing(cao, tmp_path, selector):
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        bound_at = conductor(api)["binding"]["bound_at"]
        body = started(api)
        before = history_kinds(database).count("backlog.conductor_bound")
        response, receipt = bind(
            api, {"session": SESSION} if selector == "session" else {"terminal_id": CONDUCTOR}
        )
        assert (receipt["status"], receipt["unchanged"]) == ("applied", True)
        assert attempt(api, body["attempt_id"])["status"] == "reserved"
        assert history_kinds(database).count("backlog.conductor_bound") == before
        assert conductor(api)["binding"]["bound_at"] == bound_at
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert rule(api) == ("working", "attempt_active")


# ------------------------------------------------- binding requests in the write transaction


@pytest.mark.parametrize("how", ["deleted", "launch_failed"])
def test_a_bind_whose_launch_ended_before_the_refresh_is_launch_not_live(cao, tmp_path, how):
    from cli_agent_orchestrator.clients import database as db_client

    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        body = started(api)
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        response = conductor_put(api, {"terminal_id": other})
        assert response.status_code == 202
        if how == "deleted":
            db_client.delete_terminal(other, end_reason="session_teardown")
        else:
            end_launch(other, "launch_failed")
        refresh(api)
        receipt = status(api, response.json())
        assert (receipt["status"], receipt["reason"]) == ("rejected", "launch_not_live")
        assert conductor(api)["binding"]["terminal_id"] == CONDUCTOR
        assert attempt(api, body["attempt_id"])["status"] == "reserved"


def test_observed_comes_from_rows_read_after_the_fence(cao, tmp_path):
    _, _, engines = cao
    with client() as api:
        conducted(api, tmp_path)
        engine = engines[-1]
        engine.pause_before_write = lambda slug: end_launch(CONDUCTOR)
        refresh(api)
        engine.pause_before_write = None
        assert conductor(api)["binding"]["observed"] == "ended"


def test_a_pending_bind_applies_from_rows_read_after_the_fence(cao, tmp_path):
    _, _, engines = cao
    with client() as api:
        conducted(api, tmp_path)
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        response = conductor_put(api, {"terminal_id": other})
        engine = engines[-1]
        engine.pause_before_write = lambda slug: end_launch(other)
        refresh(api)
        engine.pause_before_write = None
        assert status(api, response.json())["reason"] == "launch_not_live"
        assert conductor(api)["binding"]["terminal_id"] == CONDUCTOR


def test_a_pending_bind_is_rejected_when_a_newer_launch_opened_on_its_terminal(cao, tmp_path):
    # The resolved launch never ended, but it is no longer the terminal's newest open launch.
    with client() as api:
        conducted(api, tmp_path)
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        response = conductor_put(api, {"terminal_id": other})
        terminal(other, "cao-other", profile="cao_conductor")
        refresh(api)
        assert status(api, response.json())["reason"] == "launch_not_live"
        assert conductor(api)["binding"]["terminal_id"] == CONDUCTOR


@pytest.mark.parametrize("then_applied", [True, False])
def test_rejected_binds_close_nothing_and_an_applied_one_closes_once(cao, tmp_path, then_applied):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        body = started(api)
        dead, alive = next_id(), next_id()
        terminal(dead, "cao-dead", profile="cao_conductor")
        terminal(alive, "cao-alive", profile="cao_conductor")
        rejected = conductor_put(api, {"terminal_id": dead}).json()
        applied = conductor_put(api, {"terminal_id": alive}).json() if then_applied else None
        end_launch(dead)
        refresh(api)
        assert status(api, rejected)["reason"] == "launch_not_live"
        closed = attempt(api, body["attempt_id"])
        if then_applied:
            assert status(api, applied)["status"] == "applied"
            assert closed["close_reason"] == "conductor_changed"
            closes = [
                json.loads(payload)
                for kind, payload in rows(database, "SELECT kind, payload FROM backlog_history")
                if kind == "backlog.attempt_closed"
            ]
            assert [entry["close_reason"] for entry in closes] == ["conductor_changed"]
        else:
            assert closed["status"] == "reserved"


def test_clear_deletes_the_binding_and_keeps_history(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        response = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": "clear"})
        assert response.status_code == 202
        refresh(api)
        assert conductor(api)["binding"] is None
        assert conductor(api)["conductor"] == "unbound"
        again = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": "clear"})
        assert again.status_code == 200
    assert rows(database, "SELECT COUNT(*) FROM backlog_conductors") == [(0,)]
    assert "backlog.conductor_cleared" in history_kinds(database)


# ---------------------------------------------------------------- candidates


def test_candidates_list_live_operator_roots_capped_at_fifty(cao, tmp_path):
    root = tmp_path / "work"
    (root / "sub").mkdir(parents=True)
    sibling = tmp_path / "work-sibling"
    sibling.mkdir()
    with client() as api:
        register(api, root)
        first = terminal(CONDUCTOR, profile="cao_conductor", cwd=str(root))
        terminal(next_id(), "cao-sub", cwd=str(root / "sub"))
        terminal(next_id(), "cao-sibling", cwd=str(sibling))
        for index in range(48):
            terminal(next_id(), f"cao-many-{index}", cwd=str(sibling))
        terminal(next_id(), "cao-odd", source="root", primitive="unknown", root_reason="unknown")
        worker(first)
        response = api.get(f"{WORKPLACE}/conductor/candidates")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 51
        assert len(body["candidates"]) == 50
        started_at = [entry["started_at"] for entry in body["candidates"]]
        assert started_at == sorted(started_at, reverse=True)
        assert all(entry["root_reason"] == "operator" for entry in body["candidates"])
        assert CONDUCTOR not in {entry["terminal_id"] for entry in body["candidates"]}
        assert "cao-odd" not in {entry["session"] for entry in body["candidates"]}
        by_session = {entry["session"]: entry for entry in body["candidates"]}
        assert by_session["cao-sub"]["under_workplace_root"] is True
        assert by_session["cao-sibling"]["under_workplace_root"] is False
        assert by_session["cao-sub"]["working_directory"] == str(root / "sub")
        end_launch(next(iter(by_session.values()))["terminal_id"])
        again = api.get(f"{WORKPLACE}/conductor/candidates").json()
        assert again["total"] == 50
        assert CONDUCTOR in {entry["terminal_id"] for entry in again["candidates"]}
        mine = next(entry for entry in again["candidates"] if entry["terminal_id"] == CONDUCTOR)
        assert mine["under_workplace_root"] is True


# ---------------------------------------------------------------- untagged and orphans


def test_untagged_workers_label_a_standing_child_and_orphan_tasks_count(cao, tmp_path):
    from cli_agent_orchestrator.services import task_service

    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        tagged_id, tagged_launch = worker(launch)
        assign(body["task_id"], tagged_id, tagged_launch)
        shepherd, shepherd_launch = worker(launch, profile="shepherd", primitive="handoff")
        refresh(api)
        shown = conductor(api)
        untagged = shown["untagged_workers"]
        assert untagged["total"] == 1
        (entry,) = untagged["workers"]
        assert (entry["launch_id"], entry["target_name"], entry["primitive"]) == (
            shepherd_launch,
            "shepherd",
            "handoff",
        )
        assert shown["orphan_tasks"] == 0
        # A task the conductor created but no attempt names: a crash between create and link.
        task_service.create(
            "orphan", "x", actor=CONDUCTOR, working_directory=str(tmp_path.resolve())
        )
        orphan = task_service.list_tasks()[0]
        task_service.approve(orphan["id"], actor=CONDUCTOR, check=ARTIFACT)
        assert conductor(api)["orphan_tasks"] == 1


# ---------------------------------------------------------------- hint


def test_the_refresh_hint_is_debounced_and_a_no_op_without_a_loop(cao, tmp_path):
    from cli_agent_orchestrator.clients import database as db_client
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    runtime.hint()
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        hinted = []
        loop = runtime.active_loop()
        assert loop is not None
        original = loop.request_all
        loop.request_all = lambda: hinted.append(True)
        try:
            assert db_client.delete_terminal(worker_id, end_reason="session_teardown")
        finally:
            loop.request_all = original
        assert hinted
    assert runtime.active_loop() is None
    runtime.hint()


def test_a_failing_hint_never_fails_teardown(cao, tmp_path, monkeypatch):
    from cli_agent_orchestrator.clients import database as db_client
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    def broken():
        raise RuntimeError("hint failed")

    monkeypatch.setattr(runtime, "hint", broken)
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        assert db_client.delete_terminal(worker_id, end_reason="session_teardown")
        assert task_row(cao[0], body["task_id"])["state"] == "ready"


# ---------------------------------------------------------------- flag off and migration


@pytest.mark.parametrize(
    "variant",
    ["absent", "false", "reservation-low", "reservation-high", "heavy-high", "heavy-bool"],
)
def test_attempts_off_or_invalid_serve_2a_free_slice_one(cao, tmp_path, variant):
    database, settings, _ = cao
    if variant in ("absent", "false"):
        configure(settings, None if variant == "absent" else False)
    else:
        configure(
            settings,
            reservation={"reservation-low": 59, "reservation-high": 3601}.get(variant),
            max_heavy={"heavy-high": 17, "heavy-bool": True}.get(variant),
        )
    with client() as api:
        assert backlog_paths(api) == SLICE1_PATHS
        register(api, tmp_path)
        add(api, "one")
        approval(api, "one")
        refresh(api)
        item_id = show(api, "one")["item_id"]
        assert api.get(f"{WORKPLACE}/conductor").status_code == 404
        assert (
            api.post(
                f"{WORKPLACE}/items/{item_id}/start",
                params={"caller_id": CONDUCTOR},
                json={"expected_output": "x"},
                headers={"Idempotency-Key": "k"},
            ).status_code
            == 404
        )
        reported = api.get("/backlog/status", params={"workplace": "demo"}).json()
        assert "conductor" not in reported
        if variant not in ("absent", "false"):
            assert reported["attempts"] == "invalid_settings"
    assert "backlog_conductors" not in tables(database)
    assert "conductor" not in cli.list_commands(click.Context(cli))
    assert cli.get_command(click.Context(cli), "conductor") is None


def test_attempts_on_migrates_component_version_two(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        assert CONDUCTOR_PATHS | ATTEMPT_PATHS <= backlog_paths(api)
        status_body = api.get("/backlog/status").json()
        assert status_body["attempts"] == "effective"
        register(api, tmp_path)
        assert api.get("/backlog/status", params={"workplace": "demo"}).json()["conductor"] == (
            "unbound"
        )
    assert rows(
        database, "SELECT version FROM backlog_component_schema WHERE component='attempts'"
    ) == [(2,)]
    assert "backlog_conductors" in tables(database)
    assert "conductor" in cli.list_commands(click.Context(cli))


def test_conductor_routes_precede_packaged_ui_mount(cao, tmp_path):
    from cli_agent_orchestrator.api.backlog import serve
    from cli_agent_orchestrator.services.backlog import migration
    from cli_agent_orchestrator.services.backlog.refresh import AttemptSettings

    database, _, _ = cao
    migration.migrate(database)
    migration.migrate_attempts(database)
    web_ui = tmp_path / "web_ui"
    web_ui.mkdir()
    (web_ui / "index.html").write_text("packaged web UI")

    @asynccontextmanager
    async def lifespan(app):
        async with serve("effective", app, database, AttemptSettings("effective", 900_000)):
            yield

    app = FastAPI(lifespan=lifespan)
    app.mount("/", StaticFiles(directory=web_ui, html=True), name="web")
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as api:
        assert api.get("/").text == "packaged web UI"
        register(api, tmp_path)
        assert conductor(api)["conductor"] == "unbound"
        assert api.get(f"{WORKPLACE}/conductor/candidates").json()["total"] == 0


@pytest.mark.parametrize("events", [True, False])
def test_2b_events_carry_no_terminal_id_brief_key_or_title_and_stay_small(cao, tmp_path, events):
    from cli_agent_orchestrator.clients import database as db_client

    database, settings, _ = cao
    configure(settings, events=events)
    with client() as api:
        register(api, tmp_path)
        submit(api, "add", key="roadmap:keycanary", title=TITLE_CANARY, check=ARTIFACT)
        approval(api, "roadmap:keycanary")
        refresh(api)
        launch = terminal(CONDUCTOR, profile="cao_conductor")
        bind(api)
        body = started(api, "roadmap:keycanary")
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        db_client.delete_terminal(worker_id, end_reason="session_teardown")
        refresh(api)
        end_launch(CONDUCTOR)
        refresh(api)
        api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": "c"})
        refresh(api)
    kinds = history_kinds(database)
    for kind in (
        "attempt_reserved",
        "attempt_linked",
        "attempt_activated",
        "attempt_closed",
        "conductor_bound",
        "conductor_observed",
        "conductor_cleared",
    ):
        assert "backlog." + kind in kinds, kind
    mirrored = rows(database, "SELECT kind, payload FROM cao_events WHERE kind GLOB 'backlog.*'")
    assert bool(mirrored) is events
    payloads = rows(database, "SELECT kind, payload FROM backlog_history") + mirrored
    for _, payload in payloads:
        for canary in (
            CONDUCTOR,
            worker_id,
            BRIEF_CANARY,
            "roadmap:keycanary",
            TITLE_CANARY,
            str(tmp_path),
            SESSION,
        ):
            assert canary not in payload, (canary, payload)
        assert len(payload.encode()) < 4096
    intents = [intent for (intent,) in rows(database, "SELECT intent FROM backlog_requests")]
    assert not any(BRIEF_CANARY in intent for intent in intents)


def test_request_kinds_including_2b_fit_the_history_bound():
    from cli_agent_orchestrator.services.backlog import models

    assert {"start", "bind_conductor", "clear_conductor"} <= set(models.SLICE2_KINDS)
    assert {"bind_conductor", "clear_conductor"} <= models.APPLIED_SLICE2_KINDS
    assert all(len(kind) <= 16 for kind in models.SLICE2_KINDS)


def test_click_leaves_with_the_conductor_group(cao):
    from test.test_command_catalog_matches_click import _assert_click_matches_catalog, _catalog_rows

    leaves = _assert_click_matches_catalog(attempts=True, wakes=False)
    assert {"conductor backlog set", "conductor backlog clear"} <= leaves
    assert not {leaf for leaf in leaves if leaf.startswith("backlog conductor")}

    catalog = _catalog_rows()
    assert catalog["conductor backlog set"] == "ConductorBacklogSet"
    assert catalog["conductor backlog clear"] == "ConductorBacklogClear"
    source = (Path(__file__).resolve().parents[2] / "tui/src/catalog.rs").read_text()
    for variant in ("ConductorBacklogSet", "ConductorBacklogClear"):
        block = source.split(f"CommandId::{variant} => Command {{", 1)[1].split("},", 1)[0]
        assert "Policy::Hidden" in block


def test_pending_binds_stay_pending_while_attempts_are_off(cao, tmp_path):
    _, settings, _ = cao
    with client() as api:
        register(api, tmp_path)
        terminal(CONDUCTOR, profile="cao_conductor")
        response = conductor_put(api)
        assert response.status_code == 202
        receipt = response.json()
    configure(settings, False)
    with client() as api:
        refresh(api)
        assert status(api, receipt)["status"] == "pending"
    configure(settings)
    with client() as api:
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        assert conductor(api)["conductor"] == "live"


# ---------------------------------------------------------------- review round 1


def test_a_worker_row_deleted_while_its_launch_stamp_failed_is_unverified(cao, tmp_path):
    # Teardown deleted the terminal row but never stamped the launch: not proven gone.
    database, _, _ = cao
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert rule(api) == ("working", "attempt_active")
        drop_row(database, worker_id)
        refresh(api)
        record = attempt(api, body["attempt_id"])
        assert (record["status"], record["status_reason"]) == ("unverified", "launch_missing")
        assert rule(api) != ("working", "attempt_active")
        assert rule(api)[0] != "ready"
        end_launch(worker_id)
        refresh(api)
        assert attempt(api, body["attempt_id"])["close_reason"] == "launch_ended"
        assert rule(api) == ("ready", "eligible")


def test_an_applied_clear_closes_the_old_conductors_reserved_attempts(cao, tmp_path):
    with client() as api:
        conducted(api, tmp_path)
        body = started(api)
        response = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": "clear"})
        assert response.status_code == 202
        refresh(api)
        record = attempt(api, body["attempt_id"])
        assert (record["status"], record["close_reason"]) == ("closed", "conductor_changed")
        assert rule(api) == ("ready", "eligible")


def test_a_clear_with_no_binding_records_no_conductor_cleared(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        register(api, tmp_path)
        response = api.delete(f"{WORKPLACE}/conductor", headers={"Idempotency-Key": "clear"})
        assert response.status_code == 202
        refresh(api)
        assert status(api, response.json())["status"] == "applied"
    assert "backlog.conductor_cleared" not in history_kinds(database)


def test_rebinding_away_and_back_in_one_refresh_closes_nothing(cao, tmp_path):
    # A to B then B to A in one pass ends where it began: the old launch is the current one.
    with client() as api:
        conducted(api, tmp_path)
        body = started(api)
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        away = conductor_put(api, {"terminal_id": other})
        back = conductor_put(api, {"terminal_id": CONDUCTOR})
        assert (away.status_code, back.status_code) == (202, 202)
        refresh(api)
        assert status(api, away.json())["status"] == "applied"
        assert status(api, back.json())["status"] == "applied"
        assert conductor(api)["binding"]["terminal_id"] == CONDUCTOR
        assert attempt(api, body["attempt_id"])["status"] == "reserved"


def test_a_conductor_replaced_during_start_gets_conductor_changed_not_the_attempt(cao, tmp_path):
    # The pre-pass applies a pending rebind; transaction 1 must refuse before it says anything
    # about the item's live attempt.
    with client() as api:
        launch = conducted(api, tmp_path)
        body = started(api)
        worker_id, worker_launch = worker(launch)
        assign(body["task_id"], worker_id, worker_launch)
        refresh(api)
        assert rule(api) == ("working", "attempt_active")
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        assert conductor_put(api, {"terminal_id": other}).status_code == 202
        response = start(api)
        assert response.status_code == 409, response.text
        refused = response.json()
        assert refused["reason"] == "conductor_changed"
        assert "attempt" not in refused
        assert body["task_id"] not in response.text


def test_approve_failing_after_create_is_task_refused_and_counted_as_an_orphan(
    cao, tmp_path, monkeypatch
):
    from cli_agent_orchestrator.services import task_service

    database, _, _ = cao

    def refuse(*args, **kwargs):
        raise ValueError("approve refused")

    monkeypatch.setattr(task_service, "approve", refuse)
    with client() as api:
        conducted(api, tmp_path)
        response = start(api)
        assert response.status_code == 409, response.text
        assert response.json()["reason"] == "task_refused"
        record = attempt(api, response.json()["request_id"])
        assert (record["status"], record["close_reason"]) == ("closed", "task_refused")
        refresh(api)
        assert rule(api) == ("ready", "eligible")
        # The created task stays as a draft: the backlog never writes tasks after creation, so
        # the show form reports it for the operator to clean up.
        assert rows(database, "SELECT state FROM tasks") == [("draft",)]
        assert conductor(api)["orphan_tasks"] == 1


def test_a_put_replay_returns_the_recorded_bind_after_the_session_gained_a_root(cao, tmp_path):
    with client() as api:
        conducted(api, tmp_path)
        first = conductor_put(api, key="bind-again")
        assert first.status_code == 202, first.text
        terminal(next_id(), primitive="operator_add", source="root", root_reason="operator")
        replay = conductor_put(api, key="bind-again")
        assert replay.status_code in {200, 202}, replay.text
        assert replay.json()["request_id"] == first.json()["request_id"]
        assert replay.json()["resolved"]["terminal_id"] == CONDUCTOR
        assert replay.json()["resolved"]["session"] == SESSION
        changed = conductor_put(api, {"terminal_id": CONDUCTOR}, key="bind-again")
        assert changed.status_code == 409


def test_the_bind_marker_reads_the_intent_kind_not_its_text(cao, tmp_path):
    with client() as api:
        register(api, tmp_path)
        receipt = submit(api, "add", key="odd", title="bind_conductor", check=ARTIFACT)
        refresh(api)
        assert "unchanged" not in status(api, receipt)


def test_ever_bound_reads_conductor_bound_rows_through_an_index(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
    plan = rows(
        database,
        "EXPLAIN QUERY PLAN SELECT payload FROM backlog_history "
        "WHERE workplace=? AND kind='backlog.conductor_bound'",
        "demo",
    )
    assert any("backlog_history_conductor_bound" in str(row) for row in plan), plan


@pytest.mark.parametrize("attempts", [False, "invalid"])
def test_the_refresh_hint_does_nothing_while_attempts_are_off(cao, tmp_path, monkeypatch, attempts):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    _, settings, _ = cao
    if attempts == "invalid":
        configure(settings, reservation=10)
    else:
        configure(settings, False)
    with client() as api:
        register(api, tmp_path)
        loop = runtime.active_loop()
        assert loop is not None
        calls = []
        monkeypatch.setattr(loop, "request_all", lambda: calls.append("all"))
        runtime.hint()
        assert calls == []


def test_the_refresh_hint_schedules_a_refresh_while_attempts_are_on(cao, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    with client() as api:
        register(api, tmp_path)
        loop = runtime.active_loop()
        assert loop is not None
        calls = []
        monkeypatch.setattr(loop, "request_all", lambda: calls.append("all"))
        runtime.hint()
        assert calls == ["all"]


# ---------------------------------------------------------------- review delta


def test_a_put_replay_naming_another_target_with_the_same_selector_is_a_conflict(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        by_id = conductor_put(api, {"terminal_id": CONDUCTOR}, key="by-id")
        by_session = conductor_put(api, {"session": "conductor"}, key="by-session")
        assert (by_id.status_code, by_session.status_code) == (202, 202)
        before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        again_id = conductor_put(api, {"terminal_id": other}, key="by-id")
        again_session = conductor_put(api, {"session": "cao-other"}, key="by-session")
        assert (again_id.status_code, again_session.status_code) == (409, 409)
        assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before
        refresh(api)
        assert conductor(api)["binding"]["terminal_id"] == CONDUCTOR


def test_a_put_replay_of_an_unchanged_bind_reports_like_the_request_route(cao, tmp_path):
    with client() as api:
        conducted(api, tmp_path)
        response, receipt = bind(api, {"terminal_id": CONDUCTOR}, key="same")
        assert (receipt["reason"], receipt["unchanged"]) == (None, True)
        replay = conductor_put(api, {"terminal_id": CONDUCTOR}, key="same")
        assert replay.status_code == 200, replay.text
        assert (replay.json()["reason"], replay.json()["unchanged"]) == (None, True)


def test_a_put_replay_with_its_rows_gone_reports_a_null_session(cao, tmp_path):
    database, _, _ = cao
    with client() as api:
        conducted(api, tmp_path)
        other = next_id()
        terminal(other, "cao-other", profile="cao_conductor")
        assert conductor_put(api, {"terminal_id": other}, key="gone").status_code == 202
        with closing_transaction(sqlite3.connect(database)) as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("DELETE FROM terminals WHERE id=?", (other,))
            connection.execute("DELETE FROM spawn_edges WHERE terminal_id=?", (other,))
            connection.execute("DELETE FROM launch_records WHERE terminal_id=?", (other,))
            connection.commit()
        replay = conductor_put(api, {"terminal_id": other}, key="gone")
        assert replay.status_code in {200, 202}, replay.text
        assert replay.json()["resolved"]["session"] is None
