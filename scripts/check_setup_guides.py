#!/usr/bin/env python3
"""Validate agent-run setup guides without executing their instructions."""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

import click
from markdown_it import MarkdownIt
from markdown_it.token import Token

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.utils.markdown_links import _links, _validate_destination

REQUIRED = {"feature", "title", "applies_to", "user_steps", "consent_before", "touches", "undo"}
STEP = re.compile(r"^#{1,4}\s*\d+\s*[.)].*$", re.MULTILINE)
CANONICAL_STEP = re.compile(r"^## (\d+)\. ")
COMMAND = re.compile(r"\bcao[ \t]+([\w-]+)(?:[ \t]+([\w-]+))?")
OUTPUT_ONLY_INFO = frozenset({"text", "json", "yaml", "toml"})
PRIVATE_FILE = re.compile(
    r"(?<![a-z0-9])(?:credentials?|(?:keys?|tokens?|secrets?|api[_-]?key)(?=$|[._-])|\.netrc|\.env(?:\..*)?|.*\.pem|id_[a-z0-9]+)(?![a-z0-9])"
    r"|\Aauth\.json\Z",
    re.I,
)
SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


def _fences(tokens: list[Token]) -> list[Token]:
    return [token for token in tokens if token.type == "fence"]


def _command_segments(line: str) -> list[list[str]]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    words = list(lexer)
    segments: list[list[str]] = [[]]
    for word in words:
        if word in (";", "&&", "||", "|", "&"):
            segments.append([])
        else:
            segments[-1].append(word)
    return segments


def _is_environment_dump(words: list[str]) -> bool:
    command = words[0]
    arguments = iter(words[1:])
    operand = next(arguments, None)
    while operand is not None and operand.startswith("-") and operand != "-":
        if operand in ("--help", "--version"):
            return False
        if operand == "--":
            operand = next(arguments, None)
            break
        if command == "env" and (
            operand in ("--unset", "--chdir") or re.fullmatch(r"-[0iv]*[uCP]", operand)
        ):
            if next(arguments, None) is None:
                return False
        operand = next(arguments, None)
    if command == "env":
        if operand == "-":
            operand = next(arguments, None)
        while operand is not None and "=" in operand:
            operand = next(arguments, None)
    return (
        operand is None
        or operand.startswith((">", "<", "&"))
        or (operand.isdigit() and next(arguments, "").startswith((">", "<")))
    )


def _command_block_errors(
    block: str, path: Path, first_line: int, context: click.Context | None = None
) -> list[str]:
    errors = []
    lines = enumerate(block.splitlines(), start=first_line)
    for line_number, line in lines:
        command_line = re.sub(r"^\s*(?:\$\s+|>\s+)", "", line)
        while True:
            try:
                segments = _command_segments(command_line)
                break
            except ValueError as error:
                # shlex reports this only for an active escape, so a comment ending in
                # a backslash cannot consume the next command.
                if str(error) == "No escaped character" and (continuation := next(lines, None)):
                    command_line = command_line[:-1] + continuation[1]
                    continue
                errors.append(f"{path}:{line_number}: cannot parse command line: {error}")
                segments = []
                break
        for substitution in SUBSTITUTION.finditer(command_line):
            nested_command = substitution.group(1) or substitution.group(2) or ""
            errors.extend(_command_block_errors(nested_command, path, line_number))
        for segment in segments:
            words = segment[:]
            while words and words[0] in ("sudo", "command"):
                launcher = words.pop(0)
                while words and words[0].startswith("-"):
                    option = words.pop(0)
                    if launcher == "sudo" and option in ("-u", "-g", "-h", "-p", "-C") and words:
                        words.pop(0)
            if words and words[0] in ("env", "printenv") and _is_environment_dump(words):
                errors.append(f"{path}: bare environment dump in command block")
            if words and words[0] in ("cat", "head", "tail", "less", "grep", "sed", "awk"):
                for argument in words[1:]:
                    target = Path(argument)
                    if PRIVATE_FILE.search(target.name) or target.match(".config/gh/hosts.yml"):
                        errors.append(f"{path}: cat of key file in command block")
                        break
        if re.search(r"\bcao\s+env\s+list\b", command_line):
            errors.append(f"{path}: cao env list in command block")
        if context is not None:
            errors.extend(_command_errors(command_line, path, context))
    return errors


def _command_errors(block: str, path: Path, context: click.Context) -> list[str]:
    errors = []
    for command in COMMAND.finditer(block):
        name, subname = command.groups()
        if name.startswith("-") or name in ("--skill", "--version"):
            continue
        root_cmd = cli.get_command(context, name)
        if root_cmd is None:
            errors.append(f"{path}: unknown cao command {name}")
        elif (
            isinstance(root_cmd, click.Group)
            and subname
            and not subname.startswith("-")
            and subname not in ("$",)
            and root_cmd.get_command(click.Context(root_cmd, parent=context), subname) is None
        ):
            errors.append(f"{path}: unknown cao command {name} {subname}")
    return errors


def check_guide(path: Path, root: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    errors: list[str] = []
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        return [f"{path}: missing front matter"]
    fields = dict(re.findall(r"^([a-z_]+):\s*(.*?)\s*$", match.group(1), re.MULTILINE))
    if set(fields) != REQUIRED or len(fields) != len(
        re.findall(r"^([a-z_]+):", match.group(1), re.MULTILINE)
    ):
        errors.append(f"{path}: front matter keys differ: {sorted(set(fields) ^ REQUIRED)}")
    if fields.get("feature") != path.stem or not re.fullmatch(
        r"[a-z][a-z0-9-]*", fields.get("feature", "")
    ):
        errors.append(f"{path}: feature must match filename and be a short id")
    if not fields.get("title") or not fields.get("applies_to"):
        errors.append(f"{path}: title and applies_to must not be empty")
    for key in ("user_steps", "consent_before", "touches"):
        if not re.fullmatch(r"\[[^\]\n]*\]", fields.get(key, "")):
            errors.append(f"{path}: {key} must be a list")
    if fields.get("undo") not in ("true", "false"):
        errors.append(f"{path}: undo must be true or false")

    parser = MarkdownIt("commonmark")
    tokens = parser.parse(text)
    fences = _fences(tokens)
    lines = text.splitlines(keepends=True)
    for fence in fences:
        if fence.map is not None:
            lines[fence.map[0] : fence.map[1]] = ["\n"] * (fence.map[1] - fence.map[0])
    prose = "".join(lines)
    steps = list(STEP.finditer(prose))
    numbers = []
    for step in steps:
        canonical = CANONICAL_STEP.match(step.group())
        if canonical is None:
            errors.append(f"{path}: step heading must use ## N. ")
        else:
            numbers.append(int(canonical.group(1)))
    if not steps or numbers != list(range(1, len(steps) + 1)):
        errors.append(f"{path}: numbered steps must begin at 1 and be consecutive")
    for key in ("user_steps", "consent_before"):
        listed = fields.get(key, "")
        if re.fullmatch(r"\[[0-9, ]*\]", listed):
            for number in re.findall(r"\d+", listed):
                if int(number) not in numbers:
                    errors.append(f"{path}: {key} references absent step {number}")
        elif key in fields:
            errors.append(f"{path}: {key} must contain step numbers")
    marked_user_steps = []
    for index, step in enumerate(steps):
        body = prose[
            step.end() : steps[index + 1].start() if index + 1 < len(steps) else len(prose)
        ]
        body = body.split("\n## ", 1)[0]
        if re.search(r">\s*\*\*User step\.\*\*", body):
            if canonical := CANONICAL_STEP.match(step.group()):
                marked_user_steps.append(int(canonical.group(1)))
        if (
            not re.search(r"\*\*(?:What you should see|Check):?\*\*", body)
            and not re.search(r"\*\*What you should see(?:,?[^*]*):\*\*", body)
            and not re.search(r">\s*\*\*User step\.", body)
        ):
            errors.append(f"{path}: step {step.group()} has no check or user-step marker")
    listed_user_steps = [int(number) for number in re.findall(r"\d+", fields.get("user_steps", ""))]
    if listed_user_steps != marked_user_steps:
        errors.append(f"{path}: user_steps must match the marked user steps {marked_user_steps}")

    ctx = click.Context(cli)
    for fence in fences:
        if fence.info.strip().split(" ")[0].lower() in OUTPUT_ONLY_INFO:
            continue
        first_line = fence.map[0] + 2 if fence.map is not None else 1
        errors.extend(_command_block_errors(fence.content, path, first_line, ctx))
    for token in tokens:
        if token.type == "inline" and token.children:
            for child in token.children:
                if child.type == "code_inline":
                    errors.extend(_command_errors(child.content, path, ctx))
    for destination, line in _links(path, parser):
        link_error = _validate_destination(
            root.resolve(), path.resolve(), destination, line, {}, parser
        )
        if link_error is not None:
            errors.append(
                f"{path}: unresolved relative link or anchor {destination}: {link_error.reason}"
            )
    return errors


def main(root: Path | None = None) -> int:
    if root is None:
        root = Path(__file__).resolve().parents[1]
    setup_dir = root / "docs/setup"
    guides = [
        path
        for path in sorted(setup_dir.glob("*.md"))
        if path.name not in ("TEMPLATE.md", "README.md", "snippets.md") and path.is_file()
    ]
    if not guides:
        print(f"{setup_dir}: no setup guide files found", file=sys.stderr)
        return 1
    errors = [error for path in guides for error in check_guide(path, root)]
    if errors:
        print("\n".join(errors), file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else None))
