"""Run ``examples/basics/worktree`` against a real cao-server, tmux and ``mock_cli``."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from test.fixtures.cao_server import CaoServer, _pick_free_port, _start_cao_server
from types import ModuleType
from typing import Iterator

import pytest
import requests

from cli_agent_orchestrator.utils.agent_profiles import parse_agent_profile_text
from cli_agent_orchestrator.utils.tool_mapping import resolve_allowed_tools

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "basics" / "worktree"

needs_tmux = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[CaoServer]:
    managed = _start_cao_server(tmp_path_factory.mktemp("cao_home"), _pick_free_port())
    try:
        yield managed
    finally:
        managed.stop()


@pytest.fixture
def example_env(server: CaoServer, tmp_path: Path) -> dict[str, str]:
    """The environment of a user who follows the README, with a private temp dir."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAO_")}
    return env | {
        "HOME": str(server.home_dir),
        "CAO_HOME_DIR": str(server.home_dir / ".aws" / "cli-agent-orchestrator"),
        "CAO_API_HOST": "127.0.0.1",
        "CAO_API_PORT": str(server.port),
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(tmp_path),
    }


@pytest.fixture
def example(example_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """``run.py`` as a module, with its commands pointed at the test server."""
    for key, value in example_env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("worktree_example_run", EXAMPLE / "run.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_state() -> str:
    """HEAD, CAO branches and worktrees of the CAO checkout itself."""
    commands = (
        ("rev-parse", "HEAD"),
        ("branch", "--list", "cao/*"),
        ("worktree", "list"),
    )
    return "\n".join(
        subprocess.run(
            ["git", *command], cwd=REPO, capture_output=True, text=True, check=True
        ).stdout
        for command in commands
    )


def _example_sessions(server: CaoServer) -> list[str]:
    sessions = requests.get(f"{server.url}/sessions", timeout=10).json()
    return [s["name"] for s in sessions if s["name"].startswith("cao-worktree-")]


@needs_tmux
def test_example_passes_and_cleans_up(
    server: CaoServer, example_env: dict[str, str], tmp_path: Path
) -> None:
    before = _git_state()
    # A GIT_DIR inherited from a Git hook must not redirect the example's commits.
    env = example_env | {"GIT_DIR": str(REPO / ".git")}
    result = subprocess.run(
        [sys.executable, str(EXAMPLE / "run.py")],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.rstrip().endswith("All checks passed.")
    for step in range(1, 6):
        assert f"\n{step}. " in result.stdout
    assert _git_state() == before, "the example changed the CAO checkout"
    assert not list(tmp_path.glob("cao-worktree-*")), "the temporary repository was left behind"
    assert _example_sessions(server) == []


@needs_tmux
def test_example_fails_when_workers_share_the_checkout(
    example: ModuleType,
    server: CaoServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without ``--use-worktree`` the isolation checks must not pass."""
    real_run = example.run

    def run_without_worktree(*command: str, **kwargs: object) -> str:
        return str(real_run(*(c for c in command if c != "--use-worktree"), **kwargs))

    monkeypatch.setattr(example, "run", run_without_worktree)
    monkeypatch.setattr(example.tempfile, "tempdir", str(tmp_path))
    assert example.main() == 1
    assert "alpha has its own checkout" in capsys.readouterr().err
    assert not list(tmp_path.glob("cao-worktree-*"))
    assert _example_sessions(server) == []


@needs_tmux
def test_session_is_removed_when_launch_times_out(
    example: ModuleType,
    server: CaoServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``cao launch`` can time out after cao-server has created the session."""
    real_run = example.run
    created: list[str] = []

    def run_with_launch_timeout(*command: str, **kwargs: object) -> str:
        output = str(real_run(*command, **kwargs))
        if command[:2] == ("cao", "launch"):
            created.extend(_example_sessions(server))
            raise subprocess.TimeoutExpired(command, example.TIMEOUT_SECONDS)
        return output

    monkeypatch.setattr(example, "run", run_with_launch_timeout)
    monkeypatch.setattr(example.tempfile, "tempdir", str(tmp_path))
    assert example.main() == 1
    assert created, "the launch did not create a session"
    assert _example_sessions(server) == []


@needs_tmux
def test_reports_reach_the_lead_and_refusal_names_the_reason(
    example: ModuleType, server: CaoServer, tmp_path: Path
) -> None:
    """The two README claims that ``run.py`` itself does not check."""
    repo = example.create_repo(tmp_path)
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    for profile in ("worktree_lead", "worktree_worker"):
        example.run(
            "cao", "install", str(EXAMPLE / f"{profile}.md"), "--provider", example.PROVIDER
        )
    session = "cao-worktree-test"
    created = requests.post(
        f"{server.url}/sessions",
        params={
            "provider": example.PROVIDER,
            "agent_profile": "worktree_lead",
            "session_name": session,
            "working_directory": str(repo),
        },
        timeout=60,
    )
    assert created.ok, created.text
    lead = created.json()["id"]
    try:
        worker = example.assign(lead, "alpha", repo)["terminal_id"]
        example.wait_until_ready(worker)
        worktree = repo / ".cao" / "worktrees" / worker
        commit = example.work_as(worker, "alpha", lead, worktree)
        messages = requests.get(f"{server.url}/terminals/{lead}/inbox/messages", timeout=10).json()
        report = f"terminal: {worker}\nworktree: {worktree}\nbranch: cao/{worker}\ncommit: {commit}"
        assert any(m["sender_id"] == worker and report in m["message"] for m in messages)

        refused = requests.post(
            f"{server.url}/sessions/{session}/terminals",
            params={
                "provider": example.PROVIDER,
                "agent_profile": "worktree_worker",
                "caller_id": lead,
                "working_directory": str(plain),
                "use_worktree": "true",
            },
            timeout=60,
        )
        assert refused.status_code == 400
        assert "is not inside a git repository" in refused.json()["detail"]
    finally:
        requests.delete(f"{server.url}/sessions/{session}", timeout=60)


@pytest.mark.parametrize(
    "name,role", [("worktree_lead", "supervisor"), ("worktree_worker", "developer")]
)
def test_profiles_can_do_what_they_are_told(name: str, role: str) -> None:
    profile = parse_agent_profile_text((EXAMPLE / f"{name}.md").read_text(encoding="utf-8"), name)
    assert (profile.name, profile.role) == (name, role)
    assert "cao-mcp-server" in (profile.mcpServers or {})
    tools = resolve_allowed_tools(
        profile.allowedTools, profile.role, list(profile.mcpServers or {})
    )
    assert "@cao-mcp-server" in tools
    assert ("execute_bash" in tools) is (name == "worktree_worker")
