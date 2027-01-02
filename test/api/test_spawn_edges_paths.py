"""Data Foundation P0: every local agent-creation path writes exactly one ``spawn_edges`` row.

Two layers, one per row of the design doc's section 4.4 table:

* ``TestStructural`` walks ``src/`` and finds every in-process launch call
  (``create_terminal`` / ``run_agent_step`` / ``create_session``). Each must pass
  ``spawn_primitive=``, a literal must be a ``SPAWN_PRIMITIVES`` member, and the
  set of sites must be exactly ``EXPECTED_SITES``: a new path fails until it is
  classified, and send_message / memory services cannot gain a create unseen.
* Each path test drives the real entry point (HTTP route, CLI, service), captures
  the kwargs it hands to the launch function, then replays the lineage-relevant
  ones through the REAL ``terminal_service.create_terminal`` (tmux, provider and
  FIFO mocked; real SQLite) and asserts the single row it wrote.
"""

from __future__ import annotations

import ast
import itertools
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.clients.database import SPAWN_PRIMITIVES
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.providers.kiro_capabilities import KiroCapabilities
from cli_agent_orchestrator.services import event_store, terminal_service

REAL_CREATE = terminal_service.create_terminal
SRC = Path(__file__).resolve().parents[2] / "src"

#: Every in-process launch site under src/, and the section 4.4 path it serves.
EXPECTED_SITES: Dict[str, str] = {
    "cli_agent_orchestrator/services/agent_step.py::run_agent_step": "3a/3c/6a/6b (forwards)",
    "cli_agent_orchestrator/services/session_service.py::create_session": "1/1c/4b/8 (forwards)",
    "cli_agent_orchestrator/services/flow_service.py::execute_flow": "7 scheduled flow",
    "cli_agent_orchestrator/services/workflow_service.py::_collect_structured_output": (
        "6a YAML reprompt"
    ),
    "cli_agent_orchestrator/services/workflow_service.py::_run_step": "6a YAML run",
    "cli_agent_orchestrator/services/workflow_service.py::replay_single_step": "6a YAML replay",
    "cli_agent_orchestrator/api/main.py::create_session": "1/1c/4b/8 POST /sessions",
    "cli_agent_orchestrator/api/main.py::_spawn_sidecar": "1b memory sidecar",
    "cli_agent_orchestrator/api/main.py::create_terminal_in_session": "3b/4a in-session create",
    "cli_agent_orchestrator/api/main.py::create_terminal_in_session_as_operator": "2 Add Agent",
    "cli_agent_orchestrator/api/main.py::run_step": "3a/3c/6b POST /terminals/run-step",
}

LAUNCH_FUNCTIONS = {"create_terminal", "run_agent_step", "create_session"}
NOT_A_LAUNCHER = ("backend", "client", "tmux", "database", "db", "server")

#: The kwargs that decide lineage; everything else is dropped on replay.
LINEAGE_KWARGS = (
    "provider",
    "agent_profile",
    "session_name",
    "new_session",
    "env_vars",
    "caller_id",
    "delegating_terminal_id",
    "caller_ceiling",
    "spawn_primitive",
    "launched_from_terminal_id",
    "lineage_run_id",
    "allowed_tools",
)


def _launch_sites() -> Dict[str, List[ast.Call]]:
    sites: Dict[str, List[ast.Call]] = {}
    for path in sorted((SRC / "cli_agent_orchestrator").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(SRC).as_posix()

        def visit(node: ast.AST, func: str) -> None:
            for child in ast.iter_child_nodes(node):
                name = func
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = child.name
                if isinstance(child, ast.Call):
                    target = child.func
                    called = None
                    if isinstance(target, ast.Name):
                        called = target.id
                    elif isinstance(target, ast.Attribute):
                        base = target.value
                        if isinstance(base, ast.Call):  # get_backend().create_session(...)
                            base = base.func
                        base_name = (
                            base.id
                            if isinstance(base, ast.Name)
                            else base.attr if isinstance(base, ast.Attribute) else ""
                        )
                        if not base_name.lower().endswith(NOT_A_LAUNCHER):
                            called = target.attr
                    if called in LAUNCH_FUNCTIONS:
                        sites.setdefault(f"{rel}::{func}", []).append(child)
                visit(child, name)

        visit(tree, "<module>")
    return sites


class TestStructural:
    def test_every_site_is_classified(self):
        assert set(_launch_sites()) == set(EXPECTED_SITES)

    def test_every_site_passes_a_known_primitive(self):
        for site, calls in _launch_sites().items():
            for call in calls:
                kw = {k.arg: k.value for k in call.keywords if k.arg}
                assert "spawn_primitive" in kw, f"{site}:{call.lineno} passes no spawn_primitive"
                value = kw["spawn_primitive"]
                if isinstance(value, ast.Constant):
                    assert value.value in SPAWN_PRIMITIVES, f"{site}:{call.lineno}"

    @pytest.mark.parametrize(
        "site, primitive",
        [
            ("cli_agent_orchestrator/services/workflow_service.py::_run_step", "workflow_step"),
            (
                "cli_agent_orchestrator/services/workflow_service.py::_collect_structured_output",
                "workflow_step",
            ),
            (
                "cli_agent_orchestrator/services/workflow_service.py::replay_single_step",
                "workflow_step",
            ),
            ("cli_agent_orchestrator/services/flow_service.py::execute_flow", "scheduled_flow"),
            ("cli_agent_orchestrator/api/main.py::_spawn_sidecar", "sidecar"),
        ],
    )
    def test_fixed_primitive_sites_pass_their_literal(self, site, primitive):
        """Sites with one fixed primitive pass exactly that literal (path 6a, 7, 1b)."""
        calls = _launch_sites()[site]
        assert calls
        for call in calls:
            kw = {k.arg: k.value for k in call.keywords if k.arg}
            value = kw["spawn_primitive"]
            assert isinstance(value, ast.Constant), f"{site}:{call.lineno}"
            assert value.value == primitive, f"{site}:{call.lineno}"

    def test_launched_from_is_never_a_ceiling_key(self):
        from test.test_launch_path_invariant import CEILING_KEYS

        assert "launched_from_terminal_id" not in CEILING_KEYS


# ---------------------------------------------------------------------------
# Replay harness: the real create_terminal over mocked tmux/provider/FIFO.


@pytest.fixture
def replay(isolated_memory_db, monkeypatch, tmp_path):
    """``await replay(kwargs)`` runs the real ``create_terminal`` and returns the terminal."""
    # #1658's journal (``cao_events``) writes to its own per-test file.
    monkeypatch.setattr(event_store, "DATABASE_FILE", tmp_path / "journal.sqlite")
    event_store.migrate()
    sessions: set = set()
    backend = MagicMock()
    backend.session_exists.side_effect = lambda name: name in sessions
    backend.session_exists_strict.side_effect = lambda name: name in sessions
    backend.create_session.side_effect = lambda name, *a, **k: sessions.add(name)
    backend.create_window.return_value = "w"
    ids = (f"{n:08x}" for n in itertools.count(1))
    names = (f"cao-s{n}" for n in itertools.count(1))
    provider = AsyncMock()
    provider.initialize.return_value = True
    provider.identity_verified = True
    provider_manager = MagicMock()
    provider_manager.create_provider.return_value = provider
    fifo_dir = MagicMock()
    fifo_dir.__truediv__ = MagicMock(return_value="fake.fifo")
    ts = "cli_agent_orchestrator.services.terminal_service"
    patches = [
        patch(f"{ts}.delete_terminals_by_session"),
        patch(f"{ts}.status_monitor"),
        patch(f"{ts}.fifo_manager"),
        patch(f"{ts}.FIFO_DIR", fifo_dir),
        patch(f"{ts}.provider_manager", provider_manager),
        patch("cli_agent_orchestrator.backends.registry._backend", backend),
        patch(f"{ts}.generate_window_name", side_effect=lambda *_: "w"),
        patch(f"{ts}.generate_session_name", side_effect=lambda *_: next(names)),
        patch(f"{ts}.generate_terminal_id", side_effect=lambda *_: next(ids)),
        patch(
            f"{ts}.agent_profiles.load_agent_profile",
            return_value=AgentProfile(name="developer", description="Developer"),
        ),
        patch(f"{ts}.require_kiro_agent_resolves", lambda *a, **k: None),
        # No kiro-cli in CI: report a v2-capable one, as the other launch tests do.
        patch(
            f"{ts}.probe_kiro_capabilities",
            MagicMock(
                return_value=KiroCapabilities(
                    version="2.32.0",
                    flags=frozenset({"--agent-engine", "--agent", "--trust-all-tools"}),
                    agent_engines=frozenset({"v2"}),
                )
            ),
        ),
    ]
    for p in patches:
        p.start()
    real_mark = terminal_service.mark_terminal_identity_verified
    monkeypatch.setattr(
        terminal_service, "mark_terminal_identity_verified", lambda tid: real_mark(tid) or True
    )

    async def _replay(kwargs: Dict[str, Any]):
        args = {k: kwargs[k] for k in LINEAGE_KWARGS if kwargs.get(k) is not None}
        args.setdefault("provider", "kiro_cli")
        args.setdefault("agent_profile", "developer")
        if args.get("provider") is None:
            args["provider"] = "kiro_cli"
        return await REAL_CREATE(**args)

    yield _replay
    for p in reversed(patches):
        p.stop()


def _edges() -> List[Dict[str, Any]]:
    return database.list_spawn_edges()


def _edge_of(terminal_id: str) -> Dict[str, Any]:
    rows = database.list_spawn_edges(terminal_id)
    assert len(rows) == 1, rows
    return rows[0]


def _created_parent(terminal_id: str) -> Dict[str, Any]:
    """The ``parent`` object of the one ``terminal.created`` event for ``terminal_id``."""
    rows = event_store.read(kinds=["terminal.created"], subject_id=terminal_id)["events"]
    assert len(rows) == 1, rows
    return rows[0]["payload"]


async def _supervisor(replay) -> str:
    """A live supervisor terminal (row + launch record + root edge)."""
    # A wide supervisor, so a bounded child's ceiling check has nothing to refuse.
    terminal = await replay(
        {"new_session": True, "spawn_primitive": "operator_launch", "allowed_tools": ["*"]}
    )
    return terminal.id


class _Capture:
    """An AsyncMock side effect that records the kwargs and returns a stub terminal."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, *args, **kwargs):
        from cli_agent_orchestrator.models.terminal import Terminal

        self.calls.append(kwargs)
        return Terminal(id="cap00001", name="w", provider="kiro_cli", session_name="cao-cap")


# ---------------------------------------------------------------------------
# One test per section 4.4 path.


@pytest.fixture
def api_client():
    from test.api.conftest import TestClientWithHost

    from cli_agent_orchestrator.api.main import app
    from cli_agent_orchestrator.plugins import PluginRegistry

    app.state.plugin_registry = PluginRegistry()
    # Only the captured launch kwargs matter; a stub result may fail the response model.
    return TestClientWithHost(app, raise_server_exceptions=False)


def _post_sessions_capture(api_client, *, params=None, json=None) -> Dict[str, Any]:
    """POST /sessions through the real session_service, capturing create_terminal."""
    capture = _Capture()
    with patch(
        "cli_agent_orchestrator.services.session_service.create_terminal",
        new=AsyncMock(side_effect=capture),
    ):
        resp = api_client.post(
            "/sessions", params={"agent_profile": "developer", **(params or {})}, json=json
        )
    assert resp.status_code in (200, 201), resp.text
    assert len(capture.calls) == 1
    return capture.calls[0]


class TestPaths:
    @pytest.mark.asyncio
    async def test_1_cao_launch_from_a_cao_terminal_records_the_shell_parent(
        self, replay, api_client
    ):
        sup = await _supervisor(replay)
        kwargs = _post_sessions_capture(api_client, json={"launched_from_terminal_id": sup})
        assert kwargs["spawn_primitive"] == "operator_launch"
        child = await replay(kwargs)
        edge = _edge_of(child.id)
        assert (edge["primitive"], edge["parent_source"]) == ("operator_launch", "shell_env")
        assert edge["parent_terminal_id"] == sup
        sup_edge = _edge_of(sup)
        assert edge["trace_id"] == sup_edge["trace_id"]
        assert edge["parent_span_id"] == sup_edge["span_id"]
        assert edge["parent_launch_id"] == database.get_launch_record(sup)["id"]
        # Lineage only: never a caller identity.
        assert database.get_terminal_metadata(child.id)["caller_id"] is None

    @pytest.mark.asyncio
    async def test_1_cao_launch_with_caller_id_records_the_creator(self, replay, api_client):
        sup = await _supervisor(replay)
        kwargs = _post_sessions_capture(
            api_client,
            params={"caller_id": sup},
            json={"launched_from_terminal_id": sup},
        )
        assert kwargs["caller_id"] == sup
        child = await replay(kwargs)
        assert database.get_terminal_metadata(child.id)["caller_id"] == sup
        assert _edge_of(child.id)["parent_source"] == "caller"

    @pytest.mark.asyncio
    async def test_1_cao_launch_caller_id_is_bounded_by_the_callers_ceiling(self, replay):
        from cli_agent_orchestrator.utils.delegation import DelegationCeilingError

        narrow = (
            await replay(
                {
                    "new_session": True,
                    "spawn_primitive": "operator_launch",
                    "allowed_tools": ["fs_read"],
                }
            )
        ).id
        with pytest.raises(DelegationCeilingError, match="execute_bash"):
            await replay(
                {"new_session": True, "caller_id": narrow, "allowed_tools": ["execute_bash"]}
            )

    @pytest.mark.asyncio
    async def test_1_cao_launch_caller_id_without_a_row_is_refused(self, replay):
        from cli_agent_orchestrator.cli.commands.launch import NO_CALLER_ROW_MARKER
        from cli_agent_orchestrator.utils.delegation import DelegationCeilingError

        with pytest.raises(DelegationCeilingError, match=NO_CALLER_ROW_MARKER):
            await replay({"new_session": True, "caller_id": "deadbeef"})

    @pytest.mark.asyncio
    async def test_1_cao_launch_caller_id_with_caller_ceiling_is_refused(self, replay):
        sup = await _supervisor(replay)
        with pytest.raises(ValueError, match="caller_ceiling is only accepted"):
            await replay({"new_session": True, "caller_id": sup, "caller_ceiling": ["fs_read"]})

    @pytest.mark.asyncio
    async def test_1_cao_launch_without_caller_id_records_no_creator(self, replay, api_client):
        kwargs = _post_sessions_capture(api_client)
        assert "caller_id" not in kwargs
        child = await replay(kwargs)
        assert database.get_terminal_metadata(child.id)["caller_id"] is None

    def test_1_cao_launch_cli_sends_its_shell_terminal_id(self, monkeypatch):
        from click.testing import CliRunner

        from cli_agent_orchestrator.cli.commands.launch import launch

        monkeypatch.setenv("CAO_TERMINAL_ID", "abcd1234")
        with (
            patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
            patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
            patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status"),
            patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server"),
        ):
            mock_post.return_value.json.return_value = {
                "session_name": "s",
                "id": "t",
                "name": "n",
            }
            result = CliRunner().invoke(launch, ["--agents", "developer", "--yolo"])
        assert result.exit_code == 0, result.output
        assert mock_post.call_args.kwargs["json"]["launched_from_terminal_id"] == "abcd1234"
        assert mock_post.call_args.kwargs["params"]["caller_id"] == "abcd1234"

    def test_1_cao_launch_cli_from_an_operator_shell_sends_no_caller_id(self, monkeypatch):
        from click.testing import CliRunner

        from cli_agent_orchestrator.cli.commands.launch import launch

        monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
        with (
            patch("cli_agent_orchestrator.cli.commands.launch.api_http.post") as mock_post,
            patch("cli_agent_orchestrator.cli.commands.launch.get_backend"),
            patch("cli_agent_orchestrator.cli.commands.launch.wait_until_terminal_status"),
            patch("cli_agent_orchestrator.cli.commands.launch.sync_backend_from_server"),
        ):
            mock_post.return_value.json.return_value = {
                "session_name": "s",
                "id": "t",
                "name": "n",
            }
            result = CliRunner().invoke(launch, ["--agents", "developer", "--yolo"])
        assert result.exit_code == 0, result.output
        assert "caller_id" not in mock_post.call_args.kwargs["params"]

    @pytest.mark.asyncio
    async def test_1c_ui_new_session_is_an_operator_root(self, replay, api_client):
        child = await replay(_post_sessions_capture(api_client))
        edge = _edge_of(child.id)
        assert (edge["primitive"], edge["parent_source"], edge["root_reason"]) == (
            "operator_launch",
            "root",
            "operator",
        )
        assert edge["parent_terminal_id"] is None and edge["parent_span_id"] is None

    @pytest.mark.asyncio
    async def test_1_unknown_shell_id_falls_to_root(self, replay, api_client):
        kwargs = _post_sessions_capture(api_client, json={"launched_from_terminal_id": "nope0000"})
        edge = _edge_of((await replay(kwargs)).id)
        assert (edge["parent_source"], edge["root_reason"]) == ("root", "operator")

    @pytest.mark.asyncio
    async def test_1b_memory_sidecar_hangs_under_the_primary(self, replay, api_client):
        primary = await _supervisor(replay)
        from cli_agent_orchestrator.models.terminal import Terminal

        sidecar_capture = _Capture()
        stub = Terminal(id=primary, name="w", provider="kiro_cli", session_name="cao-s1")
        with (
            patch(
                "cli_agent_orchestrator.api.main.session_service.create_session",
                new=AsyncMock(return_value=stub),
            ),
            patch(
                "cli_agent_orchestrator.api.main.terminal_service.create_terminal",
                new=AsyncMock(side_effect=sidecar_capture),
            ),
        ):
            api_client.post(
                "/sessions", params={"agent_profile": "developer", "memory_manager": "true"}
            )
        assert len(sidecar_capture.calls) == 1
        kwargs = sidecar_capture.calls[0]
        assert kwargs["spawn_primitive"] == "sidecar"
        sidecar = await replay({**kwargs, "session_name": "cao-s1"})
        edge = _edge_of(sidecar.id)
        assert (edge["primitive"], edge["parent_source"], edge["parent_terminal_id"]) == (
            "sidecar",
            "delegating",
            primary,
        )
        assert database.get_terminal_metadata(sidecar.id)["caller_id"] is None

    @pytest.mark.asyncio
    async def test_2_add_agent_is_an_operator_add_root(self, replay, api_client):
        sup = await _supervisor(replay)
        capture = _Capture()
        with patch(
            "cli_agent_orchestrator.api.main.terminal_service.create_terminal",
            new=AsyncMock(side_effect=capture),
        ):
            resp = api_client.post(
                "/sessions/cao-s1/terminals:operator", params={"agent_profile": "developer"}
            )
        assert resp.status_code in (200, 201), resp.text
        kwargs = capture.calls[0]
        assert kwargs["spawn_primitive"] == "operator_add"
        edge = _edge_of((await replay(kwargs)).id)
        assert (edge["primitive"], edge["root_reason"]) == ("operator_add", "operator")
        assert sup  # the session exists because the supervisor created it

    @pytest.mark.asyncio
    async def test_3a_blocking_handoff_hangs_under_the_supervisor(self, replay, api_client):
        sup = await _supervisor(replay)
        capture = _Capture()
        with patch(
            "cli_agent_orchestrator.api.main.run_agent_step", new=AsyncMock(side_effect=capture)
        ):
            api_client.post(
                "/terminals/run-step",
                json={
                    "provider": "kiro_cli",
                    "agent": "developer",
                    "prompt": "go",
                    "caller_id": sup,
                    "orchestration_type": "handoff",
                    "delegation_message": "go",
                },
            )
        kwargs = capture.calls[0]
        assert kwargs["spawn_primitive"] == "handoff"
        edge = _edge_of(
            (await replay({**kwargs, "agent_profile": kwargs["agent"], "new_session": True})).id
        )
        assert (edge["primitive"], edge["parent_source"], edge["parent_terminal_id"]) == (
            "handoff",
            "caller",
            sup,
        )

    @pytest.mark.asyncio
    async def test_3b_handoff_create_in_session_hangs_under_the_supervisor(
        self, replay, api_client
    ):
        sup = await _supervisor(replay)
        capture = _Capture()
        with (
            patch(
                "cli_agent_orchestrator.api.main.terminal_service.create_terminal",
                new=AsyncMock(side_effect=capture),
            ),
            patch("cli_agent_orchestrator.api.main._prepare_delegation", new=AsyncMock()),
        ):
            api_client.post(
                "/sessions/cao-s1/terminals",
                params={"agent_profile": "developer", "caller_id": sup},
                json={"delegation_message": "do it", "delegation_kind": "handoff"},
            )
        kwargs = capture.calls[0]
        assert kwargs["spawn_primitive"] == "handoff"
        edge = _edge_of((await replay(kwargs)).id)
        assert (edge["primitive"], edge["parent_source"]) == ("handoff", "caller")

    @pytest.mark.asyncio
    async def test_3c_remote_handoff_inbound_is_a_remote_root(self, replay, api_client):
        capture = _Capture()
        with patch(
            "cli_agent_orchestrator.api.main.run_agent_step", new=AsyncMock(side_effect=capture)
        ):
            api_client.post(
                "/terminals/run-step",
                json={
                    "provider": "kiro_cli",
                    "agent": "developer",
                    "prompt": "go",
                    "caller_ceiling": ["*"],
                },
            )
        kwargs = capture.calls[0]
        edge = _edge_of(
            (await replay({**kwargs, "agent_profile": kwargs["agent"], "new_session": True})).id
        )
        assert (edge["primitive"], edge["parent_source"], edge["root_reason"]) == (
            "remote_handoff",
            "root",
            "remote_inbound",
        )

    @pytest.mark.asyncio
    async def test_4a_assign_hangs_under_the_supervisor(self, replay, api_client):
        sup = await _supervisor(replay)
        capture = _Capture()
        with (
            patch(
                "cli_agent_orchestrator.api.main.terminal_service.create_terminal",
                new=AsyncMock(side_effect=capture),
            ),
            patch("cli_agent_orchestrator.api.main._prepare_delegation", new=AsyncMock()),
        ):
            api_client.post(
                "/sessions/cao-s1/terminals",
                params={"agent_profile": "developer", "caller_id": sup, "defer_init": "true"},
                json={"initial_message": "task", "initial_message_orchestration_type": "assign"},
            )
        kwargs = capture.calls[0]
        assert kwargs["spawn_primitive"] == "assign"
        edge = _edge_of((await replay(kwargs)).id)
        assert (edge["primitive"], edge["parent_source"], edge["parent_terminal_id"]) == (
            "assign",
            "caller",
            sup,
        )

    @pytest.mark.asyncio
    async def test_4b_remote_assign_inbound_is_a_remote_root(self, replay, api_client):
        kwargs = _post_sessions_capture(
            api_client,
            json={
                "caller_ceiling": ["*"],
                "initial_message": "task",
                "initial_message_orchestration_type": "assign",
            },
        )
        edge = _edge_of((await replay(kwargs)).id)
        assert (edge["primitive"], edge["root_reason"]) == ("remote_assign", "remote_inbound")

    def test_5_send_message_creates_no_terminal(self, monkeypatch):
        from cli_agent_orchestrator.utils import orchestration

        monkeypatch.setenv("CAO_TERMINAL_ID", "abcd1234")
        post = MagicMock()
        post.return_value.json.return_value = {"success": True}
        get = MagicMock()
        get.return_value.json.return_value = {"id": "efgh5678", "caller_id": None}
        monkeypatch.setattr(orchestration.requests, "post", post)
        monkeypatch.setattr(orchestration.requests, "get", get)
        orchestration._send_message_impl("efgh5678", "hello")
        urls = [str(c.args[0]) if c.args else str(c.kwargs.get("url")) for c in post.call_args_list]
        assert not any(u.endswith("/sessions") or "run-step" in u for u in urls), urls
        assert not any("/sessions/" in u and u.endswith("/terminals") for u in urls), urls

    @pytest.mark.asyncio
    async def test_6a_yaml_step_with_a_caller_hangs_under_it_and_its_run(self, replay):
        sup = await _supervisor(replay)
        capture = _Capture()
        with patch.object(terminal_service, "create_terminal", new=AsyncMock(side_effect=capture)):
            from cli_agent_orchestrator.services.agent_step import run_agent_step

            with pytest.raises(Exception):
                # The stub terminal fails the readiness wait; only the forward matters.
                await run_agent_step(
                    provider="kiro_cli",
                    agent="developer",
                    prompt="p",
                    env_vars={"CAO_WORKFLOW_RUN_ID": "run-1", "CAO_WORKFLOW_STEP_ID": "s"},
                    delegating_terminal_id=sup,
                    spawn_primitive="workflow_step",
                    ready_timeout=0.01,
                    timeout=0.01,
                )
        kwargs = {**capture.calls[0], "new_session": True}
        assert kwargs["spawn_primitive"] == "workflow_step"
        edge = _edge_of((await replay(kwargs)).id)
        assert (edge["primitive"], edge["parent_source"], edge["run_id"]) == (
            "workflow_step",
            "delegating",
            "run-1",
        )
        assert database.get_terminal_metadata(edge["terminal_id"])["caller_id"] is None

    @pytest.mark.asyncio
    async def test_6a_single_step_replay_joins_the_source_run_not_its_private_key(
        self, replay, monkeypatch
    ):
        """``replay_single_step`` -> ``run_agent_step`` -> ``create_terminal``, real code."""
        from cli_agent_orchestrator.services import agent_step

        created: List[Any] = []

        async def through_real_create(provider, agent_profile, **kwargs):
            kwargs.update(provider=provider, agent_profile=agent_profile)
            created.append(await replay(kwargs))
            raise RuntimeError("stop after the create")

        monkeypatch.setattr(terminal_service, "create_terminal", through_real_create)
        source = await replay(
            {
                "new_session": True,
                "env_vars": {"CAO_WORKFLOW_RUN_ID": "run-src", "CAO_WORKFLOW_STEP_ID": "s1"},
                "spawn_primitive": "workflow_step",
            }
        )
        private = "run-src-replay-0123456789abcdef"
        with pytest.raises(RuntimeError, match="stop after the create"):
            await agent_step.run_agent_step(
                provider="kiro_cli",
                agent="developer",
                prompt="p",
                env_vars={"CAO_WORKFLOW_RUN_ID": private, "CAO_WORKFLOW_STEP_ID": "s1"},
                spawn_primitive="workflow_step",
                lineage_run_id="run-src",
            )
        edge = _edge_of(created[0].id)
        assert (edge["parent_source"], edge["run_id"]) == ("workflow_run", "run-src")
        assert edge["trace_id"] == _edge_of(source.id)["trace_id"]
        # replay_single_step passing run_id as lineage_run_id: test_workflow_step_replay.py.

    @pytest.mark.asyncio
    async def test_6a_operator_started_run_hangs_under_the_run(self, replay):
        env = {"CAO_WORKFLOW_RUN_ID": "run-2", "CAO_WORKFLOW_STEP_ID": "s"}
        first = await replay(
            {"new_session": True, "env_vars": env, "spawn_primitive": "workflow_step"}
        )
        second = await replay(
            {"new_session": True, "env_vars": env, "spawn_primitive": "workflow_step"}
        )
        a, b = _edge_of(first.id), _edge_of(second.id)
        assert (a["parent_source"], a["parent_terminal_id"], a["run_id"]) == (
            "workflow_run",
            None,
            "run-2",
        )
        # Steps of one run share one trace.
        assert a["trace_id"] == b["trace_id"]

    @pytest.mark.asyncio
    async def test_6b_script_step_is_a_workflow_step(self, replay, api_client):
        sup = await _supervisor(replay)
        capture = _Capture()
        from cli_agent_orchestrator.decisions.owner import WORKFLOW_STEP

        with (
            patch(
                "cli_agent_orchestrator.api.main.run_agent_step", new=AsyncMock(side_effect=capture)
            ),
            patch("cli_agent_orchestrator.api.main.launch_owner", return_value=WORKFLOW_STEP),
            patch(
                "cli_agent_orchestrator.services.script_runner.step_delegating_terminal_id",
                return_value=sup,
            ),
            patch("cli_agent_orchestrator.services.script_runner.require_live_script_run"),
            patch("cli_agent_orchestrator.services.workflow_service.check_generation"),
            patch("cli_agent_orchestrator.api.main._prepare_delegation", new=AsyncMock()),
        ):
            api_client.post(
                "/terminals/run-step",
                json={
                    "provider": "kiro_cli",
                    "agent": "developer",
                    "prompt": "go",
                    "env_vars": {
                        "CAO_WORKFLOW_RUN_ID": "run-3",
                        "CAO_WORKFLOW_STEP_ID": "s",
                        "CAO_WORKFLOW_GENERATION": "1",
                    },
                },
            )
        kwargs = capture.calls[0]
        assert kwargs["spawn_primitive"] == "workflow_step"
        edge = _edge_of(
            (await replay({**kwargs, "agent_profile": kwargs["agent"], "new_session": True})).id
        )
        assert (edge["primitive"], edge["parent_source"], edge["run_id"]) == (
            "workflow_step",
            "delegating",
            "run-3",
        )

    @pytest.mark.asyncio
    async def test_7_scheduled_flow_is_a_flow_root(self, replay, tmp_path):
        from datetime import datetime

        from cli_agent_orchestrator.models.flow import Flow
        from cli_agent_orchestrator.services import flow_service

        flow_file = tmp_path / "f.md"
        flow_file.write_text(
            "---\nname: f\nschedule: '* * * * *'\nagent_profile: developer\n---\nhi\n"
        )
        flow = Flow(
            name="f",
            file_path=str(flow_file),
            schedule="* * * * *",
            agent_profile="developer",
            provider="kiro_cli",
            script="",
            enabled=True,
            next_run=datetime.now(),
        )
        capture = _Capture()
        with (
            patch.object(flow_service, "db_get_flow", return_value=flow),
            patch.object(flow_service, "db_update_flow_run_times"),
            patch.object(flow_service, "get_backend") as backend,
            patch.object(flow_service, "list_current_session_terminals", return_value=[]),
            patch.object(flow_service, "create_terminal", new=AsyncMock(side_effect=capture)),
            patch.object(flow_service, "send_input"),
        ):
            backend.return_value.session_exists.return_value = False
            assert await flow_service.execute_flow("f") is True
        kwargs = capture.calls[0]
        edge = _edge_of((await replay({**kwargs, "session_name": None})).id)
        assert (edge["primitive"], edge["root_reason"]) == ("scheduled_flow", "scheduled_flow")

    @pytest.mark.asyncio
    async def test_8_ops_mcp_launch_sends_the_shell_id_when_it_has_one(self, monkeypatch):
        from cli_agent_orchestrator.ops_mcp_server import server

        monkeypatch.setenv("CAO_TERMINAL_ID", "abcd1234")
        seen: Dict[str, Any] = {}

        def fake_request(method, path, **kwargs):
            seen.update(kwargs)
            return {"id": "t1", "session_name": "s"}, None

        monkeypatch.setattr(server, "_request_json", fake_request)
        await server._launch_session_impl(agent_profile="developer", session_name="cao-x")
        assert seen["json"]["launched_from_terminal_id"] == "abcd1234"


# ---------------------------------------------------------------------------
# Resolver, atomicity and replay rules.


class TestResolution:
    @pytest.mark.asyncio
    async def test_caller_beats_delegating_beats_run_beats_shell(self, replay):
        a = await _supervisor(replay)
        b = await _supervisor(replay)
        env = {"CAO_WORKFLOW_RUN_ID": "r"}
        cases = [
            ({"caller_id": a, "delegating_terminal_id": b, "env_vars": env}, "caller", a),
            (
                {"delegating_terminal_id": b, "env_vars": env, "launched_from_terminal_id": a},
                "delegating",
                b,
            ),
            ({"env_vars": env, "launched_from_terminal_id": a}, "workflow_run", None),
            ({"launched_from_terminal_id": a}, "shell_env", a),
            ({}, "root", None),
        ]
        for extra, source, parent in cases:
            child = await replay({"new_session": True, "spawn_primitive": "handoff", **extra})
            edge = _edge_of(child.id)
            assert (edge["parent_source"], edge["parent_terminal_id"]) == (source, parent), extra
            assert edge["run_id"] == extra.get("env_vars", {}).get("CAO_WORKFLOW_RUN_ID")
        assert _edge_of(child.id)["root_reason"] == "unknown"

    @pytest.mark.asyncio
    async def test_caller_ceiling_beats_the_operator_primitive_for_the_root_reason(self, replay):
        """A remote operator-shaped create has no local operator: remote_inbound."""
        child = await replay(
            {"new_session": True, "spawn_primitive": "operator_launch", "caller_ceiling": ["*"]}
        )
        edge = _edge_of(child.id)
        assert (edge["primitive"], edge["parent_source"], edge["root_reason"]) == (
            "operator_launch",
            "root",
            "remote_inbound",
        )

    @pytest.mark.asyncio
    async def test_unknown_primitive_fails_closed(self, replay):
        child = await replay({"new_session": True, "spawn_primitive": "teleport"})
        assert _edge_of(child.id)["primitive"] == "unknown"

    @pytest.mark.asyncio
    async def test_resolver_error_records_a_root_and_the_launch_succeeds(self, replay):
        with patch.object(
            terminal_service, "db_get_spawn_parent_info", side_effect=RuntimeError("boom")
        ):
            child = await replay(
                {
                    "new_session": True,
                    "spawn_primitive": "handoff",
                    "launched_from_terminal_id": "x",
                }
            )
        edge = _edge_of(child.id)
        assert (edge["parent_source"], edge["root_reason"]) == ("root", "unknown")

    @pytest.mark.asyncio
    async def test_edge_insert_failure_keeps_the_launch_record_and_the_launch(self, replay, caplog):
        with patch.object(database, "SpawnEdgeModel", side_effect=RuntimeError("edge down")):
            child = await replay({"new_session": True, "spawn_primitive": "operator_launch"})
        assert child.id
        assert database.get_launch_record(child.id) is not None
        assert database.list_spawn_edges(child.id) == []
        assert "Spawn edge insert failed" in caplog.text
        assert "Launch record create failed" not in caplog.text

    @pytest.mark.asyncio
    async def test_one_edge_per_launch_even_when_an_id_is_reused(self, replay):
        sup = await _supervisor(replay)
        terminal_service._finalize_launch_best_effort(sup, end_reason="deleted")
        database.delete_terminal(sup, end_reason="deleted")
        with patch.object(terminal_service, "generate_terminal_id", return_value=sup):
            await replay({"new_session": True, "spawn_primitive": "operator_launch"})
        rows = database.list_spawn_edges(sup)
        assert len(rows) == 2
        assert len({r["launch_id"] for r in rows}) == 2

    @pytest.mark.asyncio
    async def test_a_reused_id_whose_launch_failed_to_record_lends_no_stale_lineage(self, replay):
        """Reuse + edge-insert failure: the child gets no launch or trace of the OLD incarnation.

        The new launch record still commits (savepoint), so the parent's current
        launch is the NEW record, which has no edge and so no trace.
        """
        sup = await _supervisor(replay)
        old = _edge_of(sup)
        terminal_service._finalize_launch_best_effort(sup, end_reason="deleted")
        database.delete_terminal(sup, end_reason="deleted")
        with (
            patch.object(terminal_service, "generate_terminal_id", return_value=sup),
            patch.object(database, "SpawnEdgeModel", side_effect=RuntimeError("edge down")),
        ):
            await replay(
                {"new_session": True, "spawn_primitive": "operator_launch", "allowed_tools": ["*"]}
            )
        info = database.get_spawn_parent_info(sup)
        assert info.terminal_exists is True
        new_launch = database.get_launch_record(sup)
        assert new_launch is not None
        assert info.launch_id == new_launch["id"] != old["launch_id"]
        assert (info.trace_id, info.span_id) == (None, None)
        child = await replay({"new_session": True, "caller_id": sup, "spawn_primitive": "assign"})
        edge = _edge_of(child.id)
        assert edge["parent_terminal_id"] == sup
        assert edge["parent_launch_id"] == new_launch["id"]
        assert edge["trace_id"] != old["trace_id"]
        assert edge["parent_span_id"] is None

    @pytest.mark.asyncio
    async def test_a_live_reused_id_resolves_its_current_launch(self, replay):
        sup = await _supervisor(replay)
        terminal_service._finalize_launch_best_effort(sup, end_reason="deleted")
        database.delete_terminal(sup, end_reason="deleted")
        with patch.object(terminal_service, "generate_terminal_id", return_value=sup):
            await replay({"new_session": True, "spawn_primitive": "operator_launch"})
        current = database.list_spawn_edges(sup)[-1]
        info = database.get_spawn_parent_info(sup)
        assert (info.launch_id, info.trace_id, info.span_id) == (
            current["launch_id"],
            current["trace_id"],
            current["span_id"],
        )


class TestTeamSample:
    """A team with one handoff and one assign: edges, and the journal's parents.

    Also the source of the stored-row sample in the design doc: run with
    ``CAO_DUMP_DATA_FOUNDATION_SAMPLE=1 -s`` to print the rows.
    """

    @pytest.mark.asyncio
    async def test_team_rows(self, replay):
        import json
        import os

        sup = await replay(
            {"new_session": True, "spawn_primitive": "operator_launch", "allowed_tools": ["*"]}
        )
        worker = await replay(
            {"session_name": sup.session_name, "caller_id": sup.id, "spawn_primitive": "handoff"}
        )
        helper = await replay(
            {"session_name": sup.session_name, "caller_id": sup.id, "spawn_primitive": "assign"}
        )
        edges = database.list_spawn_edges()
        assert [(e["terminal_id"], e["primitive"], e["parent_terminal_id"]) for e in edges] == [
            (sup.id, "operator_launch", None),
            (worker.id, "handoff", sup.id),
            (helper.id, "assign", sup.id),
        ]
        assert len({e["trace_id"] for e in edges}) == 1
        events = event_store.read(kinds=["terminal.created"])["events"]
        assert [e["subject_id"] for e in events] == [sup.id, worker.id, helper.id]
        if os.environ.get("CAO_DUMP_DATA_FOUNDATION_SAMPLE"):
            for e in edges:
                print("EDGE", json.dumps(e, default=str))
            for ev in events:
                print("EVENT", json.dumps(ev, default=str))


class TestTerminalCreatedParent:
    """terminal.created (#1658's journal) carries the resolved parent as ``parent``."""

    @pytest.mark.asyncio
    async def test_cao_launch_with_no_caller_names_its_shell_parent(self, replay):
        sup = await _supervisor(replay)
        child = await replay(
            {
                "new_session": True,
                "spawn_primitive": "operator_launch",
                "launched_from_terminal_id": sup,
            }
        )
        payload = _created_parent(child.id)
        assert payload["caller_id"] is None
        edge = _edge_of(child.id)
        assert payload["parent"] == {
            "version": 1,
            "terminal_id": sup,
            "launch_id": edge["parent_launch_id"],
            "run_id": None,
            "primitive": "operator_launch",
            "source": "shell_env",
            "launch_uid": database.get_launch_record(sup)["launch_uid"],
        }
        assert edge["parent_launch_id"] is not None
        assert payload["parent"]["launch_uid"]

    @pytest.mark.asyncio
    async def test_workflow_step_with_no_caller_names_its_run(self, replay):
        """An operator-started run's step: no caller, no delegating terminal -> workflow_run."""
        child = await replay(
            {
                "new_session": True,
                "spawn_primitive": "workflow_step",
                "env_vars": {"CAO_WORKFLOW_RUN_ID": "run-parent-1"},
            }
        )
        payload = _created_parent(child.id)
        assert payload["caller_id"] is None
        edge = _edge_of(child.id)
        assert (edge["parent_source"], edge["run_id"]) == ("workflow_run", "run-parent-1")
        assert payload["parent"] == {
            "version": 1,
            "terminal_id": None,
            "launch_id": None,
            "run_id": "run-parent-1",
            "primitive": "workflow_step",
            "source": "workflow_run",
            "launch_uid": None,
        }

    @pytest.mark.asyncio
    async def test_a_root_has_a_null_parent_terminal(self, replay):
        child = await replay({"new_session": True, "spawn_primitive": "operator_launch"})
        payload = _created_parent(child.id)
        parent = payload["parent"]
        assert (parent["terminal_id"], parent["launch_id"], parent["source"]) == (
            None,
            None,
            "root",
        )
        assert parent["launch_uid"] is None
        assert payload["launch_uid"] == child.launch_uid

    @pytest.mark.asyncio
    async def test_a_reused_terminal_id_keeps_its_two_launches_apart(self, replay):
        """created/ended pair on launch_uid; a child names the parent launch it really had."""
        options = {"new_session": True, "spawn_primitive": "operator_launch"}
        sup = await _supervisor(replay)
        uids, children = [], []
        for _ in range(2):
            uids.append(database.get_terminal_metadata(sup)["launch_uid"])
            child = await replay(
                {"new_session": True, "caller_id": sup, "spawn_primitive": "assign"}
            )
            children.append(_created_parent(child.id)["parent"]["launch_uid"])
            database.delete_terminal(sup, end_reason="deleted")
            if len(uids) == 1:
                with patch.object(terminal_service, "generate_terminal_id", return_value=sup):
                    await replay({**options, "allowed_tools": ["*"]})
        assert len(set(uids)) == 2 and all(uids)
        assert children == uids
        events = event_store.read(subject_id=sup)["events"]
        assert [(e["kind"], e["payload"]["launch_uid"]) for e in events] == [
            ("terminal.created", uids[0]),
            ("terminal.ended", uids[0]),
            ("terminal.created", uids[1]),
            ("terminal.ended", uids[1]),
        ]

    @pytest.mark.asyncio
    async def test_a_parent_from_before_launch_ids_is_null(self, replay):
        """The parent's launch is known, but it was recorded without a launch_uid."""
        database.create_terminal("0ld00001", "cao-old", "w", "codex", allowed_tools=["*"])
        database.create_launch_record("0ld00001", "cao-old", "codex", None, None, None, None)
        child = await replay(
            {"new_session": True, "caller_id": "0ld00001", "spawn_primitive": "assign"}
        )
        parent = _created_parent(child.id)["parent"]
        assert parent["launch_id"] == database.get_launch_record("0ld00001")["id"]
        assert parent["launch_uid"] is None

    def test_the_payload_schema_accepts_parent_and_rejects_unknown_fields(self):
        from cli_agent_orchestrator.models.event_store import validate_payload

        ok = {
            "caller_id": None,
            "parent": {
                "version": 1,
                "terminal_id": None,
                "launch_id": None,
                "run_id": None,
                "primitive": "operator_launch",
                "source": "root",
            },
        }
        assert validate_payload("terminal.created", ok) == ok
        assert validate_payload("terminal.created", {"caller_id": None}) == {"caller_id": None}
        assert validate_payload("terminal.ended", {"reason": "deleted"}) == {"reason": "deleted"}
        for uid in ("launch-1", None):
            new = {**ok, "launch_uid": uid, "parent": {**ok["parent"], "launch_uid": uid}}
            assert validate_payload("terminal.created", new) == new
            ended = {"reason": "deleted", "launch_uid": uid}
            assert validate_payload("terminal.ended", ended) == ended
        with pytest.raises(ValueError):
            validate_payload(
                "terminal.created",
                {"caller_id": None, "parent": {**ok["parent"], "extra": 1}},
            )
        with pytest.raises(ValueError):
            validate_payload(
                "terminal.created", {"caller_id": None, "parent": {**ok["parent"], "version": 2}}
            )
