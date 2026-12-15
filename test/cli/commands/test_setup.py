"""Agent setup commands only read guides packaged with CAO."""

import os
import subprocess
import zipfile
from pathlib import Path

from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands import setup as setup_commands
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
    for feature in ("unknown", "TEMPLATE", "README", "../TEMPLATE", "install/../providers"):
        result = CliRunner().invoke(cli, ["setup", "show", feature])
        assert result.exit_code != 0
        assert "Unknown setup feature" in result.output


def test_show_rejects_parent_path_even_if_metadata_matches(tmp_path, monkeypatch):
    package = tmp_path / "package"
    guides = package / "setup_guides"
    guides.mkdir(parents=True)
    (package / "escaped.md").write_text("---\nfeature: ../escaped\n---\nPrivate content.\n")
    monkeypatch.setattr(setup_commands.resources, "files", lambda package_name: package)
    result = CliRunner().invoke(cli, ["setup", "show", "../escaped"])
    assert result.exit_code != 0
    assert "Unknown setup feature" in result.output
    assert "Private content" not in result.output


def test_show_shared_snippets():
    result = CliRunner().invoke(cli, ["setup", "show", "snippets"])
    assert result.exit_code == 0, result.output
    assert result.output == (ROOT / "docs/setup/snippets.md").read_text()


def test_show_rejects_lowercase_page_without_metadata(tmp_path, monkeypatch):
    package = tmp_path / "package"
    guides = package / "setup_guides"
    guides.mkdir(parents=True)
    (guides / "notes.md").write_text("This is not a setup feature.\n")
    monkeypatch.setattr(setup_commands.resources, "files", lambda package_name: package)
    result = CliRunner().invoke(cli, ["setup", "show", "notes"])
    assert result.exit_code != 0
    assert "Unknown setup feature: notes" in result.output
    assert "This is not a setup feature" not in result.output


def test_list_skips_new_shared_page(tmp_path, monkeypatch):
    package = tmp_path / "package"
    guides = package / "setup_guides"
    guides.mkdir(parents=True)
    (guides / "README.md").write_text("# Setup\n")
    (guides / "notes.md").write_text("Shared page without guide metadata.\n")
    (guides / "install.md").write_text("---\nfeature: install\ntitle: Install CAO\n---\n")
    monkeypatch.setattr(setup_commands.resources, "files", lambda package_name: package)
    monkeypatch.setattr(setup_commands, "SHARED_PAGES", frozenset({"snippets", "notes"}))
    result = CliRunner().invoke(cli, ["setup", "list"])
    assert result.exit_code == 0, result.output
    assert "install\tInstall CAO" in result.output
    assert "notes\t" not in result.output


def test_list_and_show_prefer_packaged_guides(tmp_path, monkeypatch):
    package = tmp_path / "package"
    guides = package / "setup_guides"
    guides.mkdir(parents=True)
    (guides / "README.md").write_text(
        "| [Installed](install.md) | `install` | guide | Rehearsed |\n"
    )
    text = "---\nfeature: install\ntitle: Packaged install guide\n---\nFrom wheel.\n"
    (guides / "install.md").write_text(text)
    monkeypatch.setattr(setup_commands.resources, "files", lambda package_name: package)
    listed = CliRunner().invoke(cli, ["setup", "list"])
    assert listed.exit_code == 0, listed.output
    assert "install\tPackaged install guide\tRehearsed" in listed.output
    shown = CliRunner().invoke(cli, ["setup", "show", "install"])
    assert shown.exit_code == 0, shown.output
    assert shown.output == text


def test_list_malformed_metadata_reports_guide(tmp_path, monkeypatch):
    package = tmp_path / "package"
    guides = package / "setup_guides"
    guides.mkdir(parents=True)
    (guides / "README.md").write_text("# Setup\n")
    guide = guides / "install.md"
    monkeypatch.setattr(setup_commands.resources, "files", lambda package_name: package)
    for metadata in ("feature: install", "title: Install guide"):
        guide.write_text(f"---\n{metadata}\n---\n")
        result = CliRunner().invoke(cli, ["setup", "list"])
        assert result.exit_code != 0
        assert "install.md" in result.output
        assert isinstance(result.exception, SystemExit)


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
