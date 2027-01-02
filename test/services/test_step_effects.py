"""Only a continuous, ordered chain of writes can supersede a completed step."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.services.step_effects import FileEffect, StepEffects, _last_writer
from cli_agent_orchestrator.services.workflow_errors import HaltRule, RecoveryDecisionRequired


@given(
    ids=st.lists(st.integers(), unique=True, min_size=2, max_size=16),
    data=st.data(),
)
def test_only_the_last_serial_writer_can_supply_the_expected_bytes(ids, data):
    """Reading rows in any order selects the latest writer. An overlap anywhere halts replay."""
    key = "f" * 64
    writers = {}
    for i, step_id in enumerate(ids):
        file = FileEffect(before=f"{i:064x}" if i else None, sha256=f"{i+1:064x}", size=i + 1)
        effects = StepEffects(version=1, first=i, started=i, settled=i + 1, files={key: file})
        writers[str(step_id)] = ("completed", effects)
    shuffled = dict(data.draw(st.permutations(list(writers.items()))))
    final = _last_writer(shuffled, key, "file")
    assert final is not None
    owner, latest = final
    assert (owner, latest.size) == (str(ids[-1]), len(ids))

    i = data.draw(st.integers(min_value=1, max_value=len(ids) - 1))
    _, current = writers[str(ids[i])]
    current.started = i - 1
    with pytest.raises(RecoveryDecisionRequired) as overlap:
        _last_writer(shuffled, key, "file")
    assert overlap.value.rule == HaltRule.PRODUCES_UNVERIFIABLE
    current.started = i
    current.files[key].before = None
    with pytest.raises(RecoveryDecisionRequired) as gap:
        _last_writer(shuffled, key, "file")
    assert gap.value.rule == HaltRule.PRODUCES_UNVERIFIABLE
    shuffled[str(ids[i])] = ("replay_authorized", current)
    assert _last_writer(shuffled, key, "file") == final
    current.started = i - 1
    with pytest.raises(RecoveryDecisionRequired):
        _last_writer(shuffled, key, "file")
