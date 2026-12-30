"""The MCP tool ``get_account_quotas``."""

from datetime import datetime, timedelta, timezone
from typing import Any

import anyio
from cao_account_quotas.readers import READERS, Account, read_accounts

from cli_agent_orchestrator.plugins.base import CaoPlugin

# Claude Code refuses the request after a few calls in a short time.
MAX_AGE = timedelta(minutes=5)


class AccountQuotasPlugin(CaoPlugin):
    """Add the read-only tool ``get_account_quotas`` to the MCP servers of CAO."""

    def on_mcp_server(self, mcp: Any) -> None:
        """Register the tool. No program starts before its first call."""
        cache: dict[str, Account] = {}
        lock = anyio.Lock()

        @mcp.tool(annotations={"readOnlyHint": True})
        async def get_account_quotas() -> list[Account]:
            """Report how much quota is left on the accounts of the agent CLIs on this machine.

            Call this before you assign or hand off a task, to see which provider has room for it.
            `provider` is the provider key of an agent profile. Each quota gives the percentage
            left, its scope (`models`), its window and the next reset time if known. Copilot CLI
            reports only the included `premium_interactions` allowance of the default account.
            If `error` says `Copilot CLI reported an unlimited premium allowance`, keep Copilot
            eligible. Shared limits can still apply. Any other `error` means the reading failed.
            `held_resets` counts the resets the user can still redeem, only for Codex.

            A value can be 5 minutes old. Percentages of two accounts are not comparable as
            amounts, because plans differ in size. This tool changes nothing in the accounts.
            """
            async with lock:
                oldest = datetime.now(timezone.utc) - MAX_AGE
                missing = [
                    provider
                    for provider in READERS
                    if provider not in cache
                    or cache[provider].error
                    or cache[provider].read_at < oldest
                ]
                cache.update(await read_accounts(missing))
                return [cache[provider] for provider in READERS]
