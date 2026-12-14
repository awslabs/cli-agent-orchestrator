import pytest

from cli_agent_orchestrator.api.main import _raise_for_wrapped_runner_error
from cli_agent_orchestrator.clients.schema_migrations import SchemaTooNewError


@pytest.mark.parametrize("depth", [0, 1, 7])
def test_wrapped_schema_error_is_re_raised(depth):
    refusal = SchemaTooNewError("restart this process")
    wrapper = refusal
    for _ in range(depth):
        next_wrapper = RuntimeError("poll failed")
        next_wrapper.__cause__ = wrapper
        wrapper = next_wrapper
    with pytest.raises(SchemaTooNewError) as error:
        _raise_for_wrapped_runner_error(wrapper)
    assert error.value is refusal
