"""Stage B suppressions must obey the same 14-day policy as stage C."""

import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "dependency_security_stage_b", ROOT / "scripts/dependency_security.py"
)
assert spec is not None and spec.loader is not None
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
TODAY = date(2026, 11, 18)


@pytest.mark.parametrize("days,valid", [(15, False), (14, True)])
@pytest.mark.parametrize("format_name", ["deny", "trivy"])
def test_stage_b_expiry(tmp_path, days, valid, format_name):
    added = TODAY.isoformat()
    expiry = (TODAY + timedelta(days=days)).isoformat()
    if format_name == "deny":
        (tmp_path / "tui").mkdir()
        (tmp_path / "tui" / "deny.toml").write_text(
            f'[advisories]\nignore = [\n  # added: {added} expired_at: {expiry}\n  "RUSTSEC-2026-0001",\n]\n'
        )
    else:
        (tmp_path / ".trivyignore.yaml").write_text(
            f"vulnerabilities:\n  # added: {added}\n  - id: CVE-2026-0001\n    expired_at: {expiry}\n    statement: Not reachable\n"
        )
    if valid:
        audit.check_stage_b_ignores(tmp_path, TODAY)
    else:
        with pytest.raises(audit.IgnoreFileError, match="14"):
            audit.check_stage_b_ignores(tmp_path, TODAY)


@pytest.mark.parametrize("format_name", ["deny", "trivy"])
def test_stage_b_missing_added_is_rejected(tmp_path, format_name):
    if format_name == "deny":
        (tmp_path / "tui").mkdir()
        (tmp_path / "tui" / "deny.toml").write_text(
            '[advisories]\nignore = ["RUSTSEC-2026-0001"]\n'
        )
    else:
        (tmp_path / ".trivyignore.yaml").write_text(
            "vulnerabilities:\n  - id: CVE-2026-0001\n    expired_at: 2026-12-01\n"
        )
    with pytest.raises(audit.IgnoreFileError, match="added"):
        audit.check_stage_b_ignores(tmp_path, TODAY)


@pytest.mark.parametrize("days_ago", [0, 1])
def test_expired_cargo_deny_entry_fails_closed(tmp_path, days_ago):
    (tmp_path / "tui").mkdir()
    expiry = (TODAY - timedelta(days=days_ago)).isoformat()
    (tmp_path / "tui" / "deny.toml").write_text(
        f'[advisories]\nignore = [\n  # added: 2026-11-10 expired_at: {expiry}\n  "RUSTSEC-2026-0001",\n]\n'
    )
    with pytest.raises(audit.IgnoreFileError, match="expired"):
        audit.check_stage_b_ignores(tmp_path, TODAY)


def test_checked_in_stage_b_ignores_pass():
    audit.check_stage_b_ignores(ROOT, TODAY)


def test_stage_b_errors_fail_the_gate_before_scanning(tmp_path):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text('[advisories]\nignore = ["RUSTSEC-2026-0001"]\n')
    report = audit.scan(tmp_path, shipped={}, today=TODAY)
    assert report["status"] == "error"
    assert "added" in report["error"]
