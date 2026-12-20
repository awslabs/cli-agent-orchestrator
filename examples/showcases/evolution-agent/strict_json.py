"""Strict JSON for state files and evaluator results, which a candidate could forge, and atomic writes."""

import json
import math
import os
import tempfile
from decimal import Decimal
from pathlib import Path


def _object(pairs: list[tuple[str, object]]) -> dict:
    """Build one JSON object, refusing a repeated key that plain ``json`` lets win silently.

    :param pairs: the object's keys and values, in order.
    :returns: the object.
    :raises ValueError: if a key repeats.
    """
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("repeated key in a JSON object")
    return data


def _finite(token: str) -> float:
    """Parse a number or constant token, refusing ``NaN`` and the infinities.

    :param token: text of the token.
    :returns: the finite float.
    :raises ValueError: if the value is not finite.
    """
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite number {token}")
    return value


def loads(raw: bytes) -> object:
    """Parse UTF-8 JSON with no repeated key, no non-finite number and bounded nesting.

    :param raw: the whole document.
    :returns: the parsed value.
    :raises ValueError: if ``raw`` is not such a document.
    """
    try:
        return json.loads(
            raw.decode(), object_pairs_hook=_object, parse_float=_finite, parse_constant=_finite
        )
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None


def save(path: Path, data: object) -> None:
    """Write ``data`` as JSON atomically: a temp file in the same folder, fsync, ``os.replace``.

    A ``Decimal`` is written as a decimal string, so it loads back exactly.

    :param path: target file; its folder must exist.
    :param data: the data to write.
    :raises ValueError: if a value is NaN or infinite; the old file then stays as it was.
    """
    fd, tmp = tempfile.mkstemp(dir=Path(path).parent, prefix=f".{Path(path).name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, allow_nan=False, default=Decimal.__str__)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
