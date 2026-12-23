"""The kit tests run in a temporary home, outside any CAO run of the shell that starts them."""

import os
import pwd
from pathlib import Path

from cli_agent_orchestrator import constants


def test_the_kit_tests_reach_neither_the_users_cao_home_nor_a_cao_run_of_the_shell():
    """HOME and the CAO home moved before CAO's constants were imported; no run variable stays."""
    home = Path.home().resolve()
    assert home != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    assert Path(constants.CAO_HOME_DIR).resolve().is_relative_to(home)
    assert [n for n in os.environ if n.startswith(("CAO_WORKFLOW_", "CAO_TERMINAL_"))] == []
