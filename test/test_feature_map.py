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
_COMMAND = re.compile(
    r'(?:^|[;&|(])\s*(?:\w+=\S*\s+)*(?:fmap_run\s+|"\$\{fmap_env\[@\]\}"\s+)?'
    r"(cao(?:-server)?|curl)(?=\s|$)"
)
_CAO_URL = re.compile(r"\$(?:fmap_url|\{fmap_url\})(/[^?#]*)")
_LOOPBACK_URL = re.compile(r"https?://(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])(?=[:/?#]|$)", re.I)
_CURL_METHOD_FLAG = re.compile(
    r"--(?:request|data(?:-[a-z]+)*|json|form(?:-string)?|head|get|upload-file)(?:=|$)"
    r"|-[fsSv]*[XdFGIT]"
)
# Match quoted words, escapes, and comments as well, so their contents are never
# searched for a heredoc operator. Only the operator branch captures a delimiter.
_HEREDOC = re.compile(
    r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.|(?<!\S)#[^\n]*"""
    r"""|(?<!<)<<(?!<)-?[ \t]*(?P<quote>['"]?)(?P<delimiter>[a-zA-Z_]\w*)(?P=quote)"""
)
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


def _shell_words(text):
    lexer = shlex.shlex(text, posix=True, punctuation_chars="();&|")
    lexer.whitespace_split = True
    return lexer


def _shell_statements(block, first_line):
    """Keep continued and quoted lines together; skip literal heredoc data."""
    parts = []
    delimiter = None
    for line, text in enumerate(block.splitlines(), first_line):
        if delimiter:
            if text.lstrip("\t") == delimiter:
                delimiter = None
            continue
        if not parts:
            if text.lstrip().startswith("#"):
                continue
            start = line
        parts.append(text)
        if text.endswith("\\"):
            continue
        statement = "\n".join(parts).replace("\\\n", "\n")
        try:
            list(_shell_words(statement))
        except ValueError:
            continue  # The next line may close a quoted prompt.
        yield start, statement
        parts.clear()
        for match in _HEREDOC.finditer(statement):
            if match["delimiter"]:
                delimiter = match["delimiter"]
                break
    if parts:
        yield start, "\n".join(parts)


def _route_exists(method, path, routes):
    return any(
        verb == method and re.fullmatch(re.escape(route).replace(r"\{\}", "[^/]+"), path)
        for verb, route in routes
    )


def _curl_errors(tokens, routes):
    if any(_LOOPBACK_URL.match(word) for word in tokens):
        yield "use $fmap_url for loopback curl URLs"
        return
    paths = [url[1] for word in tokens if (url := _CAO_URL.match(word))]
    if not paths:
        return
    for word in tokens:
        if word != "-X" and _CURL_METHOD_FLAG.match(word):
            yield f"unsupported curl method flag {word!r}"
            return
    method = next((value for flag, value in zip(tokens, tokens[1:]) if flag == "-X"), "GET")
    for path in paths:
        if not _route_exists(method, path, routes):
            yield f"unknown route {method} {path}"


def _cli_errors(command, tokens, commands):
    path = (command,)
    while tokens and path in commands and commands[path][1]:
        word = tokens[0]
        if not re.fullmatch(r"[a-z][a-z0-9-]*", word):
            break
        path += (tokens.pop(0),)
    name = " ".join(path)
    if path not in commands:
        yield f"unknown command {name!r}"
        return
    for token in tokens:
        if token == "--":
            break
        option = token.split("=", 1)[0]
        if option.startswith("-") and option != "-" and option not in commands[path][0]:
            yield f"unknown option {option!r} on {name!r}"


def _command_errors(text, commands, routes):
    for match in _COMMAND.finditer(text):
        tokens = []
        try:
            for token in _shell_words(text[match.end() :]):
                if token and token[0] in "();&|":
                    break
                tokens.append(token.strip("[]"))
        except ValueError as exc:
            yield f"cannot read {match[1]} example: {exc}"
            continue
        if match[1] == "curl":
            yield from _curl_errors(tokens, routes)
        else:
            yield from _cli_errors(match[1], tokens, commands)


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
            for error in _command_errors(match[1], commands, routes):
                yield f"{path}:{line}: {error}"
    for match in _ROUTE.finditer(prose):
        method, route = match.groups()
        if (method, _route_path(route.rstrip("."))) not in routes:
            line = prose.count("\n", 0, match.start()) + 1
            yield f"{path}:{line}: unknown route {method} {route}"
    for start, block in shell_blocks:
        for line, statement in _shell_statements(block, start):
            for error in _command_errors(statement, commands, routes):
                yield f"{path}:{line}: {error}"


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
        ("\x60X=1 cao session list --terminal T\x60", None, None, "unknown option"),
        ("\x60(cao session list --terminal T)\x60", None, None, "unknown option"),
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


@pytest.mark.parametrize(
    ("statement", "error"),
    [
        ('fmap_run curl -X POST "$fmap_url/flows/map-flow/start"', "POST /flows/map-flow/start"),
        ('curl -fsS "$fmap_url/agents/provider"', "GET /agents/provider"),
        ('fmap_run curl -X GET "$fmap_url/flows/map-flow/run"', "GET /flows/map-flow/run"),
    ],
)
def test_feature_map_curl_errors(surfaces, statement, error):
    source = f"heading\n\n```bash\n{statement}\n```\n"
    assert list(_name_errors(source, "entry.md", *surfaces)) == [
        f"entry.md:4: unknown route {error}"
    ]


@pytest.mark.parametrize(
    ("statement", "error"),
    [
        ('curl --request DELETE "$fmap_url/health"', "unsupported curl method flag '--request'"),
        ('curl -XPOST "$fmap_url/health"', "unsupported curl method flag '-XPOST'"),
        ('curl -d data "$fmap_url/health"', "unsupported curl method flag '-d'"),
        ('curl "http://127.0.0.1:8000/health"', "use $fmap_url for loopback curl URLs"),
        ('curl "${fmap_url}/does-not-exist"', "unknown route GET /does-not-exist"),
    ],
)
def test_feature_map_curl_method_and_url_forms(surfaces, statement, error):
    source = f"```bash\n{statement}\n```\n"
    assert list(_name_errors(source, "entry.md", *surfaces)) == [f"entry.md:2: {error}"]


@pytest.mark.parametrize("line", ['echo "use <<EOF"', "echo 'use <<EOF'", "echo use # <<EOF"])
def test_feature_map_ignores_heredoc_markers_in_text(surfaces, line):
    source = f"```bash\n{line}\ncao session list --bogus\n```\n"
    assert list(_name_errors(source, "entry.md", *surfaces)) == [
        "entry.md:3: unknown option '--bogus' on 'cao session list'"
    ]


def test_feature_map_ignores_shell_data(surfaces):
    script = "echo 'start cao first'\ncat <<'TEXT'\ncao for help\nTEXT\n"
    assert not list(_name_errors(f"```bash\n{script}```\n", "entry.md", *surfaces))


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ('cao launch "first line\nsecond line" --unknown', "unknown option '--unknown'"),
        ('cao launch "first line\nsecond line', "cannot read cao example: No closing quotation"),
    ],
)
def test_feature_map_multiline_prompt_errors(surfaces, command, error):
    source = f"heading\n\n```bash\n{command}\n```\n"
    [reported] = _name_errors(source, "entry.md", *surfaces)
    assert reported.startswith(f"entry.md:4: {error}"), reported
