"""The audit validator gives the verdict ``cao plugin validate`` gives (#1771).

The script is standalone and cannot import CAO, so it restates CAO's per-version rules.
Every package of the shared corpus is run through both, so drift fails here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cli_agent_orchestrator.agent_plugins.validation import validate_plugin

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDIT_SCRIPT = (
    REPO_ROOT / "skills" / "cao-agent-plugin-audit" / "scripts" / "validate_agent_plugin.py"
)
CORPUS = Path(__file__).parent / "fixtures" / "corpus"
CASES = sorted(p.name for p in CORPUS.iterdir() if p.is_dir() and not p.name.startswith("_"))
_FINDING = re.compile(r"^(FATAL|SKIPPED|LIMIT|WARNING|ADVISORY) +(\S+) ")


def _audit(root: Path) -> subprocess.CompletedProcess:
    # CAO_AGENT_PLUGINS_ENABLED would make the audit also shell out to `cao plugin validate`.
    env = {k: v for k, v in os.environ.items() if k != "CAO_AGENT_PLUGINS_ENABLED"}
    return subprocess.run(
        [sys.executable, str(AUDIT_SCRIPT), str(root)],
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
        env=env,
    )


@pytest.mark.parametrize("case", CASES)
def test_the_audit_and_cao_give_the_same_verdict(case):
    cao = validate_plugin(CORPUS / case)
    audit = _audit(CORPUS / case)
    assert audit.returncode in (0, 1), audit.stderr
    found = [m.groups() for m in map(_FINDING.match, audit.stdout.splitlines()) if m]
    codes = {code for _, code in found}

    assert cao.loadable == all(severity != "FATAL" for severity, _ in found), audit.stdout
    cao_codes = {f.code for f in cao.findings}
    # Same verdict means the same loadability and the same affected parts. The exit
    # status is the audit's own rule: 1 for anything above `info`, while
    # `cao plugin validate` still exits 0 for a loadable package.
    assert audit.returncode == int(
        any(f.severity.value != "info" for f in cao.findings)
    ), audit.stdout
    # Whether MCP is affected. The two may name a different code for one bad server.
    assert any(c.startswith("mcp.") for c in cao_codes) == any(
        c.startswith("mcp.") for c in codes
    ), audit.stdout
    for code in (
        "mcp.schema_version_mismatch",
        "hooks.unsupported",
        "manifest.unknown_field",
        "manifest.extensions_not_object",
    ):
        if cao.loadable:
            assert (code in cao_codes) == (code in codes), audit.stdout
    if cao.loadable:
        listed = re.search(r"discovered skills: (.*?)\. Read them", audit.stdout)
        assert listed, audit.stdout
        assert set(listed[1].split(", ")) - {"(none)"} == set(cao.skill_names)


def test_an_info_finding_from_cao_stays_advisory(tmp_path, monkeypatch):
    """``cao plugin validate`` exits 0 on an ``info`` finding, so the audit does too."""
    spec = importlib.util.spec_from_file_location("audit_validator", AUDIT_SCRIPT)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    verdict = {"loadable": True, "findings": [{"code": "hooks.unsupported", "severity": "info"}]}
    monkeypatch.setenv("CAO_AGENT_PLUGINS_ENABLED", "1")
    monkeypatch.setattr(audit.shutil, "which", lambda name: "cao")
    monkeypatch.setattr(
        audit.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(verdict), ""),
    )
    report = audit.Report()

    audit.run_cao_validate(tmp_path, report)

    assert report.exit_status() == 0, report.lines
    assert report.counts[audit.ADVISORY] == 1


def test_a_rejected_package_gets_no_hooks_advisory(tmp_path):
    """CAO stops at a bad manifest, so the audit does not say the rest is loaded."""
    schema = "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json"
    manifest = {"$schema": schema, "name": "demo", "extensions": []}
    (tmp_path / "plugin.json").write_text(json.dumps(manifest))
    (tmp_path / "hooks.json").write_text("{}")

    assert "hooks.unsupported" not in {f.code for f in validate_plugin(tmp_path).findings}
    audit = _audit(tmp_path)

    assert audit.returncode == 1, audit.stdout
    assert "hooks.unsupported" not in audit.stdout


@pytest.mark.parametrize("version", ["1.0.0", "1.1.0"])
@pytest.mark.parametrize("broken", ["schema", "pin"])
def test_the_audit_refuses_to_run_on_a_pin_mismatch(tmp_path, version, broken):
    skill = tmp_path / "skill"
    shutil.copytree(AUDIT_SCRIPT.parents[1], skill)
    if broken == "schema":
        schema = next(skill.rglob(f"{version}/plugin.schema.json"))
        schema.write_bytes(schema.read_bytes() + b"\n")
    else:
        pin = tmp_path / "schemas" / "agent_plugins" / version / "PIN.json"
        pin.parent.mkdir(parents=True)
        pin.write_text(json.dumps({"files": {"plugin.schema.json": {"sha256": "0" * 64}}}))
    script = skill / "scripts" / AUDIT_SCRIPT.name
    run = subprocess.run(
        [sys.executable, str(script), str(CORPUS / CASES[0])],
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert run.returncode == 2, run.stdout + run.stderr
    assert version in run.stdout + run.stderr
