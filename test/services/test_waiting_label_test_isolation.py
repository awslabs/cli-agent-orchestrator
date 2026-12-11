"""An unfinished waiting-label request cannot write into the next test."""

import os
import threading

import pytest

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.services import delegation_callback_service as labels

pytestmark = pytest.mark.skipif(
    "PYTEST_XDIST_WORKER" in os.environ, reason="ordered tests require one process"
)

started = threading.Event()
release = threading.Event()
old_publisher = None


class BlockingBackend:
    def set_waiting_counts(self, counts, *, complete=False):
        started.set()
        assert release.wait(10)


class RecordingBackend:
    def __init__(self):
        self.calls = []
        self.called = threading.Event()

    def set_waiting_counts(self, counts, *, complete=False):
        self.calls.append((counts, complete))
        self.called.set()


@pytest.mark.xdist_group("waiting-label-test-isolation")
def test_01_queue_a_write_that_cannot_finish(monkeypatch):
    global old_publisher
    started.clear()
    release.clear()
    monkeypatch.setattr(labels, "list_open_edges_out_of", lambda caller: [])
    registry.set_backend(BlockingBackend())
    labels.refresh_waiting_labels(["first"])
    assert started.wait(5)
    old_publisher = labels._publisher
    labels.refresh_waiting_labels(["second"])


@pytest.mark.xdist_group("waiting-label-test-isolation")
def test_02_old_write_cannot_reach_this_tests_backend():
    assert old_publisher is not None
    backend = RecordingBackend()
    registry.set_backend(backend)
    release.set()
    backend.called.wait(1)
    old_publisher.stop()
    assert backend.calls == []
