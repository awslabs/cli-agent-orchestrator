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

# The base's MCP description hashes, by tasks on or off. Re-pin here only: test_backlog_tools.py
# imports them.
BASE_DESCRIPTIONS = {
    False: "22f769718bf2b96805b5ffb3b1312485fe7cae5fef9a89e28200107ee0c8c3c4",
    True: "fc0edc0b8bb502e1c61318b6710c3059405cb172321542117268617d806e8260",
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
    # Re-pinned by PR #1657, which adds `memory.role_family.enabled = false` to `cao config list`.
    assert (
        hashlib.sha256(bytes.fromhex(output["config"])).hexdigest()
        == "8fed41cfdbb339d1ff46e62a3b47e968334891571c0d136eee46a73e218c8eac"
    )


def test_disabled_mcp_descriptions_are_byte_identical_to_base(disabled_output):
    tasks_enabled, output = disabled_output
    assert (
        hashlib.sha256(bytes.fromhex(output["descriptions"])).hexdigest()
        == BASE_DESCRIPTIONS[tasks_enabled]
    )
