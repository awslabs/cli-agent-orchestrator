"""Pin code-owner coverage of release and security policy, and CI gate settings."""

import configparser
import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
OWNER = "@awslabs/multiq"
BLOCK_HEADER = "# Gate policy, release scripts, and trust-boundary code (#1350)"
OLD_ENTRIES = [
    "/.github/workflows/",
    "/.github/actions/",
    "/.github/CODEOWNERS",
    "/scripts/dependency_security.py",
    "/scripts/test-braces-security.cjs",
    "/patches/",
    "/vendor/",
    "/docusaurus/braces-compat/",
    "/web/braces-compat/",
    "/cao_mcp_apps/braces-compat/",
]
EXPECTED_PATHS = {
    "/.github/zizmor.yml",
    "/.github/dependabot.yml",
    "/.github/dependency-security/",
    "/.gitleaks.toml",
    "/tui/deny.toml",
    "/.coverage-baseline.json",
    "/mypy-baseline.json",
    "/mypy.ini",
    "/SECURITY.md",
    "/scripts/release_preflight.py",
    "/scripts/risk_label.py",
    "/scripts/risk_label_github.py",
    "/scripts/bump_version.py",
    "/scripts/assert_release_version.py",
    "/scripts/release_commit.py",
    "/scripts/verify_release_bundle.py",
    "/scripts/push_repin.py",
    "/scripts/with_deploy_key.sh",
    "/scripts/github_known_hosts",
    "/scripts/assert_wheel_matrix.py",
    "/scripts/assert_mcp_app_views.py",
    "/scripts/build_tui.py",
    "/scripts/build_agent_plugin.py",
    "/scripts/hatch_build_tui_tag.py",
    "/scripts/mypy_ratchet.py",
    "/scripts/unit_test_parts.py",
    "/cao_mcp_apps/scripts/coverage-ratchet.mjs",
    "/scripts/test-shipped-packages.mjs",
    "/scripts/shipped-packages.mjs",
    "/scripts/shipped-packages.d.mts",
    "/scripts/assert_no_ffi.py",
    "/test/_must_run.py",
    "/test/_test_parts.py",
    "/test/test_codeowners_risk.py",
    "/test/test_http_only_boundary.py",
    "/test/test_bearer_call_site_census.py",
    "/test/test_bearer_scope_boundary.py",
    "/test/test_launch_path_invariant.py",
    "/test/api/test_workflow_authoring_client_auth.py",
    "/test/_support/src_ast.py",
    "/test/_support/workflow_secrets.py",
    "/test/scripts/test_release_key_proof.py",
    "/test/scripts/test_publish_chain.py",
    "/test/_support/release_key_pins.py",
    "/apps/cao-shelf/kiro-crew/ui/vitest.config.ts",
    "/apps/cao-shelf/kiro-crew/ui/eslint.config.js",
    "/apps/cao-shelf/kiro-crew/ui/package.json",
    "/apps/cao-shelf/kiro-crew/ui/tsconfig.json",
    "/apps/cao-shelf/kiro-crew/ui/scripts/",
    "/apps/cao-shelf/hermes/ui/vitest.config.ts",
    "/apps/cao-shelf/hermes/ui/eslint.config.js",
    "/apps/cao-shelf/hermes/ui/package.json",
    "/apps/cao-shelf/hermes/ui/tsconfig.json",
    "/apps/cao-shelf/hermes/ui/scripts/",
    "/apps/cao-shelf/hermes/ui/vite.config.ts",
    "/apps/cao-shelf/hermes/tests/page/package.json",
    "/apps/cao-shelf/shelf-core/scripts/",
    "/apps/cao-shelf/kiro-crew/ui/vite.config.ts",
    "/apps/cao-shelf/kiro-crew/ui/test/shared-imports.test.ts",
    "/apps/cao-shelf/kiro-crew/ui/test/check-shared-imports.ts",
    "/apps/cao-shelf/kiro-crew/ui/test/shared/no-host-words.test.ts",
    "/apps/cao-shelf/kiro-crew/ui/test/page-sources.ts",
    "/examples/ui/apps/cao-shelf/kiro-crew/e2e/pytest.ini",
    "/apps/cao-shelf/shelf-core/cao_shelf/auth.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/http.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/gateway.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/cao.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/validation.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/actions.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/relays.py",
    "/apps/cao-shelf/kiro-crew/install.sh",
    "/apps/cao-shelf/hermes/install.sh",
    "/apps/cao-shelf/kiro-crew/backend/server.py",
    "/apps/cao-shelf/hermes/dashboard/manifest.json",
    "/apps/cao-shelf/hermes/dashboard/plugin_api.py",
    "/apps/cao-shelf/hermes/dashboard/plugin_rpc.py",
    "/apps/cao-shelf/hermes/__init__.py",
    "/apps/cao-shelf/hermes/dashboard/runtimes.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/served.py",
    "/apps/cao-shelf/shelf-core/cao_shelf/options.py",
    "/apps/cao-shelf/kiro-crew/app.json",
    "/apps/cao-shelf/kiro-crew/agents/",
    "/apps/cao-shelf/kiro-crew/tests/test_cao_shelf_server_entry.py",
    "/apps/cao-shelf/hermes/tests/test_hermes_backend_location.py",
    "/apps/cao-shelf/shelf-core/tests/test_cao_shelf_guards.py",
    "/src/cli_agent_orchestrator/security/",
    "/src/cli_agent_orchestrator/services/secret_gate.py",
    "/src/cli_agent_orchestrator/services/vault/",
    "/src/cli_agent_orchestrator/decisions/",
    "/REVIEW.md",
    "/.github/pr-review/",
    "/.gitleaksignore",
    "/.trivyignore",
    "/trivy.yaml",
    "/trivy-secret.yaml",
    "/ruff.toml",
    "/.ruff.toml",
    "**/ruff.toml",
    "**/.ruff.toml",
}
RESERVED_ABSENT = {
    "/.gitleaksignore",  # secret-scan.yml:73-79 loads root gitleaks ignore files.
    "/.trivyignore",  # ci.yml:1111-1148 loads root Trivy ignore files.
    "/trivy.yaml",  # ci.yml:1111-1148 loads root Trivy config files.
    "/trivy-secret.yaml",  # ci.yml:1111-1148 loads root Trivy secret config.
    "/ruff.toml",  # CI ignores this; local ruff without --config still reads it.
    "/.ruff.toml",  # CI ignores this; local ruff without --config still reads it.
    "**/ruff.toml",  # ci.yml:442 pins the config despite nested ruff config files.
    "**/.ruff.toml",  # ci.yml:442 pins the config despite nested ruff config files.
}


def _entries(text):
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        if parts:
            yield parts[0], parts[1:]


def test_gate_settings_are_pinned():
    with (ROOT / "pyproject.toml").open("rb") as config:
        ruff = tomllib.load(config)["tool"]["ruff"]
    assert ruff == {
        "line-length": 100,
        "target-version": "py311",
        "lint": {"select": ["F401", "F821", "F822", "F841"]},
    }


def test_ruff_gate_uses_root_config():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    ruff_steps = [step for step in steps if "ruff check" in step.get("run", "")]
    assert len(ruff_steps) == 1
    assert ruff_steps[0]["run"] == (
        "uv run ruff check --config pyproject.toml --no-respect-gitignore src/ test/ examples/ apps/ .github/pr-review/"
    )


def test_live_mypy_settings_are_pinned():
    config = configparser.ConfigParser(interpolation=None)
    config.read(ROOT / "mypy.ini")
    assert dict(config["mypy"]) == {
        "python_version": "3.11",
        "warn_return_any": "True",
        "warn_unused_configs": "True",
        "disallow_untyped_defs": "False",
        "ignore_missing_imports": "False",
    }
    assert {
        section: dict(config[section]) for section in config.sections() if section != "mypy"
    } == {
        "mypy-frontmatter.*": {"ignore_missing_imports": "True"},
        "mypy-apscheduler.*": {"ignore_missing_imports": "True"},
        "mypy-requests.*": {"ignore_missing_imports": "True"},
        "mypy-yaml.*": {"ignore_missing_imports": "True"},
        "mypy-jsonschema.*": {"ignore_missing_imports": "True"},
        "mypy-tomli.*": {"ignore_missing_imports": "True"},
        "mypy-cli_agent_orchestrator.adapters.database": {"ignore_missing_imports": "True"},
        "mypy-cli_agent_orchestrator.clients.database": {
            "disable_error_code": "misc,assignment,arg-type"
        },
        "mypy-cli_agent_orchestrator.cli.commands.install": {"disable_error_code": "assignment"},
        "mypy-cli_agent_orchestrator.mcp_server.server": {"disable_error_code": "no-any-return"},
    }


def test_ratchet_runs_mypy_from_root_with_default_config(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "codeowners_mypy_ratchet", ROOT / "scripts/mypy_ratchet.py"
    )
    assert spec is not None and spec.loader is not None
    ratchet = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, ratchet)
    spec.loader.exec_module(ratchet)
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs.get("cwd")))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(ratchet.subprocess, "run", fake_run)
    ratchet.run_mypy(ratchet.DEFAULT_TARGETS)
    assert calls == [([sys.executable, "-m", "mypy", "src/"], ROOT)]


@pytest.mark.parametrize("path", sorted(EXPECTED_PATHS - set(OLD_ENTRIES)))
def test_each_gate_path_is_owned(path):
    text = (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8")
    assert any(entry == path and OWNER in owners for entry, owners in _entries(text)), path


def test_codeowner_entries_resolve():
    text = (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8")
    before, header, block = text.partition(BLOCK_HEADER)
    assert header == BLOCK_HEADER
    old_entries = list(_entries(before))
    expected = iter((path, [OWNER]) for path in OLD_ENTRIES)
    current = next(expected, None)
    for entry in old_entries:
        if entry == current:
            current = next(expected, None)
    assert current is None
    new_entries = list(_entries(block))
    assert {path for path, _ in new_entries} == EXPECTED_PATHS
    for path, owners in old_entries + new_entries:
        assert OWNER in owners, path
        target = ROOT / path.lstrip("/")
        if path in RESERVED_ABSENT:
            assert not target.exists() or target.is_file(), path
        else:
            assert target.is_dir() if path.endswith("/") else target.is_file(), path


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("# A policy comment", []),
        ("/mypy.ini @other/team @awslabs/multiq", [("/mypy.ini", ["@other/team", OWNER])]),
        ("/scripts/*.py @awslabs/multiq # glob", [("/scripts/*.py", [OWNER])]),
    ],
)
def test_parser_accepts_comments_multiple_owners_and_globs(extra, expected):
    assert list(_entries(f"\n{extra}\n")) == expected
