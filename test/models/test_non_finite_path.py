"""``_first_non_finite_number`` builds its key path only on a hit (#1893).

The walk used to build ``f"{path}.{key}"`` for every child before recursing, so every
active frame held its own, longer, path string: O(depth squared) in the key bytes. A
5 MB ``mcp.json`` of 10 KB keys nested 500 deep held about 1.25 GB while it was walked,
and a plugin's ``mcp.json`` is untrusted input. It now recurses with the key or index
and joins the path while unwinding, so live memory is O(depth).

The audit script (``cao-agent-plugin-audit/scripts/validate_agent_plugin.py``) carries a
port of the same walk, and is held to the same two properties here.
"""

from __future__ import annotations

import importlib.util
import math
import time
import tracemalloc
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from cli_agent_orchestrator.models.agent_profile import _first_non_finite_number

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDIT_SCRIPT = (
    REPO_ROOT / "skills" / "cao-agent-plugin-audit" / "scripts" / "validate_agent_plugin.py"
)


def _audit_walk() -> Callable[[Any, str, set], Optional[str]]:
    spec = importlib.util.spec_from_file_location("_audit_validator_path", AUDIT_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._first_non_finite_number


def _eager_first_non_finite_number(value: Any, path: str, seen: set) -> Optional[str]:
    """The walk as it was before: a path string built for every child, kept for comparison."""
    if isinstance(value, float):
        return None if math.isfinite(value) else path
    if isinstance(value, dict):
        if id(value) in seen:
            return None
        seen.add(id(value))
        for key, item in value.items():
            found = _eager_first_non_finite_number(item, f"{path}.{key}", seen)
            if found is not None:
                return found
    elif isinstance(value, (list, tuple)):
        if id(value) in seen:
            return None
        seen.add(id(value))
        for index, item in enumerate(value):
            found = _eager_first_non_finite_number(item, f"{path}[{index}]", seen)
            if found is not None:
                return found
    return None


NAN = float("nan")
INF = float("inf")


def _cycle() -> dict:
    node: dict = {"a": 1.5}
    node["self"] = node
    node["later"] = {"nan": NAN}
    return node


def _shared() -> dict:
    shared = {"ok": 1.0}
    return {"first": shared, "second": shared, "third": {"bad": NAN}}


def _list_cycle() -> list:
    items: list = [1, 2]
    items.append(items)
    items.append([0, NAN])
    return items


def _aliased_hit() -> dict:
    # The same container twice, with a hit inside it: the first visit reports it.
    bad = {"x": [0.0, -INF]}
    return {"a": {"inner": bad}, "b": bad}


SHAPES = {
    "root-scalar-nan": NAN,
    "root-scalar-inf": INF,
    "root-scalar-finite": 1.5,
    "root-int": 7,
    "root-str": "NaN",
    "root-none": None,
    "root-list-first": [NAN],
    "root-list-later": [1, 2.5, "x", -INF],
    "root-tuple": (0.0, NAN),
    "empty-dict": {},
    "empty-list": [],
    "flat-dict": {"a": 1, "b": INF},
    "dict-key-with-dot": {"a.b": {"c": NAN}},
    "dict-key-with-bracket": {"a[0]": [NAN]},
    "dict-empty-key": {"": {"": NAN}},
    "dict-unicode-key": {"clé": {"値": [NAN]}},
    "dict-int-key": {3: {4: NAN}},
    "dict-none-key": {None: [NAN]},
    "dict-tuple-key": {(1, 2): NAN},
    "nested-dict": {"mcpServers": {"demo": {"env": {"timeout": -INF}}}},
    "list-in-dict": {"args": ["--ok", NAN]},
    "dict-in-list": [{"a": 1}, {"b": {"c": INF}}],
    "list-in-list": [[1, [2, [NAN]]]],
    "mix": {"a": [{"b": (1, {"c": [0, 1, NAN]})}]},
    "first-hit-wins": {"a": [1, NAN], "b": INF},
    "hit-after-clean-siblings": {"a": {"x": 1}, "b": [1.0, 2.0], "c": {"y": [NAN]}},
    "all-finite": {"a": [1.5, {"b": 2.5}], "c": (3.5,)},
    "all-finite-big-int": {"a": [10**400, 1]},
    "cycle-dict": _cycle(),
    "cycle-list": _list_cycle(),
    "shared-container": _shared(),
    "aliased-hit": _aliased_hit(),
}

PATHS = ["mcp.json", "mcpServers", "", "x"]


@pytest.fixture(scope="module")
def audit_walk() -> Callable[[Any, str, set], Optional[str]]:
    return _audit_walk()


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("name", sorted(SHAPES))
def test_the_path_is_byte_identical_to_the_eager_walk(name, path, audit_walk):
    document = SHAPES[name]

    old_seen: set = set()
    expected = _eager_first_non_finite_number(document, path, old_seen)

    for walk in (_first_non_finite_number, audit_walk):
        seen: set = set()
        got = walk(document, path, seen)
        assert got == expected, (name, got, expected)
        assert (got is None) == (expected is None)
        # The same containers were visited, in the same order, up to the first hit.
        assert seen == old_seen


def test_the_shapes_cover_a_hit_and_a_miss():
    hits = [n for n, d in SHAPES.items() if _eager_first_non_finite_number(d, "p", set())]
    misses = [n for n, d in SHAPES.items() if _eager_first_non_finite_number(d, "p", set()) is None]
    assert len(hits) > 15 and len(misses) > 5


# --- live memory is O(depth) ---------------------------------------------------------

DEPTH = 400
KEY_BYTES = 2_000
# Eager peak is about KEY_BYTES * DEPTH**2 / 2 = 160 MB; this bound is a twentieth of it.
# The lazy walk joins one 800 KB path on a hit, so it peaks near 2.5 MB.
PEAK_BOUND = 8 * 1024 * 1024


def _deep_document() -> tuple:
    keys = [f"{index:04d}".ljust(KEY_BYTES, "k") for index in range(DEPTH)]
    node: Any = {"bottom": NAN}
    for key in reversed(keys):
        node = {key: node}
    return node, "mcp.json." + ".".join(keys) + ".bottom"


def _peak_during(walk: Callable[[Any, str, set], Optional[str]], document: Any) -> tuple:
    """Peak bytes allocated while ``walk`` runs on an already-built document."""
    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        found = walk(document, "mcp.json", set())
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return found, peak - before


def test_the_eager_walk_is_what_the_bound_is_measured_against():
    # The bound is only meaningful if the old walk exceeds it by an order of magnitude.
    document, expected = _deep_document()
    found, peak = _peak_during(_eager_first_non_finite_number, document)
    print(f"eager peak: {peak:,} bytes")
    assert found == expected
    assert peak > 10 * PEAK_BOUND


@pytest.mark.parametrize("which", ["agent_profile", "audit_script"])
def test_the_walk_holds_o_depth_memory_on_a_deep_document_with_long_keys(which, audit_walk):
    walk = _first_non_finite_number if which == "agent_profile" else audit_walk
    document, expected = _deep_document()  # built before measuring: no json.loads in the window

    started = time.perf_counter()
    found, peak = _peak_during(walk, document)
    elapsed = time.perf_counter() - started

    print(f"{which} lazy peak: {peak:,} bytes (bound {PEAK_BOUND:,}), {elapsed:.3f}s")
    assert found == expected
    assert peak < PEAK_BOUND, f"peak {peak:,} bytes"
    assert elapsed < 2.0
