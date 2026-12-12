"""Agent setup commands only read guides packaged with CAO."""

import os
import subprocess
import zipfile
from pathlib import Path

from click.testing import CliRunner

from cli_agent_orchestrator.cli.main import cli

ROOT = Path(__file__).resolve().parents[3]


def test_list_shipped_guides():
    result = CliRunner().invoke(cli, ["setup", "list"])
    assert result.exit_code == 0, result.output
    assert "FEATURE\tTITLE\tSTATUS" in result.output
    assert "install\tInstall CAO and launch a first supervisor\tRehearsed" in result.output
    assert "providers\tSet up a provider for CAO\tRehearsed" in result.output
    assert "snippets\t" not in result.output


def test_show_prints_same_bytes_as_source():
    for feature in ("install", "providers"):
        result = CliRunner().invoke(cli, ["setup", "show", feature])
        assert result.exit_code == 0, result.output
        assert result.output == (ROOT / "docs/setup" / f"{feature}.md").read_text()


def test_unknown_feature_is_safe():
    for feature in ("unknown", "../TEMPLATE", "snippets"):
        result = CliRunner().invoke(cli, ["setup", "show", feature])
        assert result.exit_code != 0
        assert "Unknown setup feature" in result.output


def test_wheel_contains_setup_guides(tmp_path):
    env = os.environ.copy()
    env["CAO_TUI_AUTOBUILD"] = "0"
    result = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr
    with zipfile.ZipFile(next(tmp_path.glob("*.whl"))) as wheel:
        for guide in (ROOT / "docs/setup").glob("*.md"):
            member = f"cli_agent_orchestrator/setup_guides/{guide.name}"
            assert wheel.read(member) == guide.read_bytes()
