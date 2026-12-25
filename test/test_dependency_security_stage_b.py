"""Stage B suppressions must obey the same 14-day policy as stage C."""

import importlib.util
import os
import subprocess
from datetime import date, datetime, timedelta, timezone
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


def test_stage_b_does_not_validate_forbidden_root_trivy_ignore(tmp_path):
    (tmp_path / ".trivyignore.yaml").write_text("not a valid ignore file\n")
    audit.check_stage_b_ignores(tmp_path, TODAY)


@pytest.mark.parametrize("days,valid", [(15, False), (14, True)])
def test_stage_b_expiry(tmp_path, monkeypatch, days, valid):
    added = TODAY.isoformat()
    expiry = (TODAY + timedelta(days=days)).isoformat()
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(
        f'[advisories]\nignore = [\n  # added: {added} expired_at: {expiry}\n  "RUSTSEC-2026-0001",\n]\n'
    )
    if valid:
        monkeypatch.setattr(
            audit,
            "entry_added_dates",
            lambda root, path, base, ids, today: {entry_id: today for entry_id in ids},
        )
        audit.check_stage_b_ignores(tmp_path, TODAY)
    else:
        with pytest.raises(audit.IgnoreFileError, match="14"):
            audit.check_stage_b_ignores(tmp_path, TODAY)


def test_stage_b_missing_added_is_rejected(tmp_path):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text('[advisories]\nignore = ["RUSTSEC-2026-0001"]\n')
    with pytest.raises(audit.IgnoreFileError, match="added"):
        audit.check_stage_b_ignores(tmp_path, TODAY)


def test_stage_b_empty_ignore_before_multiline_db_urls_passes(tmp_path):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(
        '[advisories]\nignore = []\ndb-urls = [\n  "https://example.org/advisory-db",\n]\n'
    )
    audit.check_stage_b_ignores(tmp_path, TODAY)


def test_stage_b_undated_single_line_ignore_before_multiline_db_urls_fails(tmp_path):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(
        '[advisories]\nignore = ["RUSTSEC-2026-0001"]\ndb-urls = [\n'
        '  "https://example.org/advisory-db",\n]\n'
    )
    with pytest.raises(audit.IgnoreFileError, match="each ignore needs added and expired_at"):
        audit.check_stage_b_ignores(tmp_path, TODAY)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('[advisories]\nignore = ["RUSTSEC-2026-0001"\n', "unreadable"),
        (
            '[advisories]\nignore = [{ id = "RUSTSEC-2026-0001", reason = "test" }]\n',
            "must be a list of IDs",
        ),
        ('[advisories]\n  ignore = ["RUSTSEC-2026-0001"]\n', "missing dated ignore entries"),
        (
            '[advisories]\nignore = [\n  "RUSTSEC-2026-0001",\n]\n',
            "each ignore needs added and expired_at",
        ),
    ],
    ids=["invalid-toml", "table-entry", "indented-key", "missing-date"],
)
def test_stage_b_unreadable_or_undated_ignores_fail_closed(tmp_path, content, message):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(content)
    with pytest.raises(audit.IgnoreFileError, match=message):
        audit.check_stage_b_ignores(tmp_path, TODAY)


@pytest.mark.parametrize(
    "reason",
    ["# ]", "# see [RUSTSEC-2026-0001]"],
    ids=["comment-bracket", "bracketed-reason"],
)
def test_stage_b_ignore_accepts_bracket_in_reason_comment(tmp_path, monkeypatch, reason):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(
        f"[advisories]\nignore = [\n  {reason}\n"
        "  # added: 2026-11-18 expired_at: 2026-12-01\n"
        '  "RUSTSEC-2026-0001",\n]\n'
    )
    monkeypatch.setattr(
        audit,
        "entry_added_dates",
        lambda root, path, base, ids, today: {entry_id: today for entry_id in ids},
    )
    audit.check_stage_b_ignores(tmp_path, TODAY)


@pytest.mark.parametrize(
    ("added", "expiry", "message"),
    [
        ("2026-11-19", "2026-11-20", "added 2026-11-19 is in the future"),
        ("2026-11-01", "2026-11-16", "expired_at is 15 days after added"),
        ("2026-11-18", "2026-12-03", "expired_at is 15 days after added"),
    ],
)
def test_shared_ignore_date_errors_show_offending_values(added, expiry, message):
    with pytest.raises(audit.IgnoreFileError, match=message) as error:
        audit._check_ignore_dates(added, expiry, TODAY, "RUSTSEC-2026-0001")
    assert (added if "future" in message else expiry) in str(error.value)


@pytest.mark.parametrize("days_ago", [0, 1])
def test_expired_cargo_deny_entry_fails_closed(tmp_path, days_ago):
    (tmp_path / "tui").mkdir()
    expiry = (TODAY - timedelta(days=days_ago)).isoformat()
    (tmp_path / "tui" / "deny.toml").write_text(
        f'[advisories]\nignore = [\n  # added: 2026-11-10 expired_at: {expiry}\n  "RUSTSEC-2026-0001",\n]\n'
    )
    with pytest.raises(audit.IgnoreFileError, match="expired"):
        audit.check_stage_b_ignores(tmp_path, TODAY)


def test_checked_in_stage_b_ignores_pass(monkeypatch):
    monkeypatch.setattr(
        audit,
        "entry_added_dates",
        lambda root, path, base, ids, today: {entry_id: today for entry_id in ids},
    )
    audit.check_stage_b_ignores(ROOT, datetime.now(timezone.utc).date())


def test_stage_b_ignores_fail_in_a_shallow_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    (source / "tui").mkdir()
    today = datetime.now(timezone.utc).date()
    (source / "tui" / "deny.toml").write_text(
        f"[advisories]\nignore = [\n  # added: {today} expired_at: {today + timedelta(days=14)}\n"
        '  "RUSTSEC-2026-0001",\n]\n'
    )
    subprocess.run(["git", "add", "tui/deny.toml"], cwd=source, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=local",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "ignore",
        ],
        cwd=source,
        check=True,
    )
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{source}", str(shallow)], check=True
    )
    assert (
        subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"],
            cwd=shallow,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "true"
    )
    with pytest.raises(audit.IgnoreFileError, match="this checkout is shallow"):
        audit.check_stage_b_ignores(shallow, today)


def test_stage_b_errors_fail_the_gate_before_scanning(tmp_path):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text('[advisories]\nignore = ["RUSTSEC-2026-0001"]\n')
    report = audit.scan(tmp_path, shipped={}, today=TODAY)
    assert report["status"] == "error"
    assert "added" in report["error"]


def test_stage_b_missing_history_result_fails_closed(tmp_path, monkeypatch):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(
        '[advisories]\nignore = [\n  # added: 2026-11-17 expired_at: 2026-11-24\n  "RUSTSEC-2026-0001",\n]\n'
    )
    monkeypatch.setattr(audit, "entry_added_dates", lambda *args: {})
    with pytest.raises(audit.IgnoreFileError, match="missing history"):
        audit.check_stage_b_ignores(tmp_path, TODAY)


def test_stage_b_unreadable_base_history_fails_closed(tmp_path):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(
        '[advisories]\nignore = [\n  # added: 2026-11-17 expired_at: 2026-11-24\n  "RUSTSEC-2026-0001",\n]\n'
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    with pytest.raises(audit.IgnoreFileError, match="cannot read the history"):
        audit.check_stage_b_ignores(tmp_path, TODAY, base_rev="missing-base-revision")


@pytest.mark.parametrize("days,valid", [(14, True), (15, False)])
def test_stage_b_git_date_boundary(tmp_path, monkeypatch, days, valid):
    (tmp_path / "tui").mkdir()
    expiry = (date(2026, 11, 10) + timedelta(days=days)).isoformat()
    (tmp_path / "tui" / "deny.toml").write_text(
        f'[advisories]\nignore = [\n  # added: 2026-11-17 expired_at: {expiry}\n  "RUSTSEC-2026-0001",\n]\n'
    )
    monkeypatch.setattr(
        audit,
        "entry_added_dates",
        lambda root, path, base, ids, today: {entry_id: date(2026, 11, 10) for entry_id in ids},
    )
    if valid:
        audit.check_stage_b_ignores(tmp_path, TODAY)
    else:
        with pytest.raises(audit.IgnoreFileError, match="first added"):
            audit.check_stage_b_ignores(tmp_path, TODAY)


def test_scan_uses_base_history_for_stage_b(tmp_path, monkeypatch):
    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "deny.toml").write_text(
        '[advisories]\nignore = [\n  # added: 2026-11-17 expired_at: 2026-11-24\n  "RUSTSEC-2026-0001",\n]\n'
    )
    monkeypatch.setattr(
        audit,
        "entry_added_dates",
        lambda root, path, base, ids, today: {
            entry_id: date(2026, 10, 1) if base == "base" else TODAY for entry_id in ids
        },
    )
    report = audit.scan(tmp_path, shipped={}, today=TODAY, base_rev="base")
    assert report["status"] == "error" and "first added" in report["error"]


def test_stage_b_renewal_cannot_reset_git_date(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "tui").mkdir()
    path = tmp_path / "tui" / "deny.toml"

    def content(added, expiry):
        return (
            f"[advisories]\nignore = [\n  # added: {added} expired_at: {expiry}\n"
            '  "RUSTSEC-2026-0001",\n]\n'
        )

    path.write_text(content("2026-10-01", "2026-10-14"))
    subprocess.run(["git", "add", path.relative_to(tmp_path).as_posix()], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=local",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "old ignore",
        ],
        cwd=tmp_path,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_DATE": "2026-10-01T12:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-10-01T12:00:00+00:00",
        },
    )
    path.write_text(content("2026-11-17", "2026-11-24"))
    expected = "first added"
    with pytest.raises(audit.IgnoreFileError, match=expected):
        audit.check_stage_b_ignores(tmp_path, TODAY)
    report = audit.scan(tmp_path, shipped={}, today=TODAY)
    assert report["status"] == "error" and expected in report["error"]
    path.write_text(
        content("2026-11-17", "2026-11-24").replace("RUSTSEC-2026-0001", "RUSTSEC-2026-0002")
    )
    audit.check_stage_b_ignores(tmp_path, TODAY)
