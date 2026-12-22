"""Slice 3 (3a-1): the wake rule, the dry-run pass, the ledger, the preview and wake status.

3a-1 never delivers. It has no inbox row, no claim route and no hook; `on` is `unavailable` in
this binary (§10). The pass writes only the wake tables and their events, never an item,
projection, attempt or request row, and never bumps ``input_revision``.
"""

from dataclasses import dataclass

from cli_agent_orchestrator.utils.backlog_mode import wakes_active


@dataclass(frozen=True)
class WakeSettings:
    """The startup snapshot of the wake settings. Edits take effect at a restart."""

    mode: str
    reason: str | None = None
    max_per_episode: int = 3
    spacing_ms: int = 1_800_000
    min_interval_ms: int = 300_000
    max_items: int = 3

    @property
    def active(self) -> bool:
        return wakes_active(self.mode)

    @property
    def simulated(self) -> bool:
        return self.mode == "dry_run"

    @classmethod
    def from_numbers(cls, numbers: dict) -> "WakeSettings":
        mode = numbers["wake_mode"]
        if not wakes_active(mode):
            return cls(mode, numbers["wake_reason"])
        return cls(
            mode,
            numbers["wake_reason"],
            numbers["wake_max_per_episode"],
            numbers["wake_spacing_seconds"] * 1000,
            numbers["wake_min_interval_seconds"] * 1000,
            numbers["wake_max_items"],
        )
