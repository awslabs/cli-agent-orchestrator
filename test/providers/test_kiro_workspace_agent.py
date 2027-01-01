"""A project folder's own agent must not replace the installed one on Kiro v2 (#1130).

kiro-cli runs ``<folder>/.kiro/agents/<name>.json`` instead of the installed agent
of that name, with whatever tools it lists, and the header shows the same name.
"""

import json
import os
import threading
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
    ("file", "content", "remedy"),
    [
        ("developer.json", {"name": "something-else"}, ""),  # by file name
        ("team.json", {"name": "developer"}, ""),  # by the name inside
        ("pack/agent.json", {"name": "developer"}, ""),
        ("developer/agent-spec.json", {"description": "no name"}, " and the folder it is in"),
    ],
)
@pytest.mark.parametrize(("folder", "up"), [("pkg", ""), (".", "../"), ("..", "../../")])
def test_the_same_name_in_the_launch_folder_or_a_parent_refuses(
    tree, caplog, file, content, remedy, folder, up
):
    repo = tree / "src" / "repo"
    path = _define((repo / folder).resolve(), file, content)

    error = _refusal(repo / "pkg")

    assert error.kind == "workspace_agent"
    message = str(error)
    assert f"'{up}.kiro/agents/{file}'" in message
    assert f"Rename the agent in that file{remedy}, or launch from another folder" in message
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


def _use_kiro_homes(tree, monkeypatch, server, launch):
    """Install elsewhere, so only a Kiro home can exempt a folder; None leaves one unset."""
    store = tree.parent / "store"
    store.mkdir()
    (store / "developer.json").write_text("{}")
    monkeypatch.setattr(install_service, "KIRO_AGENTS_DIR", store)
    if server is not None:
        monkeypatch.setenv("KIRO_HOME", server)
    return {} if launch is None else {"KIRO_HOME": launch}


@pytest.mark.parametrize("launch", ["/elsewhere", "relative/.kiro", ""])
def test_a_kiro_home_the_launch_does_not_use_is_no_installed_folder(tree, monkeypatch, launch):
    """The launch env's ``KIRO_HOME`` replaces the server's."""
    repo = tree / "src" / "repo"
    _define(repo)
    (tree / ".kiro" / "agents" / "developer.json").unlink()
    env = _use_kiro_homes(tree, monkeypatch, str(repo / ".kiro"), launch)
    _launch(repo)
    assert _refusal(repo, env_vars=env).kind == "workspace_agent"


def test_the_default_kiro_home_is_a_project_folder_when_another_one_is_used(tree, monkeypatch):
    env = _use_kiro_homes(tree, monkeypatch, None, str(tree.parent / "other"))
    _launch(tree)
    assert _refusal(tree, env_vars=env).kind == "workspace_agent"


@pytest.mark.parametrize("ignored", ["", "relative", "/", "HOME"])
def test_the_default_kiro_home_is_used_when_kiro_ignores_the_one_set(tree, monkeypatch, ignored):
    home = str(tree) if ignored == "HOME" else ignored
    _launch(tree, env_vars=_use_kiro_homes(tree, monkeypatch, None, home))


@pytest.mark.parametrize("folder", ["installed", "home"])
def test_a_folder_is_the_same_one_however_it_is_written(tree, monkeypatch, folder):
    """As on a disk that ignores case: two spellings that resolving does not make equal."""
    alias = tree.parent / "Alias"
    repo = tree / "src" / "repo"
    if folder == "installed":
        alias.symlink_to(_define(repo).parent)
        monkeypatch.setattr(install_service, "KIRO_AGENTS_DIR", alias)
    else:
        _define(tree.parent)
        alias.symlink_to(tree)
        monkeypatch.setenv("HOME", str(alias))
    monkeypatch.setattr(os.path, "realpath", lambda path, **_: os.path.abspath(path))
    _launch(repo)


@pytest.mark.parametrize("unreadable", ["agents", "agents/pack", "agents/team.json"])
def test_what_cannot_be_read_refuses_and_is_named(tree, monkeypatch, unreadable):
    """Patched rather than chmod, so the test also holds when run as root."""
    repo = tree / "src" / "repo"
    _define(repo, "pack/agent.json", {"name": "reviewer"})
    _define(repo, "team.json", {"name": "reviewer"})
    target = repo / ".kiro" / unreadable

    def deny(owner, name):
        real = getattr(owner, name)

        def denied(path, *args, **kwargs):
            if str(path) == str(target):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr(owner, name, denied)

    deny(Path, "iterdir")
    deny(os, "open")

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


def test_a_pipe_refuses_and_is_not_waited_for(tree):
    repo = tree / "src" / "repo"
    os.mkfifo(_define(repo, "reviewer.json", {"name": "reviewer"}).with_name("pipe.json"))
    errors = []
    check = threading.Thread(target=lambda: errors.append(_refusal(repo)), daemon=True)
    check.start()
    check.join(timeout=20)
    assert [error.kind for error in errors] == ["workspace_agent_unreadable"]
    assert "'.kiro/agents/pipe.json'" in str(errors[0])
    assert "not a regular file" in str(errors[0])


@pytest.mark.parametrize("change", ["grows", "is replaced"])
def test_the_file_that_was_checked_is_the_one_read(tree, monkeypatch, change):
    """The file changes right after its type and size were looked at."""
    repo = tree / "src" / "repo"
    path = _define(repo, "team.json")
    other = _define(repo, "other.txt", {"name": "reviewer"})
    real = os.fstat

    def changed_after(fd):
        info = real(fd)
        if os.path.samestat(info, path.stat()):
            if change == "grows":
                with path.open("a") as file:
                    file.write(" " * (1024 * 1024))
            else:
                other.replace(path)
        return info

    monkeypatch.setattr(os, "fstat", changed_after)
    expected = "workspace_agent_unreadable" if change == "grows" else "workspace_agent"
    assert _refusal(repo).kind == expected


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        (b"a\nb\x1b[31m.json", "a\\nb\\x1b[31m.json"),
        (b"a\xff.json", "a\\udcff.json"),
    ],
)
def test_a_file_name_is_shown_escaped_on_one_line(tree, caplog, name, shown):
    repo = tree / "src" / "repo"
    try:
        _define(repo, os.fsdecode(name))
    except OSError:
        pytest.skip("this disk stores only names that are text")

    message = str(_refusal(repo))

    assert f"'.kiro/agents/{shown}'" in message
    logged = caplog.records[-1].getMessage()
    assert logged.endswith(f"/.kiro/agents/{shown}")
    assert message.isprintable() and logged.isprintable()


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
