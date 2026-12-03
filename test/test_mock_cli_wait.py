"""Regression coverage for failed keyless e2e waits."""

from test.e2e.test_mock_cli_orchestration import _wait_for

import pytest


def test_failed_wait_reports_name_and_last_response():
    with pytest.raises(pytest.fail.Exception, match="inbox delivery.*pending"):
        _wait_for(lambda: (False, {"status": "pending"}), timeout=0.01, name="inbox delivery")


def test_zero_timeout_polls_once():
    calls = []

    def predicate():
        calls.append(True)
        return False, "pending"

    with pytest.raises(pytest.fail.Exception, match="pending"):
        _wait_for(predicate, timeout=0)
    assert len(calls) == 1
