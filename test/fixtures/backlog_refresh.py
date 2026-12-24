"""Refresh isolation for backlog tests that control the order of passes."""

import pytest

from cli_agent_orchestrator.services.backlog.refresh import RefreshLoop


@pytest.fixture(autouse=True)
def only_the_tests_own_passes(monkeypatch):
    """Keep startup and scheduled passes from running between explicit test steps."""

    async def no_pass(self, workplaces=None):
        pass

    monkeypatch.setattr(RefreshLoop, "_refresh_due", no_pass)
