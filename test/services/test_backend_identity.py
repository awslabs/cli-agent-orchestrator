"""Rebinding a stored native id onto the current backend (#1565)."""

from cli_agent_orchestrator.services.backend_identity import (
    bind_stored_native_terminal_id,
    recorded_native_terminal_id,
)


def test_bind_remembers_only_a_stored_native_id(monkeypatch):
    remembered = []

    class Backend:
        def remember_native_terminal_id(self, terminal_id, native_id):
            remembered.append((terminal_id, native_id))

    monkeypatch.setattr("cli_agent_orchestrator.backends.registry.get_backend", lambda: Backend())
    monkeypatch.setattr(
        "cli_agent_orchestrator.clients.database.get_terminal_backend_native_id",
        lambda tid: "term_66175f330cb691" if tid == "abcd1234" else None,
    )

    bind_stored_native_terminal_id("abcd1234")
    bind_stored_native_terminal_id("missing")
    bind_stored_native_terminal_id("")

    assert remembered == [("abcd1234", "term_66175f330cb691")]


def test_recorded_native_id_keeps_only_a_real_string(monkeypatch):
    class Backend:
        def __init__(self, value):
            self.value = value

        def native_terminal_id(self, terminal_id):
            return self.value

    def use(value):
        monkeypatch.setattr(
            "cli_agent_orchestrator.backends.registry.get_backend",
            lambda: Backend(value),
        )
        return recorded_native_terminal_id("abcd1234")

    assert use("term_66175f330cb691") == "term_66175f330cb691"
    assert use("  term_abc  ") == "term_abc"
    assert use("") is None
    assert use("   ") is None
    assert use(None) is None
    assert use(object()) is None
    assert recorded_native_terminal_id("") is None


def test_recorded_native_id_skips_backends_without_the_method(monkeypatch):
    class DuckBackend:
        pass

    monkeypatch.setattr(
        "cli_agent_orchestrator.backends.registry.get_backend",
        lambda: DuckBackend(),
    )
    assert recorded_native_terminal_id("abcd1234") is None
