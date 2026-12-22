"""POST /terminals/{id}/inbox/messages/read, and the cursor of the GET beside it (#1904)."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.models.inbox import InboxMessage, MessageStatus
from cli_agent_orchestrator.security import auth

MAIN = "cli_agent_orchestrator.api.main"
READER = "abcdef12"
MESSAGES = f"/terminals/{READER}/inbox/messages"
READ = f"{MESSAGES}/read"
MAX_ID = 2**63 - 1


@pytest.fixture
def mark_read():
    with (
        patch(f"{MAIN}.get_terminal_metadata", return_value={"id": READER}),
        patch(f"{MAIN}.inbox_service.mark_read", return_value=[]) as service,
    ):
        yield service


@pytest.fixture
def as_scope(monkeypatch):
    """Turn authentication on, with a token that holds one scope."""
    monkeypatch.setenv("CAO_AUTH_JWKS_URI", "https://idp.example/jwks")

    def use(scope):
        async def scopes():
            return [scope]

        app.dependency_overrides[auth.get_current_scopes] = scopes

    yield use
    app.dependency_overrides.pop(auth.get_current_scopes, None)


class TestMarkReadRoute:
    def test_marked_ids_are_returned(self, client, mark_read):
        mark_read.return_value = [3, 5]

        response = client.post(READ, json={"ids": [3, 5, 7]})

        assert response.status_code == 200
        assert response.json() == {"marked": [3, 5], "working": True}
        assert mark_read.call_args.args == (READER, [3, 5, 7], app.state.plugin_registry)

    def test_nothing_to_mark_is_still_working(self, client, mark_read):
        assert client.post(READ, json={"ids": [3]}).json() == {"marked": [], "working": True}

    def test_a_receiver_that_is_not_working_is_reported(self, client, mark_read):
        mark_read.return_value = None
        assert client.post(READ, json={"ids": [3]}).json() == {"marked": [], "working": False}

    def test_unknown_terminal(self, client, mark_read):
        with patch(f"{MAIN}.get_terminal_metadata", return_value=None):
            assert client.post(READ, json={"ids": [3]}).status_code == 404
        mark_read.assert_not_called()

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"ids": []},
            {"ids": list(range(1, 102))},
            {"ids": [0]},
            {"ids": [MAX_ID + 1]},
            {"ids": ["text"]},
            {"ids": ["3"]},
            {"ids": [True]},
        ],
        ids=["no-ids", "0-ids", "101-ids", "zero", "2^63", "text", "digits-as-text", "bool"],
    )
    def test_a_bad_body_is_refused(self, client, mark_read, body):
        assert client.post(READ, json=body).status_code == 422
        mark_read.assert_not_called()

    @pytest.mark.parametrize("ids", [list(range(1, 101)), [1], [MAX_ID]])
    def test_the_limits_themselves_pass(self, client, mark_read, ids):
        assert client.post(READ, json={"ids": ids}).status_code == 200
        assert mark_read.call_args.args[1] == ids

    @pytest.mark.parametrize(
        "scope, expected",
        [(auth.SCOPE_READ, 403), (auth.SCOPE_WRITE, 200), (auth.SCOPE_ADMIN, 200)],
    )
    def test_marking_needs_write_or_admin(self, client, mark_read, as_scope, scope, expected):
        as_scope(scope)
        assert client.post(READ, json={"ids": [3]}).status_code == expected
        assert mark_read.called is (expected == 200)


class TestReadCursor:
    def test_after_id_is_passed_on_and_system_notices_are_marked(self, client):
        rows = [
            InboxMessage(
                id=8 + notice,
                sender_id="sender1",
                receiver_id=READER,
                message="text",
                status=MessageStatus.PENDING,
                created_at=datetime(2026, 12, 22, tzinfo=timezone.utc),
                is_system_notice=bool(notice),
            )
            for notice in (0, 1)
        ]
        with patch(f"{MAIN}.get_inbox_messages", return_value=rows) as get:
            response = client.get(MESSAGES, params={"after_id": 7})

        assert get.call_args.kwargs["after_id"] == 7
        assert [(m["id"], m["is_system_notice"]) for m in response.json()] == [
            (8, False),
            (9, True),
        ]

    @pytest.mark.parametrize("after_id", [-1, MAX_ID + 1, "text"])
    def test_a_bad_cursor_is_refused(self, client, after_id):
        with patch(f"{MAIN}.get_inbox_messages", return_value=[]) as get:
            assert client.get(MESSAGES, params={"after_id": after_id}).status_code == 422
        get.assert_not_called()
