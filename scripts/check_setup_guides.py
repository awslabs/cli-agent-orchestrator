#!/usr/bin/env python3
"""Validate agent-run setup guides without executing their instructions."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import click
from markdown_it import MarkdownIt

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.utils.markdown_links import _links, _validate_destination

REQUIRED = {"feature", "title", "applies_to", "user_steps", "consent_before", "touches", "undo"}
STEP = re.compile(r"^## (\d+)\. ", re.MULTILINE)
COMMAND = re.compile(r"\bcao\s+([\w-]+)(?:\s+([\w-]+))?")
FENCE = re.compile(r"^```(?:bash|sh|shell|console)?\s*\n(.*?)^```", re.MULTILINE | re.DOTALL)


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

    steps = list(STEP.finditer(text))
    numbers = [int(step.group(1)) for step in steps]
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
        body = text[step.end() : steps[index + 1].start() if index + 1 < len(steps) else len(text)]
        body = body.split("\n## ", 1)[0]
        if re.search(r">\s*\*\*User step\.\*\*", body):
            marked_user_steps.append(int(step.group(1)))
        if (
            not re.search(r"\*\*(?:What you should see|Check):?\*\*", body)
            and not re.search(r"\*\*What you should see(?:,?[^*]*):\*\*", body)
            and not re.search(r">\s*\*\*User step\.", body)
        ):
            errors.append(f"{path}: step {step.group(1)} has no check or user-step marker")
    listed_user_steps = [int(number) for number in re.findall(r"\d+", fields.get("user_steps", ""))]
    if listed_user_steps != marked_user_steps:
        errors.append(f"{path}: user_steps must match the marked user steps {marked_user_steps}")

    ctx = click.Context(cli)
    for fence in FENCE.finditer(text):
        block = fence.group(1)
        for line in block.splitlines():
            if re.search(r"(?:^|[;&|]\s*|\$\(\s*)(?:env|printenv)\s*(?:\||;|$)", line):
                errors.append(f"{path}: bare environment dump in command block")
            if re.search(r"\bcao\s+env\s+list\b", line):
                errors.append(f"{path}: cao env list in command block")
            if re.search(
                r"\bcat\s+[^\n;|]*\b(?:key|token|credential|secret|\.env|\.pem)\b", line, re.I
            ):
                errors.append(f"{path}: cat of key file in command block")
        for command in COMMAND.finditer(block):
            name, subname = command.groups()
            if name.startswith("-") or name in ("--skill", "--version"):
                continue
            root_cmd = cli.get_command(ctx, name)
            if root_cmd is None:
                errors.append(f"{path}: unknown cao command {name}")
            elif (
                isinstance(root_cmd, click.Group)
                and subname
                and not subname.startswith("-")
                and subname not in ("$",)
            ):
                if root_cmd.get_command(click.Context(root_cmd, parent=ctx), subname) is None:
                    errors.append(f"{path}: unknown cao command {name} {subname}")

    parser = MarkdownIt("commonmark")
    for destination, line in _links(path, parser):
        link_error = _validate_destination(
            root.resolve(), path.resolve(), destination, line, {}, parser
        )
        if link_error is not None:
            errors.append(
                f"{path}: unresolved relative link or anchor {destination}: {link_error.reason}"
            )
    return errors


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    errors = [
        error
        for path in sorted((root / "docs/setup").glob("*.md"))
        if path.name not in ("TEMPLATE.md", "README.md", "snippets.md")
        for error in check_guide(path, root)
    ]
    if errors:
        print("\n".join(errors), file=sys.stderr)
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
