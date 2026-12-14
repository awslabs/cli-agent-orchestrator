"""An unfinished waiting-label request cannot write into the next test."""

import threading

import pytest

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.services import delegation_callback_service as labels


class RecordingBackend:
    def __init__(self):
        self.calls = []
        self.called = threading.Event()

    def set_waiting_counts(self, counts, *, complete=False):
        self.calls.append((counts, complete))
        self.called.set()


def test_an_earlier_request_cannot_write_into_a_later_phase(monkeypatch, request):
    started = threading.Event()
    release = threading.Event()

    class BlockingBackend:
        def set_waiting_counts(self, counts, *, complete=False):
            started.set()
            assert release.wait(10)

    monkeypatch.setattr(labels, "list_open_edges_out_of", lambda caller: [])
    registry.set_backend(BlockingBackend())
    labels.refresh_waiting_labels(["first"])
    assert started.wait(5)
    old_publisher = labels._publisher
    labels.refresh_waiting_labels(["second"])
    try:
        reset = request.getfixturevalue("_isolate_waiting_label_publisher")
    except pytest.FixtureLookupError:
        reset = lambda: None
    reset()
    backend = RecordingBackend()
    registry.set_backend(backend)
    release.set()
    assert old_publisher.flush(5)
    old_publisher.stop()
    assert backend.calls == []
