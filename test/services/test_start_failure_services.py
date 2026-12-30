"""``terminal_service`` raises start failures that declare their reason (``utils/start_failure``)."""

from unittest.mock import patch

import pytest

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.terminal_service import (
    _failed_replay_error,
    create_terminal,
)
from cli_agent_orchestrator.utils.start_failure import (
    StartFailure,
    StartReason,
    provider_not_ready_error,
    start_failure_of,
)

_TS = "cli_agent_orchestrator.services.terminal_service"

pytestmark = pytest.mark.usefixtures("kiro_agent_store_not_under_test")


@pytest.mark.asyncio
async def test_a_taken_session_name_is_name_taken(tmp_path):
    with (
        patch(f"{_TS}.db_delete_terminal"),
        patch("cli_agent_orchestrator.backends.registry._backend") as backend,
        patch(f"{_TS}.generate_window_name", return_value="developer-abcd"),
        patch(f"{_TS}.generate_terminal_id", return_value="test1234"),
        patch(f"{_TS}.agent_profiles.load_agent_profile") as load_profile,
    ):
        load_profile.return_value = AgentProfile(name="developer", description="Developer")
        backend.session_exists.return_value = True
        with pytest.raises(ValueError) as raised:
            await create_terminal(
                "kiro_cli",
                "developer",
                session_name="cao-dupe",
                new_session=True,
                working_directory=str(tmp_path),
            )
    assert type(raised.value) is ValueError  # its type and text are unchanged
    assert str(raised.value) == "Session 'cao-dupe' already exists"
    assert start_failure_of(raised.value).reason is StartReason.NAME_TAKEN


@pytest.mark.parametrize("retained", [False, True], ids=["row gone", "row retained"])
def test_a_replay_of_a_failed_create_keeps_the_first_tries_reason(retained):
    cause = provider_not_ready_error(
        "Codex initialization timed out after 60s", provider="codex", follows_init_timeout=True
    )
    with patch.object(
        terminal_service,
        "get_terminal",
        return_value={} if retained else None,
        side_effect=None if retained else ValueError("gone"),
    ):
        replay = _failed_replay_error("t1", "k", cause)
    assert start_failure_of(replay) == StartFailure(
        StartReason.PROVIDER_NOT_READY, provider="codex", init_timeout_follows_setting=True
    )
    assert replay.terminal_id == ("t1" if retained else None)


def test_a_replay_of_a_cause_without_a_reason_is_unknown():
    with patch.object(terminal_service, "get_terminal", side_effect=ValueError("gone")):
        replay = _failed_replay_error("t1", "k", RuntimeError("boom"))
    assert start_failure_of(replay).reason is StartReason.UNKNOWN
