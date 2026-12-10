"""Informational PR risk label; PR 2 applies it, never as a required check.

Read a JSON array of {"path": str, "additions": int, "deletions": int} from stdin.
Print the label and all matched rule names as JSON, then one human-readable line.
Only CODEOWNERS coverage yields high; size thresholds are placeholders pending
the publish script's sensitive-path list and limits.
"""

import argparse
import json
import sys
from pathlib import Path

LARGE_LINES = 800
LARGE_FILES = 40

PATH_RULES = {
    "provider_status": (
        "src/cli_agent_orchestrator/providers/",
        "src/cli_agent_orchestrator/services/status_monitor.py",
        "src/cli_agent_orchestrator/utils/provider_status.py",
    ),
    "tool_permissions": (
        "src/cli_agent_orchestrator/utils/enforcement.py",
        "src/cli_agent_orchestrator/utils/opencode_permissions.py",
        "src/cli_agent_orchestrator/services/tool_permissions.py",
        "src/cli_agent_orchestrator/services/permission_service.py",
    ),
    "mcp_api": (
        "src/cli_agent_orchestrator/mcp_server/",
        "src/cli_agent_orchestrator/ops_mcp_server/",
        "src/cli_agent_orchestrator/api/",
    ),
    "dependencies": (
        "pyproject.toml",
        "uv.lock",
        "requirements.txt",
        "requirements/",
        "Pipfile",
        "Pipfile.lock",
        "poetry.lock",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "Cargo.toml",
        "Cargo.lock",
    ),
    "other_scripts": ("scripts/",),
}
LOCKFILES = (
    "uv.lock",
    "Pipfile.lock",
    "poetry.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
)
CODEOWNERS = Path(__file__).resolve().parents[1] / ".github/CODEOWNERS"


def is_lockfile(path):
    return path.rsplit("/", 1)[-1] in LOCKFILES


def matches(path, pattern):
    if pattern.startswith("**/"):
        suffix = pattern[3:]
        return path == suffix or path.endswith("/" + suffix)
    rooted = pattern.lstrip("/")
    if pattern.endswith("/"):
        return path.startswith(rooted)
    return path == rooted


def owned_patterns(codeowners=CODEOWNERS):
    patterns = []
    for line in codeowners.read_text(encoding="utf-8").splitlines():
        fields = line.split("#", 1)[0].split()
        if fields and len(fields) > 1:
            patterns.append(fields[0])
    return patterns


def is_owned(path, patterns=None):
    if patterns is None:
        patterns = owned_patterns()
    return any(matches(path, pattern) for pattern in patterns)


def path_matches(path, pattern):
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if "/" not in pattern:
        return path.rsplit("/", 1)[-1] == pattern
    return path == pattern


def classify(files, codeowners=CODEOWNERS):
    patterns = owned_patterns(codeowners)
    rules = []
    owned = False
    changed_lines = 0
    changed_files = 0
    for item in files:
        path = item["path"]
        additions = item["additions"]
        deletions = item["deletions"]
        if (
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or any(segment in ("", ".", "..") for segment in path.split("/"))
            or type(additions) is not int
            or type(deletions) is not int
            or additions < 0
            or deletions < 0
        ):
            raise ValueError("invalid changed file entry")
        owned |= is_owned(path, patterns)
        for rule, rule_patterns in PATH_RULES.items():
            if rule not in rules and any(path_matches(path, pattern) for pattern in rule_patterns):
                rules.append(rule)
        if not is_lockfile(path):
            changed_lines += additions + deletions
            changed_files += 1
    if changed_lines >= LARGE_LINES:
        rules.append("large_lines")
    if changed_files >= LARGE_FILES:
        rules.append("large_files")
    if owned:
        return {"label": "risk: high", "rules": ["codeowners", *rules]}
    return {"label": "risk: medium" if rules else "risk: low", "rules": rules}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codeowners", type=Path, default=CODEOWNERS)
    args = parser.parse_args()
    try:
        files = json.load(sys.stdin)
        if not isinstance(files, list):
            raise ValueError("expected an array of changed files")
        result = classify(files, args.codeowners)
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result))
    print(f"{result['label']} ({', '.join(result['rules']) or 'no rules matched'})")


if __name__ == "__main__":
    main()
