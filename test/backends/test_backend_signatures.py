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


def _accepts(signature: inspect.Signature, parameter: inspect.Parameter) -> bool:
    params = signature.parameters
    if parameter.name in params:
        theirs = params[parameter.name]
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            return theirs.kind in (
                inspect.Parameter.KEYWORD_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda b: b.__name__)
def test_every_backend_accepts_every_base_parameter(backend):
    missing = []
    for name, base_signature in _base_methods():
        signature = inspect.signature(getattr(backend, name))
        for parameter in list(base_signature.parameters.values())[1:]:  # past self
            if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if not _accepts(signature, parameter):
                missing.append(f"{name}({parameter.name})")
    assert not missing, f"{backend.__name__} does not accept: {', '.join(missing)}"
