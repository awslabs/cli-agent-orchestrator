"""Launch facts read through the detail route, with real SQLite and fake account data."""

from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.terminal import LaunchOwner, LaunchSnapshot
from cli_agent_orchestrator.security import auth
from cli_agent_orchestrator.services import launch_identity, session_service


def _create(terminal, launch, *, name=None, edge=None, tools=None, session=None):
    owner = LaunchOwner(uid=17, name=name) if name else None
    db.create_terminal(
        terminal,
        "cao-review",
        terminal,
        "codex",
        agent_profile=terminal,
        launch=db.LaunchInput(
            launch_uid=launch,
            provider_session_id=session,
            spawn_edge=edge,
            identity_at_launch=LaunchSnapshot(
                owner=owner,
                host="fixture-host",
                configured_tools=tools,
                delegation_ceiling=[],
                provider_rule="advisory",
            ),
        ),
    )


def test_details_only_and_confirmation_time(client, isolated_memory_db, monkeypatch, mocker):
    _create("aaaa0001", "launch-1", name="example-owner", tools=["file_read"])
    monkeypatch.setattr(
        db, "_utcnow", lambda: datetime(2026, 12, 31, 10, 15, 42, 351351, tzinfo=timezone.utc)
    )
    db.confirm_launch_started("launch-1")
    monkeypatch.setattr(db, "_utcnow", lambda: datetime(2026, 12, 31, 11, 0, tzinfo=timezone.utc))
    db.confirm_launch_started("launch-1")  # Retry must keep the original confirmation.
    response = client.get("/terminals/aaaa0001")
    assert response.status_code == 200
    identity = response.json()["identity"]
    assert identity["owner"] == {"name": "example-owner"}
    snapshot, _, _ = db.read_launch_identity("aaaa0001", "launch-1")
    assert snapshot.owner.uid == 17
    assert set(identity) == {
        "not_recorded",
        "owner",
        "parent",
        "parent_launch_uid",
        "parent_launch_name",
        "host",
        "backend",
        "configured_tools",
        "delegation_ceiling",
        "provider_rule",
        "execution_state",
        "last_confirmed_state",
        "last_confirmed_at",
        "cao_enforcement",
    }
    assert identity["configured_tools"] == ["file_read"]
    assert identity["delegation_ceiling"] == []
    assert identity["execution_state"] == "unknown"
    assert identity["cao_enforcement"] == "off"
    assert identity["last_confirmed_at"] == "2026-12-31T10:15:42Z"
    assert identity["last_confirmed_state"] == "started"
    assert identity["provider_rule"] == "advisory"

    mocker.patch.object(
        session_service, "get_backend"
    ).return_value.session_exists_strict.return_value = False
    listed = client.get("/sessions/cao-review/terminals")
    assert listed.status_code == 200
    assert "identity" not in listed.json()[0]
    lineage = client.get("/terminals/aaaa0001/lineage")
    assert lineage.status_code == 200
    assert "example-owner" not in lineage.text
    assert "identity_at_launch" not in db.get_launch_record("aaaa0001")
    changed = client.patch("/terminals/aaaa0001/description", json={"description": "Review"})
    assert changed.status_code == 200
    assert "identity" not in changed.json()
    assert "example-owner" not in changed.text


def test_unreadable_snapshot_does_not_change_the_detail_status(client, isolated_memory_db):
    _create("aaaa0001", "launch-1", name="example-owner")
    old_status = client.get("/terminals/aaaa0001").json()["status"]
    with db.SessionLocal.begin() as session:
        session.connection().exec_driver_sql(
            "UPDATE launch_records SET start_confirmed_at = 'bad date', identity_at_launch = 'bad JSON'"
        )
    response = client.get("/terminals/aaaa0001")
    assert response.status_code == 200
    assert response.json()["status"] == old_status
    assert response.json()["identity"]["owner"] == "unknown"


NEVER_RECORDED = {
    "not_recorded": [
        "owner",
        "parent",
        "parent_launch_uid",
        "parent_launch_name",
        "host",
        "backend",
        "configured_tools",
        "delegation_ceiling",
        "provider_rule",
        "last_confirmed_state",
        "last_confirmed_at",
    ],
    "owner": "unknown",
    "parent": "unknown",
    "parent_launch_uid": "unknown",
    "parent_launch_name": "unknown",
    "host": "unknown",
    "backend": "unknown",
    "configured_tools": "unknown",
    "delegation_ceiling": "unknown",
    "provider_rule": "unknown",
    "execution_state": "unknown",
    "last_confirmed_state": "unknown",
    "last_confirmed_at": "unknown",
    "cao_enforcement": "off",
}


@pytest.mark.parametrize("launch", ["none_given", "no_snapshot", "empty_snapshot", "gone", "error"])
def test_a_fact_without_a_record_says_unknown_and_never_null(
    client, isolated_memory_db, monkeypatch, launch
):
    snapshot = {"empty_snapshot": LaunchSnapshot()}.get(launch)
    db.create_terminal(
        "aaaa0001",
        "cao-review",
        "w",
        "codex",
        launch=(
            None
            if launch == "none_given"
            else db.LaunchInput(launch_uid="launch-1", identity_at_launch=snapshot)
        ),
    )
    if launch == "gone":
        with db.SessionLocal.begin() as session:
            session.query(db.LaunchRecordModel).delete()
    if launch == "error":

        def unreadable(*_args):
            raise ValueError("fixture")

        monkeypatch.setattr(launch_identity, "read_launch_identity", unreadable)
    assert client.get("/terminals/aaaa0001").json()["identity"] == NEVER_RECORDED


@pytest.mark.parametrize("parent", ["none", "flow", "workflow_run"])
def test_no_parent_launch_says_none_and_an_empty_list_stays_empty(
    client, isolated_memory_db, parent
):
    """ "none" and [] are answers; "unknown" is the lack of one."""
    db.create_terminal(
        "aaaa0001",
        "cao-review",
        "w",
        "codex",
        launch=db.LaunchInput(
            launch_uid="launch-1",
            identity_at_launch=LaunchSnapshot(parent=parent, configured_tools=[]),
        ),
    )
    identity = client.get("/terminals/aaaa0001").json()["identity"]
    assert identity == {
        **NEVER_RECORDED,
        "parent": parent,
        "parent_launch_uid": "none",
        "parent_launch_name": "none",
        "configured_tools": [],
        "not_recorded": [
            "owner",
            "host",
            "backend",
            "delegation_ceiling",
            "provider_rule",
            "last_confirmed_state",
            "last_confirmed_at",
        ],
    }


def test_a_parent_launch_without_a_name_says_that_the_name_is_unknown(client, isolated_memory_db):
    db.create_terminal(
        "aaaa0001", "cao-review", "w", "codex", launch=db.LaunchInput(launch_uid="parent-uuid")
    )
    parent_id = db.get_launch_record("aaaa0001")["id"]
    edge = db.SpawnEdgeInput(
        "assign", "caller", "aaaa0001", parent_id, None, None, "trace", "span", None
    )
    _create("bbbb0002", "child", edge=edge)
    identity = client.get("/terminals/bbbb0002").json()["identity"]
    assert (identity["parent"], identity["parent_launch_uid"]) == ("launch", "parent-uuid")
    assert identity["parent_launch_name"] == identity["owner"] == "unknown"
    assert {"parent_launch_name", "owner"} < set(identity["not_recorded"])
    assert "parent_launch_uid" not in identity["not_recorded"]


def test_a_parent_profile_called_unknown_is_a_recorded_name(client, isolated_memory_db):
    def launch(uid, edge=None):
        return db.LaunchInput(
            launch_uid=uid,
            spawn_edge=edge,
            identity_at_launch=LaunchSnapshot(
                owner=LaunchOwner(uid=17, name="unknown"),
                host="unknown",
                backend="tmux",
                configured_tools=[],
                delegation_ceiling=[],
                provider_rule="advisory",
            ),
        )

    db.create_terminal(
        "aaaa0001", "cao-review", "p", "codex", agent_profile="unknown", launch=launch("parent")
    )
    parent_id = db.get_launch_record("aaaa0001")["id"]
    edge = db.SpawnEdgeInput(
        "assign", "caller", "aaaa0001", parent_id, None, None, "trace", "span", None
    )
    db.create_terminal("bbbb0002", "cao-review", "c", "codex", launch=launch("child", edge))
    db.confirm_launch_started("child")
    identity = client.get("/terminals/bbbb0002").json()["identity"]
    assert identity["parent_launch_name"] == identity["host"] == "unknown"
    assert identity["owner"] == {"name": "unknown"}
    assert identity["not_recorded"] == []


def test_a_start_failure_without_a_time_lists_only_the_time(client, isolated_memory_db):
    _create("aaaa0001", "launch-1")
    assert db.update_terminal_deferred_init_failure("aaaa0001", {"kind": "provider_init_error"})
    identity = client.get("/terminals/aaaa0001").json()["identity"]
    assert identity["last_confirmed_state"] == "launch_failed"
    assert identity["last_confirmed_at"] == "unknown"
    assert "last_confirmed_at" in identity["not_recorded"]
    assert "last_confirmed_state" not in identity["not_recorded"]


def test_details_reject_callers_without_terminal_scope(client, isolated_memory_db, monkeypatch):
    _create("aaaa0001", "launch-1", name="example-owner")
    monkeypatch.setattr(auth, "is_auth_enabled", lambda: True)
    monkeypatch.setitem(app.dependency_overrides, auth.get_current_scopes, lambda: [])
    assert client.get("/terminals/aaaa0001").status_code == 403
    monkeypatch.setitem(
        app.dependency_overrides, auth.get_current_scopes, lambda: [auth.SCOPE_READ]
    )
    assert client.get("/terminals/aaaa0001").json()["identity"]["owner"]["name"] == "example-owner"


def test_child_keeps_exact_parent_after_exit_and_reuse(client, isolated_memory_db):
    _create("aaaa0001", "parent-original", name="first-owner")
    parent_id = db.get_launch_record("aaaa0001")["id"]
    edge = db.SpawnEdgeInput(
        "assign", "caller", "aaaa0001", parent_id, None, None, "trace", "span", None
    )
    _create("bbbb0002", "child", edge=edge, tools=[])
    assert db.delete_terminal("aaaa0001", end_reason="deleted")
    _create("aaaa0001", "parent-reused", name="second-owner")
    _create("cccc0003", "late-child", edge=edge)

    facts = client.get("/terminals/bbbb0002").json()["identity"]
    assert facts["parent"] == "launch"
    assert facts["parent_launch_uid"] == "parent-original"
    assert facts["parent_launch_name"] == "aaaa0001"
    assert facts["owner"]["name"] == "first-owner"
    assert facts["configured_tools"] == []
    late = client.get("/terminals/cccc0003").json()["identity"]
    assert late["parent_launch_uid"] == "parent-original"
    assert late["owner"]["name"] == "first-owner"
    assert client.get("/terminals/aaaa0001").json()["identity"]["owner"]["name"] == "second-owner"


def test_restart_resume_and_unrecorded_process_are_unknown(client, isolated_memory_db):
    _create("aaaa0001", "before", name="first-owner", session="provider-shared")
    assert db.delete_terminal("aaaa0001", end_reason="deleted")
    _create("aaaa0001", "after", name="second-owner", tools=["*"], session="provider-shared")
    row = db.get_terminal_metadata("aaaa0001")
    row.update(status="idle", deferred_init_failure={"kind": "interrupted_init"})
    identity = launch_identity.terminal_launch_identity(row)
    assert identity.last_confirmed_state == identity.execution_state == "unknown"
    assert identity.last_confirmed_at == "unknown"
    assert identity.owner.name == "second-owner"
    assert identity.configured_tools == ["*"]

    # A pane/program without a registered launch, including a hand-started helper,
    # has no account or confirmation to show.
    assert db.delete_terminal("aaaa0001", end_reason="deleted")
    db.create_terminal("aaaa0001", "cao-review", "plain-shell", "codex")
    legacy = client.get("/terminals/aaaa0001").json()["identity"]
    assert legacy == NEVER_RECORDED
    assert len(db.get_launch_records_by_ids([1, 2, 3])) == 2


@pytest.mark.parametrize(
    ("end_reason", "failure"),
    [("deleted", None), ("launch_failed", {"kind": "interrupted_init"})],
)
def test_ending_or_interrupted_start_does_not_make_a_startup_failure(
    client, isolated_memory_db, end_reason, failure
):
    _create("aaaa0001", "launch-1")
    db.finalize_launch_records(["aaaa0001"], end_reason, {"aaaa0001": "launch-1"})
    assert db.update_terminal_deferred_init_failure("aaaa0001", failure)
    response = client.get("/terminals/aaaa0001")
    assert response.status_code == 200
    assert response.json()["identity"]["last_confirmed_state"] == "unknown"
    assert response.json()["identity"]["last_confirmed_at"] == "unknown"


def test_failed_insert_does_not_show_owner_in_database_error(isolated_memory_db, caplog):
    _create("aaaa0001", "same")
    with pytest.raises(IntegrityError) as error:
        _create("aaaa0002", "same", name="secret-fixture-owner")
    assert "secret-fixture-owner" not in str(error.value)
    assert caplog.messages == ["Some identity details could not be recorded for launch same."]
    assert db.get_terminal_metadata("aaaa0002") is None


@pytest.mark.parametrize(
    ("provider", "rule"),
    [
        ("codex", "advisory"),
        ("kiro_cli", "installed"),
        ("opencode_cli", "installed"),
        ("claude_code", "native"),
        ("cursor_cli", "off"),
        ("codex", "unknown"),
        ("hermes", "provider_profile"),
    ],
)
def test_provider_rule_source_distinguishes_settings_from_runtime(provider, rule):
    facts, failed = launch_identity.capture_launch_identity(
        None, provider, None if rule == "unknown" else ["file_read"], [], False
    )
    assert facts.provider_rule == rule
    assert not failed
    assert facts.owner is None


@pytest.mark.parametrize(
    ("provider", "rule"),
    [("kiro_cli", "installed"), ("opencode_cli", "installed"), ("hermes", "provider_profile")],
)
def test_wildcard_keeps_the_provider_policy_source(provider, rule):
    facts, failed = launch_identity.capture_launch_identity(None, provider, ["*"], ["*"], False)
    assert facts.configured_tools == ["*"]
    assert facts.provider_rule == rule
    assert not failed
