"""Versioned evolution state and a budget ledger, saved as atomic JSON."""

import json
import os
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

SCHEMA_VERSION = 1


class StateError(ValueError):
    """Saved state is corrupt, invalid, or has a missing or unknown schema version."""


class BudgetExceeded(RuntimeError):
    """An action would pass the eval-call cap or the USD cap."""


def _finite(value: object, low: float = -sys.float_info.max) -> bool:
    """Tell if ``value`` is a finite int or float of at least ``low``; a bool is neither.

    :param value: value to check.
    :param low: smallest allowed value.
    :returns: ``True`` if the value is a usable number.
    """
    return type(value) in (int, float) and low <= value <= sys.float_info.max


@dataclass
class BudgetLedger:
    """Eval-call and USD budget with holds for attempts in flight. Not thread-safe.

    :param max_eval_calls: cap on evaluator runs.
    :param max_usd: cap on USD spent plus USD held.
    :param eval_calls: evaluator runs charged so far.
    :param spent_usd: USD charged so far.
    :param reserved: open holds by attempt id. They are saved with the state, so a
        hold left by a crash keeps counting against the cap.
    :raises ValueError: if a count is not an int >= 0 or an amount not a finite number >= 0.
    """

    max_eval_calls: int
    max_usd: float
    eval_calls: int = 0
    spent_usd: float = 0.0
    reserved: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Refuse counts and amounts out of range, as a corrupt or edited save could hold."""
        counts_ok = all(type(c) is int and c >= 0 for c in (self.max_eval_calls, self.eval_calls))
        holds = self.reserved.values() if type(self.reserved) is dict else [None]
        if not counts_ok or not all(_finite(a, 0) for a in (self.max_usd, self.spent_usd, *holds)):
            raise ValueError(f"invalid budget ledger {self!r}")

    def charge_eval_call(self) -> None:
        """Count one evaluator run; call it before the run starts.

        :raises BudgetExceeded: if the eval-call cap is reached.
        """
        if self.eval_calls >= self.max_eval_calls:
            raise BudgetExceeded(f"eval-call cap {self.max_eval_calls} reached")
        self.eval_calls += 1

    def reserve(self, attempt_id: str, usd: float) -> None:
        """Hold ``usd`` for an attempt before it launches.

        :param attempt_id: attempt without an open hold.
        :param usd: most the attempt may spend.
        :raises ValueError: if the attempt has an open hold or ``usd`` is not an amount.
        :raises BudgetExceeded: if charges plus open holds would pass the cap.
        """
        if attempt_id in self.reserved or not _finite(usd, 0):
            raise ValueError(f"cannot hold {usd!r} USD for {attempt_id!r}")
        available = self.max_usd - self.spent_usd - sum(self.reserved.values())
        if usd > available:
            raise BudgetExceeded(f"hold of {usd} USD exceeds the {available} USD left")
        self.reserved[attempt_id] = usd

    def settle(self, attempt_id: str, spent_usd: float) -> float:
        """Close a hold: charge what the attempt spent, failed or not, and release the rest.

        :param attempt_id: attempt with an open hold.
        :param spent_usd: USD spent; charged in full even past the hold, as it is gone.
        :returns: the USD released from the hold.
        :raises ValueError: if ``spent_usd`` is not an amount; the hold stays open.
        :raises KeyError: if the attempt has no open hold.
        """
        if not _finite(spent_usd, 0):
            raise ValueError(f"cannot charge {spent_usd!r} USD")
        held = self.reserved.pop(attempt_id)
        self.spent_usd += spent_usd
        return max(held - spent_usd, 0.0)

    @contextmanager
    def attempt(self, attempt_id: str, usd: float) -> Iterator[Callable[[float], None]]:
        """Hold ``usd`` for the block and settle on every exit, failure and cancel included.

        The block reports each spend through the yielded callable. If it reports
        none, the whole hold is charged, because the real spend is unknown.

        :param attempt_id: attempt without an open hold.
        :param usd: most the attempt may spend.
        :returns: a context manager that yields the spend reporter.
        :raises BudgetExceeded: if the hold does not fit.
        """
        spends: list[float] = []
        self.reserve(attempt_id, usd)
        try:
            yield spends.append
        finally:
            self.settle(attempt_id, sum(spends) if spends else usd)


@dataclass
class EvolutionState:
    """Progress of one evolution run.

    :param ledger: budget of the run.
    :param generation: generations completed.
    :param best_score: holdout mean of the accepted baseline, ``None`` before one is measured.
    :raises ValueError: if ``generation`` is not an int >= 0 or ``best_score`` not finite.
    """

    ledger: BudgetLedger
    generation: int = 0
    best_score: float | None = None

    def __post_init__(self) -> None:
        """Refuse a negative generation or a non-finite score, as a corrupt save could hold."""
        score_ok = self.best_score is None or _finite(self.best_score)
        if type(self.generation) is not int or self.generation < 0 or not score_ok:
            raise ValueError(f"invalid evolution state {self!r}")

    def save(self, path: Path) -> None:
        """Write the state atomically: a temp file in the same folder, fsync, ``os.replace``.

        :param path: target file; its folder must exist.
        :raises ValueError: if a value is not strict JSON; the old file then stays as it was.
        """
        fd, tmp = tempfile.mkstemp(dir=Path(path).parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": SCHEMA_VERSION, **asdict(self)}, fh, allow_nan=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise

    @classmethod
    def load(cls, path: Path) -> "EvolutionState":
        """Read a state that :meth:`save` wrote, and refuse anything else.

        :param path: state file.
        :returns: the loaded state.
        :raises StateError: if the file is not JSON, its schema version is missing or
            unknown, or a field is missing, unknown or invalid.
        """
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except ValueError as exc:  # UnicodeDecodeError is a ValueError too
            raise StateError(f"{path}: corrupt state file ({exc})") from exc
        version = data.pop("schema_version", None) if type(data) is dict else None
        if type(version) is not int or version != SCHEMA_VERSION:
            raise StateError(f"{path}: schema version {version!r} is not {SCHEMA_VERSION}")
        try:
            return cls(ledger=BudgetLedger(**data.pop("ledger")), **data)
        except (KeyError, TypeError, ValueError) as exc:
            raise StateError(f"{path}: invalid state ({exc!r})") from exc
