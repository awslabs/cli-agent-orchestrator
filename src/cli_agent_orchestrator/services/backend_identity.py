"""Restore a stored backend-native terminal identity before an exact-id probe."""

from typing import Optional


def recorded_native_terminal_id(terminal_id: str) -> Optional[str]:
    """Return the backend's native id for ``terminal_id`` when it is a real string.

    Only a non-empty string is persisted. A missing or non-string answer
    (including a test double that returns another mock) is stored as absent,
    so the registry row is still written (#1565).
    """
    if not terminal_id:
        return None
    from cli_agent_orchestrator.backends.registry import get_backend

    # Duck-typed test backends (and any other object that is not a
    # TerminalBackend) may have no such method. Treat that as "no id".
    lookup = getattr(get_backend(), "native_terminal_id", None)
    native_id = lookup(str(terminal_id)) if callable(lookup) else None
    if not isinstance(native_id, str):
        return None
    native_id = native_id.strip()
    return native_id or None


def bind_stored_native_terminal_id(terminal_id: str) -> None:
    """Tell the current backend the stored native id for ``terminal_id``, if any.

    Herdr identifies live panes by its own ``terminal_id`` (``term_…``), which
    CAO records at create time. After a cao-server restart the in-process map
    is empty; this reloads the stored id so ``cleanup_terminal_exact`` can
    still return STILL_PRESENT for a live pane (#1565).
    """
    if not terminal_id:
        return
    from cli_agent_orchestrator.backends.registry import get_backend
    from cli_agent_orchestrator.clients.database import get_terminal_backend_native_id

    native_id = get_terminal_backend_native_id(str(terminal_id))
    if native_id:
        get_backend().remember_native_terminal_id(str(terminal_id), native_id)


def herdr_lacks_recorded_id(terminal_id: str) -> bool:
    """True when the live backend requires a native id and this terminal has none.

    A herdr snapshot never carries the CAO id, so without the id recorded at
    create the probe cannot prove absence. That missing id is permanent for a
    terminal created before the upgrade. A caller that fails the whole session
    on ``UNKNOWN`` must skip the row instead of raising.
    """
    if not terminal_id:
        return False
    from cli_agent_orchestrator.backends.registry import get_backend

    backend = get_backend()
    # Only a real boolean True counts: an unconfigured test double returns a
    # truthy mock from the capability method.
    if getattr(backend, "requires_native_id", lambda: False)() is not True:
        return False
    native_id = backend.native_terminal_id(str(terminal_id))
    return not isinstance(native_id, str) or not native_id.strip()


def forget_bound_native_terminal_id(terminal_id: str) -> None:
    """Drop the in-process native-id pair after the terminal is torn down."""
    if not terminal_id:
        return
    from cli_agent_orchestrator.backends.registry import get_backend

    forget = getattr(get_backend(), "forget_native_terminal_id", None)
    if callable(forget):
        forget(str(terminal_id))
