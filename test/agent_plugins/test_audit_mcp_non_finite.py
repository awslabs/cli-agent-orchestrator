"""The audit validator refuses a non-finite number in ``mcp.json`` as CAO does (#1842).

CAO refuses the whole file at the read site as ``mcp.invalid_json``, with the key path,
and delivers none of its servers (``load_and_map``). The audit script
(``cao-agent-plugin-audit/scripts/validate_agent_plugin.py``) is standalone and cannot
import CAO, so it carries a ported walk. Each value below is run through both, so a
verdict that disagrees with CAO's own fails here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cli_agent_orchestrator.agent_plugins.mcp_mapping import load_and_map
from cli_agent_orchestrator.agent_plugins.validation import validate_plugin

from .conftest import MCP_SCHEMA_ID, build_plugin

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDIT_SCRIPT = (
    REPO_ROOT / "skills" / "cao-agent-plugin-audit" / "scripts" / "validate_agent_plugin.py"
)

KEY_PATH = "mcp.json.mcpServers.demo.timeout"


def _mcp_text(literal: str) -> str:
    # A clean sibling beside the entry that holds the value: CAO refuses the file whole.
    return (
        '{"$schema": "%s", "mcpServers": {'
        '"ok": {"type": "stdio", "command": "ok-server"}, '
        '"demo": {"type": "stdio", "command": "demo-server", "timeout": %s}}}'
        % (MCP_SCHEMA_ID, literal)
    )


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


def _mcp_lines(result: subprocess.CompletedProcess) -> list:
    return [line for line in result.stdout.splitlines() if "mcp." in line or "mcp.json" in line]


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
def test_the_audit_and_cao_refuse_the_whole_file_with_the_same_code(tmp_path, literal):
    root = build_plugin(tmp_path / "p", "demo", mcp_text=_mcp_text(literal))

    cao = load_and_map(root, tmp_path / "data")
    assert [f.code for f in cao.findings] == ["mcp.invalid_json"]
    assert cao.servers == ()
    assert KEY_PATH in cao.findings[0].message

    audit = _audit(root)
    lines = _mcp_lines(audit)
    assert any(
        line.startswith("SKIPPED") and "mcp.invalid_json [mcp.json]" in line and KEY_PATH in line
        for line in lines
    ), audit.stdout
    # Not reported as a per-entry schema failure, and not reported as a valid file.
    assert not any("mcp.invalid " in line for line in lines), audit.stdout
    assert not any("valid against the bundled mcp.schema.json" in line for line in lines)


def test_the_audit_says_what_it_found_in_its_own_words(tmp_path):
    root = build_plugin(tmp_path / "p", "demo", mcp_text=_mcp_text("NaN"))
    line = next(
        line for line in _audit(root).stdout.splitlines() if "mcp.invalid_json [mcp.json]" in line
    )
    assert line.startswith("SKIPPED")
    assert "mcp.json holds a non-finite number at mcp.json.mcpServers.demo.timeout;" in line
    assert "none of its servers are delivered" in line
    assert "not valid JSON" not in line and "could not be parsed" not in line


def test_a_non_finite_number_in_a_list_names_its_index(tmp_path):
    text = (
        '{"$schema": "%s", "mcpServers": {"demo": {"type": "stdio", '
        '"command": "demo-server", "args": ["--ok", NaN]}}}' % MCP_SCHEMA_ID
    )
    root = build_plugin(tmp_path / "p", "demo", mcp_text=text)
    assert (
        "mcp.json.mcpServers.demo.args[1]" in load_and_map(root, tmp_path / "d").findings[0].message
    )
    audit = _audit(root)
    assert "mcp.invalid_json [mcp.json]" in audit.stdout
    assert "mcp.json.mcpServers.demo.args[1]" in audit.stdout


def test_a_finite_number_is_left_to_the_schema_as_before(tmp_path):
    text = _mcp_text("1.5")
    root = build_plugin(tmp_path / "p", "demo", mcp_text=text)
    cao = load_and_map(root, tmp_path / "data")
    assert [f.code for f in cao.findings] == ["mcp.server_invalid"]

    audit = _audit(root)
    assert "mcp.invalid_json" not in audit.stdout
    assert any("mcp.invalid " in line for line in _mcp_lines(audit)), audit.stdout


def test_a_clean_mcp_json_is_still_valid(tmp_path):
    root = build_plugin(tmp_path / "p", "demo", with_mcp=True)
    audit = _audit(root)
    assert "mcp.invalid_json" not in audit.stdout
    assert "mcp.json: valid against the bundled mcp.schema.json" in audit.stdout


def test_a_document_too_deep_to_walk_is_refused_as_cao_does(tmp_path, monkeypatch):
    # CAO catches RecursionError in the same ``except`` as a parse error and reports
    # ``mcp.invalid_json``; the audit's walk must not crash instead.
    spec = importlib.util.spec_from_file_location("_audit_validator_deep", AUDIT_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def too_deep(*_args, **_kwargs):
        raise RecursionError

    monkeypatch.setattr(module, "_first_non_finite_number", too_deep)
    root = build_plugin(tmp_path / "p", "demo", with_mcp=True)
    report = module.Report()
    module.check_mcp(root, {}, report)
    assert any("mcp.invalid_json" in line and "too deeply" in line for line in report.lines)


# ``json.loads`` itself raises ``RecursionError``, before any walk runs. On Python 3.14 its
# limit is the size of the stack, not a count: with 16 MB, 100,000 levels are still read.
_TOO_DEEP = "[" * 1_000_000 + "]" * 1_000_000


def test_an_mcp_json_that_json_cannot_read_is_refused_as_cao_does(tmp_path):
    root = build_plugin(tmp_path / "p", "demo", mcp_text=_TOO_DEEP)

    cao = load_and_map(root, tmp_path / "data")
    assert [f.code for f in cao.findings] == ["mcp.invalid_json"]
    assert cao.servers == ()

    audit = _audit(root)
    # Exit 1 is "a finding"; a crash on the RecursionError would be exit 2.
    assert audit.returncode == 1, audit.stderr
    assert any(
        line.startswith("SKIPPED") and "mcp.invalid_json [mcp.json]" in line
        for line in audit.stdout.splitlines()
    ), audit.stdout


def test_a_plugin_json_that_json_cannot_read_is_reported_as_cao_does(tmp_path):
    root = build_plugin(tmp_path / "p", "demo", manifest_text=_TOO_DEEP)

    cao = validate_plugin(root)
    assert "manifest.invalid_json" in [f.code for f in cao.findings]

    audit = _audit(root)
    assert audit.returncode == 1, audit.stderr
    assert any(
        line.startswith("FATAL") and "manifest.invalid_json [plugin.json]" in line
        for line in audit.stdout.splitlines()
    ), audit.stdout


def _mcp_text_with_key(key: str) -> str:
    return (
        '{"$schema": %s, "mcpServers": {%s: {"type": "stdio", "command": "demo-server", '
        '"timeout": NaN}}}' % (json.dumps(MCP_SCHEMA_ID), json.dumps(key))
    )


def _invalid_json_line(audit: subprocess.CompletedProcess) -> str:
    lines = [line for line in audit.stdout.splitlines() if "mcp.invalid_json [mcp.json]" in line]
    assert len(lines) == 1, audit.stdout
    return lines[0]


@pytest.mark.parametrize(
    "key",
    [
        "x\x1b]52;c;QUFB\x07",  # OSC 52
        "x\x1b[2J\x1b[H",  # CSI
        "x\x9b2J",  # the 8-bit CSI
        "x\r\n  FATAL fake finding",  # a forged line
        "x\u2028y",  # line separator
        "x\u202eyz",  # right-to-left override
        "x\u200b\ufeffy",  # zero-width and BOM
        "x\ud800y",  # a lone surrogate
    ],
)
def test_a_key_that_acts_on_a_terminal_is_escaped_in_the_audit_output(tmp_path, key):
    root = build_plugin(tmp_path / "p", "demo", mcp_text=_mcp_text_with_key(key))
    audit = _audit(root)
    assert audit.returncode == 1, audit.stderr
    # The whole output, not only the finding: the only control character is the newline.
    assert all(char.isprintable() or char == "\n" for char in audit.stdout), ascii(audit.stdout)
    line = _invalid_json_line(audit)
    assert "mcp.json.mcpServers.x" in line and "\\" in line


def test_the_osc_52_key_is_rendered_as_text_in_the_audit_output(tmp_path):
    root = build_plugin(tmp_path / "p", "demo", mcp_text=_mcp_text_with_key("x\x1b]52;c;QUFB\x07"))
    assert "mcp.json.mcpServers.x\\x1b]52;c;QUFB\\x07.timeout" in _audit(root).stdout


@pytest.mark.parametrize("fill", ["k", "\x1b", "\u202e"])
def test_a_one_megabyte_key_is_capped_in_the_audit_output(tmp_path, fill):
    root = build_plugin(tmp_path / "p", "demo", mcp_text=_mcp_text_with_key(fill * 1_000_000))
    audit = _audit(root)
    line = _invalid_json_line(audit)
    assert len(line) < 600, len(line)
    assert len(audit.stdout) < 3000, len(audit.stdout)
    assert "1000028 characters in all" in line
    assert all(char.isprintable() or char == "\n" for char in audit.stdout)


def test_printable_keys_render_byte_for_byte_in_the_audit_output(tmp_path):
    key = "clé.値 [0] a-b_c\\d"
    root = build_plugin(tmp_path / "p", "demo", mcp_text=_mcp_text_with_key(key))
    line = _invalid_json_line(_audit(root))
    assert f"at mcp.json.mcpServers.{key}.timeout;" in line
    assert "characters in all" not in line
