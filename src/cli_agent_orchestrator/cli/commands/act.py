"""``cao act``: check an outward action, or save it for a person to read. Nothing is sent."""

import json
import os
import re
import shlex
import sqlite3
import sys
import termios
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

import click

from cli_agent_orchestrator.services.actions import git_facts, github_facts, proposals
from cli_agent_orchestrator.services.actions import rules as action_rules
from cli_agent_orchestrator.services.actions import snapshot, store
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
from cli_agent_orchestrator.services.actions.programs import find_program
from cli_agent_orchestrator.services.actions.proposals import Proposal
from cli_agent_orchestrator.services.actions.rules import Rules
from cli_agent_orchestrator.services.actions.text import find_patterns, printable, quoted
from cli_agent_orchestrator.services.config_service import ConfigService

_REPOSITORY = re.compile(rf"(?:([A-Za-z0-9.-]+)/)?({action_rules.REPOSITORY})")
_MAX_TEXT_BYTES = 1024 * 1024
_SHOWN_FINDINGS = 20
_SHOWN_COMMITS = 50
_MAX_TITLE, _MAX_BODY = 256, 65536  # Characters.
_TARGET = ("workplace", "host", "base_repo", "base_ref", "push_repo", "destination_ref")


@click.group()
def act() -> None:
    """Check an outward action, and keep proposals for a person."""


def _require_enabled() -> None:
    if ConfigService.get("act.enabled") is not True:
        raise click.UsageError("cao act is off. Switch it on: cao config set act.enabled true")


def _start(workplace: str) -> None:
    """What every command for one workplace needs first."""
    _require_enabled()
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


def _facts(intent: ActionIntent, result: Measurement) -> dict[str, Any]:
    """What was asked for and what was measured. A null fact is unknown, and a reason says why."""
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
    target = {name: printable(getattr(intent, name)) for name in _TARGET}
    return {"kind": intent.kind, "target": target, "measurement": measurement}


def _document(
    intent: ActionIntent, result: Measurement, decision: Decision, rules: Rules, mode: str
) -> dict[str, Any]:
    """The versioned JSON answer."""
    return {
        "schema_version": 1,
        "mode": mode,
        **_facts(intent, result),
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


def _measured(answer: dict[str, Any]) -> list[str]:
    """The size, the commits and the secret scan, for a person."""
    target, facts = answer["target"], answer["measurement"]
    lines = []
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
    return [*lines, f"Secret scan: {scan}"]


def _found(answer: dict[str, Any], limit: int | None = None) -> list[str]:
    """Where a secret pattern matched, at most ``limit`` places."""
    # Keys come first, so a long list can't hide one. A person who is asked has to see every place.
    findings = sorted(
        answer["measurement"]["findings"], key=lambda finding: finding["pattern"] in BROAD_PATTERNS
    )
    lines = []
    for finding in findings[:limit]:
        where = finding["source"].replace("_", " ")
        where += f" {finding['path']}" if finding["path"] else ""
        where += f", line {finding['line']}" if finding["line"] else ""
        where += f", commit {finding['commit'][:12]}" if finding["commit"] else ""
        lines.append(f"Secret pattern {finding['pattern']} in {where}")
    if more := len(findings) - len(findings[:limit]):
        lines.append(f"{more} more matches; --json lists all")
    return lines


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
    first = f"{answer['mode'].capitalize()} · {target['base_repo']} · {branches}"
    lines = [first, decision, *blockers, *look]
    if intent.title is not None:
        lines.append(f"Title: {printable(intent.title)}")
    lines += [*_measured(answer), f"Destination {facts['destination']}"]
    if intent.kind == "push_branch":
        answers = {True: "yes", False: "no", None: "unknown"}
        lines.append(f"Fast-forward: {answers[facts['fast_forward']]}")
    lines += _found(answer, None if answer["decision"]["answer"] == "ask" else _SHOWN_FINDINGS)
    lines += [line for line in reasons if line not in blockers + look]
    ending = f" · blockers: {len(blockers)}" if blockers else ""
    ending += f" · exit {exit_code}" if exit_code else ""
    return [*lines, f"Measurement {facts['status']} · nothing was sent{ending}"]


def _show(
    intent: ActionIntent,
    found: Proposal,
    exit_code: int,
    as_json: bool,
    mode: str = "preview",
    more: dict[str, Any] | None = None,
    ending: Sequence[str] = (),
) -> None:
    """Print the answer of a command and leave with its exit code. ``more`` is only in JSON."""
    answer = {**_document(intent, found.result, found.decision, found.rules, mode), **(more or {})}
    text = _decision_line(found.result, found.decision, found.rules)
    lines = [*_lines(intent, text, answer, exit_code), *ending]
    click.echo(json.dumps(answer) if as_json else "\n".join(lines))
    if exit_code:
        raise click.exceptions.Exit(exit_code)


def _target_options(command: Callable[..., None]) -> Callable[..., None]:
    """The options that say what goes where. ``check`` and ``propose`` have the same."""
    file = click.Path(path_type=Path)
    for option in reversed(
        [
            click.argument("kind"),
            click.option("--workplace", required=True, help="Short name of your workplace."),
            click.option("--repo", required=True, help="GitHub repository, OWNER/NAME."),
            click.option("--base", default="", help="Branch the change is compared with."),
            click.option(
                "--head", default="HEAD", show_default=True, help="Local revision to send."
            ),
            click.option("--branch", default="", help="Branch name on GitHub."),
            click.option("--title-file", type=file, help="File with the exact title."),
            click.option("--body-file", type=file, help="File with the exact text."),
            click.option("--json", "as_json", is_flag=True, help="Print one JSON object."),
        ]
    ):
        command = option(command)
    return command


def _intent(
    kind: str,
    workplace: str,
    repo: str,
    base: str,
    head: str,
    branch: str,
    title_file: Path | None,
    body_file: Path | None,
    is_branch_name: Callable[[str], bool] | None = None,
) -> tuple[ActionIntent, Reason | None]:
    """What is wanted, and why git could not check the branch names, if it couldn't."""
    is_branch_name = is_branch_name or git_facts.is_branch_name
    host, repo = _repository(repo)
    unchecked: Reason | None = None
    if kind in MEASURED_KINDS:
        for option, name in (("--base", base), ("--branch", branch)):
            try:
                if not is_branch_name(name):
                    raise click.UsageError(f"{option} needs a branch name")
            except Unmeasured as error:
                unchecked = error.reason
        if kind == "open_pr" and title_file is None:
            raise click.UsageError("open_pr needs --title-file")
        if kind == "push_branch" and (title_file or body_file):
            raise click.UsageError("push_branch sends no title or text")
    title, body = _text(title_file, "--title-file"), _text(body_file, "--body-file")
    intent = ActionIntent(workplace, kind, host, repo, base, repo, branch, head, title, body)
    return intent, unchecked


@act.command()
@_target_options
@click.option("--local-base", help="Local revision to compare with if GitHub's can't be used.")
@click.option("--online", is_flag=True, help="Ask GitHub once, through your own gh.")
def check(
    kind: str,
    workplace: str,
    local_base: str | None,
    online: bool,
    as_json: bool,
    **target: Any,
) -> None:
    """Measure an action and send nothing. KIND is open_pr or push_branch.

    The decision says what your rules answer: allow, ask or refuse. Exit code 0: everything was
    measured, whatever the decision is. 3: something is unknown. 2: wrong use, or switched off.
    1: git could not check the branch names, so nothing was measured.
    """
    _start(workplace)
    if kind not in MEASURED_KINDS + RESERVED_KINDS:
        raise click.UsageError(f"not supported yet; KIND can be {' or '.join(MEASURED_KINDS)}")
    intent, unchecked = _intent(kind, workplace, **target)
    if unchecked:
        result = Measurement((unchecked,), intent=intent)
    else:
        with git_facts.LocalRepository(os.getcwd()) as repository:
            remote_reader = github_facts.read_target if online else None
            result = measure_action(intent, repository, remote_reader, local_base=local_base)
    exit_code = 1 if unchecked else 0 if result.complete else 3
    rules = action_rules.load_rules(workplace)
    decision = decide(intent, result, rules, Context())
    _show(intent, Proposal(result, rules, decision), exit_code, as_json)


@contextmanager
def _proposals(failed: str, make: bool = False) -> Iterator[bool]:
    """Whether there is a place with proposals; ``make`` makes it. ``failed`` starts an error."""
    from sqlalchemy.exc import SQLAlchemyError

    from cli_agent_orchestrator.clients.database import LaunchSchemaError

    known = (sqlite3.Error, SQLAlchemyError, OSError, LaunchSchemaError, store.StoreError)
    try:
        yield store.prepare(make)
    except known as error:
        cause = getattr(error, "orig", None) or getattr(error, "strerror", None) or error
        start = "" if isinstance(error, store.Unclear) else f"{failed}: "
        raise click.ClickException(start + printable(str(cause))) from None


def _when(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _check_texts(intent: ActionIntent) -> None:
    title, body = intent.title or "", intent.body or ""
    if not title or title != title.strip() or len(title.splitlines()) != 1:
        hint = "write the file without a newline at the end"
        raise click.UsageError(f"the title must be one line without spaces around it; {hint}")
    for name, text, limit in (("title", title, _MAX_TITLE), ("text", body, _MAX_BODY)):
        if len(text) > limit:
            raise click.UsageError(f"the {name} has {len(text)} characters; the limit is {limit}")
        if "\0" in text:
            raise click.UsageError(f"the {name} has a NUL character")


@act.command()
@_target_options
def propose(kind: str, workplace: str, as_json: bool, **target: Any) -> None:
    """Save a pull request that you want to open, for a person to read. Nothing is sent.

    KIND is open_pr. GitHub is asked at most once. The commits, the title and the text are copied,
    so later changes in the clone don't change the proposal. Exit code 0: saved, or it waits
    already. 1: refused or failed. 2: wrong use, or switched off. 3: something is unknown.
    """
    _start(workplace)
    if kind != "open_pr":
        raise click.UsageError("not supported yet; KIND can be open_pr")
    try:
        is_branch_name = partial(git_facts.is_branch_name, git=find_program("git"))
        intent, unchecked = _intent(kind, workplace, **target, is_branch_name=is_branch_name)
    except Unmeasured as error:
        raise click.ClickException(f"nothing was saved: {error.reason.detail}") from None
    if unchecked:
        raise click.ClickException(f"nothing was saved: {unchecked.detail}")
    _check_texts(intent)
    with _proposals("nothing was saved", make=True):
        proposal = proposals.propose(intent, os.getcwd())
    action, result = proposal.action, proposal.result
    exit_code = 0 if action and result.diff and result.history else 1 if result.complete else 3
    ending, saved = ["Nothing was saved"], None
    if action:
        saved = {"id": action.id, "state": "asked", "expires_at": action.expires_at}
        saved |= {"new_base": proposal.new_base}
        first = "Saved as" if proposal.is_new else "The same proposal is waiting already:"
        until = f"waits for a person until {_when(action.expires_at)}"
        moved = f"GitHub's {quoted(action.base_ref)} has moved since, to {proposal.new_base}"
        ending = [f"{moved}. The answer above is about the saved base"] if proposal.new_base else []
        ending.append(f"{first} {action.id} · {until}")
        ending.append(f"A person can read it with: cao act status {action.id}")
    intent = result.intent or intent  # Of a proposal that waits, as it was saved.
    _show(intent, proposal, exit_code, as_json, "proposal", {"action": saved}, ending)


def _text_lines(text: str | None) -> list[str]:
    """Each line behind a mark, so that no line of the text can look like one of CAO."""
    if not text:
        return ["Text: none" if text is None else "Text: empty"]
    lines = text.split("\n")
    ending = [] if lines[-1] == "" else ["(no newline at the end)"]
    marked = [f"  | {quoted(line)}" for line in (lines if ending else lines[:-1])]
    return ["Text:", *marked, *ending]


def _details(action: store.Action, online: bool = False) -> tuple[list[str], bool]:
    """One proposal for a person, all that would become public, and whether every fact was measured.

    With ``online`` everything is about GitHub's base branch as it is now, not as it was saved.
    """
    branches = f"{quoted(action.destination_ref)} → {quoted(action.base_ref)}"
    state = "waiting" if action.state == "asked" else action.outcome
    launch = "not known" if action.launch_id is None else f"launch {action.launch_id}"
    lines = [
        f"Open a pull request in {quoted(action.repo)} · {branches}",
        f"Proposal {action.id} · {state} · workplace {action.workplace}",
        f"Asked by: {launch}, {_when(action.created_at)}",
    ]
    then = f"Base: {action.base_oid}, where GitHub's {quoted(action.base_ref)} was then"
    head = f"Head: {action.head_oid}"
    if action.state != "asked":
        lines += [then, head]
        lines.append(f"Ended: {_when(action.ended_at or 0)}; its title and text were removed")
        lines += [f"Reason: {quoted(action.reason)}"] if action.reason else []
        return lines + _copy_left(action), True
    result, commits = proposals.look_at(action, online)
    remote, codes = result.remote, {reason.code for reason in result.reasons}
    notes = [f"{reason.effect}: {reason.code} · {reason.detail}" for reason in result.reasons]
    if online and remote.repository_id:
        account = quoted(remote.login) if remote.login else "an unknown account"
        lines.append(f"GitHub was asked just now, as {account}")
        pull = {"open": "yes", "none": "no"}.get(remote.pull_request, "unknown")
        lines.append(f"Branch on GitHub: {remote.destination.state} · open pull request: {pull}")
    if online and remote.base.tip:
        moved = remote.base.tip != action.base_oid
        then = f"Base: {remote.base.tip}, where GitHub's {quoted(action.base_ref)} is now"
        then += f"; it was {action.base_oid} when this was proposed" if moved else ""
    lines += [then, head, f"Waits until: {_when(action.expires_at)}"]
    if not (result.history and result.intent):
        what = "GitHub's state or the commits" if online else "The commits"
        lines.append(f"{what} can't be read, so their size and the secret scan are missing:")
        lines += [f"  {note}" for note in notes]
    else:
        facts = _facts(result.intent, result)
        readable = not codes & {"objects_missing", "git_failed", "git_too_old"}
        listed = [f"  | {oid[:12]} {quoted(line)}" for oid, line in commits[:_SHOWN_COMMITS]]
        if (more := len(commits) - _SHOWN_COMMITS) > 0:
            listed.append(f"  {more} more" + ("; the history command below shows all" * readable))
        *size, scan = _measured(facts)
        lines += [*size, *listed, scan, *_found(facts)]
        lines += notes
        # As the measurement reads them: no settings but the attributes in the commit itself.
        base, head = result.base_oid, action.head_oid
        git = shlex.quote(find_program("git"))
        folder = shlex.quote(str(snapshot.snapshot_path(action.workplace, action.id)))
        run = f"env -i GIT_CONFIG_NOSYSTEM=1 GIT_ATTR_NOSYSTEM=1 {git} --no-pager -C {folder}"
        options = " ".join(git_facts.diff_options())
        if readable and result.diff:
            lines.append(f"Changes: {run} --attr-source={head} diff {options} {base}...{head}")
        if readable:
            lines.append(f"History: {run} --attr-source={head} log -c {options} {base}..{head}")
    lines.append(f"Title: {quoted(action.title or '')}")
    lines += _text_lines(action.body)
    lines.append("A backslash is shown as two, a control or invisible character as an escape.")
    return [*lines, "Nothing was sent"], result.complete


def _copy_left(action: store.Action) -> list[str]:
    """A line if an ended proposal still has its copy."""
    folder = snapshot.snapshot_path(action.workplace, action.id)
    why = snapshot.why_left(action.workplace, action.id)
    return [f"The copy in {quoted(str(folder))} is still there: {why}"] if why else []


@act.command()
@click.argument("action_id", metavar="[ID]", required=False)
@click.option("--online", is_flag=True, help="Compare with GitHub as it is now. Needs an ID.")
def status(action_id: str | None, online: bool) -> None:
    """List the proposals that wait for a person, or show one in full.

    GitHub is asked only with --online. CAO then fetches the base branch into its own copy if it
    moved. Exit code 3: with --online, something is unknown.
    """
    _require_enabled()
    if online and not action_id:
        raise click.UsageError("--online needs the ID of a proposal")
    lines, measured = [], True
    with _proposals("the proposals can't be read") as ready:
        if ready:
            store.expire()
            snapshot.sweep(store.is_waiting)
        found = store.get(action_id) if ready and action_id else None
        if action_id and not found:
            raise click.ClickException(f"there is no proposal {quoted(action_id)}")
        for action in store.waiting() if ready and not found else []:
            where = f"{quoted(action.repo)} · {quoted(action.destination_ref)}"
            lines.append(f"{action.id}  {action.kind}  {where} · until {_when(action.expires_at)}")
        if found:
            lines, measured = _details(found, online)
    click.echo("\n".join(lines or ["Nothing waits for a person"]))
    if online and not measured:
        raise click.exceptions.Exit(3)


@act.command()
@click.argument("action_id", metavar="ID")
@click.option("--reason", help="Why, for whoever proposed it. At most 500 characters.")
def reject(action_id: str, reason: str | None) -> None:
    """End a proposal that waits. CAO removes its title, its text and the copy of its commits."""
    _require_enabled()
    if reason is not None and len(reason) > 500:
        raise click.UsageError("--reason takes at most 500 characters")
    strong = {name for name, _ in find_patterns(reason or "")} - set(BROAD_PATTERNS)
    if strong:
        raise click.UsageError(f"--reason matches a secret pattern: {', '.join(sorted(strong))}")
    action = None
    with _proposals("nothing was changed") as ready:
        if ready:
            snapshot.sweep(store.is_waiting)  # Stops at a link, before anything is changed.
            action = store.reject(action_id, reason)
            with suppress(sqlite3.Error, OSError):
                snapshot.sweep(store.is_waiting)
    if action is None:
        raise click.ClickException(f"no proposal {quoted(action_id)} is waiting")
    click.echo("\n".join([f"Rejected {action.id} · nothing was sent", *_copy_left(action)]))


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
