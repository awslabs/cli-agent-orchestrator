"""Regression coverage for failed keyless e2e waits."""

from test.e2e.test_mock_cli_orchestration import _wait_for

import pytest


def test_failed_wait_reports_name_and_last_response():
    with pytest.raises(pytest.fail.Exception, match="inbox delivery.*pending"):
        _wait_for(lambda: (False, {"status": "pending"}), timeout=0.01, name="inbox delivery")
