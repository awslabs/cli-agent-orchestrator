"""``cao act``: check what an outward action would make public, by your rules. Nothing is sent."""

import json
import os
import re
import sys
import termios
from pathlib import Path
from typing import Any

import click

from cli_agent_orchestrator.services.actions import git_facts, github_facts
from cli_agent_orchestrator.services.actions import rules as action_rules
from cli_agent_orchestrator.services.actions.decision import (
    Context,
    Decision,
    changed_lines,
    decide,
)
from cli_agent_orchestrator.services.actions.measure import measure_action
from cli_agent_orchestrator.services.actions.models import (
    BROAD_PATTERNS,
    GITHUB_HOST,
    MEASURED_KINDS,
    RESERVED_KINDS,
    ActionIntent,
    Measurement,
    Reason,
    Unmeasured,
)
from cli_agent_orchestrator.services.actions.rules import Rules
from cli_agent_orchestrator.services.actions.text import printable
from cli_agent_orchestrator.services.config_service import ConfigService

_REPOSITORY = re.compile(rf"(?:([A-Za-z0-9.-]+)/)?({action_rules.REPOSITORY})")
_MAX_TEXT_BYTES = 1024 * 1024
_SHOWN_FINDINGS = 20
_TARGET = ("workplace", "host", "base_repo", "base_ref", "push_repo", "destination_ref")


@click.group()
def act() -> None:
    """Check what an outward action would make public."""


def _start(workplace: str) -> None:
    """What every command here needs first."""
    if ConfigService.get("act.enabled") is not True:
        raise click.UsageError("cao act is off. Switch it on: cao config set act.enabled true")
    if not action_rules.is_workplace(workplace):
        raise click.UsageError("--workplace takes lower-case letters, digits, - and _")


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


def _document(
    intent: ActionIntent, result: Measurement, decision: Decision, rules: Rules
) -> dict[str, Any]:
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
        "decision": {
            "answer": decision.answer,
            "reasons": decision.reasons,
            "rule": decision.rule
            and {**vars(decision.rule), "repo": printable(decision.rule.repo)},
            "rules": rules.status,
            "trust": "advisory",
        },
        "reasons": [vars(reason) for reason in result.reasons],
    }


def _decision_line(result: Measurement, decision: Decision, rules: Rules) -> str:
    """The answer and what stands in the way, for a person."""
    missing = {reason.code for reason in result.reasons if reason.effect == "incomplete"}
    others = [code for code in decision.reasons if code not in missing]
    unknown = [code for code in decision.reasons if code in missing]
    why = [", ".join(others)] if others else []
    why += [f"not measured: {', '.join(unknown)}"] if unknown else []
    if decision.rule and decision.rule.max_lines:
        why.append(f"changed lines: {changed_lines(result)}, limit {decision.rule.max_lines}")
    if f"rules_{rules.status}" in others:
        why.append(rules.detail)
    return " · ".join([f"Decision: {decision.answer}", *why])


def _lines(
    intent: ActionIntent, decision: str, answer: dict[str, Any], exit_code: int
) -> list[str]:
    """The same answer for a person."""
    target, facts = answer["target"], answer["measurement"]
    reasons = [f"{r['effect']}: {r['code']} · {r['detail']}" for r in answer["reasons"]]
    blockers = [line for line in reasons if line.startswith("blocker")]
    look = [line for line in reasons if line.startswith("notice: possible_secret")]
    branches = f"{target['destination_ref']} → {target['base_ref']}"
    # A complete check is not a clear one, so what blocks comes first.
    lines = [f"Preview · {target['base_repo']} · {branches}", decision, *blockers, *look]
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
    # Keys come first, so a long list can't hide one. A person who is asked has to see every place.
    findings = sorted(facts["findings"], key=lambda finding: finding["pattern"] in BROAD_PATTERNS)
    shown = len(findings) if answer["decision"]["answer"] == "ask" else _SHOWN_FINDINGS
    for finding in findings[:shown]:
        where = finding["source"].replace("_", " ")
        where += f" {finding['path']}" if finding["path"] else ""
        where += f", line {finding['line']}" if finding["line"] else ""
        where += f", commit {finding['commit'][:12]}" if finding["commit"] else ""
        lines.append(f"Secret pattern {finding['pattern']} in {where}")
    if (more := len(findings) - shown) > 0:
        lines.append(f"{more} more matches; --json lists all")
    lines += [line for line in reasons if line not in blockers + look]
    ending = f" · blockers: {len(blockers)}" if blockers else ""
    ending += f" · exit {exit_code}" if exit_code else ""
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

    The decision says what your rules answer: allow, ask or refuse. Exit code 0: everything was
    measured, whatever the decision is. 3: something is unknown. 2: wrong use, or switched off.
    1: git could not check the branch names, so nothing was measured.
    """
    _start(workplace)
    if kind not in MEASURED_KINDS + RESERVED_KINDS:
        raise click.UsageError(f"not supported yet; KIND can be {' or '.join(MEASURED_KINDS)}")
    host, repo = _repository(repo)
    unchecked: Reason | None = None
    if kind in MEASURED_KINDS:
        for option, name in (("--base", base), ("--branch", branch)):
            try:
                if not git_facts.is_branch_name(name):
                    raise click.UsageError(f"{option} needs a branch name")
            except Unmeasured as error:
                unchecked = error.reason
        if kind == "open_pr" and title_file is None:
            raise click.UsageError("open_pr needs --title-file")
        if kind == "push_branch" and (title_file or body_file):
            raise click.UsageError("push_branch sends no title or text")
    title, body = _text(title_file, "--title-file"), _text(body_file, "--body-file")
    intent = ActionIntent(workplace, kind, host, repo, base, repo, branch, head, title, body)
    if unchecked:
        result = Measurement((unchecked,), intent=intent)
    else:
        with git_facts.LocalRepository(os.getcwd()) as repository:
            remote_reader = github_facts.read_target if online else None
            result = measure_action(intent, repository, remote_reader, local_base=local_base)
    exit_code = 1 if unchecked else 0 if result.complete else 3
    rules = action_rules.load_rules(workplace)
    decision = decide(intent, result, rules, Context())
    answer = _document(intent, result, decision, rules)
    text = _decision_line(result, decision, rules)
    click.echo(
        json.dumps(answer) if as_json else "\n".join(_lines(intent, text, answer, exit_code))
    )
    if exit_code:
        raise click.exceptions.Exit(exit_code)


def _is_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _forget_typed_input() -> None:
    """Drop what was typed before the rules were on the screen."""
    termios.tcflush(sys.stdin, termios.TCIFLUSH)


def _ask(shown: Rules) -> bool:
    click.echo(f"Workplace   {shown.workplace}")
    for line in action_rules.render_rules(shown):
        click.echo(line)
    click.echo("A secret, a missing fact or a change in .github is never allowed by a rule.")
    click.echo("This is advisory: a program that runs as your user could go around it.")
    _forget_typed_input()
    answer: str = click.prompt("Type yes to confirm these rules", default="no", show_default=False)
    return answer.strip().lower() == "yes"


@act.command()
@click.argument("action", required=False, type=click.Choice(["confirm"]))
@click.option("--workplace", required=True, help="Short name of your workplace.")
def rules(action: str | None, workplace: str) -> None:
    """Show your rules for a workplace, or confirm them.

    Rules are a file that you write. They allow nothing until you run `cao act rules confirm` in a
    terminal, and nothing again after the file changed.
    """
    _start(workplace)
    if action is None:
        found = action_rules.load_rules(workplace)
        click.echo(f"Rules file  {printable(str(found.path))}")
        active = (
            ""
            if found.status == "confirmed"
            else " No rule is active, so nothing is allowed without a question."
        )
        click.echo(f"Status      {found.status}: {found.detail}.{active}")
        if found.status == "missing":
            click.echo(
                f"To allow something, make its folder and write it, like this:\n{action_rules.EXAMPLE}"
            )
        elif found.status in ("confirmed", "unconfirmed", "changed"):
            click.echo("\n".join(action_rules.render_rules(found)))
        return
    if not _is_terminal():
        raise click.UsageError("confirm needs a terminal, so that a person reads the rules")
    try:
        confirmed = action_rules.confirm_rules(workplace, _ask)
    except action_rules.RulesError as error:
        raise click.ClickException(str(error)) from None
    if not confirmed:
        raise click.ClickException("not confirmed; nothing changed")
    click.echo("Confirmed · advisory")
