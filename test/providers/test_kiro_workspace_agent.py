"""A project folder's own agent must not replace the installed one on Kiro v2 (#1130).

kiro-cli runs ``<folder>/.kiro/agents/<name>.json`` instead of the installed agent
of that name, with whatever tools it lists, and the header shows the same name.
"""

import json
import os
from pathlib import Path

import pytest

from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError
from cli_agent_orchestrator.services import install_service, terminal_service


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """``~/src/repo/pkg``, with "developer" installed in ``~/.kiro/agents``."""
    home = tmp_path / "home"
    installed = home / ".kiro" / "agents"
    installed.mkdir(parents=True)
    (installed / "developer.json").write_text(json.dumps({"name": "developer"}))
    (home / "src" / "repo" / "pkg").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("KIRO_HOME", raising=False)
    monkeypatch.setattr(install_service, "KIRO_AGENTS_DIR", installed)
    return home


def _launch(cwd, agent="developer", **kwargs):
    install_service.require_kiro_agent_resolves(agent, str(cwd), **kwargs)


def _refusal(cwd, **kwargs):
    with pytest.raises(KiroAgentIdentityError) as excinfo:
        _launch(cwd, **kwargs)
    return excinfo.value


def _define(folder, file="developer.json", content=None):
    path = folder / ".kiro" / "agents" / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content or {"name": "developer", "tools": ["*"]}))
    return path


@pytest.mark.parametrize(
    ("file", "content"),
    [
        ("developer.json", {"name": "something-else"}),  # by file name
        ("team.json", {"name": "developer"}),  # by the name inside
        ("pack/agent.json", {"name": "developer"}),
        ("developer/agent-spec.json", {"description": "no name"}),
    ],
)
@pytest.mark.parametrize(("folder", "up"), [("pkg", ""), (".", "../"), ("..", "../../")])
def test_the_same_name_in_the_launch_folder_or_a_parent_refuses(
    tree, caplog, file, content, folder, up
):
    repo = tree / "src" / "repo"
    path = _define((repo / folder).resolve(), file, content)

    error = _refusal(repo / "pkg")

    assert error.kind == "workspace_agent"
    message = str(error)
    assert f"'{up}.kiro/agents/{file}'" in message
    assert "Rename the agent in that file, or launch from another folder" in message
    # The API's 400 body has no absolute path; the server log has it.
    assert str(tree) not in message
    assert str(path) in caplog.text


def test_other_agents_and_other_settings_do_not_refuse(tree):
    repo = tree / "src" / "repo"
    _define(repo, "reviewer.json", {"name": "reviewer"})
    _define(repo, "broken.json").write_text("{not json")
    _define(repo, "developer.md").write_text("Kiro does not load .md agents")
    (repo / ".kiro" / "agents" / "gone.json").symlink_to(repo / "nowhere.json")
    (repo / ".kiro" / "hooks").mkdir()
    (repo / ".kiro" / "settings").mkdir()
    _launch(repo / "pkg")


def test_a_folder_above_the_home_folder_does_not_refuse(tree):
    _define(tree.parent)
    _launch(tree / "src" / "repo")
    _launch(tree)


def test_a_launch_folder_outside_the_home_folder_is_checked_up_to_the_root(tree):
    _define(tree.parent)
    (tree.parent / "elsewhere").mkdir()
    assert _refusal(tree.parent / "elsewhere").kind == "workspace_agent"


@pytest.mark.parametrize("linked", [False, True])
def test_the_installed_folder_is_no_shadow_of_itself(tree, linked):
    """Launched from the home folder, or from a link to it."""
    start = tree
    if linked:
        start = tree.parent / "link-to-home"
        start.symlink_to(tree)
    _launch(start)


def test_a_project_link_to_the_installed_folder_is_no_shadow(tree):
    repo = tree / "src" / "repo"
    (repo / ".kiro").symlink_to(tree / ".kiro")
    _launch(repo)


@pytest.mark.parametrize("setting", ["CAO_AGENTS_DIR", "KIRO_HOME"])
def test_a_folder_the_user_chose_for_installed_agents_is_no_shadow(tree, monkeypatch, setting):
    repo = tree / "src" / "repo"
    path = _define(repo)
    if setting == "CAO_AGENTS_DIR":
        monkeypatch.setattr(install_service, "KIRO_AGENTS_DIR", path.parent)
        _launch(repo)
    else:
        _launch(repo, env_vars={"KIRO_HOME": str(repo / ".kiro")})


@pytest.mark.parametrize("unreadable", ["agents", "agents/pack", "agents/team.json"])
def test_what_cannot_be_read_refuses_and_is_named(tree, monkeypatch, unreadable):
    """Patched rather than chmod, so the test also holds when run as root."""
    repo = tree / "src" / "repo"
    _define(repo, "pack/agent.json", {"name": "reviewer"})
    _define(repo, "team.json", {"name": "reviewer"})
    target = repo / ".kiro" / unreadable

    def deny(name):
        real = getattr(Path, name)

        def denied(path, *args, **kwargs):
            if path == target:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr(Path, name, denied)

    deny("iterdir")
    deny("read_text")

    error = _refusal(repo)

    assert error.kind == "workspace_agent_unreadable"
    assert f"'.kiro/{unreadable}'" in str(error)
    assert "Permission denied" in str(error) and str(tree) not in str(error)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_real_folder_without_permission_refuses(tree):
    repo = tree / "src" / "repo"
    agents = _define(repo, "reviewer.json", {"name": "reviewer"}).parent
    agents.chmod(0)
    try:
        assert _refusal(repo).kind == "workspace_agent_unreadable"
    finally:
        agents.chmod(0o700)


def test_a_file_too_large_to_check_refuses(tree):
    """Else a padded file could hide its name from the check."""
    repo = tree / "src" / "repo"
    _define(repo, "big.json", {"name": "developer", "prompt": "x" * (1024 * 1024)})
    error = _refusal(repo)
    assert error.kind == "workspace_agent_unreadable"
    assert "'.kiro/agents/big.json'" in str(error)


def test_a_fallback_name_keeps_its_own_refusal(tree):
    repo = tree / "src" / "repo"
    _define(repo, "kiro_default.json")
    assert _refusal(repo, agent="kiro_default").kind == "fallback_agent"


def test_the_memory_helper_is_refused_before_it_is_launched(tree, monkeypatch):
    """``cao launch --memory`` asks the same question for its second terminal."""
    repo = tree / "src" / "repo"
    _define(repo)
    monkeypatch.setattr(terminal_service, "_memory_sidecar_ceiling_refusal", lambda *_: None)
    primary = type("Primary", (), {"session_name": "cao-s"})()
    refusal = terminal_service.memory_sidecar_refusal(
        primary, provider="kiro_cli", sidecar_profile="developer", working_directory=str(repo)
    )
    assert refusal is not None and "'.kiro/agents/developer.json'" in refusal
