"""StepHandle — the return value of BOTH ``step()`` and ``run_step()`` (E1)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class StepHandle:
    """Lightweight, immutable result of one ``step()`` or ``run_step()`` call.

    A shim-local wrapper around the server's ``RunStepResponse`` body — not a
    redefinition of that wire contract.
    """

    step_id: str
    terminal_id: Optional[str]
    """``None`` only on a replayed handle whose stored attempt failed before its
    terminal existed."""
    output: Any
    status: str
    replayed: bool = False
    """True when the server REPLAYED a stored result instead of executing
    (issue #583, FR-1/BR-2).

    Load-bearing rather than cosmetic, and it qualifies ``terminal_id``: a
    replayed response carries the ORIGINAL id, which names a terminal that no
    longer exists (or ``None`` if the stored attempt failed before its terminal
    existed), so this flag is the only thing that stops a caller reading,
    writing to, or waiting on a dead id. Mirrors ``RunStepResponse.replayed``
    exactly, including the ``False`` default — so a hand-constructed
    ``StepHandle`` (an author's own test) keeps working unchanged (BR-10).
    """
    waited_seconds: float | None = None
    """Seconds awaiting user answers, when reported by the server."""


@dataclass(frozen=True)
class EphemeralAgent:
    purpose: str
    brief: str
    tools: tuple[str, ...] | None = None
    model_tier: str | None = None
    effort: str | None = None
    description: str | None = None
    provider: str | None = None

    def as_spec(self) -> dict[str, Any]:
        return {
            "purpose": self.purpose,
            "brief": self.brief,
            "tools": None if self.tools is None else list(self.tools),
            "model_tier": self.model_tier,
            "effort": self.effort,
            "description": self.description,
            "provider": self.provider,
        }
