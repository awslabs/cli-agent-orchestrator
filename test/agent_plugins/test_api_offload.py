"""Plugin HTTP operations must not run on the event loop.

Reproduced by review on #584: the plugin endpoints were ``async def`` but ran the
synchronous resolve/validate/publish/refresh pipeline inline. A git source can
block in ``subprocess.run`` for up to 300 seconds and a large local source blocks
in ``copytree``; for that whole window the server serves no health or session
request and runs no status or inbox task.

Two independent assertions, because each catches something the other does not:

* **Thread identity** — the blocking callable must execute on a *different*
  thread from the coroutine that scheduled it. Deterministic, no timing.
* **Loop responsiveness** — a second request must complete *while* a slow plugin
  operation is still in flight. This is the property an operator actually cares
  about, and it is asserted against the real ASGI app.

Both are mutation-verified: reverting the ``asyncio.to_thread`` offload fails
them.

The thread-identity tests sample both threads in the **same request** and compare
the ``threading.Thread`` objects, which the test keeps alive, never
``threading.get_ident()`` values (#1735). A ``TestClient`` used without ``with`` starts
a fresh event-loop thread for every request and stops it when the request ends, and
the OS may hand a finished thread's identifier to a thread started later. An ident
taken from one request can therefore equal the ident of the worker of the next, and
the old "worker != loop" assertion failed at random in CI. The old test was not
reproduced locally by chance; a separate script that repeated the two requests saw the
idents match in about 3 of 1000 pairs. Two live threads are always two objects.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from .conftest import build_plugin


@dataclass
class Sampled:
    """The two threads of one request: the event loop's, and the one that ran the work.

    Holds ``Thread`` objects, not idents. An object that is referenced here stays
    alive and distinct, and ``is`` cannot be fooled by a recycled identifier.
    """

    loop: Optional[threading.Thread] = None
    worker: Optional[threading.Thread] = None


class _SamplesTheLoopThread:
    """An ASGI wrapper that records the loop thread of each HTTP request, in the request.

    An ASGI application is awaited on the event loop, so the thread it runs on IS the
    loop thread of this very request. It adds nothing to the app under test.
    """

    def __init__(self, app, sampled: Sampled) -> None:
        self._app = app
        self._sampled = sampled

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            self._sampled.loop = threading.current_thread()
        await self._app(scope, receive, send)


@dataclass
class Offload:
    client: TestClient
    sampled: Sampled


@pytest.fixture
def offload_client(tmp_path, monkeypatch):
    plugins_dir = tmp_path / "agent-plugins"
    data_dir = tmp_path / "agent-plugin-data"
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()

    monkeypatch.setattr("cli_agent_orchestrator.agent_plugins.store.AGENT_PLUGINS_DIR", plugins_dir)
    monkeypatch.setattr(
        "cli_agent_orchestrator.agent_plugins.store.AGENT_PLUGIN_DATA_DIR", data_dir
    )
    monkeypatch.setattr("cli_agent_orchestrator.agent_plugins.projection.SKILLS_DIR", skills_dir)
    monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skills_dir)
    monkeypatch.setattr(
        "cli_agent_orchestrator.agent_plugins.installer._refresh_agent_artifacts", lambda: None
    )

    from cli_agent_orchestrator.api.main import app

    sampled = Sampled()
    client = TestClient(_SamplesTheLoopThread(app, sampled), base_url="http://localhost")
    return Offload(client=client, sampled=sampled)


class TestBlockingWorkLeavesTheEventLoopThread:
    """The pipeline must run on a worker thread, not the loop's own thread."""

    def _probe_the_worker(self, monkeypatch, target: str, sampled: Sampled) -> None:
        """Replace ``target`` with a function that records the thread it runs on.

        The loop thread is recorded by the ASGI wrapper in the same request, so the two
        samples come from one request, one event loop and two threads that are alive
        together. Comparing them needs no sleeps and cannot flake.
        """

        def probe_target(*args, **kwargs):
            sampled.worker = threading.current_thread()
            raise RuntimeError("stop here — thread identity is all this test needs")

        monkeypatch.setattr(target, probe_target)

    @staticmethod
    def _assert_offloaded(sampled: Sampled, what: str) -> None:
        assert sampled.loop is not None, "the request never reached the app, so nothing was proven"
        assert sampled.worker is not None, f"{what} never reached the blocking call"
        assert sampled.worker is not sampled.loop, f"{what} ran on the event loop thread"

    def test_install_runs_off_the_loop_thread(self, offload_client, monkeypatch, tmp_path):
        self._probe_the_worker(
            monkeypatch,
            "cli_agent_orchestrator.agent_plugins.installer.install",
            offload_client.sampled,
        )
        pkg = build_plugin(tmp_path / "pkg", name="demo", skills=("alpha",))

        offload_client.client.post("/plugins", json={"source": str(pkg)})

        self._assert_offloaded(offload_client.sampled, "install")

    def test_validate_runs_off_the_loop_thread(self, offload_client, monkeypatch, tmp_path):
        self._probe_the_worker(
            monkeypatch,
            "cli_agent_orchestrator.agent_plugins.installer.validate_source",
            offload_client.sampled,
        )
        pkg = build_plugin(tmp_path / "pkg2", name="demo", skills=("alpha",))

        offload_client.client.post("/plugins/validate", json={"source": str(pkg)})

        self._assert_offloaded(offload_client.sampled, "validate")

    def test_uninstall_runs_off_the_loop_thread(self, offload_client, monkeypatch):
        self._probe_the_worker(
            monkeypatch,
            "cli_agent_orchestrator.agent_plugins.installer.uninstall",
            offload_client.sampled,
        )

        offload_client.client.delete("/plugins/demo")

        self._assert_offloaded(offload_client.sampled, "uninstall")


@pytest.mark.asyncio
async def test_the_loop_still_serves_requests_during_a_slow_plugin_install(
    tmp_path, monkeypatch
) -> None:
    """A slow install must not freeze the orchestrator.

    The reviewer's concrete complaint: during a 300s git clone "the server loop
    cannot service health/session requests or run status and inbox tasks".

    Asserted by **wall clock**, not by a timeout. A frozen event loop cannot run
    its own timer callbacks, so `asyncio.wait_for` around the probe request would
    be unenforceable in exactly the failure mode under test — it would sit
    blocked, then succeed once the block ended, and pass. Measuring elapsed time
    across the whole interaction is the assertion that actually discriminates:
    with the work on a worker thread the probe returns in milliseconds; with the
    work inline the probe cannot return until the block has run its full course.
    """
    plugins_dir = tmp_path / "agent-plugins"
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    monkeypatch.setattr("cli_agent_orchestrator.agent_plugins.store.AGENT_PLUGINS_DIR", plugins_dir)
    monkeypatch.setattr(
        "cli_agent_orchestrator.agent_plugins.store.AGENT_PLUGIN_DATA_DIR",
        tmp_path / "agent-plugin-data",
    )
    monkeypatch.setattr("cli_agent_orchestrator.agent_plugins.projection.SKILLS_DIR", skills_dir)
    monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skills_dir)

    BLOCK_SECONDS = 6.0
    released = threading.Event()
    entered = threading.Event()

    def slow_install(*args, **kwargs):
        entered.set()
        # Blocks the calling thread, exactly as `subprocess.run`/`copytree` do.
        released.wait(timeout=BLOCK_SECONDS)
        raise RuntimeError("released")

    monkeypatch.setattr("cli_agent_orchestrator.agent_plugins.installer.install", slow_install)

    from cli_agent_orchestrator.api.main import app

    pkg = build_plugin(tmp_path / "pkg", name="demo", skills=("alpha",))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        started = time.monotonic()
        install_task = asyncio.create_task(client.post("/plugins", json={"source": str(pkg)}))

        # Wait for the blocking call to be genuinely in flight. When the work is
        # offloaded the loop is free, so this settles in milliseconds. When it is
        # inline this loop cannot run at all until the block has finished — which
        # is precisely what the elapsed-time assertion below then catches.
        for _ in range(300):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set(), "the slow install never started, so nothing was proven"

        probe = await client.get("/plugins")
        elapsed = time.monotonic() - started

        assert probe.status_code == 200
        # Served promptly => the block was not on the loop. Comfortably below
        # BLOCK_SECONDS so a slow CI machine cannot flake it, yet far below what
        # an inline block costs.
        assert elapsed < BLOCK_SECONDS / 2, (
            f"the event loop was blocked for {elapsed:.2f}s during a plugin install; "
            f"plugin work is not running off the loop"
        )

        released.set()
        # The handler maps the raised error to a 500 rather than propagating it,
        # so the task resolves to a response.
        install_response = await install_task
        assert install_response.status_code == 500
