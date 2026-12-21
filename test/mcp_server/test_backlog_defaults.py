"""Pin disabled backlog output to the stacked base (60aefda11bffad57d238eb512e91bc3881603f59).

The ``cao config list`` digest is that base's output plus the one default line the memory-kind
change adds, ``memory.injection.note_rulings = []``. Regenerate it by running ``cao config list``
under the probe below (empty settings) and hashing the stdout; the diff against the previous
digest's output must be exactly the new default line.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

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
    assert (
        hashlib.sha256(bytes.fromhex(output["config"])).hexdigest()
        == "dc0b49a890a7bfa6a64be529b5a3d09c9de1d59738526b8927cd7062aceb376b"
    )


def test_disabled_mcp_descriptions_are_byte_identical_to_base(disabled_output):
    tasks_enabled, output = disabled_output
    expected = {
        False: "102848e1524df6b0e84a4a8a39c3efe3be418f770b38c84b1cb8436e4408b309",
        True: "3595442577ceb5c9a32929b7bf792653c8315e243c0b02a309ed8cfcb5e69975",
    }
    assert (
        hashlib.sha256(bytes.fromhex(output["descriptions"])).hexdigest() == expected[tasks_enabled]
    )
