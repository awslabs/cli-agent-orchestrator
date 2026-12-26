"""What ``cao workplace init`` changes in settings.json, as plain data (#1648).

The preview reads this before a CAO home exists, so importing it must create nothing.
"""

import copy
import json
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cli_agent_orchestrator.utils.backlog_mode import attempts_mode, wakes_mode

SWITCHES = ("tasks.enabled", "backlog.enabled", "backlog.attempts.enabled", "backlog.mcp.enabled")
WAKE = "backlog.wake.mode"
JOURNAL = "events.enabled"
KEYS = (*SWITCHES, WAKE, JOURNAL)


class SettingsRefused(ValueError):
    """The settings file is one that setup must not write."""


@dataclass
class Plan:
    """``before`` has each key's JSON text, or None where the file doesn't have the key."""

    before: dict[str, str | None]
    changes: dict[str, Any]
    wake: str
    notes: list[str] = field(default_factory=list)


def read_settings(path: Path) -> dict[str, Any]:
    """Read a plain settings file strictly; an absent one is ``{}``."""
    try:
        plain_file = stat.S_ISREG(path.lstat().st_mode)
        settings = json.loads(path.read_text(encoding="utf-8")) if plain_file else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise SettingsRefused(f"settings.json can't be read ({type(exc).__name__})") from exc
    if not plain_file:
        raise SettingsRefused("settings.json is a link or not a plain file")
    if not isinstance(settings, dict):
        raise SettingsRefused("settings.json isn't a JSON object")
    return settings


def shown(settings: dict[str, Any], key: str) -> str | None:
    """A key's value as JSON text, so that ``1`` and ``true`` differ. None means not set."""
    *parents, name = key.split(".")
    for depth, parent in enumerate(parents, 1):
        settings = settings.get(parent, {})
        if not isinstance(settings, dict):
            raise SettingsRefused(f"{'.'.join(parents[:depth])} isn't a JSON object")
    return json.dumps(settings[name], sort_keys=True) if name in settings else None


def values(settings: dict[str, Any]) -> dict[str, str | None]:
    return {key: shown(settings, key) for key in KEYS}


def with_changes(settings: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(settings)
    for key, value in changes.items():
        *parents, name = key.split(".")
        block = result
        for parent in parents:
            block = block.setdefault(parent, {})
        block[name] = value
    return result


def build_plan(settings: dict[str, Any], journal_env: str) -> Plan:
    before = values(settings)
    plan = Plan(before, {key: True for key in SWITCHES if before[key] != "true"}, "")
    if attempts_mode(with_changes(settings, plan.changes), True) != "effective":
        raise SettingsRefused("backlog.attempts or backlog.max_heavy has an invalid value")

    wake = {WAKE: "dry_run"} if before[WAKE] in (None, '"off"') else {}
    plan.wake = wakes_mode(
        with_changes(settings, plan.changes | wake), "effective", {"mcp_enabled": 1}
    )
    if plan.wake == "invalid_settings":
        plan.notes.append("backlog.wake has an invalid value, so CAO wakes nobody. It stays.")
    else:
        plan.changes |= wake

    off = journal_env.lower() in ("false", "0")
    if off or (before[JOURNAL] or "").lower() in ("false", '"false"', '"0"'):
        source = "CAO_EVENTS_ENABLED in this shell" if off else JOURNAL
        plan.notes.append(f"The event journal stays off ({source}). Backlog history still works.")
    elif before[JOURNAL] is None:
        plan.changes[JOURNAL] = True
    return plan
