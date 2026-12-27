"""Every backend accepts what the base contract says callers may pass (#2058).

A merge brought callers that pass ``extra_labels`` and ``pre_write_hook``; the
remote backend, written before them, raised TypeError on every launch. This
compares each concrete backend's methods with ``TerminalBackend``'s, so a
parameter added to the base fails here, not in a launch.
"""

import inspect

import pytest

from cli_agent_orchestrator.backends.base import TerminalBackend
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.backends.remote_backend import RemoteBackend
from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend

BACKENDS = [TmuxBackend, HerdrBackend, HerdrAppBackend, RemoteBackend]


def _base_methods():
    for name, member in vars(TerminalBackend).items():
        if name.startswith("_") or not inspect.isfunction(member):
            continue
        yield name, inspect.signature(member)


_POSITIONAL = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)


def _position(signature: inspect.Signature, name: str):
    names = [p.name for p in signature.parameters.values() if p.kind in _POSITIONAL]
    return names.index(name) if name in names else None


def _accepts(
    base: inspect.Signature, signature: inspect.Signature, parameter: inspect.Parameter
) -> bool:
    """Whether every call the base allows for ``parameter`` binds here too."""
    params = signature.parameters
    kinds = {p.kind for p in params.values()}
    theirs = params.get(parameter.name)
    if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
        if theirs is not None:
            return theirs.kind in (
                inspect.Parameter.KEYWORD_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        return inspect.Parameter.VAR_KEYWORD in kinds
    # Positional or keyword: callers pass it either way (create_window's are
    # passed by position up to window_shell), so it must keep its kind and place.
    if theirs is not None:
        return theirs.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD and _position(
            signature, parameter.name
        ) == _position(base, parameter.name)
    return {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD} <= kinds


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda b: b.__name__)
def test_every_backend_accepts_every_base_parameter(backend):
    missing = []
    for name, base_signature in _base_methods():
        signature = inspect.signature(getattr(backend, name))
        for parameter in list(base_signature.parameters.values())[1:]:  # past self
            if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if not _accepts(base_signature, signature, parameter):
                missing.append(f"{name}({parameter.name})")
    assert not missing, f"{backend.__name__} does not accept: {', '.join(missing)}"


def test_the_guard_holds_a_positional_parameter_to_its_kind_and_place():
    def base(self, a, b=None, *, c=None): ...

    def same(self, a, b=None, *, c=None): ...

    def made_keyword_only(self, a, *, b=None, c=None): ...

    def moved(self, b=None, a=None, *, c=None): ...

    def catch_all(self, *args, **kwargs): ...

    def keywords_only(self, **kwargs): ...

    sig = inspect.signature
    b, c = sig(base).parameters["b"], sig(base).parameters["c"]
    assert _accepts(sig(base), sig(same), b) and _accepts(sig(base), sig(same), c)
    assert not _accepts(sig(base), sig(made_keyword_only), b)
    assert not _accepts(sig(base), sig(moved), b)
    assert _accepts(sig(base), sig(catch_all), b) and _accepts(sig(base), sig(catch_all), c)
    assert not _accepts(sig(base), sig(keywords_only), b)
    assert _accepts(sig(base), sig(keywords_only), c)
