"""Tests for the skills CLI command group."""

import shutil
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from test.agent_plugins.conftest import build_plugin

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.agent_plugins.installer import install
from cli_agent_orchestrator.agent_plugins.models import PluginSource
from cli_agent_orchestrator.agent_plugins.store import InstalledPluginStore
from cli_agent_orchestrator.cli.commands.skills import skills


@pytest.fixture(autouse=True)
def _default_no_extra_skill_dirs(monkeypatch):
    """Default ``extra_skill_dirs`` to empty for every test.

    These tests patch only ``SKILLS_DIR``; without this they would read the
    developer's real ``settings.json`` and pick up any ``extra_skill_dirs``
    there (e.g. a project registered for live skill discovery), making
    "empty store" assertions flaky on a configured machine.
    """
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_extra_skill_dirs",
        lambda: [],
    )


def _create_skill(folder: Path, name: str, description: str, body: str = "# Skill\n\nBody") -> None:
    """Create a skill folder with SKILL.md and optional content."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        "---\n" f"name: {name}\n" f"description: {description}\n" "---\n\n" f"{body}\n"
    )


class TestSkillsHelp:
    """Tests for skills command help output."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    def test_skills_help(self, runner):
        """The skills group should be accessible from the CLI."""
        result = runner.invoke(skills, ["--help"])

        assert result.exit_code == 0
        assert "Manage installed skills" in result.output
        assert "add" in result.output
        assert "remove" in result.output
        assert "list" in result.output

    def test_skills_add_help(self, runner):
        """The add subcommand should provide help text."""
        result = runner.invoke(skills, ["add", "--help"])

        assert result.exit_code == 0
        assert "Install a skill from a local folder path" in result.output

    def test_skills_remove_help(self, runner):
        """The remove subcommand should provide help text."""
        result = runner.invoke(skills, ["remove", "--help"])

        assert result.exit_code == 0
        assert "Remove an installed skill" in result.output

    def test_skills_list_help(self, runner):
        """The list subcommand should provide help text."""
        result = runner.invoke(skills, ["list", "--help"])

        assert result.exit_code == 0
        assert "List installed skills" in result.output


class TestSkillsAddCommand:
    """Tests for `cao skills add`."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    @pytest.fixture
    def plugin_skill(self, tmp_path, monkeypatch):
        """Install a plugin that provides `python-testing`; return its store and the skill."""
        skill_store = tmp_path / "skill-store"
        plugins_dir = tmp_path / "agent-plugins"
        data_dir = tmp_path / "agent-plugin-data"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr(
            "cli_agent_orchestrator.agent_plugins.store.AGENT_PLUGINS_DIR", plugins_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.agent_plugins.store.AGENT_PLUGIN_DATA_DIR", data_dir
        )
        plugin_dir = build_plugin(tmp_path / "plugin-src", "demo", skills=["python-testing"])
        store = InstalledPluginStore(plugins_dir, data_dir)
        install(
            PluginSource(kind="path", location=str(plugin_dir)),
            store=store,
            skills_dir=skill_store,
            refresh_agents=False,
        )
        assert store.get("demo").projected_skill_names == ("python-testing",)
        return store, skill_store / "python-testing"

    def test_add_installs_valid_skill_folder(self, runner, tmp_path, monkeypatch):
        """A valid skill folder should be copied into the skill store."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "Pytest conventions")
        (source_dir / "examples.txt").write_text("example data")

        result = runner.invoke(skills, ["add", str(source_dir)])

        assert result.exit_code == 0
        assert "installed successfully" in result.output
        assert (skill_store / "python-testing" / "SKILL.md").exists()
        assert (skill_store / "python-testing" / "examples.txt").read_text() == "example data"

    def test_add_refreshes_cao_managed_agent_prompt(self, runner, tmp_path, monkeypatch):
        """Adding a skill should refresh CAO-managed installed Copilot agents."""
        skill_store = tmp_path / "skill-store"
        local_store = tmp_path / "agent-store"
        context_dir = tmp_path / "agent-context"
        copilot_dir = tmp_path / "copilot"
        for path in (skill_store, local_store, context_dir, copilot_dir):
            path.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.AGENT_CONTEXT_DIR", context_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.COPILOT_AGENTS_DIR", copilot_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )

        (local_store / "developer.md").write_text(
            "---\nname: developer\ndescription: Developer\nprompt: Base prompt\n---\nBody\n",
            encoding="utf-8",
        )
        # A matching context file marks this Copilot agent as CAO-managed.
        (context_dir / "developer.md").write_text("context", encoding="utf-8")
        agent_md = copilot_dir / "developer.agent.md"
        agent_md.write_text(
            "---\nname: developer\ndescription: Developer\n---\nBase prompt\n",
            encoding="utf-8",
        )

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "Pytest conventions")

        result = runner.invoke(skills, ["add", str(source_dir)])

        assert result.exit_code == 0
        assert "python-testing" in agent_md.read_text()
        assert "Refreshed 1 installed agent(s)" in result.output

    def test_add_rejects_duplicate_without_force(self, runner, tmp_path, monkeypatch):
        """Adding the same skill twice without --force should fail clearly."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "Pytest conventions")
        (skill_store / "python-testing").mkdir(parents=True)
        (skill_store / "python-testing" / "SKILL.md").write_text("existing")

        result = runner.invoke(skills, ["add", str(source_dir)])

        assert result.exit_code != 0
        assert "already exists" in result.output

    def test_add_force_overwrites_existing_skill(self, runner, tmp_path, monkeypatch):
        """--force should replace an existing installed skill folder."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "Updated description", body="# Updated")
        (source_dir / "new-file.txt").write_text("new")

        existing_dir = skill_store / "python-testing"
        existing_dir.mkdir(parents=True)
        (existing_dir / "SKILL.md").write_text("---\nname: python-testing\ndescription: Old\n---\n")
        (existing_dir / "old-file.txt").write_text("old")

        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code == 0
        assert not (existing_dir / "old-file.txt").exists()
        assert (existing_dir / "new-file.txt").read_text() == "new"
        assert "Updated description" in (existing_dir / "SKILL.md").read_text()

    def test_add_force_from_the_store_keeps_the_skill(self, runner, tmp_path, monkeypatch):
        """--force on the installed folder itself should keep it, edits included."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Edited in the store")
        (installed_dir / "references").mkdir()
        (installed_dir / "references" / "notes.md").write_text("notes")

        result = runner.invoke(skills, ["add", str(installed_dir), "--force"])

        assert result.exit_code == 0, result.output
        assert "Edited in the store" in (installed_dir / "SKILL.md").read_text()
        assert (installed_dir / "references" / "notes.md").read_text() == "notes"
        assert [entry.name for entry in skill_store.iterdir()] == ["python-testing"]
        assert list(tmp_path.rglob("SKILL.md")) == [installed_dir / "SKILL.md"]

    def test_add_force_keeps_the_installed_skill_when_the_copy_fails(
        self, runner, tmp_path, monkeypatch
    ):
        """A source that cannot be copied should leave the installed skill as it was."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")
        (source_dir / "notes.md").symlink_to(tmp_path / "gone.md")
        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")
        (installed_dir / "examples.txt").write_text("example data")

        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code != 0
        assert "Installed description" in (installed_dir / "SKILL.md").read_text()
        assert (installed_dir / "examples.txt").read_text() == "example data"
        assert [entry.name for entry in skill_store.iterdir()] == ["python-testing"]

    def test_add_force_keeps_the_plugin_claim_when_the_copy_fails(
        self, runner, tmp_path, plugin_skill
    ):
        """A plugin should give up a skill name only after the new copy is complete."""
        store, installed_dir = plugin_skill
        before = (installed_dir / "SKILL.md").read_text()
        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")
        (source_dir / "notes.md").symlink_to(tmp_path / "gone.md")

        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code != 0
        assert "notes.md" in result.output
        assert store.get("demo").projected_skill_names == ("python-testing",)
        assert (installed_dir / "SKILL.md").read_text() == before

    def test_add_force_keeps_the_plugin_as_owner_when_the_swap_fails(
        self, runner, tmp_path, monkeypatch, plugin_skill
    ):
        """If the plugin's skill goes back, so should its claim, and nothing is user-owned."""
        store, installed_dir = plugin_skill
        before = (installed_dir / "SKILL.md").read_text()
        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")

        real_rename = Path.rename

        def refuse_the_new_copy(self, target):
            if "New description" in (self / "SKILL.md").read_text():
                raise PermissionError(13, "Permission denied")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", refuse_the_new_copy)
        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code != 0
        assert "Permission denied" in result.output
        assert "user-owned" not in result.output
        assert store.get("demo").projected_skill_names == ("python-testing",)
        assert (installed_dir / "SKILL.md").read_text() == before

    def test_add_force_accepts_a_read_only_source(self, runner, tmp_path, monkeypatch):
        """A read-only source folder should still replace the installed skill."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")
        source_dir.chmod(0o555)
        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")

        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code == 0, result.output
        assert "New description" in (installed_dir / "SKILL.md").read_text()

    def test_add_force_restores_the_installed_skill_when_the_swap_fails(
        self, runner, tmp_path, monkeypatch
    ):
        """An error while the new copy moves into place should put the old skill back."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")
        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")

        real_rename = Path.rename

        def refuse_the_new_copy(self, target):
            if "New description" in (self / "SKILL.md").read_text():
                raise PermissionError(13, "Permission denied")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", refuse_the_new_copy)
        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code != 0
        assert "Permission denied" in result.output
        assert "Installed description" in (installed_dir / "SKILL.md").read_text()
        assert [entry.name for entry in skill_store.iterdir()] == ["python-testing"]
        assert not list(tmp_path.glob(".skill.*"))

    def test_add_force_names_the_old_skill_when_the_restore_fails(
        self, runner, tmp_path, monkeypatch
    ):
        """If the old skill cannot be put back, the error should name the folder that holds it."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")
        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")

        real_rename = Path.rename

        def refuse_the_store(self, target):
            if target == installed_dir:
                raise PermissionError(13, "Permission denied")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", refuse_the_store)
        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code != 0
        [replaced] = tmp_path.glob(".skill.*.replaced/python-testing")
        assert str(replaced) in result.output
        assert "Installed description" in (replaced / "SKILL.md").read_text()

    def test_add_force_restores_the_installed_skill_on_ctrl_c(self, runner, tmp_path, monkeypatch):
        """Ctrl+C between the two renames should put the old skill back."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")

        real_rename = Path.rename

        def interrupt_after_the_first(self, target):
            monkeypatch.setattr(Path, "rename", real_rename)
            real_rename(self, target)
            raise KeyboardInterrupt

        monkeypatch.setattr(Path, "rename", interrupt_after_the_first)
        result = runner.invoke(skills, ["add", str(installed_dir), "--force"])

        assert result.exit_code != 0
        assert "Installed description" in (installed_dir / "SKILL.md").read_text()
        assert list(tmp_path.rglob("SKILL.md")) == [installed_dir / "SKILL.md"]

    def test_add_force_stages_outside_the_skill_store(self, runner, tmp_path, monkeypatch):
        """An agent's `**/SKILL.md` glob on the store should never match a partial copy."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")
        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")

        real_copytree = shutil.copytree
        during_the_copy = []

        def copy_and_look(*args, **kwargs):
            copied = real_copytree(*args, **kwargs)
            during_the_copy.append([entry.name for entry in skill_store.iterdir()])
            return copied

        monkeypatch.setattr(shutil, "copytree", copy_and_look)
        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code == 0, result.output
        assert during_the_copy == [["python-testing"]]
        assert "New description" in (installed_dir / "SKILL.md").read_text()

    def test_add_force_accepts_a_long_skill_name(self, runner, tmp_path, monkeypatch):
        """A name that fits in a path component should also be replaceable."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        name = "a" * 255
        source_dir = tmp_path / name
        _create_skill(source_dir, name, "New description")
        _create_skill(skill_store / name, name, "Installed description")

        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code == 0, result.output
        assert "New description" in (skill_store / name / "SKILL.md").read_text()

    def test_add_force_stages_beside_the_target_of_a_linked_store(
        self, runner, tmp_path, monkeypatch
    ):
        """A linked store can be on another disk, so no folder should move across the link."""
        disk = tmp_path / "disk"
        installed_dir = disk / "skills" / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")
        skill_store = tmp_path / "home" / "skills"
        skill_store.parent.mkdir()
        skill_store.symlink_to(disk / "skills")
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")

        real_rename = Path.rename

        def refuse_another_disk(self, target):
            if disk not in self.resolve().parents or disk not in target.resolve().parents:
                raise OSError(18, "Cross-device link")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", refuse_another_disk)
        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code == 0, result.output
        assert "New description" in (installed_dir / "SKILL.md").read_text()
        assert skill_store.is_symlink()

    def test_add_force_keeps_the_old_skill_private_during_the_swap(
        self, runner, tmp_path, monkeypatch
    ):
        """The folder around the store can be open to other users, so the old skill needs its own."""
        shared = tmp_path / "shared"
        installed_dir = shared / "skills" / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")
        shared.chmod(0o755)
        installed_dir.parent.chmod(0o700)
        skill_store = tmp_path / "skills"
        skill_store.symlink_to(installed_dir.parent)
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")

        real_rename = Path.rename
        modes = []

        def rename_and_look(self, target):
            moved = real_rename(self, target)
            if not modes:
                assert "Installed description" in (target / "SKILL.md").read_text()
                modes.append(stat.S_IMODE(target.parent.stat().st_mode))
            return moved

        monkeypatch.setattr(Path, "rename", rename_and_look)
        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code == 0, result.output
        assert modes == [0o700]
        assert not list(shared.glob(".skill.*"))

    @pytest.mark.parametrize("step", ["move the old skill", "delete the staging folder"])
    def test_add_force_refreshes_the_agents_when_the_cleanup_fails(
        self, runner, tmp_path, monkeypatch, step
    ):
        """After the swap the new skill is installed, so a cleanup error is only a warning."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        refreshed = []
        monkeypatch.setattr(
            "cli_agent_orchestrator.cli.commands.skills._refresh_installed_agents",
            lambda: refreshed.append(True),
        )

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "New description")
        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Installed description")

        real_rename = Path.rename

        def refuse_the_old_skill(self, target):
            if target.name == "old":
                raise PermissionError(13, "Permission denied")
            return real_rename(self, target)

        def refuse_to_delete(self):
            raise PermissionError(13, "Permission denied")

        if step == "move the old skill":
            monkeypatch.setattr(Path, "rename", refuse_the_old_skill)
        else:
            monkeypatch.setattr(TemporaryDirectory, "cleanup", refuse_to_delete)
        result = runner.invoke(skills, ["add", str(source_dir), "--force"])

        assert result.exit_code == 0, result.output
        assert "Warning: could not remove" in result.output
        if step == "move the old skill":
            [left] = tmp_path.glob(".skill.*.replaced/python-testing")
            assert str(left) in result.output
        assert refreshed == [True]
        assert "New description" in (installed_dir / "SKILL.md").read_text()

    def test_add_rejects_invalid_skill_folder(self, runner, tmp_path, monkeypatch):
        """Invalid skill folders should fail validation before install."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        invalid_dir = tmp_path / "python-testing"
        invalid_dir.mkdir()

        result = runner.invoke(skills, ["add", str(invalid_dir)])

        assert result.exit_code != 0
        assert "Missing SKILL.md" in result.output

    def test_add_rejects_path_traversal_name(self, runner, tmp_path, monkeypatch):
        """Frontmatter names with traversal content should be rejected."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        source_dir = tmp_path / r"bad\name"
        _create_skill(source_dir, r"bad\name", "Traversal attempt")

        result = runner.invoke(skills, ["add", str(source_dir)])

        assert result.exit_code != 0
        assert "Invalid skill name" in result.output

    def test_add_with_no_installed_agents_prints_no_refresh_message(
        self, runner, tmp_path, monkeypatch
    ):
        """Adding a skill with zero installed CAO-managed agents should stay quiet."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.COPILOT_AGENTS_DIR", tmp_path / "copilot"
        )

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "Pytest conventions")

        result = runner.invoke(skills, ["add", str(source_dir)])

        assert result.exit_code == 0
        assert "installed successfully" in result.output
        assert "Refreshed" not in result.output

    def test_add_does_not_roll_back_when_refresh_fails(self, runner, tmp_path, monkeypatch):
        """Skill install should succeed even if installed-agent refresh fails."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr(
            "cli_agent_orchestrator.cli.commands.skills.refresh_all_cao_managed_agents",
            lambda: (_ for _ in ()).throw(RuntimeError("refresh boom")),
        )

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "Pytest conventions")

        result = runner.invoke(skills, ["add", str(source_dir)])

        assert result.exit_code == 0
        assert (skill_store / "python-testing" / "SKILL.md").exists()
        assert "Warning: failed to refresh installed agent prompts: refresh boom" in result.output

    def test_add_leaves_non_cao_managed_agent_unchanged(self, runner, tmp_path, monkeypatch):
        """Non-CAO-managed installed Copilot agents should be untouched by skill add."""
        skill_store = tmp_path / "skill-store"
        copilot_dir = tmp_path / "copilot"
        context_dir = tmp_path / "context"
        for path in (skill_store, copilot_dir, context_dir):
            path.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.COPILOT_AGENTS_DIR", copilot_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.AGENT_CONTEXT_DIR", context_dir
        )

        # No matching context file => not CAO-managed => must be left alone.
        unmanaged_md = copilot_dir / "developer.agent.md"
        unmanaged_md.write_text(
            "---\nname: developer\ndescription: Developer\n---\nManual prompt\n",
            encoding="utf-8",
        )
        before = unmanaged_md.read_bytes()

        source_dir = tmp_path / "python-testing"
        _create_skill(source_dir, "python-testing", "Pytest conventions")

        result = runner.invoke(skills, ["add", str(source_dir)])

        assert result.exit_code == 0
        assert unmanaged_md.read_bytes() == before


class TestSkillsRemoveCommand:
    """Tests for `cao skills remove`."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    def test_remove_deletes_existing_skill(self, runner, tmp_path, monkeypatch):
        """Removing an installed skill should delete its folder."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        installed_dir = skill_store / "python-testing"
        _create_skill(installed_dir, "python-testing", "Pytest conventions")

        result = runner.invoke(skills, ["remove", "python-testing"])

        assert result.exit_code == 0
        assert not installed_dir.exists()
        assert "removed successfully" in result.output

    def test_remove_rejects_path_traversal_name(self, runner, tmp_path, monkeypatch):
        """Traversal names should be rejected before touching the filesystem."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        result = runner.invoke(skills, ["remove", "../evil"])

        assert result.exit_code != 0
        assert "Invalid skill name" in result.output

    def test_remove_errors_when_skill_missing(self, runner, tmp_path, monkeypatch):
        """Removing a missing skill should return a clear error."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)

        result = runner.invoke(skills, ["remove", "missing-skill"])

        assert result.exit_code != 0
        assert "does not exist" in result.output

    def test_remove_refreshes_cao_managed_agent_prompt(self, runner, tmp_path, monkeypatch):
        """Removing a skill should refresh CAO-managed installed Copilot agents."""
        skill_store = tmp_path / "skill-store"
        local_store = tmp_path / "agent-store"
        context_dir = tmp_path / "agent-context"
        copilot_dir = tmp_path / "copilot"
        for path in (skill_store, local_store, context_dir, copilot_dir):
            path.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.AGENT_CONTEXT_DIR", context_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.COPILOT_AGENTS_DIR", copilot_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )

        (local_store / "developer.md").write_text(
            "---\nname: developer\ndescription: Developer\nprompt: Base prompt\n---\nBody\n",
            encoding="utf-8",
        )
        _create_skill(skill_store / "python-testing", "python-testing", "Pytest conventions")
        (context_dir / "developer.md").write_text("context", encoding="utf-8")
        # Installed agent body still carries the about-to-be-removed skill in its
        # baked catalog; the refresh should drop it. The composed body uses the
        # profile's effective prompt (system_prompt/body "Body" here).
        agent_md = copilot_dir / "developer.agent.md"
        agent_md.write_text(
            "---\nname: developer\ndescription: Developer\n---\n"
            "Body\n\n## Available Skills\n\n- python-testing: Pytest conventions\n",
            encoding="utf-8",
        )

        result = runner.invoke(skills, ["remove", "python-testing"])

        assert result.exit_code == 0
        assert "python-testing" not in agent_md.read_text()
        assert "Body" in agent_md.read_text()
        assert "Refreshed 1 installed agent(s)" in result.output

    def test_remove_leaves_non_cao_managed_agent_unchanged(self, runner, tmp_path, monkeypatch):
        """Non-CAO-managed installed Copilot agents should be untouched by skill remove."""
        skill_store = tmp_path / "skill-store"
        copilot_dir = tmp_path / "copilot"
        context_dir = tmp_path / "context"
        for path in (skill_store, copilot_dir, context_dir):
            path.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr("cli_agent_orchestrator.cli.commands.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skill_store)
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.COPILOT_AGENTS_DIR", copilot_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.skill_injection.AGENT_CONTEXT_DIR", context_dir
        )

        _create_skill(skill_store / "python-testing", "python-testing", "Pytest conventions")
        # No matching context file => not CAO-managed => must be left alone.
        unmanaged_md = copilot_dir / "developer.agent.md"
        unmanaged_md.write_text(
            "---\nname: developer\ndescription: Developer\n---\nManual prompt\n",
            encoding="utf-8",
        )
        before = unmanaged_md.read_bytes()

        result = runner.invoke(skills, ["remove", "python-testing"])

        assert result.exit_code == 0
        assert unmanaged_md.read_bytes() == before


class TestSkillsListCommand:
    """Tests for `cao skills list`."""

    @pytest.fixture
    def runner(self):
        """Create a CLI test runner."""
        return CliRunner()

    def test_list_displays_name_and_description_columns(self, runner, tmp_path, monkeypatch):
        """Installed skills should be rendered in a table with both columns."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skill_store)

        _create_skill(skill_store / "alpha", "alpha", "Alpha skill")
        _create_skill(skill_store / "beta", "beta", "Beta skill")

        result = runner.invoke(skills, ["list"])

        assert result.exit_code == 0
        assert "Name" in result.output
        assert "Description" in result.output
        assert "alpha" in result.output
        assert "Alpha skill" in result.output
        assert "beta" in result.output
        assert "Beta skill" in result.output

    def test_list_empty_store(self, runner, tmp_path, monkeypatch):
        """An empty skill store should print a friendly message."""
        skill_store = tmp_path / "skill-store"
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skill_store)

        result = runner.invoke(skills, ["list"])

        assert result.exit_code == 0
        assert "No skills found" in result.output
