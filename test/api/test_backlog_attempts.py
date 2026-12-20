"""External backlog attempts behind ``backlog.attempts.enabled`` (#1648 slice 2a)."""

import json
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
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
from typing import get_args
from uuid import uuid4

import click
import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.staticfiles import StaticFiles

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

SLICE1_PATHS = {
    "/backlog/status",
    "/backlog/workplaces",
    "/backlog/workplaces/{workplace}",
    "/backlog/workplaces/{workplace}/items",
    "/backlog/workplaces/{workplace}/items/{item_id}",
    "/backlog/workplaces/{workplace}/items/{item_id}/history",
    "/backlog/workplaces/{workplace}/requests",
    "/backlog/workplaces/{workplace}/requests/{request_id}",
    "/backlog/workplaces/{workplace}/items/{item_id}/accept",
    "/backlog/workplaces/{workplace}/refresh",
}
ATTEMPT_PATHS = {
    "/backlog/workplaces/{workplace}/items/{item_id}/attempts",
    "/backlog/workplaces/{workplace}/attempts/{attempt_id}",
}
SLICE2_TABLES = {"backlog_attempts", "backlog_component_schema"}
REF_CANARY = "terminal:canary7e:20261217T000000Z"
SOURCE_CANARY = "kit:crew-canary"
KEY_CANARY = "roadmap:keycanary"


def configure(settings, attempts=True, *, ttl=None, events=True, backlog=True, tasks=True):
    block: dict = {"enabled": backlog}
    if attempts is not None:
        block["attempts"] = {"enabled": attempts}
        if ttl is not None:
            block["attempts"]["external_ttl_seconds"] = ttl
    settings.write_text(
        json.dumps({"backlog": block, "tasks": {"enabled": tasks}, "events": {"enabled": events}})
    )


@pytest.fixture
def clock(monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    now = [time.time_ns() // 1_000_000]
    monkeypatch.setattr(runtime, "now_ms", lambda: now[0])
    return now


def feed(api, generation, health="healthy", source="feed"):
    return submit(
        api,
        "observe_source",
        source_key=source,
        source_generation=generation,
        source_health=health,
    )


def observe(api, key="one", ref="worker-1", generation=1, observation="open", source="feed"):
    return submit(
        api,
        "observe_attempt",
        key=key,
        source_key=source,
        source_generation=generation,
        external_ref=ref,
        observation=observation,
    )


def close(api, attempt_id, key="one"):
    return submit(api, "close_attempt", key=key, attempt_id=attempt_id)


def attempts(api, key="one", **params):
    item_id = show(api, key)["item_id"]
    response = api.get(f"{WORKPLACE}/items/{item_id}/attempts", params=params)
    assert response.status_code == 200, response.text
    return response.json()["attempts"]


def ready(api, tmp_path, *keys, **fields):
    register(api, tmp_path)
    for key in keys or ("one",):
        add(api, key, **fields)
        approval(api, key)
    feed(api, 1)
    refresh(api)


def rows(database, sql, *args):
    with closing_transaction(sqlite3.connect(database)) as connection:
        return connection.execute(sql, args).fetchall()


def tables(database):
    return {
        name
        for (name,) in rows(database, "SELECT name FROM sqlite_master WHERE name GLOB 'backlog_*'")
    }


def backlog_paths(api):
    return {
        path for path in api.get("/openapi.json").json()["paths"] if path.startswith("/backlog")
    }


def test_open_renew_and_close_an_external_attempt(isolated, tmp_path, clock):
    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        first = show(api, "one")
        assert first["state"] == "ready"
        opened = observe(api)
        refresh(api)
        assert status(api, opened)["status"] == "applied"
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("working", "attempt_external")
        assert item["attempt"]["attempt_id"] == opened["request_id"]
        assert item["attempt"]["status"] == "active"
        expires = item["attempt"]["expires_at"]
        for generation in (2, 3):
            clock[0] += 30_000
            feed(api, generation)
            renewed = observe(api, generation=generation)
            refresh(api)
            assert status(api, renewed)["status"] == "applied"
            assert show(api, "one")["attempt"]["expires_at"] > expires
            expires = show(api, "one")["attempt"]["expires_at"]
        (attempt,) = attempts(api)
        assert attempt["attempt_id"] == opened["request_id"]
        assert attempt["source_generation"] == 3
        clock[0] += 1_000
        observe(api, generation=3, observation="closed")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("ready", "eligible")
        assert item["episode_id"] not in (None, first["episode_id"])
        assert item["ready_since"] == clock[0]
        assert "attempt" not in item
        one = api.get(f"{WORKPLACE}/attempts/{opened['request_id']}").json()
        assert (one["status"], one["close_reason"], one["kind"]) == (
            "closed",
            "external_closed",
            "external",
        )
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts") == [(1,)]


def test_lapsed_ttl_goes_stale_and_never_ready(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings, ttl=60)
    with client() as api:
        ready(api, tmp_path)
        observe(api)
        refresh(api)
        clock[0] += 61_000
        feed(api, 2)
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("unknown", "attempt_stale")
        assert item["attempt"]["status_reason"] == "ttl_expired"
        assert item["episode_id"] is None
        for _ in range(2):
            clock[0] += 61_000
            feed(api, _ + 3)
            refresh(api)
            assert show(api, "one")["rule"] == "attempt_stale"
        observe(api, generation=4)
        refresh(api)
        assert show(api, "one")["rule"] == "attempt_external"


def test_degraded_generation_cannot_renew(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        observe(api)
        refresh(api)
        expires = show(api, "one")["attempt"]["expires_at"]
        clock[0] += 5_000
        feed(api, 2, "degraded")
        renewal = observe(api, generation=2)
        refresh(api)
        assert status(api, renewal)["reason"] == "source_degraded"
        item = show(api, "one")
        assert item["attempt"]["expires_at"] == expires
        assert (item["state"], item["rule"]) == ("unknown", "attempt_stale")
        assert item["attempt"]["status_reason"] == "source_unavailable"


def test_stale_generation_is_rejected(isolated, tmp_path):
    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        feed(api, 2)
        old = observe(api, generation=1)
        unknown_source = observe(api, generation=1, source="absent")
        refresh(api)
        assert status(api, old)["reason"] == "stale_generation"
        assert status(api, unknown_source)["reason"] == "stale_generation"
        assert show(api, "one")["state"] == "ready"
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts") == [(0,)]


def test_second_live_attempt_on_an_item_is_rejected(isolated, tmp_path):
    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path, "one", "two")
        feed(api, 1, source="other")
        observe(api)
        second_ref = observe(api, ref="worker-2")
        second_feeder = observe(api, source="other")
        same_ref_elsewhere = observe(api, key="two")
        refresh(api)
        assert status(api, second_ref)["reason"] == "attempt_live"
        assert status(api, second_feeder)["reason"] == "attempt_live"
        assert status(api, same_ref_elsewhere)["reason"] == "attempt_live"
        assert show(api, "two")["state"] == "ready"
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts WHERE closed_at IS NULL") == [(1,)]


def test_close_and_new_open_in_one_refresh_replace_the_live_attempt(isolated, tmp_path, clock):
    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        first = observe(api)
        refresh(api)
        assert show(api, "one")["attempt"]["attempt_id"] == first["request_id"]
        clock[0] += 1_000
        closed = observe(api, observation="closed")
        second = observe(api, ref="worker-2")
        refresh(api)
        assert status(api, closed)["status"] == "applied"
        assert status(api, second)["status"] == "applied"
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("working", "attempt_external")
        assert item["attempt"]["attempt_id"] == second["request_id"]
        assert item["attempt"]["external_ref"] == "worker-2"
        refresh(api)
    assert rows(
        database, "SELECT attempt_id, close_reason FROM backlog_attempts ORDER BY opened_at"
    ) == [(first["request_id"], "external_closed"), (second["request_id"], None)]


def test_attempt_pages_follow_next_cursor_newest_first(isolated, tmp_path, clock, monkeypatch):
    from cli_agent_orchestrator.utils import api_http

    _, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        opened = []
        for ref in ("worker-1", "worker-2", "worker-3"):
            clock[0] += 1_000
            opened.append(observe(api, ref=ref)["request_id"])
            refresh(api)
            observe(api, ref=ref, observation="closed")
            refresh(api)
        newest = opened[::-1]
        url = f"{WORKPLACE}/items/{show(api, 'one')['item_id']}/attempts"

        def page(**params):
            response = api.get(url, params=params)
            assert response.status_code == 200, response.text
            body = response.json()
            return [a["attempt_id"] for a in body["attempts"]], body["next_cursor"]

        assert page(limit=2) == (newest[:2], newest[1])
        assert page(limit=2, after=newest[1]) == (newest[2:], None)
        assert page(limit=3) == (newest, None)
        assert page() == (newest, None)
        assert api.get(url, params={"after": "d" * 64}).status_code == 404

        def get(target, **kwargs):
            kwargs.pop("allow_redirects", None)
            kwargs.pop("timeout", None)
            return api.get("/backlog" + target.split("/backlog", 1)[-1], **kwargs)

        monkeypatch.setattr(api_http, "get", get)
        runner = CliRunner()
        command = ["backlog", "attempts", "one", "--workplace", "demo", "--json", "--after"]
        shown = runner.invoke(cli, command + [newest[0]])
        assert shown.exit_code == 0, shown.output
        listed = json.loads(shown.output)
        assert [a["attempt_id"] for a in listed["attempts"]] == newest[1:]
        assert listed["next_cursor"] is None
        assert runner.invoke(cli, command + ["d" * 64]).exit_code != 0


@pytest.mark.parametrize("kind", ["observe_attempt", "close_attempt"])
def test_attempt_requests_replay_one_key_and_refuse_a_changed_body(isolated, tmp_path, kind):
    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        opened = observe(api)
        refresh(api)
        if kind == "observe_attempt":
            fields = {
                "key": "one",
                "source_key": "feed",
                "source_generation": 1,
                "external_ref": "worker-1",
                "observation": "closed",
            }
            changed = {**fields, "observation": "open"}
        else:
            fields = {"key": "one", "attempt_id": opened["request_id"]}
            changed = {**fields, "attempt_id": "c" * 64}
        first = submit(api, kind, request_key="attempt-key", **fields)
        assert first["status"] == "pending"
        replay = submit(api, kind, request_key="attempt-key", **fields)
        assert replay["request_id"] == first["request_id"]
        count = "SELECT COUNT(*) FROM backlog_requests"
        before = rows(database, count)
        response = api.post(
            f"{WORKPLACE}/requests",
            json={"kind": kind, **changed},
            headers={"Idempotency-Key": "attempt-key"},
        )
        assert response.status_code == 409, response.text
        assert rows(database, count) == before
        refresh(api)
        assert status(api, first)["status"] == "applied"
        applied = submit(api, kind, request_key="attempt-key", **fields)
        assert (applied["request_id"], applied["status"]) == (first["request_id"], "applied")
        assert show(api, "one")["state"] == "ready"
    assert rows(database, "SELECT COUNT(*) FROM backlog_attempts WHERE closed_at IS NULL") == [(0,)]


@pytest.mark.parametrize(
    "intent",
    [
        {
            "kind": "observe_attempt",
            "key": "one",
            "source_key": "feed",
            "source_generation": 1,
            "external_ref": "worker-1",
            "observation": "open",
        },
        {"kind": "close_attempt", "key": "one", "attempt_id": "a" * 64},
    ],
    ids=["observe", "close"],
)
@pytest.mark.parametrize("caller", ["idp", "caller_id"])
def test_idp_and_caller_id_writes_are_refused_with_zero_rows(
    isolated, tmp_path, monkeypatch, intent, caller
):
    from cli_agent_orchestrator.security import auth

    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        headers = {"Idempotency-Key": "refused"}
        url = f"{WORKPLACE}/requests"
        if caller == "idp":
            monkeypatch.setenv("CAO_AUTH_JWKS_URI", "http://test.invalid/jwks")
            monkeypatch.setenv("CAO_AUTH_ISSUER", "https://issuer.invalid")
            monkeypatch.setattr(
                auth,
                "verified_claims",
                lambda bearer: {"iss": "https://issuer.invalid", "sub": "w", "scope": "cao:write"},
            )
            headers["Authorization"] = "Bearer stub"
        else:
            url += "?caller_id=worker-x"
        response = api.post(url, json=intent, headers=headers)
        assert response.status_code == 403, response.text
    assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before


def test_operator_close_attempt_rules(isolated, tmp_path, clock):
    database, settings = isolated
    configure(settings, ttl=60)
    with client() as api:
        ready(api, tmp_path, "one", "two")
        first = observe(api)
        refresh(api)
        clock[0] += 61_000
        feed(api, 2)
        refresh(api)
        assert show(api, "one")["rule"] == "attempt_stale"
        closed = close(api, first["request_id"])
        refresh(api)
        assert status(api, closed)["status"] == "applied"
        assert show(api, "one")["state"] == "ready"
        assert api.get(f"{WORKPLACE}/attempts/{first['request_id']}").json()["close_reason"] == (
            "operator_closed"
        )
        again = close(api, first["request_id"])
        unknown_ref = observe(api, generation=2, ref="never-seen", observation="closed")
        refresh(api)
        assert status(api, again)["reason"] == "attempt_closed"
        assert status(api, unknown_ref)["reason"] == "unknown_attempt"

        active = observe(api, generation=2)
        refresh(api)
        assert show(api, "one")["attempt"]["status"] == "active"
        wrong_item = close(api, active["request_id"], key="two")
        unknown = close(api, "b" * 64)
        refresh(api)
        assert status(api, wrong_item)["reason"] == "unknown_attempt"
        assert status(api, unknown)["reason"] == "unknown_attempt"
        operator = close(api, active["request_id"])
        refresh(api)
        assert status(api, operator)["status"] == "applied"
        assert show(api, "one")["state"] == "ready"
        reopened = observe(api, generation=2)
        refresh(api)
        assert show(api, "one")["attempt"]["attempt_id"] == reopened["request_id"]
        assert len(attempts(api)) == 3

        (tmp_path / "artifact").write_text("evidence")
        refresh(api)
        assert show(api, "one")["state"] == "done"
        final = close(api, reopened["request_id"])
        refresh(api)
        assert status(api, final)["reason"] == "item_final"
    assert rows(
        database,
        "SELECT close_reason FROM backlog_attempts WHERE attempt_id=?",
        reopened["request_id"],
    ) == [("item_final",)]


def test_degraded_item_source_wins_over_an_active_attempt(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "one", source_key="snapshot")
        approval(api, "one")
        feed(api, 1)
        feed(api, 1, source="snapshot")
        refresh(api)
        observe(api)
        refresh(api)
        assert show(api, "one")["rule"] == "attempt_external"
        feed(api, 2, "degraded", source="snapshot")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("unknown", "source_unavailable")
        assert item["blockers"] == ["source_unavailable", "attempt_external"]
        assert item["attempt"]["status"] == "active"


def test_blockers_added_while_working_keep_it_working_and_are_listed(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path, "one", "prerequisite")
        observe(api)
        refresh(api)
        submit(api, "depend", key="one", dependency_key="prerequisite")
        submit(api, "park", key="one", reason="Later")
        submit(api, "hold", key="one", who="user", on="none", ask="Check with me")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("working", "attempt_external")
        assert item["blockers"] == [
            "attempt_external",
            "dependency_pending",
            "parked",
            "active_hold",
        ]


def test_done_latch_while_working_closes_the_attempt(isolated, tmp_path):
    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        opened = observe(api)
        refresh(api)
        (tmp_path / "artifact").write_text("evidence")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("done", "check_passed")
        assert "attempt" not in item
        renewal = observe(api)
        refresh(api)
        assert status(api, renewal)["reason"] == "item_final"
    assert rows(
        database,
        "SELECT status, close_reason FROM backlog_attempts WHERE attempt_id=?",
        opened["request_id"],
    ) == [("closed", "item_final")]


def test_episode_cleared_at_open_new_at_close_and_kept_across_priority(isolated, tmp_path, clock):
    _, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        first = show(api, "one")
        clock[0] += 1_000
        submit(api, "prioritise", key="one", priority=5)
        refresh(api)
        assert (show(api, "one")["episode_id"], show(api, "one")["ready_since"]) == (
            first["episode_id"],
            first["ready_since"],
        )
        clock[0] += 1_000
        opened = observe(api)
        refresh(api)
        working = show(api, "one")
        assert (working["episode_id"], working["ready_since"]) == (None, None)
        clock[0] += 1_000
        observe(api, observation="closed")
        refresh(api)
        again = show(api, "one")
        assert again["episode_id"] not in (None, first["episode_id"])
        assert again["ready_since"] == clock[0] > first["ready_since"]
        history = api.get(f"{WORKPLACE}/items/{first['item_id']}/history").json()["events"]
        reserved = next(e for e in history if e["kind"] == "backlog.attempt_observed")
        assert reserved["payload"]["attempt_id"] == opened["request_id"]


def test_idp_installation_reads_attempts_but_refuses_writes(isolated, tmp_path, monkeypatch):
    from cli_agent_orchestrator.security import auth

    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        opened = observe(api)
        refresh(api)
    monkeypatch.setenv("CAO_AUTH_JWKS_URI", "http://test.invalid/jwks")
    monkeypatch.setenv("CAO_AUTH_ISSUER", "https://issuer.invalid")
    monkeypatch.setattr(
        auth,
        "verified_claims",
        lambda bearer: {"iss": "https://issuer.invalid", "sub": "w", "scope": "cao:write"},
    )
    headers = {"Authorization": "Bearer stub"}
    with client() as api:
        assert api.get("/backlog/status", headers=headers).json()["attempts"] == "read_only"
        one = api.get(f"{WORKPLACE}/attempts/{opened['request_id']}", headers=headers)
        assert one.status_code == 200 and one.json()["status"] == "active"
        before = rows(database, "SELECT COUNT(*) FROM backlog_requests")
        response = api.post(
            f"{WORKPLACE}/requests",
            json={"kind": "close_attempt", "key": "one", "attempt_id": opened["request_id"]},
            headers={**headers, "Idempotency-Key": "idp-close"},
        )
        assert response.status_code == 403
        assert rows(database, "SELECT COUNT(*) FROM backlog_requests") == before


@pytest.mark.parametrize(
    "attempts",
    [None, False, "true", {"ttl": 59}, {"ttl": 86401}, {"ttl": True}, {"ttl": 60.0}],
    ids=["absent", "false", "string", "ttl-low", "ttl-high", "ttl-bool", "ttl-float"],
)
def test_attempts_off_and_invalid_settings_serve_slice_one(isolated, tmp_path, attempts):
    database, settings = isolated
    invalid = isinstance(attempts, dict)
    if invalid:
        configure(settings, True, ttl=attempts["ttl"])
    else:
        configure(settings, attempts)
    with client() as api:
        body = api.get("/backlog/status").json()
        assert body.get("attempts") == ("invalid_settings" if invalid else None)
        assert set(body) == {"mode", "server_instance_id"} | ({"attempts"} if invalid else set())
        assert backlog_paths(api) == SLICE1_PATHS
        ready(api, tmp_path)
        assert api.get(f"{WORKPLACE}/items", params={"state": "working"}).status_code == 422
        workplace_status = api.get("/backlog/status", params={"workplace": "demo"}).json()
        assert not {"live_attempts", "heavy_live"} & set(workplace_status)
        response = api.post(
            f"{WORKPLACE}/requests?caller_id=worker-x",
            json={"kind": "add", "key": "two", "title": "Two"},
            headers={"Idempotency-Key": "ignored-caller"},
        )
        assert response.status_code == 202
        observed = api.post(
            f"{WORKPLACE}/requests",
            json={
                "kind": "observe_attempt",
                "key": "one",
                "source_key": "feed",
                "source_generation": 1,
                "external_ref": "w",
                "observation": "open",
            },
            headers={"Idempotency-Key": "off-observe"},
        )
        assert observed.status_code == 422
        item_id = show(api, "one")["item_id"]
        assert api.get(f"{WORKPLACE}/items/{item_id}/attempts").status_code == 404
        assert "attempt" not in show(api, "one")
    assert not tables(database) & SLICE2_TABLES


def test_openapi_and_item_body_bytes_match_with_attempts_off(isolated, tmp_path):
    _, settings = isolated
    bodies = []
    for variant in (None, False, {"ttl": 1}):
        if isinstance(variant, dict):
            configure(settings, True, ttl=variant["ttl"])
        else:
            configure(settings, variant)
        with client() as api:
            if not bodies:
                ready(api, tmp_path)
            refresh(api)
            item = show(api, "one")
            item.pop("computed_at")
            item.pop("check_event_id")
            bodies.append((api.get("/openapi.json").content, item))
    assert bodies[0] == bodies[1] == bodies[2]


@pytest.mark.parametrize("off", ["disabled", "invalid_settings"])
def test_leftover_working_rows_are_reprojected_before_serving(isolated, tmp_path, off, clock):
    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path, "one", "two")
        opened = observe(api)
        refresh(api)
        assert show(api, "one")["state"] == "working"
        pending = observe(api, key="two", ref="worker-2")
    if off == "disabled":
        configure(settings, False)
    else:
        configure(settings, True, ttl=5)
    live = rows(database, "SELECT * FROM backlog_attempts ORDER BY attempt_id")
    with client() as api:
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("ready", "eligible")
        assert "working" not in api.get("/backlog/status", params={"workplace": "demo"}).text
        refresh(api)
        assert status(api, pending)["status"] == "pending"
    assert rows(database, "SELECT * FROM backlog_attempts ORDER BY attempt_id") == live
    configure(settings)
    with client() as api:
        refresh(api)
        assert status(api, pending)["reason"] is None
        assert status(api, pending)["status"] == "applied"
        assert show(api, "one")["attempt"]["attempt_id"] == opened["request_id"]
        assert show(api, "two")["state"] == "working"


def test_failed_reprojection_fails_startup_and_releases_the_home_lock(
    isolated, tmp_path, monkeypatch
):
    from cli_agent_orchestrator.services.backlog import refresh as runtime
    from cli_agent_orchestrator.utils import server_lock

    _, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path)
        observe(api)
        refresh(api)
    configure(settings, False)
    handles = []
    acquire = server_lock.acquire_server_lock

    def tracked(*args, **kwargs):
        handles.append(acquire(*args, **kwargs))
        return handles[-1]

    def broken(self, slug, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(server_lock, "acquire_server_lock", tracked)
    monkeypatch.setattr(runtime.RefreshCoordinator, "refresh", broken)
    with pytest.raises(RuntimeError, match="backlog attempts re-projection failed"):
        with client():
            pass
    assert handles and not any(handle.held for handle in handles)


def test_component_version_two_database_steps_down(isolated, tmp_path):
    from cli_agent_orchestrator.services.backlog import migration

    database, settings = isolated
    configure(settings)
    with client() as api:
        ready(api, tmp_path, "one", "two")
        anchor = submit(api, "prioritise", key="one", priority=1)
        verified = submit(api, "prioritise", key="two", priority=1)
        refresh(api)
        ids = {key: show(api, key)["item_id"] for key in ("one", "two")}
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.execute(
            "UPDATE backlog_component_schema SET version=2 WHERE component='attempts'"
        )
        connection.execute(
            "CREATE TABLE backlog_conductors (workplace TEXT PRIMARY KEY, launch_id INTEGER NOT NULL)"
        )
        for key, receipt, state in (("one", anchor, "reserved"), ("two", verified, "active")):
            connection.execute(
                """INSERT INTO backlog_attempts
                   (workplace,attempt_id,item_id,request_id,kind,status,opened_by,weight,actor,trust,
                    task_id,verified_launch,opened_at,version)
                   VALUES ('demo',?,?,?,'task',?,'start','light','launch:1','advisory',?,?,1,1)""",
                (
                    receipt["request_id"],
                    ids[key],
                    receipt["request_id"],
                    state,
                    str(uuid4()),
                    int(state == "active"),
                ),
            )
        connection.commit()
    schema = migration._schema
    with client() as api:
        refresh(api)
        for key in ("one", "two"):
            item = show(api, key)
            assert (item["state"], item["rule"]) == ("unknown", "attempt_unverified")
            assert item["attempt"]["status_reason"] == "unsupported_kind"
        refused = close(api, verified["request_id"], key="two")
        applied = close(api, anchor["request_id"])
        refresh(api)
        assert status(api, refused)["reason"] == "attempt_active"
        assert status(api, applied)["status"] == "applied"
        assert show(api, "one")["state"] == "ready"
        assert show(api, "two")["state"] == "unknown"
    assert rows(database, "SELECT version FROM backlog_component_schema") == [(2,)]
    assert "backlog_conductors" in tables(database)
    with closing_transaction(sqlite3.connect(database)) as connection:
        connection.row_factory = sqlite3.Row
        assert "backlog_conductors" in schema(connection)


def test_cli_leaves_follow_the_attempts_predicate(isolated, tmp_path, monkeypatch):
    from cli_agent_orchestrator.utils import api_http

    _, settings = isolated

    def leaves():
        group = cli.get_command(click.Context(cli), "backlog")
        assert isinstance(group, click.Group)
        return set(group.list_commands(click.Context(group)))

    configure(settings, False)
    assert not {"attempts", "close-attempt"} & leaves()
    configure(settings, True, ttl=1)
    assert not {"attempts", "close-attempt"} & leaves()
    configure(settings)
    assert {"attempts", "close-attempt"} <= leaves()
    runner = CliRunner()
    with client() as api:

        def post(url, **kwargs):
            kwargs.pop("allow_redirects", None)
            kwargs.pop("timeout", None)
            return api.post("/backlog" + url.split("/backlog", 1)[-1], **kwargs)

        def get(url, **kwargs):
            kwargs.pop("allow_redirects", None)
            kwargs.pop("timeout", None)
            return api.get("/backlog" + url.split("/backlog", 1)[-1], **kwargs)

        monkeypatch.setattr(api_http, "post", post)
        monkeypatch.setattr(api_http, "get", get)
        ready(api, tmp_path)
        opened = observe(api)
        refresh(api)
        listed = runner.invoke(
            cli, ["backlog", "list", "--workplace", "demo", "--state", "working"]
        )
        assert listed.exit_code == 0 and "one  working" in listed.output, listed.output
        shown = runner.invoke(cli, ["backlog", "attempts", "one", "--workplace", "demo", "--json"])
        assert shown.exit_code == 0, shown.output
        assert json.loads(shown.output)["attempts"][0]["attempt_id"] == opened["request_id"]
        command = ["backlog", "close-attempt", "one", opened["request_id"], "--workplace", "demo"]
        monkeypatch.setenv("CAO_TERMINAL_ID", "worker-x")
        refused = runner.invoke(cli, command)
        assert refused.exit_code != 0 and "terminal" in refused.output.lower()
        monkeypatch.delenv("CAO_TERMINAL_ID")
        closed = runner.invoke(cli, command)
        assert closed.exit_code == 0, closed.output
        refresh(api)
        assert show(api, "one")["state"] == "ready"
    configure(settings, False)
    off = runner.invoke(cli, ["backlog", "list", "--workplace", "demo", "--state", "working"])
    assert off.exit_code != 0


@pytest.mark.parametrize("events", [True, False])
def test_attempt_events_carry_no_ref_source_or_terminal_and_stay_small(
    isolated, tmp_path, clock, events
):
    database, settings = isolated
    configure(settings, ttl=60, events=events)
    with client() as api:
        register(api, tmp_path)
        add(api, KEY_CANARY)
        approval(api, KEY_CANARY)
        feed(api, 1, source=SOURCE_CANARY)
        refresh(api)
        observe(api, KEY_CANARY, ref=REF_CANARY, source=SOURCE_CANARY)
        refresh(api)
        clock[0] += 61_000
        feed(api, 2, source=SOURCE_CANARY)
        refresh(api)
        observe(
            api,
            KEY_CANARY,
            ref=REF_CANARY,
            source=SOURCE_CANARY,
            generation=2,
            observation="closed",
        )
        refresh(api)
        assert show(api, KEY_CANARY)["state"] == "ready"
    kinds = [kind for (kind,) in rows(database, "SELECT kind FROM backlog_history")]
    for kind in ("attempt_observed", "attempt_stale", "attempt_closed"):
        assert "backlog." + kind in kinds
    mirrored = rows(database, "SELECT kind, payload FROM cao_events WHERE kind GLOB 'backlog.*'")
    assert bool(mirrored) is events
    for _, payload in rows(database, "SELECT kind, payload FROM backlog_history") + mirrored:
        for canary in (REF_CANARY, "canary7e", SOURCE_CANARY, KEY_CANARY, str(tmp_path)):
            assert canary not in payload
        assert len(payload.encode()) < 4096
    stale = [
        json.loads(payload)
        for kind, payload in rows(database, "SELECT kind, payload FROM backlog_history")
        if kind == "backlog.attempt_stale"
    ]
    assert stale[0]["status_reason"] == "ttl_expired"


def test_request_kind_names_fit_the_history_bound():
    from cli_agent_orchestrator.services.backlog import models

    def subclasses(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from subclasses(sub)

    kinds = set(models.SLICE2_KINDS)
    for cls in subclasses(models.Body):
        # Check leaves also carry a `kind`, but they are versioned leaf names, not requests.
        if "kind" in cls.model_fields and not cls.__name__.endswith("Check"):
            kinds |= set(get_args(cls.model_fields["kind"].annotation))
    assert {"observe_attempt", "close_attempt", "start", "bind_conductor"} <= kinds
    assert all(len(kind) <= 16 for kind in kinds)


def test_attempt_routes_precede_packaged_ui_mount(isolated, tmp_path):
    from cli_agent_orchestrator.api.backlog import serve
    from cli_agent_orchestrator.services.backlog import migration
    from cli_agent_orchestrator.services.backlog.refresh import AttemptSettings

    database, _ = isolated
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
        assert api.get("/backlog/status").json()["attempts"] == "effective"
        register(api, tmp_path)
        assert api.get(f"{WORKPLACE}/attempts/{'a' * 64}").status_code == 404
        assert api.get(f"{WORKPLACE}/attempts/{'a' * 64}").json()["detail"] == (
            "backlog record missing"
        )


@pytest.mark.parametrize("era", ["fresh", "main-era", "1675-era", "partly migrated", "populated"])
@pytest.mark.parametrize("variant", ["absent", "invalid_settings"])
def test_no_attempt_ddl_on_real_startup_with_attempts_off(
    isolated, tmp_path, monkeypatch, era, variant
):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from cli_agent_orchestrator.clients import database as db_client
    from cli_agent_orchestrator.services.backlog import migration

    _, settings = isolated
    database = tmp_path / "startup.sqlite3"
    monkeypatch.setattr(constants, "DATABASE_FILE", database)
    monkeypatch.setattr(event_store, "DATABASE_FILE", database)
    engine = create_engine(f"sqlite:///{database}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(db_client, "engine", engine)
    monkeypatch.setattr(db_client, "SessionLocal", sessionmaker(bind=engine))
    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    try:
        with closing_transaction(sqlite3.connect(database)) as connection:
            if era in {"main-era", "1675-era"}:
                connection.executescript((fixtures / "backlog-main-era.sql").read_text())
            if era == "1675-era":
                connection.executescript((fixtures / "backlog-1675-era.sql").read_text())
            if era == "partly migrated":
                connection.execute(migration.DDL[0])
                connection.execute(migration.DDL[1])
        configure(
            settings, None if variant == "absent" else True, ttl=None if variant == "absent" else 0
        )
        with client() as api:
            if era == "populated":
                register(api, tmp_path)
                ready_keys = ("one", "two", "three", "four", "five")
                for key in ready_keys:
                    add(api, key)
                approval(api, "two")
                approval(api, "three")
                submit(api, "depend", key="three", dependency_key="one")
                submit(api, "park", key="four", reason="Later")
                submit(api, "hold", key="two", who="user", on="none", ask="Wait")
                submit(api, "cancel", key="five")
                refresh(api)
                submit(api, "prioritise", key="one", priority=3)
            assert backlog_paths(api) == SLICE1_PATHS
        assert not tables(database) & SLICE2_TABLES
        assert {"backlog_items", "backlog_schema"} <= tables(database)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("variant", "count"), [("absent", 154), ("false", 154), ("invalid_settings", 154), ("on", 156)]
)
def test_click_leaf_count_follows_the_attempts_predicate(isolated, variant, count):
    from test.test_command_catalog_matches_click import _click_leaves

    _, settings = isolated
    configure(
        settings,
        {"absent": None, "false": False}.get(variant, True),
        ttl=0 if variant == "invalid_settings" else None,
    )
    assert len(_click_leaves()) == count
