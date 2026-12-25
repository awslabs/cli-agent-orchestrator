"""Review follow-ups for #1398: extras in the shipped set, ignore-file date rules, path-less
entries, and a fail-closed top level. Reuses the fixtures of test_dependency_security_shipped.py."""

from __future__ import annotations

import json
import os
import shutil
from datetime import date
from pathlib import Path
from test.test_dependency_security_shipped import (  # noqa: F401  (fixture re-export)
    TODAY,
    _no_ci_event,
    audit,
    ignore_yaml,
    pkg,
    repository,
    run_gate,
    trivy_report,
    vuln,
    web_shipped,
)

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB_HIGH = {
    "web/package-lock.json": (
        [pkg("react", "18.3.1"), pkg("example-shipped", "1.0.0")],
        [vuln("example-shipped", "1.0.0")],
    )
}


# ── MUST-FIX 1: optional extras are shipped ──────────────────────────────────


def test_uv_export_includes_every_optional_extra(monkeypatch):
    seen = {}

    def fake(command, cwd):
        seen["command"] = command
        return "click==8.1.7\nopentelemetry-sdk==1.27.0\n"

    monkeypatch.setattr(audit, "_run_producer", fake)
    audit.shipped_python_set(ROOT)
    assert "--all-extras" in seen["command"]
    assert "--locked" in seen["command"] and "--frozen" not in seen["command"]
    assert "--no-dev" in seen["command"]


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_real_uv_export_contains_the_otel_and_agui_extras():
    names = {name.lower().replace("_", "-") for name, _ in audit.shipped_python_set(ROOT)}
    assert {"opentelemetry-sdk", "ag-ui-protocol", "grpcio", "protobuf"} <= names
    assert "pytest" not in names  # dev-only stays out


# ── SHOULD-FIX 2: the 14-day cap cannot be dodged with a future `added` ───────


def _load(tmp_path, **fields):
    fields.setdefault("paths", ["web/package-lock.json"])
    path = tmp_path / "ignore.yaml"
    path.write_text(ignore_yaml(**fields))
    return audit.load_ignore_file(path, date.fromisoformat(TODAY))


def test_added_in_the_future_is_rejected(tmp_path):
    with pytest.raises(audit.IgnoreFileError, match="future"):
        _load(tmp_path, added="2026-11-30", expired_at="2026-12-07")


def test_added_today_with_a_full_14_days_is_accepted(tmp_path):
    entries = _load(tmp_path, added=TODAY, expired_at="2026-12-01")
    assert entries[0]["state"] == "valid"


def test_expiry_more_than_14_days_from_today_is_rejected(tmp_path):
    with pytest.raises(audit.IgnoreFileError, match="14"):
        _load(tmp_path, added=TODAY, expired_at="2026-12-02")


def test_future_added_through_the_gate_is_an_error(repository, tmp_path, monkeypatch):
    code, report, _ = run_gate(
        tmp_path,
        monkeypatch,
        trivy_report(**WEB_HIGH),
        web_shipped(("example-shipped", "1.0.0")),
        ignore=ignore_yaml(id="CVE-2099-20001", added="2026-12-20", expired_at="2026-12-27"),
    )
    assert code == audit.EXIT_ERROR == 2
    assert report["status"] == "error"


# ── #1400 G: an entry scoped to nothing is rejected (was a warning in round 1) ──


def test_pathless_entry_is_rejected_and_pathful_covers(repository, tmp_path, monkeypatch):
    code, report, _ = run_gate(
        tmp_path,
        monkeypatch,
        trivy_report(**WEB_HIGH),
        web_shipped(("example-shipped", "1.0.0")),
        ignore=ignore_yaml(paths=None),  # None drops the field from the builder's output
    )
    assert code == audit.EXIT_ERROR == 2
    assert "paths" in report["error"] and "purl" in report["error"]

    pathful = tmp_path / "second"
    pathful.mkdir()
    code, report, _ = run_gate(
        pathful,
        monkeypatch,
        trivy_report(**WEB_HIGH),
        web_shipped(("example-shipped", "1.0.0")),
        ignore=ignore_yaml(paths=["web/package-lock.json"]),
    )
    assert code == 0
    assert report["findings"][0]["ignore"]["state"] == "valid"


# ── NOTE 7: an unexpected exception fails closed, never "blocked" ─────────────


def test_unexpected_exception_exits_2_with_a_report(repository, tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(audit, "dependency_paths", boom)
    code, report, out = run_gate(
        tmp_path,
        monkeypatch,
        trivy_report(**WEB_HIGH),
        web_shipped(("example-shipped", "1.0.0")),
    )
    assert code == audit.EXIT_ERROR == 2
    assert report["status"] == "error"
    assert "RuntimeError" in report["error"]
    assert report["findings"] is None and report["blocking"] is None
    assert (out / "summary.md").is_file()
    assert "No clean security verdict" in (out / "summary.md").read_text()


# ── #1400 round 2, item 1: the pull-request mode is explicit, and fails closed ──


def test_pull_request_mode_without_a_base_exits_2(repository, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    code, report, _ = run_gate(tmp_path, monkeypatch, trivy_report())
    assert code == audit.EXIT_ERROR == 2
    assert "BaseUnavailableError" in report["error"]


def test_push_mode_without_a_base_runs_the_gate(repository, tmp_path, monkeypatch):
    """The control: the same inputs outside a pull request reach a verdict."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    code, report, _ = run_gate(tmp_path, monkeypatch, trivy_report())
    assert code == 0 and report["status"] == "passed"


# ── #1400 round 2, P1: npm aliases ────────────────────────────────────────────

DOCS_ALIAS = {
    "docusaurus/package-lock.json": (
        [pkg("react", "18.3.1"), pkg("@slorber/react-helmet-async", "1.3.0")],
        [vuln("@slorber/react-helmet-async", "1.3.0", severity="CRITICAL")],
    )
}


def _docs_shipped(*names):
    from test.test_dependency_security_shipped import shipped_set

    return shipped_set(
        {
            "docusaurus/package-lock.json": [{"name": "react", "version": "18.3.1"}]
            + [{"name": n, "version": "1.3.0"} for n in names]
        }
    )


def test_aliased_bundled_package_blocks(repository, tmp_path, monkeypatch):
    """The recorder writes both names for an alias; Trivy's real name must then match."""
    code, report, _ = run_gate(
        tmp_path,
        monkeypatch,
        trivy_report(**DOCS_ALIAS),
        _docs_shipped("react-helmet-async", "@slorber/react-helmet-async"),
    )
    assert code == audit.EXIT_BLOCKED == 1
    assert report["findings"][0]["classification"] == "shipped"


def test_alias_folder_name_alone_does_not_match(repository, tmp_path, monkeypatch):
    """The control, and why the recorder must write the real name: folder name only misses."""
    code, report, _ = run_gate(
        tmp_path, monkeypatch, trivy_report(**DOCS_ALIAS), _docs_shipped("react-helmet-async")
    )
    assert code == 0
    assert report["findings"][0]["classification"] == "toolchain"


def test_checked_in_html_writer_patterns_match_aliased_real_names():
    import fnmatch
    import json as _json

    policy = _json.loads((ROOT / ".github" / "dependency-security" / "policy.json").read_text())
    patterns = policy["html_writers"]["docusaurus/package-lock.json"]
    for real in ("@slorber/react-helmet-async", "@docusaurus/react-loadable"):
        assert any(fnmatch.fnmatchcase(real, p) for p in patterns), real


# ── #1400 round 2, P2: a failed weekly scan must not clear the tracking issue ──


def _tracking_step():
    import yaml

    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "dependency-security.yml").read_text())
    steps = doc["jobs"]["toolchain-tracking"]["steps"]
    return next(s for s in steps if s.get("name") == "Open or update the tracking issue")


def _run_tracking(tmp_path, status, with_issue_body=False):
    """Run the step's own `run:` block with a fake `gh` and an open tracking issue 42."""
    import os
    import subprocess as sp

    report = tmp_path / "report"
    report.mkdir()
    (report / "report.json").write_text(
        json.dumps({"status": status, "error": "TimeoutExpired: x"})
    )
    if with_issue_body:
        (report / "toolchain-issue.md").write_text("findings\n")
    fake = tmp_path / "bin"
    fake.mkdir()
    calls = tmp_path / "calls"
    (fake / "gh").write_text(
        '#!/bin/bash\nprintf "%s\\n" "$*" >> "$GH_CALLS"\n'
        'if [ "$1 $2" = "issue list" ]; then echo 42; fi\nexit 0\n'
    )
    (fake / "gh").chmod(0o755)
    result = sp.run(
        ["bash", "-e", "-o", "pipefail", "-c", _tracking_step()["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}",
            "GH_CALLS": str(calls),
            "REVISION": "abc123",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result, calls.read_text() if calls.exists() else ""


def test_tracking_issue_is_not_cleared_after_a_gate_error(tmp_path):
    result, calls = _run_tracking(tmp_path, "error")
    assert result.returncode == 0, result.stderr
    assert "none.md" not in calls, "an error run must not mark the issue clear"
    assert "issue close" not in calls
    assert "issue comment 42" in calls
    assert "error" in (tmp_path / "report" / "error.md").read_text()


def test_tracking_issue_is_cleared_after_a_clean_run(tmp_path):
    """The control: a passed run with no toolchain findings does mark it clear."""
    result, calls = _run_tracking(tmp_path, "passed")
    assert result.returncode == 0, result.stderr
    assert "issue edit 42 --body-file report/none.md" in calls


def test_tracking_issue_is_updated_when_findings_remain(tmp_path):
    result, calls = _run_tracking(tmp_path, "passed", with_issue_body=True)
    assert "issue edit 42 --body-file report/toolchain-issue.md" in calls


# ── #1400 round 2, P3.1: the template documents what the loader enforces ─────


def _template_example():
    """The commented example in the checked-in ignore file, uncommented."""
    text = (ROOT / ".github" / "dependency-security" / "trivyignore.yaml").read_text()
    lines = text.splitlines()
    start = lines.index("#   vulnerabilities:")
    body = []
    for line in lines[start:]:
        if not line.startswith("#   "):
            break
        body.append(line[4:].split("  # ")[0].rstrip())
    return "\n".join(body) + "\n"


def test_template_example_is_accepted_and_shows_both_scopes(tmp_path):
    example = _template_example()
    path = tmp_path / "ignore.yaml"
    path.write_text(example)
    entries = audit.load_ignore_file(path, date(2026, 11, 18))
    assert len(entries) == 2
    assert any(e["paths"] for e in entries) and any(e["purl"] for e in entries)
    text = (ROOT / ".github" / "dependency-security" / "trivyignore.yaml").read_text()
    assert "omitted means every lockfile" not in text


def test_template_example_without_a_scope_is_rejected(tmp_path):
    """The control: drop both scopes and the loader refuses the same example."""
    example = "\n".join(
        line
        for line in _template_example().splitlines()
        if "paths:" not in line and "purl:" not in line
    )
    path = tmp_path / "ignore.yaml"
    path.write_text(example + "\n")
    with pytest.raises(audit.IgnoreFileError, match="paths' or 'purl'"):
        audit.load_ignore_file(path, date(2026, 11, 18))


# ── #1400 round 3: the decision-model-host CDK app is shipped (owner ruling) ──

CDK_LOCK = "examples/deploy/decision-model-host/aws/cdk/package-lock.json"


@pytest.fixture
def cdk_repository(tmp_path, monkeypatch):
    import subprocess as sp

    root = tmp_path / "cdk-repository"
    lock = root / CDK_LOCK
    lock.parent.mkdir(parents=True)
    lock.write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "cdk", "dependencies": {"aws-cdk-lib": "^2"}},
                    "node_modules/aws-cdk-lib": {"version": "2.200.0"},
                    "node_modules/typescript": {"version": "5.9.0", "dev": True},
                    "node_modules/aws-cdk": {"version": "2.1000.0", "dev": True},
                },
            }
        )
    )
    sp.run(["git", "init", "--quiet", str(root)], check=True)
    sp.run(["git", "add", "."], cwd=root, check=True)
    monkeypatch.setattr(audit, "__file__", str(root / "scripts" / "dependency_security.py"))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return root


def _cdk_report(package, version):
    return {
        "SchemaVersion": 2,
        "Results": [
            {
                "Target": CDK_LOCK,
                "Type": "npm",
                "Packages": [pkg("aws-cdk-lib", "2.200.0"), pkg("typescript", "5.9.0")],
                "Vulnerabilities": [vuln(package, version, severity="CRITICAL")],
            }
        ],
    }


def _run_cdk(tmp_path, monkeypatch, report):
    from test.test_dependency_security_shipped import fake_trivy

    fake_trivy(monkeypatch, report)
    out = tmp_path / "out"
    code = audit.main(
        ["--output-dir", str(out), "--today", TODAY, "--ignore-file", str(tmp_path / "none.yaml")]
    )
    return code, json.loads((out / "report.json").read_text())


def test_cdk_runtime_dependency_finding_blocks(cdk_repository, tmp_path, monkeypatch):
    code, report = _run_cdk(tmp_path, monkeypatch, _cdk_report("aws-cdk-lib", "2.200.0"))
    assert code == audit.EXIT_BLOCKED == 1, report.get("error")
    assert report["findings"][0]["classification"] == "shipped"


@pytest.mark.parametrize(("package", "version"), [("typescript", "5.9.0"), ("aws-cdk", "2.1000.0")])
def test_cdk_dev_dependency_finding_is_toolchain(
    cdk_repository, tmp_path, monkeypatch, package, version
):
    """The control: the same CRITICAL on a devDependency of the same lockfile does not block."""
    code, report = _run_cdk(tmp_path, monkeypatch, _cdk_report(package, version))
    assert code == 0, report.get("error")
    assert report["findings"][0]["classification"] == "toolchain"


def _add_alias(root, *, dev=False):
    """An npm alias: ``helper`` is the folder name, ``@scope/real-helper`` the real package."""
    lock = root / CDK_LOCK
    document = json.loads(lock.read_text())
    entry = {"name": "@scope/real-helper", "version": "1.0.0"}
    if dev:
        entry["dev"] = True
    document["packages"]["node_modules/helper"] = entry
    lock.write_text(json.dumps(document))


def test_cdk_alias_is_recorded_under_its_real_name_too(cdk_repository):
    _add_alias(cdk_repository)

    shipped = audit.npm_runtime_packages(cdk_repository, CDK_LOCK)

    assert ("helper", "1.0.0") in shipped
    assert ("@scope/real-helper", "1.0.0") in shipped


def test_cdk_runtime_alias_finding_blocks(cdk_repository, tmp_path, monkeypatch):
    """Trivy reports the real name of an alias, so the folder name alone would fail open."""
    _add_alias(cdk_repository)
    report = _cdk_report("@scope/real-helper", "1.0.0")
    report["Results"][0]["Packages"].append(pkg("@scope/real-helper", "1.0.0"))

    code, out = _run_cdk(tmp_path, monkeypatch, report)

    assert code == audit.EXIT_BLOCKED == 1, out.get("error")
    assert out["findings"][0]["classification"] == "shipped"


def test_cdk_dev_alias_is_not_recorded(cdk_repository):
    _add_alias(cdk_repository, dev=True)

    shipped = audit.npm_runtime_packages(cdk_repository, CDK_LOCK)

    assert not {name for name, _ in shipped} & {"helper", "@scope/real-helper"}


KIRO_PAGE_LOCKFILE = "apps/cao-shelf/kiro-crew/ui/package-lock.json"
HERMES_PAGE_BUILD_LOCKFILE = "apps/cao-shelf/hermes/ui/package-lock.json"


def _lockfile(root: Path, lockfile: str, packages: dict) -> None:
    (root / lockfile).parent.mkdir(parents=True, exist_ok=True)
    body = {"lockfileVersion": 3, "packages": {"": {"name": "x"}, **packages}}
    (root / lockfile).write_text(json.dumps(body))


def test_the_cao_shelf_lockfiles_have_measured_producers():
    producers = audit._producers(ROOT)
    assert producers[KIRO_PAGE_LOCKFILE][0] == "bundled-packages.json"
    assert producers[HERMES_PAGE_BUILD_LOCKFILE][0] == "bundled-packages.json"
    assert producers[audit.HERMES_PAGE_LOCKFILE][0] == "plugin.js runtime imports"
    for lockfile in (KIRO_PAGE_LOCKFILE, HERMES_PAGE_BUILD_LOCKFILE, audit.HERMES_PAGE_LOCKFILE):
        assert not audit.ships_nothing(lockfile)
    policy = json.loads((ROOT / ".github/dependency-security/policy.json").read_text())
    entries = [e for e in policy["expected_outputs"] if e["lockfile"] == KIRO_PAGE_LOCKFILE]
    assert entries == [
        {
            "project": "apps/cao-shelf/kiro-crew/ui",
            "config": "kiro-crew-page",
            "lockfile": KIRO_PAGE_LOCKFILE,
            "output_dir": "apps/cao-shelf/kiro-crew/ui/bundle",
        }
    ]
    hermes_entries = [
        e for e in policy["expected_outputs"] if e["lockfile"] == HERMES_PAGE_BUILD_LOCKFILE
    ]
    assert hermes_entries == [
        {
            "project": "apps/cao-shelf/hermes/ui",
            "config": "hermes-page",
            "lockfile": HERMES_PAGE_BUILD_LOCKFILE,
            "output_dir": "apps/cao-shelf/hermes/desktop",
        }
    ]
    assert policy["sentinels"][KIRO_PAGE_LOCKFILE] == ["react"]
    assert policy["sentinels"][HERMES_PAGE_BUILD_LOCKFILE] == ["react"]
    assert policy["sentinels"][audit.HERMES_PAGE_LOCKFILE] == ["react"]


def test_a_devdependency_the_kiro_page_bundles_is_shipped(tmp_path):
    """npm's dev flag is no proof: the build record decides (Copilot on #1698)."""
    _lockfile(
        tmp_path,
        KIRO_PAGE_LOCKFILE,
        {"node_modules/escape-string-regexp": {"version": "5.0.0", "dev": True}},
    )
    assert audit.npm_runtime_packages(tmp_path, KIRO_PAGE_LOCKFILE) == set()
    shipped = tmp_path / "apps/cao-shelf/kiro-crew/ui/.shipped"
    shipped.mkdir(parents=True)
    record = {
        "schema": 1,
        "project": "apps/cao-shelf/kiro-crew/ui",
        "config": "kiro-crew-page",
        "packages": [{"name": "escape-string-regexp", "version": "5.0.0"}],
    }
    (shipped / "bundled-packages.kiro-crew-page.json").write_text(json.dumps(record))
    produce = audit._producers(tmp_path)[KIRO_PAGE_LOCKFILE][1]
    assert produce() == {("escape-string-regexp", "5.0.0")}


def test_the_kiro_page_without_a_build_record_fails(tmp_path):
    _lockfile(tmp_path, KIRO_PAGE_LOCKFILE, {})
    with pytest.raises(audit.ShippedSetError, match="build did not run"):
        audit._producers(tmp_path)[KIRO_PAGE_LOCKFILE][1]()


def _hermes_page(root: Path, source: str) -> None:
    page = root / audit.HERMES_PAGE_FILE
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(source)
    _lockfile(
        root,
        audit.HERMES_PAGE_LOCKFILE,
        {
            "node_modules/react": {"version": "19.3.0", "dev": True},
            "node_modules/jsdom/node_modules/react": {"version": "1.0.0", "dev": True},
        },
    )


def test_the_hermes_page_ships_what_plugin_js_imports(tmp_path):
    _hermes_page(
        tmp_path,
        "import { Badge } from '@hermes/plugin-sdk'\n"
        "import { useState } from 'react'\n"
        "import { jsx } from 'react/jsx-runtime'\n"
        "export const NAME = 'cao-shelf'\n",
    )
    assert audit.shipped_hermes_page_set(tmp_path) == {("react", "19.3.0")}


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("const m = await import('react')\n", "not one whole static statement"),
        ("const m = require('react')\n", "not one whole static statement"),
        # Copilot on #1698: a second statement on the line must not escape the count
        ("import 'react'; import 'react-dom'\n", "not one whole static statement"),
        ("import 'react'; import './helper.js'\n", "not one whole static statement"),
        ("import {\n  useState,\n} from 'react'\n", "not one whole static statement"),
        ("import { useState } from 'react'\n// import from 'left-pad' later\n", "not one whole"),
        ("import { x } from './helper.js'\n", "not a package"),
        ("export { x } from './helper.js'\n", "not a package"),
        ("import { x } from 'left-pad'\n", "does not install"),
        # Copilot on #1698: a comment between `from` and the specifier must not hide a re-export
        ("import 'react'\nexport * from/*c*/'react-dom'\n", "not one whole static statement"),
        ("import 'react'\nexport * from/*c*/'./helper.js'\n", "not one whole static statement"),
        ("import 'react'\nexport { a } from /*c*/ 'react-dom'\n", "not one whole static statement"),
        ("import 'react'\nimport/*c*/'react-dom'\n", "not one whole static statement"),
        # Copilot on #1698 (again): comments on both sides of every part of a re-export
        ("import 'react'\nexport/*c*/ * from/*c*/ 'react-dom'\n", "not one whole static"),
        ("import 'react'\nexport/*c*/ * from/*c*/ './helper.js'\n", "not one whole static"),
        ("import 'react'\nexport /*c*/{ a }from'react-dom'\n", "not one whole static"),
        ("import 'react'\nexport\n*\nfrom\n'react-dom'\n", "not one whole static"),
        ("import 'react'\nexport{a}\n", "not one whole static"),
        ("import { Badge } from '@hermes/plugin-sdk'\n", "empty shipped set"),
    ],
)
def test_a_hermes_page_import_that_cannot_be_attributed_fails(tmp_path, source, message):
    _hermes_page(tmp_path, source)
    with pytest.raises(audit.ShippedSetError, match=message):
        audit.shipped_hermes_page_set(tmp_path)


def test_every_whole_line_import_of_the_hermes_page_is_counted(tmp_path):
    _hermes_page(
        tmp_path,
        "import 'react'\nimport * as R from \"react\";\nexport * from 'react'\nconst NAME = 'x'\n"
        "export default { NAME }\nexport const A = 1\nexport async function f() {}\n"
        "// exports, imports and requirements are only words here\n",
    )
    assert audit.shipped_hermes_page_set(tmp_path) == {("react", "19.3.0")}


def test_an_aliased_hermes_page_import_records_the_real_name_too(tmp_path):
    """Copilot on #1698: Trivy reports an npm alias under its real name, so both are shipped."""
    _hermes_page(tmp_path, "import 'helper'\n")
    _lockfile(
        tmp_path,
        audit.HERMES_PAGE_LOCKFILE,
        {"node_modules/helper": {"version": "1.0.0", "name": "@scope/real-helper", "dev": True}},
    )
    assert audit.shipped_hermes_page_set(tmp_path) == {
        ("helper", "1.0.0"),
        ("@scope/real-helper", "1.0.0"),
    }


def test_an_import_brings_its_locked_runtime_dependencies(tmp_path):
    """Copilot on #1698: `react-dom/client` also ships scheduler (and its peer, react)."""
    page = tmp_path / audit.HERMES_PAGE_FILE
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("import { createRoot } from 'react-dom/client'\n")
    real = ROOT / audit.HERMES_PAGE_LOCKFILE
    (tmp_path / audit.HERMES_PAGE_LOCKFILE).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / audit.HERMES_PAGE_LOCKFILE).write_text(real.read_text())
    shipped = audit.shipped_hermes_page_set(tmp_path)
    assert {name for name, _ in shipped} == {"react-dom", "scheduler", "react"}


def test_the_runtime_closure_resolves_the_way_node_does():
    packages = {
        "node_modules/a": {"version": "1.0.0", "dependencies": {"b": "^1", "c": "^1"}},
        "node_modules/a/node_modules/b": {"version": "2.0.0", "dependencies": {"c": "^1"}},
        "node_modules/b": {"version": "1.0.0", "dev": True},
        "node_modules/c": {"version": "3.0.0", "optionalDependencies": {"gone": "^1"}},
        "node_modules/d": {"version": "4.0.0", "dev": True},
    }
    # a's b is the nested one; c is found by walking up to the root; d is not reached
    assert audit._npm_runtime_closure(packages, "node_modules/a") == {
        ("a", "1.0.0"),
        ("b", "2.0.0"),
        ("c", "3.0.0"),
    }


def test_a_missing_required_runtime_dependency_fails():
    packages = {"node_modules/a": {"version": "1.0.0", "dependencies": {"gone": "^1"}}}
    with pytest.raises(audit.ShippedSetError, match="needs gone, which is not installed"):
        audit._npm_runtime_closure(packages, "node_modules/a")


def _record(project_dir: Path, packages: list, externals: list | None) -> None:
    shipped = project_dir / ".shipped"
    shipped.mkdir(parents=True, exist_ok=True)
    body = {"schema": 1, "project": "page", "config": "page", "packages": packages}
    if externals is not None:
        body["externals"] = externals
    (shipped / "bundled-packages.page.json").write_text(json.dumps(body))


def test_an_external_brings_its_locked_runtime_dependencies(tmp_path):
    """Copilot on #1698: the Kiro Crew page's external react-dom also loads scheduler."""
    page = tmp_path / "page"
    _lockfile(
        tmp_path,
        "page/package-lock.json",
        {
            "node_modules/react-dom": {"version": "18.3.1", "dependencies": {"scheduler": "^0"}},
            "node_modules/scheduler": {"version": "0.23.2", "dev": True},
            "node_modules/unused": {"version": "1.0.0"},
        },
    )
    pkg = {"name": "react-dom", "version": "18.3.1"}
    _record(page, [pkg], [pkg])
    assert audit.load_bundled_packages(page) == {("react-dom", "18.3.1"), ("scheduler", "0.23.2")}
    # a record with no externals (or older, without the field) is what it bundled, as before
    _record(page, [pkg], None)
    assert audit.load_bundled_packages(page) == {("react-dom", "18.3.1")}


def test_an_external_missing_from_its_record_packages_fails(tmp_path):
    page = tmp_path / "page"
    _lockfile(tmp_path, "page/package-lock.json", {})
    _record(page, [{"name": "a", "version": "1"}], [{"name": "b", "version": "1"}])
    with pytest.raises(audit.ShippedSetError, match="not in its own packages list"):
        audit.load_bundled_packages(page)


def test_the_kiro_page_ships_its_externals_runtime_dependencies():
    record = ROOT / "apps/cao-shelf/kiro-crew/ui/.shipped/bundled-packages.kiro-crew-page.json"
    if not record.exists():
        reason = (
            "the Kiro Crew page was not built (npm run build in apps/cao-shelf/kiro-crew/ui); "
            "the CAO Shelf apps CI job builds it and runs this test"
        )
        if os.environ.get("CAO_SHELF_NO_SKIPS") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    names = {name for name, _ in audit.load_bundled_packages(record.parents[1])}
    assert {"react", "react-dom", "scheduler", "loose-envify"} <= names


def test_a_linked_package_resolves_its_dependencies_from_its_target():
    """Copilot on #1698: node_modules/a -> packages/a loads packages/a/node_modules/helper, not
    the hoisted node_modules/helper decoy, so what only the target-local helper needs ships."""
    packages = {
        "node_modules/a": {"link": True, "resolved": "packages/a"},
        "packages/a": {"version": "1.0.0", "dependencies": {"helper": "^2"}},
        "packages/a/node_modules/helper": {"version": "2.0.0", "dependencies": {"leaf": "^1"}},
        "node_modules/helper": {"version": "1.0.0"},
        "node_modules/leaf": {"version": "1.0.0"},
    }
    assert audit._npm_runtime_closure(packages, "node_modules/a") == {
        ("a", "1.0.0"),
        ("helper", "2.0.0"),
        ("leaf", "1.0.0"),
    }


def test_a_linked_package_walks_up_from_its_target_folder():
    packages = {
        "node_modules/a": {"link": True, "resolved": "packages/a"},
        "packages/a": {"version": "1.0.0", "dependencies": {"shared": "^1", "top": "^1"}},
        "packages/node_modules/shared": {"version": "3.0.0"},
        "node_modules/shared": {"version": "9.9.9"},
        "node_modules/top": {"version": "1.0.0"},
    }
    assert audit._npm_runtime_closure(packages, "node_modules/a") == {
        ("a", "1.0.0"),
        ("shared", "3.0.0"),
        ("top", "1.0.0"),
    }


def test_the_runtime_closure_follows_links_and_aliases():
    packages = {
        "node_modules/a": {"link": True, "resolved": "packages/a"},
        "packages/a": {"version": "1.0.0", "dependencies": {"helper": "npm:@s/real@1"}},
        "node_modules/helper": {"version": "1.0.0", "name": "@s/real"},
    }
    assert audit._npm_runtime_closure(packages, "node_modules/a") == {
        ("a", "1.0.0"),
        ("helper", "1.0.0"),
        ("@s/real", "1.0.0"),
    }


def test_the_real_hermes_page_is_read_whole():
    source = (ROOT / audit.HERMES_PAGE_FILE).read_text(encoding="utf-8")
    assert sorted(audit._hermes_page_specifiers(source)) == [
        "@hermes/plugin-sdk",
        "react",
        "react/jsx-runtime",
    ]


def test_other_examples_still_ship_nothing():
    assert audit.ships_nothing("examples/ui/ag-ui/ag-ui-operator-dashboard/package-lock.json")
    assert not audit.ships_nothing(CDK_LOCK)


def test_finding_in_another_example_lockfile_is_toolchain(cdk_repository, tmp_path, monkeypatch):
    other = "examples/other/package-lock.json"
    (cdk_repository / other).parent.mkdir(parents=True)
    (cdk_repository / other).write_text(
        json.dumps({"lockfileVersion": 3, "packages": {"node_modules/x": {"version": "1.0.0"}}})
    )
    import subprocess as sp

    sp.run(["git", "add", "."], cwd=cdk_repository, check=True)
    report = {
        "SchemaVersion": 2,
        "Results": [
            {"Target": CDK_LOCK, "Type": "npm", "Packages": [pkg("aws-cdk-lib", "2.200.0")]},
            {
                "Target": other,
                "Type": "npm",
                "Packages": [pkg("x", "1.0.0")],
                "Vulnerabilities": [vuln("x", "1.0.0", severity="CRITICAL")],
            },
        ],
    }
    code, out = _run_cdk(tmp_path, monkeypatch, report)
    assert code == 0, out.get("error")
    assert out["findings"][0]["classification"] == "toolchain"


@pytest.mark.parametrize("body", [{"lockfileVersion": 1, "dependencies": {}}, "not json"])
def test_cdk_lockfile_without_packages_map_fails_closed(
    cdk_repository, tmp_path, monkeypatch, body
):
    (cdk_repository / CDK_LOCK).write_text(body if isinstance(body, str) else json.dumps(body))
    code, _ = _run_cdk(tmp_path, monkeypatch, _cdk_report("aws-cdk-lib", "2.200.0"))
    assert code == audit.EXIT_ERROR == 2
