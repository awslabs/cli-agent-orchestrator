"""The person's rules for one workplace: what may go out without a question.

The rules are one JSON file in CAO's home. The person edits it by hand, and it allows nothing until
they have confirmed its exact bytes in a terminal. The confirmation is a separate small file with
the digest of those bytes, so any later change of the rules switches all of them off.

No file or folder below CAO's home may be a link here. CAO's home itself may be one. The check comes
just before the file is opened or written, so it finds a link that is there, not one that a program
puts there in between.

This is advisory. It notices a change, but an agent that runs under the same user account could
write both files. A caller that needs more than that needs a stronger check.
"""

import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from cli_agent_orchestrator.constants import CAO_HOME_DIR
from cli_agent_orchestrator.services.actions.models import (
    GITHUB_HOST,
    MEASURED_KINDS,
    ActionIntent,
)
from cli_agent_orchestrator.services.actions.text import printable
from cli_agent_orchestrator.utils.atomic_file import strict_identity_lock, unlocked_atomic_write

VERSION = 1
MAX_BYTES = 64 * 1024
EXAMPLE = """{
  "version": 1,
  "rules": [
    {"allow": "open_pr", "repo": "OWNER/NAME", "max_lines": 150}
  ]
}"""

_WORKPLACE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# OWNER/NAME. The accounts that a company manages on GitHub are called name_company.
REPOSITORY = r"[A-Za-z0-9-]+(?:_[A-Za-z0-9]+)?/[A-Za-z0-9._-]+"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TIME = "%Y-%m-%dT%H:%M:%SZ"

Status = Literal["missing", "unreadable", "invalid", "unconfirmed", "changed", "confirmed"]


@dataclass(frozen=True)
class Rule:
    """Allow one kind of action in one repository, up to ``max_lines`` added and deleted lines."""

    kind: str
    repo: str
    max_lines: int | None = None

    def covers(self, intent: ActionIntent) -> bool:
        """GitHub names ignore case. The limit is not looked at here."""
        repos = {intent.base_repo.lower(), intent.push_repo.lower()}
        same_place = intent.host == GITHUB_HOST and repos == {self.repo.lower()}
        return same_place and intent.kind == self.kind


@dataclass(frozen=True)
class Rules:
    """One read of the rules file. ``written`` is what it says; only ``active`` may allow."""

    workplace: str
    path: Path
    status: Status
    detail: str
    content: bytes = b""
    written: tuple[Rule, ...] = ()

    @property
    def active(self) -> tuple[Rule, ...]:
        return self.written if self.status == "confirmed" else ()


class RulesError(Exception):
    """The rules could not be confirmed. The text says why."""


def is_workplace(name: str) -> bool:
    """Whether ``name`` is a short name that is safe as the name of a folder."""
    return _WORKPLACE.fullmatch(name) is not None


def is_repository(name: str) -> bool:
    """Whether ``name`` is OWNER/NAME in plain ASCII, so that ignoring case is safe."""
    return re.fullmatch(REPOSITORY, name) is not None


def workplace_folder(workplace: str) -> Path:
    """Where everything of one workplace lies in CAO's home."""
    if not is_workplace(workplace):
        raise ValueError("not a workplace name")
    return CAO_HOME_DIR / "act" / workplace


def _read(path: Path) -> bytes:
    """All of a small regular file that is no link and in no linked folder below CAO's home.

    Without O_NONBLOCK a named pipe would wait for ever.
    """
    if any(part.is_symlink() for part in (path, path.parent, path.parent.parent)):
        raise OSError("it is a link or in a linked folder")
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("it is not a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            content = file.read(MAX_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(content) > MAX_BYTES:
        raise OSError(f"it is larger than {MAX_BYTES} bytes")
    return content


def _object(content: bytes) -> dict[str, Any]:
    """The JSON object in ``content``. A key that is given twice is an error, not the last one."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError("a key is given twice")
        return found

    try:
        value = json.loads(content.decode("utf-8"), object_pairs_hook=unique)
    except UnicodeDecodeError:
        raise ValueError("it is not UTF-8 text") from None
    except json.JSONDecodeError as error:
        raise ValueError(f"it is not JSON: line {error.lineno}, column {error.colno}") from None
    except RecursionError:
        raise ValueError("it is nested too deeply") from None
    if not isinstance(value, dict):
        raise ValueError("it is not a JSON object")
    return value


def _only(value: dict[str, Any], keys: set[str], where: str) -> None:
    if unknown := sorted(value.keys() - keys):
        raise ValueError(f"{where} has an unknown key: {printable(unknown[0])}")


def _parse(content: bytes) -> tuple[Rule, ...]:
    value = _object(content)
    _only(value, {"version", "rules"}, "the file")
    if type(value.get("version")) is not int or value["version"] != VERSION:
        raise ValueError(f'"version" must be {VERSION}')
    if not isinstance(value.get("rules"), list):
        raise ValueError('"rules" must be a list')
    rules: dict[tuple[str, str], Rule] = {}
    for number, item in enumerate(value["rules"], 1):
        where = f"rule {number}"
        if not isinstance(item, dict):
            raise ValueError(f"{where} is not an object")
        _only(item, {"allow", "repo", "max_lines"}, where)
        kind, repo, limit = item.get("allow"), item.get("repo"), item.get("max_lines")
        if kind not in MEASURED_KINDS:
            raise ValueError(f'{where}: "allow" must be {" or ".join(MEASURED_KINDS)}')
        if not isinstance(repo, str) or not is_repository(repo):
            raise ValueError(f'{where}: "repo" must be OWNER/NAME')
        if printable(repo) != repo:
            raise ValueError(f'{where}: "repo" looks like a secret, so it can not be shown to you')
        if "max_lines" in item and (type(limit) is not int or limit < 1):
            raise ValueError(f'{where}: "max_lines" must be a whole number from 1')
        if (kind, repo.lower()) in rules:
            raise ValueError(f"{where} is for the same repository and action as an earlier rule")
        rules[kind, repo.lower()] = Rule(kind, repo, limit)
    return tuple(rules.values())


def _receipt(workplace: str, content: bytes) -> str:
    receipt = {
        "version": VERSION,
        "workplace": workplace,
        "sha256": sha256(content).hexdigest(),
        "confirmed_at": datetime.now(timezone.utc).strftime(_TIME),
        "trust": "advisory",
    }
    return json.dumps(receipt) + "\n"


def _confirmed_digest(workplace: str, content: bytes) -> str:
    """The digest in a receipt that is complete and for this workplace. ValueError if it isn't."""
    receipt = _object(content)
    version, digest, time = (receipt.get(key) for key in ("version", "sha256", "confirmed_at"))
    if receipt.keys() != {"version", "workplace", "sha256", "confirmed_at", "trust"}:
        raise ValueError("not the fields of a receipt")
    if type(version) is not int or version != VERSION or receipt["trust"] != "advisory":
        raise ValueError("another version")
    if receipt["workplace"] != workplace:
        raise ValueError("for another workplace")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("not a digest")
    if not isinstance(time, str) or datetime.strptime(time, _TIME).strftime(_TIME) != time:
        raise ValueError("not a UTC time")
    return digest


def load_rules(workplace: str) -> Rules:
    """Read the rules and whether the person confirmed exactly these bytes. Never raises for them.

    A later send has to read them again and to decide again: this is one moment.
    """
    folder = workplace_folder(workplace)
    path = folder / "rules.json"

    def rules(status: Status, detail: str, *found: Any) -> Rules:
        return Rules(workplace, path, status, detail, *found)

    try:
        content = _read(path)
    except FileNotFoundError:
        return rules("missing", "there is no rules file")
    except OSError as error:
        return rules("unreadable", f"the rules file can't be read: {error.strerror or error}")
    try:
        written = _parse(content)
    except ValueError as error:
        return rules("invalid", f"the rules file is not valid: {error}", content)

    try:
        digest = _confirmed_digest(workplace, _read(folder / "confirmed.json"))
    except (OSError, ValueError):
        return rules("unconfirmed", "you have not confirmed these rules", content, written)
    if digest != sha256(content).hexdigest():
        return rules("changed", "the rules changed after you confirmed them", content, written)
    return rules("confirmed", "you confirmed these rules", content, written)


def render_rules(rules: Rules) -> list[str]:
    """Each rule of the file as a sentence, active or not."""
    does = {"open_pr": "opening a pull request", "push_branch": "a push to a branch"}
    lines = []
    for rule in rules.written:
        limit = f"up to {rule.max_lines} added plus deleted lines, as CAO estimates them"
        limit = limit if rule.max_lines else "of any size"
        lines.append(f"Allow {does[rule.kind]} in {printable(rule.repo)}, {limit}")
        if rule.kind == "push_branch":
            lines.append("  (still refused for now: CAO can't tell yet whose branch it is)")
    return lines or ["No rule"]


def confirm_rules(workplace: str, ask: Callable[[Rules], bool]) -> bool:
    """Show the rules through ``ask`` and record a yes for exactly the bytes that were shown."""
    shown = load_rules(workplace)
    if shown.status in ("missing", "unreadable", "invalid"):
        raise RulesError(shown.detail)
    if not ask(shown):
        return False
    receipt = shown.path.with_name("confirmed.json")
    try:
        # The name of the lock is fixed, so no link can lead two confirmations to two locks.
        with strict_identity_lock(f"act-rules:{shown.path}", receipt):
            if load_rules(workplace).content != shown.content:
                raise RulesError("the rules file changed while you were reading; confirm it again")
            # This replaces a link at the place of the receipt and never follows it.
            unlocked_atomic_write(receipt, _receipt(workplace, shown.content), mode=0o600)
    except OSError as error:
        raise RulesError(f"the confirmation can't be saved: {error.strerror or error}") from None
    return True
