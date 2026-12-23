"""Pin disabled backlog output to the stacked base (60aefda11bffad57d238eb512e91bc3881603f59).

The ``cao config list`` digest includes the defaults added by the merged changes:
``memory.injection.note_rulings = []`` and ``act.enabled = false``. Regenerate it by running the
probe below with empty settings and hashing the stdout. Check the new output against each
parent to verify that it contains both settings and no other changes.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

# The base's MCP description hashes, by tasks on or off. Re-pin here only: test_backlog_tools.py
# imports them.
BASE_DESCRIPTIONS = {
    False: "c51e15af22eb7fed2bc8132596104058c8d19c1a177e90e0168792298494b573",
    True: "fac043958663fbfd53bec9590163b07eb1cca96b9a5898b49b2555eb498ec1b6",
}

PROBE = """
import asyncio
import json
import sys
from pathlib import Path

from click.testing import CliRunner

sandbox = Path(sys.argv[1]).resolve()
Path.home = classmethod(lambda cls: sandbox / "host")

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.mcp_server.server import mcp

config = CliRunner().invoke(cli, ["config", "list"], catch_exceptions=False)
assert config.exit_code == 0
tools = asyncio.run(mcp.list_tools())
descriptions = json.dumps(
    sorted((tool.name, tool.description) for tool in tools),
    ensure_ascii=True,
    separators=(",", ":"),
).encode()
print(json.dumps({
    "config": config.stdout_bytes.replace(str(sandbox).encode(), b"<sandbox>").hex(),
    "descriptions": descriptions.hex(),
}))
"""


@pytest.fixture(
    scope="module",
    params=[
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ],
    ids=[
        "absent-tasks-off",
        "explicit-false-tasks-off",
        "absent-tasks-on",
        "explicit-false-tasks-on",
    ],
)
def disabled_output(tmp_path_factory, request):
    explicit, tasks_enabled = request.param
    sandbox = tmp_path_factory.mktemp("backlog-defaults")
    home = sandbox / "cao"
    home.mkdir()
    settings = {}
    if explicit:
        settings["backlog"] = {"enabled": False}
    if tasks_enabled:
        settings["tasks"] = {"enabled": True}
    if settings:
        (home / "settings.json").write_text(json.dumps(settings))
    result = subprocess.run(
        [sys.executable, "-c", PROBE, str(sandbox)],
        env={
            "CAO_HOME_DIR": str(home),
            "CAO_TUI_AUTOBUILD": "0",
            "CAO_API_PORT": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        },
        capture_output=True,
        check=True,
    )
    return tasks_enabled, json.loads(result.stdout)


def test_disabled_config_output_is_byte_identical_to_base(disabled_output):
    _, output = disabled_output
    # Re-pinned by PR #1657, which adds `memory.role_family.enabled = false` to `cao config list`,
    # for issue #2056, which adds `act.enabled = false`, and for issue #1329, which adds
    # `memory.recall.default_detail = "full"`.
    assert (
        hashlib.sha256(bytes.fromhex(output["config"])).hexdigest()
        == "e1273bc1e9208c7443d43d4c12683aa185dec96db6bb2c06f161a6968a09a5d7"
    )


def test_disabled_mcp_descriptions_are_byte_identical_to_base(disabled_output):
    tasks_enabled, output = disabled_output
    assert (
        hashlib.sha256(bytes.fromhex(output["descriptions"])).hexdigest()
        == BASE_DESCRIPTIONS[tasks_enabled]
    )
