"""Rebinding a stored native id onto the current backend (#1565)."""

from cli_agent_orchestrator.services.backend_identity import (
    bind_stored_native_terminal_id,
    forget_bound_native_terminal_id,
    herdr_lacks_recorded_id,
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


def test_herdr_lacks_recorded_id_only_for_a_native_id_backend_without_an_id(monkeypatch):
    class NativeIdBackend:
        def __init__(self, value):
            self.value = value

        def requires_native_id(self):
            return True

        def native_terminal_id(self, terminal_id):
            return self.value

    class OtherBackend:
        def native_terminal_id(self, terminal_id):
            return None

    monkeypatch.setattr(
        "cli_agent_orchestrator.backends.registry.get_backend",
        lambda: NativeIdBackend(None),
    )
    assert herdr_lacks_recorded_id("abcd1234") is True
    monkeypatch.setattr(
        "cli_agent_orchestrator.backends.registry.get_backend",
        lambda: NativeIdBackend("term_abc"),
    )
    assert herdr_lacks_recorded_id("abcd1234") is False
    monkeypatch.setattr(
        "cli_agent_orchestrator.backends.registry.get_backend",
        lambda: OtherBackend(),
    )
    assert herdr_lacks_recorded_id("abcd1234") is False
    assert herdr_lacks_recorded_id("") is False


def test_herdr_lacks_recorded_id_uses_the_capability_not_the_class_name(monkeypatch):
    """A subclass of HerdrBackend keeps the native-id contract."""
    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

    class RenamedHerdr(HerdrBackend):
        pass

    monkeypatch.setattr(
        "cli_agent_orchestrator.backends.registry.get_backend",
        lambda: RenamedHerdr.__new__(RenamedHerdr),
    )
    assert herdr_lacks_recorded_id("abcd1234") is True


def test_forget_bound_native_id_calls_backend_when_present(monkeypatch):
    forgotten = []

    class Backend:
        def forget_native_terminal_id(self, terminal_id):
            forgotten.append(terminal_id)

    monkeypatch.setattr(
        "cli_agent_orchestrator.backends.registry.get_backend",
        lambda: Backend(),
    )
    forget_bound_native_terminal_id("abcd1234")
    forget_bound_native_terminal_id("")
    assert forgotten == ["abcd1234"]
