"""Strict JSON reading for state files and evaluator results, which a candidate could forge."""

import json
import math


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
