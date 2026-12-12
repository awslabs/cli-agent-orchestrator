"""A late write into another session cannot change the helper's environment."""

import threading
from test.providers.kiro_helper_support import operator_home  # noqa: F401
from test.services.test_ephemeral_service import create_store  # noqa: F401
from test.services.test_kiro_helper_launch import kiro, launch  # noqa: F401

import pytest

from cli_agent_orchestrator.services import session_env


@pytest.mark.asyncio
async def test_a_late_writer_cannot_touch_the_helper_session(kiro, request):
    release = threading.Event()

    def write_late():
        if release.wait(10):
            session_env.set_session_env("cao-session", {"KIRO_HOME": "late"})

    writer = threading.Thread(
        target=write_late,
        daemon=True,
    )
    writer.start()
    session_env.set_session_env("cao-helper-session", {"OLD": "earlier-test"})
    try:
        restore = request.getfixturevalue("_restore_forwarded_session_env")
    except pytest.FixtureLookupError:
        restore = lambda: None
    restore()
    await launch(kiro)
    release.set()
    writer.join(5)
    assert not writer.is_alive()
    helper_session = kiro.backend.create_window.call_args.args[0]
    helper_env = session_env.get_session_env(helper_session)
    assert helper_env == {}, helper_env
