"""A late write into another session cannot change the helper's environment."""

import os
import threading
from test.providers.kiro_helper_support import operator_home  # noqa: F401
from test.services.test_ephemeral_service import create_store  # noqa: F401
from test.services.test_kiro_helper_launch import kiro, launch  # noqa: F401

import pytest

from cli_agent_orchestrator.services import session_env

pytestmark = pytest.mark.skipif(
    "PYTEST_XDIST_WORKER" in os.environ, reason="ordered tests require one process"
)

release = threading.Event()
writer = None


@pytest.mark.xdist_group("kiro-helper-session-isolation")
def test_01_start_a_late_writer():
    global writer
    release.clear()

    def write_late():
        if release.wait(10):
            session_env.set_session_env("cao-session", {"KIRO_HOME": "late"})

    writer = threading.Thread(
        target=write_late,
        daemon=True,
    )
    writer.start()


@pytest.mark.xdist_group("kiro-helper-session-isolation")
@pytest.mark.asyncio
async def test_02_late_writer_does_not_touch_helper_session(kiro):
    assert writer is not None
    await launch(kiro)
    release.set()
    writer.join(5)
    assert not writer.is_alive()
    helper_session = kiro.backend.create_window.call_args.args[0]
    helper_env = session_env.get_session_env(helper_session)
    assert "KIRO_HOME" not in helper_env, helper_env
