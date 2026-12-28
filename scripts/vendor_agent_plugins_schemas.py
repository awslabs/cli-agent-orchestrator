#!/usr/bin/env python3
"""Vendor the canonical Agent Plugins JSON Schemas, one folder per version, and guard each pin.

Agent Plugins §5.2 forbids a client from **retrieving a schema while loading a
plugin**. CAO therefore validates against schema bytes committed to this
repository, and this script is what keeps those bytes honest.

CAO supports several specification versions at once (``SPEC_PINS`` below). Each has
its own folder, ``src/cli_agent_orchestrator/schemas/agent_plugins/<version>/``, and
its own ``PIN.json`` recording the upstream commit and the sha256 of every file.
Adding a version is one entry in ``SPEC_PINS`` plus a refresh run; the validator
picks it up from the folder (``agent_plugins/validation.py``).

Two modes, mirroring ``scripts/vendor_ext_apps_skills.py``:

``python scripts/vendor_agent_plugins_schemas.py``
    Refresh: fetch each schema of every version (or of ``--version``) from its
    pinned URL, write it into that version's folder, and rewrite its ``PIN.json``
    with the fetched bytes' sha256. **Requires network.**

``python scripts/vendor_agent_plugins_schemas.py --check``
    Drift guard: hash the on-disk vendored bytes of every version (or of
    ``--version``) and compare against its ``PIN.json``. Exits non-zero on any
    mismatch, missing file, or unreadable pin. **Deliberately offline** — this is
    the step wired into CI on every PR, and an offline check is the only kind that
    can run in the same air-gapped conditions §5.2 exists to protect.

``--verify-remote``
    Optional, network-gated: additionally re-fetch each pinned URL and confirm
    upstream still serves the pinned bytes. Exits 2 (distinct from 1 = verified
    mismatch) when the network is unavailable, so a caller can treat
    "unverifiable" differently from "wrong".

Not vendored: ``hooks.schema.json`` (Agent Plugins 1.1.0). Nothing in CAO loads it.
A 1.1.0 package's ``hooks.json`` is detected and reported as unsupported, and its
contents are never read, validated or run (§7.3, §11.3), so a vendored hooks schema
would be bytes with no reader. It is recorded in the 1.1.0 pin under
``not_vendored`` so the omission is deliberate and visible. Vendor it, with a test
that loads it, in the change that implements hooks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_ROOT = ROOT / "src" / "cli_agent_orchestrator" / "schemas" / "agent_plugins"

SPEC_REPOSITORY = "https://github.com/agentplugins/agent-plugins-spec"

FETCH_TIMEOUT_S = 30


@dataclass(frozen=True)
class SpecPin:
    """What one vendored specification version is pinned to."""

    version: str
    specification_url: str
    commit: str
    """The full upstream commit the bytes were taken from."""

    files: Tuple[str, ...]
    """Schema files vendored, in the order they are reported."""

    default_policy: str
    """Written into a new ``PIN.json``. A refresh keeps the policy text already there."""

    not_vendored: Mapping[str, str]
    """Upstream schema files deliberately left out, each with the reason."""

    @property
    def source_base_url(self) -> str:
        return f"https://agent-plugins.org/schemas/{self.version}/"


_POLICY_TAIL = (
    "CAO does not track upstream: re-vendoring is a deliberate act "
    "(`make refresh-agent-plugins-schemas`) that changes these hashes in a reviewable "
    "commit. A `make check-agent-plugins-schemas` failure therefore means the vendored "
    "bytes changed, NOT that upstream moved -- investigate the local change before "
    "updating the pin. Section 5.2 forbids retrieving a schema while loading a plugin, "
    "so these bytes are the only schemas CAO ever validates against."
)

# --- Pins ------------------------------------------------------------------
# One entry per supported specification version, oldest first. The 1.0.0 entry
# reproduces the committed 1.0.0 pin exactly; do not edit it.
SPEC_PINS: Dict[str, SpecPin] = {
    "1.0.0": SpecPin(
        version="1.0.0",
        specification_url="https://agent-plugins.org/specification",
        commit="b78a4f162d92c4b09ee205a11f59a6187926d947",
        files=("plugin.schema.json", "mcp.schema.json"),
        default_policy=(
            "Pinned to the schema bytes agent-plugins.org currently serves for this "
            "version, recorded here by sha256 and by the upstream commit they were taken "
            "from. " + _POLICY_TAIL
        ),
        not_vendored={},
    ),
    "1.1.0": SpecPin(
        version="1.1.0",
        specification_url=f"{SPEC_REPOSITORY}/blob/v1.1.0/spec/1.1.0.md",
        commit="3d00b03add3144cf21697ece5b233cb2af41d886",
        files=("plugin.schema.json", "mcp.schema.json"),
        default_policy=(
            "Pinned to the schema bytes at the v1.1.0 tag of the specification "
            "repository, the commit recorded here, which agent-plugins.org serves for this "
            "version (the same sha256 values). " + _POLICY_TAIL
        ),
        not_vendored={
            "hooks.schema.json": (
                "CAO does not implement hooks. A hooks.json is detected and reported as "
                "unsupported but never read, validated or run, so no code loads this "
                "schema. Vendor it in the change that implements hooks."
            )
        },
    ),
}


class VendorError(RuntimeError):
    """Raised for any non-recoverable vendoring failure."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def schema_dir(version: str) -> Path:
    return SCHEMA_ROOT / version


def pin_path(version: str) -> Path:
    return schema_dir(version) / "PIN.json"


def _display(path: Path) -> str:
    """Repo-relative path for messages, falling back to absolute.

    An error message must never be the thing that raises. ``relative_to``
    throws for any path outside the repo, which happens whenever the schema
    directory is pointed elsewhere (tests, a vendored checkout).
    """
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _fetch(url: str) -> bytes:
    """Fetch ``url`` and return its raw bytes."""
    try:
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_S) as response:  # noqa: S310
            if response.status != 200:
                raise VendorError(f"GET {url} returned HTTP {response.status}")
            body: bytes = response.read()
    except urllib.error.URLError as exc:
        raise VendorError(f"could not fetch {url}: {exc}") from exc
    except OSError as exc:
        raise VendorError(f"could not fetch {url}: {exc}") from exc
    if not body:
        raise VendorError(f"GET {url} returned an empty body")
    return body


def _existing_policy(spec: SpecPin) -> str:
    """The policy text already in this version's pin, else the default."""
    try:
        policy = json.loads(pin_path(spec.version).read_text(encoding="utf-8")).get("pin_policy")
    except (OSError, ValueError, AttributeError):
        policy = None
    return policy if isinstance(policy, str) and policy.strip() else spec.default_policy


def _render_pin(spec: SpecPin, hashes: Dict[str, str]) -> str:
    """Render ``PIN.json`` deterministically from the fetched hashes."""
    pin: Dict[str, object] = {
        "specification": "Agent Plugins",
        "version": spec.version,
        "specification_url": spec.specification_url,
        "specification_repository": SPEC_REPOSITORY,
        "specification_commit": spec.commit,
        "pin_policy": _existing_policy(spec),
        "source_base_url": spec.source_base_url,
        "files": {
            filename: {
                "url": f"{spec.source_base_url}{filename}",
                "schema_id": f"{spec.source_base_url}{filename}",
                "sha256": hashes[filename],
            }
            for filename in spec.files
        },
    }
    if spec.not_vendored:
        pin["not_vendored"] = dict(spec.not_vendored)
    return json.dumps(pin, indent=2) + "\n"


def load_pin(version: str) -> Dict[str, Dict[str, str]]:
    """Return one version's ``PIN.json`` ``files`` mapping.

    Raises:
        VendorError: If the pin is missing, unparseable, or does not describe
            every schema file this script vendors for that version.
    """
    spec = SPEC_PINS[version]
    path = pin_path(version)
    if not path.is_file():
        raise VendorError(f"{version}: pin file missing: {_display(path)}")
    try:
        pin = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise VendorError(f"{version}: pin file is not valid JSON: {exc}") from exc

    files = pin.get("files")
    if not isinstance(files, dict):
        raise VendorError(f"{version}: pin file has no 'files' object")
    for filename in spec.files:
        entry = files.get(filename)
        if not isinstance(entry, dict) or not entry.get("sha256"):
            raise VendorError(f"{version}: pin file records no sha256 for {filename}")
    return files


def _refresh(versions: Sequence[str]) -> int:
    """Fetch every canonical schema of each version, write it, and rewrite the pin."""
    for version in versions:
        spec = SPEC_PINS[version]
        hashes: Dict[str, str] = {}
        schema_dir(version).mkdir(parents=True, exist_ok=True)
        for filename in spec.files:
            url = f"{spec.source_base_url}{filename}"
            body = _fetch(url)
            (schema_dir(version) / filename).write_bytes(body)
            hashes[filename] = _sha256(body)
            print(
                f"  {version}: fetched {filename} ({len(body)} bytes, sha256 {hashes[filename][:12]}…)"
            )
        pin_path(version).write_text(_render_pin(spec, hashes), encoding="utf-8")
        print(
            f"Vendored {len(spec.files)} Agent Plugins {version} schemas into "
            f"{_display(schema_dir(version))}/ and rewrote PIN.json"
        )
    return 0


def _check_local(versions: Sequence[str]) -> Tuple[List[str], Dict[str, Dict[str, str]]]:
    """Hash the on-disk schemas of each version against its ``PIN.json``.

    Returns:
        A ``(problems, recorded_hashes)`` pair, the hashes keyed by version.
        ``problems`` is empty when every vendored file is present and matches.
    """
    problems: List[str] = []
    recorded_by_version: Dict[str, Dict[str, str]] = {}
    for version in versions:
        pinned = load_pin(version)
        recorded = {name: entry["sha256"] for name, entry in pinned.items()}
        recorded_by_version[version] = recorded
        for filename in SPEC_PINS[version].files:
            path = schema_dir(version) / filename
            if not path.is_file():
                problems.append(f"{version}: vendored schema missing: {_display(path)}")
                continue
            actual = _sha256(path.read_bytes())
            expected = recorded[filename]
            if actual != expected:
                problems.append(
                    f"{version}: {filename}: on-disk sha256 {actual} does not match pinned {expected}"
                )
    return problems, recorded_by_version


def _verify_remote(recorded_by_version: Dict[str, Dict[str, str]]) -> Tuple[List[str], bool]:
    """Re-fetch each pinned URL and compare against the recorded hashes.

    Returns:
        A ``(problems, reachable)`` pair. ``reachable`` is ``False`` when the
        network (or the schema host) could not be reached at all, which callers
        report as "unverifiable" rather than "mismatched".
    """
    problems: List[str] = []
    for version, recorded in recorded_by_version.items():
        spec = SPEC_PINS[version]
        for filename in spec.files:
            url = f"{spec.source_base_url}{filename}"
            try:
                body = _fetch(url)
            except VendorError as exc:
                print(f"Remote verification could not reach the pin: {exc}", file=sys.stderr)
                return problems, False
            actual = _sha256(body)
            if actual != recorded[filename]:
                problems.append(
                    f"{version}: {filename}: upstream sha256 {actual} no longer matches pinned "
                    f"{recorded[filename]} — upstream changed the published schema"
                )
    return problems, True


def _summary(versions: Sequence[str]) -> str:
    total = sum(len(SPEC_PINS[v].files) for v in versions)
    return f"{total} vendored Agent Plugins schemas ({', '.join(versions)}) match their PIN.json"


def _check(versions: Sequence[str], verify_remote: bool) -> int:
    try:
        problems, recorded = _check_local(versions)
    except VendorError as exc:
        print(f"Agent Plugins schema pin is unusable: {exc}", file=sys.stderr)
        return 1

    unverifiable = False
    if verify_remote and not problems:
        remote_problems, reachable = _verify_remote(recorded)
        problems.extend(remote_problems)
        unverifiable = not reachable

    if problems:
        print("Vendored Agent Plugins schemas are OUT OF SYNC with the pin:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print(
            "\nRun: python scripts/vendor_agent_plugins_schemas.py  (then commit the result)",
            file=sys.stderr,
        )
        return 1

    if unverifiable:
        print(f"OK (local): {_summary(versions)}; remote verification was skipped (network-gated).")
        return 2

    scope = "local + remote" if verify_remote else "local"
    print(f"OK ({scope}): {_summary(versions)}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify vendored bytes against each PIN.json instead of writing (offline).",
    )
    parser.add_argument(
        "--verify-remote",
        action="store_true",
        help="With --check, additionally re-fetch upstream and compare (network-gated).",
    )
    parser.add_argument(
        "--version",
        action="append",
        choices=sorted(SPEC_PINS),
        help="Limit to one specification version; repeatable. Default: every supported version.",
    )
    args = parser.parse_args(argv)
    versions = list(args.version) if args.version else list(SPEC_PINS)

    if args.check:
        return _check(versions, verify_remote=args.verify_remote)

    if args.verify_remote:
        parser.error("--verify-remote is only meaningful with --check")

    try:
        return _refresh(versions)
    except VendorError as exc:
        print(f"Vendoring failed: {exc}", file=sys.stderr)
        print(
            f"Refreshing requires network access to agent-plugins.org. Run this where "
            f"the network is available, then commit {_display(SCHEMA_ROOT)}/.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
