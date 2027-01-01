"""Read-only MCP tools for CLI account quotas."""

import logging
from collections.abc import Collection
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

import anyio
from cao_account_quotas import history
from cao_account_quotas.ranking import RankedProfile, rank_profiles
from cao_account_quotas.readers import READERS, UNLIMITED_NOTICE, Account, read_accounts
from pydantic import Field

from cli_agent_orchestrator.plugins.base import CaoPlugin
from cli_agent_orchestrator.utils.agent_profiles import resolve_provider

LOGGER = logging.getLogger(__name__)

# Claude Code refuses requests after a few calls in a short time, so cache failed readings too.
MAX_AGE = timedelta(minutes=5)
ERROR_MAX_AGE = timedelta(minutes=1)


def _is_fresh(read_at: datetime, now: datetime, max_age: timedelta) -> bool:
    """Reject future readings after a clock setback."""
    return timedelta(0) <= now - read_at <= max_age


def _read_history(providers: Collection[str], now: datetime) -> dict[str, Account]:
    """Treat unavailable history as a cache miss without logging private paths."""
    try:
        return history.load_fresh(MAX_AGE, now, providers=providers)
    except OSError as problem:
        LOGGER.warning("quota history read failed: %s", type(problem).__name__)
        return {}


def _write_history(account: Account) -> None:
    """Keep a live reading usable even if the history cannot be written."""
    try:
        history.append((account,))
    except OSError as problem:
        LOGGER.warning("quota history write failed: %s", type(problem).__name__)


class AccountQuotasPlugin(CaoPlugin):
    """Add the read-only quota tools to the MCP servers of CAO."""

    def on_mcp_server(self, mcp: Any) -> None:
        """Register both tools without starting any programs."""
        cache: dict[str, Account] = {}
        locks = {provider: anyio.Lock() for provider in READERS}

        def _cache_is_fresh(provider: str, now: datetime) -> bool:
            """Return whether the in-memory reading for ``provider`` is still fresh."""
            cached = cache.get(provider)
            if cached is None:
                return False
            max_age = (
                ERROR_MAX_AGE if cached.error and cached.error != UNLIMITED_NOTICE else MAX_AGE
            )
            return _is_fresh(cached.read_at, now, max_age)

        async def refresh(provider: str, stored: Account | None) -> None:
            """Refresh a missing or stale reading under its provider's lock.

            :param provider: The account to check.
            :param stored: Fresh reading preloaded from shared history, if any.
            """
            async with locks[provider]:
                now = datetime.now(timezone.utc)
                if _cache_is_fresh(provider, now):
                    return
                if stored is not None and _is_fresh(stored.read_at, now, MAX_AGE):
                    cache[provider] = stored
                    return
                fresh = (await read_accounts((provider,)))[provider]
                cache[provider] = fresh
                if history.is_storable(fresh):
                    await anyio.to_thread.run_sync(_write_history, fresh)

        async def readings(providers: Collection[str]) -> dict[str, Account]:
            """Share one reading across concurrent calls to both tools.

            :param providers: The providers needed for this call.
            :returns: Supported accounts in reader order.
            """
            needed = [provider for provider in READERS if provider in providers]
            now = datetime.now(timezone.utc)
            missing = [provider for provider in needed if not _cache_is_fresh(provider, now)]
            disk = await anyio.to_thread.run_sync(_read_history, missing, now) if missing else {}
            async with anyio.create_task_group() as group:
                for provider in needed:
                    group.start_soon(refresh, provider, disk.get(provider))
            return {provider: cache[provider] for provider in needed}

        @mcp.tool(annotations={"readOnlyHint": True})
        async def get_account_quotas() -> list[Account]:
            """Report how much quota is left on the accounts of the agent CLIs on this machine.

            For a choice between worker profiles, call `rank_profiles_by_quota` instead.
            `provider` is the provider key of an agent profile. Each quota gives the percentage
            left, its scope (`models`), its window and the next reset time if known. Copilot CLI
            reports only the included `premium_interactions` allowance of the default account.
            An unlimited allowance notice in `error` keeps the account eligible. Shared limits
            can still apply. Any other `error` means the reading failed.
            `held_resets` counts the resets the user can still redeem, only for Codex.

            Readings can be 5 minutes old. Failed readings can be 1 minute old.
            Percentages of two accounts are not comparable as amounts, because plans differ
            in size. This tool changes nothing in the accounts.
            """
            return list((await readings(READERS)).values())

        @mcp.tool(annotations={"readOnlyHint": True})
        async def rank_profiles_by_quota(
            profiles: Annotated[
                list[str], Field(description="Suitable profile names in your preferred order")
            ],
            min_percent_left: Annotated[
                float,
                Field(
                    ge=1,
                    le=100,
                    description="Minimum percentage left in each applicable window",
                ),
            ] = 10,
        ) -> list[RankedProfile]:
            """Suggest an order for worker profiles before you assign or hand off a task.

            Each entry gives the profile, its provider if known, `suggested` and a reason.
            Suggestions come first, by percentage left per hour until the last reset.
            Ties and other profiles keep your order. Check the reason for limits on the
            worker's model. The tool does not know that model or assign a task.

            Readings can be 5 minutes old. Failed readings can be 1 minute old.
            The order describes expiring quota.
            Percentages of different accounts cannot tell you which one can do more work.
            """
            resolved = []
            for profile in profiles:
                try:
                    provider = resolve_provider(profile, "")
                except ValueError:
                    # A validation error can repeat the contents of the profile.
                    provider = ""
                resolved.append((profile, provider))
            accounts = await readings({provider for _, provider in resolved})
            return rank_profiles(resolved, accounts, min_percent_left, datetime.now(timezone.utc))
