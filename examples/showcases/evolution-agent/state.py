"""Versioned evolution state and a budget ledger in exact decimal USD, saved as atomic JSON."""

import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, fields
from decimal import MAX_EMAX, MAX_PREC, Context, Decimal, Inexact, InvalidOperation
from functools import reduce
from pathlib import Path

import strict_json

SCHEMA_VERSION = 1
# Precision without a practical limit, so a sum of amounts that _usd accepts never rounds. The
# traps make any rounding an error instead, which _usd uses to refuse amounts finer than _STEP.
_EXACT = Context(prec=MAX_PREC, Emax=MAX_EMAX, traps=[Inexact, InvalidOperation])
# The finest amount the ledger counts: a pico-dollar, far below any real price.
_STEP = Decimal("1e-12")

Usd = Decimal | int | str


class StateError(ValueError):
    """Saved state is corrupt, invalid, or has a missing or unknown schema version."""


class BudgetExceeded(RuntimeError):
    """An action would pass the eval-call cap or the USD cap."""


def _usd(value: object) -> Decimal:
    """Read an exact USD amount. A float is refused, as binary fractions such as 0.1 are not exact.

    The amount has at most 12 decimal places and no positive exponent, such as the one in
    ``1E+3``. So its written digits bound its size, and every sum of amounts is exact.
    Zeros past the 12th place are dropped: a zero such as ``0e-1000`` would otherwise give
    every later sum 1,000 places.

    :param value: a ``Decimal``, an ``int`` or a decimal string.
    :returns: the amount as a finite ``Decimal`` of at least 0, with at most 12 places.
    :raises ValueError: if ``value`` is not such an amount.
    """
    if type(value) in (Decimal, int, str):
        with suppress(InvalidOperation, Inexact):  # not a number, or finer than _STEP
            amount = Decimal(value)
            if amount.is_finite() and amount >= 0 and amount.as_tuple().exponent <= 0:
                # Past _STEP only zeros pass the quantize. An amount such as 2.50 keeps its form.
                fine = amount.as_tuple().exponent < _STEP.as_tuple().exponent
                return amount.quantize(_STEP, context=_EXACT) if fine else amount
    raise ValueError(f"{value!r} is not a USD amount >= 0 with at most 12 decimal places")


def _total(*amounts: Decimal) -> Decimal:
    """Add USD amounts exactly.

    :param amounts: amounts that :func:`_usd` accepted, or sums of them.
    :returns: their exact sum, as the context's precision has no practical limit.
    """
    return reduce(_EXACT.add, amounts, Decimal(0))


@dataclass
class BudgetLedger:
    """Eval-call and USD budget with holds for attempts in flight. Not thread-safe.

    Amounts are exact: pass a ``Decimal``, an ``int`` or a decimal string, never a float,
    with at most 12 decimal places. They are kept as ``Decimal`` and saved as decimal strings.

    :param max_eval_calls: cap on evaluator runs.
    :param max_usd: cap on USD spent plus USD held.
    :param eval_calls: evaluator runs charged so far.
    :param spent_usd: USD charged so far; it may pass the cap, as an overspend is billed in full.
    :param reserved: open holds by attempt id. They are saved with the state, so a
        hold left by a crash keeps counting against the cap.
    :raises ValueError: if a count is not an int >= 0, an amount is not exact, or an
        attempt id is not a string.
    """

    max_eval_calls: int
    max_usd: Usd
    eval_calls: int = 0
    spent_usd: Usd = Decimal(0)
    reserved: dict[str, Usd] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Check the counts and attempt ids, and keep every amount as an exact ``Decimal``."""
        counts_ok = all(type(c) is int and c >= 0 for c in (self.max_eval_calls, self.eval_calls))
        ids_ok = type(self.reserved) is dict and all(type(k) is str for k in self.reserved)
        if not counts_ok or not ids_ok:
            raise ValueError(f"invalid budget ledger {self!r}")
        self.max_usd, self.spent_usd = _usd(self.max_usd), _usd(self.spent_usd)
        self.reserved = {k: _usd(v) for k, v in self.reserved.items()}

    def charge_eval_call(self) -> None:
        """Count one evaluator run; call it before the run starts.

        :raises BudgetExceeded: if the eval-call cap is reached.
        """
        if self.eval_calls >= self.max_eval_calls:
            raise BudgetExceeded(f"eval-call cap {self.max_eval_calls} reached")
        self.eval_calls += 1

    def reserve(self, attempt_id: str, usd: Usd) -> None:
        """Hold ``usd`` for an attempt before it launches.

        :param attempt_id: attempt without an open hold.
        :param usd: most the attempt may spend.
        :raises ValueError: if the id is not a string or has an open hold, or ``usd`` is not exact.
        :raises BudgetExceeded: if charges plus open holds would pass the cap.
        """
        usd = _usd(usd)
        if type(attempt_id) is not str or attempt_id in self.reserved:
            raise ValueError(f"cannot hold USD for attempt {attempt_id!r}")
        committed = _total(self.spent_usd, usd, *self.reserved.values())
        if committed > self.max_usd:
            raise BudgetExceeded(f"a hold of {usd} USD would commit {committed} of {self.max_usd}")
        self.reserved[attempt_id] = usd

    def settle(self, attempt_id: str, spent_usd: Usd) -> Decimal:
        """Close a hold: charge what the attempt spent, failed or not, and release the rest.

        :param attempt_id: attempt with an open hold.
        :param spent_usd: USD spent; charged in full even past the hold, as it is gone.
        :returns: the USD released from the hold.
        :raises ValueError: if ``spent_usd`` is not exact; the hold then stays open.
        :raises KeyError: if the attempt has no open hold.
        """
        spent = _usd(spent_usd)
        held = self.reserved[attempt_id]
        total = _total(self.spent_usd, spent)
        released = max(_EXACT.subtract(held, spent), Decimal(0))
        del self.reserved[attempt_id]
        self.spent_usd = total
        return released

    def spent_since(self, before: Usd) -> Decimal:
        """Tell the USD charged since ``spent_usd`` was ``before``, without rounding.

        :param before: an earlier ``spent_usd`` of this ledger.
        :returns: the exact difference.
        """
        return _EXACT.subtract(self.spent_usd, _usd(before))

    @contextmanager
    def attempt(self, attempt_id: str, usd: Usd) -> Iterator[Callable[[object], None]]:
        """Hold ``usd`` for the block and settle on every exit, failure and cancel included.

        The block reports each spend through the yielded callable, which refuses an amount
        that is not exact. The reported total is charged only if the block ends normally
        after reporting and every report was valid. Otherwise the real spend is unknown,
        so the larger of the valid total and the whole hold is charged.

        :param attempt_id: attempt without an open hold.
        :param usd: most the attempt may spend.
        :returns: a context manager that yields the spend reporter.
        :raises BudgetExceeded: if the hold does not fit.
        """
        spends: list[Decimal] = []

        def report(spent_usd: object) -> None:
            """Record one spend of the attempt.

            :param spent_usd: an exact USD amount.
            :raises ValueError: if the amount is not exact; the attempt's total is then unknown.
            """
            nonlocal valid
            try:
                spends.append(_usd(spent_usd))
            except ValueError:
                valid = False
                raise

        self.reserve(attempt_id, usd)
        hold, valid, finished = self.reserved[attempt_id], True, False
        try:
            yield report
            finished = True
        finally:
            reported = _total(*spends)
            exact = finished and valid and spends
            self.settle(attempt_id, reported if exact else max(reported, hold))


@dataclass
class EvolutionState:
    """Progress of one evolution run.

    :param ledger: budget of the run.
    :param generation: generations completed.
    :param best_score: holdout mean of the accepted baseline, ``None`` before one is measured.
    :raises ValueError: if ``generation`` is not an int >= 0 or ``best_score`` is not a
        number within the float range.
    """

    ledger: BudgetLedger
    generation: int = 0
    best_score: float | None = None

    def __post_init__(self) -> None:
        """Refuse a negative generation or a score past the float range, as a corrupt save could hold."""
        score = self.best_score
        # abs() compares an int exactly, so an int too large for a float is refused, not an overflow.
        score_ok = score is None or (
            type(score) in (int, float) and abs(score) <= sys.float_info.max
        )
        if type(self.generation) is not int or self.generation < 0 or not score_ok:
            raise ValueError(f"invalid evolution state {self!r}")

    def to_dict(self) -> dict:
        """Describe the state as :meth:`save` writes it, for a checkpoint that holds more.

        :returns: the data, with the schema version and USD amounts as ``Decimal``.
        """
        return {"schema_version": SCHEMA_VERSION, **asdict(self)}

    def save(self, path: Path) -> None:
        """Write the state atomically: a temp file in the same folder, fsync, ``os.replace``.

        USD amounts are written as decimal strings, so they load back exactly.

        :param path: target file; its folder must exist.
        :raises ValueError: if a value is not strict JSON; the old file then stays as it was.
        """
        strict_json.save(path, self.to_dict())

    @classmethod
    def from_dict(cls, data: object, source: object = "state") -> "EvolutionState":
        """Rebuild a state from :meth:`to_dict` data read back as strict JSON; refuse anything else.

        :param data: the data.
        :param source: what an error names, such as the file.
        :returns: the state.
        :raises StateError: if the schema version is missing or unknown, or a field is
            missing, unknown or invalid.
        """
        version = data.get("schema_version") if type(data) is dict else None
        if type(version) is not int or version != SCHEMA_VERSION:
            raise StateError(f"{source}: schema version {version!r} is not {SCHEMA_VERSION}")
        # Every field must be there: a default would silently give back spent or held budget.
        ledger = data["ledger"] if data.keys() == {"schema_version", *_names(cls)} else None
        if type(ledger) is not dict or ledger.keys() != _names(BudgetLedger):
            raise StateError(f"{source}: invalid state: its fields differ from schema version 1")
        try:
            return cls(BudgetLedger(**ledger), data["generation"], data["best_score"])
        except ValueError as exc:
            raise StateError(f"{source}: invalid state ({exc})") from exc

    @classmethod
    def load(cls, path: Path) -> "EvolutionState":
        """Read a state that :meth:`save` wrote, and refuse anything else.

        :param path: state file.
        :returns: the loaded state.
        :raises StateError: if the file is not strict JSON (a repeated key included), or as
            :meth:`from_dict` does.
        """
        try:
            data = strict_json.loads(Path(path).read_bytes())
        except ValueError as exc:
            raise StateError(f"{path}: corrupt state file ({exc})") from exc
        return cls.from_dict(data, path)


def _names(cls: type) -> set[str]:
    """List the field names of a dataclass.

    :param cls: the dataclass.
    :returns: its field names.
    """
    return {f.name for f in fields(cls)}
