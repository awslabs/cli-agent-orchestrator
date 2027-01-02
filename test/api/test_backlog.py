"""The opt-in backlog through its public API and CLI."""

import json
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from test.fixtures.database_file import use_database_file
from unittest.mock import patch
from uuid import UUID, uuid4

import click
import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.staticfiles import StaticFiles

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services import event_store, settings_service
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

WORKPLACE = "/backlog/workplaces/demo"
MISSING_ITEM_ID = UUID(int=0)
ARTIFACT = {"kind": "artifact_present@1", "path": "artifact"}
PERSON = {"kind": "person_accepted@1", "who": "local-operator", "ask": "Review the artifact"}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    database = tmp_path / "backlog.sqlite3"
    settings = tmp_path / "settings.json"
    with closing_transaction(sqlite3.connect(database)) as connection:
        event_store.migrate(connection)
    use_database_file(monkeypatch, database)
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings)
    monkeypatch.setenv("CAO_HOME_DIR", str(tmp_path))
    for name in ("CAO_TERMINAL_ID", "AUTH0_DOMAIN", "CAO_AUTH_JWKS_URI", "CAO_AUTH_LOCAL_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return database, settings


def configure(settings, backlog=True, tasks=True, *, events=True):
    settings.write_text(
        json.dumps(
            {
                "backlog": {"enabled": backlog},
                "tasks": {"enabled": tasks},
                "events": {"enabled": events},
            }
        )
    )


def client():
    return TestClient(main.app, base_url="http://localhost", client=("127.0.0.1", 12345))


def register(api, tmp_path, slug="demo", **kwargs):
    response = api.post("/backlog/workplaces", json={"slug": slug, "root": str(tmp_path)}, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()


def submit(api, kind, *, request_key=None, path=WORKPLACE, **fields):
    response = api.post(
        f"{path}/requests",
        json={"kind": kind, **fields},
        headers={"Idempotency-Key": request_key or uuid4().hex},
    )
    assert response.status_code in {200, 202}, response.text
    return response.json()


def status(api, receipt):
    response = api.get(f"{WORKPLACE}/requests/{receipt['request_id']}")
    assert response.status_code == 200, response.text
    return response.json()


def refresh(api):
    response = api.post(f"{WORKPLACE}/refresh")
    assert response.status_code == 200, response.text
    assert response.json()["server_instance_id"]
    return response.json()


def show(api, key):
    response = api.get(f"{WORKPLACE}/items", params={"key": key})
    assert response.status_code == 200, response.text
    item_id = response.json()["items"][0]["item_id"]
    response = api.get(f"{WORKPLACE}/items/{item_id}")
    assert response.status_code == 200, response.text
    return response.json()


def add(api, key, check=ARTIFACT, **fields):
    return submit(api, "add", key=key, title=f"Item {key}", check=check, **fields)


def approval(api, key):
    return submit(api, "approve", key=key)


def test_opt_in_diagnostic_and_cli_visibility(isolated):
    _, settings = isolated
    configure(settings, tasks=False)
    assert "backlog" in cli.list_commands(click.Context(cli))
    with client() as api:
        response = api.get("/backlog/status")
        assert response.status_code == 200
        assert response.json()["reason"] == "tasks_required"
        assert api.post(f"{WORKPLACE}/refresh").status_code == 404
        paths = api.get("/openapi.json").json()["paths"]
        assert {path for path in paths if path.startswith("/backlog")} == {"/backlog/status"}
        configure(settings)
        assert api.post(f"{WORKPLACE}/refresh").status_code == 404


def test_walkthrough_checked_completion_absorbs_later_cancel(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    (tmp_path / "artifact").write_text("evidence")
    with client() as api:
        register(api, tmp_path)
        receipt = add(api, "roadmap:demo/first")
        refresh(api)
        assert status(api, receipt)["status"] == "applied"
        item = show(api, "roadmap:demo/first")
        assert (item["state"], item["rule"], item["check_result"]) == (
            "waiting",
            "approval_required",
            None,
        )
        approval(api, "roadmap:demo/first")
        refresh(api)
        item = show(api, "roadmap:demo/first")
        assert item["state"] == "done" and item["done_at"]
        cancel = submit(api, "cancel", key="roadmap:demo/first")
        refresh(api)
        assert status(api, cancel)["reason"] == "item_final"
        assert show(api, "roadmap:demo/first")["done_at"] == item["done_at"]
        register(api, tmp_path, "other")
        assert api.get(f"/backlog/workplaces/other/items/{item['item_id']}").status_code == 404


def test_cancel_in_batch_beats_completion(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    (tmp_path / "artifact").write_text("evidence")
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        approval(api, "one")
        submit(api, "cancel", key="one")
        refresh(api)
        assert show(api, "one")["rule"] == "cancelled"
        refresh(api)
        assert show(api, "one")["state"] == "cancelled"


def test_dependency_chain_and_rejections_are_resolved_in_one_refresh(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        for key in ("one", "two", "three"):
            add(api, key, {"kind": "artifact_present@1", "path": key})
            approval(api, key)
        submit(api, "depend", key="two", dependency_key="one")
        submit(api, "depend", key="three", dependency_key="two")
        unknown_key = submit(api, "depend", key="one", dependency_key="absent")
        refresh(api)
        assert status(api, unknown_key)["reason"] == "unknown_dependency"
        assert show(api, "three")["state"] == "queued"
        (tmp_path / "one").write_text("one")
        (tmp_path / "two").write_text("two")
        refresh(api)
        assert [show(api, key)["state"] for key in ("one", "two", "three")] == [
            "done",
            "done",
            "ready",
        ]


def test_blocker_precedence_and_multiple_holds(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "prerequisite")
        add(api, "held")
        approval(api, "held")
        submit(api, "depend", key="held", dependency_key="prerequisite")
        first = submit(api, "hold", key="held", who="user", on="none", ask="First hold")
        second = submit(api, "hold", key="held", who="user", on="none", ask="Second hold")
        refresh(api)
        item = show(api, "held")
        assert item["rule"] == "dependency_pending"
        assert item["hold_count"] == 2
        submit(api, "undepend", key="held", dependency_key="prerequisite")
        submit(api, "release", key="held", hold_id=first["request_id"])
        refresh(api)
        item = show(api, "held")
        assert item["rule"] == "active_hold"
        assert [hold["hold_id"] for hold in item["holds"]] == [second["request_id"]]


def test_idempotency_ready_episode_and_health_survive_restart(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        receipt = add(api, "one", request_key="one-add", source_key="snapshot")
        approval(api, "one")
        submit(
            api,
            "observe_source",
            source_key="snapshot",
            source_generation=1,
            source_health="healthy",
        )
        first_refresh = refresh(api)
        first = show(api, "one")
        assert first["state"] == "ready"
        assert first["episode_id"] and first["ready_since"]
        refresh(api)
        assert show(api, "one")["ready_since"] == first["ready_since"]
        submit(
            api,
            "observe_source",
            source_key="snapshot",
            source_generation=2,
            source_health="degraded",
        )
        refresh(api)
        suspended = show(api, "one")
        assert suspended["state"] == "unknown"
        assert suspended["episode_id"] == first["episode_id"]
        assert suspended["ready_since"] == first["ready_since"]
    configure(settings, backlog=False)
    with client() as api:
        assert api.get("/backlog/status").status_code == 404
        assert api.get(f"{WORKPLACE}/items").status_code == 404
    configure(settings)
    with client() as api:
        repeated = add(api, "one", request_key="one-add", source_key="snapshot")
        assert repeated["request_id"] == receipt["request_id"]
        assert repeated["status"] == "applied"
        response = api.post(
            f"{WORKPLACE}/requests",
            json={"kind": "add", "key": "one", "title": "Changed"},
            headers={"Idempotency-Key": "one-add"},
        )
        assert response.status_code == 409
        submit(
            api,
            "observe_source",
            source_key="snapshot",
            source_generation=3,
            source_health="healthy",
        )
        assert refresh(api)["server_instance_id"] != first_refresh["server_instance_id"]
        recovered = show(api, "one")
        assert recovered["state"] == "ready"
        assert (recovered["episode_id"], recovered["ready_since"]) == (
            first["episode_id"],
            first["ready_since"],
        )
        history = api.get(f"{WORKPLACE}/items/{recovered['item_id']}/history").json()["events"]
        assert sum(event["kind"] == "backlog.item_created" for event in history) == 1


def test_acceptance_is_hash_bound_and_events_exclude_prose(isolated, tmp_path, caplog):
    database, settings = isolated
    configure(settings)
    secret_example = "test-only-display-prose-canary"
    with client() as api:
        register(api, tmp_path)
        add(api, "one", {**PERSON, "ask": secret_example})
        approval(api, "one")
        refresh(api)
        item = show(api, "one")
        assert item["state"] == "ready"
        accept_url = f"{WORKPLACE}/items/{item['item_id']}/accept"
        headers = {"Idempotency-Key": "bad-accept"}
        wrong = api.post(accept_url, headers=headers, json={"check_hash": "a" * 64})
        assert wrong.status_code == 202
        refresh(api)
        assert status(api, wrong.json())["reason"] == "check_changed"
        valid = api.post(
            accept_url,
            headers={"Idempotency-Key": "good-accept"},
            json={"check_hash": item["check_hash"]},
        )
        assert valid.status_code == 202
        refresh(api)
        assert show(api, "one")["state"] == "done"
        assert (
            api.post(
                f"{WORKPLACE}/requests",
                headers={"Idempotency-Key": "bad-fields"},
                json={"kind": "approve", "key": "one", "actor": secret_example},
            ).status_code
            == 422
        )
        assert secret_example not in caplog.text
    with closing_transaction(sqlite3.connect(database)) as connection:
        channel, trust = connection.execute(
            "SELECT channel, trust FROM backlog_acceptances"
        ).fetchone()
        assert (channel, trust) == ("http", "advisory")
        for table in ("backlog_history", "cao_events"):
            stored = str(connection.execute(f"SELECT payload FROM {table}").fetchall())
            assert secret_example not in stored
            assert str(tmp_path) not in stored
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM cao_events WHERE kind='backlog.done'"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize(
    ("method", "path", "scope", "allowed"),
    [
        ("GET", "/backlog/status", "read", True),
        ("GET", WORKPLACE, "read", True),
        ("GET", f"{WORKPLACE}/items", "read", True),
        ("GET", f"{WORKPLACE}/items/{MISSING_ITEM_ID}", "read", True),
        ("GET", f"{WORKPLACE}/items/{MISSING_ITEM_ID}/history", "read", True),
        ("GET", f"{WORKPLACE}/requests/{'a' * 64}", "read", True),
        ("POST", "/backlog/workplaces", "read", False),
        ("POST", f"{WORKPLACE}/requests", "read", False),
        ("POST", f"{WORKPLACE}/items/{MISSING_ITEM_ID}/accept", "read", False),
        ("POST", f"{WORKPLACE}/refresh", "read", False),
        ("POST", f"{WORKPLACE}/requests", "write", True),
        ("POST", f"{WORKPLACE}/refresh", "write", True),
        ("POST", "/backlog/workplaces", "admin", False),
        ("POST", f"{WORKPLACE}/items/{MISSING_ITEM_ID}/accept", "admin", False),
    ],
)
def test_auth_scope_matrix(isolated, monkeypatch, method, path, scope, allowed):
    from cli_agent_orchestrator.security import auth

    _, settings = isolated
    configure(settings)
    monkeypatch.setenv("CAO_AUTH_JWKS_URI", "http://test.invalid/jwks")
    monkeypatch.setenv("CAO_AUTH_ISSUER", "https://issuer.invalid")
    monkeypatch.setattr(
        auth,
        "verified_claims",
        lambda token: {"iss": "https://issuer.invalid", "sub": "test", "scope": f"cao:{scope}"},
        raising=False,
    )
    with client() as api:
        assert api.request(method, path).status_code == 401
        response = api.request(
            method,
            path,
            headers={"Authorization": "Bearer stub"},
            json={"kind": "add", "key": "one", "title": "One"},
        )
        assert (response.status_code not in {401, 403}) is allowed, response.text


def test_cli_operator_guard_and_walkthrough(isolated, tmp_path, monkeypatch):
    from cli_agent_orchestrator.utils import api_http

    _, settings = isolated
    configure(settings)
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
        result = runner.invoke(
            cli, ["backlog", "workplace", "add", "demo", "--root", str(tmp_path)]
        )
        assert result.exit_code == 0, result.output
        command = [
            "backlog",
            "add",
            "one",
            "--workplace",
            "demo",
            "--title",
            "Example",
            "--check",
            json.dumps(ARTIFACT),
        ]
        monkeypatch.setenv("CAO_TERMINAL_ID", "example-terminal")
        refused = runner.invoke(cli, command)
        assert refused.exit_code != 0 and "terminal" in refused.output.lower()
        monkeypatch.delenv("CAO_TERMINAL_ID")
        added = runner.invoke(cli, command)
        assert added.exit_code == 0, added.output
        approved = runner.invoke(cli, ["backlog", "approve", "one", "--workplace", "demo"])
        assert approved.exit_code == 0, approved.output
        refresh(api)
        shown = runner.invoke(cli, ["backlog", "show", "one", "--workplace", "demo", "--json"])
        assert shown.exit_code == 0, shown.output
        assert json.loads(shown.output)["state"] == "ready"
        parked = runner.invoke(
            cli, ["backlog", "park", "one", "--workplace", "demo", "--reason", "Later"]
        )
        assert parked.exit_code == 0, parked.output
        refresh(api)
        assert show(api, "one")["rule"] == "parked"
        unparked = runner.invoke(cli, ["backlog", "unpark", "one", "--workplace", "demo"])
        assert unparked.exit_code == 0, unparked.output
        refresh(api)
        assert show(api, "one")["state"] == "ready"


def test_off_and_diagnostic_have_no_backlog_schema_and_feature_precedes_auth(
    isolated,
    monkeypatch,
):
    database, settings = isolated
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "stub-shared-bearer")
    assert "backlog" not in cli.list_commands(click.Context(cli))
    for requested in (False, True):
        configure(settings, backlog=requested, tasks=False)
        with client() as api:
            assert api.post(f"{WORKPLACE}/refresh").status_code == 404
            assert api.get("/backlog/status").status_code == (401 if requested else 404)
            diagnostic = api.get(
                "/backlog/status", headers={"Authorization": "Bearer " + "stub-shared-bearer"}
            )
            assert diagnostic.status_code == (200 if requested else 404)
        with closing_transaction(sqlite3.connect(database)) as connection:
            assert (
                connection.execute(
                    "SELECT name FROM sqlite_master WHERE name GLOB 'backlog_*'"
                ).fetchall()
                == []
            )


def test_debounced_and_periodic_refresh_without_manual_call(isolated, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    _, settings = isolated
    configure(settings, events=False)
    monkeypatch.setattr(runtime, "DEBOUNCE_SECONDS", 0.01)
    monkeypatch.setattr(runtime, "REFRESH_SECONDS", 0.1)
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        receipt = approval(api, "one")
        deadline = time.monotonic() + 5
        while status(api, receipt)["status"] == "pending" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert status(api, receipt)["status"] == "applied"
        assert show(api, "one")["state"] == "ready"
        (tmp_path / "artifact").write_text("evidence")
        while show(api, "one")["state"] != "done" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert show(api, "one")["state"] == "done"
    database, _ = isolated
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM cao_events WHERE kind LIKE 'backlog.%'"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM backlog_history WHERE kind='backlog.done'"
            ).fetchone()[0]
            == 1
        )


def test_shared_bearer_grants_local_advisory_approval_but_denies_forwarding(
    isolated,
    tmp_path,
    monkeypatch,
):
    _, settings = isolated
    configure(settings)
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "stub-shared-bearer")
    credential = {"Authorization": "Bearer " + "stub-shared-bearer"}
    with client() as api:
        response = api.post(
            "/backlog/workplaces",
            headers={**credential, "X-Forwarded-For": "127.0.0.1"},
            json={"slug": "demo", "root": str(tmp_path)},
        )
        assert response.status_code == 403
        register(api, tmp_path, headers=credential)
        for key, fields in (
            ("add", {"kind": "add", "key": "one", "title": "One", "check": PERSON}),
            ("approve", {"kind": "approve", "key": "one"}),
        ):
            response = api.post(
                f"{WORKPLACE}/requests",
                headers={**credential, "Idempotency-Key": key},
                json=fields,
            )
            assert response.status_code == 202
        assert api.post(f"{WORKPLACE}/refresh", headers=credential).status_code == 200
        item_id = api.get(f"{WORKPLACE}/items", headers=credential).json()["items"][0]["item_id"]
        item = api.get(f"{WORKPLACE}/items/{item_id}", headers=credential).json()
        assert item["approval_trust"] == "advisory"
        acceptance = api.post(
            f"{WORKPLACE}/items/{item_id}/accept",
            headers={**credential, "Idempotency-Key": "accept"},
            json={"check_hash": item["check_hash"]},
        )
        assert acceptance.status_code == 202
        assert api.post(f"{WORKPLACE}/refresh", headers=credential).status_code == 200
        assert api.get(f"{WORKPLACE}/items/{item_id}", headers=credential).json()["state"] == "done"


@pytest.mark.parametrize(
    "prerequisites", [(), ("two",), ("two", "three")], ids=["self", "direct", "indirect"]
)
def test_dependency_cycle_is_refused(isolated, tmp_path, prerequisites):
    _, settings = isolated
    configure(settings)
    chain = ("one", *prerequisites)
    with client() as api:
        register(api, tmp_path)
        for key in chain:
            add(api, key)
            approval(api, key)
        edges = [
            submit(api, "depend", key=prior, dependency_key=following)
            for prior, following in zip(chain, chain[1:])
        ]
        cycle = submit(api, "depend", key=chain[-1], dependency_key=chain[0])
        refresh(api)
        for edge in edges:
            assert status(api, edge)["status"] == "applied"
        rejected = status(api, cycle)
        assert (rejected["status"], rejected["reason"]) == ("rejected", "dependency_cycle")
        assert show(api, chain[-1])["state"] == "ready"


def test_checked_completion_precedes_dependency_and_hold(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "prerequisite", check={"kind": "artifact_present@1", "path": "prerequisite"})
        add(api, "held")
        for key in ("prerequisite", "held"):
            approval(api, key)
        submit(api, "depend", key="held", dependency_key="prerequisite")
        submit(api, "hold", key="held", who="user", on="none", ask="Wait for acceptance")
        submit(api, "park", key="held", reason="Reserved for later")
        refresh(api)
        item = show(api, "held")
        assert item["rule"] == "dependency_pending"
        assert item["blockers"] == ["dependency_pending", "parked", "active_hold"]
        (tmp_path / "artifact").write_text("checked evidence")
        refresh(api)
        assert show(api, "prerequisite")["state"] == "ready"
        assert show(api, "held")["state"] == "done"


@pytest.mark.parametrize(
    ("blocker", "state", "rule"),
    [
        ("dependency", "queued", "dependency_pending"),
        ("hold", "waiting", "active_hold"),
        ("source", "unknown", "source_unavailable"),
    ],
)
def test_unapproved_item_reports_eligibility_blocker_first(
    isolated, tmp_path, blocker, state, rule
):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        if blocker == "source":
            add(api, "draft", source_key="snapshot")
        else:
            add(api, "draft")
        if blocker == "dependency":
            add(api, "prerequisite")
            submit(api, "depend", key="draft", dependency_key="prerequisite")
        elif blocker == "hold":
            hold = submit(api, "hold", key="draft", who="user", on="none", ask="Review")
        refresh(api)

        item = show(api, "draft")
        assert (item["state"], item["rule"]) == (state, rule)
        assert item["blockers"] == [rule, "approval_required"]
        assert item["check_result"] is None

        if blocker == "dependency":
            assert item["dependencies"] == ["prerequisite"]
            submit(api, "undepend", key="draft", dependency_key="prerequisite")
        elif blocker == "hold":
            assert [entry["hold_id"] for entry in item["holds"]] == [hold["request_id"]]
            submit(api, "release", key="draft", hold_id=hold["request_id"])
        else:
            submit(
                api,
                "observe_source",
                source_key="snapshot",
                source_generation=1,
                source_health="healthy",
            )
        refresh(api)

        item = show(api, "draft")
        assert (item["state"], item["rule"]) == ("waiting", "approval_required")
        assert item["blockers"] == ["approval_required"]
        assert item["check_result"] is None

        approval(api, "draft")
        refresh(api)
        item = show(api, "draft")
        assert (item["state"], item["rule"]) == ("ready", "eligible")
        assert item["blockers"] == []


def test_park_then_unpark_a_ready_item(isolated, tmp_path, caplog):
    database, settings = isolated
    configure(settings)
    reason = "Postpone this roadmap item".ljust(160, ".")
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        approval(api, "one")
        refresh(api)
        ready = show(api, "one")
        assert ready["state"] == "ready"
        invalid = api.post(
            f"{WORKPLACE}/requests",
            json={"kind": "park", "key": "one", "reason": reason + "."},
            headers={"Idempotency-Key": "park-too-long"},
        )
        assert invalid.status_code == 422
        park = submit(api, "park", key="one", reason=reason)
        refresh(api)
        assert status(api, park)["status"] == "applied"
        item = show(api, "one")
        assert (item["state"], item["rule"], item["blockers"]) == ("queued", "parked", ["parked"])
        assert item["park_reason"] == reason
        assert item["episode_id"] is None
    with client() as api:
        assert show(api, "one")["park_reason"] == reason
        submit(api, "unpark", key="one")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"], item["blockers"]) == ("ready", "eligible", [])
        assert item["park_reason"] is None
        assert item["episode_id"] and item["episode_id"] != ready["episode_id"]
    assert reason not in caplog.text
    with closing_transaction(sqlite3.connect(database)) as connection:
        for table in ("backlog_history", "cao_events"):
            assert reason not in str(connection.execute(f"SELECT payload FROM {table}").fetchall())


def test_dependency_pending_precedes_park_and_completed_dependency_leaves_it_parked(
    isolated,
    tmp_path,
):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "prerequisite", check={"kind": "artifact_present@1", "path": "prerequisite"})
        add(api, "one")
        approval(api, "prerequisite")
        approval(api, "one")
        submit(api, "depend", key="one", dependency_key="prerequisite")
        submit(api, "park", key="one", reason="Reserved for later")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("queued", "dependency_pending")
        assert item["blockers"] == ["dependency_pending", "parked"]
        (tmp_path / "prerequisite").write_text("checked evidence")
        refresh(api)
        assert show(api, "prerequisite")["state"] == "done"
        assert (show(api, "one")["state"], show(api, "one")["rule"]) == ("queued", "parked")


def test_park_precedes_active_hold_and_unpark_preserves_hold(isolated, tmp_path):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        approval(api, "one")
        submit(api, "hold", key="one", who="user", on="none", ask="Review")
        submit(api, "park", key="one", reason="Reserved for later")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("queued", "parked")
        assert item["blockers"] == ["parked", "active_hold"]
        submit(api, "unpark", key="one")
        refresh(api)
        item = show(api, "one")
        assert (item["state"], item["rule"]) == ("waiting", "active_hold")
        assert item["blockers"] == ["active_hold"]


@pytest.mark.parametrize("final", ["done", "cancelled"])
def test_park_on_a_final_item_is_rejected(isolated, tmp_path, final):
    _, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        add(api, "one")
        if final == "done":
            (tmp_path / "artifact").write_text("checked evidence")
            approval(api, "one")
        else:
            submit(api, "cancel", key="one")
        refresh(api)
        assert show(api, "one")["state"] == final
        park = submit(api, "park", key="one", reason="Reserved for later")
        refresh(api)
        assert status(api, park)["reason"] == "item_final"
        assert show(api, "one")["state"] == final


def test_routes_precede_packaged_ui_mount(isolated, tmp_path):
    from cli_agent_orchestrator.api.backlog import serve
    from cli_agent_orchestrator.services.backlog import migration

    database, _ = isolated
    migration.migrate(database)
    web_ui = tmp_path / "web_ui"
    web_ui.mkdir()
    (web_ui / "index.html").write_text("packaged web UI")

    @asynccontextmanager
    async def lifespan(app):
        async with serve("effective", app, database):
            yield

    app = FastAPI(lifespan=lifespan)
    app.mount("/", StaticFiles(directory=web_ui, html=True), name="web")
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as api:
        assert api.get("/").text == "packaged web UI"
        assert api.get("/backlog/status").json()["mode"] == "effective"
        register(api, tmp_path)
    assert TestClient(app, base_url="http://localhost").get("/backlog/status").status_code == 404


@pytest.mark.parametrize("tasks", [True, False], ids=["effective", "diagnostic"])
def test_a_restarted_app_keeps_its_own_lifespan_and_routes(isolated, tasks):
    """Each start used to wrap the app's lifespan once more, until starting hit the stack limit."""
    configure(isolated[1], tasks=tasks)
    lifespan = main.app.router.lifespan_context
    routes = list(main.app.router.routes)
    for _ in range(2):
        with client() as api:
            assert api.get("/backlog/status").status_code == 200
        assert main.app.router.lifespan_context is lifespan
        assert main.app.router.routes == routes


def test_local_operator_requires_local_host_and_accepts_ipv6_loopback(isolated, tmp_path):
    from cli_agent_orchestrator.api.backlog import serve
    from cli_agent_orchestrator.services.backlog import migration

    database, _ = isolated
    migration.migrate(database)

    @asynccontextmanager
    async def lifespan(app):
        async with serve("effective", app, database):
            yield

    # Exercise the backlog's own check independently of the main app's TrustedHost middleware.
    app = FastAPI(lifespan=lifespan)
    with TestClient(app, base_url="http://[::1]", client=("::1", 12345)) as api:
        refused = api.post(
            "/backlog/workplaces",
            headers={"Host": "example.invalid"},
            json={"slug": "demo", "root": str(tmp_path)},
        )
        assert refused.status_code == 403
        register(api, tmp_path)


@pytest.mark.parametrize(
    "intent",
    [
        {"kind": "approve", "key": "one"},
        {"kind": "approve", "group": "first"},
        {
            "kind": "observe_source",
            "source_key": "feed",
            "source_generation": 1,
            "source_health": "healthy",
        },
        {"kind": "add", "key": "one", "title": "Item one", "source_key": "feed"},
        {"kind": "propose", "key": "one", "title": "Item one", "source_key": "feed"},
    ],
)
def test_idp_cannot_submit_operator_only_intent(isolated, tmp_path, monkeypatch, intent):
    from cli_agent_orchestrator.security import auth

    database, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        monkeypatch.setenv("CAO_AUTH_JWKS_URI", "http://test.invalid/jwks")
        monkeypatch.setenv("CAO_AUTH_ISSUER", "https://issuer.invalid")
        monkeypatch.setattr(
            auth,
            "verified_claims",
            lambda bearer: {"iss": "https://issuer.invalid", "sub": "writer", "scope": "cao:write"},
        )
        result = api.post(
            f"{WORKPLACE}/requests",
            json=intent,
            headers={"Authorization": "Bearer stub", "Idempotency-Key": "protected"},
        )
        assert result.status_code == 403, result.text
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM backlog_requests").fetchone()[0] == 0


def test_oversized_requests_are_rejected_before_append(isolated, tmp_path):
    database, settings = isolated
    configure(settings)
    with client() as api:
        register(api, tmp_path)
        body = b'{"kind":"add","key":"one","title":"Item one"}'.ljust(32 * 1024 + 1, b" ")
        response = api.post(
            f"{WORKPLACE}/requests",
            content=body,
            headers={"Content-Type": "application/json", "Idempotency-Key": "oversized"},
        )
        assert response.status_code == 413
    with closing_transaction(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM backlog_requests").fetchone()[0] == 0


def _backlog_db_snapshot(database):
    with closing_transaction(sqlite3.connect(database)) as connection:
        schema = connection.execute("""SELECT type,name,sql FROM sqlite_master
               WHERE name GLOB 'backlog_*' ORDER BY name""").fetchall()
        connection.row_factory = sqlite3.Row
        rows = {
            name: [
                dict(row) for row in connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid')
            ]
            for kind, name, _ in schema
            if kind == "table"
        }
    return schema, rows


@pytest.mark.parametrize("era", ["fresh", "main-era", "1675-era", "partly migrated", "re-enabled"])
@pytest.mark.parametrize("requested", [False, True], ids=["off", "diagnostic"])
def test_inert_backlog_across_real_server_startup(isolated, tmp_path, monkeypatch, era, requested):
    from cli_agent_orchestrator.api import backlog as backlog_api
    from cli_agent_orchestrator.clients import schema_migrations
    from cli_agent_orchestrator.services.backlog import migration

    _, settings = isolated
    database = tmp_path / "startup.sqlite3"
    engine = use_database_file(monkeypatch, database)
    monkeypatch.setattr(event_store, "DATABASE_FILE", database)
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
                connection.execute(
                    "INSERT INTO backlog_workplaces "
                    "(slug,root,root_device,root_inode,created_by,created_at,input_revision) "
                    "VALUES ('demo',?,2,3,'operator',4,5)",
                    (str(tmp_path),),
                )
                connection.execute(
                    "INSERT INTO backlog_items "
                    "(workplace,item_id,item_key,title,priority,weight,created_by,created_at,version) "
                    "VALUES ('demo',?,'saved','Saved item',7,'light','operator',8,9)",
                    (str(uuid4()),),
                )
        if era == "re-enabled":
            configure(settings)
            with client() as api:
                register(api, tmp_path)
                add(api, "saved")
                refresh(api)
                assert show(api, "saved")["state"] == "waiting"

        before_schema, expected_rows = _backlog_db_snapshot(database)
        configure(settings, backlog=requested, tasks=False)
        with patch.object(backlog_api, "RefreshLoop") as loop, client() as api:
            assert api.get("/backlog/status").status_code == (200 if requested else 404)
            assert api.post(f"{WORKPLACE}/refresh").status_code == 404
            after_schema, after_rows = _backlog_db_snapshot(database)
            with closing_transaction(sqlite3.connect(database)) as connection:
                assert schema_migrations.applied_schema_version(connection) == 2
                if era == "partly migrated":
                    tenant, principal = schema_migrations.local_owner(connection)
                    (workplace,) = expected_rows["backlog_workplaces"]
                    (item,) = expected_rows["backlog_items"]
                    del workplace["owner_id"]
                    workplace.update(tenant_id=tenant, owner_principal_id=principal, name="demo")
                    item.update(tenant_id=tenant)
                else:
                    assert after_schema == before_schema
            assert after_rows == expected_rows
        loop.assert_not_called()
        assert _backlog_db_snapshot(database) == (after_schema, after_rows)
    finally:
        engine.dispose()
