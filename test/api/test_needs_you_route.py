"""``GET /needs-you`` and the refusals that feed it (issue #1669, first step).

The route is one read-only list of what waits for a person: terminals whose live status is
``waiting_user_answer`` and plans that were refused and not yet approved. The plan half exists
because a refused start writes no run row and an approval gets a row only once it is granted, so
the refusal itself has to be recorded. That record is written beside the refusal at all three gate
call sites, and the caller must be told exactly what it was told before.
"""

import json
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import Base
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.models.workflow import ScriptSpec
from cli_agent_orchestrator.services import (
    approval_store,
    execution_manifest,
    manifest_freeze,
    settings_service,
)
from cli_agent_orchestrator.services import status_monitor as status_monitor_module
from cli_agent_orchestrator.services import workflow_journal, workflow_spec_service
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

PLAN = "plan-v1:" + "c" * 64
WAITING = TerminalStatus.WAITING_USER_ANSWER.value


@pytest.fixture
def env(tmp_path, monkeypatch, request) -> SimpleNamespace:
    from cli_agent_orchestrator.services import plan_requests

    path = tmp_path / "route.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    request.addfinalizer(engine.dispose)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(constants, "DATABASE_FILE", path)
    for module in (approval_store, plan_requests, workflow_journal):
        monkeypatch.setattr(module, "DATABASE_FILE", path, raising=False)
    database._migrate_workflow_plan_approval()
    database._migrate_workflow_plan_request()

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"workflow": {"require_approval": True}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings_file)
    monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)
    monkeypatch.setattr(status_monitor_module.status_monitor, "_last_status", {})
    # A tmux-shaped backend, so no test builds a real one. The Herdr tests swap it.
    from cli_agent_orchestrator.backends import registry
    from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend

    monkeypatch.setattr(registry, "_backend", object.__new__(TmuxBackend))
    return SimpleNamespace(path=path)


@pytest.fixture
def script(monkeypatch):
    """A script workflow whose freeze yields one fixed, unapproved plan."""
    spec = ScriptSpec(
        name="needs-you-spec",
        path="/tmp/needs-you-spec.py",
        source="def main():\n    pass\n",
        content_hash="sha256:abc",
    )
    monkeypatch.setattr(workflow_spec_service, "get_workflow", lambda name, **_k: spec)
    manifest = execution_manifest.serialise(
        execution_manifest.build(
            plan_id=PLAN, source_hash="sha256:abc", inputs={}, repo_baseline={}
        )
    )
    monkeypatch.setattr(
        manifest_freeze, "freeze_manifest", lambda **_k: manifest_freeze.FrozenManifest(manifest)
    )
    return spec


def _requests(path):
    with closing_transaction(sqlite3.connect(str(path))) as conn:
        return conn.execute(
            "SELECT plan_id, workflow_name FROM workflow_plan_request ORDER BY plan_id"
        ).fetchall()


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------


def test_an_empty_list_is_an_empty_items_array(client, env):
    response = client.get("/needs-you")

    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_the_route_lists_a_waiting_terminal_and_an_open_plan_oldest_first(client, env):
    database.create_terminal("abcd1234", "session-1", "window-1", "kiro_cli")
    status_monitor_module.status_monitor._last_status["abcd1234"] = (
        TerminalStatus.WAITING_USER_ANSWER
    )
    database.record_launch_status_event(
        "abcd1234",
        WAITING,
        observed_at=datetime(2026, 10, 1, 12, 5, tzinfo=timezone.utc),
    )
    with closing_transaction(sqlite3.connect(str(env.path))) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)",
            (PLAN, "deploy", "2026-10-01T12:00:00+00:00", "2026-10-01T12:30:00+00:00"),
        )

    response = client.get("/needs-you")

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "kind": "plan_approval",
                "id": PLAN,
                "waiting_since": "2026-10-01T12:00:00+00:00",
                "workflow_name": "deploy",
                "last_requested_at": "2026-10-01T12:30:00+00:00",
            },
            {
                "kind": "worker_question",
                "id": "abcd1234",
                "waiting_since": "2026-10-01T12:05:00+00:00",
            },
        ]
    }


def test_the_route_is_read_only(client, env):
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)("/needs-you").status_code == 405


def test_a_store_fault_is_a_503_not_a_partial_list(client, env, monkeypatch):
    from cli_agent_orchestrator.services import plan_requests

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(plan_requests, "list_open", broken)

    response = client.get("/needs-you")

    assert response.status_code == 503
    assert "locked" not in response.text


@pytest.mark.parametrize("failing", ["list_all_terminals", "get_waiting_since"])
def test_a_fault_in_the_terminal_half_is_a_503_not_a_partial_list(
    client, env, monkeypatch, failing
):
    from sqlalchemy.exc import OperationalError

    with closing_transaction(sqlite3.connect(str(env.path))) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_request VALUES (?, ?, ?, ?)",
            (PLAN, "deploy", "2026-10-01T12:00:00+00:00", "2026-10-01T12:00:00+00:00"),
        )
    database.create_terminal("abcd1234", "session-1", "window-1", "kiro_cli")
    status_monitor_module.status_monitor._last_status["abcd1234"] = (
        TerminalStatus.WAITING_USER_ANSWER
    )

    def broken(*_args, **_kwargs):
        raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setattr(database, failing, broken)

    response = client.get("/needs-you")

    assert response.status_code == 503
    assert "locked" not in response.text
    assert PLAN not in response.text, "no half of the list is returned"


@pytest.mark.parametrize("backend", ["herdr", "herdr-app"])
def test_a_blocked_herdr_terminal_is_listed_by_the_route(client, env, monkeypatch, backend):
    from cli_agent_orchestrator.backends import registry
    from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

    cls = {"herdr": HerdrBackend, "herdr-app": HerdrAppBackend}[backend]
    monkeypatch.setattr(registry, "_backend", object.__new__(cls))
    database.create_terminal("abcd1234", "session-1", "window-1", "kiro_cli")
    database.record_launch_status_event(
        "abcd1234", WAITING, observed_at=datetime(2026, 10, 1, 12, 5, tzinfo=timezone.utc)
    )

    response = client.get("/needs-you")

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "kind": "worker_question",
                "id": "abcd1234",
                "waiting_since": "2026-10-01T12:05:00+00:00",
            }
        ]
    }


def test_a_fault_reading_herdr_status_rows_is_a_503_not_a_short_list(client, env, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from cli_agent_orchestrator.backends import registry
    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

    monkeypatch.setattr(registry, "_backend", object.__new__(HerdrBackend))
    database.create_terminal("abcd1234", "session-1", "window-1", "kiro_cli")

    def broken(*_args, **_kwargs):
        raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    monkeypatch.setattr(database, "get_latest_status", broken)

    response = client.get("/needs-you")

    assert response.status_code == 503
    assert "locked" not in response.text


# ---------------------------------------------------------------------------
# The three gate call sites record the refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_a_refused_start_is_listed_until_the_plan_is_approved(client, env, script, endpoint):
    response = client.post(endpoint, json={"name_or_path": "needs-you-spec", "run_id": "refused-1"})

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["plan_id"] == PLAN
    assert workflow_journal.get_run("refused-1") is None, "a refused start still writes no run row"
    assert _requests(env.path) == [(PLAN, "needs-you-spec")]
    listed = client.get("/needs-you").json()["items"]
    assert [(item["kind"], item["id"], item["workflow_name"]) for item in listed] == [
        ("plan_approval", PLAN, "needs-you-spec")
    ]

    approval_store.grant(PLAN, "me")

    assert client.get("/needs-you").json() == {"items": []}
    assert _requests(env.path) == [(PLAN, "needs-you-spec")], "approving deletes nothing"


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_a_failed_write_gives_the_same_403_body(client, env, script, monkeypatch, endpoint):
    from cli_agent_orchestrator.services import plan_requests

    first = client.post(endpoint, json={"name_or_path": "needs-you-spec", "run_id": "refused-a"})

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(plan_requests, "record_refusal", broken)
    second = client.post(endpoint, json={"name_or_path": "needs-you-spec", "run_id": "refused-b"})

    assert first.status_code == second.status_code == 403
    assert second.json() == first.json()
    assert workflow_journal.get_run("refused-b") is None


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_an_unreadable_identity_is_a_503_and_adds_nothing(
    client, env, script, monkeypatch, endpoint
):
    monkeypatch.setattr(
        manifest_freeze, "freeze_manifest", lambda **_k: manifest_freeze.FrozenManifest(None)
    )

    response = client.post(endpoint, json={"name_or_path": "needs-you-spec", "run_id": "no-id"})

    assert response.status_code == 503, response.text
    assert _requests(env.path) == []


@pytest.mark.parametrize("endpoint", ["/workflows/runs", "/workflows/runs:submit"])
def test_an_unreadable_approval_store_is_a_503_and_adds_nothing(
    client, env, script, monkeypatch, endpoint
):
    def unreadable():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(approval_store, "_connect", unreadable)

    response = client.post(endpoint, json={"name_or_path": "needs-you-spec", "run_id": "no-store"})

    assert response.status_code == 503, response.text
    assert _requests(env.path) == []


def test_the_three_call_sites_share_one_wrapper():
    """A fix that lands on one arm is this shape's classic defect, so count them in source."""
    import ast
    import inspect

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import script_runner

    def calls(module, name):
        return [
            node
            for node in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == name
        ]

    assert len(calls(api_main, "ensure_plan_approved_recorded")) == 1
    assert len(calls(script_runner, "ensure_plan_approved_recorded")) == 2
    assert calls(api_main, "ensure_plan_approved") == []
    assert calls(script_runner, "ensure_plan_approved") == []
