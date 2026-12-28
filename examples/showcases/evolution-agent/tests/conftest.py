"""Shared setup of the kit tests: a temporary home, the kit folder on ``sys.path``, and git
without user config.

``cli_agent_orchestrator.constants`` derives its paths from ``HOME`` and ``CAO_HOME_DIR`` when it
is first imported, and creates the CAO home there. So this module, which pytest imports before
the test modules, points both into a temporary folder. It also clears the shell's ``CAO_*``
variables, but not the ``CAO_TEST_*`` options of the test suite: a CAO run's variables would
make the workflow join that run.

If ``test/conftest.py`` came first, in a session that also runs tests under ``test/``, it has
isolated ``HOME`` already and pinned ``CAO_API_PORT`` for CAO's constants; then only the CAO run
variables are cleared.

The kit's modules are plain files, not an installed package, so the folder goes on ``sys.path``.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_ISOLATED = "_CAO_TEST_HOME_ISOLATION" in os.environ  # set by test/conftest.py
_CLEARED = ("CAO_WORKFLOW_", "CAO_TERMINAL_") if _ISOLATED else ("CAO_",)
for _name in [n for n in os.environ if n.startswith(_CLEARED) and not n.startswith("CAO_TEST_")]:
    del os.environ[_name]
if not _ISOLATED:
    _HOME = tempfile.mkdtemp(prefix="evo-test-home-")
    atexit.register(shutil.rmtree, _HOME, True)
    os.environ["HOME"] = _HOME
    os.environ["CAO_HOME_DIR"] = os.path.join(_HOME, ".aws", "cli-agent-orchestrator")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
    """Keep the user's git config out, so signing or hooks cannot change a test."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "evo-test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "evo-test@example.invalid")
