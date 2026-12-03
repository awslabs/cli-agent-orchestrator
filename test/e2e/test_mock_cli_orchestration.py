"""Keyless orchestration through a real cao-server, tmux, and mock_cli."""

import os
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing
from pathlib import Path

import pytest
import requests

pytestmark = [pytest.mark.e2e, pytest.mark.must_run("e2e-mock")]
REPO_ROOT = Path(__file__).resolve().parents[2]


def _post(url, **kwargs):
    response = requests.post(url, timeout=45, **kwargs)
    assert response.ok, response.text
    return response.json()


def _wait_for(predicate, timeout=35, name="mock_cli orchestration"):
    deadline = time.monotonic() + timeout
    last_response = None
    while True:
        settled, last_response = predicate()
        if settled:
            return last_response
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    pytest.fail(f"{name} did not settle before the deadline (last response: {last_response!r})")


def test_handoff_worker_round_trip(cao_server, tmp_path):
    """The actual run-step endpoint spawns, drives, and extracts a worker reply."""
    message = f"handoff-{uuid.uuid4().hex}"
    session = f"mock-handoff-{uuid.uuid4().hex[:12]}"
    base = cao_server.url
    created = _post(
        f"{base}/sessions",
        params={"provider": "mock_cli", "agent_profile": "developer", "session_name": session},
    )
    supervisor = created["id"]
    session = created["session_name"]
    settings = cao_server.home_dir / ".aws" / "cli-agent-orchestrator" / "settings.json"
    original_settings = settings.read_bytes() if settings.exists() else None
    with closing(sqlite3.connect(cao_server.db_path)) as database:
        before = database.execute(
            "SELECT COUNT(*) FROM decision_records WHERE kind = ? AND provider = ?",
            ("handoff", "mock_cli"),
        ).fetchone()
    settings.write_text('{"decisions":{"points":{"model.route":{"state":"shadow"}}}}')
    try:
        response = _post(
            f"{base}/terminals/run-step",
            json={
                "provider": "mock_cli",
                "agent": "developer",
                "prompt": message,
                "delegation_message": message,
                "orchestration_type": "handoff",
                "caller_id": supervisor,
                "working_directory": str(tmp_path),
                "timeout": 30,
            },
        )
        assert response["status"].lower() == "completed"
        assert message in response["last_message"]
        assert response["torn_down"] is True
        with closing(sqlite3.connect(cao_server.db_path)) as database:
            decisions = database.execute(
                "SELECT COUNT(*) FROM decision_records WHERE kind = ? AND provider = ?",
                ("handoff", "mock_cli"),
            ).fetchone()
        assert before is not None and decisions is not None and decisions[0] > before[0]
    finally:
        if original_settings is None:
            settings.unlink()
        else:
            settings.write_bytes(original_settings)
        requests.delete(f"{base}/sessions/{session}", timeout=45)


def test_assign_and_send_message_in_shared_session(cao_server):
    """A second worker receives and processes a supervisor's inbox message."""
    session = f"mock-e2e-{uuid.uuid4().hex[:12]}"
    base = cao_server.url
    try:
        created = _post(
            f"{base}/sessions",
            params={"provider": "mock_cli", "agent_profile": "developer", "session_name": session},
        )
        supervisor = created["id"]
        session = created["session_name"]
        assign_message = f"assign-{uuid.uuid4().hex}"
        worker = _post(
            f"{base}/sessions/{session}/terminals",
            params={
                "provider": "mock_cli",
                "agent_profile": "developer",
                "caller_id": supervisor,
                "defer_init": "true",
            },
            json={
                "initial_message": assign_message,
                "initial_message_orchestration_type": "assign",
            },
        )["id"]

        def assigned_status():
            response = requests.get(f"{base}/terminals/{worker}", timeout=5)
            response.raise_for_status()
            terminal = response.json()
            return terminal["status"].lower() == "completed", terminal

        assert _wait_for(assigned_status, name="assigned worker completion")

        def assigned_output():
            response = requests.get(
                f"{base}/terminals/{worker}/output", params={"mode": "last"}, timeout=5
            )
            response.raise_for_status()
            output = response.json()["output"]
            return assign_message in output and not output.startswith("[NO RESPONSE"), output

        assert _wait_for(assigned_output, name="assigned output")
        message = f"inbox-{uuid.uuid4().hex}"
        sent = _post(
            f"{base}/terminals/{worker}/inbox/messages",
            params={"sender_id": supervisor, "message": message},
        )
        assert sent["success"] is True
        assert sent["delivery"] in ("delivered", "queued", "in_progress")
        assert sent["sender_id"] == supervisor
        assert sent["receiver_id"] == worker

        def delivered():
            response = requests.get(f"{base}/terminals/{worker}/inbox/messages", timeout=5)
            response.raise_for_status()
            deliveries = response.json()
            return (
                any(
                    item["id"] == sent["message_id"] and item["status"] == "delivered"
                    for item in deliveries
                ),
                deliveries,
            )

        assert _wait_for(delivered, name="inbox delivery")

        def inbox_processed():
            response = requests.get(
                f"{base}/terminals/{worker}/output", params={"mode": "last"}, timeout=5
            )
            response.raise_for_status()
            output = response.json()["output"]
            return message in output, output

        assert _wait_for(inbox_processed, name="inbox processing")

        reply = f"reply-{uuid.uuid4().hex}"
        sent_reply = _post(
            f"{base}/terminals/{supervisor}/inbox/messages",
            params={"sender_id": worker, "message": reply},
        )
        assert sent_reply["success"] is True
        assert sent_reply["delivery"] in ("delivered", "queued", "in_progress")
        assert sent_reply["sender_id"] == worker
        assert sent_reply["receiver_id"] == supervisor

        def supervisor_received():
            response = requests.get(
                f"{base}/terminals/{supervisor}/output", params={"mode": "full"}, timeout=5
            )
            response.raise_for_status()
            output = response.json()["output"]
            return reply in output, output

        assert _wait_for(supervisor_received, name="supervisor reply")
    finally:
        requests.delete(f"{base}/sessions/{session}", timeout=45)


def test_headless_runner_with_mock_cli(cao_server):
    """The shipped headless shell runner reaches the mock worker's completion."""
    profile = cao_server.home_dir / ".aws" / "cli-agent-orchestrator" / "agent-store"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "ci_developer.md").write_text(
        "---\nname: ci_developer\nprovider: mock_cli\nrole: developer\n---\n"
        "Respond to the task.\n"
    )
    environment = os.environ.copy()
    environment.update(
        HOME=str(cao_server.home_dir),
        CAO_HOME_DIR=str(profile.parent),
        CAO_API_PORT=str(cao_server.port),
        CAO_CI_TIMEOUT="30",
        CAO_CI_POLL_INTERVAL="1",
    )
    result = subprocess.run(
        [str(REPO_ROOT / "examples/headless-ci/run.sh"), "mock headless runner"],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=65,
    )
    assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    assert "completed" in (result.stdout + result.stderr).lower()
    assert "mock headless runner" in result.stdout
