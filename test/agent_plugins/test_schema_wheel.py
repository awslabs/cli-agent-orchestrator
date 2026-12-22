"""Every pinned schema version ships inside the wheel (#1762).

The validator reads its schemas with ``importlib.resources`` from
``cli_agent_orchestrator/schemas/agent_plugins/<version>/``, and §5.2 forbids fetching
one at load time, so a wheel that lacked a version's folder would reject every package
that targets it. This builds the real wheel (the same ``uv build`` the packaging tests
use) and checks each pinned file is a member, derived from what is on disk and from
what the vendoring script says it pins, so a third version cannot be added and forgotten.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from test.test_wheel_contents import _build_wheel_members

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_ROOT = REPO_ROOT / "src" / "cli_agent_orchestrator" / "schemas" / "agent_plugins"
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import vendor_agent_plugins_schemas as vendor  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("uv") is None, reason="needs `uv build`")


def test_the_wheel_ships_every_pinned_version_whole(tmp_path):
    members = _build_wheel_members(tmp_path)

    on_disk = {
        f"cli_agent_orchestrator/schemas/agent_plugins/{path.relative_to(SCHEMA_ROOT).as_posix()}"
        for path in SCHEMA_ROOT.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    expected = {
        f"cli_agent_orchestrator/schemas/agent_plugins/{version}/{name}"
        for version, spec in vendor.SPEC_PINS.items()
        for name in ("PIN.json", *spec.files)
    }

    assert expected <= on_disk, "a pinned file is missing from the checkout"
    assert on_disk <= expected, "the checkout holds a schema file no pin records"
    missing = sorted(expected - members)
    assert not missing, f"the wheel does not contain {missing}"
    assert {version for version in vendor.SPEC_PINS} == {"1.0.0", "1.1.0"}
