"""Pin what CAO shows with the backlog off: ``cao config list`` and each MCP tool description.

The expected values are in two text files, with one line for each setting or tool, so that two
pull requests that each add one rarely touch the same line. After an intended change, run
``uv run python -m test.mcp_server.test_backlog_defaults`` and review the lines that changed.
"""

import difflib
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PINS = Path(__file__).parent / "pins"
CONFIG_PIN = "config_list.txt"  # the exact output
TOOLS_PIN = "tool_descriptions.txt"  # "<tool> <always|tasks-on|tasks-off> <sha256>", sorted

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
print(json.dumps({
    "config": config.stdout_bytes.replace(str(sandbox).encode(), b"<sandbox>").decode(),
    "tools": [(tool.name, tool.description) for tool in tools],
}))
"""


def probe(sandbox, settings):
    """``cao config list`` and the MCP tools of a fresh process with these settings."""
    home = sandbox / "cao"
    home.mkdir()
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
    return json.loads(result.stdout)


def tool_hashes(tools):
    return sorted(
        f"{name} {hashlib.sha256(json.dumps(description).encode()).hexdigest()}"
        for name, description in tools
    )


def assert_tools_pinned(tools, tasks_on):
    """Every tool, and nothing else, with exactly the pinned description."""
    modes = ("always", "tasks-on" if tasks_on else "tasks-off")
    rows = [line.split(" ") for line in (PINS / TOOLS_PIN).read_text().splitlines()]
    assert_pinned(
        tool_hashes(tools), [f"{name} {sha}" for name, when, sha in rows if when in modes]
    )


def assert_pinned(actual, expected):
    diff = "\n".join(difflib.unified_diff(expected, actual, "pinned", "now", lineterm="", n=0))
    assert actual == expected, (
        f"CAO's default output changed:\n{diff}\nIf you intended every line, run "
        "`uv run python -m test.mcp_server.test_backlog_defaults` and commit the changed file in "
        "test/mcp_server/pins/. If not, fix the code: a default or a tool description changed."
    )


def write_pins(target):
    with tempfile.TemporaryDirectory() as off, tempfile.TemporaryDirectory() as on:
        base = probe(Path(off).resolve(), {})
        tasks = probe(Path(on).resolve(), {"tasks": {"enabled": True}})
    when = {line: "tasks-on" for line in tool_hashes(tasks["tools"])}
    for line in tool_hashes(base["tools"]):
        when[line] = "always" if line in when else "tasks-off"
    lines = sorted("{0} {2} {1}".format(*line.split(" "), mode) for line, mode in when.items())
    (target / CONFIG_PIN).write_bytes(base["config"].encode())
    (target / TOOLS_PIN).write_text("".join(f"{line}\n" for line in lines))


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
    settings = {}
    if explicit:
        settings["backlog"] = {"enabled": False}
    if tasks_enabled:
        settings["tasks"] = {"enabled": True}
    return tasks_enabled, probe(tmp_path_factory.mktemp("backlog-defaults").resolve(), settings)


def test_disabled_config_output_is_byte_identical_to_base(disabled_output):
    _, output = disabled_output
    pinned = (PINS / CONFIG_PIN).read_bytes().decode()
    assert_pinned(output["config"].split("\n"), pinned.split("\n"))


def test_disabled_mcp_descriptions_are_byte_identical_to_base(disabled_output):
    tasks_enabled, output = disabled_output
    assert_tools_pinned(output["tools"], tasks_enabled)


def test_the_update_command_writes_exactly_the_committed_files(tmp_path):
    write_pins(tmp_path)
    assert sorted(path.name for path in PINS.iterdir()) == [CONFIG_PIN, TOOLS_PIN]
    for name in (CONFIG_PIN, TOOLS_PIN):
        assert (tmp_path / name).read_bytes() == (PINS / name).read_bytes(), name


def test_a_changed_added_or_removed_tool_fails_and_is_named(disabled_output):
    tasks_enabled, output = disabled_output
    tools = [tuple(tool) for tool in output["tools"]]
    name, description = tools[0]
    for named, changed in (
        (name, [(name, description + " "), *tools[1:]]),
        (name, tools[1:]),
        (name, [*tools, tools[0]]),
        ("zz_new", [*tools, ("zz_new", "New")]),
    ):
        with pytest.raises(AssertionError, match=rf"\n *[+-]{named} "):
            assert_tools_pinned(changed, tasks_enabled)


if __name__ == "__main__":
    write_pins(PINS)
