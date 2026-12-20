"""A new session does not keep its first terminal's CAO_TERMINAL_ID as session env.

tmux's ``new-session -e`` makes the first window's env session state, so a window
a person opens later in the session would otherwise start with the first
terminal's id and every CLI there (``cao launch`` above all) would act as it.
"""

from test.services.test_create_terminal_labels import launch  # noqa: F401  (fixture)

import pytest

from cli_agent_orchestrator.backends.base import TerminalBackendError
from cli_agent_orchestrator.services.terminal_service import create_terminal

pytestmark = pytest.mark.usefixtures("isolated_memory_db", "kiro_agent_store_not_under_test")


@pytest.mark.asyncio
async def test_a_new_session_restores_the_terminal_id_in_its_environment(launch):  # noqa: F811
    await create_terminal("kiro_cli", "developer", new_session=True)
    launch.backend.restore_session_env.assert_any_call("cao-session", "CAO_TERMINAL_ID", "test1234")


@pytest.mark.asyncio
async def test_a_window_in_an_existing_session_leaves_its_environment(launch):  # noqa: F811
    launch.backend.session_exists.return_value = True
    await create_terminal("kiro_cli", "developer", session_name="cao-session")
    launch.backend.restore_session_env.assert_not_called()


@pytest.mark.asyncio
async def test_a_session_that_keeps_the_id_is_torn_down(launch):  # noqa: F811
    launch.backend.restore_session_env.side_effect = TerminalBackendError("still set")
    with pytest.raises(TerminalBackendError):
        await create_terminal("kiro_cli", "developer", new_session=True)
    launch.backend.kill_session.assert_called_once_with("cao-session")
