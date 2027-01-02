"""Rank worker profiles from a snapshot of the CLI quotas."""

from datetime import datetime
from math import isfinite

from cao_account_quotas.readers import UNLIMITED_NOTICE, Account, Quota
from pydantic import BaseModel


class RankedProfile(BaseModel):
    """A suggestion for one profile in the caller's list."""

    profile: str
    provider: str | None
    suggested: bool
    reason: str


def _window_minutes(window: str) -> float | None:
    """Convert a quota window to minutes for duration comparisons.

    :param window: The label reported by a quota reader.
    :returns: A positive duration or None for an unknown length.
    """
    named = {
        "5h": 300,
        "day": 1440,
        "daily": 1440,
        "week": 10080,
        "weekly": 10080,
        "month": 43200,
        "monthly": 43200,
    }
    if window in named:
        return named[window]
    value, _, unit = window.partition(" ")
    try:
        minutes = float(value) * {"min": 1, "h": 60, "day": 1440, "days": 1440}[unit]
    except (ValueError, KeyError):
        return None
    return minutes if isfinite(minutes) and minutes > 0 else None


def _rate(account: Account, minimum: float, now: datetime) -> tuple[float | None, str]:
    """Find the best group with room and report every group without it.

    :param account: The reading for one provider.
    :param minimum: Percentage required in each window.
    :param now: Time at which to evaluate the resets.
    :returns: Percentage points per hour or None if ineligible, and the reason.
    """
    if account.error == UNLIMITED_NOTICE:
        return 0, f"{UNLIMITED_NOTICE} (0%/h)"
    if account.error:
        return None, f"Quota unknown. {account.error}"

    groups: dict[str, list[Quota]] = {}
    for quota in account.quotas:
        # A group with only elapsed windows has its full allowance again.
        windows = groups.setdefault(quota.models, [])
        if quota.resets_at is None or quota.resets_at > now:
            windows.append(quota)

    blocked = []
    eligible = []
    for models, windows in groups.items():
        low = min(windows, key=lambda q: q.percent_left, default=None)
        if low and low.percent_left < minimum:
            blocked.append(
                f"{models} ({low.window}) has {low.percent_left:g}% left (below {minimum:g}%)"
            )
            continue
        if "all" in groups and models != "all":
            continue
        last = max((q for q in windows if q.resets_at), key=lambda q: q.resets_at, default=None)
        if last:
            last_mins = _window_minutes(last.window)
            longer = []
            for q in windows:
                if q.resets_at is None:
                    minutes = _window_minutes(q.window)
                    if last_mins is None or minutes is None or minutes > last_mins:
                        longer.append(q)
            if longer:
                unscheduled = min(longer, key=lambda q: q.percent_left)
                reason = (
                    f"{models} ({unscheduled.window}) has {unscheduled.percent_left:g}% left, "
                    "no known reset (0%/h)"
                )
                eligible.append((0, reason))
                continue
            hours = (last.resets_at - now).total_seconds() / 3600
            rate = last.percent_left / hours
            reason = (
                f"{models} ({last.window}) has {last.percent_left:g}% left "
                f"for {hours:.3g} h ({rate:.3g}%/h)"
            )
            eligible.append((rate, reason))
        elif low:
            eligible.append((0, f"{models} has {low.percent_left:g}% left, no known reset (0%/h)"))
        else:
            eligible.append((0, f"{models} has reset (0%/h)"))

    if not eligible:
        return None, ". ".join(blocked)
    rate, reason = max(eligible, key=lambda pair: pair[0])
    return rate, ". ".join([reason, *blocked])


def rank_profiles(
    profiles: list[tuple[str, str]],
    accounts: dict[str, Account],
    min_percent_left: float,
    now: datetime,
) -> list[RankedProfile]:
    """Put suggestions first, preserving caller order for ties and the remaining profiles.

    :param profiles: Names and resolved providers, with an empty string for an unknown provider.
    :param accounts: Readings keyed by provider.
    :param min_percent_left: Percentage required in each window.
    :param now: Time at which to evaluate the resets.
    :returns: One entry per input, including repeated names.
    """
    rates = {key: _rate(account, min_percent_left, now) for key, account in accounts.items()}
    ranked = []
    for profile, provider in profiles:
        if not provider:
            rate = None
            reason = (
                "This tool could not load the profile, or the profile has no valid provider. "
                "In the second case, the worker uses the assigning terminal's provider."
            )
        elif provider not in rates:
            rate, reason = None, "Quota unknown. This plugin has no reader for the provider."
        else:
            rate, reason = rates[provider]
        row = RankedProfile(
            profile=profile, provider=provider or None, suggested=rate is not None, reason=reason
        )
        ranked.append((rate if rate is not None else -1, row))
    return [row for _, row in sorted(ranked, key=lambda pair: pair[0], reverse=True)]
