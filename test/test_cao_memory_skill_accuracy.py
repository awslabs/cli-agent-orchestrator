"""The ``cao-memory`` skill names memory tools. This pins it to the real MCP server.

Decision 6 of the memory-focus design (#1335): the server enforces and its
replies carry the next step, and the skill teaches technique only. A skill that
names a tool, a parameter or a reply field the server does not have is worse
than no skill, because an agent acts on it confidently. So this file reads the
skill and fails when it names one the server lacks.

What the checker reads in the skill (front matter excluded):

* **Code** is every inline code span and every fenced block.
* **Tool names:** a ``memory_*`` token followed by ``(`` in code, or a code span
  that is only a ``memory_*`` name. It must be a tool the server registers, or
  one it registers behind a setting. A bare span may also be a parameter name of
  one of those tools (``memory_type``).
* **Call parameters:** in a ``memory_x(...)`` call, every top-level ``name=``
  must be a parameter of ``memory_x``.
* **Loose parameters:** a code span that starts ``name=`` or ``name: value`` must
  be a parameter of a tool named in the same paragraph, or of any memory tool
  when the paragraph names none.
* **Reply fields:** prose of the form ``\\`memory_x\\` reply \\`field\\``` (also
  ``reply's`` / ``result`` / ``result's``, optionally with one verb between, as
  in ``reply lists``) must name a key the tool function
  builds into its reply (dict keys and ``result["..."]`` targets in its body).
* **Setting-gated tools:** a tool that is registered only behind a setting must
  be described with ``only when \\`<setting>\\` is on`` in the same sentence that
  names it, with the setting found from the code (below).

Where the server facts come from, never a hand list:

* Always-on tools and their parameters: the live ``server.mcp`` registry.
* Gated tools: module functions in ``mcp_server/server.py`` decorated with a
  ``_register_*`` registrar. Each registrar is called with a recording stand-in
  for ``mcp`` while each ``memory.*`` boolean setting in
  ``config_service.ENV_REGISTRY`` is switched on alone through its env var; the
  setting that makes it register is the one the skill must name.

Both shipped copies must also be byte-identical (``scripts/sync_skills.py``
mirrors them; ``test/test_skill_packaging_parity.py`` checks every skill).
"""

from __future__ import annotations

import ast
import asyncio
import filecmp
import inspect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

import pytest

from cli_agent_orchestrator.mcp_server import server
from cli_agent_orchestrator.services.config_service import ENV_REGISTRY

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = REPO_ROOT / "skills" / "cao-memory" / "SKILL.md"
PACKAGED_SKILL = REPO_ROOT / "src" / "cli_agent_orchestrator" / "skills" / "cao-memory" / "SKILL.md"
SERVER_SOURCE = Path(inspect.getfile(server))

TOOL_PREFIX = "memory_"


# --------------------------------------------------------------------------- facts


@dataclass
class ToolFacts:
    name: str
    params: Set[str]
    reply_keys: Set[str] = field(default_factory=set)
    setting: Optional[str] = None  # None: always registered


class _RecordingMcp:
    """Stands in for ``server.mcp`` so a registrar's decision can be observed."""

    def __init__(self) -> None:
        self.registered: List[Callable] = []

    def tool(self, *args, **kwargs):
        def decorator(fn):
            self.registered.append(fn)
            return fn

        return decorator


def _function_nodes(source: str) -> Dict[str, ast.AST]:
    tree = ast.parse(source)
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _gated_registrars(source: str) -> Dict[str, str]:
    """Map tool function name -> ``_register_*`` decorator name, read from source."""
    found: Dict[str, str] = {}
    for name, node in _function_nodes(source).items():
        for decorator in node.decorator_list:  # type: ignore[attr-defined]
            if isinstance(decorator, ast.Name) and decorator.id.startswith("_register_"):
                found[name] = decorator.id
    return found


def _reply_keys(node: ast.AST) -> Set[str]:
    """String keys a tool function builds into its reply dicts."""
    keys: Set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Dict):
            for key in child.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    keys.add(key.value)
        elif isinstance(child, ast.Assign):
            for target in child.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and isinstance(target.slice.value, str)
                ):
                    keys.add(target.slice.value)
    return keys


def _memory_bool_flags() -> List[Tuple[str, str]]:
    return [
        (env, path)
        for env, (path, kind, _default) in ENV_REGISTRY.items()
        if path.startswith("memory.") and kind == "bool"
    ]


def _setting_that_registers(
    registrar: Callable, fn: Callable, monkeypatch: pytest.MonkeyPatch
) -> Optional[str]:
    """Call ``registrar(fn)`` with each memory flag on alone; return the one that registers."""
    flags = _memory_bool_flags()
    winners: List[str] = []
    for on_env, on_path in [(None, None), *flags]:
        with monkeypatch.context() as patch:
            for env, _path in flags:
                patch.delenv(env, raising=False)
            if on_env is not None:
                patch.setenv(on_env, "true")
            recorder = _RecordingMcp()
            patch.setattr(server, "mcp", recorder)
            registrar(fn)
            if recorder.registered:
                if on_path is None:
                    return None  # registers with every flag off: always on
                winners.append(on_path)
    assert len(winners) == 1, (
        f"{fn.__name__}: expected exactly one memory setting to register it, got {winners}; "
        "teach this test how the registrar decides"
    )
    return winners[0]


def build_surface(
    mcp,
    module,
    source: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Dict[str, ToolFacts]:
    """Every ``memory_*`` tool the server registers or can register, with its facts."""
    nodes = _function_nodes(source)
    surface: Dict[str, ToolFacts] = {}
    for tool in asyncio.run(mcp._list_tools()):
        if tool.name.startswith(TOOL_PREFIX):
            surface[tool.name] = ToolFacts(
                name=tool.name,
                params=set(tool.parameters.get("properties", {})),
                reply_keys=_reply_keys(nodes[tool.name]) if tool.name in nodes else set(),
            )
    for name, registrar_name in _gated_registrars(source).items():
        if not name.startswith(TOOL_PREFIX) or name in surface:
            continue
        obj = getattr(module, name)
        fn = getattr(obj, "fn", obj)
        surface[name] = ToolFacts(
            name=name,
            params=set(inspect.signature(fn).parameters),
            reply_keys=_reply_keys(nodes[name]),
            setting=_setting_that_registers(getattr(module, registrar_name), fn, monkeypatch),
        )
    return surface


# --------------------------------------------------------------------------- checker

_FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.DOTALL | re.MULTILINE)
_SPAN = re.compile(r"`([^`\n]+)`")
_CALL = re.compile(r"\b(memory_\w+)\(")
_TOOL_TOKEN = re.compile(r"\b(memory_\w+)\b")
_LOOSE_PARAM = re.compile(r"^(\w+)(?:\s*=|:\s+\S)")
_REPLY_FIELD = re.compile(r"`(memory_\w+)` (?:reply|result)(?:'s)?(?: [a-z]+)? `(\w+)`")


def _strip_front_matter(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5 :]
    return text


def _call_args(code: str, start: int) -> Tuple[str, int]:
    """Return the text inside the parentheses opening at ``start`` and the end index."""
    depth = 0
    quote: Optional[str] = None
    for index in range(start, len(code)):
        char = code[index]
        if quote:
            if char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return code[start + 1 : index], index
    return code[start + 1 :], len(code)


def _top_level_kwargs(args: str) -> List[str]:
    names: List[str] = []
    depth = 0
    quote: Optional[str] = None
    piece = ""
    for char in args + ",":
        if quote:
            piece += char
            if char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        if char == "," and depth == 0:
            match = re.match(r"\s*(\w+)\s*=(?!=)", piece)
            if match:
                names.append(match.group(1))
            piece = ""
            continue
        piece += char
    return names


def _paragraphs(body: str) -> Iterable[Tuple[str, List[str]]]:
    """Yield (prose, code chunks) per paragraph; a fenced block is its own paragraph."""
    cursor = 0
    for fence in _FENCE.finditer(body):
        yield from _prose_paragraphs(body[cursor : fence.start()])
        yield "", [fence.group(1)]
        cursor = fence.end()
    yield from _prose_paragraphs(body[cursor:])


def _prose_paragraphs(text: str) -> Iterable[Tuple[str, List[str]]]:
    for paragraph in re.split(r"\n\s*\n", text):
        yield paragraph, _SPAN.findall(paragraph)


def check_skill(text: str, surface: Dict[str, ToolFacts]) -> List[str]:
    """Return one problem per name the skill uses that the server lacks."""
    problems: List[str] = []
    every_param = set().union(*(facts.params for facts in surface.values())) if surface else set()
    body = _strip_front_matter(text)
    named_tools: Set[str] = set()

    for prose, chunks in _paragraphs(body):
        paragraph_tools: Set[str] = set()
        for code in chunks:
            code = re.sub(r"#[^\n]*", "", code)  # comments in examples are prose
            for token in _TOOL_TOKEN.findall(code):
                if token in surface:
                    paragraph_tools.add(token)
            for call in _CALL.finditer(code):
                tool = call.group(1)
                args, _end = _call_args(code, call.end() - 1)
                if tool not in surface:
                    problems.append(f"unknown tool `{tool}` in `{code.strip()[:60]}`")
                    continue
                for name in _top_level_kwargs(args):
                    if name not in surface[tool].params:
                        problems.append(f"`{tool}` has no parameter `{name}`")
            bare = code.strip()
            if re.fullmatch(r"memory_\w+", bare):
                if bare not in surface and bare not in every_param:
                    problems.append(f"unknown tool `{bare}`")
                continue
            loose = _LOOSE_PARAM.match(bare)
            if loose and not _CALL.match(bare):
                name = loose.group(1)
                owners = paragraph_tools or set(surface)
                if not any(name in surface[tool].params for tool in owners):
                    problems.append(
                        f"`{name}` is not a parameter of {sorted(owners)} (span `{bare}`)"
                    )
        named_tools |= paragraph_tools

        for tool, reply_field in _REPLY_FIELD.findall(re.sub(r"\s+", " ", prose)):
            if tool in surface and reply_field not in surface[tool].reply_keys:
                problems.append(f"`{tool}` reply has no `{reply_field}`")

    for tool in sorted(named_tools):
        setting = surface[tool].setting
        if setting is None:
            continue
        pattern = re.compile(
            rf"`{tool}`[^.\n]*?only when `{re.escape(setting)}` is on",
        )
        if not pattern.search(re.sub(r"\s*\n\s*", " ", body)):
            problems.append(
                f"`{tool}` exists only behind a setting: say only when `{setting}` is on"
            )
    return problems


# --------------------------------------------------------------------------- tests


@pytest.fixture
def surface(monkeypatch: pytest.MonkeyPatch) -> Dict[str, ToolFacts]:
    return build_surface(server.mcp, server, SERVER_SOURCE.read_text(), monkeypatch)


def test_both_copies_are_identical():
    assert filecmp.cmp(SKILL, PACKAGED_SKILL, shallow=False), (
        "skills/cao-memory/SKILL.md and its package mirror differ; "
        "run `python scripts/sync_skills.py`"
    )


def test_skill_names_only_tools_parameters_and_replies_the_server_has(surface):
    text = SKILL.read_text()
    # Non-vacuity: the checker must see the core tools in code, or it checked nothing.
    seen = {
        token
        for _prose, chunks in _paragraphs(text)
        for c in chunks
        for token in _TOOL_TOKEN.findall(c)
    }
    assert {"memory_store", "memory_recall", "memory_forget"} <= seen
    assert check_skill(text, surface) == []


def test_skill_names_only_recall_details_every_server_accepts():
    """With cards on or off: the default schema has the shorter list."""
    [tool] = [t for t in asyncio.run(server.mcp._list_tools()) if t.name == "memory_recall"]
    named = set(re.findall(r'detail="(\w+)"', SKILL.read_text()))
    assert named and named <= set(tool.parameters["properties"]["detail"]["enum"])


def test_surface_is_read_from_the_server_and_not_vacuous(surface):
    live = {tool.name for tool in asyncio.run(server.mcp._list_tools())}
    always_on = {name for name, facts in surface.items() if facts.setting is None}
    assert always_on == {name for name in live if name.startswith(TOOL_PREFIX)}
    assert {"memory_store", "memory_recall", "memory_forget"} <= always_on
    assert any(facts.setting for facts in surface.values()), "no setting-gated tool found"
    assert "content" in surface["memory_store"].params
    assert "action" in surface["memory_forget"].reply_keys


def test_surface_follows_a_registry_it_was_not_written_for(monkeypatch):
    """A tool and parameter the checker has never seen are known once registered."""
    from fastmcp import FastMCP

    probe = FastMCP("probe")

    @probe.tool()
    async def memory_probe(alpha: int = 1) -> dict:
        return {"probe_reply": alpha}

    source = inspect.getsource(memory_probe)
    surface = build_surface(probe, server, inspect.cleandoc(source), monkeypatch)
    assert set(surface) == {"memory_probe"}
    assert surface["memory_probe"].params == {"alpha"}
    assert check_skill("Call `memory_probe(alpha=2)`.", surface) == []
    assert check_skill("Call `memory_probe(beta=2)`.", surface) == [
        "`memory_probe` has no parameter `beta`"
    ]


_FIXTURE_SURFACE = {
    "memory_store": ToolFacts("memory_store", {"content", "scope", "key"}, {"superseded"}),
    "memory_forget": ToolFacts("memory_forget", {"key", "scope"}, {"action"}),
    "memory_gated": ToolFacts("memory_gated", {"key"}, set(), setting="memory.gated.on"),
}


@pytest.mark.parametrize(
    "text, problem",
    [
        (
            "```\nmemory_store(content='x', weight=3)\n```",
            "`memory_store` has no parameter `weight`",
        ),
        (
            'Use `memory_store(content=..., scope=..., kind="state")`.',
            "`memory_store` has no parameter `kind`",
        ),
        ("Then `memory_get(key=...)`.", "unknown tool `memory_get` in `memory_get(key=...)`"),
        ("See `memory_unknown`.", "unknown tool `memory_unknown`"),
        (
            "With `memory_forget`, pass `about=pr:42`.",
            "`about` is not a parameter of ['memory_forget'] (span `about=pr:42`)",
        ),
        (
            "The `memory_forget` reply's `deleted_path` says where.",
            "`memory_forget` reply has no `deleted_path`",
        ),
        (
            "If the `memory_store` reply\nlists `undo_hint`, run it.",
            "`memory_store` reply has no `undo_hint`",
        ),
        (
            "`memory_gated` is always there.",
            "`memory_gated` exists only behind a setting: say only when `memory.gated.on` is on",
        ),
    ],
)
def test_checker_flags_what_the_server_lacks(text, problem):
    assert problem in check_skill(text, _FIXTURE_SURFACE)


def test_checker_accepts_what_the_server_has():
    text = (
        '```\nmemory_store(\n    content="x",  # note, scope=\n    scope="project",\n)\n```\n\n'
        "Pass `scope=` and `key: widgets`. The `memory_store` reply `superseded` lists them.\n\n"
        "`memory_gated` is exposed only when `memory.gated.on` is on."
    )
    assert check_skill(text, _FIXTURE_SURFACE) == []
