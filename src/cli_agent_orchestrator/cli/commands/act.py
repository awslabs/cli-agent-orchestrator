"""``cao act``: check what an outward action would make public. Nothing is sent."""

import json
import os
import re
from pathlib import Path
from typing import Any

import click

from cli_agent_orchestrator.services.actions import git_facts, github_facts
from cli_agent_orchestrator.services.actions.measure import measure_action
from cli_agent_orchestrator.services.actions.models import (
    GITHUB_HOST,
    MEASURED_KINDS,
    RESERVED_KINDS,
    ActionIntent,
    Measurement,
)
from cli_agent_orchestrator.services.actions.text import printable
from cli_agent_orchestrator.services.config_service import ConfigService

_WORKPLACE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_REPOSITORY = re.compile(r"(?:([A-Za-z0-9.-]+)/)?([A-Za-z0-9-]+/[A-Za-z0-9._-]+)")
_MAX_TEXT_BYTES = 1024 * 1024
_SHOWN_FINDINGS = 20
_TARGET = ("workplace", "host", "base_repo", "base_ref", "push_repo", "destination_ref")


@click.group()
def act() -> None:
    """Check what an outward action would make public."""


def _repository(value: str) -> tuple[str, str]:
    match = _REPOSITORY.fullmatch(value)
    if match is None:
        raise click.UsageError("--repo must be OWNER/NAME")
    return (match[1] or GITHUB_HOST).lower(), match[2]


def _text(path: Path | None, option: str) -> str | None:
    """The exact text of a file: UTF-8, no newline changed."""
    if path is None:
        return None
    try:
        with path.open("rb") as file:
            content = file.read(_MAX_TEXT_BYTES + 1)
        if len(content) > _MAX_TEXT_BYTES:
            raise click.UsageError(f"{option} is larger than {_MAX_TEXT_BYTES} bytes")
        return content.decode("utf-8")
    except OSError as error:
        raise click.UsageError(f"{option} can't be read: {error.strerror}") from None
    except UnicodeDecodeError:
        raise click.UsageError(f"{option} is not UTF-8 text") from None


def _document(intent: ActionIntent, result: Measurement) -> dict[str, Any]:
    """The versioned JSON answer. A null fact is unknown, and a reason says why."""
    diff, history = result.diff, result.history
    measurement: dict[str, Any] = {
        "status": "complete" if result.complete else "incomplete",
        "source": result.base_source,
        "head": result.head_oid,
        "base": result.base_oid,
        "base_selector": result.base_selector and printable(result.base_selector),
        "base_ref_state": result.remote.base.state,
        "destination": result.remote.destination.state,
        "destination_oid": result.remote.destination.oid,
        "counts": "estimate",
        "files": diff and diff.files,
        "added": diff and diff.added,
        "deleted": diff and diff.deleted,
        "uncounted_paths": diff and [printable(path) for path in diff.uncounted],
        "commits": history and history.commits,
        "protected_paths": [printable(path) for path in result.protected],
        "scan": result.scan,
        "scan_coverage": "complete" if result.scan_complete else "incomplete",
        "matches_before": history and history.before,
        "findings": [
            {**vars(finding), "path": finding.path and printable(finding.path)}
            for finding in result.findings
        ],
    }
    if intent.kind == "push_branch":
        measurement["fast_forward"] = result.fast_forward
    else:
        measurement["open_pull_request"] = result.remote.pull_request
    return {
        "schema_version": 1,
        "mode": "preview",
        "kind": intent.kind,
        "target": {name: printable(getattr(intent, name)) for name in _TARGET},
        "measurement": measurement,
        "decision": None,
        "reasons": [vars(reason) for reason in result.reasons],
    }


def _lines(intent: ActionIntent, answer: dict[str, Any]) -> list[str]:
    """The same answer for a person."""
    target, facts = answer["target"], answer["measurement"]
    reasons = [f"{r['effect']}: {r['code']} · {r['detail']}" for r in answer["reasons"]]
    blockers = [line for line in reasons if line.startswith("blocker")]
    branches = f"{target['destination_ref']} → {target['base_ref']}"
    # A complete check is not a clear one, so what blocks comes first.
    lines = [f"Preview · {target['base_repo']} · {branches}", *blockers]
    if intent.title is not None:
        lines.append(f"Title: {printable(intent.title)}")
    if facts["files"] is None:
        lines.append("Size unknown")
    else:
        github = facts["source"] == "github"
        base = f"GitHub's {target['base_ref']}" if github else f"local {facts['base_selector']}"
        counted = facts["added"] is not None
        changed = f"about +{facts['added']} −{facts['deleted']}" if counted else "lines unknown"
        files = f"{facts['files']} file{'' if facts['files'] == 1 else 's'}"
        lines.append(f"{files}, {changed} against {base}")
    lines.append(f"Outgoing commits: {'unknown' if facts['commits'] is None else facts['commits']}")
    scan = f"{len(facts['findings'])} added" if facts["findings"] else "no pattern match"
    if facts["scan_coverage"] == "incomplete":
        scan = scan if facts["findings"] else "nothing found so far"
        scan += ", but not everything was scanned"
    if facts["matches_before"]:
        scan += f"; matches that were there before: {facts['matches_before']}"
    lines += [f"Secret scan: {scan}", f"Destination {facts['destination']}"]
    if intent.kind == "push_branch":
        answers = {True: "yes", False: "no", None: "unknown"}
        lines.append(f"Fast-forward: {answers[facts['fast_forward']]}")
    for finding in facts["findings"][:_SHOWN_FINDINGS]:
        where = finding["source"].replace("_", " ")
        where += f" {finding['path']}" if finding["path"] else ""
        where += f", line {finding['line']}" if finding["line"] else ""
        where += f", commit {finding['commit'][:12]}" if finding["commit"] else ""
        lines.append(f"Secret pattern {finding['pattern']} in {where}")
    if (more := len(facts["findings"]) - _SHOWN_FINDINGS) > 0:
        lines.append(f"{more} more matches; --json lists all")
    lines += [line for line in reasons if line not in blockers]
    ending = f" · blockers: {len(blockers)}" if blockers else ""
    ending += "" if facts["status"] == "complete" else " · exit 3"
    return [*lines, f"Measurement {facts['status']} · nothing was sent{ending}"]


@act.command()
@click.argument("kind")
@click.option("--workplace", required=True, help="Short name of your workplace.")
@click.option("--repo", required=True, help="GitHub repository, OWNER/NAME.")
@click.option("--base", default="", help="Branch the change is compared with.")
@click.option("--local-base", help="Local revision to compare with if GitHub's can't be used.")
@click.option("--head", default="HEAD", show_default=True, help="Local revision to send.")
@click.option("--branch", default="", help="Branch name on GitHub.")
@click.option("--title-file", type=click.Path(path_type=Path), help="File with the exact title.")
@click.option("--body-file", type=click.Path(path_type=Path), help="File with the exact text.")
@click.option("--online", is_flag=True, help="Ask GitHub once, through your own gh.")
@click.option("--json", "as_json", is_flag=True, help="Print one JSON object.")
def check(
    kind: str,
    workplace: str,
    repo: str,
    base: str,
    local_base: str | None,
    head: str,
    branch: str,
    title_file: Path | None,
    body_file: Path | None,
    online: bool,
    as_json: bool,
) -> None:
    """Measure an action and send nothing. KIND is open_pr or push_branch.

    Exit code 0: everything was measured, and a blocker may still be named. 3: something is
    unknown. 2: wrong use, or switched off.
    """
    if ConfigService.get("act.enabled") is not True:
        raise click.UsageError("cao act is off. Switch it on: cao config set act.enabled true")
    if kind not in MEASURED_KINDS + RESERVED_KINDS:
        raise click.UsageError(f"not supported yet; KIND can be {' or '.join(MEASURED_KINDS)}")
    if not _WORKPLACE.fullmatch(workplace):
        raise click.UsageError("--workplace takes lower-case letters, digits, - and _")
    host, repo = _repository(repo)
    if kind in MEASURED_KINDS:
        for option, name in (("--base", base), ("--branch", branch)):
            if not git_facts.is_branch_name(name):
                raise click.UsageError(f"{option} needs a branch name")
        if kind == "open_pr" and title_file is None:
            raise click.UsageError("open_pr needs --title-file")
        if kind == "push_branch" and (title_file or body_file):
            raise click.UsageError("push_branch sends no title or text")
    title, body = _text(title_file, "--title-file"), _text(body_file, "--body-file")
    intent = ActionIntent(workplace, kind, host, repo, base, repo, branch, head, title, body)
    with git_facts.LocalRepository(os.getcwd()) as repository:
        remote_reader = github_facts.read_target if online else None
        result = measure_action(intent, repository, remote_reader, local_base=local_base)
    answer = _document(intent, result)
    click.echo(json.dumps(answer) if as_json else "\n".join(_lines(intent, answer)))
    if not result.complete:
        raise click.exceptions.Exit(3)
