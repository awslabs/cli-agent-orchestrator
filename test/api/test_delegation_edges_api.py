"""API wiring for delegation edges.

Terminal IDs are 8 lowercase hex characters (TerminalId), so the fixtures use
hex IDs rather than short names.
"""

from unittest.mock import AsyncMock, MagicMock, patch

from cli_agent_orchestrator.models.delegation import EdgeSource
from cli_agent_orchestrator.models.terminal import Terminal

MAIN = "cli_agent_orchestrator.api.main"
CALLER = "a1b2c3d4"
WORKER = "aa11bb22"
RECEIVER = "bb22cc33"


def _terminal() -> Terminal:
    return Terminal(id=WORKER, name="developer", provider="claude_code", session_name="cao-s")


def test_create_terminal_with_expect_callback_opens_edge(client):
    terminal = _terminal()
    with (
        patch(f"{MAIN}.terminal_service.create_terminal", new=AsyncMock(return_value=terminal)),
        patch(f"{MAIN}.create_delegation_edge") as create_edge,
        patch(f"{MAIN}.find_any_edge", return_value=None),
    ):
        client.post(
            "/sessions/cao-s/terminals",
            params={
                "agent_profile": "developer",
                "provider": "claude_code",
                "caller_id": CALLER,
                "expect_callback": "true",
            },
        )
    create_edge.assert_called_once_with(CALLER, WORKER, EdgeSource.ASSIGN, once=True)


def test_create_terminal_default_opens_no_edge(client):
    terminal = _terminal()
    with (
        patch(f"{MAIN}.terminal_service.create_terminal", new=AsyncMock(return_value=terminal)),
        patch(f"{MAIN}.create_delegation_edge") as create_edge,
        patch(f"{MAIN}.find_any_edge", return_value=None),
    ):
        client.post(
            "/sessions/cao-s/terminals",
            params={"agent_profile": "developer", "provider": "claude_code", "caller_id": CALLER},
        )
    create_edge.assert_not_called()


def test_create_terminal_replay_does_not_duplicate_edge(client):
    terminal = _terminal()
    with (
        patch(f"{MAIN}.terminal_service.create_terminal", new=AsyncMock(return_value=terminal)),
        patch(f"{MAIN}.create_delegation_edge") as create_edge,
        patch(f"{MAIN}.find_any_edge", return_value=MagicMock()),
    ):
        client.post(
            "/sessions/cao-s/terminals",
            params={
                "agent_profile": "developer",
                "provider": "claude_code",
                "caller_id": CALLER,
                "expect_callback": "true",
            },
        )
    create_edge.assert_not_called()


def test_inbox_post_applies_edge_rules(client):
    msg = MagicMock(id=42, sender_id=CALLER, receiver_id=RECEIVER)
    msg.created_at.isoformat.return_value = "2026-11-06T00:00:00"
    with (
        patch(f"{MAIN}.create_inbox_message", return_value=msg),
        patch(f"{MAIN}.inbox_service"),
        patch(f"{MAIN}.delegation_callback_service.on_send_message") as rules,
    ):
        client.post(
            f"/terminals/{RECEIVER}/inbox/messages",
            params={"sender_id": CALLER, "message": "next step", "expect_reply": "true"},
        )
    rules.assert_called_once_with(
        sender_id=CALLER, receiver_id=RECEIVER, message_id=42, expect_reply=True
    )


def test_create_terminal_replay_after_interrupted_init_closes_wait_and_notifies_once(
    tmp_path, monkeypatch
):
    import asyncio

    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api.main import app
    from cli_agent_orchestrator.clients import database as db
    from cli_agent_orchestrator.models.inbox import OrchestrationType
    from cli_agent_orchestrator.plugins import PluginRegistry
    from cli_agent_orchestrator.services import delegation_callback_service as svc
    from cli_agent_orchestrator.services import terminal_service as ts

    db_path = tmp_path / "cao.db"
    monkeypatch.setattr(db, "DATABASE_URL", f"sqlite:///{db_path}")
    engine = db.create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(
        db, "SessionLocal", db.sessionmaker(autocommit=False, autoflush=False, bind=engine)
    )
    db.init_db()

    caller, worker = "a1" * 4, "b2" * 4
    key, task = "retry-key", "do the task"
    fingerprint = ts._request_fingerprint(
        provider="claude_code",
        agent_profile="developer",
        session_name="cao-s",
        working_directory=None,
        caller_id=caller,
        model=None,
        use_worktree=False,
        engine=None,
        allowed_tools=None,
        env_vars=None,
        resume_session_id=None,
        initial_message=task,
        initial_message_orchestration_type=OrchestrationType.ASSIGN,
    )
    db.create_terminal(caller, "cao-s", "caller", "claude_code", agent_profile="developer")
    db.create_terminal(
        worker,
        "cao-s",
        "worker",
        "claude_code",
        agent_profile="developer",
        caller_id=caller,
        initial_delivery={"state": "pending"},
        request_fingerprint=fingerprint,
        idempotency_key=ts._scoped_idempotency_key(key, fingerprint),
    )

    asyncio.run(ts.recover_interrupted_initial_deliveries())

    app.state.plugin_registry = PluginRegistry()
    test_client = TestClient(app, base_url="http://localhost")
    params = {
        "agent_profile": "developer",
        "provider": "claude_code",
        "caller_id": caller,
        "defer_init": "true",
        "expect_callback": "true",
        "idempotency_key": key,
    }
    payload = {"initial_message": task, "initial_message_orchestration_type": "assign"}

    with patch.object(svc, "_deliver") as deliver:
        resp1 = test_client.post("/sessions/cao-s/terminals", params=params, json=payload)
        assert resp1.status_code == 201
        assert resp1.json()["id"] == worker
        assert db.list_open_edges_into(worker) == []
        edge = db.find_any_edge(caller, worker)
        assert edge is not None and edge.state.value == "worker_ended"
        notices = [
            m
            for m in db.get_inbox_messages(caller, limit=10)
            if m.message.startswith("[CAO delivery failed]")
        ]
        assert len(notices) == 1
        assert notices[0].is_system_notice is True
        deliver.assert_called_once()

        # A second replay finds the closed edge and does not duplicate the notice.
        resp2 = test_client.post("/sessions/cao-s/terminals", params=params, json=payload)
        assert resp2.status_code == 201
        assert resp2.json()["id"] == worker
        assert db.list_open_edges_into(worker) == []
        notices_after = [
            m
            for m in db.get_inbox_messages(caller, limit=10)
            if m.message.startswith("[CAO delivery failed]")
        ]
        assert len(notices_after) == 1
        assert deliver.call_count == 1


def test_create_terminal_replay_metadata_fallback_and_non_interrupted_kind(client):
    """Fallback reads metadata when replay returns initial_delivery=None, and ignores non-interrupted failures."""
    from cli_agent_orchestrator.models.terminal import Terminal

    replayed = Terminal(
        id=RECEIVER,
        name="worker",
        provider="claude_code",
        session_name="cao-s",
        agent_profile="developer",
        initial_delivery=None,
    )

    with (
        patch(f"{MAIN}.terminal_service.create_terminal", return_value=replayed),
        patch(f"{MAIN}.terminal_service.last_create_was_replay", return_value=True),
        patch(f"{MAIN}.find_any_edge", return_value=None),
        patch(f"{MAIN}.create_delegation_edge"),
        patch(
            f"{MAIN}.get_terminal_metadata",
            return_value={"initial_delivery": {"state": "failed", "kind": "interrupted"}},
        ),
        patch(f"{MAIN}.delegation_callback_service.handle_task_never_delivered") as settle,
        patch(f"{MAIN}.delegation_callback_service.refresh_waiting_labels") as refresh,
    ):
        resp = client.post(
            "/sessions/cao-s/terminals",
            params={
                "agent_profile": "developer",
                "provider": "claude_code",
                "caller_id": CALLER,
                "defer_init": "true",
                "expect_callback": "true",
            },
            json={"initial_message": "task", "initial_message_orchestration_type": "assign"},
        )
    assert resp.status_code == 201
    settle.assert_called_once()
    refresh.assert_not_called()

    # Non-interrupted failed state (e.g. waiting_user_answer) must NOT emit the restart notice.
    with (
        patch(f"{MAIN}.terminal_service.create_terminal", return_value=replayed),
        patch(f"{MAIN}.terminal_service.last_create_was_replay", return_value=True),
        patch(f"{MAIN}.find_any_edge", return_value=None),
        patch(f"{MAIN}.create_delegation_edge"),
        patch(
            f"{MAIN}.get_terminal_metadata",
            return_value={"initial_delivery": {"state": "failed", "kind": "waiting_user_answer"}},
        ),
        patch(f"{MAIN}.delegation_callback_service.handle_task_never_delivered") as settle,
        patch(f"{MAIN}.delegation_callback_service.refresh_waiting_labels") as refresh,
    ):
        resp2 = client.post(
            "/sessions/cao-s/terminals",
            params={
                "agent_profile": "developer",
                "provider": "claude_code",
                "caller_id": CALLER,
                "defer_init": "true",
                "expect_callback": "true",
            },
            json={"initial_message": "task", "initial_message_orchestration_type": "assign"},
        )
    assert resp2.status_code == 201
    settle.assert_not_called()
    refresh.assert_called_once_with([CALLER])
