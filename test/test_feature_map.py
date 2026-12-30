"""Contract checks for the feature map in docs/feature-map/."""

import argparse
import re
import shlex
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import click
import pytest
from fastapi.routing import APIRoute
from markdown_it import MarkdownIt

from cli_agent_orchestrator.utils.markdown_links import validate_markdown_links

REPO_ROOT = Path(__file__).resolve().parents[1]
FEATURE_MAP = REPO_ROOT / "docs" / "feature-map"
README = FEATURE_MAP / "README.md"

# The four questions docs/feature-map/README.md asks every entry to answer.
REQUIRED_SECTIONS = (
    "What exists",
    "How a user reaches it",
    "How to drive it",
    "What usually lies",
)

# The table that "Adding an entry" tells authors to add each file to.
SWEEP_ORDER_HEADING = "Sweep order"

_PARSER = MarkdownIt("commonmark").enable("table")


def _entries():
    return sorted(path for path in FEATURE_MAP.glob("*.md") if path.name != "README.md")


def _tokens(path):
    return _PARSER.parse(path.read_text(encoding="utf-8"))


def _h2_headings(tokens):
    """Text of each level-2 heading. Code blocks of any fence style are not headings."""
    return [
        tokens[index + 1].content.strip()
        for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.tag == "h2"
    ]


def _has_section(headings, name):
    # A heading may qualify its name, as providers.md's "What usually lies (all providers)".
    return any(heading == name or heading.startswith(name + " ") for heading in headings)


def _sweep_order_link_targets(tokens):
    """Files linked from the first table after the Sweep order heading, resolved."""
    targets = set()
    in_section = in_table = False
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag == "h2":
            in_section = tokens[index + 1].content.strip() == SWEEP_ORDER_HEADING
        elif in_section and token.type == "table_open":
            in_table = True
        elif in_table and token.type == "table_close":
            break
        elif in_table and token.type == "inline":
            for child in token.children or ():
                href = child.attrGet("href") if child.type == "link_open" else None
                if not isinstance(href, str):
                    continue
                parts = urlsplit(href)
                if parts.scheme or parts.netloc or not parts.path:
                    continue
                targets.add((FEATURE_MAP / unquote(parts.path)).resolve())
    return targets


def test_feature_map_has_entries():
    assert _entries(), "docs/feature-map/ has no entry files besides README.md"


def test_every_feature_map_entry_has_the_four_sections():
    missing = {}
    for entry in _entries():
        headings = _h2_headings(_tokens(entry))
        absent = [name for name in REQUIRED_SECTIONS if not _has_section(headings, name)]
        if absent:
            missing[entry.name] = absent
    assert not missing, f"feature-map entries missing a '## ' section: {missing}"


def test_feature_map_sweep_order_table_links_every_entry():
    targets = _sweep_order_link_targets(_tokens(README))
    assert targets, f"no links found in the '## {SWEEP_ORDER_HEADING}' table of README.md"
    unlinked = [entry.name for entry in _entries() if entry.resolve() not in targets]
    assert (
        not unlinked
    ), f"docs/feature-map/README.md's '{SWEEP_ORDER_HEADING}' table does not link: {unlinked}"


def test_feature_map_readme_links_resolve():
    # The same validator CI's "Validate Markdown links" step runs, on this one file.
    errors = validate_markdown_links(REPO_ROOT, [README])
    assert not errors, "\n".join(str(error) for error in errors)


# Reference forms used in the map. A route parameter's spelling is immaterial.
_COMMAND = re.compile(r"(?<![\w/.-])(cao(?:-server)?)(?=\s|$)")
_ROUTE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[^\s\x60?'\"\[,;)]+)")
_CODE_SPAN = re.compile(r"(?<!\x60)\x60([^\x60]+)\x60(?!\x60)")
_PARAMETER = re.compile(r"\{[^}/]+\}|<[^>/]+>")


def _route_path(path):
    return _PARAMETER.sub("{}", path)


def _click_options(command):
    ctx = click.Context(command)
    return frozenset(
        name
        for param in command.get_params(ctx)
        if isinstance(param, click.Option)
        for name in (*param.opts, *param.secondary_opts)
    )


def _command_tree(root, name):
    yield (name,), (_click_options(root), isinstance(root, click.Group))
    if isinstance(root, click.Group):
        ctx = click.Context(root)
        for sub_name in root.list_commands(ctx):
            sub = root.get_command(ctx, sub_name)
            if sub is not None:
                for path, options in _command_tree(sub, sub_name):
                    yield (name, *path), options


@pytest.fixture
def surfaces(tmp_path, monkeypatch):
    from cli_agent_orchestrator.api import backlog, main
    from cli_agent_orchestrator.cli.main import cli

    # Resolve the gated Click groups without using the operator's settings.
    monkeypatch.setenv("CAO_HOME_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text(
        '{"tasks":{"enabled":true},"backlog":{"enabled":true,"attempts":{"enabled":true},'
        '"mcp":{"enabled":true},"wake":{"mode":"on","message":true}}}',
        encoding="utf-8",
    )
    commands = dict(_command_tree(cli, "cao"))

    # Capture the parser at parse time, before main can start the server.
    class ParserReady(Exception):
        pass

    def capture(parser):
        commands[("cao-server",)] = (frozenset(parser._option_string_actions), False)
        raise ParserReady

    with monkeypatch.context() as parser_patch, pytest.raises(ParserReady):
        parser_patch.setattr(argparse.ArgumentParser, "parse_args", capture)
        main.main()

    # Backlog attaches its router during lifespan. Build it with the enabled
    # coordinator shape without starting any jobs or opening a database.
    loop = SimpleNamespace(
        coordinator=SimpleNamespace(
            attempts=SimpleNamespace(agents_active=True, writes=True),
            wakes=SimpleNamespace(sends=True),
        )
    )
    routes = {
        (method, _route_path(route.path_format))
        for route in (*main.app.routes, *backlog._router(loop).routes)
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    return commands, routes


def _command_errors(text, commands):
    for match in _COMMAND.finditer(text):
        lexer = shlex.shlex(text[match.end() :], posix=True, punctuation_chars="();&|")
        lexer.whitespace_split = True
        tokens = []
        for token in lexer:
            if token and token[0] in "();&|":
                break
            tokens.append(token.strip("[]"))
        path = (match[1],)
        while tokens and path in commands and commands[path][1]:
            word = tokens[0]
            if not re.fullmatch(r"[a-z][a-z0-9-]*", word):
                break
            path += (tokens.pop(0),)
        command = " ".join(path)
        if path not in commands:
            yield f"unknown command {command!r}"
            continue
        for token in tokens:
            if token == "--":
                break
            option = token.split("=", 1)[0]
            if option.startswith("-") and option != "-" and option not in commands[path][0]:
                yield f"unknown option {option!r} on {command!r}"


def _name_errors(source, path, commands, routes):
    lines = source.splitlines(keepends=True)
    shell_blocks = []
    # Ignore transcript and data fences. Shell fences can contain continuations.
    for token in _PARSER.parse(source):
        if token.type in ("fence", "code_block") and token.map:
            start, end = token.map
            if token.info in ("bash", "sh", "shell"):
                shell_blocks.append((start + 2, token.content))
            lines[start:end] = ["\n"] * (end - start)
    prose = "".join(lines)
    for match in _CODE_SPAN.finditer(prose):
        if _COMMAND.match(match[1].lstrip()):
            line = prose.count("\n", 0, match.start()) + 1
            for error in _command_errors(match[1], commands):
                yield f"{path}:{line}: {error}"
    for match in _ROUTE.finditer(prose):
        method, route = match.groups()
        if (method, _route_path(route)) not in routes:
            line = prose.count("\n", 0, match.start()) + 1
            yield f"{path}:{line}: unknown route {method} {route}"
    for start, block in shell_blocks:
        script = re.sub(r"\\\n", " \x00", block)
        line = start
        for statement in script.splitlines():
            if not statement.lstrip().startswith("#"):
                for error in _command_errors(statement.replace("\x00", ""), commands):
                    yield f"{path}:{line}: {error}"
            line += 1 + statement.count("\x00")


def test_feature_map_names_resolve(surfaces):
    errors = [
        error
        for entry in [README, *_entries()]
        for error in _name_errors(
            entry.read_text(encoding="utf-8"), entry.relative_to(REPO_ROOT), *surfaces
        )
    ]
    assert not errors, "\n".join(errors)


def test_feature_map_inventory_includes_gated_surfaces(surfaces):
    commands, routes = surfaces
    assert "--withdraw" in commands["cao", "backlog", "wakes"][0]
    assert ("cao", "flow", "run") in commands
    assert ("cao", "plugin", "add") in commands
    assert ("POST", "/backlog/workplaces/{}/wakes/withdraw") in routes


@pytest.mark.parametrize(
    "reference, remove_command, remove_route, error",
    [
        ("\x60cao session status\x60", ("cao", "session", "status"), None, "unknown command"),
        ("\x60cao session list --terminal T\x60", None, None, "unknown option"),
        ("\x60DELETE /health\x60", None, None, "unknown route"),
        ("\x60GET /health\x60", None, ("GET", "/health"), "unknown route"),
    ],
)
def test_feature_map_name_errors(surfaces, reference, remove_command, remove_route, error):
    commands, routes = surfaces
    if remove_command:
        commands[(*remove_command[:-1], "renamed")] = commands.pop(remove_command)
    if remove_route:
        routes.remove(remove_route)
    [reported] = _name_errors(f"\n{reference}\n", "entry.md", commands, routes)
    assert reported.startswith(f"entry.md:2: {error}"), reported
